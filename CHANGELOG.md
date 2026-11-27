# Changelog

## 0.1.2

- `backupper node init` gives the node's user read access to `node.toml`. 0.1.0 and 0.1.1 left the file readable by root only, so the node's timer and `sudo -u backupper backupper node status` stopped with "Permission denied". After updating, run `sudo backupper node init` once more; it changes nothing else.

## 0.1.1

- The work directory of the active server (`/var/lib/backupper`) is closed to other users at every run. 0.1.0 created it readable by everyone on the server, and it holds a copy of each database. After updating, the next run closes it; `chmod 700 /var/lib/backupper` does the same at once.

## 0.1.0

The first release.

- An active server mirrors its services to a backup node over SSH with rsync: only changed files, and only the changed parts of them.
- Service types for BananaWiki, BananaChat, BananaGit, Matrix (Synapse) and the host, and `generic` for anything that keeps its data in directories, Docker volumes and databases.
- SQLite databases are found by themselves and copied through SQLite's backup interface; PostgreSQL and MariaDB are dumped; any other store can be captured by a command.
- The node keeps a restic history of each mirror, thins it, checks it weekly and restores the newest databases monthly to prove they open.
- A daily content check compares both sides and sends again what differs.
- Problems are reported once when they start and once when they end, by webhook, email or a command.
- The active server's key can only write below its own directory on the node.
