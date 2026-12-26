<div align="center">

# offgit

[![CI](https://github.com/sjcsoftware/offgit/actions/workflows/ci.yml/badge.svg)](https://github.com/sjcsoftware/offgit/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/sjcsoftware/offgit?include_prereleases)](https://github.com/sjcsoftware/offgit/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)

[![Server](https://img.shields.io/badge/Server-Linux-FCC624?logo=linux&logoColor=black)](docs/server-setup.md)
[![Client](https://img.shields.io/badge/Client-macOS%20%7C%20Linux-000000)](#install)

### Versioned sync for files Git ignores.

`.env`, `PLAN.md`, `TODO.md` kept in sync across your machines.

[Install](#install) · [Quick Start](#quick-start) · [How it works](#how-it-works) · [Docs](#docs)

</div>

---

```sh
offgit init -f .env PLAN.md    # once, at the project root
offgit push                    # to your Pi, NAS, etc.

# --Another machine--
offgit pull               # Detects `git remote -v` and auto-pulls relevant files        
```

> [!IMPORTANT]
> **Your own server is the source of truth.** offgit talks only to a machine you own (e.g. a
> Raspberry Pi on Tailscale) over SSH. There's no cloud fallback and no silent overwrite: if both
> sides changed a file, nothing is touched until you choose.

## Install

| Side | Install | Platform | Requires |
|---|---|---|---|
| **Client** | `offgit` | macOS or Linux | Python ≥ 3.11, Git, OpenSSH |
| **Server** | `offgitd` | Linux (Ubuntu 24.04, arm64 / x86-64) | Python ≥ 3.11, OpenSSH server |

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
touches your firewall, Tailscale, or `sshd_config`. [Server setup](docs/server-setup.md)

## Quick Start

> 1) Each device: install the client

```sh
uv tool install offgit
```

> 2) Server: add each device, using the SSH access you already have to it

```sh
offgitd add me@macbook       # makes the device's key, authorizes it, configures offgit there
offgitd devices              # list · revoke with: offgitd remove macbook
```

> 3) Devices: sync

```sh
# First machine: register ignored files
cd ~/projects/myapp
offgit init -f .env PLAN.md TASKS.md
# or whole directories (every file Git ignores in them, recursively)
offgit init -r notes/ -f .env

# Other machines: the repo is identified by its git remote
cd ~/Developer/myapp
git pull
offgit pull

# Day to day
offgit status
offgit push

# See what is new on the server, and pull only part of it
offgit diff --stat                   # sizes only, downloads nothing
offgit pull docs/ 'results/*.xml'    # files, directories, quoted globs
offgit pull --select                 # choose from a list
```

## Commands

| Command | Does |
|---|---|
| `init -f FILE…` / `init -r DIR…` | Register the project with ignored files, or every ignored file under a directory. |
| `push` / `pull` / `sync` | Upload local changes / download server changes / both. `--dry-run` changes nothing. |
| `pull PATH…` / `pull --select` | Pull only some files, directories or globs; the rest stays as it is. |
| `diff --stat` | What the server has that this machine lacks, with sizes. Downloads nothing. |
| `status` / `diff` / `list` | Per-file state, unified diff server → local, and registered files. Read-only. |
| `add FILE…` / `add -r DIR…` | Register more files, or every new ignored file under a directory. |
| `remove` | Unregister files for all devices (local files kept). |
| `history` / `restore FILE -r N` | Revision log, and republish an old version as a new revision. |
| `push --prefer-local F` / `pull --prefer-remote F` | Resolve a conflict explicitly; the other side's copy is kept. |
| `rebaseline` | Re-verify after the server was restored from backup. |

`pull` and `sync` show progress on a terminal and resume after an interruption. Slow links never
time out; offgit gives up after 60 s without any data (`offgit configure --stall-timeout`).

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

## Update

```sh
offgit update      # client
offgitd update     # server (snapshots the store first)
```

## Backups

The server makes hourly, encrypted, versioned backups to Google Drive with restic + rclone.
Clients never talk to the cloud. [Backup & restore →](docs/backup-and-recovery.md)

> [!WARNING]
> **Limitations**
> - One owner, several devices. Every authorized key can access every project.
> - Up to 10,000 files per project. File and project size are only limited by the server's
>   free disk space. offgit asks before a file goes over 1 GiB, a project over 5 GiB, or 512
>   files, and keeps only the current plus 1 previous version of files over 1 GiB
>   (`offgit retention`).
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
sudo rm -rf /opt/offgit /usr/local/bin/offgitd   # server app: data in /var/lib/offgit is kept
```

MIT License
