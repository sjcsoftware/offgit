# Changelog

## 0.1.7 — 2026-12-26

- **Progress during `pull` and `sync`.** On a terminal, one live line on stderr shows percent,
  bytes, speed and ETA. Nothing is drawn with `--json`, `--quiet` or when stderr is redirected.
- **Slow downloads no longer time out.** While data arrives, however slowly, nothing cuts it off.
  offgit gives up after 60 s without a single byte (`no data received for 60s from HOST`), or
  when the server does not start answering within `operation_timeout`. Change the limit with
  `offgit configure --stall-timeout SECONDS`. Clients before 0.1.7 reject a config that sets
  `stall_timeout`, so it is written only when it isn't 60. Upload timeouts are unchanged.
- **Every pull resumes.** `pull` and `sync` now stream small files too, instead of receiving up
  to 16 MiB in one response that had to start over after an interruption. This also saves the
  one-third base64 overhead. A dropped connection is retried up to twice, visibly; a stalled one
  stops at once, and running the command again continues where it stopped.
- **`offgit diff --stat [PATH...]`** lists what the server has that this machine lacks (`new`,
  `changed`, `conflict`) with sizes and totals. It downloads no file contents.
- **`offgit pull PATH...`** pulls only the given files, directories or quoted globs, and
  **`offgit pull --select`** shows the same list and asks. Everything else stays as it is, and a
  conflict or unsafe file outside the selection no longer blocks the pull. `--json` gains
  `left_out`.
- Fix: a download of several hundred files kept one open file for each, which could exceed the
  macOS default limit of 256.
- Fix: if several files of one download failed verification, each re-run stopped at the next one.
- Fix: Ctrl-C at a confirmation prompt reported an unexpected error.
- Only clients need this release; it works with a 0.1.5 or 0.1.6 server. `offgitd` is
  released with the same version number but unchanged.

## 0.1.6 — 2026-12-09

- **`offgit add -r DIR [DIR...]`** (`--dir`) registers every file under a directory that Git
  ignores and does not track, recursively, like `init -r`. Files under the directory that are
  already registered are skipped, so re-running `add -r DIR` picks up only new files (`Nothing to
  add` when there are none; `--json` lists the skipped ones in `already_registered`). A file named
  explicitly is still refused if it is already registered. `add` now also accepts `-f FILE...`;
  bare arguments are still files, except when only `-r` is given, where they are directories.

## 0.1.5 — 2026-12-02

- **`offgit init -r DIR [DIR...]`** (`--dir`) registers every file under a directory that Git
  ignores and does not track, recursively. It combines with `-f`. Symlinks, other non-regular files
  and nested repositories are skipped with a warning; a directory with no ignored files is an
  error. The server's path limit is checked before any file is read.
- **Large files and big projects.** The 8 MiB per-file, 32 MiB per-project and 256-path caps
  are gone. Files of any size sync: they are streamed in 1 MiB chunks, hashed on the fly, never
  held in memory, and uploads resume after an interruption. Projects can hold up to 10,000 paths.
  Large files are otherwise handled like small ones (status, diff, conflicts, history, restore).
- **Confirmation for big uploads.** `init`, `add`, `push` and `sync` ask before uploading a file
  over 1 GiB, taking a project past 5 GiB, or registering more than 512 paths. `--yes` accepts;
  in non-interactive use the command exits 2 without changing anything.
- **Server space check.** The client asks the server how much space is free before it uploads,
  and refuses up front (`insufficient_space`, exit 2) if the upload would leave less than
  `free_space_reserve_bytes`. The server enforces the same check.
- **`offgit retention [N]`.** For files over 1 GiB, the server keeps the current version plus N
  previous ones (default 1; 0 keeps only the current one). Older versions are deleted and show
  as `pruned` in `history`. Raising N is refused if the server lacks the space.
- **Cloud backup of large files.** The backup stage now contains the file contents
  (hard-linked). If the cloud upload fails and the snapshot has files over 1 GiB, offgit backs up
  everything else and records the skipped files (`offgitd backup-status`: `skipped_large`;
  `offgit status` and `offgit doctor` show the count). Every later backup retries them. A
  restore from such a backup unregisters paths whose current content is missing and lists them.
- **Server:** file contents now live in `/var/lib/offgit/blobs/` instead of SQLite (schema 2;
  `offgitd migrate`). New `offgitd gc` deletes dropped versions, unreferenced files and stale
  partial uploads. `offgitd verify` re-hashes every file (`--quick` checks sizes only), and
  `offgitd info` shows disk space. `diff` reports files over 8 MiB as differing, without an
  inline diff.
- **Upgrade the server first.** Clients speak protocol v2, which 0.1.4 servers reject with
  `unsupported_version`. The installer (`offgitd update`) runs `offgitd migrate --yes` and
  comments out the old default limits in `/etc/offgit/server.toml`. Custom values are kept.

## 0.1.4 — 2026-12-02

- `offgitd` is no longer installed on client machines. The PyPI package only provides `offgit`,
  and the server installer creates `/opt/offgit/venv/bin/offgitd` (linked from
  `/usr/local/bin`). On clients, `offgit update` removes the stray `offgitd`.
- `offgit version` / `offgit help` and `offgitd version` / `offgitd help`.
- Release gate: publishing now requires the full CI, including a new job that does a real root
  install on Ubuntu 24.04. That job upgrades from the previous release under umask 077, runs
  `offgitd` from a normal admin account, runs `offgitd add` over real SSH, syncs through the
  forced-command key, and revokes the device. It covers both bugs fixed in 0.1.2 and 0.1.3.

## 0.1.3 — 2026-12-02

- Fix: `offgitd update` left the upgraded package readable only by root. The installer
  inherited offgitd's umask 077, which broke `offgitd` for admins and RPC for the `offgit`
  user. The installer now sets umask 022 and repairs `/opt/offgit` permissions
  (`chmod -R a+rX,go-w`), so running it, or `offgitd update`, also fixes an affected 0.1.2
  install. Manual repair: `sudo chmod -R a+rX /opt/offgit`.

## 0.1.2 — 2026-12-02

- Fix: `offgitd add`, `devices` and `remove` crashed with `PermissionError` when run from an
  admin account (the `offgit` user's `~/.ssh` is private); they now use `sudo -u offgit` as
  intended, and errors are reported without tracebacks.
- The package no longer installs an `offgit-server` alias, so clients get only `offgit` and
  `offgitd`. On servers, the installer keeps an `offgit-server` link only if `authorized_keys`
  still references it.

## 0.1.1 — 2026-12-02

- **`offgitd`** is the server command (`offgit-server` remains as an alias, so existing
  `authorized_keys` lines keep working). The installer links it into `/usr/local/bin`.
- **`offgitd add [USER@]HOST`** onboards a device using your existing SSH access to it. It creates
  the device key, pins the server host key on the device, authorizes the key
  (`restrict,command=…`), and runs `offgit configure` there. **`offgitd devices`** lists devices,
  **`offgitd remove NAME`** revokes one.
- **`offgit update`** (via uv tool, pipx or the venv's pip) and **`offgitd update`** (re-runs the
  release installer) upgrade in place.
- Store admin commands re-run themselves as the `offgit` user, so `sudo -u offgit` is no
  longer needed.
- The installer snapshots the store before upgrading.
- Fix: `offgitd restore` finds backup stages in deep `restic restore` hierarchies (macOS,
  custom data dirs).

## 0.1.0 — 2026-12-02

First release.

- `offgit` client: `configure`, `init -f`, `push`, `pull`, `sync`, `status`, `diff`, `list`,
  `add`, `remove`, `history`, `restore`, `rebaseline`, `projects`, `doctor`, with `--json`,
  `--no-color`, `--quiet` and `--verbose`, and stable exit codes 0–5.
- Three-way reconciliation with whole-operation conflict refusal, plus explicit
  `--prefer-local` / `--prefer-remote` resolution.
- Git-aware selection: exact paths only, untracked and ignored according to Git, re-checked
  before every read and write. Strict root policy.
- Canonical project identity from the Git remote (HTTPS/SSH/SCP equivalence, credential
  stripping, explicit host aliases).
- `offgit-server`: SQLite store (WAL, `synchronous=FULL`, CAS, idempotency, immutable full
  manifests, tombstones), SSH forced-command RPC v1 with strict bounded framing.
- Unknown-outcome handling with `settle_request`, and pull journals with exact pre-write copies.
- Admin commands: `init-store`, `verify`, `info`, `projects`, `export`, `snapshot`,
  `backup-init`, `backup`, `backup-status`, `backup-forget`, `backup-check`, `restore`, `migrate`.
- Encrypted, versioned off-site backups through restic + rclone (Google Drive), hourly systemd
  timer, opt-in retention timer.
- Idempotent `deploy/install-server.sh` for Ubuntu 24.04 (arm64/x86-64).
