# Changelog

## 0.1.5 — 2026-12-02

- **`offgit init -r DIR [DIR...]`** (`--dir`) registers every file under a directory that Git
  ignores and does not track, recursively. It combines with `-f`. Symlinks, other non-regular files
  and nested repositories are skipped with a warning; a directory with no ignored files is an
  error. The server's path limit is checked before any file is read.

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
