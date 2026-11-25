# Getting things back

Everything here happens on the node, as its user (`sudo -u backupper -i`) or as root.

## Look first

```sh
backupper node status              # when each server last synced, how much history there is
backupper node snapshots main      # the snapshots of the server called "main"
```

The mirror of a server is plain files:

```
/srv/backupper/main/current/
  wiki/
    files/opt/bananawiki/data/...       directories, at their original path
    files/opt/bananawiki/config/...
    db/sqlite/opt/bananawiki/data/...   SQLite databases, as consistent copies
  git/
    volumes/bananagit_data/...          a Docker volume
    db/bananagit-db-bananagit.sql       a PostgreSQL dump
```

## One file, or one service as it was earlier

```sh
backupper node restore main --snapshot 4f2a91c0 --service wiki --to /tmp/wiki
```

`--snapshot latest` is the newest snapshot; without `--snapshot` you get the mirror as it is now. Copy what you need out of `/tmp/wiki` and remove it.

Run as the node's user, the files keep their real owners and permissions in an extended attribute. Run as root, or sent to another machine as root, they get them back for real.

## A whole server

1. Install the operating system and the services on the new server, without starting them.
2. Send the data over, as root on the receiving side:

   ```sh
   backupper node restore main --to root@new-server:/restore
   ```

   This uses your own SSH access to the new server, not backupper's key.
3. On the new server, put each service's files in place. They are under `/restore/<service>/files/` at their original paths, and volumes under `/restore/<service>/volumes/<name>/`:

   ```sh
   rsync -aH /restore/wiki/files/ /
   rsync -aH /restore/git/volumes/bananagit_data/ /var/lib/docker/volumes/bananagit_data/_data/
   ```
4. Put the databases back (below).
5. Start the services, check them, then install backupper on the new server and point it at the node again. Give it the same `name` to continue the same mirror and history.

## Databases

**SQLite.** The copy is a complete database file. With the service stopped, copy it over the original and remove any `-wal` and `-shm` files left next to the original:

```sh
cp /restore/wiki/db/sqlite/opt/bananawiki/data/hosting.db /opt/bananawiki/data/hosting.db
rm -f /opt/bananawiki/data/hosting.db-wal /opt/bananawiki/data/hosting.db-shm
chown --reference=/opt/bananawiki/data /opt/bananawiki/data/hosting.db
```

**PostgreSQL.** A dump of one database is loaded into an empty database of that name; a dump of all databases into a fresh server:

```sh
docker exec -i bananagit-db psql -U bananagit -d bananagit < /restore/git/db/bananagit-db-bananagit.sql
docker exec -i matrix-db psql -U synapse -d postgres < /restore/matrix/db/matrix-db.sql
```

**MariaDB.**

```sh
docker exec -i shop-db sh -c 'exec mariadb -uroot -p"$MARIADB_ROOT_PASSWORD"' < /restore/shop/db/shop-db.sql
```

## If the node is lost

The active server still has everything. Set up a new node, run `backupper key` on the active server again after removing `/etc/backupper/known_hosts` (the new node has a new host key), authorize the key, and the next run fills the new mirror. The old history is gone with the old node, which is why the node's disk deserves the same care as any other backup.

## If the history key is lost

The mirror is unaffected. The existing history cannot be read any more. Move `history/` aside, create a new key in `/etc/backupper/history.key`, and the next snapshot starts a new history.
