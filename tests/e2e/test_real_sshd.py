"""Real OpenSSH end-to-end test.

Starts an unprivileged ``sshd`` on a random localhost port with a
``restrict,command="... offgitd rpc"`` key, then drives the real ``ssh``
client through offgit.  Verifies the forced command, no-PTY, no-forwarding and
strict host-key behavior.  Skipped when ``sshd`` is not installed.
"""

from __future__ import annotations

import getpass
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import git, run_offgit

SSHD = next((p for p in ("/usr/sbin/sshd", "/usr/local/sbin/sshd") if os.access(p, os.X_OK)), None)
pytestmark = pytest.mark.skipif(
    SSHD is None or shutil.which("ssh-keygen") is None or shutil.which("ssh") is None,
    reason="OpenSSH server/client not installed",
)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def sshd(tmp_path: Path, server, monkeypatch):  # type: ignore[no-untyped-def]
    d = tmp_path / "sshd"
    d.mkdir()
    for key in ("hostkey", "clientkey", "strangerkey"):
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(d / key)], check=True
        )
    server_bin = Path(sys.executable).parent / "offgitd"
    if not server_bin.exists():
        pytest.skip("offgitd entry point not installed in this environment")
    (d / "authorized_keys").write_text(
        f'restrict,command="env OFFGIT_SERVER_CONFIG={server.config_path} {server_bin} rpc" '
        + (d / "clientkey.pub").read_text()
    )
    (d / "authorized_keys").chmod(0o600)
    port = free_port()
    (d / "sshd_config").write_text(
        f"Port {port}\nListenAddress 127.0.0.1\nHostKey {d}/hostkey\n"
        f"AuthorizedKeysFile {d}/authorized_keys\nPasswordAuthentication no\n"
        f"KbdInteractiveAuthentication no\nUsePAM no\nStrictModes no\nPidFile {d}/sshd.pid\n"
        "LogLevel VERBOSE\n"
    )
    host_pub = " ".join((d / "hostkey.pub").read_text().split()[:2])
    (d / "known_hosts").write_text(f"[127.0.0.1]:{port} {host_pub}\n")
    (d / "empty_known_hosts").write_text("")
    wrapper = d / "ssh"
    wrapper.write_text(
        f'#!/bin/sh\nexec ssh -F /dev/null -o UserKnownHostsFile="${{KH:-{d}/known_hosts}}" "$@"\n'
    )
    wrapper.chmod(0o755)
    proc = subprocess.run(
        [SSHD, "-f", str(d / "sshd_config"), "-E", str(d / "sshd.log")], check=False
    )
    if proc.returncode != 0:
        pytest.skip("could not start an unprivileged sshd")
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    monkeypatch.setenv("OFFGIT_SSH", str(wrapper))
    user = getpass.getuser()
    base = ["ssh", "-F", "/dev/null", "-o", f"UserKnownHostsFile={d}/known_hosts", "-o", "BatchMode=yes",
            "-p", str(port)]  # fmt: skip
    try:
        yield {"dir": d, "port": port, "user": user, "ssh": base}
    finally:
        try:
            os.kill(int((d / "sshd.pid").read_text()), 15)
        except (OSError, ValueError):
            pass


def test_real_ssh_roundtrip_and_restrictions(sshd, make_repo, tmp_path) -> None:  # type: ignore[no-untyped-def]
    d, port, user = sshd["dir"], sshd["port"], sshd["user"]
    p = run_offgit(
        tmp_path, "configure", "--host", "127.0.0.1", "--port", str(port), "--user", user,
        "--identity", str(d / "clientkey"),
    )  # fmt: skip
    assert p.returncode == 0, p.stderr

    a = make_repo("a", files={"AGENTS.md": b"agents\n", "PLAN.md": b"plan\r\n"})
    b = make_repo("b", remote="git@github.com:reflopai/reflop.git")
    assert run_offgit(a, "init", "-f", "AGENTS.md", "PLAN.md").returncode == 0
    assert run_offgit(b, "pull").returncode == 0
    assert (b / "PLAN.md").read_bytes() == b"plan\r\n"
    (b / "PLAN.md").write_bytes(b"v2\n")
    assert run_offgit(b, "push").returncode == 0
    assert run_offgit(a, "pull").returncode == 0
    assert (a / "PLAN.md").read_bytes() == b"v2\n"
    assert git(a, "status", "--porcelain") == ""

    key = ["-i", str(d / "clientkey"), f"{user}@127.0.0.1"]
    # forced command: the requested command never runs
    out = subprocess.run(
        [*sshd["ssh"], *key, "--", "id"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    assert '"ok":false' in out.stdout and "uid=" not in out.stdout
    # no PTY
    out = subprocess.run(
        [*sshd["ssh"], "-tt", *key],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    assert "PTY allocation request failed" in out.stdout + out.stderr
    # no port forwarding
    lport = free_port()
    fwd = subprocess.Popen(
        [*sshd["ssh"], "-N", "-L", f"{lport}:127.0.0.1:{port}", *key],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", lport), timeout=1) as s:
                    s.settimeout(3)
                    assert s.recv(10) == b""
                break
            except ConnectionRefusedError:
                time.sleep(0.1)
        time.sleep(0.3)
    finally:
        fwd.terminate()
        _, err = fwd.communicate(timeout=10)
    assert "administratively prohibited" in err
    # unauthorized key
    out = subprocess.run(
        [*sshd["ssh"], "-i", str(d / "strangerkey"), f"{user}@127.0.0.1", "true"],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30,
    )  # fmt: skip
    assert out.returncode == 255
    # unknown host key -> connectivity failure (exit 3), never a silent success
    p = run_offgit(a, "status", "--json", env={"KH": str(d / "empty_known_hosts")})
    assert p.returncode == 3
    assert json.loads(p.stdout)["error"]["code"] == "ssh_failed"


def test_offgitd_add_devices_remove(sshd, make_repo, server, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """`offgitd add` over real SSH: creates the device key, pins the host key, authorizes it,
    configures offgit on the device; the device then syncs; `remove` revokes it."""
    d, port, user = sshd["dir"], sshd["port"], sshd["user"]
    venv_bin = Path(sys.executable).parent
    # Sandboxed "device": an admin key whose session gets its own HOME, PATH and ssh wrapper,
    # so nothing touches the real ~/.ssh.
    dev = tmp_path / "devhome"
    (dev / ".local" / "bin").mkdir(parents=True)
    (dev / ".local" / "bin" / "offgit").symlink_to(venv_bin / "offgit")
    dev_ssh = tmp_path / "dev-ssh"
    dev_ssh.write_text(
        '#!/bin/sh\nexec ssh -F /dev/null -o UserKnownHostsFile="$HOME/.ssh/known_hosts" "$@"\n'
    )
    dev_ssh.chmod(0o755)
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(d / "adminkey")], check=True
    )
    env_setup = (
        f"export HOME={dev} PATH={dev}/.local/bin:/usr/bin:/bin OFFGIT_SSH={dev_ssh} "
        f"OFFGIT_CONFIG={dev}/.config/offgit/config.toml GIT_CONFIG_GLOBAL=/dev/null"
    )
    with open(d / "authorized_keys", "a") as fh:
        fh.write(
            f'command="{env_setup}; eval \\"$SSH_ORIGINAL_COMMAND\\"" '
            + (d / "adminkey.pub").read_text()
        )
    admin_ssh = tmp_path / "admin-ssh"
    admin_ssh.write_text(
        f'#!/bin/sh\nexec ssh -F /dev/null -o BatchMode=yes -o UserKnownHostsFile={d}/known_hosts -i {d}/adminkey "$@"\n'
    )
    admin_ssh.chmod(0o755)

    def offgitd(*args: str) -> subprocess.CompletedProcess[str]:
        env = dict(
            os.environ, OFFGIT_SSH=str(admin_ssh), OFFGIT_SERVER_CONFIG=str(server.config_path)
        )
        common = ["--service-user", user, "--authorized-keys", str(d / "authorized_keys")]
        return subprocess.run(
            [str(venv_bin / "offgitd"), *args, *common],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )

    add = [f"{user}@127.0.0.1", "--port", str(port), "--name", "laptop", "--server-host", "127.0.0.1",
           "--server-port", str(port), "--host-key", str(d / "hostkey.pub")]  # fmt: skip
    p = offgitd("add", *add)
    assert p.returncode == 0, p.stdout + p.stderr
    assert (
        "key created" in p.stdout
        and "host key pinned" in p.stdout
        and "offgit configured" in p.stdout
    )
    assert (dev / ".ssh" / "offgit_ed25519").exists()
    assert f"[127.0.0.1]:{port} ssh-ed25519" in (dev / ".ssh" / "known_hosts").read_text()
    lines = [x for x in (d / "authorized_keys").read_text().splitlines() if "offgit:laptop" in x]
    assert len(lines) == 1 and lines[0].startswith('restrict,command="env OFFGIT_SERVER_CONFIG=')
    # idempotent
    p = offgitd("add", *add)
    assert p.returncode == 0 and "(present)" in p.stdout and "already known" in p.stdout
    assert (d / "authorized_keys").read_text().count("offgit:laptop") == 1
    p = offgitd("devices", "--json")
    assert "laptop" in [x["name"] for x in json.loads(p.stdout)]  # plus the fixture's own key

    # the device now syncs through the key offgitd added (its own HOME, config, known_hosts)
    repo = make_repo("devrepo", files={"AGENTS.md": b"from the device\n"})
    dev_env = {
        "HOME": str(dev),
        "OFFGIT_SSH": str(dev_ssh),
        "OFFGIT_CONFIG": f"{dev}/.config/offgit/config.toml",
    }
    r = run_offgit(repo, "init", "-f", "AGENTS.md", env=dev_env)
    assert r.returncode == 0, r.stdout + r.stderr

    p = offgitd("remove", "laptop")
    assert p.returncode == 0 and "removed laptop" in p.stdout
    assert "offgit:laptop" not in (d / "authorized_keys").read_text()
    r = run_offgit(repo, "status", "--json", env=dev_env)
    assert r.returncode == 3  # revoked
    assert offgitd("remove", "laptop").returncode == 2
