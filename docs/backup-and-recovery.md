# Backup and recovery

The Pi's SQLite store is the source of truth. Off-site backups exist for disaster recovery:
a dead SD card or NVMe, theft, a bad upgrade, or an accidental `remove`. They never take part
in `push` or `pull`, and clients never talk to Google Drive. A successful `push` means "committed
on the Pi", not "backed up to the cloud".

## Design

- **Versioned and encrypted.** restic (client-side encryption, deduplication, compression) stores
  snapshots in Google Drive through rclone's Drive backend. Old snapshots are kept by a retention
  policy rather than being overwritten. This protects against a bad Pi state being uploaded over
  the only good copy.
- **Consistent.** `offgitd backup` copies the live database with SQLite's online backup API,
  under short shared maintenance and blob locks. It also hard-links the snapshot's file contents
  (`blobs/<aa>/<sha256>`, immutable) into the stage, which costs no space. Pushes continue while
  the upload runs. Before anything is uploaded, the copy is verified: `integrity_check`,
  `foreign_key_check`, schema, every blob file present with the right size, and manifest
  consistency.
- **Complete.** The backup holds the whole database (all projects, full history, server
  identity), every stored file version still kept, and `manifest.json` (schema, server id and
  epoch, capture time, revision summary, database digest, skipped files). The stage contains no
  credentials. The health file, password and rclone config stay local.
- **Large files the cloud refuses.** restic splits files into small packs, so a provider's
  per-file size limit does not apply; a full quota or a timeout still can.
  - When the restic upload fails and the snapshot contains files over 1 GiB, offgit backs up
    everything else instead. The skipped versions are listed in `manifest.json` and the backup
    still counts as successful.
  - `offgitd backup-status` reports `skipped_large` (`count`, `bytes`). Clients only see the
    count, in `offgit doctor` / `offgit status`.
  - Every later backup tries the full set again first, so the files are included once the
    account has room (for example after upgrading the plan).
  - Raise `[backup] timeout_seconds` (default 3600) if the first upload of very large files
    needs longer.
- **Honest health.** Success is recorded only after restic exits 0 *and* the reported snapshot id
  shows up in `restic snapshots`. Any nonzero exit, including restic's exit 3 (incomplete
  snapshot), is a failure and leaves the last-success record untouched.
- **RPO about 1 hour** under normal conditions (hourly timer). It is not guaranteed: if the Pi's
  disk dies before the next successful backup, revisions since the last snapshot are lost
  (clients still hold their current working copies).
- **Quota.** A free Google account typically has 15 GB shared across Gmail, Drive and Photos.
  Check yours with `rclone about gdrive:`. Small-file projects stay tiny; large data files
  count in full (restic compresses and deduplicates them). No provider guarantees future
  pricing or availability, so do restore drills.

## One-time setup

Run as the `offgit` user. The rclone config and restic password live in `/var/lib/offgit`.

```sh
sudo apt-get install -y restic rclone          # or: sudo deploy/install-server.sh --with-backup-tools
sudo -u offgit -H mkdir -p /var/lib/offgit/.config/rclone
```

### rclone remote `gdrive` (headless Pi)

```sh
sudo -u offgit -H rclone config --config /var/lib/offgit/.config/rclone/rclone.conf
#  n) New remote → name: gdrive → storage: drive
#  client_id/secret: your own Google OAuth client is recommended (see rclone.org/drive)
#  scope: 3 (drive.file: rclone only sees files it created)
#  Use web browser to automatically authenticate? → n   (the Pi is headless)
#  rclone prints:  rclone authorize "drive" "<blob>"
#  run that exact command on a machine with a browser and rclone, sign in,
#  paste the returned token back into the Pi prompt.
sudo -u offgit -H rclone --config /var/lib/offgit/.config/rclone/rclone.conf about gdrive:
```

The OAuth token in `rclone.conf` is a credential. It stays on the Pi (mode 0600) and is never
included in backups, Git, or offgit output. To revoke it, remove "rclone" from
<https://myaccount.google.com/permissions> (or your own OAuth client), then delete the remote.

### restic repository

Check `/etc/offgit/server.toml` (`[backup]` section; see `deploy/server.toml.example`):

```toml
[backup]
restic_bin = "/usr/bin/restic"
repository = "rclone:gdrive:offgit/restic"
password_file = "/var/lib/offgit/secrets/restic-password"
rclone_config = "/var/lib/offgit/.config/rclone/rclone.conf"
```

Then run the explicit one-time initialization:

```sh
sudo -u offgit -H /opt/offgit/venv/bin/offgitd backup-init
```

This generates a strong random password into `secrets/restic-password` (0600, never printed)
if none exists, runs `restic init` once, and records the repository id. Every later backup checks
that the repository id still matches, so offgit never silently backs up to the wrong
destination. For an already-existing repository use `backup-init --adopt-existing`.

**Store recovery material off the Pi now.** If you lose the Pi, you need:

1. the restic password: `sudo cat /var/lib/offgit/secrets/restic-password`, kept in your password
   manager;
2. access to the Google account (with its own recovery options) and the ability to create a new
   rclone token;
3. the repository location: `rclone:gdrive:offgit/restic`.

Without the password, the encrypted backup is unrecoverable by design.

### First backup and timer

```sh
sudo -u offgit -H /opt/offgit/venv/bin/offgitd backup
sudo -u offgit -H /opt/offgit/venv/bin/offgitd backup-status
sudo systemctl enable --now offgit-backup.timer           # hourly, Persistent=true, ±3 min jitter
systemctl list-timers offgit-backup.timer
journalctl -u offgit-backup.service -n 50
```

The unit runs as `offgit` with `UMask=0077`, a read-only system, only `/var/lib/offgit` writable,
and a 2 h timeout. A failed run is retried at the next hour, and never blocks pushes. `offgit
status` and `offgit doctor` on clients show the sanitized backup age and result.

## Retention

Retention only deletes **cloud snapshots**. Pi revision history is never touched. Preview first:

```sh
sudo -u offgit -H /opt/offgit/venv/bin/offgitd backup-forget --dry-run
```

Default policy (configurable in `[backup]`): `--keep-hourly 24 --keep-daily 14 --keep-weekly 8
--keep-monthly 6`, applied only to snapshots tagged `offgit` from host `offgit`. offgit refuses
to apply retention if the most recent backup failed, and refuses a policy that keeps nothing.

Opt in to the daily retention job. It forgets daily, and on Sundays also prunes and runs `restic
check`:

```sh
sudo systemctl enable --now offgit-backup-retention.timer
```

Or run it by hand: `backup-forget --prune`, then `backup-check` (add `--read-data-subset 10%`
occasionally). offgit never runs `restic unlock`. A stale lock means something crashed, so
investigate it with `restic list locks` before unlocking manually.

## Restore drill (do this before you need it)

On a **new or scratch machine**, never over a live store:

```sh
# 1. install offgit (deploy/install-server.sh --with-backup-tools) and SSH as in server-setup.md
# 2. recover access: copy the restic password to /var/lib/offgit/secrets/restic-password (0600,
#    owner offgit) and create a fresh rclone token (rclone config, as above)
export RESTIC_REPOSITORY=rclone:gdrive:offgit/restic
export RESTIC_PASSWORD_FILE=/var/lib/offgit/secrets/restic-password
export RCLONE_CONFIG=/var/lib/offgit/.config/rclone/rclone.conf
sudo -u offgit -H --preserve-env=RESTIC_REPOSITORY,RESTIC_PASSWORD_FILE,RCLONE_CONFIG restic snapshots --tag offgit
sudo -u offgit -H --preserve-env=RESTIC_REPOSITORY,RESTIC_PASSWORD_FILE,RCLONE_CONFIG \
  restic restore <snapshot-id> --target /var/lib/offgit/restore-staging
# 3. restic recreates the full path; the stage is at
#    /var/lib/offgit/restore-staging/var/lib/offgit/backup-stage/{store.sqlite3,manifest.json,blobs/}
#    offgitd restore can also locate it when given the staging root.
sudo systemctl stop offgit-backup.timer offgit-backup-retention.timer
sudo -u offgit -H /opt/offgit/venv/bin/offgitd restore --from /var/lib/offgit/restore-staging --yes
sudo -u offgit -H /opt/offgit/venv/bin/offgitd verify
sudo systemctl start offgit-backup.timer
```

What `restore` does:

1. locates the stage and validates it:
   - the manifest format, and the database SHA-256 against the manifest;
   - no stray `-wal`/`-shm`;
   - full verification, which re-hashes every file in `blobs/`;
   - every file present except those the manifest lists as skipped (anything else missing means
     the restic restore was incomplete);
   - the server identity matching the manifest;
2. takes `backup.lock`, then `maintenance.lock` exclusively. This waits for in-flight RPCs and
   holds new ones off (they get `server_busy`);
3. links (or copies, after a free-space check) the stage's files into
   `/var/lib/offgit/blobs/`, keeping files already there. It builds the candidate with SQLite's
   backup API and migrates it if the backup came from an older offgit. It then assigns a **new
   server epoch** (the server id is kept unless you pass `--new-server-id`), clears idempotency
   records, and checkpoints;
4. makes a consistent safety copy of the current store in `/var/lib/offgit/pre-restore/`,
   checkpoints it, removes its WAL/SHM sidecars, then atomically renames the candidate into place
   and fsyncs the directory;
5. re-opens and verifies the result. If the backup had skipped some large files, those versions
   are marked dropped, and paths whose *current* content is missing are unregistered in a new
   `restore-skip` revision. The command lists them. Clients keep their local copies, and `offgit
   add FILE` registers them again.

The pre-restore safety copy is only the database. Files no longer referenced after a restore stay
in `blobs/` until `offgitd gc` runs, which deletes them once they are 7 days old. Run it only
when you are sure you will not go back to the safety copy.

If the machine crashes during step 4, either the old store is still in place, or the previous
store's consistent copy is in `pre-restore/`. To put that copy back, block RPC (temporarily
comment out the `authorized_keys` lines or stop sshd), then run `cp pre-restore/store-<stamp>.sqlite3
store.sqlite3.tmp && mv store.sqlite3.tmp store.sqlite3` as `offgit` with no `store.sqlite3-wal`
or `-shm` present, then `offgitd verify`. Restoring an older copy should also rotate the
epoch, so prefer `snapshot` + `restore --from` when the store opens at all.

After a restore, every client gets `server_epoch_changed` (exit 5) and must run `offgit
rebaseline` in each worktree. Rebaseline keeps local files, records bases only for content that is
identical, and turns differences into explicit conflicts. Newer local edits, made after the
snapshot, can then be pushed with `offgit push --prefer-local FILE`. Restores never touch the Git
repositories themselves.

### Offline drill without the cloud

```sh
sudo -u offgit -H /opt/offgit/venv/bin/offgitd snapshot --destination /tmp/offgit-drill
sudo -u offgit -H env OFFGIT_SERVER_CONFIG=/path/to/scratch-server.toml \
  /opt/offgit/venv/bin/offgitd restore --from /tmp/offgit-drill --yes   # scratch data_dir!
```

## Optional: simple mirror mode (not implemented)

A single `rclone copyto <snapshot> gdrive:offgit/latest.sqlite3` replaces the only cloud copy each
time. Without independent versioning that is a mirror, not a backup, and it doesn't protect
against deleting or corrupting the good copy. It is intentionally not implemented, and offgit
never uploads unencrypted data by default.

## Pending manual smoke test (Google Drive)

Automated tests cover the backup flow with a fake restic (success, partial, failures, redaction,
wrong repository, locks) and a **real restic 0.20.0** local-repository roundtrip (backup, restic
restore, offgit restore). Still to do by hand with your account:

- [ ] `rclone about gdrive:` as the `offgit` user
- [ ] `backup-init`, then `backup`, then `restic snapshots --tag offgit` shows the snapshot
- [ ] run with the network down: `backup` fails, `backup-status` shows the failure, and the
      previous success is still recorded
- [ ] the full restore drill on a scratch machine
