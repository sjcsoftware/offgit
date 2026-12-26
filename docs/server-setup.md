# Server setup (Raspberry Pi 5, Ubuntu 24.04)

These steps also apply to any always-on Ubuntu 24.04 machine, arm64 or x86-64. Run them as your
normal admin account on the Pi. That account is **not** the offgit service identity.

> Status: the installer, the forced-command key, and the restrictions below were tested against
> a real unprivileged OpenSSH `sshd` on localhost (`tests/e2e/test_real_sshd.py`). An actual
> Raspberry Pi run is a **pending manual smoke test**; see the checklist at the end.

## 1. Find the Pi on your tailnet

```sh
tailscale status            # on any machine: shows the Pi's MagicDNS name, e.g. pi5
tailscale ip -4 pi5         # its 100.x.y.z address
```

offgit uses ordinary OpenSSH over the tailnet. It never configures Tailscale and never opens a
public port. Restrict who can reach the Pi's port 22 with your tailnet ACLs (and optionally
`ufw`). offgit makes no firewall changes.

**Tailscale SSH:** if Tailscale SSH is enabled on the Pi (`tailscale up --ssh`), connections to
port 22 *from the tailnet* are handled by Tailscale's SSH server instead of OpenSSH, and
`authorized_keys` forced commands are **not** applied. Do one of the following:

- disable Tailscale SSH on the Pi (`sudo tailscale set --ssh=false`), or
- point offgit at a dedicated OpenSSH port that Tailscale SSH does not intercept, e.g. run sshd on
  2222 and use `offgit configure --port 2222`.

Then confirm the restriction actually holds (step 5).

## 2. Install

```sh
URL=https://raw.githubusercontent.com/sjcsoftware/offgit/main/deploy/install-server.sh
curl -fsSL "$URL" | bash -s -- --dry-run                  # preview (no root needed)
curl -fsSL "$URL" | sudo bash                             # install
curl -fsSL "$URL" | sudo bash -s -- --with-backup-tools   # + restic and rclone
curl -fsSL "$URL" | sudo bash -s -- --version v0.1.0      # pin a release tag or branch
```

Piped from curl, the script downloads the offgit source for the latest release (or `main` while
there is none) from `github.com/sjcsoftware/offgit` into a temporary directory, and removes it
afterwards. To read the script before running it, `curl -fsSL "$URL" -o install-server.sh`, then
`sudo bash install-server.sh`. From a checkout, `sudo deploy/install-server.sh` installs that checkout.

What it does (idempotent; re-run it for upgrades):

| Path | Owner / mode | Purpose |
|---|---|---|
| user `offgit` | system user, shell `/bin/sh`, no usable password, no sudo | SSH identity for RPC only |
| `/opt/offgit/venv` | root, not writable by `offgit` | immutable application |
| `/etc/offgit/server.toml` | `root:offgit 0640` | server settings (never overwritten) |
| `/var/lib/offgit/` | `offgit 0700` | `store.sqlite3` (0600), `blobs/` (file contents), `uploads/` (partial uploads), `locks/`, `secrets/`, `.ssh/` |
| `/etc/systemd/system/offgit-backup*.{service,timer}` | root | backup only (not enabled by default) |

The service user's shell must stay a real shell (`/bin/sh`). `sshd` runs forced commands through
the user's shell, so `nologin` would break RPC. Interactive access is prevented by the
`restrict,command=` key options, not by the shell.

Manual equivalent, if you prefer not to run the script:

```sh
sudo apt-get install -y python3 python3-venv git openssh-server
sudo useradd --system --user-group --home-dir /var/lib/offgit --no-create-home --shell /bin/sh offgit
sudo usermod -p '*' offgit
sudo install -d -m 0700 -o offgit -g offgit /var/lib/offgit /var/lib/offgit/.ssh /var/lib/offgit/locks /var/lib/offgit/secrets
sudo install -m 0600 -o offgit -g offgit /dev/null /var/lib/offgit/.ssh/authorized_keys
sudo python3 -m venv /opt/offgit/venv
sudo /opt/offgit/venv/bin/pip install /path/to/offgit        # checkout or wheel
sudo install -d -m 0750 -o root -g offgit /etc/offgit
sudo install -m 0640 -o root -g offgit deploy/server.toml.example /etc/offgit/server.toml
sudo -u offgit env OFFGIT_SERVER_CONFIG=/etc/offgit/server.toml /opt/offgit/venv/bin/offgitd init-store
```

## 3. Add devices: `offgitd add`

Install the client on the device first (`uv tool install offgit`). Then, on the server, as **your
normal admin user** (not root, and not `offgit`):

```sh
offgitd add me@macbook                 # or a ~/.ssh/config alias:  offgitd add macbook
offgitd add me@workstation --name ws   # pick the device name (default: its host name)
offgitd devices                        # list
offgitd remove ws                      # revoke (files and server history are untouched)
```

`offgitd add` uses your existing SSH access to the device (`~/.ssh/config`, keys, agent,
known_hosts; it prompts if your SSH setup does). Over that connection it:

1. creates `~/.ssh/offgit_ed25519` on the device if missing. The private key never leaves the
   device; only the public key is read back.
2. pins this server's host key (`/etc/ssh/ssh_host_ed25519_key.pub`) in the device's
   `known_hosts`, under the name the device will use (`--server-host`, default: this machine's
   hostname, which resolves through Tailscale MagicDNS; add `--server-port` for a non-22 sshd).
   If the device already has a *different* key of the same type for that name, it changes
   nothing and warns you.
3. adds `restrict,command="/opt/offgit/venv/bin/offgitd rpc" <key> offgit:<name>` to
   `/var/lib/offgit/.ssh/authorized_keys`. It uses `sudo -u offgit` for that one write, so you
   may be asked for your sudo password. Re-running is a no-op.
4. runs `offgit configure` on the device, which also verifies the connection. If offgit isn't
   installed there yet, it prints the exact command to run on the device instead.

`restrict` disables PTY allocation, agent, port and X11 forwarding, and `~/.ssh/rc`. `command=`
forces the RPC server regardless of the command the client sends. Never give the `offgit` user
sudo, and never reuse your admin key for offgit.

## 4. Manual alternative (no SSH access from server to device)

On the device:

```sh
ssh-keygen -t ed25519 -f ~/.ssh/offgit_ed25519 -C "$(hostname -s)-offgit"
cat ~/.ssh/offgit_ed25519.pub
```

On the server, append `restrict,command="/opt/offgit/venv/bin/offgitd rpc" <that public key>` to
`/var/lib/offgit/.ssh/authorized_keys` (`sudoedit`; keep it `offgit:offgit`, mode 0600).

Pin the host key on the device. Compare fingerprints with the server's console first
(`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`):

```sh
ssh-keyscan -t ed25519 pi5 > /tmp/pi5.key && ssh-keygen -lf /tmp/pi5.key
cat /tmp/pi5.key >> ~/.ssh/known_hosts      # only if the fingerprints match
offgit configure --host pi5 --user offgit --identity ~/.ssh/offgit_ed25519
```

offgit always uses `StrictHostKeyChecking=yes` and `BatchMode=yes`. An unknown or changed host
key is a hard failure (exit 3), never a prompt.

## 5. Verify enforcement

On the device, run `offgit doctor`, then verify the forced command really applies. Both of these must fail to give you a shell:

```sh
ssh -i ~/.ssh/offgit_ed25519 offgit@pi5 id </dev/null     # prints an offgit JSON error, not uid=
ssh -tt -i ~/.ssh/offgit_ed25519 offgit@pi5               # "PTY allocation request failed"
```

If `id` prints `uid=...`, the key is not restricted, or Tailscale SSH is intercepting the
connection (step 1). Fix that before using offgit.

`offgit configure` accepts `--port`, `--identity`, `--server-binary` (if installed elsewhere),
`--connect-timeout`, `--operation-timeout`, `--stall-timeout`, `--device-name`, and
`--host-alias ALIAS=HOST`. You can also use an `~/.ssh/config` alias as `--host` and omit `--user`; offgit respects your OpenSSH
configuration.

## Upgrades

```sh
offgitd update            # latest release; --check to only look, --version X.Y.Z to pin
```

`offgitd update` re-runs the release's installer as root. It:
- snapshots the store into `/var/lib/offgit/pre-upgrade/`;
- upgrades `/opt/offgit/venv` and refreshes the systemd units;
- runs `offgitd migrate --yes` (a no-op when the schema is current), then verifies the store.

Clients upgrade themselves with `offgit update`.

Snapshots hard-link file contents, so they cost little space at first. They do keep versions
that were dropped later from being freed, so delete old `pre-upgrade/` snapshots once an upgrade
has proven itself.

If a new release changes the store schema, RPC answers `migration_required` until
`offgitd migrate --yes` has run (the installer does it). Migration takes its own consistent
pre-migration copy. Clients and servers negotiate the protocol version, and a mismatch fails
clearly (`unsupported_version`). Upgrade the server first, then clients.

**0.1.5** moves file contents out of SQLite into `blobs/` (schema 2) and speaks protocol v2,
which 0.1.4 servers reject. The installer also comments out the old default
`max_file_bytes = 8388608` / `max_project_bytes = 33554432` / `max_paths = 256` lines in
`server.toml`. Values you changed yourself are kept and still apply.

## Admin commands

Store commands re-run themselves as the `offgit` user through `sudo`, so plain `offgitd ...`
works from your admin account. The installer links `offgitd` into `/usr/local/bin`.

```sh
offgitd info          # paths, identity, usage, disk space, backup health
offgitd verify        # integrity, FKs, blob files (re-hashed; --quick: sizes only), manifests
offgitd projects
offgitd export --project github.com/o/r --destination /tmp/o-r-export
offgitd gc            # delete dropped versions, unreferenced files and partial uploads > 7 days old
```

Disk space: uploads are refused up front when they would leave less than
`free_space_reserve_bytes` free (`server.toml`; default: the smaller of 1 GiB and 5 % of the
disk). Versions of files over 1 GiB beyond each project's `offgit retention` are deleted
automatically.

`export` writes `manifest.json` plus `files/<path>` into a new empty directory, from one
consistent read. It is for humans and is not a transport or a backup.

## Renames

Repository renames and transfers change the canonical identity, and offgit never merges
identities automatically. To move documents to the new identity in v1:

1. On a clone whose `origin` points at the new URL (and whose ignored files are up to date),
   move `.git/offgit/` aside, then run `offgit init -f FILE...`. This creates the new project at
   revision 1 with the current content.
2. Other clones: after `git remote set-url origin <new>`, offgit reports `remote_changed`. Move
   `.git/offgit/` aside and run `offgit pull`; differing local files become explicit conflicts.
3. The old project and its full history remain on the server (`offgitd export --project
   <old identity>`).

## Pending manual smoke test (real Pi)

- [ ] the curl one-liner on the Pi completes; re-running changes nothing
- [ ] `id offgit` shows no sudo/admin groups; `offgitd verify` OK
- [ ] `offgitd add <you>@<device>` from the admin account; re-run is a no-op; `offgitd devices`
- [ ] the forced-command checks in step 5 behave as described over the tailnet
- [ ] `offgit doctor` from the workstation and from the MacBook
- [ ] `init` on the workstation, `pull` on the MacBook, edit and `push` both ways
- [ ] stop the Pi (or `tailscale down`): `offgit push` exits 3 with a clear message
