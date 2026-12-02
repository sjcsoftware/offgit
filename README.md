# offgit

**Versioned synchronization for files Git ignores.**

offgit keeps an explicit allowlist of Git-ignored files such as `AGENTS.md`, `PLAN.md`,
`TASKS.md`, `BUGS.md` or local architecture notes in sync between your machines. It does this
through an authoritative server you own (for example a Raspberry Pi on your Tailscale network),
and the server makes encrypted, versioned off-site backups. Files stay plain regular files at
their original paths. There are no symlinks, nested repositories, or parallel directories, and
Git never sees them.

```sh
# once per machine
offgit configure --host pi5 --user offgit --identity ~/.ssh/offgit_ed25519
# workstation, at the root of a Git clone
offgit init -f AGENTS.md PLAN.md TASKS.md BUGS.md
offgit push
# laptop, same remote, any local directory name: no init needed
git pull && offgit pull
offgit status
```

- **Pi is authoritative.** `push` and `pull` talk only to your server, over SSH. Cloud storage is
  for disaster recovery and never takes part in normal sync. If the Pi is offline you get a
  clear error (exit 3), never a fallback.
- **Nothing is overwritten silently.** offgit does a three-way comparison (last verified base,
  local, server) per file. When both sides changed, the whole command stops and touches nothing.
  You resolve explicitly with `--prefer-local` or `--prefer-remote`, and the displaced content is
  kept (server history, or a Git-private recovery copy).
- **Exact bytes.** Files are hashed with SHA-256. CRLF, binary content and empty files are
  preserved exactly. offgit never looks at mtimes.
- **Small and boring.** Python, SQLite, OpenSSH, Git. No daemon, no HTTP API, no open ports, no
  Docker, no web UI.

> Status: 0.1.0 (alpha). Built for one trusted owner with several devices and small text
> documents. It is not general-purpose cloud storage and not multi-tenant.

## Contents

- [Install](#install)
- [Commands](#commands)
- [Output and exit codes](#output-and-exit-codes)
- [How it works](#how-it-works)
- [Limitations](#limitations)
- [Uninstall](#uninstall)
- [Development](#development)
- Docs: [architecture](docs/architecture.md) · [protocol](docs/protocol.md) ·
  [server setup](docs/server-setup.md) · [backup and recovery](docs/backup-and-recovery.md) ·
  [security](docs/security.md) · [design decisions](docs/decisions.md) ·
  [test report](docs/testing.md) · [changelog](CHANGELOG.md)

## Install

### Client (Ubuntu workstation, macOS on Apple Silicon or Intel)

Requires Python ≥ 3.11, Git and OpenSSH. offgit is not on PyPI yet, so install it from a checkout:

```sh
git clone https://github.com/sjcsoftware/offgit.git
cd offgit
uv tool install .            # or: pipx install .
offgit --version
```

Create a dedicated SSH key for this device, so you can revoke it on its own later:

```sh
ssh-keygen -t ed25519 -f ~/.ssh/offgit_ed25519 -C "$(hostname -s)-offgit"
```

Upgrade later with `git pull && uv tool install --reinstall .`.

### Server (Raspberry Pi 5 / Ubuntu 24.04, arm64 or x86-64)

On the Pi, as your normal admin account:

```sh
git clone https://github.com/sjcsoftware/offgit.git
cd offgit
sudo deploy/install-server.sh --dry-run     # review what it will do
sudo deploy/install-server.sh               # add --with-backup-tools for restic + rclone
```

The installer is idempotent. It creates the unprivileged `offgit` user (no sudo, key-only), a
root-owned virtualenv at `/opt/offgit/venv`, private data in `/var/lib/offgit`, and
`/etc/offgit/server.toml`. It never touches your firewall, Tailscale, `sshd_config` or existing
keys. Then authorize each client key, with one line per device in
`/var/lib/offgit/.ssh/authorized_keys`:

```
restrict,command="/opt/offgit/venv/bin/offgit-server rpc" ssh-ed25519 AAAA... workstation-offgit
```

Verify the Pi's host key fingerprint on its console (`ssh-keygen -lf
/etc/ssh/ssh_host_ed25519_key.pub`), add it to each client's `known_hosts`, then on each client run:

```sh
offgit configure --host pi5 --user offgit --identity ~/.ssh/offgit_ed25519
offgit doctor
```

Full walkthrough, including Tailscale names, ACLs and Tailscale SSH: [docs/server-setup.md](docs/server-setup.md).
Optional encrypted Google Drive backups with restic and rclone: [docs/backup-and-recovery.md](docs/backup-and-recovery.md).

## Commands

Project commands must run from the **top-level directory** of a Git working tree. offgit never
walks up to a parent directory.

| Command | What it does |
|---|---|
| `offgit configure --host H [--user U] [--port N] [--identity KEY] [--no-check]` | Write `~/.config/offgit/config.toml` (mode 0600) after testing the connection. A failed test leaves the old config untouched. |
| `offgit init -f FILE...` | Register the project and upload the selected **existing, untracked, Git-ignored** files in one server transaction. Refuses if the project already exists. |
| `offgit push [--dry-run] [--prefer-local FILE...] [--yes]` | Upload files changed locally. Never downloads, never deletes, never unregisters. |
| `offgit pull [--dry-run] [--prefer-remote FILE...] [--yes]` | Download server changes and restore missing files. Never overwrites local-only work. Downloads are staged and verified before any write. |
| `offgit sync [--dry-run]` | Both directions with the same planner: preflight, commit uploads (compare-and-swap), then apply downloads. |
| `offgit status [--json]` | Per file: in sync / local ahead / remote ahead / conflict / missing / unregistered / unsafe, plus server revision and backup health. Read-only. |
| `offgit diff [FILE...]` | Unified diff server → local (`-` server, `+` local). Binary files get a summary only. Read-only. |
| `offgit list` | Registered paths with sizes and short hashes. |
| `offgit add FILE...` | Register more files. Never overwrites an existing registration. |
| `offgit remove FILE... [--yes]` | Unregister on the server for all devices. Local files and history are kept. |
| `offgit history [FILE] [--limit N]` | Recent server revisions. |
| `offgit restore FILE --revision N [--yes]` | Publish an old version as a **new** revision. Local files are untouched; run `offgit pull` afterwards. |
| `offgit rebaseline [--yes]` | After a server restore (epoch change): rebuild bases from equal content only. Never pushes. |
| `offgit projects` | All projects on the server (identity, revision, counts). |
| `offgit doctor` | Checks Git, SSH, config, server protocol and latency, identity, and backup health. |

Global flags: `--json` (one machine-readable document on stdout), `--no-color` (`NO_COLOR` is
also honored), `-v/--verbose`, `-q/--quiet`, `--remote NAME` (defaults to `origin`; the choice is
remembered per worktree). Confirmations never prompt in `--json` mode or without a TTY, so pass `--yes`.

Server administration (`sudo -u offgit /opt/offgit/venv/bin/offgit-server ...`): `init-store`,
`verify`, `info`, `projects`, `export`, `snapshot`, `backup-init`, `backup`, `backup-status`,
`backup-forget`, `backup-check`, `restore`, `migrate`.

## Output and exit codes

Real output (from the test environment):

```
$ offgit init -f AGENTS.md PLAN.md TASKS.md
Repository: github.com/reflopai/reflop
Server: pi5 (SSH)
✓ AGENTS.md  uploaded
✓ PLAN.md    uploaded
✓ TASKS.md   uploaded
✓ Registered 3 files · revision 1

$ offgit push
Repository: github.com/reflopai/reflop
Server: pi5 (SSH)
– AGENTS.md  unchanged
✓ PLAN.md    updated
– TASKS.md   unchanged
• Committed on the server; cloud backup runs separately on the server
✓ Pushed 1 file · revision 1 → 2

$ offgit pull        # on a clone that already had a different PLAN.md
Repository: github.com/reflopai/reflop
Server: pi5 (SSH)
✗ PLAN.md  no common base: local file differs from the server copy
• Resolve explicitly with 'offgit push --prefer-local FILE' or 'offgit pull --prefer-remote FILE' after reviewing the diff
✗ No files changed. Inspect: offgit diff PLAN.md
```

| Exit | Meaning |
|---|---|
| 0 | Success or no-op. `status` reports unsynchronized files as data, not as failure. |
| 1 | Unexpected internal or local I/O failure |
| 2 | Usage, configuration, invalid path, wrong directory, unsafe file, not registered |
| 3 | Connectivity, authentication, host key, protocol, timeout, server-side failure |
| 4 | Unresolved conflict, or the server kept changing (stale compare-and-swap after retries) |
| 5 | Partial or unknown mutation outcome, or recovery required (e.g. server epoch changed) |

A push or pull that succeeds but skips opposite-direction or missing files ends in a yellow
summary and `"fully_synchronized": false` in JSON, never a green "all synced".

## How it works

- **Identity.** `git remote get-url origin` is normalized, so `https://github.com/o/r.git`,
  `git@github.com:o/r.git` and `ssh://git@github.com/o/r` all become `github.com/o/r`.
  Credentials are stripped. The project key is `sha256("offgit:v1:" + identity)`. SSH host
  aliases such as `github-work` are only equated to `github.com` if you map them explicitly
  (`offgit configure ... --host-alias github-work=github.com`).
- **Selection.** Only exact registered paths are eligible. Each must be untracked and ignored
  according to Git itself (`git check-ignore`, `git ls-files`), which is checked again before
  every read and every write. offgit never edits ignore files. On a new clone without the
  ignore rule, it tells you the exact line to add to `.git/info/exclude`.
- **Client state** lives in `$(git rev-parse --absolute-git-dir)/offgit/`, invisible to `git
  status`. It holds verified bases, the advisory lock, a pending-request record, and recovery
  journals with exact pre-write copies.
- **Server state** is a single SQLite database (WAL, `synchronous=FULL`, foreign keys). It holds
  immutable full manifests per revision, content-addressed blobs, tombstones and idempotency
  records. Every mutation is one `BEGIN IMMEDIATE` transaction with a compare-and-swap on the
  project revision.
- **Transport.** One JSON request and one JSON response per `ssh` invocation, both bounded and
  strictly validated. The server key is forced to `offgit-server rpc` by `authorized_keys`.
- **Unknown outcomes.** If the connection drops after a mutation was sent, offgit records it.
  The next command asks the server to *settle* that request ID atomically: either it committed
  (and local bases advance) or it is now permanently abandoned. Payloads are never resent with
  stale bytes.

Details: [docs/architecture.md](docs/architecture.md).

## Limitations

- One trusted owner. There are no per-user ACLs, and device labels are advisory.
- Small files only. Defaults: 8 MiB per file, 32 MiB per project, 256 paths. Paths with glob
  metacharacters (`* ? [ ]`), backslashes or non-NFC Unicode are rejected.
- Branches and worktrees of the same remote share one registry. Per-branch documents are out of
  scope.
- Repository renames and transfers are not followed automatically; see
  [server-setup.md#renames](docs/server-setup.md#renames).
- There is no filesystem transaction across several local files. Each file write is atomic, and
  an interrupted multi-file pull is journaled and recovered on the next run.
- Concurrent editors are protected only best-effort: offgit re-hashes immediately before
  replacing a file, but a write landing in the last microseconds can still race. See
  [docs/security.md](docs/security.md).
- Server history is kept forever. There is no history garbage collection in v1
  (`offgit-server info` shows usage).

## Uninstall

Uninstalling never deletes your documents or the server data.

```sh
# client: remove the tool; your files stay where they are
uv tool uninstall offgit          # or: pipx uninstall offgit
# optional: per-worktree metadata (bases, recovery copies) lives in .git/offgit/
#           inspect .git/offgit/recovery/ before removing it by hand
# optional: rm ~/.config/offgit/config.toml

# server: stop backups and remove the application; data in /var/lib/offgit is kept
sudo systemctl disable --now offgit-backup.timer offgit-backup-retention.timer
sudo rm -f /etc/systemd/system/offgit-backup*.{service,timer} && sudo systemctl daemon-reload
sudo rm -rf /opt/offgit
# deleting /var/lib/offgit (database, history, backup secrets) is a separate, explicit decision
```

## Development

```sh
uv sync --all-groups
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
```

Tests use temporary directories, real Git repositories, and a real server store. Several suites
also go through real subprocesses: a fake `ssh` that launches the real `offgit-server rpc`, and
an unprivileged real `sshd` with a forced-command key when OpenSSH is installed. With `restic` on
`PATH`, a real restic roundtrip runs too. Nothing touches your real `~/.ssh`, Git config or
network. See [docs/testing.md](docs/testing.md) for the latest report.

## License

MIT. See [LICENSE](LICENSE).
