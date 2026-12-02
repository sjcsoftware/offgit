"""Client operations: init, push, pull, sync, status, add, remove, diff, history,
restore, rebaseline, list, projects, doctor.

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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from offgit import gitrepo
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
from offgit.output import Report
from offgit.paths import (
    Root,
    check_collisions,
    make_temp_name,
    normalize_user_path,
    validate_rel_path,
)
from offgit.protocol import (
    DEFAULT_LIMITS,
    HARD_LIMITS,
    decode_b64,
    encode_b64,
    validate_manifest_entries,
)
from offgit.reconcile import FileStatus, Kind, Observation, Plan, Remote, classify, make_plan
from offgit.transport import RemoteError, RpcClient, SSHTransport, Transport, TransportError

MAX_CAS_ATTEMPTS = 3
Confirm = Callable[[str], bool]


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

    def report(self, command: str) -> Report:
        return Report(command=command, repository=self.identity.canonical, server=self.server_label)


def make_rpc(cfg: Config, transport: Transport | None = None) -> tuple[RpcClient, str]:
    server = cfg.require_server()
    transport = transport or SSHTransport(server)
    return (
        RpcClient(transport, device=cfg.device_name, timeout=float(server.operation_timeout)),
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
    ctx: Context, paths: Iterable[str], *, max_bytes: int, git_checks: bool = True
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
    obs = observe(ctx, paths, max_bytes=view.limits["max_file_bytes"])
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
                lf = root.inspect(path, max_bytes=HARD_LIMITS["max_file_bytes"])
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


def fetch_contents(ctx: Context, view: RemoteView, statuses: list[FileStatus]) -> dict[str, bytes]:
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
    out: dict[str, bytes] = {}
    want = {s.path: s for s in statuses}
    for item in res.get("contents", []):
        path = item.get("path")
        if path not in want or path in out:
            raise TransportError("server returned unexpected content", maybe_sent=False)
        data = decode_b64(item.get("data_b64", ""), max_bytes=view.limits["max_file_bytes"])
        expected = want[path].remote
        if (
            len(data) != item.get("size")
            or sha256_hex(data) != expected
            or item.get("sha256") != expected
        ):
            raise OffgitError(
                f"{path}: downloaded content failed verification; nothing was written",
                code="integrity_error",
            )
        out[path] = data
    if set(out) != set(want):
        raise TransportError("server omitted requested content", maybe_sent=False)
    return out


def apply_downloads(
    ctx: Context,
    state: State,
    downloads: list[FileStatus],
    contents: dict[str, bytes],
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
    recheck = observe(ctx, paths, max_bytes=HARD_LIMITS["max_file_bytes"])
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
        if ob.exists and ob.data is not None:
            backup = f"files/{len(entries):04d}"
            bpath = op_dir / backup
            bpath.parent.mkdir(mode=0o700, exist_ok=True)
            atomic_write_private_bytes(bpath, ob.data)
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
    try:
        with Root(ctx.worktree.root) as root:
            for e in entries:
                e["temp_name"] = make_temp_name(e["path"].split("/")[-1])
                ctx.local.write_journal(op_dir, journal)
                root.atomic_write(
                    e["path"],
                    contents[e["path"]],
                    expected_sha256=e["prewrite_sha256"],
                    max_bytes=HARD_LIMITS["max_file_bytes"],
                    temp_name=e["temp_name"],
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


def cmd_init(ctx: Context, files: list[str], dirs: list[str] | None = None) -> Report:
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
        obs = observe(ctx, paths, max_bytes=view.limits["max_file_bytes"])
        _require_local_files(obs, paths)
        total = sum(obs[p].size or 0 for p in paths)
        if total > view.limits["max_project_bytes"]:
            raise UsageError(
                "Selected files exceed the server's project limits", code="limit_exceeded"
            )
        req = ctx.rpc.build(
            "init",
            project=_project(ctx),
            expected_server_epoch=view.server_epoch,
            files=[_content(obs[p]) for p in paths],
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
    ob: Observation, expected: str | None = None, with_expected: bool = False
) -> dict[str, Any]:
    assert ob.data is not None and ob.sha256 is not None
    item: dict[str, Any] = {
        "path": ob.path,
        "sha256": ob.sha256,
        "size": len(ob.data),
        "data_b64": encode_b64(ob.data),
    }
    if with_expected:
        item["expected_sha256"] = expected
    return item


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
            req = ctx.rpc.build(
                "push",
                project=_project(ctx),
                expected_server_epoch=view.server_epoch,
                expected_revision=view.revision,
                changes=[_content(obs[s.path], s.remote, with_expected=True) for s in plan.uploads],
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
) -> Report:
    return _pull_or_sync(
        ctx, "pull", dry_run=dry_run, prefer_remote=prefer_remote, yes=yes, confirm=confirm
    )


def cmd_sync(ctx: Context, *, dry_run: bool = False) -> Report:
    return _pull_or_sync(ctx, "sync", dry_run=dry_run)


def _pull_or_sync(
    ctx: Context,
    direction: str,
    *,
    dry_run: bool,
    prefer_remote: list[str] | None = None,
    yes: bool = False,
    confirm: Confirm | None = None,
) -> Report:
    report = ctx.report(direction)
    forced = {normalize_user_path(p) for p in (prefer_remote or [])}
    lock = _NullLock() if dry_run else ctx.local.lock()
    with lock:
        for _attempt in range(MAX_CAS_ATTEMPTS):
            state, view = _prepare(ctx, mutate=not dry_run, report=report)
            statuses, obs = compute_statuses(ctx, state, view)
            if forced:
                _validate_resolution(statuses, forced)
            plan = make_plan(statuses, direction=direction, prefer_remote=forced)
            if plan.blocked:
                return _finish(report_blocked(report, plan, direction), ctx)
            if dry_run:
                return _finish(_describe_plan(report, plan, view, direction, dry_run=True), ctx)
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
                if exc.code == "revision_changed":
                    report.warnings.append("Server changed during " + direction + "; re-planning")
                    continue
                raise
            state = _new_state(ctx, view, state)
            for s in plan.adopt:
                state.files[s.path] = FileBase(s.remote or "", True, view.revision)
            _handle_unregistered(state, plan, report)
            result = None
            if plan.uploads:
                req = ctx.rpc.build(
                    "push",
                    project=_project(ctx),
                    expected_server_epoch=view.server_epoch,
                    expected_revision=view.revision,
                    changes=[
                        _content(obs[s.path], s.remote, with_expected=True) for s in plan.uploads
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
            except (PartialError, LocalChangedError, UnsafeLocalFile) as exc:
                if result is not None:
                    raise PartialError(
                        f"Uploaded to revision {result['revision']}, but local downloads failed: "
                        f"{exc.message}",
                        code="partial_sync",
                        hint=exc.hint or "Run 'offgit status'",
                    ) from exc
                raise
            return _finish(_describe_plan(report, plan, view, direction, result=result), ctx)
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
) -> Report:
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
    incomplete = bool(plan.skipped or plan.unregistered)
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
    report.summary = " · ".join(parts)
    if not dry_run:
        if incomplete:
            report.summary_style = "warn"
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


def cmd_add(ctx: Context, files: list[str]) -> Report:
    report = ctx.report("add")
    if not files:
        raise UsageError("add needs at least one file", code="no_files")
    paths = [normalize_user_path(f) for f in files]
    check_collisions(paths)
    with ctx.local.lock():
        for _attempt in range(MAX_CAS_ATTEMPTS):
            state, view = _prepare(ctx, mutate=True, report=report)
            already = [p for p in paths if p in view.registered]
            if already:
                raise UsageError(
                    f"Already registered: {', '.join(already)}; add never overwrites registrations",
                    code="already_registered",
                    hint="Use 'offgit push' to upload changes",
                )
            check_collisions(list(view.registered) + paths)
            obs = observe(ctx, paths, max_bytes=view.limits["max_file_bytes"])
            _require_local_files(obs, paths)
            state = _new_state(ctx, view, state)
            req = ctx.rpc.build(
                "add",
                project=_project(ctx),
                expected_server_epoch=view.server_epoch,
                expected_revision=view.revision,
                files=[_content(obs[p]) for p in paths],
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
            report.summary = f"Added {len(paths)} file{'s' if len(paths) != 1 else ''} · revision {view.revision} → {result['revision']}"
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
    obs = observe(ctx, paths, max_bytes=view.limits["max_file_bytes"])
    differing = [
        p for p in paths
        if obs[p].unsafe is None and (not obs[p].exists or obs[p].sha256 != view.registered[p].sha256)
    ]  # fmt: skip
    for p in paths:
        if obs[p].unsafe:
            report.add(p, f"unsafe: {obs[p].unsafe}", "error")
    statuses = [
        FileStatus(
            p, Kind.REMOTE_AHEAD, None, obs[p].sha256, view.registered[p].sha256, obs[p].exists
        )
        for p in differing
    ]
    contents = fetch_contents(ctx, view, statuses)
    chunks: list[str] = []
    for p in paths:
        if p not in differing:
            if obs[p].unsafe is None:
                report.add(p, "identical", "same")
            continue
        remote_b = contents[p]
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
            else:
                check("backup", False, "no backup health recorded on server", "warn")
            report.data["limits"] = hello.get("limits")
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
    "cmd_status",
    "cmd_sync",
    "open_context",
]
