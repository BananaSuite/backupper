# Configuration

Both files are TOML. A setting backupper does not know is an error, so a typo cannot quietly leave something out.

## Active server: `/etc/backupper/active.toml`

| Setting | Default | |
|---|---|---|
| `name` | | What the node calls this server; the node needs a `[[source]]` with the same name. |
| `work` | `/var/lib/backupper` | Where database copies and the state of the last run are kept. |
| `verify_hour` | `0` | The hour of the day (0-23, local time) after which the daily content check runs. |

### `[node]`

| Setting | Default | |
|---|---|---|
| `host` | | The node's address. |
| `user` | `backupper` | The node's user. |
| `port` | `22` | |
| `key` | `/etc/backupper/id_ed25519` | This server's private key. `backupper key` creates it. |
| `known_hosts` | `/etc/backupper/known_hosts` | The node's host key. `backupper key` fills it on first use; a different key later is refused. |
| `bwlimit` | `0` | Upload limit in KiB per second; 0 for none. |
| `path` | | A directory to prepend on the node. Leave empty with the usual `rrsync` setup. |
| `ssh` | `["ssh"]` | The ssh program and any leading arguments. |

### `[[service]]`

| Setting | |
|---|---|
| `name` | Letters, digits, `-`, `_`, `.`. The directory name on the node. |
| `type` | `generic` (default), `bananawiki`, `bananachat`, `bananagit`, `matrix`, `host`. |
| `paths` | Absolute paths of directories or single files to mirror, in addition to the type's own. |
| `volumes` | Docker volumes to mirror. |
| `exclude` | rsync patterns left out of every path of the service. A leading `/` anchors at the path's top. |
| `sqlite` | `"auto"` (default): every file named `*.db`, `*.sqlite` or `*.sqlite3` that is a SQLite database is copied safely. `"off"`: files are mirrored as they are. A list of file names: those count as well. |
| `root` | `bananawiki`, `bananachat`: the installation directory. |
| `data`, `config`, `volume` | `bananagit`, `matrix`: where the data is. With `volume`, `data` and `config` are not used. |
| `packages` | `host`: `false` leaves out the list of installed packages. |

A path that does not exist makes the service fail, so it is reported. The exceptions are the optional directories of a type (`config` of `bananagit` and `matrix`, the crontabs of `host`).

### `[[service.database]]`

| Setting | |
|---|---|
| `engine` | `postgres`, `mariadb` (also MySQL) or `command`. |
| `container` | The Docker container the server runs in. Without it the tool is run on the host. |
| `user` | The database user. PostgreSQL: who to connect as. MariaDB: default below. |
| `database` | One database. Without it: all of them (`pg_dumpall`, `--all-databases`). |
| `password_env` | MariaDB: the environment variable, where the server runs, that holds the password. |
| `command` | `engine = "command"`: a program whose output is the dump. |
| `name` | The dump's file name. Default: container and database, ending in `.sql`. |
| `every` | Dump at most this often (`"1h"`, `"1d"`). Default: every run. |

PostgreSQL in a container is reached through its local socket, as the official image allows. On the host, run backupper as a user that may connect, or put the connection in `PGHOST`, `PGUSER` and `~/.pgpass`.

MariaDB without `user` or `password_env` follows the official image: `root` with `MARIADB_ROOT_PASSWORD` (or `MYSQL_ROOT_PASSWORD`) when that is set, otherwise `MARIADB_USER`, `MARIADB_PASSWORD` and the one database in `MARIADB_DATABASE`. The password is read where the server runs and is never written by backupper.

Do not also list a database server's data directory or volume as a path: its files are not consistent while the server runs, and the dump is what you restore from.

### `[notify]`

Any combination of:

```toml
[notify]
webhook = "https://example.org/hooks/backups"       # gets {"text": "..."} as JSON
command = ["/usr/local/bin/tell-the-admins"]        # subject as last argument, text on its input

[notify.email]
to = "admin@example.org"
from = "backupper@example.org"
host = "smtp.example.org"
port = 587                                          # default
tls = "starttls"                                    # default; or "ssl", "none"
username = "backupper@example.org"
password_file = "/etc/backupper/smtp-password"
```

## Backup node: `/etc/backupper/node.toml`

| Setting | Default | |
|---|---|---|
| `root` | `/srv/backupper` | Everything the node keeps. Also the home of its user. |
| `user` | `backupper` | The unprivileged user that receives and keeps the backups. |
| `password_file` | `/etc/backupper/history.key` | The key of the history. Created by `node init`. Keep a copy elsewhere. |
| `check_every` | `"7d"` | How often `restic check` runs. |
| `read_subset` | `"10%"` | How much of the stored data each check reads back. |
| `restore_test_every` | `"30d"` | How often the newest databases are restored and opened. |

### `[[source]]`

| Setting | Default | |
|---|---|---|
| `name` | | The active server's `name`. |
| `max_age` | `"30m"` | How long it may go without completing a sync before it is reported. |
| `keep` | `{ last = 6, hourly = 48, daily = 14, weekly = 8, monthly = 12 }` | Snapshots kept. A count of 0 drops that rule. |

`[notify]` is the same as on the active server.

## The timers

`backupper.timer` runs every ten minutes, `backupper-node.timer` five minutes after it. To change the pace, override `OnCalendar`:

```sh
sudo systemctl edit backupper.timer
```

```ini
[Timer]
OnCalendar=
OnCalendar=*:0/5
```

Raise or lower `max_age` on the node to match.
