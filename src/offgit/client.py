"""Client operations: init, push, pull, sync, status, add, remove, diff, history,
restore, rebaseline, list, projects, retention, doctor.

Each operation returns a :class:`~offgit.output.Report`.  Errors that abort an
operation before anything happened are raised as :class:`OffgitError`.
"""

from __future__ import annotations

import difflib
import os
import shutil
import stat
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from offgit import gitrepo, sizes
from offgit.config import Config
from offgit.errors import (
    EXIT_CONFLICT,
    EXIT_CONNECTIVITY,
    EXIT_PARTIAL,
    EXIT_USAGE,
    ConflictError,
    LocalChangedError,
    OffgitError,
    PartialError,
    RecoveryRequired,
    RepoError,
    UnsafeLocalFile,
    UsageError,
)
from offgit.hashing import sha256_hex, short
from offgit.identity import ProjectIdentity, identity_from_url, redact_url
from offgit.local_state import FileBase, LocalStore, State, utcnow
from offgit.output import Report, listing_summary
from offgit.paths import (
    Root,
    check_collisions,
    hash_path,
    make_temp_name,
    normalize_user_path,
    validate_rel_path,
)
from offgit.progress import Progress
from offgit.protocol import (
    DEFAULT_LIMITS,
    HARD_LIMITS,
    decode_b64,
    encode_b64,
    validate_manifest_entries,
)
from offgit.reconcile import FileStatus, Kind, Observation, Plan, Remote, classify, make_plan
from offgit.selection import Listing, resolve_patterns
from offgit.transport import (
    RESUME_HINT,
    RemoteError,
    RpcClient,
    SSHTransport,
    StallError,
    Transport,
    TransportError,
)

MAX_CAS_ATTEMPTS = 3
DOWNLOAD_ATTEMPTS = 3
Confirm = Callable[[str], bool]
# Why these paths cannot be pulled as they are, or None.
Problem = Callable[[set[str]], str | None]


@dataclass
class Offer:
    """What ``pull --select`` shows the user."""

    listing: Listing
    problem: Problem
    replaces: list[str]  # --prefer-remote files whose local version would be replaced
    notice: str | None = None  # why the list is shown again


# Asks the user which files to pull (and to confirm); None cancels.
Choose = Callable[[Offer], set[str] | None]


# ---------------------------------------------------------------------------
# context


@dataclass
class Context:
    cfg: Config
    worktree: gitrepo.Worktree
    remote_name: str
    identity: ProjectIdentity
    local: LocalStore
    rpc: RpcClient
    server_label: str
    started: float
    progress: Progress = field(default_factory=Progress)

    def report(self, command: str) -> Report:
        return Report(command=command, repository=self.identity.canonical, server=self.server_label)


def make_rpc(cfg: Config, transport: Transport | None = None) -> tuple[RpcClient, str]:
    server = cfg.require_server()
    transport = transport or SSHTransport(server)
    return (
        RpcClient(
            transport,
            device=cfg.device_name,
            timeout=float(server.operation_timeout),
            stall_timeout=float(server.stall_timeout),
        ),
        transport.describe(),
    )


def open_context(
    cfg: Config,
    *,
    cwd: str | None = None,
    remote: str | None = None,
    transport: Transport | None = None,
) -> Context:
    wt = gitrepo.find_worktree(cwd)
    local = LocalStore(wt.git_dir)
    state = local.load()
    stored = local.load_settings().get("remote_name")
    remote_name = remote or (state.remote_name if state else None) or stored or cfg.default_remote
    url = gitrepo.remote_url(wt.root, remote_name)
    identity = identity_from_url(url, cfg.host_aliases)
    if state is not None and state.project_id != identity.project_id:
        raise RepoError(
            f"Git remote {remote_name!r} now identifies {identity.canonical}, but this worktree's "
            f"offgit state belongs to {state.canonical_remote}",
            code="remote_changed",
            hint=(
                "If you switched remotes by mistake, restore the old URL or pass --remote. If the "
                f"repository was renamed, move {local.state_path} aside and ask the server admin to "
                "migrate the project (docs/server-setup.md#renames). offgit never merges identities."
            ),
            details={"state_remote": state.canonical_remote, "current_remote": identity.canonical},
        )
    rpc, label = make_rpc(cfg, transport)
    return Context(
        cfg=cfg,
        worktree=wt,
        remote_name=remote_name,
        identity=identity,
        local=local,
        rpc=rpc,
        server_label=f"{cfg.require_server().host} ({'SSH' if transport is None else label})",
        started=time.monotonic(),
    )


def _project(ctx: Context) -> dict[str, str]:
    return {"canonical_remote": ctx.identity.canonical, "id": ctx.identity.project_id}


# ---------------------------------------------------------------------------
# remote snapshot


@dataclass
class RemoteView:
    exists: bool
    revision: int
    entries: dict[str, Remote]
    server_id: str
    server_epoch: str
    limits: dict[str, int]
    backup: dict[str, Any]
    storage: dict[str, Any]
    retention: dict[str, Any]

    @property
    def registered(self) -> dict[str, Remote]:
        return {p: e for p, e in self.entries.items() if e.registered}


def _limits(raw: Any) -> dict[str, int]:
    out = dict(DEFAULT_LIMITS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in HARD_LIMITS and isinstance(v, int) and not isinstance(v, bool) and v > 0:
                out[k] = min(v, HARD_LIMITS[k])
    return out


def fetch_view(ctx: Context) -> RemoteView:
    res = ctx.rpc.call("manifest", project=_project(ctx))
    limits = _limits(res.get("limits"))
    entries = validate_manifest_entries(res.get("manifest", []), limits, "manifest")
    server = ctx.rpc.last_server or {}
    rev = res.get("revision")
    if not isinstance(rev, int) or isinstance(rev, bool) or rev < 0:
        raise TransportError("invalid revision in server response", maybe_sent=False)
    return RemoteView(
        exists=bool(res.get("exists")),
        revision=rev,
        entries={e["path"]: Remote.from_entry(e) for e in entries},
        server_id=server.get("id", ""),
        server_epoch=server.get("epoch", ""),
        limits=limits,
        backup=backup if isinstance(backup := res.get("backup"), dict) else {},
        storage=storage if isinstance(storage := res.get("storage"), dict) else {},
        retention=retention if isinstance(retention := res.get("retention"), dict) else {},
    )


def require_project(ctx: Context, view: RemoteView) -> None:
    if not view.exists:
        raise UsageError(
            f"{ctx.identity.canonical} is not registered on the server",
            code="project_not_found",
            hint="Register files once with: offgit init -f FILE...",
        )


def check_epoch(ctx: Context, state: State | None, view: RemoteView) -> None:
    if state is None or state.server_epoch is None:
        return
    if state.server_id != view.server_id or state.server_epoch != view.server_epoch:
        raise RecoveryRequired(
            "The server's identity or epoch changed since this worktree last synchronized "
            "(server restored from backup, reset, or replaced)",
            code="server_epoch_changed",
            hint="Run 'offgit rebaseline' (keeps local files, re-verifies bases, never pushes)",
            details={
                "state_server_id": state.server_id,
                "state_epoch": state.server_epoch,
                "server_id": view.server_id,
                "server_epoch": view.server_epoch,
            },
        )


# ---------------------------------------------------------------------------
# local observation


def observe(
    ctx: Context, paths: Iterable[str], *, max_bytes: int | None = None, git_checks: bool = True
) -> dict[str, Observation]:
    plist = sorted(set(paths))
    ignored = gitrepo.ignored_paths(ctx.worktree.root, plist) if git_checks else set(plist)
    tracked = gitrepo.tracked_paths(ctx.worktree.root, plist) if git_checks else set()
    out: dict[str, Observation] = {}
    with Root(ctx.worktree.root) as root:
        for p in plist:
            if p in tracked:
                out[p] = Observation(
                    p, exists=True, unsafe="tracked by Git (offgit only syncs ignored files)"
                )
                continue
            try:
                lf = root.inspect(p, max_bytes=max_bytes)
            except UnsafeLocalFile as exc:
                out[p] = Observation(p, exists=True, unsafe=exc.message.split(": ", 1)[-1])
                continue
            if p not in ignored:
                out[p] = Observation(
                    p,
                    exists=lf.exists,
                    sha256=lf.sha256,
                    size=lf.size,
                    data=lf.data,
                    unsafe="not ignored by Git; " + gitrepo.ignore_hint(p),
                )
                continue
            out[p] = Observation(p, exists=lf.exists, sha256=lf.sha256, size=lf.size, data=lf.data)
    return out


def compute_statuses(
    ctx: Context, state: State | None, view: RemoteView
) -> tuple[list[FileStatus], dict[str, Observation]]:
    paths = set(view.registered) | set(state.files if state else {})
    obs = observe(ctx, paths)
    statuses = []
    for p in sorted(paths):
        base = state.files.get(p) if state else None
        statuses.append(classify(p, base, obs[p], view.entries.get(p)))
    return statuses, obs


# ---------------------------------------------------------------------------
# pending mutations (unknown outcomes)


def _pending_record(
    ctx: Context,
    request: dict[str, Any],
    view_epoch: str,
    server_id: str,
    set_bases: dict[str, str],
    drop_bases: list[str],
) -> dict[str, Any]:
    return {
        "request_id": request["request_id"],
        "operation": request["operation"],
        "project_id": ctx.identity.project_id,
        "canonical_remote": ctx.identity.canonical,
        "remote_name": ctx.remote_name,
        "server_id": server_id,
        "server_epoch": view_epoch,
        "expected_revision": request.get("expected_revision"),
        "set_bases": set_bases,
        "drop_bases": drop_bases,
        "created_at": utcnow(),
    }


def _apply_commit(
    ctx: Context, state: State | None, pending: dict[str, Any], revision: int
) -> State:
    if state is None:
        state = State(
            project_id=ctx.identity.project_id,
            canonical_remote=ctx.identity.canonical,
            remote_name=ctx.remote_name,
        )
    state.server_id = pending["server_id"]
    state.server_epoch = pending["server_epoch"]
    for path, sha in pending.get("set_bases", {}).items():
        state.files[path] = FileBase(sha, True, revision)
    for path in pending.get("drop_bases", []):
        state.files.pop(path, None)
    state.last_seen_revision = max(state.last_seen_revision, revision)
    return state


def settle_pending(ctx: Context, state: State | None, report: Report) -> State | None:
    pending = ctx.local.load_pending()
    if pending is None:
        return state
    if pending.get("project_id") != ctx.identity.project_id:
        raise RecoveryRequired(
            "A pending operation for a different project is recorded in this worktree",
            code="pending_mismatch",
            hint=f"Inspect and remove {ctx.local.pending_path}",
        )
    try:
        res = ctx.rpc.call(
            "settle_request",
            project=_project(ctx),
            expected_server_epoch=pending["server_epoch"],
            target_request_id=pending["request_id"],
        )
    except RemoteError as exc:
        if exc.code == "epoch_mismatch":
            raise RecoveryRequired(
                "An interrupted operation cannot be settled because the server epoch changed",
                code="server_epoch_changed",
                hint="Run 'offgit rebaseline'",
            ) from exc
        raise
    if res.get("status") == "committed":
        resp = res.get("response") or {}
        revision = int(resp.get("revision", 0))
        state = _apply_commit(ctx, state, pending, revision)
        ctx.local.save(state)
        report.warnings.append(
            f"Recovered interrupted {pending['operation']}: it was committed as revision {revision}"
        )
    else:
        report.warnings.append(
            f"Recovered interrupted {pending['operation']}: it was not committed (no change on server)"
        )
    ctx.local.clear_pending()
    return state


def send_mutation(
    ctx: Context,
    state: State | None,
    request: dict[str, Any],
    record: dict[str, Any],
) -> tuple[dict[str, Any], State]:
    """Send a mutation with a durable pending record; resolve unknown outcomes."""
    ctx.local.write_pending(record)
    try:
        result = ctx.rpc.send(request)
    except RemoteError:
        ctx.local.clear_pending()  # structured error => definitely not committed
        raise
    except TransportError as exc:
        # Outcome unknown: try once to settle it right away.
        try:
            settled = ctx.rpc.call(
                "settle_request",
                project=_project(ctx),
                expected_server_epoch=record["server_epoch"],
                target_request_id=request["request_id"],
            )
        except OffgitError:
            raise PartialError(
                f"Outcome of {request['operation']} is unknown: {exc.message}",
                code="outcome_unknown",
                hint="Nothing local was changed. Re-run any offgit command when the server is "
                "reachable; offgit will settle the interrupted request first.",
            ) from exc
        if settled.get("status") != "committed":
            ctx.local.clear_pending()
            raise
        result = settled.get("response") or {}
    revision = int(result.get("revision", 0))
    state = _apply_commit(ctx, state, record, revision)
    ctx.local.save(state)
    ctx.local.clear_pending()
    return result, state


# ---------------------------------------------------------------------------
# pull journal (staged downloads)


def recover_journals(ctx: Context, state: State | None, report: Report) -> State | None:
    for op_dir, journal in ctx.local.open_journals():
        state = _recover_one(ctx, state, op_dir, journal, report)
    return state


def _recover_one(
    ctx: Context, state: State | None, op_dir: Path, journal: dict[str, Any], report: Report
) -> State | None:
    if journal.get("status") == "corrupt":
        raise RecoveryRequired(
            f"A recovery journal is unreadable: {op_dir}",
            code="journal_corrupt",
            hint="Inspect the directory (it holds pre-write copies of your files), then move it aside",
        )
    same_epoch = state is not None and journal.get("server_epoch") == state.server_epoch
    keep = bool(journal.get("keep"))
    unresolved = []
    with Root(ctx.worktree.root) as root:
        for e in journal.get("entries", []):
            path = e["path"]
            if e.get("temp_name"):
                root.remove_temp(path, e["temp_name"])
            try:
                lf = root.inspect(path)
            except (UnsafeLocalFile, LocalChangedError):
                unresolved.append(path)
                continue
            current = lf.sha256 if lf.exists else None
            if current == e["planned_sha256"]:
                if same_epoch and state is not None:
                    state.files[path] = FileBase(e["planned_sha256"], True, journal["revision"])
                e["applied"] = True
            elif current == e.get("prewrite_sha256"):
                e["applied"] = False
            else:
                unresolved.append(path)
    journal["status"] = "recovered"
    journal["recovered_at"] = utcnow()
    ctx.local.write_journal(op_dir, journal)
    if state is not None:
        ctx.local.save(state)
    if unresolved or keep:
        report.warnings.append(
            f"Recovered an interrupted {journal.get('operation', 'pull')}; pre-write copies kept in "
            f"{op_dir}" + (f" (check: {', '.join(unresolved)})" if unresolved else "")
        )
    else:
        ctx.local.remove_operation_dir(op_dir)
        report.warnings.append(f"Recovered an interrupted {journal.get('operation', 'pull')}")
    return state


Content = bytes | Path


def fetch_contents(
    ctx: Context, view: RemoteView, statuses: list[FileStatus]
) -> dict[str, Content]:
    """Verified server content per path, as staged files (used by ``pull`` and ``sync``).

    Everything is streamed with ``blob_get``: progress is exact and an interrupted download
    resumes, neither of which the inline ``fetch`` response allows.
    """
    if not statuses:
        return {}
    ctx.progress.status("Connecting…")
    # A fetch of no paths carries no content; it fails with revision_changed if the project
    # moved on since it was planned.
    res = ctx.rpc.call("fetch", project=_project(ctx), expected_revision=view.revision, paths=[])
    if res.get("revision") != view.revision:
        raise TransportError("server returned a different revision than pinned", maybe_sent=False)
    staged = download_blobs(ctx, {s.remote or "": s.remote_size or 0 for s in statuses})
    return {s.path: staged[s.remote or ""] for s in statuses}


def fetch_for_diff(
    ctx: Context, view: RemoteView, statuses: list[FileStatus]
) -> dict[str, Content]:
    """Like :func:`fetch_contents`, but small files stay in memory and never touch the disk."""
    if not statuses:
        return {}
    res = ctx.rpc.call(
        "fetch",
        project=_project(ctx),
        expected_revision=view.revision,
        paths=[s.path for s in statuses],
    )
    if res.get("revision") != view.revision:
        raise TransportError("server returned a different revision than pinned", maybe_sent=False)
    out: dict[str, Content] = {}
    streamed: dict[str, str] = {}
    sizes_by_sha: dict[str, int] = {}
    want = {s.path: s for s in statuses}
    seen: set[str] = set()
    for item in res.get("contents", []):
        path = item.get("path")
        if path not in want or path in seen:
            raise TransportError("server returned unexpected content", maybe_sent=False)
        seen.add(path)
        expected = want[path].remote
        size = item.get("size")
        if (
            item.get("sha256") != expected
            or not isinstance(size, int)
            or isinstance(size, bool)
            or size < 0
        ):
            raise OffgitError(
                f"{path}: downloaded content failed verification; nothing was written",
                code="integrity_error",
            )
        if "data_b64" not in item:
            streamed[path] = expected or ""
            sizes_by_sha[expected or ""] = size
            continue
        data = decode_b64(item["data_b64"], max_bytes=sizes.INLINE_BUDGET_BYTES * 2)
        if len(data) != size or sha256_hex(data) != expected:
            raise OffgitError(
                f"{path}: downloaded content failed verification; nothing was written",
                code="integrity_error",
            )
        out[path] = data
    if seen != set(want):
        raise TransportError("server omitted requested content", maybe_sent=False)
    if streamed:
        staged = download_blobs(ctx, sizes_by_sha)
        for path, sha in streamed.items():
            out[path] = staged[sha]
    return out


_STAGING_MAX_AGE = 7 * 86400


def _clean_staging(staging: Path) -> None:
    now = time.time()
    for f in staging.iterdir():
        try:
            if now - f.lstat().st_mtime > _STAGING_MAX_AGE:
                f.unlink()
        except OSError:
            pass


def discard_staged(contents: dict[str, Content]) -> None:
    for c in contents.values():
        if isinstance(c, Path):
            c.unlink(missing_ok=True)


class _PartWriter:
    """Appends streamed bytes to ``<sha>.part`` files.

    Blobs arrive one after another, so only one file is open at a time: a batch can hold
    more blobs than a process may open files (256 by default on macOS).
    """

    def __init__(self, staging: Path, progress: Progress) -> None:
        self.staging = staging
        self.progress = progress
        self.sha: str | None = None
        self.fh: IO[bytes] | None = None

    def write(self, sha: str, chunk: bytes) -> None:
        if sha != self.sha or self.fh is None:
            self.close()
            fd = os.open(
                self.staging / f"{sha}.part",
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            self.fh = os.fdopen(fd, "ab")
            self.sha = sha
        self.fh.write(chunk)
        self.progress.received(len(chunk))

    def close(self) -> None:
        fh, self.fh, self.sha = self.fh, None, None
        if fh is not None:
            with fh:
                fh.flush()
                os.fsync(fh.fileno())


def download_blobs(ctx: Context, wanted: dict[str, int]) -> dict[str, Path]:
    """Stream blobs into the Git-private staging folder; resumable and verified.

    Returns ``{sha256: staged file}``.
    """
    staging = ctx.local.staging_dir
    staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    _clean_staging(staging)
    out: dict[str, Path] = {}
    todo: dict[str, int] = {}
    for sha, size in wanted.items():
        final = staging / sha
        if final.is_file() and hash_path(final) == (sha, size):
            out[sha] = final
            continue
        final.unlink(missing_ok=True)
        part = staging / f"{sha}.part"
        offset = part.stat().st_size if part.is_file() else 0
        if offset > size:
            part.unlink()
            offset = 0
        todo[sha] = offset
    needed = sum(wanted[s] - off for s, off in todo.items())
    free = shutil.disk_usage(staging).free
    if needed > free:
        raise UsageError(
            f"Not enough local disk space: the download needs {sizes.human_bytes(needed)}, "
            f"{sizes.human_bytes(free)} is free; nothing was written",
            code="insufficient_space",
        )
    ctx.progress.start(sum(wanted.values()), sum(wanted.values()) - needed)
    last: OffgitError | None = None
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        if not todo:
            return out
        try:
            for batch in _batches(list(todo), wanted):
                writer = _PartWriter(staging, ctx.progress)
                try:
                    ctx.rpc.download(
                        _project(ctx),
                        [{"sha256": s, "offset": todo[s]} for s in batch],
                        writer.write,
                    )
                finally:
                    writer.close()
                bad = False
                for sha in batch:
                    part = staging / f"{sha}.part"
                    if not part.exists():  # zero-length blob: nothing was streamed
                        part.touch(mode=0o600)
                    if hash_path(part) != (sha, wanted[sha]):
                        part.unlink()
                        bad = True  # check the rest first, so no bad part is resumed later
                        continue
                    os.replace(part, staging / sha)
                    out[sha] = staging / sha
                    del todo[sha]
                if bad:
                    raise OffgitError(
                        "downloaded content failed verification; nothing was written",
                        code="integrity_error",
                    )
        except StallError:
            raise  # waiting through more silent periods would only look like a hang
        except TransportError as exc:
            last = exc
            exc.hint = exc.hint or RESUME_HINT
            if attempt < DOWNLOAD_ATTEMPTS:
                ctx.progress.status(
                    f"Connection lost; retrying ({attempt + 1}/{DOWNLOAD_ATTEMPTS})…"
                )
            for sha in todo:
                part = staging / f"{sha}.part"
                todo[sha] = part.stat().st_size if part.is_file() else 0
    if todo:
        assert last is not None
        raise last
    return out


def _batches(shas: list[str], size_of: dict[str, int]) -> list[list[str]]:
    """Group transfers: at most 500 blobs or ~4 GiB per stream (a bigger blob goes alone)."""
    out: list[list[str]] = []
    cur: list[str] = []
    total = 0
    for sha in shas:
        n = size_of[sha]
        if cur and (len(cur) >= 500 or total + n > 4 * sizes.GIB):
            out.append(cur)
            cur, total = [], 0
        cur.append(sha)
        total += n
    if cur:
        out.append(cur)
    return out


def apply_downloads(
    ctx: Context,
    state: State,
    downloads: list[FileStatus],
    contents: dict[str, Content],
    revision: int,
    *,
    keep_paths: set[str],
    operation: str,
) -> list[str]:
    """Write verified downloads with a durable journal. Returns applied paths."""
    if not downloads:
        return []
    paths = [s.path for s in downloads]
    # Fresh safety re-check immediately before writing.
    recheck = observe(ctx, paths)
    for s in downloads:
        ob = recheck[s.path]
        if ob.unsafe:
            raise UnsafeLocalFile(f"{s.path}: {ob.unsafe}; nothing was written", code="unsafe_path")
        now = ob.sha256 if ob.exists else None
        if now != s.local:
            raise LocalChangedError(
                f"{s.path} changed locally while offgit was working; nothing was written",
                hint="Re-run the command",
            )
    op_id, op_dir = ctx.local.new_operation_dir()
    entries: list[dict[str, Any]] = []
    for s in downloads:
        ob = recheck[s.path]
        backup = None
        if ob.exists:
            backup = f"files/{len(entries):04d}"
            bpath = op_dir / backup
            bpath.parent.mkdir(mode=0o700, exist_ok=True)
            if ob.data is not None:
                atomic_write_private_bytes(bpath, ob.data)
            else:
                assert ob.sha256 is not None
                with Root(ctx.worktree.root) as root:
                    root.link_or_copy_out(s.path, bpath, ob.sha256)
        entries.append(
            {
                "path": s.path,
                "expected_base": s.base,
                "prewrite_sha256": ob.sha256 if ob.exists else None,
                "planned_sha256": s.remote,
                "backup": backup,
                "temp_name": None,
                "applied": False,
            }
        )
    journal = {
        "operation_id": op_id,
        "operation": operation,
        "status": "applying",
        "created_at": utcnow(),
        "canonical_remote": ctx.identity.canonical,
        "server_epoch": state.server_epoch,
        "revision": revision,
        "keep": bool(keep_paths & set(paths)),
        "entries": entries,
    }
    ctx.local.write_journal(op_dir, journal)  # durable before any write
    applied: list[str] = []
    uses: dict[Path, int] = {}
    for e in entries:
        c = contents[e["path"]]
        if isinstance(c, Path):
            uses[c] = uses.get(c, 0) + 1
    try:
        with Root(ctx.worktree.root) as root:
            for e in entries:
                e["temp_name"] = make_temp_name(e["path"].split("/")[-1])
                ctx.local.write_journal(op_dir, journal)
                content = contents[e["path"]]
                last_use = False
                if isinstance(content, Path):
                    uses[content] -= 1
                    last_use = uses[content] == 0
                root.atomic_write(
                    e["path"],
                    content,
                    expected_sha256=e["prewrite_sha256"],
                    temp_name=e["temp_name"],
                    move=last_use,
                )
                e["applied"] = True
                ctx.local.write_journal(op_dir, journal)
                state.files[e["path"]] = FileBase(e["planned_sha256"], True, revision)
                applied.append(e["path"])
    except (OSError, OffgitError) as exc:
        ctx.local.save(state)
        rep = Report(command=operation)
        _recover_one(ctx, state, op_dir, journal, rep)
        raise PartialError(
            f"{operation} stopped after writing {len(applied)} of {len(entries)} files: "
            f"{getattr(exc, 'message', None) or exc}",
            code="partial_apply",
            hint=f"Local copies from before the write are in {op_dir}. Run 'offgit status'.",
            details={"applied": applied, "recovery_dir": str(op_dir)},
        ) from exc
    ctx.local.save(state)
    journal["status"] = "complete"
    journal["completed_at"] = utcnow()
    ctx.local.write_journal(op_dir, journal)
    if not journal["keep"]:
        ctx.local.remove_operation_dir(op_dir)
    return applied


def atomic_write_private_bytes(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            view = view[n:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# report helpers

_KIND_TEXT = {
    Kind.IN_SYNC: ("in sync", "same"),
    Kind.LOCAL_AHEAD: ("local ahead", "warn"),
    Kind.REMOTE_AHEAD: ("remote ahead", "warn"),
    Kind.CONFLICT: ("conflict", "error"),
    Kind.MISSING: ("missing locally", "warn"),
    Kind.UNREGISTERED: ("unregistered on server (local file kept)", "warn"),
    Kind.UNREGISTERED_MODIFIED: (
        "unregistered on server, modified locally (run 'offgit add' to re-register)",
        "error",
    ),
    Kind.UNSAFE: ("unsafe", "error"),
}


def _conflict_line(s: FileStatus) -> str:
    return (
        f"has local and remote changes (base {short(s.base)}, local {short(s.local)}, "
        f"remote {short(s.remote)})"
    )


def report_blocked(report: Report, plan: Plan, command: str) -> Report:
    for s in plan.conflicts:
        report.add(
            s.path,
            _conflict_line(s) if s.base else (s.detail or "conflict"),
            "error",
            state="conflict",
        )
    for s in plan.unsafe:
        report.add(s.path, f"unsafe: {s.detail}", "error", state="unsafe")
    if plan.conflicts:
        names = " ".join(s.path for s in plan.conflicts)
        report.summary = "No files changed. Inspect: offgit diff " + names
        report.notes.append(
            "Resolve explicitly with 'offgit push --prefer-local FILE' or "
            "'offgit pull --prefer-remote FILE' after reviewing the diff"
        )
        report.exit_code = EXIT_CONFLICT
    else:
        report.summary = "No files changed: unsafe paths must be fixed first"
        report.exit_code = EXIT_USAGE
    report.summary_style = "error"
    report.data["conflicts"] = [s.to_dict() for s in plan.conflicts]
    report.data["unsafe"] = [s.to_dict() for s in plan.unsafe]
    return report


def _finish(report: Report, ctx: Context) -> Report:
    report.data["duration_seconds"] = round(time.monotonic() - ctx.started, 3)
    report.data["bytes_sent"] = ctx.rpc.bytes_sent
    report.data["bytes_received"] = ctx.rpc.bytes_received
    return report


def _validate_resolution(plan_statuses: list[FileStatus], paths: set[str]) -> None:
    by = {s.path: s for s in plan_statuses}
    for p in sorted(paths):
        s = by.get(p)
        if s is None:
            raise UsageError(f"{p} is not registered", code="not_registered")
        if s.kind is not Kind.CONFLICT:
            raise UsageError(
                f"{p} is not in conflict ({_KIND_TEXT[s.kind][0]}); explicit resolution only applies "
                "to conflicted files",
                code="not_conflicted",
            )


def _require_confirm(confirm: Confirm | None, yes: bool, prompt: str) -> None:
    if yes:
        return
    if confirm is None:
        raise UsageError(
            "Confirmation required; re-run with --yes",
            code="confirmation_required",
            hint="Non-interactive and --json modes never prompt",
        )
    if not confirm(prompt):
        raise UsageError("Aborted; nothing changed", code="aborted")


def _prepare(ctx: Context, *, mutate: bool, report: Report) -> tuple[State | None, RemoteView]:
    state = ctx.local.load()
    view = fetch_view(ctx)
    require_project(ctx, view)
    if mutate:
        pending = ctx.local.load_pending()
        if pending is not None and (
            pending.get("server_epoch") != view.server_epoch
            or pending.get("server_id") != view.server_id
        ):
            raise RecoveryRequired(
                "An interrupted operation was recorded against a different server epoch",
                code="server_epoch_changed",
                hint="Run 'offgit rebaseline'",
            )
        check_epoch(ctx, state, view)
        state = settle_pending(ctx, state, report)
        state = recover_journals(ctx, state, report)
        if pending is not None:
            view = fetch_view(ctx)
    else:
        check_epoch(ctx, state, view)
        if ctx.local.load_pending() is not None:
            report.warnings.append(
                "An interrupted operation is pending; the next push/pull settles it"
            )
        if ctx.local.open_journals():
            report.warnings.append(
                "An interrupted pull journal exists; the next push/pull recovers it"
            )
    return state, view


def _new_state(ctx: Context, view: RemoteView, state: State | None) -> State:
    if state is None:
        state = State(
            project_id=ctx.identity.project_id,
            canonical_remote=ctx.identity.canonical,
            remote_name=ctx.remote_name,
        )
    state.server_id = view.server_id
    state.server_epoch = view.server_epoch
    state.last_seen_revision = max(state.last_seen_revision, view.revision)
    return state


def _handle_unregistered(state: State, plan: Plan, report: Report) -> None:
    for s in plan.unregistered:
        if s.kind is Kind.UNREGISTERED:
            report.add(s.path, "unregistered on server; local file left untouched", "warn")
            state.files.pop(s.path, None)
        else:
            report.add(
                s.path,
                "unregistered on server but modified locally; local file kept. "
                "Run 'offgit add' to re-register or 'offgit remove' to acknowledge",
                "error",
            )


# ---------------------------------------------------------------------------
# commands


def _expand_dirs(ctx: Context, dirs: list[str], report: Report) -> list[str]:
    """Every regular file Git ignores (and does not track) under each directory."""
    root = ctx.worktree.root
    found: list[str] = []
    for arg in dirs:
        d = arg
        while d.startswith("./"):
            d = d[2:]
        d = d.rstrip("/")
        if d == ".":
            d = ""
        if d:
            validate_rel_path(d)
        label = f"{d}/" if d else "."
        try:
            st = os.lstat(os.path.join(root, d))
        except FileNotFoundError:
            raise UsageError(f"{label} does not exist", code="dir_missing") from None
        if not stat.S_ISDIR(st.st_mode):
            raise UsageError(
                f"{arg} is not a directory",
                code="not_a_directory",
                hint="Register single files with -f FILE",
            )
        count = 0
        for p in gitrepo.ignored_untracked_under(root, d):
            if p.endswith("/"):
                report.add(p, "skipped: nested Git repository", "warn")
                continue
            validate_rel_path(p)
            try:
                mode = os.lstat(os.path.join(root, p)).st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(mode):
                report.add(p, "skipped: not a regular file", "warn")
                continue
            found.append(p)
            count += 1
        if not count:
            raise UsageError(
                f"{label} contains no files that Git ignores",
                code="no_ignored_files",
                hint=gitrepo.ignore_hint(label) if d else None,
            )
    return found


def cmd_init(
    ctx: Context,
    files: list[str],
    dirs: list[str] | None = None,
    *,
    yes: bool = False,
    confirm: Confirm | None = None,
) -> Report:
    report = ctx.report("init")
    if not files and not dirs:
        raise UsageError(
            "init needs at least one file or directory: offgit init -f FILE... | -r DIR...",
            code="no_files",
        )
    paths = [normalize_user_path(f) for f in files]
    explicit = set(paths)
    for p in _expand_dirs(ctx, dirs or [], report):
        if p not in explicit:
            explicit.add(p)
            paths.append(p)
    check_collisions(paths)
    with ctx.local.lock():
        state = ctx.local.load()
        pending = ctx.local.load_pending()
        view = fetch_view(ctx)
        if pending is not None:
            state = settle_pending(ctx, state, report)
            view = fetch_view(ctx)
            if (
                pending.get("operation") == "init"
                and state is not None
                and set(pending.get("set_bases", {})) == set(state.files)
                and set(paths) == set(state.files)
            ):
                for p in paths:
                    report.add(p, "uploaded (by the interrupted init)", "ok")
                report.summary = f"Registered {len(paths)} files · revision {view.revision}"
                report.data["revision"] = view.revision
                return _finish(report, ctx)
        if state is not None and state.files:
            raise UsageError(
                "This worktree is already initialized for offgit",
                code="already_initialized",
                hint="Use 'offgit add FILE...' to register more files",
            )
        if view.exists:
            raise UsageError(
                f"{ctx.identity.canonical} is already registered on the server; nothing was overwritten",
                code="project_exists",
                hint="Use 'offgit pull' to fetch the registered files, or 'offgit add FILE...' to register more",
            )
        if len(paths) > view.limits["max_paths"]:
            raise UsageError(
                f"Selected {len(paths)} files; the server allows at most {view.limits['max_paths']} per project",
                code="limit_exceeded",
            )
        obs = observe(ctx, paths)
        _require_local_files(obs, paths)
        total = sum(obs[p].size or 0 for p in paths)
        if total > view.limits["max_project_bytes"]:
            raise UsageError(
                "Selected files exceed the server's project limits", code="limit_exceeded"
            )
        upload = plan_upload(ctx, (obs[p] for p in paths))
        _confirm_large(
            view,
            [(p, obs[p].size or 0, None) for p in paths],
            new_paths=len(paths),
            yes=yes,
            confirm=confirm,
        )
        run_upload(ctx, upload)
        req = ctx.rpc.build(
            "init",
            project=_project(ctx),
            expected_server_epoch=view.server_epoch,
            files=[_content(obs[p], upload.inline) for p in paths],
        )
        record = _pending_record(
            ctx, req, view.server_epoch, view.server_id, {p: obs[p].sha256 or "" for p in paths}, []
        )
        result, _state = send_mutation(ctx, state, req, record)
        ctx.local.save_settings({"remote_name": ctx.remote_name})
    for p in paths:
        report.add(p, "uploaded", "ok", sha256=obs[p].sha256, size=obs[p].size)
    report.summary = f"Registered {len(paths)} file{'s' if len(paths) != 1 else ''} · revision {result['revision']}"
    report.data["revision"] = result["revision"]
    return _finish(report, ctx)


def _require_local_files(obs: dict[str, Observation], paths: list[str]) -> None:
    for p in paths:
        ob = obs[p]
        if ob.unsafe:
            raise UnsafeLocalFile(f"{p}: {ob.unsafe}", code="unsafe_path")
        if not ob.exists:
            raise UsageError(
                f"{p} does not exist; offgit only registers existing regular files",
                code="file_missing",
            )


def _content(
    ob: Observation,
    inline: set[str],
    expected: str | None = None,
    with_expected: bool = False,
) -> dict[str, Any]:
    """A content item; bytes are inlined only for blobs in ``inline`` (others are uploaded)."""
    assert ob.sha256 is not None and ob.size is not None
    item: dict[str, Any] = {"path": ob.path, "sha256": ob.sha256, "size": ob.size}
    if ob.sha256 in inline:
        assert ob.data is not None
        item["data_b64"] = encode_b64(ob.data)
    if with_expected:
        item["expected_sha256"] = expected
    return item


# ---------------------------------------------------------------------------
# uploads


@dataclass
class UploadPlan:
    """Which new contents the server lacks and how each one travels."""

    obs: dict[str, Observation]  # by sha256
    missing: dict[str, int]  # sha256 -> bytes the server already holds (resume offset)
    inline: set[str]
    stream: list[str]

    @property
    def needed(self) -> int:
        return sum((self.obs[s].size or 0) - off for s, off in self.missing.items())


def _blob_status(ctx: Context, shas: list[str]) -> tuple[dict[str, int | None], dict[str, Any]]:
    """``{sha: None if stored else resume offset}`` and the server's storage report."""
    out: dict[str, int | None] = {}
    storage: dict[str, Any] = {}
    for i in range(0, len(shas), 5000):
        chunk = shas[i : i + 5000]
        res = ctx.rpc.call("blob_status", blobs=chunk)
        items = res.get("blobs")
        if (
            not isinstance(items, list)
            or [b.get("sha256") if isinstance(b, dict) else None for b in items] != chunk
        ):
            raise TransportError("invalid blob_status response", maybe_sent=False)
        for b in items:
            off = b.get("offset")
            present = b.get("present") is True
            if not present and (not isinstance(off, int) or isinstance(off, bool) or off < 0):
                raise TransportError("invalid blob_status response", maybe_sent=False)
            out[b["sha256"]] = None if present else off
        if isinstance(res.get("storage"), dict):
            storage = res["storage"]
    return out, storage


def plan_upload(ctx: Context, items: Iterable[Observation]) -> UploadPlan:
    """Ask the server which contents it lacks; refuse early if they cannot fit."""
    by_sha: dict[str, Observation] = {}
    for ob in items:
        assert ob.sha256 is not None and ob.size is not None
        by_sha.setdefault(ob.sha256, ob)
    if not by_sha:
        return UploadPlan({}, {}, set(), [])
    status, storage = _blob_status(ctx, sorted(by_sha))
    missing = {}
    for sha, off in status.items():
        if off is not None:
            missing[sha] = off if off <= (by_sha[sha].size or 0) else 0
    plan = UploadPlan(by_sha, missing, set(), [])
    available = storage.get("available_bytes")
    if isinstance(available, int) and plan.needed > available:
        reserve = storage.get("reserve_bytes")
        raise UsageError(
            f"Not enough space on the server: this needs {sizes.human_bytes(plan.needed)} but "
            f"the server has {sizes.human_bytes(available)} available"
            + (f" ({sizes.human_bytes(reserve)} is kept free)" if isinstance(reserve, int) else "")
            + "; nothing was uploaded",
            code="insufficient_space",
            hint="Free space on the server (offgitd info shows usage) or register fewer files",
            details={"needed_bytes": plan.needed, **storage},
        )
    budget = sizes.INLINE_BUDGET_BYTES
    for sha in sorted(missing, key=lambda x: (by_sha[x].size or 0, x)):
        ob = by_sha[sha]
        size = ob.size or 0
        if ob.data is not None and missing[sha] == 0 and size <= budget:
            plan.inline.add(sha)
            budget -= size
        else:
            plan.stream.append(sha)
    return plan


def _file_chunks(root: Root, ob: Observation, offset: int) -> Iterable[bytes]:
    assert ob.size is not None
    with root.open_regular(ob.path) as fd:
        os.lseek(fd, offset, os.SEEK_SET)
        left = ob.size - offset
        while left:
            chunk = os.read(fd, min(sizes.CHUNK_BYTES, left))
            if not chunk:
                raise LocalChangedError(
                    f"{ob.path} shrank while it was being uploaded; nothing was committed",
                    hint="Re-run the command",
                )
            left -= len(chunk)
            yield chunk


def run_upload(ctx: Context, plan: UploadPlan) -> None:
    """Stream the large/non-inlined contents of ``plan``; resumes after interruptions."""
    todo = {sha: plan.missing[sha] for sha in plan.stream}
    if not todo:
        return
    size_of = {sha: plan.obs[sha].size or 0 for sha in todo}
    retried_integrity: set[str] = set()
    last: OffgitError | None = None
    for _attempt in range(4):
        try:
            with Root(ctx.worktree.root) as root:

                def source(b: dict[str, Any], root: Root = root) -> Iterable[bytes]:
                    return _file_chunks(root, plan.obs[b["sha256"]], b["offset"])

                for batch in _batches(list(todo), size_of):
                    ctx.rpc.upload(
                        [{"sha256": x, "size": size_of[x], "offset": todo[x]} for x in batch],
                        source,
                    )
                    for x in batch:
                        del todo[x]
            return
        except RemoteError as exc:
            bad = exc.details.get("sha256")
            if exc.code == "integrity_error":
                if not isinstance(bad, str) or bad not in plan.obs or bad in retried_integrity:
                    path = (
                        plan.obs[bad].path if isinstance(bad, str) and bad in plan.obs else "a file"
                    )
                    raise LocalChangedError(
                        f"{path} changed while it was being uploaded; nothing was committed",
                        hint="Re-run the command",
                    ) from exc
                retried_integrity.add(bad)
            elif exc.code == "server_busy":
                time.sleep(2)
            elif exc.code not in ("upload_incomplete", "upload_offset_mismatch"):
                raise
            last = exc
        except TransportError as exc:
            last = exc
        status, _storage = _blob_status(ctx, list(todo))
        todo = {sha: off for sha, off in status.items() if off is not None}
        if not todo:
            return
    assert last is not None
    raise last


def _confirm_large(
    view: RemoteView,
    changes: list[tuple[str, int, int | None]],
    *,
    new_paths: int,
    yes: bool,
    confirm: Confirm | None,
) -> None:
    """Ask before a file, the project, or its file count crosses the "large" thresholds.

    ``changes`` holds ``(path, new size, previous registered size or None)``.
    """
    reasons = []
    large = sizes.LARGE_FILE_BYTES
    for path, new, old in changes:
        if new > large and (old is None or old <= large):
            reasons.append(f"{path} is {sizes.human_bytes(new)}")
    before = sum(e.size for e in view.registered.values())
    after = before + sum(new - (old or 0) for _p, new, old in changes)
    if before <= sizes.WARN_PROJECT_BYTES < after:
        reasons.append(
            f"the project grows to {sizes.human_bytes(after)} "
            f"(over {sizes.human_bytes(sizes.WARN_PROJECT_BYTES)})"
        )
    count = len(view.registered)
    if count <= sizes.WARN_PATHS < count + new_paths:
        reasons.append(f"the project grows to {count + new_paths} files (over {sizes.WARN_PATHS})")
    if not reasons:
        return
    keep = view.retention.get("keep_versions", 1)
    _require_confirm(
        confirm,
        yes,
        "This will take up a lot of space on the server: "
        + "; ".join(reasons)
        + f". Files over {sizes.human_bytes(large)} keep {keep} previous version(s) "
        "('offgit retention'). Continue?",
    )


def cmd_push(
    ctx: Context,
    *,
    dry_run: bool = False,
    prefer_local: list[str] | None = None,
    yes: bool = False,
    confirm: Confirm | None = None,
) -> Report:
    report = ctx.report("push")
    forced = {normalize_user_path(p) for p in (prefer_local or [])}
    lock = _NullLock() if dry_run else ctx.local.lock()
    with lock:
        for _attempt in range(MAX_CAS_ATTEMPTS):
            state, view = _prepare(ctx, mutate=not dry_run, report=report)
            statuses, obs = compute_statuses(ctx, state, view)
            if forced:
                _validate_resolution(statuses, forced)
            plan = make_plan(statuses, direction="push", prefer_local=forced)
            if plan.blocked:
                return _finish(report_blocked(report, plan, "push"), ctx)
            if dry_run:
                return _finish(_describe_plan(report, plan, view, "push", dry_run=True), ctx)
            if plan.forced:
                _require_confirm(
                    confirm,
                    yes,
                    "Replace the server copy of "
                    + ", ".join(f"{s.path} (remote {short(s.remote)})" for s in plan.forced)
                    + " with your local version? The old server content stays in history.",
                )
            state = _new_state(ctx, view, state)
            for s in plan.adopt:
                state.files[s.path] = FileBase(s.remote or "", True, view.revision)
            _handle_unregistered(state, plan, report)
            if not plan.uploads:
                ctx.local.save(state)
                return _finish(_describe_plan(report, plan, view, "push"), ctx)
            upload = plan_upload(ctx, (obs[s.path] for s in plan.uploads))
            _confirm_large(
                view, _upload_changes(view, obs, plan), new_paths=0, yes=yes, confirm=confirm
            )
            run_upload(ctx, upload)
            req = ctx.rpc.build(
                "push",
                project=_project(ctx),
                expected_server_epoch=view.server_epoch,
                expected_revision=view.revision,
                changes=[
                    _content(obs[s.path], upload.inline, s.remote, with_expected=True)
                    for s in plan.uploads
                ],
            )
            record = _pending_record(
                ctx,
                req,
                view.server_epoch,
                view.server_id,
                {s.path: s.local or "" for s in plan.uploads},
                [],
            )
            ctx.local.save(state)
            try:
                result, state = send_mutation(ctx, state, req, record)
            except RemoteError as exc:
                if exc.code in ("revision_conflict", "path_conflict") and not plan.forced:
                    report.warnings.append("Server changed during push; re-planning")
                    continue
                if exc.code in ("revision_conflict", "path_conflict"):
                    raise ConflictError(
                        "Server changed while resolving; nothing was pushed",
                        hint="Review 'offgit status' and resolve again",
                    ) from exc
                raise
            return _finish(_describe_plan(report, plan, view, "push", result=result), ctx)
    raise ConflictError(
        "Server kept changing during push; nothing was pushed",
        code="stale_revision",
        hint="Run 'offgit status' and retry",
    )


def cmd_pull(
    ctx: Context,
    *,
    dry_run: bool = False,
    prefer_remote: list[str] | None = None,
    yes: bool = False,
    confirm: Confirm | None = None,
    paths: list[str] | None = None,
    choose: Choose | None = None,
) -> Report:
    """Pull everything, only ``paths`` (files, directories, globs), or what ``choose`` returns."""
    if choose is not None:
        if paths:
            raise UsageError("Use either --select or PATH..., not both", code="usage_error")
        return _pull_chosen(ctx, choose, dry_run=dry_run, prefer_remote=prefer_remote)
    select: Select | None = None
    if paths:
        patterns = list(paths)

        def by_pattern(statuses: list[FileStatus]) -> set[str]:
            return resolve_patterns(patterns, [s.path for s in statuses])

        select = by_pattern
    return _pull_or_sync(
        ctx,
        "pull",
        dry_run=dry_run,
        prefer_remote=prefer_remote,
        yes=yes,
        confirm=confirm,
        select=select,
    )


# Picks the paths to pull out of a fresh plan; called again whenever offgit re-plans.
Select = Callable[[list[FileStatus]], set[str]]


class SelectionChanged(Exception):
    """A file the user selected is no longer what they were shown."""

    def __init__(self, paths: list[str]) -> None:
        super().__init__(", ".join(paths))
        self.paths = paths


def _pull_chosen(
    ctx: Context, choose: Choose, *, dry_run: bool, prefer_remote: list[str] | None
) -> Report:
    """Show, ask, then pull.  The worktree lock is not held while the user decides, so the
    choice is compared with a fresh plan afterwards and asked again if it no longer holds."""
    report = ctx.report("pull")
    forced = {normalize_user_path(p) for p in (prefer_remote or [])}
    notice: str | None = None
    while True:
        ctx.progress.status("Connecting…")
        # Pending work is only recovered (and reported) under the lock, below.
        state, view = _prepare(ctx, mutate=False, report=ctx.report("pull"))
        statuses, obs = compute_statuses(ctx, state, view)
        if forced:
            _validate_resolution(statuses, forced)
        listing = Listing.build(statuses, obs)
        if not listing.changes:
            return _finish(_nothing_to_pull(report, listing, view, notice), ctx)

        def problem(paths: set[str], listing: Listing = listing) -> str | None:
            conflicts = [c.path for c in listing.having("conflict") if c.path in paths - forced]
            unsafe = [c for c in listing.having("unsafe") if c.path in paths]
            if conflicts:
                return (
                    f"In conflict: {_some(conflicts)}. Leave out, or cancel and add "
                    "--prefer-remote FILE to take the server copy"
                )
            if unsafe:
                return f"Unsafe: {_some([f'{c.path} ({c.detail})' for c in unsafe])}. Leave out"
            if forced - paths:
                return f"--prefer-remote {_some(sorted(forced - paths))} must be selected too"
            return None

        ctx.progress.clear()
        picked = choose(Offer(listing, problem, sorted(forced), notice))
        if picked is None:
            raise UsageError("Cancelled; nothing changed", code="aborted")
        shown = {s.path: (s.kind, s.remote, s.local) for s in statuses}

        def recheck(
            fresh: list[FileStatus],
            picked: set[str] = picked,
            shown: dict[str, tuple[Kind, str | None, str | None]] = shown,
        ) -> set[str]:
            now = {s.path: (s.kind, s.remote, s.local) for s in fresh}
            changed = sorted(p for p in picked if now.get(p) != shown[p])
            if changed:
                raise SelectionChanged(changed)
            return picked

        try:
            return _pull_or_sync(
                ctx,
                "pull",
                dry_run=dry_run,
                prefer_remote=prefer_remote,
                yes=True,  # confirmed together with the selection
                select=recheck,
                report=report,
            )
        except SelectionChanged as exc:
            notice = f"Changed since the list was shown: {_some(exc.paths)}. Please choose again"


def _some(names: list[str], limit: int = 5) -> str:
    more = len(names) - limit
    return ", ".join(names[:limit]) + (f" and {more} more" if more > 0 else "")


def _nothing_to_pull(
    report: Report, listing: Listing, view: RemoteView, notice: str | None
) -> Report:
    if notice:
        report.warnings.append(notice)
    for c in listing.others:
        text, style = _KIND_TEXT[Kind(c.state)]
        report.add(c.path, text + (f": {c.detail}" if c.detail else ""), style, state=c.state)
    report.summary = f"Nothing to pull · revision {view.revision}"
    report.data.update(
        {
            "revision": view.revision,
            "downloaded": [],
            "fully_synchronized": not listing.others,
        }
    )
    return report


def cmd_sync(
    ctx: Context, *, dry_run: bool = False, yes: bool = False, confirm: Confirm | None = None
) -> Report:
    return _pull_or_sync(ctx, "sync", dry_run=dry_run, yes=yes, confirm=confirm)


def _upload_changes(
    view: RemoteView, obs: dict[str, Observation], plan: Plan
) -> list[tuple[str, int, int | None]]:
    out = []
    for s in plan.uploads:
        cur = view.registered.get(s.path)
        out.append((s.path, obs[s.path].size or 0, cur.size if cur else None))
    return out


def _pull_or_sync(
    ctx: Context,
    direction: str,
    *,
    dry_run: bool,
    prefer_remote: list[str] | None = None,
    yes: bool = False,
    confirm: Confirm | None = None,
    select: Select | None = None,
    report: Report | None = None,
) -> Report:
    report = report or ctx.report(direction)
    forced = {normalize_user_path(p) for p in (prefer_remote or [])}
    lock = _NullLock() if dry_run else ctx.local.lock()
    with lock:
        for _attempt in range(MAX_CAS_ATTEMPTS):
            ctx.progress.status("Connecting…")
            state, view = _prepare(ctx, mutate=not dry_run, report=report)
            ctx.progress.status("Checking local files…")
            statuses, obs = compute_statuses(ctx, state, view)
            chosen = {s.path for s in statuses} if select is None else select(statuses)
            if forced:
                _validate_resolution(statuses, forced)
                if forced - chosen:
                    raise UsageError(
                        f"--prefer-remote {', '.join(sorted(forced - chosen))} is not part of "
                        "the selection",
                        code="not_selected",
                    )
            # Unselected files take no part in the plan: they cannot block it, and neither
            # they nor their recorded base are touched.
            rest = [s for s in statuses if s.path not in chosen]
            statuses = [s for s in statuses if s.path in chosen]
            plan = make_plan(statuses, direction=direction, prefer_remote=forced)
            if plan.blocked:
                return _finish(report_blocked(report, plan, direction), ctx)
            if dry_run:
                return _finish(
                    _describe_plan(report, plan, view, direction, dry_run=True, rest=rest), ctx
                )
            if plan.forced:
                _require_confirm(
                    confirm,
                    yes,
                    "Replace your local "
                    + ", ".join(f"{s.path} (local {short(s.local)})" for s in plan.forced)
                    + " with the server version? Exact local bytes are saved in the Git-private "
                    "recovery folder first.",
                )
            try:
                contents = fetch_contents(ctx, view, plan.downloads)
            except RemoteError as exc:
                # blob_pruned: a newer version replaced a large file while we were asking for it
                if exc.code in ("revision_changed", "blob_pruned"):
                    report.warnings.append("Server changed during " + direction + "; re-planning")
                    continue
                raise
            state = _new_state(ctx, view, state)
            for s in plan.adopt:
                state.files[s.path] = FileBase(s.remote or "", True, view.revision)
            _handle_unregistered(state, plan, report)
            result = None
            if plan.uploads:
                upload = plan_upload(ctx, (obs[s.path] for s in plan.uploads))
                _confirm_large(
                    view, _upload_changes(view, obs, plan), new_paths=0, yes=yes, confirm=confirm
                )
                ctx.progress.status("Uploading…")
                run_upload(ctx, upload)
                req = ctx.rpc.build(
                    "push",
                    project=_project(ctx),
                    expected_server_epoch=view.server_epoch,
                    expected_revision=view.revision,
                    changes=[
                        _content(obs[s.path], upload.inline, s.remote, with_expected=True)
                        for s in plan.uploads
                    ],
                )
                record = _pending_record(
                    ctx, req, view.server_epoch, view.server_id,
                    {s.path: s.local or "" for s in plan.uploads}, [],
                )  # fmt: skip
                ctx.local.save(state)
                try:
                    result, state = send_mutation(ctx, state, req, record)
                except RemoteError as exc:
                    if exc.code in ("revision_conflict", "path_conflict"):
                        report.warnings.append("Server changed during sync; re-planning")
                        continue
                    raise
            ctx.local.save(state)
            ctx.progress.status("Writing files…")
            try:
                apply_downloads(
                    ctx,
                    state,
                    plan.downloads,
                    contents,
                    view.revision,
                    keep_paths=forced,
                    operation=direction,
                )
                discard_staged(contents)
            except (PartialError, LocalChangedError, UnsafeLocalFile) as exc:
                if result is not None:
                    raise PartialError(
                        f"Uploaded to revision {result['revision']}, but local downloads failed: "
                        f"{exc.message}",
                        code="partial_sync",
                        hint=exc.hint or "Run 'offgit status'",
                    ) from exc
                raise
            return _finish(
                _describe_plan(report, plan, view, direction, result=result, rest=rest), ctx
            )
    raise ConflictError(
        f"Server kept changing during {direction}; nothing was written",
        code="stale_revision",
        hint="Retry",
    )


class _NullLock:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> None:
        return None


def _describe_plan(
    report: Report,
    plan: Plan,
    view: RemoteView,
    direction: str,
    *,
    dry_run: bool = False,
    result: dict[str, Any] | None = None,
    rest: list[FileStatus] | None = None,
) -> Report:
    """``rest`` holds the files outside an explicit selection (``pull PATH`` / ``--select``)."""
    would = "would " if dry_run else ""
    up_ok = set()
    if result is not None:
        up_ok = set(result.get("changed", []))
    for s in plan.statuses:
        if s in plan.uploads:
            verb = "upload" if dry_run else "updated"
            msg = f"{would}{verb}" + (" (prefer local)" if s in plan.forced else "")
            if not dry_run and s.path not in up_ok and result is not None:
                msg = "unchanged"
            report.add(s.path, msg, "info" if dry_run else "ok", state=s.kind.value)
        elif s in plan.downloads:
            verb = "restore" if s.kind is Kind.MISSING else "download"
            done = "restored" if s.kind is Kind.MISSING else "downloaded"
            msg = f"{would}{verb}" if dry_run else done
            if s in plan.forced:
                msg += " (prefer remote; local copy saved)"
            report.add(s.path, msg, "info" if dry_run else "ok", state=s.kind.value)
        elif s in plan.skipped:
            if s.kind is Kind.MISSING:
                report.add(
                    s.path,
                    "missing locally (not a deletion; run offgit pull)",
                    "warn",
                    state=s.kind.value,
                )
            elif s.kind is Kind.REMOTE_AHEAD:
                report.add(
                    s.path, "skipped: remote ahead (run offgit pull)", "warn", state=s.kind.value
                )
            else:
                report.add(
                    s.path, "skipped: local ahead (run offgit push)", "warn", state=s.kind.value
                )
        elif s.kind is Kind.IN_SYNC:
            report.add(s.path, "unchanged", "same", state=s.kind.value)
        elif dry_run and s in plan.unregistered:
            report.add(s.path, _KIND_TEXT[s.kind][0], "warn", state=s.kind.value)
    n_up = len(plan.uploads)
    n_down = len(plan.downloads)
    rest = rest or []
    left_out = [
        s.path
        for s in rest
        if s.kind in (Kind.MISSING, Kind.REMOTE_AHEAD, Kind.CONFLICT, Kind.UNSAFE)
    ]
    incomplete = bool(
        plan.skipped or plan.unregistered or any(s.kind is not Kind.IN_SYNC for s in rest)
    )
    report.data.update(
        {
            "dry_run": dry_run,
            "revision_before": view.revision,
            "uploaded": [s.path for s in plan.uploads] if not dry_run else [],
            "downloaded": [s.path for s in plan.downloads] if not dry_run else [],
            "planned_uploads": [s.path for s in plan.uploads],
            "planned_downloads": [s.path for s in plan.downloads],
            "skipped": [s.path for s in plan.skipped],
            "unchanged": [s.path for s in plan.statuses if s.kind is Kind.IN_SYNC],
            "left_out": left_out,
            "fully_synchronized": not incomplete,
        }
    )
    rev_after = result["revision"] if result else view.revision
    report.data["revision"] = rev_after
    parts = []
    if dry_run:
        parts.append(f"Dry run: {n_up} to upload, {n_down} to download")
        report.summary_style = "info"
    else:
        if direction in ("push", "sync"):
            pushed = len(up_ok) if result is not None else 0
            parts.append(f"Pushed {pushed} file{'s' if pushed != 1 else ''}")
        if direction in ("pull", "sync"):
            parts.append(f"Pulled {n_down} file{'s' if n_down != 1 else ''}")
        if result is not None and result["revision"] != view.revision:
            parts.append(f"revision {view.revision} → {result['revision']}")
        else:
            parts.append(f"revision {rev_after}")
    if plan.skipped:
        parts.append(f"{len(plan.skipped)} skipped")
    if left_out:
        parts.append(f"{len(left_out)} left out")
        report.notes.append(
            f"{len(left_out)} file{'s' if len(left_out) != 1 else ''} outside the selection "
            "left as they were (offgit diff --stat lists them)"
        )
    report.summary = " · ".join(parts)
    if not dry_run:
        if incomplete:
            report.summary_style = "warn"
            if plan.skipped or plan.unregistered:
                report.notes.append("Not fully synchronized: see skipped files above")
        else:
            report.summary_style = "ok"
    if not dry_run and direction in ("push", "sync") and result is not None:
        report.notes.append("Committed on the server; cloud backup runs separately on the server")
    return report


def cmd_status(ctx: Context) -> Report:
    report = ctx.report("status")
    state = ctx.local.load()
    report.data["local_state"] = state is not None
    try:
        view = fetch_view(ctx)
    except OffgitError as exc:
        report.data["server"] = {"reachable": False}
        if state is not None:
            for p, fb in sorted(state.files.items()):
                report.add(p, f"unknown (server unreachable; base {short(fb.base_sha256)})", "warn")
        report.error = exc
        report.exit_code = exc.exit_code
        return _finish(report, ctx)
    server_info = {
        "reachable": True,
        "id": view.server_id,
        "epoch": view.server_epoch,
        "revision": view.revision,
        "backup": view.backup,
    }
    report.data["server"] = server_info
    if not view.exists:
        report.summary = "Project is not registered on the server (offgit init -f FILE...)"
        report.summary_style = "warn"
        return _finish(report, ctx)
    epoch_ok = True
    try:
        check_epoch(ctx, state, view)
    except RecoveryRequired as exc:
        epoch_ok = False
        report.warnings.append(exc.message + "; run 'offgit rebaseline'")
    if ctx.local.load_pending() is not None:
        report.warnings.append("An interrupted operation is pending; the next push/pull settles it")
    if ctx.local.open_journals():
        report.warnings.append("An interrupted pull journal exists; the next push/pull recovers it")
    statuses, _ = compute_statuses(ctx, state if epoch_ok else None, view)
    counts: dict[str, int] = {}
    for s in statuses:
        text, style = _KIND_TEXT[s.kind]
        if s.kind is Kind.UNSAFE:
            text = f"unsafe: {s.detail}"
        elif s.kind is Kind.IN_SYNC and s.base != s.remote:
            text = "in sync (base will be recorded on next push/pull)"
        elif s.kind is Kind.CONFLICT and s.base is None:
            text = "conflict: differs from server and no common base"
        report.add(s.path, text, style, **{k: v for k, v in s.to_dict().items() if k != "path"})
        counts[s.kind.value] = counts.get(s.kind.value, 0) + 1
    report.data["counts"] = counts
    report.data["revision"] = view.revision
    report.data["last_seen_revision"] = state.last_seen_revision if state else None
    clean = all(s.kind is Kind.IN_SYNC for s in statuses) and epoch_ok
    report.data["fully_synchronized"] = clean
    backup = view.backup
    if backup.get("configured"):
        age = backup.get("last_success_age_seconds")
        report.notes.append(
            "Server backup: "
            + (
                f"last success {age // 3600}h{(age % 3600) // 60:02d}m ago"
                if isinstance(age, int)
                else "no success yet"
            )
            + (f", last attempt {backup.get('last_result')}" if backup.get("last_result") else "")
            + (
                f", {skipped} large file(s) not in the cloud backup (retried each run)"
                if isinstance(skipped := backup.get("skipped_large_files"), int) and skipped
                else ""
            )
        )
    summary = ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in sorted(counts.items()))
    report.summary = f"revision {view.revision} · " + (summary or "no registered files")
    report.summary_style = "ok" if clean else "warn"
    return _finish(report, ctx)


def cmd_list(ctx: Context) -> Report:
    report = ctx.report("list")
    view = fetch_view(ctx)
    require_project(ctx, view)
    rows = []
    for p, e in sorted(view.registered.items()):
        rows.append([p, str(e.size), short(e.sha256), str(e.changed_revision)])
        report.data.setdefault("registered", []).append(
            {"path": p, "size": e.size, "sha256": e.sha256, "changed_revision": e.changed_revision}
        )
    report.table = {"columns": ["path", "bytes", "sha256", "changed in"], "rows": rows}
    report.data["revision"] = view.revision
    report.summary = (
        f"{len(rows)} registered file{'s' if len(rows) != 1 else ''} · revision {view.revision}"
    )
    report.summary_style = "info"
    return _finish(report, ctx)


def cmd_add(
    ctx: Context,
    files: list[str],
    dirs: list[str] | None = None,
    *,
    yes: bool = False,
    confirm: Confirm | None = None,
) -> Report:
    report = ctx.report("add")
    if not files and not dirs:
        raise UsageError(
            "add needs at least one file or directory: offgit add FILE... | -r DIR...",
            code="no_files",
        )
    explicit = [normalize_user_path(f) for f in files]
    seen = set(explicit)
    expanded: list[str] = []
    for p in _expand_dirs(ctx, dirs or [], report):
        if p not in seen:
            seen.add(p)
            expanded.append(p)
    check_collisions(explicit + expanded)
    with ctx.local.lock():
        for _attempt in range(MAX_CAS_ATTEMPTS):
            state, view = _prepare(ctx, mutate=True, report=report)
            already = [p for p in explicit if p in view.registered]
            if already:
                raise UsageError(
                    f"Already registered: {', '.join(already)}; add never overwrites registrations",
                    code="already_registered",
                    hint="Use 'offgit push' to upload changes",
                )
            # A directory may hold files registered earlier: those are skipped, not refused,
            # so re-running 'add -r DIR' picks up only the new files.
            skipped = [p for p in expanded if p in view.registered]
            paths = explicit + [p for p in expanded if p not in view.registered]
            report.data["already_registered"] = skipped
            if not paths:
                report.summary = (
                    f"Nothing to add · {len(skipped)} file{'s' if len(skipped) != 1 else ''} "
                    f"already registered · revision {view.revision}"
                )
                report.data["revision"] = view.revision
                return _finish(report, ctx)
            check_collisions(list(view.registered) + paths)
            if len(view.registered) + len(paths) > view.limits["max_paths"]:
                raise UsageError(
                    f"The project would have {len(view.registered) + len(paths)} files; the "
                    f"server allows at most {view.limits['max_paths']}",
                    code="limit_exceeded",
                )
            obs = observe(ctx, paths)
            _require_local_files(obs, paths)
            upload = plan_upload(ctx, (obs[p] for p in paths))
            _confirm_large(
                view,
                [(p, obs[p].size or 0, None) for p in paths],
                new_paths=len(paths),
                yes=yes,
                confirm=confirm,
            )
            run_upload(ctx, upload)
            state = _new_state(ctx, view, state)
            req = ctx.rpc.build(
                "add",
                project=_project(ctx),
                expected_server_epoch=view.server_epoch,
                expected_revision=view.revision,
                files=[_content(obs[p], upload.inline) for p in paths],
            )
            record = _pending_record(
                ctx,
                req,
                view.server_epoch,
                view.server_id,
                {p: obs[p].sha256 or "" for p in paths},
                [],
            )
            try:
                result, state = send_mutation(ctx, state, req, record)
            except RemoteError as exc:
                if exc.code == "revision_conflict":
                    continue
                raise
            for p in paths:
                report.add(p, "registered", "ok", sha256=obs[p].sha256, size=obs[p].size)
            report.summary = f"Added {len(paths)} file{'s' if len(paths) != 1 else ''}"
            if skipped:
                report.summary += f" ({len(skipped)} already registered)"
            report.summary += f" · revision {view.revision} → {result['revision']}"
            report.data["revision"] = result["revision"]
            return _finish(report, ctx)
    raise ConflictError("Server kept changing; nothing was added", code="stale_revision")


def cmd_remove(ctx: Context, files: list[str], *, yes: bool, confirm: Confirm | None) -> Report:
    report = ctx.report("remove")
    if not files:
        raise UsageError("remove needs at least one file", code="no_files")
    paths = [normalize_user_path(f) for f in files]
    with ctx.local.lock():
        for _attempt in range(MAX_CAS_ATTEMPTS):
            state, view = _prepare(ctx, mutate=True, report=report)
            ack = [p for p in paths if p not in view.registered and state and p in state.files]
            unknown = [p for p in paths if p not in view.registered and p not in ack]
            if unknown:
                raise UsageError(f"Not registered: {', '.join(unknown)}", code="not_registered")
            to_remove = [p for p in paths if p in view.registered]
            _require_confirm(
                confirm,
                yes,
                f"Unregister {', '.join(paths)} on the server for ALL devices? Local files on every "
                "device are kept and history is retained; other devices will stop syncing them.",
            )
            state = _new_state(ctx, view, state)
            for p in ack:
                state.files.pop(p, None)
                report.add(p, "acknowledged server removal (local file kept)", "ok")
            if not to_remove:
                ctx.local.save(state)
                report.summary = "No server change"
                return _finish(report, ctx)
            req = ctx.rpc.build(
                "remove",
                project=_project(ctx),
                expected_server_epoch=view.server_epoch,
                expected_revision=view.revision,
                paths=to_remove,
            )
            record = _pending_record(ctx, req, view.server_epoch, view.server_id, {}, to_remove)
            ctx.local.save(state)
            try:
                result, state = send_mutation(ctx, state, req, record)
            except RemoteError as exc:
                if exc.code == "revision_conflict":
                    continue
                raise
            for p in to_remove:
                report.add(p, "unregistered (local file kept, history retained)", "ok")
            report.summary = f"Removed {len(to_remove)} registration{'s' if len(to_remove) != 1 else ''} · revision {view.revision} → {result['revision']}"
            report.data["revision"] = result["revision"]
            return _finish(report, ctx)
    raise ConflictError("Server kept changing; nothing was removed", code="stale_revision")


def cmd_diff_stat(ctx: Context, files: list[str]) -> Report:
    """List what a pull would bring, from the manifest alone (no content is requested)."""
    report = ctx.report("diff")
    state, view = _prepare(ctx, mutate=False, report=report)
    statuses, obs = compute_statuses(ctx, state, view)
    if files:
        chosen = resolve_patterns(files, [s.path for s in statuses])
        statuses = [s for s in statuses if s.path in chosen]
    listing = Listing.build(statuses, obs)
    for number, c in enumerate(listing.changes, 1):
        report.add(
            c.path,
            c.state,
            "error" if c.state == "conflict" else "warn",
            number=number,
            **{k: v for k, v in c.to_dict().items() if k != "path"},
        )
    totals = listing.totals()
    for state_name in ("local_ahead", "unsafe"):
        report.data[state_name] = [c.to_dict() for c in listing.having(state_name)]
    report.data["unregistered"] = [
        c.to_dict() for c in listing.others if c.state.startswith("unregistered")
    ]
    report.data["totals"] = totals
    report.data["revision"] = view.revision
    report.listing = listing
    report.summary = listing_summary(listing)
    report.summary_style = "warn" if listing.changes or listing.having("unsafe") else "ok"
    return _finish(report, ctx)


def cmd_diff(ctx: Context, files: list[str]) -> Report:
    report = ctx.report("diff")
    state = ctx.local.load()
    view = fetch_view(ctx)
    require_project(ctx, view)
    if files:
        paths = [normalize_user_path(f) for f in files]
        missing = [p for p in paths if p not in view.registered]
        if missing:
            raise UsageError(f"Not registered: {', '.join(missing)}", code="not_registered")
    else:
        paths = sorted(view.registered)
    obs = observe(ctx, paths)
    differing = [
        p for p in paths
        if obs[p].unsafe is None and (not obs[p].exists or obs[p].sha256 != view.registered[p].sha256)
    ]  # fmt: skip
    for p in paths:
        if obs[p].unsafe:
            report.add(p, f"unsafe: {obs[p].unsafe}", "error")
    too_large = {
        p for p in differing
        if view.registered[p].size > sizes.INLINE_FILE_BYTES
        or (obs[p].exists and obs[p].data is None)
    }  # fmt: skip
    statuses = [
        FileStatus(
            p, Kind.REMOTE_AHEAD, None, obs[p].sha256, view.registered[p].sha256, obs[p].exists
        )
        for p in differing
        if p not in too_large
    ]
    contents = fetch_for_diff(ctx, view, statuses)
    try:
        remote_bytes = {
            p: c.read_bytes() if isinstance(c, Path) else c for p, c in contents.items()
        }
    finally:
        discard_staged(contents)
    chunks: list[str] = []
    for p in paths:
        if p not in differing:
            if obs[p].unsafe is None:
                report.add(p, "identical", "same")
            continue
        if p in too_large:
            local_size = sizes.human_bytes(obs[p].size or 0) if obs[p].exists else "missing"
            report.add(
                p,
                f"differs (too large to diff: server "
                f"{sizes.human_bytes(view.registered[p].size)}, local {local_size})",
                "warn",
            )
            continue
        remote_b = remote_bytes[p]
        local_b = obs[p].data if obs[p].exists else None
        label_r = f"server:{p} (revision {view.revision}, {short(view.registered[p].sha256)})"
        label_l = f"local:{p}" + ("" if local_b is not None else " (missing)")
        try:
            r_text = remote_b.decode("utf-8")
            l_text = (local_b or b"").decode("utf-8")
        except UnicodeDecodeError:
            report.add(
                p,
                f"binary or non-UTF-8 content differs (server {len(remote_b)} bytes, "
                f"local {len(local_b) if local_b is not None else 'missing'})",
                "warn",
            )
            continue
        diff = difflib.unified_diff(
            r_text.splitlines(keepends=True),
            l_text.splitlines(keepends=True),
            fromfile=label_r,
            tofile=label_l,
        )
        text = "".join(
            d if d.endswith("\n") else d + "\n\\ No newline at end of file\n" for d in diff
        )
        if not text:
            text = f"--- {label_r}\n+++ {label_l}\n(only line-ending or trailing-newline differences)\n"
        chunks.append(text)
        report.add(p, "differs", "warn")
    report.text = "".join(chunks) if chunks else None
    report.data["direction"] = "server -> local ('-' lines are on the server, '+' lines are local)"
    report.data["revision"] = view.revision
    report.summary = (
        f"{len(differing)} differing file{'s' if len(differing) != 1 else ''} (server → local)"
    )
    report.summary_style = "info"
    del state
    return _finish(report, ctx)


def cmd_history(ctx: Context, file: str | None, limit: int) -> Report:
    report = ctx.report("history")
    path = normalize_user_path(file) if file else None
    if not 1 <= limit <= 1000:
        raise UsageError("--limit must be between 1 and 1000")
    res = ctx.rpc.call("history", project=_project(ctx), path=path, limit=limit)
    rows = []
    for r in res.get("revisions", []):
        changes = ", ".join(
            f"{c['path']}{'' if c['registered'] else ' (unregistered)'} {short(c['sha256'], 8)}"
            + (" (pruned)" if c.get("pruned") else "")
            for c in r.get("changes", [])
        )
        rows.append(
            [
                str(r["revision"]),
                r["timestamp_utc"][:19].replace("T", " "),
                r.get("device") or "-",
                r["operation"],
                changes,
            ]
        )
    report.table = {
        "columns": ["rev", "time (UTC)", "device", "operation", "changes"],
        "rows": rows,
    }
    report.data["revisions"] = res.get("revisions", [])
    report.data["revision"] = res.get("revision")
    report.summary = (
        f"{len(rows)} revision{'s' if len(rows) != 1 else ''} shown · head {res.get('revision')}"
    )
    report.summary_style = "info"
    return _finish(report, ctx)


def cmd_restore(
    ctx: Context, file: str, revision: int, *, yes: bool, confirm: Confirm | None
) -> Report:
    report = ctx.report("restore")
    path = normalize_user_path(file)
    with ctx.local.lock():
        for _attempt in range(MAX_CAS_ATTEMPTS):
            state, view = _prepare(ctx, mutate=True, report=report)
            cur = view.registered.get(path)
            if cur is None:
                raise UsageError(
                    f"{path} is not currently registered",
                    code="not_registered",
                    hint="Re-register it with 'offgit add' before restoring old content",
                )
            old = ctx.rpc.call("get_file", project=_project(ctx), revision=revision, path=path)
            entry = old.get("entry") or {}
            if not entry.get("registered"):
                raise UsageError(
                    f"{path} was not registered at revision {revision}", code="not_found"
                )
            if entry.get("sha256") == cur.sha256:
                report.add(path, f"already identical to revision {revision}", "same")
                report.summary = "No change"
                return _finish(report, ctx)
            if entry.get("pruned"):
                raise UsageError(
                    f"{path} at revision {revision} was dropped by the large-file retention policy",
                    code="blob_pruned",
                    hint="'offgit retention' shows how many old versions of large files are kept",
                )
            _require_confirm(
                confirm,
                yes,
                f"Publish {path} from revision {revision} ({short(entry.get('sha256'))}) as a NEW "
                f"server revision, replacing current {short(cur.sha256)}? Local files are untouched.",
            )
            req = ctx.rpc.build(
                "restore",
                project=_project(ctx),
                expected_server_epoch=view.server_epoch,
                expected_revision=view.revision,
                path=path,
                revision=revision,
            )
            record = _pending_record(ctx, req, view.server_epoch, view.server_id, {}, [])
            try:
                result, state = send_mutation(ctx, state, req, record)
            except RemoteError as exc:
                if exc.code == "revision_conflict":
                    continue
                raise
            report.add(path, f"restored from revision {revision}", "ok")
            report.summary = f"Server revision {view.revision} → {result['revision']}"
            report.notes.append(
                "Local files were not changed. Run 'offgit pull' to fetch it (local edits are never "
                "overwritten; differences show as conflicts)."
            )
            report.data["revision"] = result["revision"]
            return _finish(report, ctx)
    raise ConflictError("Server kept changing; nothing was restored", code="stale_revision")


def cmd_retention(
    ctx: Context, keep: int | None, *, yes: bool = False, confirm: Confirm | None = None
) -> Report:
    """Show or set how many previous versions of large files the server keeps."""
    report = ctx.report("retention")
    if keep is not None and not 0 <= keep <= 1000:
        raise UsageError("the number of kept versions must be between 0 and 1000")
    view = fetch_view(ctx)
    require_project(ctx, view)
    current = view.retention.get("keep_versions")
    large = sizes.human_bytes(view.retention.get("large_file_bytes", sizes.LARGE_FILE_BYTES))
    if keep is not None and keep != current:
        if isinstance(current, int) and keep < current:
            _require_confirm(
                confirm,
                yes,
                f"Keep only {keep} previous version(s) of files over {large}? Older versions are "
                "deleted from the server now and cannot be restored.",
            )
        res = ctx.rpc.call("retention", project=_project(ctx), keep_versions=keep)
        current = res.get("keep_versions")
        if res.get("pruned"):
            report.notes.append(f"Dropped {res['pruned']} old version(s) from the server")
        report.summary = f"Files over {large} now keep {current} previous version(s)"
        report.summary_style = "ok"
    else:
        report.summary = f"Files over {large} keep {current} previous version(s)"
        report.summary_style = "info"
    report.data["keep_versions"] = current
    report.data["large_file_bytes"] = view.retention.get("large_file_bytes")
    return _finish(report, ctx)


def cmd_rebaseline(ctx: Context, *, yes: bool, confirm: Confirm | None) -> Report:
    report = ctx.report("rebaseline")
    with ctx.local.lock():
        state = ctx.local.load()
        view = fetch_view(ctx)
        require_project(ctx, view)
        statuses, obs = compute_statuses(ctx, None, view)
        _require_confirm(
            confirm,
            yes,
            "Rebuild this worktree's sync bases against the current server state? Local files are "
            "not modified; files that differ become conflicts. Nothing is pushed.",
        )
        new = State(
            project_id=ctx.identity.project_id,
            canonical_remote=ctx.identity.canonical,
            remote_name=ctx.remote_name,
            server_id=view.server_id,
            server_epoch=view.server_epoch,
            last_seen_revision=view.revision,
        )
        for s in statuses:
            if s.kind is Kind.IN_SYNC:
                new.files[s.path] = FileBase(s.remote or "", True, view.revision)
                report.add(s.path, "base verified (identical)", "ok")
            elif s.kind is Kind.MISSING:
                report.add(s.path, "missing locally; 'offgit pull' will restore it", "warn")
            elif s.kind is Kind.UNSAFE:
                report.add(s.path, f"unsafe: {s.detail}", "error")
            else:
                report.add(s.path, "differs from server; resolve explicitly (offgit diff)", "warn")
        pending = ctx.local.load_pending()
        if pending is not None:
            ctx.local.clear_pending()
            report.warnings.append(
                f"Discarded an unsettled {pending.get('operation')} from the previous server epoch"
            )
        for op_dir, journal in ctx.local.open_journals():
            journal["status"] = "abandoned_after_rebaseline"
            ctx.local.write_journal(op_dir, journal)
            report.warnings.append(f"Kept recovery copies from an interrupted pull in {op_dir}")
        ctx.local.save(new)
        del state, obs
    report.summary = (
        f"Rebaselined against server epoch {view.server_epoch[:8]} · revision {view.revision}"
    )
    return _finish(report, ctx)


def cmd_projects(cfg: Config, transport: Transport | None = None) -> Report:
    rpc, _label = make_rpc(cfg, transport)
    report = Report(command="projects", server=f"{cfg.require_server().host}")
    res = rpc.call("projects")
    rows = [
        [
            p["canonical_remote"],
            str(p["revision"]),
            str(p["files"]),
            str(p["bytes"]),
            p["updated_at"],
        ]
        for p in res.get("projects", [])
    ]
    report.table = {
        "columns": ["repository", "revision", "files", "bytes", "updated (UTC)"],
        "rows": rows,
    }
    report.data["projects"] = res.get("projects", [])
    report.summary = f"{len(rows)} project{'s' if len(rows) != 1 else ''}"
    report.summary_style = "info"
    return report


def cmd_doctor(
    cfg: Config, *, cwd: str | None = None, transport: Transport | None = None
) -> Report:
    report = Report(command="doctor")
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str, level: str | None = None) -> None:
        checks.append({"check": name, "ok": ok, "detail": detail})
        report.add(name, detail, level or ("ok" if ok else "error"))

    git = shutil.which("git")
    check("git", bool(git), git or "not found on PATH")
    try:
        from offgit.transport import ssh_executable

        ssh = ssh_executable()
        check("ssh", True, ssh)
    except OffgitError as exc:
        check("ssh", False, exc.message)
    check(
        "config",
        cfg.server is not None,
        str(cfg.path) if cfg.server else "not configured (offgit configure)",
    )
    failure: OffgitError | None = None
    if cfg.server is not None:
        try:
            rpc, _label = make_rpc(cfg, transport)
            t0 = time.monotonic()
            hello = rpc.call("hello")
            latency = (time.monotonic() - t0) * 1000
            server = rpc.last_server or {}
            check(
                "server",
                True,
                f"{cfg.server.host}: offgit {hello.get('server_version')} protocol {hello.get('protocol_versions')} ({latency:.0f} ms)",
            )
            check(
                "server identity",
                True,
                f"id {server.get('id')} epoch {server.get('epoch')}",
                "info",
            )
            backup = hello.get("backup") or {}
            if backup.get("configured"):
                age = backup.get("last_success_age_seconds")
                ok = backup.get("last_result") == "ok" and isinstance(age, int) and age < 3 * 3600
                check(
                    "backup",
                    ok,
                    f"last result {backup.get('last_result')}, last success "
                    + (f"{age}s ago" if isinstance(age, int) else "never"),
                    None if ok else "warn",
                )
                skipped = backup.get("skipped_large_files")
                if isinstance(skipped, int) and skipped:
                    check(
                        "cloud backup coverage",
                        False,
                        f"{skipped} large file(s) refused by the backup target; retried every run",
                        "warn",
                    )
            else:
                check("backup", False, "no backup health recorded on server", "warn")
            report.data["limits"] = hello.get("limits")
            storage = hello.get("storage")
            if isinstance(storage, dict) and isinstance(storage.get("available_bytes"), int):
                check(
                    "server space",
                    True,
                    f"{sizes.human_bytes(storage['available_bytes'])} available for uploads",
                    "info",
                )
        except OffgitError as exc:
            check("server", False, exc.message)
            failure = exc
    try:
        wt = gitrepo.find_worktree(cwd)
        local = LocalStore(wt.git_dir)
        state = local.load()
        remote_name = (state.remote_name if state else None) or cfg.default_remote
        try:
            url = gitrepo.remote_url(wt.root, remote_name)
            ident = identity_from_url(url, cfg.host_aliases)
            check(
                "repository",
                True,
                f"{ident.canonical} via {remote_name} ({redact_url(url)})",
                "info",
            )
        except OffgitError as exc:
            check("repository", False, exc.message, "warn")
        if local.load_pending():
            check("pending", False, "interrupted operation pending", "warn")
    except OffgitError:
        pass
    report.data["checks"] = checks
    if failure is not None:
        report.exit_code = failure.exit_code if failure.exit_code != 1 else EXIT_CONNECTIVITY
        report.summary = "Server check failed"
        report.summary_style = "error"
    elif cfg.server is None:
        report.exit_code = EXIT_USAGE
        report.summary = "offgit is not configured"
        report.summary_style = "error"
    else:
        report.summary = "All essential checks passed"
    return report


__all__ = [
    "EXIT_PARTIAL",
    "Context",
    "cmd_add",
    "cmd_diff",
    "cmd_doctor",
    "cmd_history",
    "cmd_init",
    "cmd_list",
    "cmd_projects",
    "cmd_pull",
    "cmd_push",
    "cmd_rebaseline",
    "cmd_remove",
    "cmd_restore",
    "cmd_retention",
    "cmd_status",
    "cmd_sync",
    "open_context",
]
