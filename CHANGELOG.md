# Changelog

## 0.1.0 — unreleased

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
