"""Failure injection: server transactions, idempotency, unknown outcomes, local crashes."""

from __future__ import annotations

import json
import multiprocessing
import sqlite3
import uuid
from pathlib import Path

import pytest

from offgit.client import cmd_diff, cmd_init, cmd_pull, cmd_push, cmd_status
from offgit.errors import EXIT_CONNECTIVITY, OffgitError, PartialError
from offgit.hashing import sha256_hex
from offgit.identity import project_key
from offgit.local_state import LocalStore
from offgit.protocol import dumps, encode_b64, loads_strict
from offgit.server.blobs import BlobStore
from offgit.server.rpc import handle_request_bytes
from offgit.server.store import Store
from offgit.transport import TransportError

CANON = "github.com/reflopai/reflop"
PROJECT = {"canonical_remote": CANON, "id": project_key(CANON)}
SSH_REMOTE = "git@github.com:reflopai/reflop.git"


def rpc(server, op: str, request_id: str | None = None, **fields):  # type: ignore[no-untyped-def]
    req = {"version": 1, "request_id": request_id or str(uuid.uuid4()), "operation": op, **fields}
    return loads_strict(handle_request_bytes(dumps(req), server.settings))


def epoch(server) -> str:  # type: ignore[no-untyped-def]
    return rpc(server, "hello")["server"]["epoch"]


def content(path: str, data: bytes, **extra):  # type: ignore[no-untyped-def]
    return {
        "path": path,
        "sha256": sha256_hex(data),
        "size": len(data),
        "data_b64": encode_b64(data),
        **extra,
    }


def db_counts(server) -> tuple[int, ...]:  # type: ignore[no-untyped-def]
    conn = sqlite3.connect(server.settings.store_path)
    try:
        return tuple(
            conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("projects", "blobs", "revisions", "revision_files", "requests")
        )
    finally:
        conn.close()


@pytest.fixture
def initialized(server):  # type: ignore[no-untyped-def]
    res = rpc(
        server,
        "init",
        project=PROJECT,
        expected_server_epoch=epoch(server),
        files=[content("A.md", b"a"), content("B.md", b"b")],
    )
    assert res["ok"], res
    return server


@pytest.mark.parametrize(
    "phase",
    [
        "after_begin",
        "after_blobs",
        "after_revision",
        "after_manifest",
        "after_head",
        "before_request_record",
        "before_commit",
    ],
)
def test_push_rolls_back_at_every_phase(initialized, phase: str) -> None:  # type: ignore[no-untyped-def]
    server = initialized
    before = db_counts(server)

    def factory(settings):  # type: ignore[no-untyped-def]
        st = Store(settings)

        def hook(p: str) -> None:
            if p == phase:
                raise OSError("injected disk failure")

        st.fault_hook = hook
        return st

    req = {
        "version": 1,
        "request_id": str(uuid.uuid4()),
        "operation": "push",
        "project": PROJECT,
        "expected_server_epoch": epoch(server),
        "expected_revision": 1,
        "changes": [
            content("A.md", b"a2", expected_sha256=sha256_hex(b"a")),
            content("B.md", b"b2", expected_sha256=sha256_hex(b"b")),
        ],
    }
    resp = loads_strict(handle_request_bytes(dumps(req), server.settings, store_factory=factory))
    assert resp["ok"] is False and resp["error"]["code"] == "storage_error"
    assert db_counts(server) == before
    # the same request succeeds afterwards and creates exactly one revision
    resp = loads_strict(handle_request_bytes(dumps(req), server.settings))
    assert resp["ok"] and resp["result"]["revision"] == 2
    assert resp["result"]["changed"] == ["A.md", "B.md"]


def test_init_rolls_back(server) -> None:  # type: ignore[no-untyped-def]
    def factory(settings):  # type: ignore[no-untyped-def]
        st = Store(settings)
        st.fault_hook = lambda p: (
            (_ for _ in ()).throw(OSError("x")) if p == "after_manifest" else None
        )
        return st

    req = {"version": 1, "request_id": str(uuid.uuid4()), "operation": "init", "project": PROJECT,
           "expected_server_epoch": epoch(server), "files": [content("A.md", b"a")]}  # fmt: skip
    resp = loads_strict(handle_request_bytes(dumps(req), server.settings, store_factory=factory))
    assert not resp["ok"]
    assert db_counts(server) == (0, 0, 0, 0, 0)


def test_idempotent_replay_and_reuse_rejection(initialized) -> None:  # type: ignore[no-untyped-def]
    server = initialized
    rid = str(uuid.uuid4())
    fields = {
        "project": PROJECT,
        "expected_server_epoch": epoch(server),
        "expected_revision": 1,
        "changes": [content("A.md", b"a2", expected_sha256=sha256_hex(b"a"))],
    }
    first = rpc(server, "push", rid, **fields)
    second = rpc(server, "push", rid, **fields)
    assert first["ok"] and second["ok"]
    assert first["result"]["revision"] == second["result"]["revision"] == 2
    assert second["result"]["replayed"] is True
    other = dict(fields, changes=[content("A.md", b"DIFFERENT", expected_sha256=sha256_hex(b"a"))])
    third = rpc(server, "push", rid, **other)
    assert third["error"]["code"] == "request_id_reused"
    assert db_counts(server)[2] == 2


def test_stale_cas_and_path_conflict(initialized) -> None:  # type: ignore[no-untyped-def]
    server = initialized
    e = epoch(server)
    ok = rpc(server, "push", project=PROJECT, expected_server_epoch=e, expected_revision=1,
             changes=[content("B.md", b"b2", expected_sha256=sha256_hex(b"b"))])  # fmt: skip
    assert ok["ok"]
    stale = rpc(server, "push", project=PROJECT, expected_server_epoch=e, expected_revision=1,
                changes=[content("A.md", b"a2", expected_sha256=sha256_hex(b"a"))])  # fmt: skip
    assert stale["error"]["code"] == "revision_conflict"
    wrong_base = rpc(server, "push", project=PROJECT, expected_server_epoch=e, expected_revision=2,
                     changes=[content("B.md", b"b3", expected_sha256=sha256_hex(b"b"))])  # fmt: skip
    assert wrong_base["error"]["code"] == "path_conflict"
    bad_epoch = rpc(server, "push", project=PROJECT, expected_server_epoch=str(uuid.uuid4()), expected_revision=2,
                    changes=[content("B.md", b"b3", expected_sha256=sha256_hex(b"b2"))])  # fmt: skip
    assert bad_epoch["error"]["code"] == "epoch_mismatch"


def test_fetch_pins_revision_and_reads_consistently(initialized) -> None:  # type: ignore[no-untyped-def]
    server = initialized
    res = rpc(server, "fetch", project=PROJECT, expected_revision=1, paths=None)
    assert res["ok"] and {c["path"] for c in res["result"]["contents"]} == {"A.md", "B.md"}
    rpc(server, "push", project=PROJECT, expected_server_epoch=epoch(server), expected_revision=1,
        changes=[content("A.md", b"a2", expected_sha256=sha256_hex(b"a"))])  # fmt: skip
    res = rpc(server, "fetch", project=PROJECT, expected_revision=1, paths=["A.md"])
    assert res["error"]["code"] == "revision_changed"


def test_corrupted_blob_detected(initialized) -> None:  # type: ignore[no-untyped-def]
    server = initialized
    from offgit.server.blobs import BlobStore

    BlobStore(server.settings).path(sha256_hex(b"a")).write_bytes(b"z")
    res = rpc(server, "fetch", project=PROJECT, expected_revision=None, paths=["A.md"])
    assert res["error"]["code"] == "integrity_error"


def test_server_not_initialized(tmp_path: Path) -> None:
    from offgit.server.settings import ServerSettings

    s = ServerSettings(data_dir=tmp_path / "none")
    resp = loads_strict(
        handle_request_bytes(
            dumps({"version": 1, "request_id": str(uuid.uuid4()), "operation": "hello"}), s
        )
    )
    assert resp["error"]["code"] == "server_not_initialized"


def test_db_busy_timeout(initialized) -> None:  # type: ignore[no-untyped-def]
    server = initialized
    server.settings.busy_timeout_ms = 50
    holder = sqlite3.connect(server.settings.store_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        res = rpc(server, "push", project=PROJECT, expected_server_epoch=epoch(server), expected_revision=1,
                  changes=[content("A.md", b"a2", expected_sha256=sha256_hex(b"a"))])  # fmt: skip
        assert res["error"]["code"] == "server_busy"
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def _concurrent_push(config_path: str, data: bytes, result_q) -> None:  # type: ignore[no-untyped-def]
    import os

    os.environ["OFFGIT_SERVER_CONFIG"] = config_path
    from offgit.server.settings import load_settings

    s = load_settings()
    e = loads_strict(
        handle_request_bytes(
            dumps({"version": 1, "request_id": str(uuid.uuid4()), "operation": "hello"}), s
        )
    )["server"]["epoch"]
    req = {"version": 1, "request_id": str(uuid.uuid4()), "operation": "push", "project": PROJECT,
           "expected_server_epoch": e, "expected_revision": 1,
           "changes": [content("A.md", data, expected_sha256=sha256_hex(b"a"))]}  # fmt: skip
    result_q.put(loads_strict(handle_request_bytes(dumps(req), s)))


def test_concurrent_writers_from_two_processes(initialized) -> None:  # type: ignore[no-untyped-def]
    server = initialized
    ctx = multiprocessing.get_context("spawn")
    q = ctx.Queue()
    procs = [
        ctx.Process(target=_concurrent_push, args=(str(server.config_path), d, q))
        for d in (b"x", b"y")
    ]
    for p in procs:
        p.start()
    results = [q.get(timeout=60) for _ in procs]
    for p in procs:
        p.join(timeout=60)
    oks = [r for r in results if r["ok"]]
    errs = [r for r in results if not r["ok"]]
    assert len(oks) == 1 and len(errs) == 1
    assert errs[0]["error"]["code"] == "revision_conflict"
    assert db_counts(server)[2] == 2


# ---------------------------------------------------------------- client side


@pytest.fixture
def repos(make_repo, ctx_for):  # type: ignore[no-untyped-def]
    a = make_repo("a", files={"AGENTS.md": b"a1\n", "PLAN.md": b"p1\n", "TASKS.md": b"t1\n"})
    cmd_init(ctx_for(a), ["AGENTS.md", "PLAN.md", "TASKS.md"])
    b = make_repo("b", remote=SSH_REMOTE)
    return a, b


def test_dropped_response_after_commit_then_recovery(repos, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, _ = repos

    def drop(req, resp):  # type: ignore[no-untyped-def]
        if req["operation"] in ("push", "settle_request"):
            raise TransportError("connection reset", maybe_sent=True)
        return resp

    (a / "PLAN.md").write_bytes(b"p2\n")
    with pytest.raises(PartialError) as ei:
        cmd_push(ctx_for(a, transport=server.transport(after_response=drop)))
    assert ei.value.exit_code == 5
    store = LocalStore(str(a / ".git"))
    pending = store.load_pending()
    assert pending and pending["set_bases"] == {"PLAN.md": sha256_hex(b"p2\n")}
    state = store.load()
    assert state is not None and state.files["PLAN.md"].base_sha256 == sha256_hex(b"p1\n")
    st = cmd_status(ctx_for(a))
    assert any("pending" in w for w in st.warnings)
    assert store.load_pending() is not None  # status is read-only
    rep = cmd_push(ctx_for(a))
    assert any("committed as revision 2" in w for w in rep.warnings)
    assert store.load_pending() is None
    assert store.load().files["PLAN.md"].base_sha256 == sha256_hex(b"p2\n")  # type: ignore[union-attr]
    assert rep.data["revision"] == 2  # nothing re-sent


def test_lost_request_is_abandoned_not_resent(repos, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, _ = repos

    def lose(req):  # type: ignore[no-untyped-def]
        if req["operation"] in ("push", "settle_request"):
            raise TransportError("timeout", maybe_sent=True)

    (a / "PLAN.md").write_bytes(b"p2\n")
    with pytest.raises(PartialError):
        cmd_push(ctx_for(a, transport=server.transport(before_send=lose)))
    pending = LocalStore(str(a / ".git")).load_pending()
    assert pending is not None
    # user keeps editing; the old request must never be replayed with new bytes
    (a / "PLAN.md").write_bytes(b"p3\n")
    t = server.transport()
    rep = cmd_push(ctx_for(a, transport=t))
    assert any("not committed" in w for w in rep.warnings)
    assert rep.data["revision"] == 2
    pushes = [c for c in t.calls if c["operation"] == "push"]
    assert len(pushes) == 1 and pushes[0]["request_id"] != pending["request_id"]
    # the abandoned request id can never commit later
    late = rpc(server, "push", pending["request_id"], project=PROJECT, expected_server_epoch=epoch(server),
               expected_revision=2, changes=[content("PLAN.md", b"zz", expected_sha256=sha256_hex(b"p3\n"))])  # fmt: skip
    assert late["error"]["code"] == "request_id_reused"


def test_server_unreachable(repos, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, _ = repos

    def refuse(req):  # type: ignore[no-untyped-def]
        raise TransportError("ssh failed (exit 255)", maybe_sent=False, code="ssh_failed")

    (a / "PLAN.md").write_bytes(b"p2\n")
    with pytest.raises(OffgitError) as ei:
        cmd_push(ctx_for(a, transport=server.transport(before_send=refuse)))
    assert ei.value.exit_code == EXIT_CONNECTIVITY
    assert LocalStore(str(a / ".git")).load_pending() is None
    st = cmd_status(ctx_for(a, transport=server.transport(before_send=refuse)))
    assert st.exit_code == EXIT_CONNECTIVITY


def test_invalid_response_is_protocol_error(repos, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, _ = repos
    garbage = server.transport(after_response=lambda req, resp: b'{"ok": true, "ok": true}')
    with pytest.raises(OffgitError) as ei:
        cmd_status_or_raise(ctx_for(a, transport=garbage))
    assert ei.value.exit_code == EXIT_CONNECTIVITY


def cmd_status_or_raise(ctx):  # type: ignore[no-untyped-def]
    rep = cmd_status(ctx)
    if rep.error:
        raise rep.error
    return rep


def test_download_hash_failure_writes_nothing(
    repos, ctx_for, server, monkeypatch, tmp_path
) -> None:  # type: ignore[no-untyped-def]
    a, b = repos
    real_open = BlobStore.open

    def corrupt(self, sha):  # type: ignore[no-untyped-def]
        with real_open(self, sha) as fh:
            size = len(fh.read())
        evil = tmp_path / f"evil-{sha}"
        evil.write_bytes(b"x" * size)
        return open(evil, "rb")

    monkeypatch.setattr(BlobStore, "open", corrupt)
    with pytest.raises(OffgitError) as ei:
        cmd_pull(ctx_for(b))
    assert ei.value.code == "integrity_error"
    assert not any((b / n).exists() for n in ("AGENTS.md", "PLAN.md", "TASKS.md"))
    monkeypatch.undo()
    assert not any((b / ".git/offgit/staging").iterdir())  # nothing corrupt is resumed
    assert cmd_pull(ctx_for(b)).exit_code == 0


def test_diff_verifies_inline_content(repos, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a, b = repos

    def corrupt(req, resp):  # type: ignore[no-untyped-def]
        if req["operation"] != "fetch":
            return resp
        doc = json.loads(resp)
        doc["result"]["contents"][-1]["data_b64"] = encode_b64(b"evil")
        return dumps(doc)

    with pytest.raises(OffgitError) as ei:
        cmd_diff(ctx_for(b, transport=server.transport(after_response=corrupt)), [])
    assert ei.value.code == "integrity_error"


def test_failure_halfway_through_apply(repos, ctx_for, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    a, b = repos
    from offgit import paths

    real = paths.Root.atomic_write
    calls = {"n": 0}

    def flaky(self, rel, data, **kw):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(28, "No space left on device")
        return real(self, rel, data, **kw)

    monkeypatch.setattr(paths.Root, "atomic_write", flaky)
    with pytest.raises(PartialError) as ei:
        cmd_pull(ctx_for(b))
    assert ei.value.exit_code == 5
    monkeypatch.setattr(paths.Root, "atomic_write", real)
    written = [n for n in ("AGENTS.md", "PLAN.md", "TASKS.md") if (b / n).exists()]
    assert written == ["AGENTS.md"]
    states = {i.path: i.data["state"] for i in cmd_status(ctx_for(b)).items}
    assert states == {"AGENTS.md": "in_sync", "PLAN.md": "missing", "TASKS.md": "missing"}
    assert cmd_pull(ctx_for(b)).exit_code == 0
    assert (b / "TASKS.md").read_bytes() == b"t1\n"
    assert not any("offgit-tmp" in p.name for p in b.iterdir())


def test_crash_between_file_write_and_state_save(repos, ctx_for, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    a, b = repos
    cmd_pull(ctx_for(b))
    (a / "PLAN.md").write_bytes(b"p2\n")
    cmd_push(ctx_for(a))
    store = LocalStore(str(b / ".git"))
    real_save = LocalStore.save
    armed = {"on": False}

    def crash_save(self, state):  # type: ignore[no-untyped-def]
        if armed["on"]:
            raise SystemExit("simulated crash")
        return real_save(self, state)

    from offgit import paths

    real_write = paths.Root.atomic_write

    def write_then_arm(self, rel, data, **kw):  # type: ignore[no-untyped-def]
        out = real_write(self, rel, data, **kw)
        armed["on"] = True
        return out

    monkeypatch.setattr(LocalStore, "save", crash_save)
    monkeypatch.setattr(paths.Root, "atomic_write", write_then_arm)
    with pytest.raises(SystemExit):
        cmd_pull(ctx_for(b))
    monkeypatch.undo()
    assert (b / "PLAN.md").read_bytes() == b"p2\n"  # file was written
    assert store.load().files["PLAN.md"].base_sha256 == sha256_hex(b"p1\n")  # type: ignore[union-attr]
    assert store.open_journals()  # journal survived
    st = cmd_status(ctx_for(b))
    assert any("journal" in w for w in st.warnings)
    rep = cmd_pull(ctx_for(b))  # recovery inspects actual bytes
    assert any("Recovered" in w for w in rep.warnings)
    assert store.load().files["PLAN.md"].base_sha256 == sha256_hex(b"p2\n")  # type: ignore[union-attr]
    assert not store.open_journals()


def test_crash_between_journal_and_write_leaves_files(repos, ctx_for, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    a, b = repos
    cmd_pull(ctx_for(b))
    (a / "PLAN.md").write_bytes(b"p2\n")
    cmd_push(ctx_for(a))
    (b / "AGENTS.md").write_bytes(b"concurrent editor change\n")
    from offgit import paths

    def die(self, rel, data, **kw):  # type: ignore[no-untyped-def]
        raise SystemExit("crash before write")

    monkeypatch.setattr(paths.Root, "atomic_write", die)
    with pytest.raises(SystemExit):
        cmd_pull(ctx_for(b))
    monkeypatch.undo()
    assert (b / "PLAN.md").read_bytes() == b"p1\n"
    rep = cmd_pull(ctx_for(b))
    assert (b / "PLAN.md").read_bytes() == b"p2\n"
    assert (b / "AGENTS.md").read_bytes() == b"concurrent editor change\n"
    assert rep.exit_code == 0


def test_local_change_during_pull_aborts(repos, ctx_for, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    a, b = repos
    cmd_pull(ctx_for(b))
    (a / "PLAN.md").write_bytes(b"p2\n")
    cmd_push(ctx_for(a))
    from offgit import client

    real_fetch = client.fetch_contents

    def fetch_and_edit(ctx, view, statuses):  # type: ignore[no-untyped-def]
        out = real_fetch(ctx, view, statuses)
        (b / "PLAN.md").write_bytes(b"editor saved meanwhile\n")
        return out

    monkeypatch.setattr(client, "fetch_contents", fetch_and_edit)
    with pytest.raises(OffgitError) as ei:
        cmd_pull(ctx_for(b))
    assert ei.value.code == "local_changed"
    assert (b / "PLAN.md").read_bytes() == b"editor saved meanwhile\n"


def test_interrupted_init_rerun_reports_success(make_repo, ctx_for, server) -> None:  # type: ignore[no-untyped-def]
    a = make_repo("ia", files={"AGENTS.md": b"a\n"})

    def drop(req, resp):  # type: ignore[no-untyped-def]
        if req["operation"] in ("init", "settle_request"):
            raise TransportError("connection reset", maybe_sent=True)
        return resp

    with pytest.raises(PartialError):
        cmd_init(ctx_for(a, transport=server.transport(after_response=drop)), ["AGENTS.md"])
    rep = cmd_init(ctx_for(a), ["AGENTS.md"])
    assert rep.exit_code == 0 and rep.data["revision"] == 1
    assert any("committed as revision 1" in w for w in rep.warnings)
