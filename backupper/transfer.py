"""Sending to the node with rsync over SSH.

rsync compares both sides and sends only the parts of a file that differ. A
file replaces the node's copy once it has arrived whole and its checksum
matches. On the node the key is tied to ``rrsync``, so it can write below one
directory and do nothing else; ownership and permissions are kept in extended
attributes (``--fake-super``), because the node's user is not root.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from .config import Link
from .util import Failed, run, tail

# 24: files vanished while rsync was reading them, which a live server does all the time.
ACCEPTED = (0, 24)
STATS = {"files": r"Number of regular files transferred: ([\d,.]+)",
         "size": r"Total file size: ([\d,.]+)",
         "changed": r"Total transferred file size: ([\d,.]+)",
         "sent": r"Total bytes sent: ([\d,.]+)"}


@dataclass
class Sent:
    files: int = 0
    size: int = 0
    changed: int = 0
    sent: int = 0
    differing: list[str] = field(default_factory=list)

    def add(self, other: "Sent") -> None:
        self.files += other.files
        self.size += other.size
        self.changed += other.changed
        self.sent += other.sent
        self.differing += other.differing


def ssh_argv(link: Link) -> list[str]:
    return [*link.ssh, "-i", str(link.key), "-p", str(link.port), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", f"UserKnownHostsFile={link.known_hosts}", "-o", "StrictHostKeyChecking=yes",
            "-o", "ServerAliveInterval=30", "-o", "ConnectTimeout=20"]


def remote(link: Link, relative: str) -> str:
    path = "/".join(part for part in (link.path.rstrip("/"), relative.strip("/")) if part)
    return f"{link.user}@{link.host}:{path}"


def push(link: Link, source: Path, relative: str, *, exclude: tuple[str, ...] | list[str] = (), delete: bool = True,
         checksum: bool = False, dry_run: bool = False, only: list[str] | None = None,
         timeout: int = 6 * 3600) -> Sent:
    """Mirror *source* (a directory, or one file into a directory) to *relative* on the node.

    With *only*, just those files of the directory are looked at, and nothing is deleted.
    """
    argv = ["rsync", "-aH", "--numeric-ids", "--mkpath", "--partial-dir=.backupper-partial", "--timeout=600",
            "--stats", "-M--fake-super", "-e", shlex.join(ssh_argv(link))]
    if source.is_dir():
        if only is not None:
            argv += ["--from0", "--files-from=-"]
        elif delete:
            argv += ["--delete", "--delete-excluded"]
        argv += [f"--exclude={rule}" for rule in exclude]
    if checksum:
        argv.append("--checksum")
    if dry_run:
        argv += ["--dry-run", "--itemize-changes"]
    if link.bwlimit:
        argv.append(f"--bwlimit={link.bwlimit}")
    argv += [f"{source}/" if source.is_dir() else str(source), remote(link, relative) + "/"]
    done = run(argv, check=False, timeout=timeout, stdin="\0".join(only) if only is not None else None)
    if done.returncode not in ACCEPTED:
        raise Failed(f"rsync of {source} failed ({done.returncode}): {tail(done.stderr)}")
    result = Sent()
    for key, pattern in STATS.items():
        match = re.search(pattern, done.stdout)
        if match:
            setattr(result, key, int(re.sub(r"\D", "", match.group(1))))
    if dry_run:
        # "<f" starts the line of every file rsync would send.
        result.differing = [line.split(" ", 1)[1] for line in done.stdout.splitlines() if line.startswith("<f")]
    return result
