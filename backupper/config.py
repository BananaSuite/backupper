"""The two configuration files: ``active.toml`` on the server in use, ``node.toml`` on the backup node.

Both are read with the standard library's TOML parser. Unknown keys are
errors, so a typo does not silently leave something out of the backup.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .util import duration

ACTIVE_DEFAULT = Path("/etc/backupper/active.toml")
NODE_DEFAULT = Path("/etc/backupper/node.toml")
KEEP_DEFAULT = {"last": 6, "hourly": 48, "daily": 14, "weekly": 8, "monthly": 12}


class ConfigError(Exception):
    pass


@dataclass
class Link:
    host: str
    user: str = "backupper"
    port: int = 22
    key: Path = Path("/etc/backupper/id_ed25519")
    known_hosts: Path = Path("/etc/backupper/known_hosts")
    path: str = ""
    ssh: list[str] = field(default_factory=lambda: ["ssh"])
    bwlimit: int = 0


@dataclass
class Active:
    name: str
    node: Link
    work: Path
    services: list[dict[str, Any]]
    notify: dict[str, Any]
    verify_hour: int = 0


@dataclass
class Source:
    name: str
    max_age: int
    keep: dict[str, int]


@dataclass
class Node:
    root: Path
    user: str
    password_file: Path
    sources: list[Source]
    notify: dict[str, Any]
    check_every: int
    restore_test_every: int
    read_subset: str


def _read(path: Path) -> dict[str, Any]:
    try:
        with open(path, "rb") as handle:
            return tomllib.load(handle)
    except FileNotFoundError:
        raise ConfigError(f"{path} does not exist") from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{path}: {error}") from None


def _take(table: dict[str, Any], where: str, allowed: dict[str, type | tuple[type, ...]]) -> dict[str, Any]:
    """Check *table* against the keys it may have and their types."""
    for key, value in table.items():
        if key not in allowed:
            raise ConfigError(f"{where}: unknown setting {key!r} (known: {', '.join(sorted(allowed))})")
        if not isinstance(value, allowed[key]) or isinstance(value, bool) and allowed[key] is int:
            raise ConfigError(f"{where}: {key} has the wrong type")
    return table


def _name(value: Any, where: str) -> str:
    text = str(value or "")
    if not text or not all(ch.isalnum() or ch in "-_." for ch in text) or text.startswith("."):
        raise ConfigError(f"{where}: {text!r} is not a usable name (letters, digits, - _ .)")
    return text


def load_active(path: Path = ACTIVE_DEFAULT) -> Active:
    data = _take(_read(path), str(path), {"name": str, "work": str, "verify_hour": int, "node": dict,
                                           "notify": dict, "service": list})
    link = _take(dict(data.get("node") or {}), "[node]", {"host": str, "user": str, "port": int, "key": str,
                                                          "known_hosts": str, "path": str, "ssh": list,
                                                          "bwlimit": int})
    if not link.get("host"):
        raise ConfigError(f"{path}: [node] needs host, the backup node's address")
    for key in ("key", "known_hosts"):
        if key in link:
            link[key] = Path(link[key])
    services = data.get("service") or []
    if not services:
        raise ConfigError(f"{path}: no [[service]] to back up")
    names = [_name(table.get("name"), "[[service]] name") for table in services]
    if len(set(names)) != len(names):
        raise ConfigError(f"{path}: two services have the same name")
    hour = data.get("verify_hour", 0)
    if not 0 <= hour <= 23:
        raise ConfigError(f"{path}: verify_hour is an hour from 0 to 23")
    return Active(name=_name(data.get("name"), "name"), node=Link(**link),
                  work=Path(data.get("work", "/var/lib/backupper")), services=services,
                  notify=data.get("notify") or {}, verify_hour=hour)


def load_node(path: Path = NODE_DEFAULT) -> Node:
    data = _take(_read(path), str(path), {"root": str, "user": str, "password_file": str, "check_every": (str, int),
                                           "restore_test_every": (str, int), "read_subset": str, "notify": dict,
                                           "source": list})
    sources = []
    for table in data.get("source") or []:
        _take(table, "[[source]]", {"name": str, "max_age": (str, int), "keep": dict})
        keep = {**KEEP_DEFAULT, **(table.get("keep") or {})}
        for key, count in keep.items():
            if key not in KEEP_DEFAULT or not isinstance(count, int) or count < 0:
                raise ConfigError(f"[[source]] keep: {key} must be one of {', '.join(KEEP_DEFAULT)} with a count")
        sources.append(Source(_name(table.get("name"), "[[source]] name"),
                              _duration(table.get("max_age", "30m"), "max_age"), keep))
    if len({source.name for source in sources}) != len(sources):
        raise ConfigError(f"{path}: two sources have the same name")
    return Node(root=Path(data.get("root", "/srv/backupper")), user=data.get("user", "backupper"),
                password_file=Path(data.get("password_file", "/etc/backupper/history.key")), sources=sources,
                notify=data.get("notify") or {}, check_every=_duration(data.get("check_every", "7d"), "check_every"),
                restore_test_every=_duration(data.get("restore_test_every", "30d"), "restore_test_every"),
                read_subset=data.get("read_subset", "10%"))


def _duration(value: Any, name: str) -> int:
    try:
        return duration(value, name)
    except ValueError as error:
        raise ConfigError(str(error)) from None
