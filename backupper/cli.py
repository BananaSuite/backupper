"""The ``backupper`` command.

On the active server: ``run`` (what the timer calls), ``sync``, ``verify``,
``status``, ``plan`` and ``key``. On the backup node everything is under
``backupper node``.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from . import __version__, active, node
from .capture import find_sqlite, volume_path
from .config import ACTIVE_DEFAULT, NODE_DEFAULT, ConfigError, load_active, load_node
from .services import plan
from .transfer import ssh_argv
from .util import Failed, ago, human, run


def _key(cfg) -> int:
    """Create this server's key, remember the node's host key, and print what the node needs."""
    link = cfg.node
    if not link.key.exists():
        link.key.parent.mkdir(parents=True, exist_ok=True)
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"backupper:{cfg.name}", "-f", str(link.key)])
        print(f"created {link.key}")
    if not link.known_hosts.exists() or not link.known_hosts.read_text().strip():
        found = run(["ssh-keyscan", "-p", str(link.port), "-t", "ed25519", link.host], check=False).stdout
        if not found.strip():
            raise Failed(f"{link.host} did not present a host key on port {link.port}")
        link.known_hosts.write_text(found)
        print("the node's host key, to compare with `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` there:")
        print("  " + run(["ssh-keygen", "-lf", str(link.known_hosts)]).stdout.strip())
    public = Path(str(link.key) + ".pub").read_text().strip()
    print("\nOn the node, as root:\n")
    print(f"  echo '{public}' | backupper node authorize {cfg.name}\n")
    return 0


def _plan(cfg) -> int:
    """Show what a sync would mirror and capture, without sending anything."""
    for table in cfg.services:
        service = plan(table)
        print(f"{service.name}:")
        roots = [(path, "") for path in service.paths if path.exists() or path not in service.optional]
        roots += [(volume_path(volume), f" (volume {volume})") for volume in service.volumes]
        for path, note in roots:
            try:
                path.stat()
            except PermissionError:
                print(f"  {path}{note}: not readable as this user, run as root")
                continue
            except OSError:
                print(f"  MISSING {path}{note}")
                continue
            databases = find_sqlite(path, service.sqlite_extra) if service.sqlite else []
            print(f"  {path}{note}" + (f", {len(databases)} SQLite databases copied safely first" if databases else ""))
            for database in databases:
                print(f"    {database} ({human(database.stat().st_size)})")
        for database in service.databases:
            where = f" in container {database.container}" if database.container else ""
            every = f", at most every {ago(database.every)}" if database.every else ""
            print(f"  {database.engine} dump{where} -> {database.name}{every}")
    return 0


def _check(cfg) -> int:
    """Try the connection to the node."""
    done = run([*ssh_argv(cfg.node), f"{cfg.node.user}@{cfg.node.host}", "true"], check=False, timeout=60)
    # rrsync refuses anything that is not rsync, so being refused by it means the key is accepted.
    accepted = done.returncode == 0 or "rrsync" in done.stderr or "rsync" in done.stderr.lower()
    print(f"{cfg.node.host}: " + ("the key is accepted" if accepted else f"no access: {done.stderr.strip()}"))
    return 0 if accepted else 1


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="backupper", description="Keep a backup node in step with an active server.")
    top.add_argument("--version", action="version", version=__version__)
    top.add_argument("-c", "--config", type=Path, help="configuration file (default: /etc/backupper/active.toml, "
                     "or node.toml for node commands)")
    top.add_argument("-q", "--quiet", action="store_true", help="only print problems")
    commands = top.add_subparsers(dest="command", metavar="command", required=True)
    commands.add_parser("run", help="sync, then the daily content check when it is due (what the timer calls)")
    sync = commands.add_parser("sync", help="capture the databases and mirror every service to the node")
    sync.add_argument("service", nargs="*", help="only these services")
    commands.add_parser("verify", help="compare every file with the node's copy by content")
    commands.add_parser("status", help="how the last sync went")
    commands.add_parser("plan", help="show what would be mirrored and captured")
    commands.add_parser("key", help="create this server's key and print how to authorize it on the node")
    commands.add_parser("check", help="try the connection to the node")

    on_node = commands.add_parser("node", help="commands for the backup node").add_subparsers(
        dest="node_command", metavar="command", required=True)
    on_node.add_parser("init", help="create the node's user, directories and history key (as root)")
    authorize = on_node.add_parser("authorize", help="accept an active server's key, read from standard input")
    authorize.add_argument("source")
    on_node.add_parser("run", help="snapshots, checks and the quiet-server alarm (what the timer calls)")
    on_node.add_parser("status", help="what was received, and how much history there is")
    listing = on_node.add_parser("snapshots", help="list a source's snapshots")
    listing.add_argument("source")
    restore = on_node.add_parser("restore", help="copy a mirror or a snapshot of it somewhere")
    restore.add_argument("source")
    restore.add_argument("--to", required=True, help="a directory, or user@host:/path")
    restore.add_argument("--snapshot", default="current", help="a snapshot id or latest (default: the mirror as it is)")
    restore.add_argument("--service", default="", help="only this service")
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    logging.basicConfig(level=logging.ERROR if args.quiet else logging.INFO, format="%(message)s", stream=sys.stderr)
    try:
        if args.command == "node":
            settings = args.config or NODE_DEFAULT
            cfg = load_node(settings)
            match args.node_command:
                case "init":
                    node.init(cfg, settings)
                case "authorize":
                    node.authorize(cfg, args.source, sys.stdin.read())
                case "run":
                    return node.run_all(cfg)
                case "status":
                    return node.status(cfg)
                case "snapshots":
                    node.snapshots(cfg, args.source)
                case "restore":
                    node.restore(cfg, args.source, args.to, args.snapshot, args.service)
            return 0
        cfg = load_active(args.config or ACTIVE_DEFAULT)
        match args.command:
            case "run":
                return active.run(cfg)
            case "sync":
                report = active.sync(cfg, args.service or None)
                return 1 if report and ("error" in report or any(not r["ok"] for r in report["services"].values())) else 0
            case "verify":
                result = active.verify(cfg)
                return 1 if result and (result["repaired"] or result["errors"]) else 0
            case "status":
                return active.status(cfg)
            case "plan":
                return _plan(cfg)
            case "key":
                return _key(cfg)
            case "check":
                return _check(cfg)
    except (ConfigError, Failed) as error:
        print(f"backupper: {error}", file=sys.stderr)
        return 2
    except PermissionError as error:
        hint = "this user may not do that" if os.geteuid() else "check the owner and mode of that path"
        print(f"backupper: {error} ({hint})", file=sys.stderr)
        return 2
    return 0
