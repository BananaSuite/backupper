from __future__ import annotations

import os
import sqlite3
import time

from backupper import active
from backupper.util import read_json

from .support import TwoSides


class Sync(TwoSides):
    def test_first_run_makes_a_mirror_with_safe_database_copies(self):
        report = active.sync(self.active)
        self.assertTrue(report["services"]["app"]["ok"], report)
        self.assertEqual(self.mirrored("uploads/a.txt").read_text(), "alpha\n")
        self.assertEqual(self.mirrored("uploads/b.bin").read_bytes(), (self.data / "uploads/b.bin").read_bytes())
        # The live database and its write-ahead log stay behind; a checked copy travels instead.
        self.assertFalse(self.mirrored("app.db").exists())
        self.assertFalse(self.mirrored("app.db-wal").exists())
        copy = self.mirror / "current/app/db/sqlite" / str(self.database).lstrip("/")
        with sqlite3.connect(copy) as database:
            self.assertEqual(database.execute("SELECT body FROM notes").fetchall(), [("first",)])
        self.assertEqual((self.mirror / "current/app/db/extra.sql").read_text(), "rows\ndump complete\n")
        state = self.mirror / "state"
        self.assertEqual(read_json(state / "sync.json")["source"], "main")
        self.assertFalse((state / "in-progress").exists())

    def test_the_work_directory_is_closed_to_other_users(self):
        work = self.active.work
        work.mkdir(parents=True, exist_ok=True)
        os.chmod(work, 0o755)  # as an earlier version left it
        active.sync(self.active)
        self.assertEqual(work.stat().st_mode & 0o777, 0o700)
        self.assertTrue(any((work / "db").rglob("*.db")), "the database copies are in there")

    def test_a_run_with_nothing_new_sends_nothing(self):
        active.sync(self.active)
        report = active.sync(self.active)["services"]["app"]
        self.assertLessEqual(report["files"], 1, "at most the command dump, which is taken on every run")
        self.assertEqual(report["changed"], len("rows\ndump complete\n") * report["files"])
        self.assertEqual([entry["fresh"] for entry in report["databases"]], [False, True])

    def test_changes_and_deletions_follow(self):
        active.sync(self.active)
        (self.data / "uploads" / "a.txt").write_text("alpha, edited\n")
        (self.data / "uploads" / "b.bin").unlink()
        (self.data / "uploads" / "c.txt").write_text("new\n")
        self.writer.execute("INSERT INTO notes VALUES ('second')")
        self.writer.commit()
        report = active.sync(self.active)["services"]["app"]
        self.assertEqual(self.mirrored("uploads/a.txt").read_text(), "alpha, edited\n")
        self.assertFalse(self.mirrored("uploads/b.bin").exists())
        self.assertTrue(self.mirrored("uploads/c.txt").exists())
        self.assertTrue(report["databases"][0]["fresh"])
        self.assertFalse(self.mirrored("app.db").exists() or self.mirrored("app.db-wal").exists(),
                         "the live database stays behind on later runs too")
        copy = self.mirror / "current/app/db/sqlite" / str(self.database).lstrip("/")
        with sqlite3.connect(copy) as database:
            self.assertEqual(database.execute("SELECT COUNT(*) FROM notes").fetchone(), (2,))

    def test_only_the_changed_part_of_a_large_file_travels(self):
        big = self.data / "uploads" / "big.bin"
        big.write_bytes(os.urandom(4_000_000))
        active.sync(self.active)
        with open(big, "r+b") as handle:
            handle.seek(2_000_000)
            handle.write(b"changed")
        report = active.sync(self.active)["services"]["app"]
        self.assertLess(report["sent"], 400_000, "a 4 MB file with seven new bytes is not sent whole")
        self.assertEqual(self.mirrored("uploads/big.bin").read_bytes(), big.read_bytes())

    def test_one_broken_service_does_not_stop_the_others(self):
        self.write_active(f"""
            [[service]]
            name = "app"
            paths = ["{self.data}"]

            [[service]]
            name = "gone"
            paths = ["{self.tmp / 'missing'}"]
        """)
        report = active.sync(self.active)
        self.assertTrue(report["services"]["app"]["ok"])
        self.assertFalse(report["services"]["gone"]["ok"])
        self.assertIn("gone was not backed up", self.notified())
        active.sync(self.active)
        self.assertEqual(self.notified().count("gone was not backed up"), 1, "said once, not on every run")
        (self.tmp / "missing").mkdir()
        active.sync(self.active)
        self.assertIn("gone is backed up again", self.notified())

    def test_an_unreachable_node_is_reported_and_nothing_breaks(self):
        (self.tmp / "down").touch()
        report = active.sync(self.active)
        self.assertIn("error", report)
        self.assertIn("cannot be reached", self.notified())
        (self.tmp / "down").unlink()
        self.assertTrue(active.sync(self.active)["services"]["app"]["ok"])
        self.assertIn("answers again", self.notified())

    def test_a_database_that_is_gone_leaves_no_copy_behind(self):
        other = self.data / "old.sqlite3"
        with sqlite3.connect(other) as database:
            database.execute("CREATE TABLE t (x)")
        active.sync(self.active)
        copy = self.mirror / "current/app/db/sqlite" / str(other).lstrip("/")
        self.assertTrue(copy.exists())
        other.unlink()
        active.sync(self.active)
        self.assertFalse(copy.exists())


class Paths(TwoSides):
    def test_single_files_and_databases_listed_on_their_own(self):
        compose = self.tmp / "srv" / "compose.yml"
        compose.write_text("services: {}\n")
        self.write_active(f"""
            [[service]]
            name = "app"
            paths = ["{self.data / 'uploads'}", "{compose}", "{self.database}"]
            exclude = ["*.bin"]
        """)
        report = active.sync(self.active)["services"]["app"]
        self.assertTrue(report["ok"], report)
        files = self.mirror / "current/app/files"
        self.assertEqual((files / str(compose).lstrip("/")).read_text(), "services: {}\n")
        self.assertTrue(self.mirrored("uploads/a.txt").exists())
        self.assertFalse(self.mirrored("uploads/b.bin").exists(), "excluded")
        (self.data / "uploads" / "fresh.bin").write_bytes(b"x")
        active.sync(self.active)
        self.assertFalse(self.mirrored("uploads/fresh.bin").exists(), "excluded when just written, too")
        self.assertFalse(self.mirrored("app.db").exists(), "a database listed as a path travels as its copy")
        self.assertTrue((self.mirror / "current/app/db/sqlite" / str(self.database).lstrip("/")).exists())
        self.assertEqual(active.verify(self.active)["repaired"], 0)


class Verify(TwoSides):
    def test_identical_sides_pass(self):
        active.sync(self.active)
        result = active.verify(self.active)
        self.assertEqual((result["repaired"], result["errors"]), (0, []))
        self.assertGreater(result["size"], 200_000)

    def test_a_silently_damaged_copy_is_found_and_sent_again(self):
        active.sync(self.active)
        damaged = self.mirrored("uploads/b.bin")
        before = damaged.stat()
        content = bytearray(damaged.read_bytes())
        content[1000] ^= 0xFF
        damaged.write_bytes(content)
        os.utime(damaged, ns=(before.st_atime_ns, before.st_mtime_ns))
        active.sync(self.active)
        self.assertNotEqual(damaged.read_bytes(), (self.data / "uploads/b.bin").read_bytes(),
                            "size and time hide the damage from an ordinary run")
        result = active.verify(self.active)
        self.assertEqual(result["repaired"], 1)
        self.assertIn("uploads/b.bin", result["files"][0])
        self.assertEqual(damaged.read_bytes(), (self.data / "uploads/b.bin").read_bytes())
        self.assertIn("content check found differences", self.notified())

    def test_the_daily_check_runs_once_a_day(self):
        self.assertEqual(active.run(self.active), 0)
        first = read_json(self.active.work / "state" / "verify.json")
        self.assertEqual(first["day"], time.strftime("%Y-%m-%d"))
        active.run(self.active)
        self.assertEqual(read_json(self.active.work / "state" / "verify.json")["started"], first["started"])


class SameSecond(TwoSides):
    def test_a_file_rewritten_within_the_second_at_the_same_size_still_follows(self):
        note = self.data / "uploads" / "note.txt"
        note.write_text("one\n")
        active.sync(self.active)
        moment = note.stat()
        note.write_text("two\n")
        os.utime(note, ns=(moment.st_atime_ns, moment.st_mtime_ns))
        active.sync(self.active)
        self.assertEqual(self.mirrored("uploads/note.txt").read_text(), "two\n")
