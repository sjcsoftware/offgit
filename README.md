<div align="center">

# offgit

[![CI](https://github.com/sjcsoftware/offgit/actions/workflows/ci.yml/badge.svg)](https://github.com/sjcsoftware/offgit/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/sjcsoftware/offgit?include_prereleases)](https://github.com/sjcsoftware/offgit/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)

[![Server](https://img.shields.io/badge/Server-Linux-FCC624?logo=linux&logoColor=black)](docs/server-setup.md)
[![Client](https://img.shields.io/badge/Client-macOS%20%7C%20Linux-000000)](#install)

### Versioned sync for files Git ignores.

`AGENTS.md`, `PLAN.md`, `TODO.md`: kept in sync across your machines, never committed.

[Install](#install) · [Quick Start](#quick-start) · [How it works](#how-it-works) · [Docs](#docs)

</div>

---

```sh
offgit init -f AGENTS.md PLAN.md     # once, at the root of a Git clone
offgit push                          # end of session
offgit pull                          # on any other clone of the same remote
```

> [!IMPORTANT]
> **Your own server is the source of truth.** offgit talks only to a machine you own (e.g. a
> Raspberry Pi on Tailscale) over SSH. There's no cloud fallback and no silent overwrite: if both
> sides changed a file, nothing is touched until you choose.

## Install

| Side | Install | Platform | Requires |
|---|---|---|---|
| **Client** | `offgit` | macOS or Linux | Python ≥ 3.11, Git, OpenSSH |
| **Server** | `offgit-server` | Linux (Ubuntu 24.04, arm64 / x86-64) | Python ≥ 3.11, OpenSSH server |

**Client**

```sh
uv tool install offgit       # or: pipx install offgit
```

**Server**

```sh
curl -fsSL https://raw.githubusercontent.com/sjcsoftware/offgit/main/deploy/install-server.sh | sudo bash
# add  -s -- --with-backup-tools  for restic + rclone,  -s -- --dry-run  to preview
```

This creates a no-sudo `offgit` user, `/opt/offgit/venv`, and `/var/lib/offgit`. It never
touches your firewall, Tailscale, or `sshd_config`. [Server setup →](docs/server-setup.md)

## Quick Start

> Server (once per client device)
```sh
# authorize the device's dedicated key, locked to the RPC command
echo 'restrict,command="/opt/offgit/venv/bin/offgit-server rpc" ssh-ed25519 AAAA... laptop' \
  | sudo tee -a /var/lib/offgit/.ssh/authorized_keys
```

> Client
```sh
# 1) Connect (the host key must already be in known_hosts)
offgit configure --host pi5 --user offgit --identity ~/.ssh/offgit_ed25519
offgit doctor

# 2) First machine: register ignored files
cd ~/projects/myapp
offgit init -f AGENTS.md PLAN.md TASKS.md

# 3) Other machines: no init, the Git remote identifies the project
cd ~/Developer/myapp && git pull && offgit pull

# 4) Day to day
offgit status
offgit push
```

## Commands

| Command | Does |
|---|---|
| `push` / `pull` / `sync` | Upload local changes / download server changes / both. `--dry-run` changes nothing. |
| `status` / `diff` / `list` | Per-file state, unified diff server → local, and registered files. Read-only. |
| `add` / `remove` | Register more files, or unregister for all devices (local files kept). |
| `history` / `restore FILE -r N` | Revision log, and republish an old version as a new revision. |
| `push --prefer-local F` / `pull --prefer-remote F` | Resolve a conflict explicitly; the other side's copy is kept. |
| `rebaseline` | Re-verify after the server was restored from backup. |

Every command takes `--json`. Exit codes: `0` ok · `2` usage · `3` server unreachable · `4` conflict · `5` partial or recovery needed.

## How it works

| Piece | What happens |
|---|---|
| **Identity** | `https://github.com/o/r`, `git@github.com:o/r.git` and `ssh://…` all map to `github.com/o/r`. Credentials are stripped. |
| **Selection** | Exact paths only, each one untracked *and* ignored according to Git itself. Checked again before every read and write. |
| **Sync** | Three-way compare per file (last common base, local, server) by SHA-256. No mtimes, no newline changes, binary-safe. |
| **Server** | One SQLite file. Every change is one transaction with compare-and-swap, and full history is kept. |
| **Transport** | One JSON request per `ssh` call to a forced command. No daemon, no open port. |
| **Local state** | Lives in `.git/offgit/`, so `git status` stays clean. |

## Backups

The server makes hourly, encrypted, versioned backups to Google Drive with restic + rclone.
Clients never talk to the cloud. [Backup & restore →](docs/backup-and-recovery.md)

> [!WARNING]
> **Limitations**
> - One owner, several devices. Every authorized key can access every project.
> - Small files: 8 MiB per file, 32 MiB and 256 paths per project by default.
> - All branches and worktrees of a remote share one set of files.
> - Repository renames aren't followed automatically.
>
> [Security & residual risks](docs/security.md)

## Docs

- [Server setup](docs/server-setup.md): install, keys, Tailscale, upgrades
- [Backup & recovery](docs/backup-and-recovery.md): rclone, restic, retention, restore drill
- [Architecture](docs/architecture.md) · [Protocol](docs/protocol.md) · [Security](docs/security.md) · [Decisions](docs/decisions.md) · [Test report](docs/testing.md)

## Development

```sh
uv sync --all-groups
uv run ruff check . && uv run mypy && uv run pytest
```

## Uninstall

```sh
uv tool uninstall offgit          # client: your files stay where they are
sudo rm -rf /opt/offgit           # server app: data in /var/lib/offgit is kept
```

MIT License
