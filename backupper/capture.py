"""Consistent copies of databases, taken on the active server before anything is sent.

A database file copied while its server writes to it is not a backup. SQLite
files are copied through SQLite's own backup interface, PostgreSQL and
MariaDB are dumped with their own tools, and anything else can be captured by
a command. Every copy lands in the work directory under a temporary name and
replaces the previous one only when it is complete.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path

from .services import Database
from .util import Failed, tail

SQLITE_MAGIC = b"SQLite format 3\x00"
SQLITE_SUFFIXES = (".db", ".sqlite", ".sqlite3")
SIDECARS = ("-wal", "-shm", "-journal")
ENDINGS = {"postgres": b"database dump complete", "postgres-all": b"database cluster dump complete",
           "mariadb": b"-- Dump completed"}
DOCKER = "docker"
# Run where the server runs, so the password comes from its own environment and is in no file of ours. With
# nothing set in the configuration this follows the official images: root when a root password is defined,
# otherwise the image's own user and its one database.
MARIADB = """\
tool=$(command -v mariadb-dump || command -v mysqldump) || exit 127
user='{user}'; variable='{variable}'; database='{database}'
if [ -n "$variable" ]; then eval "password=\\$$variable"
else password="${{MARIADB_ROOT_PASSWORD:-$MYSQL_ROOT_PASSWORD}}"
  if [ -z "$password" ] && [ -z "$user" ]; then
    user="${{MARIADB_USER:-$MYSQL_USER}}"; password="${{MARIADB_PASSWORD:-$MYSQL_PASSWORD}}"
    database="${{database:-${{MARIADB_DATABASE:-$MYSQL_DATABASE}}}}"
  fi
fi
if [ -n "$database" ]; then set -- --databases "$database"; else set -- --all-databases --routines --events; fi
exec "$tool" --single-transaction --quick -u"${{user:-root}}" ${{password:+-p"$password"}} "$@"
"""


def is_sqlite(path: Path) -> bool:
    try:
        with open(path, "rb") as handle:
            return handle.read(16) == SQLITE_MAGIC
    except OSError:
        return False


def find_sqlite(root: Path, extra: list[str] | None = None) -> list[Path]:
    """SQLite databases under *root*: files named like one (or listed in *extra*) that start like one."""
    wanted = set(extra or [])
    if root.is_file():
        return [root] if is_sqlite(root) and (root.suffix in SQLITE_SUFFIXES or root.name in wanted) else []
    found = []
    for folder, _dirs, files in os.walk(root):
        for name in files:
            if name.endswith(SQLITE_SUFFIXES) or name in wanted:
                path = Path(folder, name)
                if not path.is_symlink() and is_sqlite(path):
                    found.append(path)
    return sorted(found)


def fingerprint(path: Path) -> list[int]:
    """Size and time of a database and its write-ahead log: it changed when this changed."""
    values = []
    for candidate in (path, Path(str(path) + "-wal")):
        try:
            info = candidate.stat()
            values += [info.st_size, info.st_mtime_ns]
        except OSError:
            values += [0, 0]
    return values


def copy_sqlite(source: Path, target: Path) -> int:
    """Copy *source* as one consistent database and check it; returns its size."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    partial.unlink(missing_ok=True)
    try:
        live = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
        try:
            copy = sqlite3.connect(partial)
            try:
                live.backup(copy)
                answer = copy.execute("PRAGMA quick_check").fetchone()
            finally:
                copy.close()
        finally:
            live.close()
    except sqlite3.Error as error:
        partial.unlink(missing_ok=True)
        raise Failed(f"{source}: {error}") from None
    if not answer or answer[0] != "ok":
        partial.unlink(missing_ok=True)
        raise Failed(f"{source}: the copy does not pass SQLite's check ({answer[0] if answer else 'no answer'})")
    os.replace(partial, target)
    return target.stat().st_size


def dump_command(database: Database) -> tuple[list[str], bytes]:
    """The program that writes the dump to its output, and how a complete dump ends."""
    inside = [DOCKER, "exec", database.container] if database.container else []
    if database.engine == "postgres":
        user = ["-U", database.user] if database.user else []
        if database.database:
            return [*inside, "pg_dump", *user, database.database], ENDINGS["postgres"]
        return [*inside, "pg_dumpall", *user], ENDINGS["postgres-all"]
    if database.engine == "mariadb":
        script = MARIADB.format(user=database.user, variable=database.password_env, database=database.database)
        return [*inside, "sh", "-c", script], ENDINGS["mariadb"]
    return list(database.command), b""


def dump(database: Database, target: Path) -> int:
    """Write *database* to *target*; the old file stays when the dump fails or is cut short."""
    argv, ending = dump_command(database)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    try:
        with open(partial, "wb") as out:
            done = subprocess.run(argv, stdout=out, stderr=subprocess.PIPE, check=False, timeout=3600)
        if done.returncode != 0:
            raise Failed(f"{database.name}: {argv[0]} failed ({done.returncode}): "
                         f"{tail(done.stderr.decode(errors='replace'))}")
        size = partial.stat().st_size
        if size == 0:
            raise Failed(f"{database.name}: the dump is empty")
        if ending:
            with open(partial, "rb") as written:
                written.seek(max(0, size - 400))
                if ending not in written.read():
                    raise Failed(f"{database.name}: the dump is cut short")
        os.replace(partial, target)
        return size
    except FileNotFoundError:
        raise Failed(f"{database.name}: {argv[0]} is not installed") from None
    except subprocess.TimeoutExpired:
        raise Failed(f"{database.name}: the dump did not finish within an hour") from None
    finally:
        partial.unlink(missing_ok=True)


def volume_path(name: str) -> Path:
    """Where Docker keeps the files of volume *name*."""
    try:
        done = subprocess.run([DOCKER, "volume", "inspect", "-f", "{{.Mountpoint}}", name], capture_output=True,
                              text=True, check=False, timeout=30)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        raise Failed(f"volume {name}: docker did not answer") from None
    if done.returncode != 0 or not done.stdout.strip():
        raise Failed(f"volume {name}: {tail(done.stderr)}")
    return Path(done.stdout.strip())
