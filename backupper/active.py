"""The active server's side: capture the databases, mirror every service to the node, say how it went.

A run that finds nothing changed copies nothing: unchanged SQLite databases
are not copied again and rsync skips files whose size and time are the same.
Once a day ``verify`` compares the content of every file with the node's copy
instead of trusting size and time.

The node learns about a run from two small files in ``state/``:
``in-progress`` while it lasts, and ``sync.json`` with the result at the end.
"""

from __future__ import annotations

import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any

from . import __version__
from .capture import SIDECARS, copy_sqlite, dump, find_sqlite, fingerprint, volume_path
from .config import Active
from .notify import Notifier
from .services import Plan, plan
from .transfer import Sent, push
from .util import Failed, ago, human, lock, read_json, stamp, unstamp, write_json

log = logging.getLogger("backupper")


def _roots(service: Plan) -> list[tuple[Path, str]]:
    """What is mirrored for a service: (local path, place below ``current/<service>/`` on the node)."""
    found = []
    for path in service.paths:
        if not path.exists():
            if path in service.optional:
                continue
            raise Failed(f"{path} does not exist")
        found.append((path, f"files/{str(path).lstrip('/')}"))
    for volume in service.volumes:
        found.append((volume_path(volume), f"volumes/{volume}"))
    return found


def _databases(service: Plan, roots: list[tuple[Path, str]]) -> dict[Path, list[Path]]:
    if not service.sqlite:
        return {root: [] for root, _place in roots}
    return {root: find_sqlite(root, service.sqlite_extra) for root, _place in roots}


def _skip(found: dict[Path, list[Path]]) -> dict[Path, list[str]]:
    """What rsync leaves out of each root: live SQLite files, which travel as copies instead."""
    skip = {}
    for root, databases in found.items():
        if root.is_dir():
            skip[root] = ["/" + str(database.relative_to(root)) + suffix
                          for database in databases for suffix in ("", *SIDECARS)]
        else:
            skip[root] = ["*"] if databases else []  # the path is the database itself
    return skip


def _seen(path: Path) -> tuple[int, int]:
    """What rsync goes by to call a file unchanged: its size and its time in whole seconds."""
    try:
        info = path.stat()
        return info.st_size, int(info.st_mtime)
    except OSError:
        return -1, -1


def _capture(cfg: Active, service: Plan, found: dict[Path, list[Path]]) -> tuple[list[dict], list[str]]:
    """Refresh the copies of the service's databases in the work directory.

    Returns what was done, and the copies rsync would wrongly take for unchanged.
    """
    folder = cfg.work / "db" / service.name
    marks_file = cfg.work / "marks" / f"{service.name}.json"
    old = read_json(marks_file, {}) or {}
    marks: dict[str, Any] = {}
    done, kept, alike = [], set(), []
    for database in (database for databases in found.values() for database in databases):
        target = folder / "sqlite" / str(database).lstrip("/")
        kept.add(target)
        mark = fingerprint(database)
        fresh = old.get(str(database)) != mark or not target.exists()
        before = _seen(target)
        if fresh:
            copy_sqlite(database, target)
        marks[str(database)] = mark
        done.append({"name": str(database), "size": target.stat().st_size, "fresh": fresh})
        if fresh and _seen(target) == before:
            alike.append(str(target.relative_to(folder)))
    for database in service.databases:
        target = folder / database.name
        kept.add(target)
        key = f"dump:{database.name}"
        fresh = not (database.every and target.exists() and time.time() - old.get(key, 0) < database.every)
        before = _seen(target)
        if fresh:
            dump(database, target)
        marks[key] = time.time() if fresh else old[key]
        done.append({"name": database.name, "size": target.stat().st_size, "fresh": fresh})
        if fresh and _seen(target) == before:
            alike.append(database.name)
    if folder.exists():
        for path in sorted(folder.rglob("*"), reverse=True):
            if path.is_file() and path not in kept:
                path.unlink()  # a database that is gone, or no longer listed
            elif path.is_dir() and not any(path.iterdir()):
                path.rmdir()
    write_json(marks_file, marks)
    return done, alike


def _written_since(root: Path, moment: float) -> list[str]:
    found = []
    for folder, _dirs, files in os.walk(root):
        for name in files:
            path = os.path.join(folder, name)
            try:
                if os.lstat(path).st_mtime >= moment:
                    found.append(os.path.relpath(path, root))
            except OSError:
                pass
    return found


def _mirror(cfg: Active, service: Plan, roots: list[tuple[Path, str]], skip: dict[Path, list[str]], *,
            checksum: bool = False, dry_run: bool = False, since: float = 0, alike: list[str] | None = None) -> Sent:
    total = Sent()
    base = f"current/{service.name}"
    for root, place in roots:
        if skip[root] == ["*"]:
            continue
        where = place if root.is_dir() else place.rsplit("/", 1)[0]
        rules = [*service.exclude, *skip[root]]
        sent = push(cfg.node, root, f"{base}/{where}", exclude=rules, checksum=checksum, dry_run=dry_run)
        if since and root.is_dir() and not checksum:
            # rsync takes a file for unchanged when its size and its time, to the second, are the same. A file
            # written twice within one second can slip through that, so whatever was written since the previous
            # run began is compared by content.
            recent = _written_since(root, since - 2)
            if recent:
                sent.add(push(cfg.node, root, f"{base}/{where}", exclude=rules, checksum=True, only=recent))
        prefix = f"{place}/" if root.is_dir() else f"{where}/"
        sent.differing = [prefix + name for name in sent.differing]
        total.add(sent)
    folder = cfg.work / "db" / service.name
    if folder.exists():
        sent = push(cfg.node, folder, f"{base}/db", checksum=checksum, dry_run=dry_run)
        if alike:
            sent.add(push(cfg.node, folder, f"{base}/db", checksum=True, only=alike))
        sent.differing = ["db/" + name for name in sent.differing]
        total.add(sent)
    return total


def _local(cfg: Active, service: Plan, roots: list[tuple[Path, str]], name: str) -> Path:
    """The local file behind a name reported for the node's side."""
    if name.startswith("db/"):
        return cfg.work / "db" / service.name / name[3:]
    for root, place in roots:
        if root.is_dir() and name.startswith(place + "/"):
            return root / name[len(place) + 1:]
        if not root.is_dir() and name == place:
            return root
    return Path("/nonexistent")


def _private(cfg: Active) -> None:
    """The work directory holds a copy of every database: only its owner may look inside."""
    cfg.work.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg.work, 0o700)


def _notifier(cfg: Active) -> Notifier:
    return Notifier(cfg.notify, cfg.work / "problems.json", cfg.name)


def sync(cfg: Active, only: list[str] | None = None) -> dict[str, Any] | None:
    """One run. Returns the report, or None when another run holds the lock."""
    plans = [plan(table) for table in cfg.services]
    state = cfg.work / "state"
    notifier = _notifier(cfg)
    _private(cfg)
    with lock(cfg.work / "lock") as held:
        if not held:
            log.info("another run is still going, nothing done")
            return None
        started = time.time()
        last = read_json(state / "sync.json", {}) or {}
        previous = last.get("services", {})
        since = unstamp(last["started"]) if last.get("started") else 0
        report: dict[str, Any] = {"source": cfg.name, "version": __version__, "started": stamp(started),
                                  "services": {}}
        write_json(state / "in-progress", {"started": report["started"]})
        try:
            push(cfg.node, state, "state")
        except Failed as error:
            notifier.problem("node", f"The backup node {cfg.node.host} cannot be reached: {error}")
            (state / "in-progress").unlink(missing_ok=True)
            return {**report, "error": str(error)}
        notifier.fine("node", f"The backup node {cfg.node.host} answers again.")
        for service in plans:
            if only and service.name not in only:
                if service.name in previous:
                    report["services"][service.name] = previous[service.name]
                continue
            began = time.time()
            try:
                roots = _roots(service)
                found = _databases(service, roots)
                databases, alike = _capture(cfg, service, found)
                sent = _mirror(cfg, service, roots, _skip(found), since=since, alike=alike)
                result = {"ok": True, "files": sent.files, "size": sent.size, "changed": sent.changed,
                          "sent": sent.sent, "databases": databases, "roots": [place for _root, place in roots]}
                notifier.fine(f"service:{service.name}", f"{service.name} is backed up again.")
                log.info("%s: %d files changed (%s), %s sent, %s in total", service.name, sent.files,
                         human(sent.changed), human(sent.sent), human(sent.size))
            except (Failed, OSError) as error:
                result = {"ok": False, "error": str(error)}
                notifier.problem(f"service:{service.name}", f"{service.name} was not backed up: {error}")
            result["seconds"] = round(time.time() - began, 1)
            result["at"] = stamp()
            report["services"][service.name] = result
        report["finished"] = stamp()
        report["seconds"] = round(time.time() - started, 1)
        (state / "in-progress").unlink(missing_ok=True)
        write_json(state / "sync.json", report)
        try:
            push(cfg.node, state, "state")
        except Failed as error:
            notifier.problem("node", f"The result could not be sent to {cfg.node.host}: {error}")
            report["error"] = str(error)
        return report


def verify(cfg: Active) -> dict[str, Any] | None:
    """Compare every mirrored file with the node's copy by content, and send again what differs."""
    plans = [plan(table) for table in cfg.services]
    state = cfg.work / "state"
    notifier = _notifier(cfg)
    _private(cfg)
    with lock(cfg.work / "lock") as held:
        if not held:
            log.info("another run is still going, nothing verified")
            return None
        last = read_json(state / "sync.json", {}) or {}
        since = unstamp(last["started"]) if last else 0
        started = time.time()
        wrong: list[str] = []
        errors: list[str] = []
        size = 0
        for service in plans:
            try:
                roots = _roots(service)
                skip = _skip(_databases(service, roots))  # the copies of the last sync are compared as they are
                seen = _mirror(cfg, service, roots, skip, checksum=True, dry_run=True)
                size += seen.size
                # A file written since the last sync started differs for an honest reason.
                stale = [name for name in seen.differing
                         if _mtime(_local(cfg, service, roots, name)) < since]
                if stale:
                    wrong += [f"{service.name}/{name}" for name in stale]
                    _mirror(cfg, service, roots, skip, checksum=True)
            except (Failed, OSError) as error:
                errors.append(f"{service.name}: {error}")
        result = {"started": stamp(started), "finished": stamp(), "day": time.strftime("%Y-%m-%d"), "size": size,
                  "repaired": len(wrong), "files": wrong[:50], "errors": errors}
        write_json(state / "verify.json", result)
        if wrong or errors:
            notifier.problem("verify", "The content check found differences between this server and the node: "
                             f"{len(wrong)} files sent again"
                             + (f" ({', '.join(wrong[:5])})" if wrong else "")
                             + (f"; not checked: {'; '.join(errors)}" if errors else "") + ".")
        else:
            notifier.fine("verify", "The content check passes again.")
            log.info("verify: %s compared, all the same", human(size))
        try:
            push(cfg.node, state, "state")
        except Failed as error:
            log.error("the verify result could not be sent: %s", error)
        return result


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def run(cfg: Active) -> int:
    """What the timer calls: a sync, and the daily content check when it is due."""
    report = sync(cfg)
    if report is None:
        return 0
    failed = "error" in report or any(not result["ok"] for result in report["services"].values())
    last = read_json(cfg.work / "state" / "verify.json", {}) or {}
    now = time.localtime()
    today = time.strftime("%Y-%m-%d", now)
    if not failed and now.tm_hour >= cfg.verify_hour and last.get("day") != today:
        result = verify(cfg)
        if result is not None:
            failed = bool(result["repaired"] or result["errors"])
    return 1 if failed else 0


def status(cfg: Active) -> int:
    state = cfg.work / "state"
    report = read_json(state / "sync.json")
    if not report:
        print("No sync has finished yet.")
        return 1
    finished = unstamp(report["finished"])
    print(f"{cfg.name} -> {cfg.node.host}: last sync {ago(time.time() - finished)} ago, took {report['seconds']}s")
    bad = False
    for name, result in report["services"].items():
        if result["ok"]:
            print(f"  {name}: {human(result['size'])}, {result['files']} files changed, {human(result['sent'])} sent, "
                  f"{len(result['databases'])} databases")
        else:
            bad = True
            print(f"  {name}: FAILED: {result['error']}")
    check = read_json(state / "verify.json")
    if check:
        print(f"content check: {check['finished']}, {human(check['size'])} compared, {check['repaired']} files sent again")
    used = sum(path.stat().st_size for path in (cfg.work / "db").rglob("*") if path.is_file()) \
        if (cfg.work / "db").exists() else 0
    free = shutil.disk_usage(cfg.work).free
    print(f"database copies kept here: {human(used)} ({human(free)} free)")
    return 1 if bad else 0
