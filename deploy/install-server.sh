#!/usr/bin/env bash
# offgit server installer for Ubuntu 24.04 (arm64 / x86-64), e.g. a Raspberry Pi 5.
#
# Idempotent: safe to re-run for upgrades. It never edits firewalls, Tailscale,
# sshd_config, or existing authorized_keys entries, never pipes curl into a shell,
# never deletes data, and never enables cloud backups on its own.
#
# Usage (as an admin with sudo, from a checkout or unpacked sdist of offgit):
#   sudo deploy/install-server.sh [--source PATH] [--with-backup-tools] [--enable-backup-timer]
#                                [--dry-run]
set -euo pipefail

SERVICE_USER="offgit"
APP_DIR="/opt/offgit"
VENV="${APP_DIR}/venv"
DATA_DIR="/var/lib/offgit"
CONF_DIR="/etc/offgit"
UNIT_DIR="/etc/systemd/system"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE="$(cd "${SCRIPT_DIR}/.." && pwd)"
WITH_BACKUP_TOOLS=0
ENABLE_TIMER=0
DRY_RUN=0

usage() { sed -n '2,12p' "$0"; exit "${1:-0}"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --source) SOURCE="$2"; shift 2 ;;
    --with-backup-tools) WITH_BACKUP_TOOLS=1; shift ;;
    --enable-backup-timer) ENABLE_TIMER=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage 0 ;;
    *) echo "unknown option: $1" >&2; usage 2 ;;
  esac
done

run() {
  echo "+ $*"
  if [[ "${DRY_RUN}" -eq 0 ]]; then "$@"; fi
}

if [[ "${DRY_RUN}" -eq 0 && "$(id -u)" -ne 0 ]]; then
  echo "error: run with sudo (root is needed to create the service user and /opt, /etc, /var/lib paths)" >&2
  exit 1
fi

if [[ ! -f "${SOURCE}/pyproject.toml" && ! "${SOURCE}" =~ \.whl$ ]]; then
  echo "error: --source must be an offgit checkout/sdist directory or a .whl file" >&2
  exit 2
fi

echo "== offgit server install =="
echo "source: ${SOURCE}"

# 1. Packages (only what is missing; distro packages only).
pkgs=(python3 python3-venv git openssh-server)
if [[ "${WITH_BACKUP_TOOLS}" -eq 1 ]]; then pkgs+=(restic rclone); fi
missing=()
for p in "${pkgs[@]}"; do
  dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p")
done
if [[ ${#missing[@]} -gt 0 ]]; then
  run apt-get update
  run apt-get install -y --no-install-recommends "${missing[@]}"
fi

# 2. Dedicated service user: no sudo, real shell (required for the forced command),
#    no usable password (key-only), home = data directory.
if ! id "${SERVICE_USER}" >/dev/null 2>&1; then
  run useradd --system --user-group --home-dir "${DATA_DIR}" --no-create-home \
      --shell /bin/sh --comment "offgit server" "${SERVICE_USER}"
  run usermod -p '*' "${SERVICE_USER}"
fi
if id -nG "${SERVICE_USER}" 2>/dev/null | tr ' ' '\n' | grep -qxE 'sudo|admin|wheel'; then
  echo "error: ${SERVICE_USER} must not be in an admin group" >&2
  exit 1
fi

# 3. Data directory (owner-writable, private).
run install -d -m 0700 -o "${SERVICE_USER}" -g "${SERVICE_USER}" "${DATA_DIR}"
run install -d -m 0700 -o "${SERVICE_USER}" -g "${SERVICE_USER}" "${DATA_DIR}/.ssh"
run install -d -m 0700 -o "${SERVICE_USER}" -g "${SERVICE_USER}" "${DATA_DIR}/locks"
run install -d -m 0700 -o "${SERVICE_USER}" -g "${SERVICE_USER}" "${DATA_DIR}/secrets"
if [[ ! -e "${DATA_DIR}/.ssh/authorized_keys" ]]; then
  run install -m 0600 -o "${SERVICE_USER}" -g "${SERVICE_USER}" /dev/null "${DATA_DIR}/.ssh/authorized_keys"
fi

# 4. Immutable, root-owned application virtualenv.
run install -d -m 0755 -o root -g root "${APP_DIR}"
if [[ ! -x "${VENV}/bin/python" ]]; then
  run python3 -m venv "${VENV}"
fi
run "${VENV}/bin/python" -m pip install --upgrade --no-input --disable-pip-version-check "${SOURCE}"
run chown -R root:root "${APP_DIR}"
run chmod -R go-w "${APP_DIR}"

# 5. Server configuration (never overwritten).
run install -d -m 0750 -o root -g "${SERVICE_USER}" "${CONF_DIR}"
if [[ ! -e "${CONF_DIR}/server.toml" ]]; then
  run install -m 0640 -o root -g "${SERVICE_USER}" "${SCRIPT_DIR}/server.toml.example" "${CONF_DIR}/server.toml"
fi

# 6. Store (created once; existing stores are kept; back up before upgrades that migrate).
if [[ ! -e "${DATA_DIR}/store.sqlite3" ]]; then
  run sudo -u "${SERVICE_USER}" env OFFGIT_SERVER_CONFIG="${CONF_DIR}/server.toml" \
      "${VENV}/bin/offgit-server" init-store
else
  echo "store exists: ${DATA_DIR}/store.sqlite3 (kept)"
  if [[ "${DRY_RUN}" -eq 0 ]]; then
    sudo -u "${SERVICE_USER}" env OFFGIT_SERVER_CONFIG="${CONF_DIR}/server.toml" \
      "${VENV}/bin/offgit-server" verify || {
        echo "warning: store verification failed or migration required; see docs/server-setup.md#upgrades" >&2; }
  fi
fi

# 7. systemd units (backup only; RPC needs no daemon).
for unit in offgit-backup.service offgit-backup.timer offgit-backup-retention.service offgit-backup-retention.timer; do
  run install -m 0644 -o root -g root "${SCRIPT_DIR}/${unit}" "${UNIT_DIR}/${unit}"
done
run systemctl daemon-reload
if [[ "${ENABLE_TIMER}" -eq 1 ]]; then
  run systemctl enable --now offgit-backup.timer
fi

cat <<EOF

offgit-server installed: $( [[ "${DRY_RUN}" -eq 0 ]] && "${VENV}/bin/offgit-server" --version || echo "(dry run)")

Next steps (see docs/server-setup.md):
  1. For each client device, append ONE line to ${DATA_DIR}/.ssh/authorized_keys:
       restrict,command="${VENV}/bin/offgit-server rpc" ssh-ed25519 AAAA... device-offgit
  2. Verify the SSH host key fingerprint on this machine's console:
       ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
  3. On each client: offgit configure --host <tailscale-name> --user ${SERVICE_USER} --identity ~/.ssh/offgit_ed25519
  4. Optional cloud backups: docs/backup-and-recovery.md (rclone config, backup-init, then
       sudo systemctl enable --now offgit-backup.timer)
EOF
