from __future__ import annotations

import sqlite3
import tempfile
import textwrap
import unittest
from pathlib import Path

from backupper import capture
from backupper.config import ConfigError, load_active, load_node
from backupper.notify import Notifier
from backupper.services import Database, plan
from backupper.util import Failed, ago, duration, human, stamp, unstamp


class Temp(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="backupper-test-")
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)

    def toml(self, text: str) -> Path:
        path = self.tmp / "config.toml"
        path.write_text(textwrap.dedent(text))
        return path


class Config(Temp):
    def test_a_minimal_active_file(self):
        cfg = load_active(self.toml("""
            name = "main"
            [node]
            host = "backup.example.org"
            [[service]]
            name = "wiki"
            type = "bananawiki"
        """))
        self.assertEqual((cfg.node.user, cfg.node.port, str(cfg.work)), ("backupper", 22, "/var/lib/backupper"))

    def test_typos_are_errors(self):
        for text, message in (
            ('name = "main"\n[node]\nhost = "h"\n[[service]]\nname = "a"\npath = ["/x"]\n', "unknown setting 'path'"),
            ('name = "main"\n[node]\nhots = "h"\n[[service]]\nname = "a"\npaths = ["/x"]\n', "unknown setting 'hots'"),
            ('name = "main"\n[node]\nhost = "h"\n', "no [[service]]"),
            ('name = "a b"\n[node]\nhost = "h"\n[[service]]\nname = "a"\npaths = ["/x"]\n', "not a usable name"),
            ('name = "m"\n[node]\nhost = "h"\n[[service]]\nname = "a"\npaths = ["x"]\n', "not an absolute path"),
            ('name = "m"\n[node]\nhost = "h"\n[[service]]\nname = "a"\ntype = "wiki"\n', "unknown type"),
            ('name = "m"\n[node]\nhost = "h"\n[[service]]\nname = "a"\n', "nothing to back up"),
        ):
            with self.assertRaises(ConfigError) as caught:
                for table in load_active(self.toml(text)).services:
                    plan(table)
            self.assertIn(message, str(caught.exception))

    def test_node_defaults_and_retention(self):
        cfg = load_node(self.toml("""
            [[source]]
            name = "main"
            max_age = "45m"
            keep = { daily = 30 }
        """))
        self.assertEqual((str(cfg.root), cfg.check_every, cfg.sources[0].max_age), ("/srv/backupper", 604800, 2700))
        self.assertEqual(cfg.sources[0].keep, {"last": 6, "hourly": 48, "daily": 30, "weekly": 8, "monthly": 12})
        with self.assertRaises(ConfigError):
            load_node(self.toml('[[source]]\nname = "main"\nkeep = { yearly = 1 }\n'))


class Services(unittest.TestCase):
    def test_types_fill_in_the_usual_places(self):
        self.assertEqual([str(path) for path in plan({"name": "w", "type": "bananawiki"}).paths],
                         ["/opt/bananawiki/data", "/opt/bananawiki/config"])
        self.assertEqual([str(path) for path in plan({"name": "c", "type": "bananachat", "root": "/srv/chat"}).paths],
                         ["/srv/chat/data", "/srv/chat/config"])
        git = plan({"name": "g", "type": "bananagit", "volume": "git_data",
                    "database": [{"engine": "postgres", "container": "pg", "user": "git", "database": "git"}]})
        self.assertEqual((git.volumes, git.paths, git.databases[0].name), (["git_data"], [], "pg-git.sql"))
        host = plan({"name": "h", "type": "host", "paths": ["/home/deploy"]})
        self.assertEqual([str(path) for path in host.paths], ["/etc", "/var/spool/cron", "/home/deploy"])
        self.assertEqual(host.databases[0].name, "packages.txt")

    def test_database_settings_are_checked(self):
        for entry in ({"engine": "oracle"}, {"engine": "command"}, {"engine": "postgres", "name": "../x"},
                      {"engine": "mariadb", "database": "a; rm -rf /"}, {"engine": "postgres", "every": "soon"}):
            with self.assertRaises(ConfigError):
                plan({"name": "s", "database": [entry]})


class Capture(Temp):
    def test_sqlite_is_found_by_content_not_only_by_name(self):
        real = self.tmp / "data" / "app.db"
        real.parent.mkdir()
        with sqlite3.connect(real) as database:
            database.execute("CREATE TABLE t (x)")
        (self.tmp / "data" / "notes.db").write_text("not a database")
        odd = self.tmp / "data" / "store"
        with sqlite3.connect(odd) as database:
            database.execute("CREATE TABLE t (x)")
        self.assertEqual(capture.find_sqlite(self.tmp / "data"), [real])
        self.assertEqual(capture.find_sqlite(self.tmp / "data", ["store"]), [real, odd])

    def test_a_copy_holds_what_was_committed_while_the_database_stays_in_use(self):
        path = self.tmp / "live.db"
        writer = sqlite3.connect(path)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE t (x)")
        writer.executemany("INSERT INTO t VALUES (?)", [(n,) for n in range(1000)])
        writer.commit()
        writer.execute("INSERT INTO t VALUES (-1)")  # not committed: must not be in the copy
        before = capture.fingerprint(path)
        capture.copy_sqlite(path, self.tmp / "copy" / "live.db")
        with sqlite3.connect(self.tmp / "copy" / "live.db") as copy:
            self.assertEqual(copy.execute("SELECT COUNT(*), MIN(x) FROM t").fetchone(), (1000, 0))
        writer.commit()
        self.assertNotEqual(capture.fingerprint(path), before)

    def test_a_damaged_database_is_refused_and_the_old_copy_stays(self):
        target = self.tmp / "copy.db"
        target.write_text("previous copy")
        broken = self.tmp / "broken.db"
        broken.write_bytes(capture.SQLITE_MAGIC + b"\x00" * 5000)
        with self.assertRaises(Failed):
            capture.copy_sqlite(broken, target)
        self.assertEqual(target.read_text(), "previous copy")
        self.assertFalse(Path(str(target) + ".partial").exists())

    def test_a_dump_replaces_the_old_one_only_when_it_is_whole(self):
        target = self.tmp / "dump.sql"
        good = Database("dump.sql", "command", command=["sh", "-c", "echo data"])
        self.assertEqual(capture.dump(good, target), 5)
        for command in (["sh", "-c", "echo half; exit 3"], ["sh", "-c", "true"], ["/nonexistent/tool"]):
            with self.assertRaises(Failed):
                capture.dump(Database("dump.sql", "command", command=command), target)
            self.assertEqual(target.read_text(), "data\n")

    def test_a_postgres_dump_without_its_last_line_is_cut_short(self):
        argv, ending = capture.dump_command(Database("d.sql", "postgres", container="pg", user="u", database="d"))
        self.assertEqual(argv, ["docker", "exec", "pg", "pg_dump", "-U", "u", "d"])
        self.assertEqual(capture.dump_command(Database("d.sql", "postgres"))[0], ["pg_dumpall"])
        with mock_dump(b"CREATE TABLE x;\n"):
            with self.assertRaises(Failed) as caught:
                capture.dump(Database("d.sql", "postgres"), self.tmp / "d.sql")
        self.assertIn("cut short", str(caught.exception))
        with mock_dump(b"CREATE TABLE x;\n--\n-- PostgreSQL database cluster dump complete\n--\n"):
            capture.dump(Database("d.sql", "postgres"), self.tmp / "d.sql")

    def test_mariadb_reads_its_password_inside_the_container(self):
        argv, _ending = capture.dump_command(Database("m.sql", "mariadb", container="db", database="shop"))
        self.assertEqual(argv[:5], ["docker", "exec", "db", "sh", "-c"])
        self.assertIn("database='shop'", argv[5])
        self.assertIn("MARIADB_ROOT_PASSWORD", argv[5])
        self.assertIn("variable='DB_PASS'", capture.dump_command(
            Database("m.sql", "mariadb", user="app", password_env="DB_PASS"))[0][2])


def mock_dump(output: bytes):
    """Make ``dump`` run a command that prints *output* instead of the database's own tool."""
    from unittest import mock

    script = ["python3", "-c", f"import sys; sys.stdout.buffer.write({output!r})"]
    return mock.patch.object(capture, "dump_command", lambda database: (script, capture.ENDINGS["postgres"]
                                                                       if b"cluster" not in output
                                                                       else capture.ENDINGS["postgres-all"]))


class Notify(Temp):
    def test_a_problem_is_said_once_and_closed_once(self):
        sent = self.tmp / "sent"
        hook = self.tmp / "hook"
        hook.write_text(f'#!/bin/sh\necho "$1 | $(cat)" >> {sent}\n')
        hook.chmod(0o700)
        notifier = Notifier({"command": [str(hook)]}, self.tmp / "problems.json", "main")
        notifier.problem("disk", "The disk is full.")
        notifier.problem("disk", "The disk is full.")
        again = Notifier({"command": [str(hook)]}, self.tmp / "problems.json", "main")
        again.problem("disk", "The disk is full.")
        again.fine("other", "Never was a problem.")
        again.fine("disk", "The disk has room again.")
        self.assertEqual(sent.read_text().splitlines(), ["backupper on main: problem | The disk is full.",
                                                         "backupper on main: back to normal | The disk has room again."])

    def test_a_broken_notifier_does_not_raise(self):
        notifier = Notifier({"command": ["/nonexistent"], "webhook": "ftp://example.org"}, self.tmp / "p.json")
        notifier.problem("x", "Something.")
        self.assertIn("x", notifier.open)


class Util(unittest.TestCase):
    def test_durations_sizes_and_times(self):
        self.assertEqual([duration(value) for value in ("90", "10m", "1h", "7d", 30)], [90, 600, 3600, 604800, 30])
        with self.assertRaises(ValueError):
            duration("soon")
        self.assertEqual([human(value) for value in (0, 999, 2048, 5 * 1024**3)], ["0B", "999B", "2.0K", "5.0G"])
        self.assertEqual([ago(value) for value in (5, 125, 7300, 200000)], ["5s", "2m", "2h", "2d"])
        self.assertEqual(unstamp(stamp(1_800_000_000)), 1_800_000_000)
