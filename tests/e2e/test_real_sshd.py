"""Real OpenSSH end-to-end test.

Starts an unprivileged ``sshd`` on a random localhost port with a
``restrict,command="... offgit-server rpc"`` key, then drives the real ``ssh``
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
    server_bin = Path(sys.executable).parent / "offgit-server"
    if not server_bin.exists():
        pytest.skip("offgit-server entry point not installed in this environment")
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
