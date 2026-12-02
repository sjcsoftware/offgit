#!/usr/bin/env bash
# offgit server installer for Ubuntu 24.04 (arm64 / x86-64), e.g. a Raspberry Pi 5.
#
#   curl -fsSL https://raw.githubusercontent.com/sjcsoftware/offgit/main/deploy/install-server.sh | sudo bash
#   curl -fsSL ... | sudo bash -s -- --with-backup-tools --version v0.1.0
#
# Piped from curl, it downloads the offgit source from github.com/sjcsoftware/offgit (the
# latest release, or main if there is none yet; override with --version REF). Run from a
# checkout (sudo deploy/install-server.sh), it installs that checkout.
#
# Idempotent: safe to re-run for upgrades. It never edits firewalls, Tailscale,
# sshd_config, or existing authorized_keys entries, never deletes data, and never
# enables cloud backups on its own.
if [ -z "${BASH_VERSION:-}" ]; then
  echo "error: run this installer with bash (curl ... | sudo bash)" >&2
  exit 1
fi
set -euo pipefail

REPO="sjcsoftware/offgit"
SERVICE_USER="offgit"
APP_DIR="/opt/offgit"
VENV="${APP_DIR}/venv"
DATA_DIR="/var/lib/offgit"
CONF_DIR="/etc/offgit"
UNIT_DIR="/etc/systemd/system"

usage() {
  cat <<'USAGE'
usage: install-server.sh [--version REF] [--source PATH] [--with-backup-tools]
                         [--enable-backup-timer] [--dry-run]

  --version REF          git tag or branch to download (default: latest release, else main)
  --source PATH          install from a local checkout/sdist directory or .whl instead
  --with-backup-tools    also apt-install restic and rclone
  --enable-backup-timer  enable the hourly backup timer (configure backups first)
  --dry-run              print what would be done; change nothing
USAGE
  exit "${1:-0}"
}

fetch_source() {
  # Download and unpack the repository at a ref into a private temp dir.
  local ref="$1" tmp
  if [[ -z "${ref}" ]]; then
    ref="$(curl -fsSL "https://api.github.com/repos/${REPO}/releases/latest" 2>/dev/null \
      | sed -n 's/^ *"tag_name": *"\([^"]*\)".*/\1/p' | head -n 1 || true)"
    ref="${ref:-main}"
  fi
  if [[ ! "${ref}" =~ ^[A-Za-z0-9._/-]+$ ]]; then
    echo "error: invalid --version ${ref}" >&2
    exit 2
  fi
  tmp="$(mktemp -d)"
  TMP_DIR="${tmp}"
  trap 'rm -rf -- "${TMP_DIR}"' EXIT
  echo "downloading ${REPO}@${ref}"
  curl -fsSL "https://codeload.github.com/${REPO}/tar.gz/${ref}" | tar -xz -C "${tmp}"
  SOURCE="$(find "${tmp}" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  SCRIPT_DIR="${SOURCE}/deploy"
}

main() {
# Application files must be world-readable (the offgit user runs them); never inherit a
# stricter umask from the caller (offgitd itself runs with 077).
umask 022
WITH_BACKUP_TOOLS=0
ENABLE_TIMER=0
DRY_RUN=0
VERSION=""
SOURCE=""
SCRIPT_DIR=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION="$2"; shift 2 ;;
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

# Local checkout (script run from deploy/) or piped from curl (download the repo).
local_dir=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  local_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi
if [[ -z "${SOURCE}" && -z "${VERSION}" && -n "${local_dir}" && -f "${local_dir}/server.toml.example" ]]; then
  SCRIPT_DIR="${local_dir}"
  SOURCE="$(cd "${SCRIPT_DIR}/.." && pwd)"
elif [[ -n "${SOURCE}" ]]; then
  if [[ -n "${local_dir}" && -f "${local_dir}/server.toml.example" ]]; then
    SCRIPT_DIR="${local_dir}"
  else
    user_source="${SOURCE}"
    fetch_source "${VERSION}"   # only for the deploy/ files (units, config template)
    SOURCE="${user_source}"
  fi
else
  command -v curl >/dev/null || { echo "error: curl is required" >&2; exit 1; }
  fetch_source "${VERSION}"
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

# 4. Before upgrading an existing install, take a consistent snapshot of the store.
old_bin=""
for b in "${VENV}/bin/offgitd" "${VENV}/bin/offgit-server"; do
  if [[ -x "$b" ]]; then old_bin="$b"; break; fi
done
if [[ -n "${old_bin}" && -e "${DATA_DIR}/store.sqlite3" ]]; then
  snap="${DATA_DIR}/pre-upgrade/$(date -u +%Y%m%dT%H%M%SZ)"
  run install -d -m 0700 -o "${SERVICE_USER}" -g "${SERVICE_USER}" "${DATA_DIR}/pre-upgrade"
  run sudo -u "${SERVICE_USER}" env OFFGIT_SERVER_CONFIG="${CONF_DIR}/server.toml" \
      "${old_bin}" snapshot --destination "${snap}"
fi

# 5. Immutable, root-owned application virtualenv; offgitd on PATH.
run install -d -m 0755 -o root -g root "${APP_DIR}"
if [[ ! -x "${VENV}/bin/python" ]]; then
  run python3 -m venv "${VENV}"
fi
run "${VENV}/bin/python" -m pip install --upgrade --no-input --disable-pip-version-check "${SOURCE}"
# offgitd is a server-only command: the PyPI package installs only the client ("offgit"),
# so the server entry point is created here, inside the server's own venv.
echo "+ write ${VENV}/bin/offgitd"
if [[ "${DRY_RUN}" -eq 0 ]]; then
  printf '#!%s\nimport sys\nfrom offgit.server.cli import main\nsys.exit(main())\n' \
    "${VENV}/bin/python" > "${VENV}/bin/offgitd.tmp"
  chmod 0755 "${VENV}/bin/offgitd.tmp"
  mv -f "${VENV}/bin/offgitd.tmp" "${VENV}/bin/offgitd"
fi
run chown -R root:root "${APP_DIR}"
run chmod -R a+rX,go-w "${APP_DIR}"   # also repairs installs damaged by offgitd 0.1.1/0.1.2 update
run ln -sfn "${VENV}/bin/offgitd" /usr/local/bin/offgitd
# 0.1.0 named the server "offgit-server"; keep that name only if authorized_keys still uses it.
if grep -qs "offgit-server rpc" "${DATA_DIR}/.ssh/authorized_keys"; then
  run ln -sfn offgitd "${VENV}/bin/offgit-server"
fi

# 6. Server configuration (never overwritten).
run install -d -m 0750 -o root -g "${SERVICE_USER}" "${CONF_DIR}"
if [[ ! -e "${CONF_DIR}/server.toml" ]]; then
  run install -m 0640 -o root -g "${SERVICE_USER}" "${SCRIPT_DIR}/server.toml.example" "${CONF_DIR}/server.toml"
fi
# Up to 0.1.4 the example pinned the old small-file caps; comment out exactly those default
# lines so upgraded servers get the 0.1.5 behaviour (only free disk space limits size).
# Values an administrator changed are kept.
OLD_LIMITS='^(max_file_bytes = 8388608|max_project_bytes = 33554432|max_paths = 256)[[:space:]]*$'
if grep -Eqs "${OLD_LIMITS}" "${CONF_DIR}/server.toml"; then
  echo "server.toml: commenting out the pre-0.1.5 default size limits"
  run sed -i -E "s/${OLD_LIMITS}/# \\1  # pre-0.1.5 default, no longer applied/" "${CONF_DIR}/server.toml"
fi

# 7. Store (created once; existing stores are kept; back up before upgrades that migrate).
if [[ ! -e "${DATA_DIR}/store.sqlite3" ]]; then
  run sudo -u "${SERVICE_USER}" env OFFGIT_SERVER_CONFIG="${CONF_DIR}/server.toml" \
      "${VENV}/bin/offgitd" init-store
else
  echo "store exists: ${DATA_DIR}/store.sqlite3 (kept)"
  if [[ "${DRY_RUN}" -eq 0 ]]; then
    # schema upgrades (e.g. 0.1.5 moves file contents out of SQLite); keeps a pre-migration copy
    sudo -u "${SERVICE_USER}" env OFFGIT_SERVER_CONFIG="${CONF_DIR}/server.toml" \
      "${VENV}/bin/offgitd" migrate --yes || {
        echo "warning: store migration failed; see docs/server-setup.md#upgrades" >&2; }
    sudo -u "${SERVICE_USER}" env OFFGIT_SERVER_CONFIG="${CONF_DIR}/server.toml" \
      "${VENV}/bin/offgitd" verify --quick || {
        echo "warning: store verification failed or migration required; see docs/server-setup.md#upgrades" >&2; }
  fi
fi

# 8. systemd units (backup only; RPC needs no daemon).
for unit in offgit-backup.service offgit-backup.timer offgit-backup-retention.service offgit-backup-retention.timer; do
  run install -m 0644 -o root -g root "${SCRIPT_DIR}/${unit}" "${UNIT_DIR}/${unit}"
done
run systemctl daemon-reload
if [[ "${ENABLE_TIMER}" -eq 1 ]]; then
  run systemctl enable --now offgit-backup.timer
fi

cat <<EOF

offgitd installed: $( [[ "${DRY_RUN}" -eq 0 ]] && "${VENV}/bin/offgitd" --version || echo "(dry run)")

Next steps:
  1. Add each device, as your normal user (uses your existing SSH access to it):
       offgitd add <user>@<device>
  2. Check: offgitd devices    and, on the device: offgit doctor
  3. Optional cloud backups: docs/backup-and-recovery.md (rclone config, offgitd backup-init,
       then: sudo systemctl enable --now offgit-backup.timer)
  Later: offgitd update
EOF
}

main "$@"
