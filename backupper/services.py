"""What a ``[[service]]`` table means: the directories to mirror and the databases to capture first.

A service of type ``generic`` lists everything itself. The other types only
fill in where a BananaSuite application, a Matrix homeserver or the host keeps
its data, and accept the same settings on top.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import ConfigError, _take
from .util import duration

ENGINES = ("postgres", "mariadb", "command")
SETTINGS = {"name": str, "type": str, "paths": list, "volumes": list, "exclude": list, "sqlite": (str, list),
            "database": list, "root": str, "data": str, "config": str, "volume": str, "packages": bool}


@dataclass
class Database:
    name: str
    engine: str
    container: str = ""
    user: str = ""
    database: str = ""
    password_env: str = ""
    command: list[str] = field(default_factory=list)
    every: int = 0


@dataclass
class Plan:
    name: str
    paths: list[Path] = field(default_factory=list)
    optional: list[Path] = field(default_factory=list)
    volumes: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    sqlite: bool = True
    sqlite_extra: list[str] = field(default_factory=list)
    databases: list[Database] = field(default_factory=list)


def _bananawiki(table: dict[str, Any]) -> dict[str, Any]:
    root = Path(table.get("root", "/opt/bananawiki"))
    # releases/, repository.git/ and staging/ come back with a reinstall; backups/ are the updater's own packages.
    return {"paths": [str(root / "data"), str(root / "config")]}


def _bananachat(table: dict[str, Any]) -> dict[str, Any]:
    root = Path(table.get("root", "/opt/bananachat"))
    return {"paths": [str(root / "data"), str(root / "config")]}


def _bananagit(table: dict[str, Any]) -> dict[str, Any]:
    if table.get("volume"):
        return {"volumes": [table["volume"]]}
    return {"paths": [table.get("data", "/var/lib/bananagit")], "optional": [table.get("config", "/etc/bananagit")]}


def _matrix(table: dict[str, Any]) -> dict[str, Any]:
    if table.get("volume"):
        return {"volumes": [table["volume"]]}
    # Synapse's media store, signing key and homeserver.yaml usually share one directory.
    return {"paths": [table.get("data", "/var/lib/matrix-synapse")],
            "optional": [table.get("config", "/etc/matrix-synapse")]}


def _host(table: dict[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = {"paths": ["/etc"], "optional": ["/var/spool/cron"]}
    if table.get("packages", True):
        found["database"] = [{"name": "packages.txt", "engine": "command",
                              "command": ["sh", "-c", "dpkg --get-selections 2>/dev/null || rpm -qa | sort"],
                              "every": "1d"}]
    return found


TYPES = {"generic": lambda table: {}, "bananawiki": _bananawiki, "bananachat": _bananachat, "bananagit": _bananagit,
         "matrix": _matrix, "host": _host}


def plan(table: dict[str, Any]) -> Plan:
    name = table.get("name", "?")
    where = f"service {name}"
    _take(table, where, SETTINGS)
    kind = table.get("type", "generic")
    if kind not in TYPES:
        raise ConfigError(f"{where}: unknown type {kind!r} (known: {', '.join(TYPES)})")
    base = TYPES[kind](table)
    result = Plan(name=name)
    for text in [*base.get("paths", []), *base.get("optional", []), *table.get("paths", [])]:
        path = Path(str(text))
        if not path.is_absolute():
            raise ConfigError(f"{where}: {text} is not an absolute path")
        if path not in result.paths:
            result.paths.append(path)
    # A type's optional directories are skipped when the installation does not have them.
    result.optional = [Path(str(text)) for text in base.get("optional", [])]
    result.volumes = [str(volume) for volume in [*base.get("volumes", []), *table.get("volumes", [])]]
    result.exclude = [str(rule) for rule in [*base.get("exclude", []), *table.get("exclude", [])]]
    sqlite = table.get("sqlite", "auto")
    if isinstance(sqlite, list):
        result.sqlite_extra = [str(rule) for rule in sqlite]
    elif sqlite not in ("auto", "off"):
        raise ConfigError(f'{where}: sqlite is "auto", "off" or a list of file names')
    result.sqlite = sqlite != "off"
    for entry in [*base.get("database", []), *table.get("database", [])]:
        result.databases.append(_database(entry, where))
    names = [database.name for database in result.databases]
    if len(set(names)) != len(names):
        raise ConfigError(f"{where}: two databases write the same file")
    if not result.paths and not result.volumes and not result.databases:
        raise ConfigError(f"{where}: nothing to back up (no paths, volumes or database)")
    return result


def _database(entry: dict[str, Any], where: str) -> Database:
    _take(entry, f"{where} database", {"name": str, "engine": str, "container": str, "user": str, "database": str,
                                        "password_env": str, "command": list, "every": (str, int)})
    engine = entry.get("engine", "")
    if engine not in ENGINES:
        raise ConfigError(f"{where}: database engine {engine!r} is not one of {', '.join(ENGINES)}")
    for key in ("container", "user", "database", "password_env"):
        if not re.fullmatch(r"[A-Za-z0-9_.-]*", entry.get(key, "")):
            raise ConfigError(f"{where}: database {key} may only hold letters, digits and - _ .")
    if engine == "command" and not entry.get("command"):
        raise ConfigError(f"{where}: a command database needs command, a program whose output is the dump")
    name = entry.get("name") or f"{entry.get('container') or engine}{'-' + entry['database'] if entry.get('database') else ''}.sql"
    if "/" in name or name.startswith("."):
        raise ConfigError(f"{where}: {name!r} is not a file name")
    try:
        every = duration(entry.get("every", 0), "every")
    except ValueError as error:
        raise ConfigError(f"{where}: {error}") from None
    return Database(name=name, engine=engine, container=entry.get("container", ""), user=entry.get("user", ""),
                    database=entry.get("database", ""), password_env=entry.get("password_env", ""),
                    command=[str(part) for part in entry.get("command", [])], every=every)
