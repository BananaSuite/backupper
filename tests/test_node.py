from __future__ import annotations

import json
import os
import pwd
import shutil
import sqlite3
import unittest
from unittest import mock

from backupper import active, node
from backupper.notify import Notifier
from backupper.util import Failed, read_json, write_json

from .support import TwoSides


@unittest.skipUnless(shutil.which("restic"), "needs restic")
class History(TwoSides):
    def tend(self, cfg=None):
        cfg = cfg or self.node()
        notifier = Notifier(cfg.notify, cfg.root / "problems.json", "node")
        node.tend(cfg, cfg.sources[0], notifier)
        return cfg

    def count(self, cfg) -> int:
        return len(json.loads(node._restic(cfg, "main", "snapshots", "--json").stdout))

    def test_a_snapshot_follows_each_completed_sync_and_only_then(self):
        active.sync(self.active)
        cfg = self.tend()
        self.assertEqual(self.count(cfg), 1)
        self.tend()
        self.assertEqual(self.count(cfg), 1, "nothing new arrived")
        (self.data / "uploads" / "c.txt").write_text("new\n")
        active.sync(self.active)
        self.tend()
        self.assertEqual(self.count(cfg), 2)

    def test_no_snapshot_while_a_sync_is_under_way(self):
        active.sync(self.active)
        (self.mirror / "state" / "in-progress").write_text("{}")
        cfg = self.tend()
        self.assertFalse((self.mirror / "history" / "config").exists())
        (self.mirror / "state" / "in-progress").unlink()
        self.tend()
        self.assertEqual(self.count(cfg), 1)

    def test_a_deleted_file_comes_back_from_history(self):
        active.sync(self.active)
        cfg = self.tend()
        (self.data / "uploads" / "a.txt").unlink()
        active.sync(self.active)
        self.tend()
        self.assertFalse(self.mirrored("uploads/a.txt").exists(), "the mirror repeats the deletion")
        first = json.loads(node._restic(cfg, "main", "snapshots", "--json").stdout)[0]["short_id"]
        target = self.tmp / "restored"
        node.restore(cfg, "main", str(target), first, "app")
        self.assertEqual((target / "files" / str(self.data).lstrip("/") / "uploads" / "a.txt").read_text(), "alpha\n")
        self.assertFalse((self.mirror / f"restore-{first}").exists(), "nothing is left next to the mirror")

    def test_the_mirror_as_it_is_can_be_copied_out(self):
        active.sync(self.active)
        cfg = self.node()
        node.restore(cfg, "main", str(self.tmp / "out"))
        copy = self.tmp / "out" / "app" / "db" / "sqlite" / str(self.database).lstrip("/")
        with sqlite3.connect(copy) as database:
            self.assertEqual(database.execute("SELECT body FROM notes").fetchone(), ("first",))

    def test_a_server_that_goes_quiet_is_reported_once_and_again_when_it_returns(self):
        active.sync(self.active)
        cfg = self.tend()
        memo = read_json(self.mirror / "node.json")
        memo["seen_at"] -= 3600
        write_json(self.mirror / "node.json", memo)
        self.tend()
        self.tend()
        self.assertEqual(self.notified().count("has not completed a sync"), 1)
        self.assertEqual(node.run_all(cfg), 1)
        (self.data / "uploads" / "c.txt").write_text("new\n")
        active.sync(self.active)
        self.tend()
        self.assertIn("main is syncing again", self.notified())

    def test_a_server_that_never_sent_anything_is_reported_too(self):
        cfg = self.node()
        write_json(self.mirror / "node.json", {"since": 0})
        self.tend(cfg)
        self.assertIn("has not completed a sync", self.notified())

    def test_a_failed_service_is_relayed_by_the_node(self):
        self.write_active(f"""
            [[service]]
            name = "app"
            paths = ["{self.data}"]

            [[service]]
            name = "gone"
            paths = ["{self.tmp / 'missing'}"]
        """)
        active.sync(self.active)
        self.tend()
        self.assertIn("main: gone is not being backed up", self.notified())
        (self.tmp / "missing").mkdir()
        active.sync(self.active)
        self.tend()
        self.assertIn("main: every service is backed up again", self.notified())

    def test_what_is_no_longer_sent_leaves_the_mirror_but_not_the_history(self):
        other = self.tmp / "srv" / "other"
        other.mkdir()
        (other / "x.txt").write_text("x\n")
        self.write_active(f"""
            [[service]]
            name = "app"
            paths = ["{self.data}", "{other}"]

            [[service]]
            name = "second"
            paths = ["{other}"]
        """)
        active.sync(self.active)
        cfg = self.tend()
        kept = self.mirror / "current/app/files" / str(other).lstrip("/")
        self.assertTrue(kept.exists() and (self.mirror / "current/second").exists())
        self.write_active(f"""
            [[service]]
            name = "app"
            paths = ["{self.data}"]
        """)
        active.sync(self.active)
        self.tend()
        self.assertFalse(kept.exists())
        self.assertFalse((self.mirror / "current/second").exists())
        self.assertTrue(self.mirrored("uploads/a.txt").exists())
        self.assertEqual(self.count(cfg), 2)

    def test_the_restore_test_opens_the_databases_of_the_newest_snapshot(self):
        active.sync(self.active)
        cfg = self.tend()
        self.assertEqual(node.restore_test(cfg, cfg.sources[0]), [])
        copy = self.mirror / "current/app/db/sqlite" / str(self.database).lstrip("/")
        copy.write_bytes(copy.read_bytes()[:100] + b"\0" * 3000)
        (self.mirror / "current/app/db/extra.sql").write_text("rows\n")
        write_json(self.mirror / "state" / "sync.json", {**read_json(self.mirror / "state" / "sync.json"),
                                                          "finished": "2030-01-01T00:00:00Z"})
        self.tend()
        wrong = node.restore_test(cfg, cfg.sources[0])
        self.assertEqual(len(wrong), 2, wrong)
        self.assertFalse((self.mirror / "restore-test").exists())

    def test_the_weekly_check_and_the_restore_test_run_when_due(self):
        active.sync(self.active)
        self.tend()
        memo = read_json(self.mirror / "node.json")
        self.assertTrue(memo["checked"] and memo["restored"])
        self.assertNotIn("did not pass", self.notified())

    def test_status_reads_both_sides(self):
        active.sync(self.active)
        cfg = self.tend()
        self.assertEqual(node.status(cfg), 0)
        self.assertEqual(active.status(self.active), 0)


class Authorize(TwoSides):
    def test_a_key_is_tied_to_one_directory(self):
        cfg = self.node()
        (cfg.root / ".ssh").mkdir()
        me = pwd.getpwuid(os.getuid())
        with mock.patch("backupper.node.pwd.getpwnam", return_value=me):
            node.authorize(cfg, "main", "ssh-ed25519 AAAAC3Nza first@host\n")
            node.authorize(cfg, "main", "ssh-ed25519 AAAAC3Nzb second@host\n")
            with self.assertRaises(Failed):
                node.authorize(cfg, "main", "not a key")
            with self.assertRaises(Failed):
                node.authorize(cfg, "stranger", "ssh-ed25519 AAAAC3Nzc x")
        lines = (cfg.root / ".ssh" / "authorized_keys").read_text().splitlines()
        self.assertEqual(len(lines), 1, "a new key for a source replaces its old one")
        self.assertIn(f'-wo {self.mirror}",restrict ssh-ed25519 AAAAC3Nzb backupper:main', lines[0])


class Init(TwoSides):
    def test_the_node_user_may_read_the_settings_and_the_key_and_nobody_else(self):
        cfg = self.node()
        settings = self.tmp / "node.toml"
        os.chmod(settings, 0o600)
        me = pwd.getpwuid(os.getuid())
        with mock.patch("backupper.node.pwd.getpwnam", return_value=me), \
                mock.patch("backupper.node.os.chown") as chown:
            node.init(cfg, settings)
        for private in (settings, cfg.password_file):
            chown.assert_any_call(private, 0, me.pw_gid)
            self.assertEqual(private.stat().st_mode & 0o777, 0o640)
