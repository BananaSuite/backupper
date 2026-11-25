# How it works

## One run on the active server

`backupper run` is what the timer calls. It holds a lock, so a slow run is never overtaken by the next one.

1. **Say that a run is under way.** A small file, `state/in-progress`, is sent to the node. The node takes no snapshot while it is there.
2. **For each service, refresh the database copies.** They live in the work directory (`/var/lib/backupper/db/<service>/`):
   - A SQLite database is copied through SQLite's backup interface and the copy is checked (`PRAGMA quick_check`). It is copied again only when the database or its write-ahead log changed since the last run. The live file, its `-wal`, `-shm` and `-journal` are left out of the mirror; the copy travels instead.
   - PostgreSQL, MariaDB and `command` databases are dumped to a temporary file, which replaces the previous dump only when the tool succeeded and the dump has its closing line. A failed dump leaves the last good one in place and marks the service as failed.
3. **Mirror the service.** One `rsync` per directory or volume, and one for the database copies. rsync skips files whose size and time are unchanged and, for the others, sends only the parts that differ. A file replaces the node's copy when it has arrived whole and its checksum matches, so the mirror never holds half a file. Files that are gone are removed from the mirror.
4. **Close the gap of the one-second clock.** rsync compares times in whole seconds. A file written twice within a second, at the same size, would look unchanged. So every file written since the previous run began is compared by content, whatever its size and time say.
5. **Send the result.** `state/sync.json` lists each service: whether it worked, how much changed, which databases were copied. `in-progress` goes away.

One service failing does not stop the others.

## The daily content check

Once a day, after `verify_hour`, the run goes on to compare both sides by content: rsync reads every file on both machines and reports those that differ although their size and time agree. Files written since the last sync are expected to differ and are not counted. Anything else is sent again and reported, because it means a copy went bad on one of the two disks.

`backupper verify` does the same by hand.

## The node

`backupper node run` is called by the node's timer, five minutes after the active server's.

- **Snapshot.** When a sync has completed since the last snapshot, the node takes a restic snapshot of the mirror. restic cuts files into pieces and stores each piece once, so a snapshot of a mostly unchanged mirror costs little, and a database that changed in a few places costs those few places. Old snapshots are thinned to the newest few, then one per hour, day, week and month (`keep`).
- **Tidy the mirror.** A service or a path taken out of the active server's configuration is removed from the mirror. It stays in the history.
- **Quiet server.** The node notes when it first saw each result. If no new one arrives within `max_age`, it reports that, by its own clock, so a wrong clock on either machine does not matter. It also reports every service the active server could not back up.
- **Check the history.** Every `check_every`, `restic check` verifies the repository's structure and reads back part of its data (`read_subset`).
- **Restore test.** Every `restore_test_every`, the databases of the newest snapshot are restored next to the mirror, the SQLite ones are opened and checked, the dumps are checked for their closing line, and the restored files are removed again.

## Who can do what

| | Active server's key | Node's user |
|---|---|---|
| Write the mirror and `state/` of its own source | yes | yes |
| Read anything on the node | no | yes |
| Reach another source's directory | no | yes |
| Read, change or delete the history | no | yes |
| Run a command on the node | no | |

The key is restricted in `authorized_keys` with `restrict` and a forced `rrsync -wo <directory>`.

On the node, files belong to the node's unprivileged user. Their real owners, groups, permissions and special files are kept in an extended attribute (`rsync --fake-super`) and come back on restore. The node's filesystem needs extended attributes, which ext4, XFS and Btrfs have by default.

## Disk

On the active server: the size of the databases, once, in the work directory. Dumps are plain SQL, uncompressed on purpose: rsync can then send only the rows that changed.

On the node: the mirror (the size of the data) plus the history (about the size of the data, compressed, plus what changed since).

## Alarms

A problem is reported when it starts and when it ends, not every ten minutes. Each side reports what it sees: the active server a service it could not back up or a node it cannot reach; the node a server that went quiet, a failed service, a snapshot that could not be taken, a history that does not check out.

If only one side can reach you, make it the node: it is the one that notices when the active server is gone.
