"""Snapshots, restic-driven backups (fake and optional real restic), restore + rebaseline."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import textwrap
import threading
import uuid
from pathlib import Path

import pytest

from offgit.client import cmd_init, cmd_pull, cmd_push, cmd_rebaseline, cmd_status
from offgit.errors import RecoveryRequired
from offgit.server.backup import BackupError, create_snapshot, forget, redact, run_backup
from offgit.server.health import health_summary, read_health
from offgit.server.locks import flock
from offgit.server.restore import RestoreError, restore_store, validate_stage
from offgit.server.store import Store

SSH_REMOTE = "git@github.com:reflopai/reflop.git"
REPO_ID = "ab" * 32

FAKE_RESTIC = textwrap.dedent(
    """\
    #!{python}
    import json, os, shutil, sys
    repo = os.environ.get("RESTIC_REPOSITORY", "")
    log = os.path.join(repo, "calls.log")
    os.makedirs(repo, exist_ok=True)
    with open(log, "a") as fh:
        fh.write(json.dumps({{"argv": sys.argv[1:], "env_keys": sorted(os.environ)}}) + "\\n")
    ctl = {{}}
    if os.path.exists(os.path.join(repo, "control.json")):
        ctl = json.load(open(os.path.join(repo, "control.json")))
    if not os.environ.get("RESTIC_PASSWORD_FILE") or "RESTIC_PASSWORD" in os.environ:
        sys.exit(9)
    cmd = sys.argv[1]
    if cmd in ctl.get("fail", {{}}):
        sys.stderr.write(ctl.get("stderr", "Fatal: something broke") + "\\n")
        sys.exit(ctl["fail"][cmd])
    if cmd == "cat":
        print(json.dumps({{"version": 2, "id": ctl.get("id", "{repo_id}")}}))
    elif cmd == "init":
        print("created restic repository")
    elif cmd == "backup":
        src = sys.argv[-1]
        limit = ctl.get("refuse_over")
        if limit is not None and any(
            os.path.getsize(os.path.join(d, f)) > limit for d, _s, fs in os.walk(src) for f in fs
        ):
            sys.stderr.write("Fatal: file too large for the remote\\n")
            sys.exit(1)
        snaps = os.path.join(repo, "snapshots")
        n = len(os.listdir(snaps)) if os.path.isdir(snaps) else 0
        sid = format(n + 1, "x").rjust(64, "0")
        shutil.copytree(src, os.path.join(snaps, sid, src.lstrip("/")))
        print(json.dumps({{"message_type": "status", "percent_done": 1}}))
        print(json.dumps({{"message_type": "summary", "snapshot_id": sid}}))
    elif cmd == "snapshots":
        snaps = os.path.join(repo, "snapshots")
        ids = os.listdir(snaps) if os.path.isdir(snaps) else []
        want = sys.argv[-1]
        print(json.dumps([{{"id": i, "short_id": i[:8]}} for i in ids if i.startswith(want)]))
    elif cmd == "restore":
        sid, target = sys.argv[2], sys.argv[sys.argv.index("--target") + 1]
        shutil.copytree(os.path.join(repo, "snapshots", sid), target, dirs_exist_ok=True)
    elif cmd in ("forget", "check"):
        print(cmd + " ok")
    """
)


@pytest.fixture
def restic(tmp_path: Path, server):  # type: ignore[no-untyped-def]
    bin_path = tmp_path / "fake-restic"
    bin_path.write_text(FAKE_RESTIC.format(python=sys.executable, repo_id=REPO_ID))
    bin_path.chmod(0o755)
    repo = tmp_path / "restic-repo"
    s = server.settings
    s.backup.restic_bin = str(bin_path)
    s.backup.repository = str(repo)
    pw = s.password_file
    pw.parent.mkdir(mode=0o700, parents=True)
    pw.write_text("super-secret-restic-password\n")
    pw.chmod(0o600)
    s.repo_id_path.write_text(REPO_ID + "\n")

    def calls() -> list[dict]:
        log = repo / "calls.log"
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []

    def control(**kw) -> None:  # type: ignore[no-untyped-def]
        repo.mkdir(exist_ok=True)
        (repo / "control.json").write_text(json.dumps(kw))

    return calls, control, repo


@pytest.fixture
def project(make_repo, ctx_for):  # type: ignore[no-untyped-def]
    a = make_repo("a", files={"AGENTS.md": b"a1\n", "PLAN.md": b"p1\n"})
    cmd_init(ctx_for(a), ["AGENTS.md", "PLAN.md"])
    return a


def test_snapshot_consistent_during_writes(project, ctx_for, server, tmp_path) -> None:  # type: ignore[no-untyped-def]
    a = project
    stop = threading.Event()
    errors: list[BaseException] = []

    def writer() -> None:
        i = 0
        try:
            while not stop.is_set() and i < 30:
                (a / "PLAN.md").write_bytes(f"p{i}\n".encode())
                cmd_push(ctx_for(a))
                i += 1
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    t = threading.Thread(target=writer)
    t.start()
    manifests = []
    try:
        for n in range(5):
            manifests.append(create_snapshot(server.settings, tmp_path / f"snap{n}"))
    finally:
        stop.set()
        t.join()
    assert not errors
    for n, m in enumerate(manifests):
        checked = validate_stage(tmp_path / f"snap{n}")
        assert checked["verify"]["ok"] and m["projects"] == 1
        assert sorted(p.name for p in (tmp_path / f"snap{n}").iterdir()) == [
            "blobs",
            "manifest.json",
            "store.sqlite3",
        ]


def test_backup_success_records_health(project, server, restic) -> None:  # type: ignore[no-untyped-def]
    calls, _control, _repo = restic
    res = run_backup(server.settings)
    assert len(res["snapshot_id"]) == 64
    h = read_health(server.settings.health_path)
    assert h["last_result"] == "ok" and h["snapshot_id"] == res["snapshot_id"]
    assert h["captured_revisions"] == {"github.com/reflopai/reflop": 1}
    assert not server.settings.stage_dir.exists()
    argvs = [c["argv"] for c in calls()]
    backup_call = next(a for a in argvs if a[0] == "backup")
    assert backup_call == [
        "backup",
        "--json",
        "--tag",
        "offgit",
        "--host",
        "offgit",
        str(server.settings.stage_dir),
    ]
    for c in calls():
        assert "RESTIC_PASSWORD" not in c["env_keys"] and "RESTIC_PASSWORD_FILE" in c["env_keys"]
    assert health_summary(server.settings.health_path)["last_result"] == "ok"


def test_stage_has_no_credentials(project, server, restic) -> None:  # type: ignore[no-untyped-def]
    _calls, _control, repo = restic
    run_backup(server.settings)
    for f in (repo / "snapshots").rglob("*"):
        if f.is_file():
            assert b"super-secret-restic-password" not in f.read_bytes()
            assert f.name in ("store.sqlite3", "manifest.json") or f.parent.parent.name == "blobs"


@pytest.mark.parametrize("code", [1, 3])
def test_backup_failure_keeps_last_success(project, server, restic, code: int) -> None:  # type: ignore[no-untyped-def]
    _calls, control, _repo = restic
    run_backup(server.settings)
    ok = read_health(server.settings.health_path)
    control(
        fail={"backup": code}, stderr='Fatal: rclone: {"access_token":"ya29.SECRET"} quota exceeded'
    )
    with pytest.raises(BackupError) as ei:
        run_backup(server.settings)
    h = read_health(server.settings.health_path)
    assert h["last_result"] == "failed"
    assert h["last_success_at"] == ok["last_success_at"] and h["snapshot_id"] == ok["snapshot_id"]
    assert "ya29.SECRET" not in h["last_error"] and "ya29.SECRET" not in str(ei.value)
    assert not server.settings.stage_dir.exists()
    with pytest.raises(BackupError):
        forget(server.settings, prune=True, dry_run=False)  # never after a failed backup


def test_wrong_or_unrecorded_repository_refused(project, server, restic) -> None:  # type: ignore[no-untyped-def]
    calls, control, _repo = restic
    control(id="cd" * 32)
    with pytest.raises(BackupError, match="does not match"):
        run_backup(server.settings)
    server.settings.repo_id_path.unlink()
    with pytest.raises(BackupError, match="backup-init"):
        run_backup(server.settings)
    assert not any(c["argv"][0] == "backup" for c in calls())


def test_password_file_permissions(project, server, restic) -> None:  # type: ignore[no-untyped-def]
    server.settings.password_file.chmod(0o644)
    with pytest.raises(BackupError, match="0600"):
        run_backup(server.settings)


def test_backup_lock_prevents_overlap(project, server, restic) -> None:  # type: ignore[no-untyped-def]
    with (
        flock(server.settings.locks_dir / "backup.lock", exclusive=True, timeout=0),
        pytest.raises(BackupError, match="running"),
    ):
        run_backup(server.settings)


def test_forget_args(project, server, restic) -> None:  # type: ignore[no-untyped-def]
    calls, _control, _repo = restic
    run_backup(server.settings)
    forget(server.settings, prune=False, dry_run=True)
    argv = calls()[-1]["argv"]
    assert (
        argv[:3] == ["forget", "--tag", "offgit"] and "--dry-run" in argv and "--prune" not in argv
    )
    assert argv[argv.index("--keep-hourly") + 1] == "24"


def test_redact() -> None:
    out = redact('{"refresh_token": "SECRETVALUE"} https://u:pw@host/x')
    assert "SECRETVALUE" not in out and "u:pw" not in out and "https://***@host/x" in out
    assert len(redact("x" * 5000)) <= 2001


def test_restore_new_epoch_history_and_rebaseline(
    project, make_repo, ctx_for, server, restic, tmp_path
) -> None:  # type: ignore[no-untyped-def]
    a = project
    _calls, _control, repo = restic
    (a / "PLAN.md").write_bytes(b"p2\n")
    cmd_push(ctx_for(a))  # revision 2 is in the backup
    res = run_backup(server.settings)
    (a / "PLAN.md").write_bytes(b"p3 after backup\n")
    cmd_push(ctx_for(a))  # revision 3 will be lost by the restore
    old_epoch = Store(server.settings).server_epoch

    # restic restore into an empty staging dir; locate the stage inside the hierarchy
    target = tmp_path / "restore-target"
    subprocess.run(
        [server.settings.backup.restic_bin, "restore", res["snapshot_id"], "--target", str(target)],
        env={
            "RESTIC_REPOSITORY": str(repo),
            "RESTIC_PASSWORD_FILE": str(server.settings.password_file),
            "PATH": "/usr/bin:/bin",
        },
        check=True,
    )
    with pytest.raises(RestoreError):
        bad = tmp_path / "bad"
        bad.mkdir()
        restore_store(server.settings, bad)
    out = restore_store(server.settings, target)
    assert out["server_epoch"] != old_epoch
    assert Path(out["previous_store_copy"]).exists()
    st = Store(server.settings)
    try:
        assert st.conn.execute("SELECT revision FROM projects").fetchone()[0] == 2
        assert st.conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0] == 2
    finally:
        st.close()
    for suffix in ("-wal",):
        side = Path(str(server.settings.store_path) + suffix)
        assert not side.exists() or side.stat().st_size == 0

    # clients detect the rollback and must rebaseline
    with pytest.raises(RecoveryRequired):
        cmd_push(ctx_for(a))
    cmd_rebaseline(ctx_for(a), yes=True, confirm=None)
    states = {i.path: i.data["state"] for i in cmd_status(ctx_for(a)).items}
    assert states == {"AGENTS.md": "in_sync", "PLAN.md": "conflict"}  # local p3 vs restored p2
    cmd_push(ctx_for(a), prefer_local=["PLAN.md"], yes=True)
    b = make_repo("b", remote=SSH_REMOTE)
    assert cmd_pull(ctx_for(b)).exit_code == 0
    assert (b / "PLAN.md").read_bytes() == b"p3 after backup\n"


def test_restore_rejects_tampered_stage(project, server, tmp_path) -> None:  # type: ignore[no-untyped-def]
    snap = tmp_path / "snap"
    create_snapshot(server.settings, snap)
    m = json.loads((snap / "manifest.json").read_text())
    m["db_sha256"] = "0" * 64
    (snap / "manifest.json").write_text(json.dumps(m))
    with pytest.raises(RestoreError, match="digest"):
        restore_store(server.settings, snap)


def test_offline_restore_from_snapshot_command(project, server, tmp_path) -> None:  # type: ignore[no-untyped-def]
    snap = tmp_path / "snap"
    proc = subprocess.run(
        [sys.executable, "-m", "offgit.server.cli", "snapshot", "--destination", str(snap), "--config", str(server.config_path)],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    proc = subprocess.run(
        [sys.executable, "-m", "offgit.server.cli", "restore", "--from", str(snap), "--config", str(server.config_path)],
        capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
    )  # fmt: skip
    assert proc.returncode == 2 and "--yes" in proc.stderr
    proc = subprocess.run(
        [sys.executable, "-m", "offgit.server.cli", "restore", "--from", str(snap), "--yes", "--json", "--config", str(server.config_path)],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    assert uuid.UUID(json.loads(proc.stdout)["server_epoch"])


@pytest.mark.skipif(shutil.which("restic") is None, reason="restic binary not installed")
def test_real_restic_local_roundtrip(project, server, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from offgit.server.backup import backup_init

    s = server.settings
    s.backup.restic_bin = shutil.which("restic") or "restic"
    s.backup.repository = str(tmp_path / "real-restic-repo")
    backup_init(s, adopt_existing=False)
    res = run_backup(s)
    target = tmp_path / "rt"
    proc = subprocess.run(
        [s.backup.restic_bin, "restore", res["snapshot_id"], "--target", str(target)],
        env={"RESTIC_REPOSITORY": s.backup.repository, "RESTIC_PASSWORD_FILE": str(s.password_file),
             "PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(tmp_path)},
        check=False, capture_output=True, text=True,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    out = restore_store(s, target)
    assert out["projects"] == 1


def test_locate_stage_deep_restic_hierarchy(project, server, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from offgit.server.restore import locate_stage

    deep = (
        tmp_path
        / "target"
        / "private"
        / "var"
        / "folders"
        / "q2"
        / "abc"
        / "T"
        / "pytest-of-x"
        / "p-0"
        / "t0"
        / "srv"
        / "backup-stage"
    )
    create_snapshot(server.settings, deep)
    assert locate_stage(tmp_path / "target") == deep.resolve()
