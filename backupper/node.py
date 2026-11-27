"""The backup node's side: keep history of every mirror, check it, and notice when a server goes quiet.

Each active server ("source") has a directory below the node's root::

    <root>/<source>/current/   the mirror the source writes (1:1, through rrsync)
    <root>/<source>/state/     the source's own account of its last run
    <root>/<source>/history/   a restic repository only the node writes

The mirror alone would repeat a deletion or a damaged file within minutes.
History is what a source cannot reach: the node takes a snapshot of the mirror
after every completed sync and restic stores only the pieces that changed.
"""

from __future__ import annotations

import json
import logging
import os
import pwd
import secrets
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

from .capture import is_sqlite
from .config import NODE_DEFAULT, Node, Source
from .notify import Notifier
from .util import Failed, ago, human, lock, read_json, run, stamp, tail, unstamp, write_json

log = logging.getLogger("backupper")
DAY = 86400


def _restic(cfg: Node, source: str, *args: str, timeout: int = 6 * 3600, check: bool = True):
    folder = cfg.root / source
    env = {**os.environ, "RESTIC_REPOSITORY": str(folder / "history"),
           "RESTIC_PASSWORD_FILE": str(cfg.password_file), "RESTIC_CACHE_DIR": str(cfg.root / ".cache" / "restic")}
    return run(["restic", *args], env=env, cwd=folder, timeout=timeout, check=check)


def _source(cfg: Node, name: str) -> Source:
    for source in cfg.sources:
        if source.name == name:
            return source
    raise Failed(f"no [[source]] named {name} in the node's configuration")


def init(cfg: Node, settings: Path = NODE_DEFAULT) -> None:
    """Create the node's user, its directories and the key of the history. Needs root."""
    try:
        account = pwd.getpwnam(cfg.user)
    except KeyError:
        run(["useradd", "--system", "--home-dir", str(cfg.root), "--shell", "/bin/sh", cfg.user])
        account = pwd.getpwnam(cfg.user)
        print(f"created the user {cfg.user}")
    for folder in (cfg.root, cfg.root / ".ssh", *(cfg.root / source.name for source in cfg.sources)):
        folder.mkdir(parents=True, exist_ok=True)
        os.chown(folder, account.pw_uid, account.pw_gid)
        os.chmod(folder, 0o700 if folder.name == ".ssh" else 0o750)
    if not cfg.password_file.exists():
        cfg.password_file.parent.mkdir(parents=True, exist_ok=True)
        cfg.password_file.write_text(secrets.token_urlsafe(32) + "\n")
        print(f"wrote {cfg.password_file}: the history cannot be read without it, so keep a copy somewhere else")
    # The timer runs as the node's user: it reads the settings and the key, and no other user does.
    for private in (settings, cfg.password_file):
        os.chown(private, 0, account.pw_gid)
        os.chmod(private, 0o640)
    for program in ("rsync", "rrsync", "restic"):
        if not shutil.which(program):
            print(f"warning: {program} is not installed")


def authorize(cfg: Node, name: str, public_key: str) -> None:
    """Let the key of source *name* write below its directory, and nothing else. Needs root."""
    _source(cfg, name)
    parts = public_key.split()
    if len(parts) < 2 or not parts[0].startswith(("ssh-", "ecdsa-", "sk-")):
        raise Failed("that is not an SSH public key (one line, as in id_ed25519.pub)")
    rrsync = shutil.which("rrsync")
    if not rrsync:
        raise Failed("rrsync is not installed (it comes with rsync; on some systems in /usr/share/rsync/scripts)")
    account = pwd.getpwnam(cfg.user)
    folder = cfg.root / name
    if not folder.exists():
        folder.mkdir(parents=True, mode=0o750)
        os.chown(folder, account.pw_uid, account.pw_gid)
    line = f'command="{rrsync} -wo {folder}",restrict {parts[0]} {parts[1]} backupper:{name}'
    keys = cfg.root / ".ssh" / "authorized_keys"
    kept = [old for old in (keys.read_text().splitlines() if keys.exists() else [])
            if old.strip() and not old.endswith(f" backupper:{name}")]
    keys.write_text("\n".join([*kept, line]) + "\n")
    os.chown(keys, account.pw_uid, account.pw_gid)
    os.chmod(keys, 0o600)
    print(f"{name} may now send to {folder}")


def _prune_mirror(current: Path, report: dict[str, Any]) -> None:
    """Remove from the mirror what the source no longer sends (a service or a path taken out of its list)."""
    for folder in current.iterdir() if current.exists() else []:
        result = report["services"].get(folder.name)
        if result is None:
            log.info("%s is no longer sent: removing its mirror", folder.name)
            shutil.rmtree(folder)
        elif result.get("ok"):
            roots = [*result.get("roots", []), "db"]
            for base, dirs, files in os.walk(folder):
                inside = Path(base).relative_to(folder).as_posix()
                for name in [*dirs, *files]:
                    place = name if inside == "." else f"{inside}/{name}"
                    if place in roots:
                        if name in dirs:
                            dirs.remove(name)
                    elif not any(root.startswith(place + "/") for root in roots):
                        if name in dirs:
                            shutil.rmtree(Path(base, name))
                            dirs.remove(name)
                        else:
                            Path(base, name).unlink()


def snapshot(cfg: Node, source: Source, memo: dict[str, Any]) -> str | None:
    """Take a snapshot when a sync has completed since the last one; returns its id."""
    folder = cfg.root / source.name
    report = read_json(folder / "state" / "sync.json")
    if not report or "finished" not in report or (folder / "state" / "in-progress").exists():
        return None
    if memo.get("snapshot_of") == report["finished"]:
        return None
    _prune_mirror(folder / "current", report)
    if not (folder / "current").exists():
        return None
    if not (folder / "history" / "config").exists():
        _restic(cfg, source.name, "init")
    done = _restic(cfg, source.name, "backup", "--json", "--quiet", "--tag", "backupper", "--host", source.name,
                   str(folder / "current"))
    summary = next((json.loads(line) for line in reversed(done.stdout.splitlines())
                    if line.startswith("{") and '"summary"' in line), {})
    memo["snapshot_of"] = report["finished"]
    memo["added"] = summary.get("data_added", 0)
    keep = [f"--keep-{period}={count}" for period, count in source.keep.items() if count]
    prune = time.time() - memo.get("pruned", 0) > DAY
    _restic(cfg, source.name, "forget", "--quiet", "--host", source.name, *keep, *(["--prune"] if prune else []))
    if prune:
        memo["pruned"] = time.time()
    log.info("%s: snapshot %s, %s new", source.name, summary.get("snapshot_id", "?")[:8], human(memo["added"]))
    return summary.get("snapshot_id")


def check_databases(folder: Path) -> list[str]:
    """Open every database copy below *folder*; returns what is wrong with them."""
    wrong = []
    for path in sorted(folder.rglob("*")):
        if not path.is_file() or "/db/" not in path.as_posix():
            continue
        if is_sqlite(path):
            try:
                with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as database:
                    answer = database.execute("PRAGMA integrity_check").fetchone()[0]
            except sqlite3.Error as error:
                answer = str(error)
            if answer != "ok":
                wrong.append(f"{path.name}: {answer}")
        elif path.suffix == ".sql":
            with open(path, "rb") as handle:
                handle.seek(max(0, path.stat().st_size - 400))
                if b"ump complete" not in handle.read():
                    wrong.append(f"{path.name}: the dump has no end")
    return wrong


def restore_test(cfg: Node, source: Source) -> list[str]:
    """Restore the databases of the newest snapshot next to the mirror and open them."""
    folder = cfg.root / source.name
    target = folder / "restore-test"
    shutil.rmtree(target, ignore_errors=True)
    try:
        _restic(cfg, source.name, "restore", "latest", "--host", source.name, "--target", str(target),
                "--include", str(folder / "current" / "*" / "db"))
        return check_databases(target)
    finally:
        shutil.rmtree(target, ignore_errors=True)


def tend(cfg: Node, source: Source, notifier: Notifier) -> None:
    """Everything the timer does for one source."""
    folder = cfg.root / source.name
    memo_file = folder / "node.json"
    memo = read_json(memo_file, {}) or {}
    memo.setdefault("since", time.time())
    name = source.name
    try:
        snapshot(cfg, source, memo)
        notifier.fine(f"{name}:history", f"{name}: snapshots work again.")
    except Failed as error:
        notifier.problem(f"{name}:history", f"{name}: no snapshot could be taken: {error}")

    report = read_json(folder / "state" / "sync.json")
    if report and "finished" in report:
        if memo.get("seen") != report["finished"]:
            memo["seen"], memo["seen_at"] = report["finished"], time.time()
        quiet = time.time() - memo["seen_at"]
    else:
        quiet = time.time() - memo["since"]
    if quiet > source.max_age:
        notifier.problem(f"{name}:quiet", f"{name} has not completed a sync for {ago(quiet)} "
                         f"(the limit is {ago(source.max_age)}). Its mirror here is that old.")
    else:
        notifier.fine(f"{name}:quiet", f"{name} is syncing again.")
    failed = {f"{name}:service:{service}": result.get("error", "")
              for service, result in (report or {}).get("services", {}).items() if not result.get("ok")}
    for key, error in failed.items():
        notifier.problem(key, f"{name}: {key.rsplit(':', 1)[1]} is not being backed up: {error}")
    notifier.settle(f"{name}:service:", set(failed), f"{name}: every service is backed up again.")

    if (folder / "history" / "config").exists():
        try:
            if time.time() - memo.get("checked", 0) > cfg.check_every:
                _restic(cfg, name, "check", f"--read-data-subset={cfg.read_subset}")
                memo["checked"] = time.time()
                log.info("%s: the history passes restic's check", name)
            if time.time() - memo.get("restored", 0) > cfg.restore_test_every:
                wrong = restore_test(cfg, source)
                memo["restored"] = time.time()
                if wrong:
                    raise Failed("restored databases do not open: " + "; ".join(wrong[:5]))
                log.info("%s: the databases of the newest snapshot restore and open", name)
            notifier.fine(f"{name}:check", f"{name}: the history checks out again.")
        except Failed as error:
            notifier.problem(f"{name}:check", f"{name}: the history did not pass its check: {error}")
    write_json(memo_file, memo)


def run_all(cfg: Node) -> int:
    notifier = Notifier(cfg.notify, cfg.root / "problems.json")
    with lock(cfg.root / ".lock") as held:
        if not held:
            log.info("another run is still going, nothing done")
            return 0
        for source in cfg.sources:
            try:
                tend(cfg, source, notifier)
            except OSError as error:
                notifier.problem(f"{source.name}:node", f"{source.name}: {error}")
    return 1 if notifier.open else 0


def status(cfg: Node) -> int:
    problems = read_json(cfg.root / "problems.json", {}) or {}
    for source in cfg.sources:
        folder = cfg.root / source.name
        report = read_json(folder / "state" / "sync.json")
        memo = read_json(folder / "node.json", {}) or {}
        if not report:
            print(f"{source.name}: nothing received yet")
            continue
        services = report.get("services", {})
        failed = [name for name, result in services.items() if not result.get("ok")]
        print(f"{source.name}: last sync {ago(time.time() - unstamp(report['finished']))} ago, "
              f"{len(services)} services" + (f", FAILED: {', '.join(failed)}" if failed else ""))
        mirror = run(["du", "-sb", str(folder / "current")], check=False).stdout.split()
        line = f"  mirror {human(int(mirror[0]))}" if mirror else "  no mirror"
        if (folder / "history" / "config").exists():
            stats = json.loads(_restic(cfg, source.name, "stats", "--mode", "raw-data", "--json").stdout)
            count = len(json.loads(_restic(cfg, source.name, "snapshots", "--json").stdout))
            line += f", history {human(stats.get('total_size', 0))} in {count} snapshots"
            if memo.get("checked"):
                line += f", checked {ago(time.time() - memo['checked'])} ago"
        print(line)
    for key, since in problems.items():
        print(f"problem since {stamp(since)}: {key}")
    return 1 if problems else 0


def snapshots(cfg: Node, name: str) -> None:
    _source(cfg, name)
    print(_restic(cfg, name, "snapshots", "--compact").stdout, end="")


def restore(cfg: Node, name: str, to: str, snapshot_id: str = "current", service: str = "") -> None:
    """Copy the mirror, or one snapshot of it, to a directory or to ``user@host:/path``.

    On the node the files belong to the node's user and their real owners
    and permissions are kept in extended attributes. Sent to a server as
    root, or copied locally by root, they get their real owners back.
    """
    _source(cfg, name)
    folder = cfg.root / name
    staged = None
    if snapshot_id == "current":
        origin = folder / "current"
    else:
        staged = folder / f"restore-{snapshot_id}"
        include = folder / "current" / service if service else folder / "current"
        _restic(cfg, name, "restore", snapshot_id, "--target", str(staged), "--include", str(include))
        origin = staged / (folder / "current").relative_to("/")
    if service:
        origin = origin / service
    if not origin.is_dir():
        raise Failed(f"{origin} does not exist: nothing to restore")
    argv = ["rsync", "-aH", "--numeric-ids", "--stats"]
    if ":" in to:
        argv.append("--fake-super")
    elif os.geteuid() == 0:
        argv += ["--fake-super", "-M--super"]
    else:
        argv.append("-X")
        print("not root: owners and permissions stay recorded in extended attributes")
    try:
        done = run([*argv, f"{origin}/", to.rstrip("/") + "/"], check=False, timeout=24 * 3600)
        if done.returncode not in (0, 24):
            raise Failed(f"rsync failed ({done.returncode}): {tail(done.stderr)}")
    finally:
        if staged:
            shutil.rmtree(staged, ignore_errors=True)
    print(f"restored {name}{'/' + service if service else ''} ({snapshot_id}) to {to}")
