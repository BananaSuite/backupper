# backupper

backupper keeps a second server in step with the one you use. Every ten minutes the active server sends what changed to a backup node, which holds a 1:1 copy of each service and a history of that copy. If the active server is lost, the node has everything, laid out the same way.

It was written for [BananaWiki](https://github.com/BananaSuite/BananaWiki), BananaChat and BananaGit, and it backs up anything else that keeps its data in directories, Docker volumes and databases: a Matrix homeserver, a shop, the host's own configuration. We use it ourselves for the servers that run BananaSuite.

- **Only what changed is sent.** Unchanged files are skipped, and of a changed file only the differing parts travel. A run where nothing changed takes a few seconds and copies nothing.
- **Databases are copied safely.** SQLite databases go through SQLite's backup interface, PostgreSQL and MariaDB through their dump tools. A database file is never copied while its server writes to it.
- **A mirror and a history.** The mirror follows the active server, deletions included. The history is kept by the node itself, where the active server cannot reach it, and stores only the pieces that changed between snapshots.
- **Checked, not assumed.** Every transferred file is verified on arrival. Once a day both sides are compared by content. The node checks its history every week and once a month restores the newest databases and opens them.
- **Someone is told.** When a service stops being backed up, or a server goes quiet, the node says so once, and again when it is over.
- **Little disk on the active server.** It keeps one copy of each database between runs and nothing else.

backupper is a small Python program around `rsync`, `ssh` and `restic`. It has no dependencies beyond the standard library.

## How it works

```
 active server                                  backup node
 ─────────────                                  ───────────
 backupper run   (timer, every 10 minutes)
   1. copy the databases that changed
   2. rsync each service  ───── ssh ─────▶  <root>/<name>/current/   the mirror
   3. send the result     ───── ssh ─────▶  <root>/<name>/state/

                                             backupper node run   (timer, 5 minutes later)
                                               1. snapshot the mirror ▶ <root>/<name>/history/
                                               2. alarm when a server is quiet or a service failed
                                               3. weekly check, monthly restore test
```

The active server's key is tied to [`rrsync`](https://www.samba.org/ftp/unpacked/rsync/support/rrsync) on the node: it can write below its own directory and do nothing else, not even read. It cannot touch the history. So someone who breaks into the active server can spoil the mirror, and the node still has every earlier state of it.

More in [docs/how-it-works.md](docs/how-it-works.md).

## What you need

| | Active server | Backup node |
|---|---|---|
| Python 3.11 or newer | yes | yes |
| `rsync` 3.2.3 or newer, `ssh` | yes | yes |
| `rrsync` (comes with rsync) | | yes |
| [`restic`](https://restic.net) | | yes |
| root | yes, to read every service | only to install |

The two machines need an SSH connection from the active server to the node. A private network such as WireGuard or Tailscale is a good way to get one without opening a port.

## Setting it up

On the **node**:

```sh
git clone https://github.com/BananaSuite/backupper && cd backupper
sudo ./install.sh node
sudoedit /etc/backupper/node.toml       # one [[source]] per active server
sudo backupper node init                # user, directories, the history key
```

`node init` writes `/etc/backupper/history.key`. The history cannot be read without it: keep a copy somewhere that is not the node.

On the **active server**:

```sh
git clone https://github.com/BananaSuite/backupper && cd backupper
sudo ./install.sh active
sudoedit /etc/backupper/active.toml     # the node's address and your services
sudo backupper plan                     # shows what would be copied, sends nothing
sudo backupper key                      # creates the key and prints one command
```

Run the command `backupper key` printed on the node (it authorizes that key for that server's directory only). Then, back on the active server:

```sh
sudo backupper sync                     # the first run copies everything
sudo backupper status
sudo systemctl enable --now backupper.timer
```

and on the node:

```sh
sudo systemctl enable --now backupper-node.timer
sudo -u backupper backupper node status
```

## Configuration

A service is a name and a type. The type says where the data is; `generic` (the default) lists it itself.

```toml
name = "main"

[node]
host = "backup.example.org"

[[service]]
name = "wiki"
type = "bananawiki"

[[service]]
name = "git"
type = "bananagit"
volume = "bananagit_data"

[[service.database]]
engine = "postgres"
container = "bananagit-db"
user = "bananagit"
database = "bananagit"

[[service]]
name = "host"
type = "host"
```

| Type | Mirrors | Databases |
|---|---|---|
| `bananawiki` | `/opt/bananawiki/data` and `config` (`root` moves it) | the portal's and every wiki's SQLite database, found by themselves |
| `bananachat` | `/opt/bananachat/data` and `config` | its SQLite databases |
| `bananagit` | a Docker `volume`, or `data` and `config` of a native install | the one you list (PostgreSQL, MariaDB), or its SQLite file |
| `matrix` | Synapse's `data` and `config`, or a `volume` | the one you list |
| `host` | `/etc`, the crontabs, and the list of installed packages | |
| `generic` | the `paths` and `volumes` you list | SQLite found by itself, others as listed |

Every setting is in [docs/configuration.md](docs/configuration.md), with a longer example in [examples/active.toml](examples/active.toml).

## Getting things back

On the node:

```sh
backupper node status
backupper node snapshots main
backupper node restore main --to root@new-server:/restore                     # the mirror as it is
backupper node restore main --snapshot 4f2a91c0 --service wiki --to /tmp/wiki  # one service, as it was then
```

Files arrive with their owners and permissions. What to do with each kind of database copy, and how to bring a whole server back, is in [docs/restore.md](docs/restore.md).

## What it is not

- **Not instant.** A change reaches the node at the next run. With the default timer you can lose up to ten minutes.
- **Not failover.** The node holds the data; it does not run the services. Starting them there is a restore.
- **Not a secret from the node.** The mirror is stored as files. Whoever runs the node can read it. The history is encrypted at rest with a key that lives on the node.
- **Not for a database's raw files.** Do not list the data directory or volume of PostgreSQL or MariaDB as a path. List the database, so it is dumped.

## Development

```sh
make test     # the whole suite; needs rsync, rrsync and restic for the two-sided tests
make lint     # ruff, if it is installed
```

The tests run both sides on one machine: a stand-in for `ssh` executes what the node's key is tied to, so the real `rsync`, `rrsync` and `restic` do the work.

## Licence

backupper is part of [BananaSuite](https://github.com/BananaSuite) and is licensed under the GNU Affero General Public License v3.0 only. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
