"""Large files: streaming transfers, space checks, prompts, retention, migration, backups."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import uuid
from pathlib import Path

import pytest
from test_backup_restore import FAKE_RESTIC, REPO_ID

from offgit import sizes
from offgit.client import (
    cmd_diff,
    cmd_history,
    cmd_init,
    cmd_pull,
    cmd_push,
    cmd_restore,
    cmd_retention,
    cmd_status,
)
from offgit.errors import OffgitError, UsageError
from offgit.identity import project_key
from offgit.server.backup import run_backup
from offgit.server.blobs import BlobStore
from offgit.server.migrate import migrate_store
from offgit.server.migrations import V001
from offgit.server.restore import restore_store, validate_stage
from offgit.server.schema import connect, verify_connection
from offgit.server.store import Store

BIG = "docs/data.bin"


@pytest.fixture
def small_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the thresholds so "large" files are a few hundred KiB."""
    monkeypatch.setattr(sizes, "INLINE_FILE_BYTES", 1024)
    monkeypatch.setattr(sizes, "INLINE_BUDGET_BYTES", 2048)
    monkeypatch.setattr(sizes, "CHUNK_BYTES", 4096)
    monkeypatch.setattr(sizes, "LARGE_FILE_BYTES", 100_000)
    monkeypatch.setattr(sizes, "WARN_PROJECT_BYTES", 10**12)


def ops(transport) -> list[str]:  # type: ignore[no-untyped-def]
    return [c.get("operation") for c in transport.calls]


def project_count(server) -> int:  # type: ignore[no-untyped-def]
    store = Store(server.settings)
    try:
        return len(store.projects()["projects"])
    finally:
        store.close()


def test_large_files_stream_both_ways(small_limits, make_repo, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    big = os.urandom(300_000)
    a = make_repo("a", files={BIG: big, "AGENTS.md": b"small\n"})
    t = server.transport()
    cmd_init(ctx_for(a, t), [BIG, "AGENTS.md"], yes=True)
    assert "blob_put" in ops(t)
    sha = hashlib.sha256(big).hexdigest()
    assert BlobStore(server.settings).path(sha).read_bytes() == big

    b = make_repo("b")
    t2 = server.transport()
    cmd_pull(ctx_for(b, t2))
    assert "blob_get" in ops(t2)
    assert (b / BIG).read_bytes() == big and (b / "AGENTS.md").read_bytes() == b"small\n"
    staging = b / ".git" / "offgit" / "staging"
    assert not staging.exists() or not any(staging.rglob("*.part"))

    big2 = os.urandom(250_000)
    (b / BIG).write_bytes(big2)
    cmd_push(ctx_for(b))
    cmd_pull(ctx_for(a))
    assert (a / BIG).read_bytes() == big2


def test_resumes_partial_upload(small_limits, make_repo, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    big = os.urandom(200_000)
    sha = hashlib.sha256(big).hexdigest()
    blobs = BlobStore(server.settings)
    blobs.ensure_dirs()
    blobs.part_path(sha).write_bytes(big[:70_000])
    a = make_repo("a", files={BIG: big})
    t = server.transport()
    cmd_init(ctx_for(a, t), [BIG], yes=True)
    put = next(c for c in t.calls if c.get("operation") == "blob_put")
    assert put["blobs"][0]["offset"] == 70_000
    assert blobs.path(sha).read_bytes() == big and not blobs.part_path(sha).exists()


def test_insufficient_space_uploads_nothing(
    small_limits, make_repo, ctx_for, server, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    def tiny(self):  # type: ignore[no-untyped-def]
        return {
            "total_bytes": 10**6,
            "free_bytes": 1000,
            "reserve_bytes": 0,
            "available_bytes": 1000,
        }

    monkeypatch.setattr(BlobStore, "storage", tiny)
    a = make_repo("a", files={BIG: os.urandom(50_000)})
    t = server.transport()
    with pytest.raises(UsageError) as ei:
        cmd_init(ctx_for(a, t), [BIG])
    assert ei.value.code == "insufficient_space" and "nothing was uploaded" in str(ei.value)
    assert "blob_put" not in ops(t) and project_count(server) == 0
    assert not any(BlobStore(server.settings).iter_files())


def test_large_file_needs_confirmation(small_limits, make_repo, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a = make_repo("a", files={BIG: os.urandom(150_000)})
    with pytest.raises(UsageError) as ei:
        cmd_init(ctx_for(a), [BIG])
    assert ei.value.code == "confirmation_required"
    prompts: list[str] = []
    with pytest.raises(UsageError) as ei:
        cmd_init(ctx_for(a), [BIG], confirm=lambda p: prompts.append(p) or False)
    assert ei.value.code == "aborted" and "lot of space" in prompts[0] and BIG in prompts[0]
    assert project_count(server) == 0
    cmd_init(ctx_for(a), [BIG], confirm=lambda _p: True)
    assert project_count(server) == 1
    # already large: later versions do not ask again
    (a / BIG).write_bytes(os.urandom(160_000))
    cmd_push(ctx_for(a))


def test_project_and_path_count_warnings(make_repo, ctx_for, server, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(sizes, "WARN_PATHS", 2)
    files = {f"docs/f{i}.md": b"x" for i in range(3)}
    a = make_repo("a", files=files)
    prompts: list[str] = []
    cmd_init(ctx_for(a), sorted(files), confirm=lambda p: prompts.append(p) or True)
    assert "3 files" in prompts[0]
    monkeypatch.setattr(sizes, "WARN_PROJECT_BYTES", 5)
    (a / "docs/f0.md").write_bytes(b"x" * 10)
    with pytest.raises(UsageError) as ei:
        cmd_push(ctx_for(a))
    assert ei.value.code == "confirmation_required"
    cmd_push(ctx_for(a), yes=True)


def test_retention_drops_old_large_versions(small_limits, make_repo, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    versions = [os.urandom(120_000) for _ in range(3)]
    shas = [hashlib.sha256(v).hexdigest() for v in versions]
    a = make_repo("a", files={BIG: versions[0]})
    cmd_init(ctx_for(a), [BIG], yes=True)
    for v in versions[1:]:
        (a / BIG).write_bytes(v)
        cmd_push(ctx_for(a))
    blobs = BlobStore(server.settings)
    assert blobs.size_of(shas[0]) is None  # current + 1 previous kept by default
    assert blobs.size_of(shas[1]) == 120_000 and blobs.size_of(shas[2]) == 120_000
    hist = cmd_history(ctx_for(a), BIG, 10).data["revisions"]
    pruned = {c["sha256"]: c["pruned"] for r in hist for c in r["changes"]}
    assert pruned == {shas[0]: True, shas[1]: False, shas[2]: False}
    with pytest.raises(OffgitError) as ei:
        cmd_restore(ctx_for(a), BIG, 1, yes=True, confirm=None)
    assert ei.value.code == "blob_pruned"
    cmd_restore(ctx_for(a), BIG, 2, yes=True, confirm=None)
    cmd_pull(ctx_for(a))
    assert (a / BIG).read_bytes() == versions[1]

    with pytest.raises(UsageError) as ei:
        cmd_retention(ctx_for(a), 0)
    assert ei.value.code == "confirmation_required"
    rep = cmd_retention(ctx_for(a), 0, yes=True)
    assert rep.data["keep_versions"] == 0
    assert blobs.size_of(shas[2]) is None and blobs.size_of(shas[1]) == 120_000


def test_retention_increase_needs_space(
    small_limits, make_repo, ctx_for, server, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    a = make_repo("a", files={BIG: os.urandom(120_000)})
    cmd_init(ctx_for(a), [BIG], yes=True)
    assert cmd_retention(ctx_for(a), 3).data["keep_versions"] == 3

    def avail(n: int):  # type: ignore[no-untyped-def]
        return lambda self: {
            "total_bytes": 10**9,
            "free_bytes": n,
            "reserve_bytes": 0,
            "available_bytes": n,
        }

    monkeypatch.setattr(BlobStore, "storage", avail(200_000))  # needs 120_000 * 2
    with pytest.raises(OffgitError) as ei:
        cmd_retention(ctx_for(a), 5)
    assert ei.value.code == "insufficient_space"
    assert cmd_retention(ctx_for(a), None).data["keep_versions"] == 3
    monkeypatch.setattr(BlobStore, "storage", avail(300_000))
    assert cmd_retention(ctx_for(a), 5).data["keep_versions"] == 5


def test_diff_of_large_file(small_limits, make_repo, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a = make_repo("a", files={BIG: os.urandom(120_000)})
    cmd_init(ctx_for(a), [BIG], yes=True)
    (a / BIG).write_bytes(os.urandom(130_000))
    rep = cmd_diff(ctx_for(a), [BIG])
    assert "too large to diff" in json.dumps(rep.to_dict())


def _v1_store(settings, content: bytes) -> tuple[str, str]:  # type: ignore[no-untyped-def]
    """Build a schema-1 store (file bytes inside SQLite) holding one project."""
    sha = hashlib.sha256(content).hexdigest()
    canonical = "github.com/reflopai/reflop"
    pid = project_key(canonical)
    conn = connect(settings.store_path)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("BEGIN")
    for stmt in [s for s in V001.split(";") if s.strip()]:
        conn.execute(stmt)
    now = "2026-01-01T00:00:00.000000Z"
    conn.executemany(
        "INSERT INTO server_meta VALUES (?, ?)",
        [
            ("server_id", str(uuid.uuid4())),
            ("server_epoch", str(uuid.uuid4())),
            ("schema_version", "1"),
        ],
    )
    conn.execute("INSERT INTO projects VALUES (?, ?, 1, ?, ?)", (pid, canonical, now, now))
    conn.execute("INSERT INTO blobs VALUES (?, ?, ?, ?)", (sha, len(content), content, now))
    conn.execute("INSERT INTO revisions VALUES (?, 1, ?, 'dev', 'init', ?)", (pid, now, "r1"))
    conn.execute("INSERT INTO revision_files VALUES (?, 1, 'AGENTS.md', ?, 1, 1)", (pid, sha))
    conn.execute("PRAGMA user_version = 1")
    conn.execute("COMMIT")
    conn.close()
    return sha, pid


def test_migrates_v1_store_to_blob_files(tmp_path, make_repo, ctx_for) -> None:  # type: ignore[no-untyped-def]
    from offgit.server.settings import ServerSettings
    from offgit.transport import LocalTransport

    data = tmp_path / "old"
    data.mkdir(mode=0o700)
    settings = ServerSettings(data_dir=data, busy_timeout_ms=2000, lock_timeout_seconds=2)
    sha, _pid = _v1_store(settings, b"old content\n")
    assert "-> 2" in migrate_store(settings)
    assert BlobStore(settings).path(sha).read_bytes() == b"old content\n"
    conn = connect(settings.store_path)
    try:
        rep = verify_connection(conn, settings.blobs_dir, full=True)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(blobs)")]
    finally:
        conn.close()
    assert rep.ok, rep.problems
    assert "data" not in cols
    b = make_repo("b")
    cmd_pull(ctx_for(b, LocalTransport(settings)))
    assert (b / "AGENTS.md").read_bytes() == b"old content\n"


def _fake_restic(tmp_path: Path, settings, refuse_over: int | None) -> Path:  # type: ignore[no-untyped-def]
    bin_path = tmp_path / "fake-restic"
    bin_path.write_text(FAKE_RESTIC.format(python=sys.executable, repo_id=REPO_ID))
    bin_path.chmod(0o755)
    repo = tmp_path / "restic-repo"
    repo.mkdir()
    if refuse_over is not None:
        (repo / "control.json").write_text(json.dumps({"refuse_over": refuse_over}))
    settings.backup.restic_bin = str(bin_path)
    settings.backup.repository = str(repo)
    settings.password_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings.password_file.write_text("pw\n")
    settings.password_file.chmod(0o600)
    settings.repo_id_path.write_text(REPO_ID + "\n")
    return repo


def test_backup_skips_files_the_cloud_refuses(
    small_limits, make_repo, ctx_for, server, tmp_path
) -> None:  # type: ignore[no-untyped-def]
    big = os.urandom(150_000)
    a = make_repo("a", files={BIG: big, "AGENTS.md": b"keep me\n"})
    cmd_init(ctx_for(a), [BIG, "AGENTS.md"], yes=True)
    repo = _fake_restic(tmp_path, server.settings, refuse_over=100_000)

    res = run_backup(server.settings)
    skipped = res["manifest"]["skipped_blobs"]
    assert [b["sha256"] for b in skipped] == [hashlib.sha256(big).hexdigest()]
    health = json.loads(server.settings.health_path.read_text())
    assert health["last_result"] == "ok"
    assert health["skipped_large"] == {"count": 1, "bytes": 150_000}
    status = cmd_status(ctx_for(a))
    assert any("1 large file(s) not in the cloud backup" in n for n in status.notes)

    # the next run tries the large file again (and succeeds once the cloud accepts it)
    (repo / "control.json").write_text("{}")
    res = run_backup(server.settings)
    assert res["manifest"]["skipped_blobs"] == []
    health = json.loads(server.settings.health_path.read_text())
    assert health["skipped_large"] == {"count": 0, "bytes": 0}


def test_restore_without_skipped_large_file(
    small_limits, make_repo, ctx_for, server, tmp_path
) -> None:  # type: ignore[no-untyped-def]
    a = make_repo("a", files={BIG: os.urandom(150_000), "AGENTS.md": b"keep me\n"})
    cmd_init(ctx_for(a), [BIG, "AGENTS.md"], yes=True)
    repo = _fake_restic(tmp_path, server.settings, refuse_over=100_000)
    res = run_backup(server.settings)
    stage = next((repo / "snapshots" / res["snapshot_id"]).rglob("manifest.json")).parent
    checked = validate_stage(stage)
    assert len(checked["skipped"]) == 1

    # a brand-new server restored from that backup
    from offgit.server.settings import ServerSettings

    fresh = ServerSettings(data_dir=tmp_path / "new", busy_timeout_ms=2000, lock_timeout_seconds=2)
    out = restore_store(fresh, stage)
    assert out["dropped"] == [{"project": "github.com/reflopai/reflop", "path": BIG}]
    store = Store(fresh)
    try:
        manifest = store._manifest(store.projects()["projects"][0]["id"], 2)
        assert manifest[BIG].registered is False and manifest["AGENTS.md"].registered
        assert verify_connection(store.conn, fresh.blobs_dir, full=True).ok
    finally:
        store.close()


def test_restore_rejects_incomplete_stage(make_repo, ctx_for, server, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from offgit.server.backup import create_snapshot
    from offgit.server.restore import RestoreError

    a = make_repo("a", files={"AGENTS.md": b"x\n"})
    cmd_init(ctx_for(a), ["AGENTS.md"])
    stage = tmp_path / "stage"
    create_snapshot(server.settings, stage)
    for f in list((stage / "blobs").rglob("*")):
        if f.is_file():
            f.unlink()
    with pytest.raises(RestoreError, match="incomplete"):
        validate_stage(stage)


def test_gc_removes_unreferenced_and_stale_files(server, make_repo, ctx_for) -> None:  # type: ignore[no-untyped-def]
    a = make_repo("a", files={"AGENTS.md": b"x\n"})
    cmd_init(ctx_for(a), ["AGENTS.md"])
    blobs = BlobStore(server.settings)
    orphan = blobs.path("cd" * 32)
    orphan.parent.mkdir(exist_ok=True)
    orphan.write_bytes(b"junk")
    part = blobs.part_path("ef" * 32)
    part.write_bytes(b"partial")
    store = Store(server.settings)
    try:
        assert store.gc()["orphan_files"] == 0  # too new: may be an upload in progress
        out = store.gc(min_age_seconds=-1)
        assert verify_connection(store.conn, server.settings.blobs_dir, full=True).ok
    finally:
        store.close()
    assert out["orphan_files"] == 1 and out["temp_files"] == 1
    assert not orphan.exists() and not part.exists()
