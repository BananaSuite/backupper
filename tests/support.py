"""A node on the same machine: a stand-in for ssh that runs what the node's key would be tied to."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from backupper.config import load_active, load_node

FAKE_SSH = """\
#!/bin/sh
# Called by rsync as: ssh [options] [-l user] host rsync --server ...
while [ $# -gt 0 ]; do
  case "$1" in
    -i|-p|-o|-l) shift 2 ;;
    -*) shift ;;
    *) break ;;
  esac
done
shift
[ -e "$BACKUPPER_TEST_DOWN" ] && { echo "connection refused" >&2; exit 255; }
SSH_ORIGINAL_COMMAND="$*" exec rrsync -wo "$BACKUPPER_TEST_ROOT"
"""

NEEDS = [tool for tool in ("rsync", "rrsync") if not shutil.which(tool)]


@unittest.skipIf(NEEDS, f"needs {', '.join(NEEDS)}")
class TwoSides(unittest.TestCase):
    """An active server's data in one temporary directory and a node's root in another."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="backupper-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.data = self.tmp / "srv" / "app"
        self.node_root = self.tmp / "node"
        self.mirror = self.node_root / "main"
        (self.data / "uploads").mkdir(parents=True)
        self.mirror.mkdir(parents=True)
        (self.data / "uploads" / "a.txt").write_text("alpha\n")
        (self.data / "uploads" / "b.bin").write_bytes(os.urandom(200_000))
        hour_ago = time.time() - 3600
        for name in ("a.txt", "b.bin"):
            os.utime(self.data / "uploads" / name, (hour_ago, hour_ago))
        self.database = self.data / "app.db"
        self.writer = sqlite3.connect(self.database)
        self.addCleanup(self.writer.close)
        self.writer.execute("PRAGMA journal_mode=WAL")
        self.writer.execute("CREATE TABLE notes (body TEXT)")
        self.writer.execute("INSERT INTO notes VALUES ('first')")
        self.writer.commit()

        ssh = self.tmp / "ssh"
        ssh.write_text(FAKE_SSH)
        ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)
        os.environ["BACKUPPER_TEST_ROOT"] = str(self.mirror)
        os.environ["BACKUPPER_TEST_DOWN"] = str(self.tmp / "down")
        self.notes = self.tmp / "notified"
        hook = self.tmp / "notify"
        hook.write_text(f'#!/bin/sh\necho "$1: $(cat)" >> {self.notes}\n')
        hook.chmod(0o700)
        self.hook = hook
        self.active_file = self.tmp / "active.toml"
        self.write_active()

    def write_active(self, services: str | None = None) -> None:
        services = services or f"""
            [[service]]
            name = "app"
            paths = ["{self.data}"]

            [[service.database]]
            name = "extra.sql"
            engine = "command"
            command = ["sh", "-c", "echo rows; echo dump complete"]
        """
        self.active_file.write_text(textwrap.dedent(f"""
            name = "main"
            work = "{self.tmp / 'work'}"

            [node]
            host = "node.test"
            key = "{self.tmp / 'key'}"
            known_hosts = "{self.tmp / 'known_hosts'}"
            ssh = ["{self.tmp / 'ssh'}"]

            [notify]
            command = ["{self.hook}"]
        """) + textwrap.dedent(services))
        self.active = load_active(self.active_file)

    def node(self, extra: str = ""):
        path = self.tmp / "node.toml"
        password = self.tmp / "history.key"
        password.write_text("test\n")
        path.write_text(textwrap.dedent(f"""
            root = "{self.node_root}"
            password_file = "{password}"

            [notify]
            command = ["{self.hook}"]

            [[source]]
            name = "main"
            max_age = "30m"
        """) + textwrap.dedent(extra))
        return load_node(path)

    def mirrored(self, relative: str) -> Path:
        return self.mirror / "current" / "app" / "files" / str(self.data).lstrip("/") / relative

    def notified(self) -> str:
        return self.notes.read_text() if self.notes.exists() else ""
