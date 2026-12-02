"""Acceptance scenario (spec §12), driven only through the real ``offgit`` and
``offgit-server`` command lines, with the client talking to a real server
subprocess over a fake ``ssh`` executable."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from conftest import git, run_offgit


def ok(proc: subprocess.CompletedProcess[str]) -> subprocess.CompletedProcess[str]:
    assert proc.returncode == 0, (
        f"exit {proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    return proc


def status(repo: Path) -> dict[str, str]:
    doc = json.loads(run_offgit(repo, "status", "--json").stdout)
    return {f["path"]: f["state"] for f in doc["files"]}


def admin(server, *args: str) -> subprocess.CompletedProcess[str]:  # type: ignore[no-untyped-def]
    return subprocess.run(
        [sys.executable, "-m", "offgit.server.cli", *args, "--config", str(server.config_path)],
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )


def test_acceptance(make_repo, fake_ssh, server, tmp_path) -> None:  # type: ignore[no-untyped-def]
    docs = {"AGENTS.md": b"# agents\n", "PLAN.md": b"# plan\r\nstep 1\r\n", "TASKS.md": b""}
    a = make_repo(
        "workstation/projects/reflop",
        remote="https://github.com/reflopai/reflop.git",
        exclude=("/AGENTS.md", "/PLAN.md", "/TASKS.md", ".env"),
        files=docs,
    )
    b = make_repo("macbook/Developer/reflop", remote="git@github.com:reflopai/reflop.git")
    (a / ".env").write_text("SECRET=1\n")  # ignored but never selected

    # init on A, pull on B with no local offgit state
    out = ok(run_offgit(a, "init", "-f", "AGENTS.md", "PLAN.md", "TASKS.md")).stdout
    assert "Registered 3 files · revision 1" in out
    assert not (b / ".git" / "offgit").exists()
    ok(run_offgit(b, "pull"))
    for name, data in docs.items():
        assert (b / name).read_bytes() == data

    # modify A then push; B sees remote ahead, then pulls
    (a / "PLAN.md").write_bytes(b"# plan\r\nstep 1\r\nstep 2\r\n")
    assert "revision 1 → 2" in ok(run_offgit(a, "push")).stdout
    assert status(b)["PLAN.md"] == "remote_ahead"
    ok(run_offgit(b, "pull"))
    assert (b / "PLAN.md").read_bytes() == (a / "PLAN.md").read_bytes()

    # B edits and pushes, A pulls
    (b / "TASKS.md").write_bytes(b"- [ ] from mac\n")
    ok(run_offgit(b, "push"))
    ok(run_offgit(a, "pull"))
    assert (a / "TASKS.md").read_bytes() == b"- [ ] from mac\n"

    # simultaneous same-file conflict
    (a / "AGENTS.md").write_bytes(b"# agents (A)\n")
    (b / "AGENTS.md").write_bytes(b"# agents (B)\n")
    ok(run_offgit(a, "push"))
    proc = run_offgit(b, "push")
    assert proc.returncode == 4 and "No files changed" in proc.stdout + proc.stderr
    proc = run_offgit(b, "pull")
    assert proc.returncode == 4
    assert (b / "AGENTS.md").read_bytes() == b"# agents (B)\n"
    diff = ok(run_offgit(b, "diff", "AGENTS.md")).stdout
    assert "-# agents (A)" in diff and "+# agents (B)" in diff

    # recover with an explicit choice: B keeps the server copy; its bytes are saved privately
    proc = run_offgit(b, "pull", "--prefer-remote", "AGENTS.md")
    assert proc.returncode == 2  # non-interactive needs --yes
    ok(run_offgit(b, "pull", "--prefer-remote", "AGENTS.md", "--yes"))
    assert (b / "AGENTS.md").read_bytes() == b"# agents (A)\n"
    saved = list((b / ".git" / "offgit" / "recovery").rglob("files/*"))
    assert [p.read_bytes() for p in saved] == [b"# agents (B)\n"]
    assert set(status(a).values()) == set(status(b).values()) == {"in_sync"}

    # backup snapshot and restore (offline, via offgit-server admin commands)
    snap = tmp_path / "snapshot"
    ok(admin(server, "verify"))
    ok(admin(server, "snapshot", "--destination", str(snap)))
    (a / "PLAN.md").write_bytes(b"after snapshot\n")
    ok(run_offgit(a, "push"))
    ok(admin(server, "restore", "--from", str(snap), "--yes"))
    proc = run_offgit(a, "push")
    assert proc.returncode == 5 and "rebaseline" in proc.stderr
    ok(run_offgit(a, "rebaseline", "--yes"))
    ok(run_offgit(b, "rebaseline", "--yes"))
    assert status(a)["PLAN.md"] == "conflict"  # A's newer edit was not in the backup
    ok(run_offgit(a, "push", "--prefer-local", "PLAN.md", "--yes"))
    ok(run_offgit(b, "pull"))
    assert (b / "PLAN.md").read_bytes() == b"after snapshot\n"

    # export for human inspection
    export_dir = tmp_path / "export"
    ok(
        admin(
            server,
            "export",
            "--project",
            "github.com/reflopai/reflop",
            "--destination",
            str(export_dir),
        )
    )
    manifest = json.loads((export_dir / "manifest.json").read_text())
    assert {f["path"] for f in manifest["files"]} == set(docs)
    assert (export_dir / "files" / "PLAN.md").read_bytes() == b"after snapshot\n"

    # Git ignores every selected file and all offgit state; nothing else was transferred
    for repo in (a, b):
        assert git(repo, "status", "--porcelain", "--untracked-files=all") == ""
        assert git(repo, "ls-files") == "README.md\n"
        for name in docs:
            assert git(repo, "check-ignore", name).strip() == name
    assert ".env" not in json.dumps(manifest)
