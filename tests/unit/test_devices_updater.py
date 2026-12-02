import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from offgit import updater
from offgit.server.devices import (
    DeviceError,
    authorized_line,
    default_label,
    device_script,
    forced_command,
    keys_add,
    keys_list,
    keys_remove,
    parse_public_key,
    parse_target,
)

pytestmark = pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen missing")


def make_key(tmp_path: Path, name: str = "k") -> str:
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "c", "-f", str(tmp_path / name)],
        check=True,
    )
    return (tmp_path / f"{name}.pub").read_text()


def test_parse_public_key_and_fingerprint(tmp_path: Path) -> None:
    text = make_key(tmp_path)
    key = parse_public_key(text)
    fp = subprocess.run(
        ["ssh-keygen", "-lf", str(tmp_path / "k.pub")], capture_output=True, text=True
    ).stdout.split()[1]
    assert key.keytype == "ssh-ed25519" and key.fingerprint == fp


@pytest.mark.parametrize(
    "bad",
    ["", "ssh-ed25519", "ssh-dss AAAA", "ssh-ed25519 !!!", "ssh-ed25519 AAAAB3NzaC1yc2EAAAADAQABAAABAQ== x",
     'command="sh" ssh-ed25519 AAAA'],
)  # fmt: skip
def test_parse_public_key_rejects(bad: str) -> None:
    with pytest.raises(DeviceError):
        parse_public_key(bad)


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("mac", (None, "mac")),
        ("me@mac.tail1.ts.net", ("me", "mac.tail1.ts.net")),
        ("u@100.64.0.2", ("u", "100.64.0.2")),
    ],
)
def test_parse_target(target: str, expected: tuple) -> None:  # type: ignore[type-arg]
    assert parse_target(target) == expected


@pytest.mark.parametrize(
    "target", ["-oProxyCommand=x", "a b", "u@", "@h", "u@h;id", "$(id)@h", "u@h/x", "u@.."]
)
def test_parse_target_rejects(target: str) -> None:
    with pytest.raises(DeviceError):
        parse_target(target)


def test_default_label() -> None:
    assert default_label("macbook.tail1.ts.net") == "macbook"
    assert default_label("100.64.0.2") == "100-64-0-2"


def test_forced_command_validation() -> None:
    assert (
        forced_command("/opt/offgit/venv/bin/offgitd", None) == "/opt/offgit/venv/bin/offgitd rpc"
    )
    for bad in ("offgitd", "/opt/x y", '/opt/x"', "/opt/x;id"):
        with pytest.raises(DeviceError):
            forced_command(bad, None)
    with pytest.raises(DeviceError):
        forced_command("/opt/offgitd", "/etc/a b.toml")


def test_keys_add_remove_list_idempotent(tmp_path: Path) -> None:
    ak = tmp_path / "ssh" / "authorized_keys"
    ak.parent.mkdir()
    ak.write_text("# keep me\nssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExisting admin\n")
    key = parse_public_key(make_key(tmp_path, "a"))
    cmd = forced_command("/opt/offgit/venv/bin/offgitd", None)
    assert keys_add(ak, key, "laptop", cmd) == "added"
    assert keys_add(ak, key, "laptop", cmd) == "present"
    lines = ak.read_text().splitlines()
    assert lines[:2] == ["# keep me", "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExisting admin"]
    assert lines[2] == authorized_line(key, "laptop", cmd)
    assert lines[2].startswith('restrict,command="/opt/offgit/venv/bin/offgitd rpc" ssh-ed25519 ')
    assert oct(ak.stat().st_mode & 0o777) == "0o600"
    other = parse_public_key(make_key(tmp_path, "b"))
    with pytest.raises(DeviceError, match="already used"):
        keys_add(ak, other, "laptop", cmd)
    assert [d["name"] for d in keys_list(ak)] == ["laptop"]
    assert keys_remove(ak, "laptop") == 1
    assert keys_remove(ak, "laptop") == 0
    assert ak.read_text().splitlines() == lines[:2]


def test_keys_add_refuses_unrestricted_duplicate(tmp_path: Path) -> None:
    ak = tmp_path / "authorized_keys"
    text = make_key(tmp_path)
    ak.write_text(text)
    with pytest.raises(DeviceError, match="without the offgit restriction"):
        keys_add(ak, parse_public_key(text), "x", "/opt/offgitd rpc")


def test_legacy_offgit_server_lines_are_listed(tmp_path: Path) -> None:
    ak = tmp_path / "authorized_keys"
    key = parse_public_key(make_key(tmp_path))
    ak.write_text(
        f'restrict,command="/opt/offgit/venv/bin/offgit-server rpc" {key.keytype} {key.blob} mac-offgit\n'
    )
    assert keys_list(ak) == [
        {
            "name": "mac-offgit",
            "keytype": "ssh-ed25519",
            "fingerprint": key.fingerprint,
            "restricted": True,
        }
    ]
    assert keys_remove(ak, "mac-offgit") == 1


def test_device_script_runs_in_sandbox_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    host_key = parse_public_key(make_key(tmp_path, "host"))
    kh = f"[pi5]:2222 {host_key.keytype} {host_key.blob}"
    script = device_script("laptop", kh, "[pi5]:2222")
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    out = subprocess.run(
        ["sh", "-s"], input=script, capture_output=True, text=True, env=env, check=True
    ).stdout
    assert "OFFGIT_KEY created" in out and "OFFGIT_KNOWN_HOSTS added" in out
    assert (home / ".ssh/offgit_ed25519").exists()
    out2 = subprocess.run(
        ["sh", "-s"], input=script, capture_output=True, text=True, env=env, check=True
    ).stdout
    assert "OFFGIT_KEY existing" in out2 and "OFFGIT_KNOWN_HOSTS present" in out2
    assert (home / ".ssh/known_hosts").read_text().count("pi5") == 1
    other = parse_public_key(make_key(tmp_path, "other"))
    conflict = device_script("laptop", f"[pi5]:2222 {other.keytype} {other.blob}", "[pi5]:2222")
    out3 = subprocess.run(
        ["sh", "-s"], input=conflict, capture_output=True, text=True, env=env, check=True
    ).stdout
    assert "OFFGIT_KNOWN_HOSTS conflict" in out3
    assert (home / ".ssh/known_hosts").read_text().count("pi5") == 1


def test_device_script_quotes_hostile_label(tmp_path: Path) -> None:
    script = device_script("x'; touch pwned; '", None, None)
    home = tmp_path / "h"
    home.mkdir()
    subprocess.run(["sh", "-s"], input=script, cwd=tmp_path, capture_output=True, text=True,
                   env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, check=False)  # fmt: skip
    assert not (tmp_path / "pwned").exists()


# ------------------------------------------------------------------------- updater


def test_version_compare() -> None:
    assert updater.is_newer("0.1.1", "0.1.0")
    assert updater.is_newer("0.10.0", "0.9.9")
    assert not updater.is_newer("0.1.0", "0.1.0")
    assert not updater.is_newer("0.1.0", "0.1.1")
    for bad in ("1.0; rm -rf /", "../x", "", "v1.0.0"):
        with pytest.raises(updater.UpdateError):
            updater.validate_version(bad)


def test_latest_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        updater, "_fetch", lambda url, limit, timeout=20: b'{"info": {"version": "0.2.0"}}'
    )
    assert updater.latest_version() == "0.2.0"
    monkeypatch.setattr(
        updater, "_fetch", lambda url, limit, timeout=20: b'{"info": {"version": "x;y"}}'
    )
    with pytest.raises(updater.UpdateError):
        updater.latest_version()


def test_install_method_and_argv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    uvdir = tmp_path / ".local/share/uv/tools/offgit"
    uvdir.mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(uvdir))
    assert updater.client_install_method() == "uv"
    monkeypatch.setattr(updater.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert updater.client_upgrade_argv("uv", "0.2.0") == [
        "/usr/bin/uv",
        "tool",
        "install",
        "--force",
        "--refresh-package",
        "offgit",
        "offgit==0.2.0",
    ]
    assert updater.client_upgrade_argv("pipx", "0.2.0") == [
        "/usr/bin/pipx",
        "install",
        "--force",
        "--pip-args=--no-cache-dir",
        "offgit==0.2.0",
    ]
    pipx = tmp_path / ".local/share/pipx/venvs/offgit"
    pipx.mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(pipx))
    assert updater.client_install_method() == "pipx"
    assert updater.client_upgrade_argv("venv", "0.2.0")[1:] == [
        "-m",
        "pip",
        "install",
        "--upgrade",
        "--no-cache-dir",
        "offgit==0.2.0",
    ]
    with pytest.raises(updater.UpdateError):
        updater.client_upgrade_argv("system", "0.2.0")


def test_server_update_refuses_unmanaged_install(tmp_path: Path) -> None:
    env = dict(os.environ)
    proc = subprocess.run(
        [sys.executable, "-m", "offgit.server.cli", "update", "--version", "9.9.9"],
        capture_output=True, text=True, env=env, check=False,
    )  # fmt: skip
    assert proc.returncode == 2 and "not installed by the offgit server installer" in proc.stderr


def test_offgit_update_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    import json as _json

    from typer.testing import CliRunner

    from offgit import __version__
    from offgit.cli import app

    runner = CliRunner()
    monkeypatch.setattr(updater, "latest_version", lambda: __version__)
    r = runner.invoke(app, ["update", "--json"])
    assert r.exit_code == 0 and _json.loads(r.stdout)["summary"].endswith("is up to date")
    monkeypatch.setattr(updater, "latest_version", lambda: "99.0.0")
    r = runner.invoke(app, ["update", "--check", "--json"])
    doc = _json.loads(r.stdout)
    assert r.exit_code == 0 and doc["update_available"] is True
    ran: list[list[str]] = []
    monkeypatch.setattr(updater, "client_install_method", lambda: "venv")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kw: ran.append(argv) or subprocess.CompletedProcess(argv, 0),
    )
    r = runner.invoke(app, ["update", "--json"])
    assert r.exit_code == 0, r.stdout
    assert ran[0][-1] == "offgit==99.0.0"
    monkeypatch.setattr(updater, "client_install_method", lambda: "system")
    r = runner.invoke(app, ["update", "--json"])
    assert r.exit_code == 2 and _json.loads(r.stdout)["error"]["code"] == "update_unsupported"


def test_can_write_directly_with_unreadable_service_home(tmp_path: Path) -> None:
    """Regression (0.1.1): an admin can't even stat() the offgit user's 0700 ~/.ssh."""
    from offgit.server.devices import can_write_directly

    if os.geteuid() == 0:
        pytest.skip("root can always stat")
    ssh = tmp_path / "offgit-home" / ".ssh"
    ssh.mkdir(parents=True)
    (ssh / "authorized_keys").write_text("")
    ssh.parent.chmod(0o000)
    try:
        assert can_write_directly(ssh / "authorized_keys", "no-such-offgit-user") is False
    finally:
        ssh.parent.chmod(0o700)


def test_server_update_runs_installer_with_umask_022(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression (0.1.2): the installer inherited offgitd's umask 077, so pip left the
    package unreadable to everyone but root."""
    from typer.testing import CliRunner

    from offgit.server import cli as server_cli

    seen: dict[str, object] = {}

    def fake_run(argv, **kw):  # type: ignore[no-untyped-def]
        mask = os.umask(0)
        os.umask(mask)
        seen["umask"], seen["argv"] = mask, argv
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(updater, "is_managed_server_install", lambda: True)
    monkeypatch.setattr(updater, "server_installer", lambda v: b"#!/usr/bin/env bash\n")
    monkeypatch.setattr(server_cli.os, "geteuid", lambda: 0)
    monkeypatch.setattr(server_cli.subprocess, "run", fake_run)
    old = os.umask(0o077)
    try:
        r = CliRunner().invoke(server_cli.app, ["update", "--version", "9.9.9"])
    finally:
        os.umask(old)
    assert r.exit_code == 0, r.output
    assert seen["umask"] == 0o022
    assert seen["argv"] == ["bash", "-s", "--", "--version", "v9.9.9"]


def test_installer_forces_readable_app_files() -> None:
    script = (Path(__file__).parents[2] / "deploy" / "install-server.sh").read_text()
    body = script[script.index("main() {") :]
    assert body.index("umask 022") < body.index("WITH_BACKUP_TOOLS=0")  # set first thing in main
    assert 'chmod -R a+rX,go-w "${APP_DIR}"' in script


def test_admin_reexec_with_private_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (caught by the CI server job before 0.1.4): an admin cannot stat files in
    /etc/offgit (0750 root:offgit); the re-exec check must not crash and must re-exec."""
    import pwd

    from offgit.server import cli as server_cli

    if os.geteuid() == 0:
        pytest.skip("root can always stat")
    conf = tmp_path / "etc-offgit"
    conf.mkdir()
    (conf / "server.toml").write_text("")
    conf.chmod(0o000)  # like /etc/offgit as seen by an admin: nothing inside is reachable
    fake = pwd.struct_passwd(
        ("offgit", "*", os.geteuid() + 4242, 0, "", "/var/lib/offgit", "/bin/sh")
    )
    monkeypatch.setattr(pwd, "getpwnam", lambda name: fake)
    monkeypatch.setattr(server_cli, "SERVER_CONFIG_DIR", conf)
    monkeypatch.delenv("OFFGIT_SERVER_CONFIG", raising=False)
    monkeypatch.setattr(server_cli.sys, "argv", ["/usr/local/bin/offgitd", "verify"])
    calls: list[list[str]] = []
    monkeypatch.setattr(server_cli.os, "execvp", lambda f, argv: calls.append(argv))
    try:
        server_cli._maybe_reexec_as_service_user("verify")
    finally:
        conf.chmod(0o700)
    assert calls == [["sudo", "-u", "offgit", "-H", "--", "/usr/local/bin/offgitd", "verify"]]
    calls.clear()
    server_cli._maybe_reexec_as_service_user("add")  # non-store commands never re-exec
    assert calls == []
