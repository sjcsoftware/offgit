"""``offgit`` command-line interface."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated

import typer
from rich.markup import escape

from offgit import __version__
from offgit.client import (
    Choose,
    Confirm,
    Context,
    Offer,
    cmd_add,
    cmd_diff,
    cmd_diff_stat,
    cmd_doctor,
    cmd_history,
    cmd_init,
    cmd_list,
    cmd_projects,
    cmd_pull,
    cmd_push,
    cmd_rebaseline,
    cmd_remove,
    cmd_restore,
    cmd_retention,
    cmd_status,
    cmd_sync,
    open_context,
)
from offgit.config import (
    DEFAULT_CONNECT_TIMEOUT,
    DEFAULT_OPERATION_TIMEOUT,
    DEFAULT_SERVER_BINARY,
    DEFAULT_STALL_TIMEOUT,
    Config,
    ServerConfig,
    load_config,
    save_config,
    validate_host,
    validate_remote_name,
)
from offgit.errors import EXIT_INTERNAL, ConfigError, OffgitError, UsageError
from offgit.output import Output, Report, listing_markup, listing_summary, plural
from offgit.selection import group_directories, parse_selection, size_of
from offgit.sizes import si_bytes
from offgit.transport import RpcClient, SSHTransport, Transport

# Tests may install an in-process transport here; never set in production.
TRANSPORT_OVERRIDE: Transport | None = None

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    rich_markup_mode=None,
    pretty_exceptions_enable=False,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="offgit: versioned synchronization for files Git ignores.\n\n"
    "Run project commands from the top-level directory of a Git working tree.",
)


@dataclass
class Globals:
    json: bool = False
    no_color: bool = False
    verbose: bool = False
    quiet: bool = False
    remote: str | None = None


JsonOpt = Annotated[bool, typer.Option("--json", help="Print one machine-readable JSON document.")]
NoColorOpt = Annotated[bool, typer.Option("--no-color", help="Disable colors (also NO_COLOR).")]
VerboseOpt = Annotated[bool, typer.Option("--verbose", "-v", help="More diagnostics on stderr.")]
QuietOpt = Annotated[bool, typer.Option("--quiet", "-q", help="Only problems and the summary.")]
RemoteOpt = Annotated[
    str | None,
    typer.Option("--remote", help="Git remote that identifies the project (default: origin)."),
]
DryRunOpt = Annotated[bool, typer.Option("--dry-run", help="Plan only; change nothing.")]
YesOpt = Annotated[bool, typer.Option("--yes", "-y", help="Confirm without prompting.")]


def _version_cb(value: bool) -> None:
    if value:
        typer.echo(f"offgit {__version__}")
        raise typer.Exit(0)


@app.callback()
def _main(
    ctx: typer.Context,
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_version_cb, is_eager=True, help="Show version and exit."
        ),
    ] = False,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
    verbose: VerboseOpt = False,
    quiet: QuietOpt = False,
    remote: RemoteOpt = None,
) -> None:
    ctx.obj = Globals(json=json_, no_color=no_color, verbose=verbose, quiet=quiet, remote=remote)


def _g(
    ctx: typer.Context,
    json_: bool = False,
    no_color: bool = False,
    verbose: bool = False,
    quiet: bool = False,
    remote: str | None = None,
) -> Globals:
    base: Globals = ctx.obj or Globals()
    return Globals(
        json=base.json or json_,
        no_color=base.no_color or no_color,
        verbose=base.verbose or verbose,
        quiet=base.quiet or quiet,
        remote=remote or base.remote,
    )


def _confirm(g: Globals, out: Output | None = None) -> Confirm | None:
    if g.json or not sys.stdin.isatty():
        return None

    def ask(prompt: str) -> bool:
        if out is not None:
            out.end_progress()  # it is drawn again by the next event
        return typer.confirm(prompt, default=False, err=True)

    return ask


# Above this many files the list is followed by an overview of its directories.
OVERVIEW_FROM = 25


def _chooser(g: Globals, out: Output, *, yes: bool, dry_run: bool) -> Choose:
    """The ``pull --select`` dialogue, on stderr so stdout keeps only the report."""
    if g.json or not sys.stdin.isatty() or not sys.stderr.isatty():
        raise UsageError(
            "--select needs a terminal" + (" and cannot be combined with --json" if g.json else ""),
            code="not_interactive",
            hint="Name what to pull instead: offgit pull PATH... (files, directories, 'globs')",
        )

    def choose(offer: Offer) -> set[str] | None:
        err, listing = out.err, offer.listing
        if offer.notice:
            err.print(f"[yellow]![/] {escape(offer.notice)}")
        for line in listing_markup(listing):
            err.print(line)
        if len(listing.changes) >= OVERVIEW_FROM and (dirs := group_directories(listing.changes)):
            err.print("\n[bold]Directories:[/]")
            for name, count, size in dirs:
                err.print(f"  {plural(count, 'file'):>10}  {si_bytes(size):<8}  {escape(name)}")
        err.print(f"\n{escape(listing_summary(listing))}")
        err.print(
            "[grey50]Select numbers (1,3,5-9), paths, directories (docs/), globs or all; "
            "Enter cancels[/]"
        )
        while True:
            text = typer.prompt("Pull", default="", show_default=False, err=True).strip()
            if not text:
                return None
            try:
                picked = parse_selection(text, listing)
                problem = offer.problem(picked)
            except OffgitError as exc:
                problem = exc.message
            if problem is None:
                break
            err.print(f"[red]✗[/] {escape(problem)}")
        files = [c for c in listing.changes if c.path in picked]
        what = f"{plural(len(files), 'file')}, {si_bytes(size_of(files))}"
        if dry_run or yes:
            err.print(f"Selected {what}")
            return picked
        if offer.replaces:
            err.print(
                f"[yellow]![/] This replaces your local {escape(', '.join(offer.replaces))}. The "
                "exact local bytes are saved in the Git-private recovery folder first."
            )
        return picked if typer.confirm(f"Pull {what}?", default=False, err=True) else None

    return choose


def _run(g: Globals, command: str, fn: Callable[[Output], Report]) -> None:
    out = Output(json_mode=g.json, no_color=g.no_color, quiet=g.quiet, verbose=g.verbose)
    try:
        try:
            report = fn(out)
        finally:
            out.end_progress()
    except OffgitError as exc:
        out.emit_error(command, exc)
        raise typer.Exit(exc.exit_code) from None
    except (KeyboardInterrupt, typer.Abort):  # Abort: Ctrl-C or Ctrl-D at a prompt
        out.emit_error(command, OffgitError("Interrupted", code="interrupted"))
        raise typer.Exit(130) from None
    except Exception as exc:
        if os.environ.get("OFFGIT_DEBUG"):
            raise
        err = OffgitError(f"Unexpected error: {type(exc).__name__}: {exc}", code="internal_error")
        out.emit_error(command, err)
        raise typer.Exit(EXIT_INTERNAL) from None
    out.emit(report)
    raise typer.Exit(report.exit_code)


def _context(g: Globals, out: Output | None = None, label: str | None = None) -> Context:
    """``label`` turns on transfer progress for commands that download."""
    ctx = open_context(load_config(), remote=g.remote, transport=TRANSPORT_OVERRIDE)
    if out is not None and label is not None:
        ctx.progress = out.progress(label)
    return ctx


# ---------------------------------------------------------------------------


@app.command()
def configure(
    ctx: typer.Context,
    host: Annotated[str, typer.Option("--host", help="Server host, Tailscale name or SSH alias.")],
    user: Annotated[
        str | None, typer.Option("--user", help="SSH user on the server (e.g. offgit).")
    ] = None,
    port: Annotated[int | None, typer.Option("--port", help="SSH port.")] = None,
    identity: Annotated[
        str | None, typer.Option("--identity", help="Path to a dedicated SSH private key.")
    ] = None,
    server_binary: Annotated[
        str, typer.Option("--server-binary", help="Absolute path of offgitd on the server.")
    ] = DEFAULT_SERVER_BINARY,
    connect_timeout: Annotated[
        int, typer.Option("--connect-timeout", help="Seconds to wait for the SSH connection.")
    ] = DEFAULT_CONNECT_TIMEOUT,
    operation_timeout: Annotated[
        int,
        typer.Option(
            "--operation-timeout",
            help="Seconds an upload request may take, or the server may take to start answering.",
        ),
    ] = DEFAULT_OPERATION_TIMEOUT,
    stall_timeout: Annotated[
        int,
        typer.Option(
            "--stall-timeout",
            help="Give up on a download after this many seconds without any data. Slow "
            "transfers are never cut off. Clients before 0.1.7 reject a config that sets it.",
        ),
    ] = DEFAULT_STALL_TIMEOUT,
    device_name: Annotated[
        str | None, typer.Option("--device-name", help="Advisory device label.")
    ] = None,
    default_remote: Annotated[str | None, typer.Option("--default-remote")] = None,
    alias: Annotated[
        list[str] | None,
        typer.Option(
            "--host-alias", help="Trusted Git host alias mapping ALIAS=HOST (repeatable)."
        ),
    ] = None,
    no_check: Annotated[
        bool, typer.Option("--no-check", help="Do not test the connection.")
    ] = False,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
) -> None:
    """Write the global client configuration (tests the connection first)."""
    g = _g(ctx, json_, no_color)

    def run(out: Output) -> Report:
        try:
            current = load_config()
        except ConfigError:
            current = Config()
        server = ServerConfig(
            host=host,
            user=user,
            port=port,
            identity_file=identity,
            connect_timeout=connect_timeout,
            operation_timeout=operation_timeout,
            stall_timeout=stall_timeout,
            server_binary=server_binary,
        )
        server.validate()
        cfg = Config(
            server=server,
            default_remote=default_remote or current.default_remote,
            device_name=device_name or current.device_name,
            host_aliases=dict(current.host_aliases),
            path=current.path,
        )
        for a in alias or []:
            src, sep, dst = a.partition("=")
            if not sep:
                raise ConfigError(f"Invalid --host-alias {a!r}; expected ALIAS=HOST")
            cfg.host_aliases[validate_host(src.strip()).lower()] = validate_host(
                dst.strip()
            ).lower()
        validate_remote_name(cfg.default_remote)
        cfg.validate()
        report = Report(command="configure", server=host)
        if not no_check:
            transport = TRANSPORT_OVERRIDE or SSHTransport(server)
            rpc = RpcClient(
                transport,
                device=cfg.device_name,
                timeout=float(operation_timeout),
                stall_timeout=float(stall_timeout),
            )
            hello = rpc.call("hello")
            report.add("connection", f"ok: offgitd {hello.get('server_version')}", "ok")
        path = save_config(cfg)
        report.data["config"] = cfg.sanitized()
        report.summary = f"Configuration written to {path}" + (
            " (connection not tested)" if no_check else ""
        )
        return report

    _run(g, "configure", run)


def _files_and_dirs(
    g: Globals,
    command: str,
    file: list[str] | None,
    directory: list[str] | None,
    more: list[str] | None,
    *,
    bare: str | None,
) -> tuple[list[str], list[str]]:
    """Split ``-f FILE...``, ``-r DIR...`` and extra positional arguments.

    Extra arguments belong to ``-r`` when only ``-r`` is given, otherwise they are files.
    With both flags they are ambiguous. ``bare`` is the usage error for extra arguments
    without any flag (``None`` accepts them as files).
    """
    files = list(file or [])
    dirs = list(directory or [])
    usage = None
    if more and not file and not directory:
        usage = bare
    elif more and file and directory:
        usage = "Extra arguments are ambiguous with both -f and -r; repeat the flag for each one"
    if usage:
        out = Output(json_mode=g.json, no_color=g.no_color, quiet=g.quiet, verbose=g.verbose)
        out.emit_error(command, ConfigError(usage, code="usage_error"))
        raise typer.Exit(2)
    if directory and not file:
        dirs += list(more or [])
    else:
        files += list(more or [])
    return files, dirs


@app.command()
def init(
    ctx: typer.Context,
    file: Annotated[
        list[str] | None,
        typer.Option(
            "-f",
            "--file",
            help="File to register (ignored, untracked). Accepts several after one -f.",
        ),
    ] = None,
    directory: Annotated[
        list[str] | None,
        typer.Option(
            "-r",
            "--dir",
            help="Directory whose Git-ignored, untracked files to register (recursive). "
            "Accepts several after one -r.",
        ),
    ] = None,
    more: Annotated[
        list[str] | None,
        typer.Argument(help="More files (after -f) or directories (after -r).", show_default=False),
    ] = None,
    yes: YesOpt = False,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
    verbose: VerboseOpt = False,
    quiet: QuietOpt = False,
    remote: RemoteOpt = None,
) -> None:
    """Register the project and upload the selected ignored files atomically."""
    g = _g(ctx, json_, no_color, verbose, quiet, remote)
    files, dirs = _files_and_dirs(
        g,
        "init",
        file,
        directory,
        more,
        bare="Use: offgit init -f FILE [FILE...] or offgit init -r DIR [DIR...]",
    )
    _run(
        g,
        "init",
        lambda out: cmd_init(_context(g), files, dirs, yes=yes, confirm=_confirm(g)),
    )


@app.command()
def push(
    ctx: typer.Context,
    dry_run: DryRunOpt = False,
    prefer_local: Annotated[
        list[str] | None,
        typer.Option(
            "--prefer-local",
            help="Resolve this conflicted file by uploading the local copy (repeatable).",
        ),
    ] = None,
    yes: YesOpt = False,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
    verbose: VerboseOpt = False,
    quiet: QuietOpt = False,
    remote: RemoteOpt = None,
) -> None:
    """Upload locally changed registered files (never downloads, never deletes)."""
    g = _g(ctx, json_, no_color, verbose, quiet, remote)
    _run(
        g,
        "push",
        lambda out: cmd_push(
            _context(g), dry_run=dry_run, prefer_local=prefer_local, yes=yes, confirm=_confirm(g)
        ),
    )


@app.command()
def pull(
    ctx: typer.Context,
    paths: Annotated[
        list[str] | None,
        typer.Argument(
            help="Pull only these: files, directories (everything below) or quoted globs "
            "(* stays within a directory, ** does not). Default: everything.",
            show_default=False,
        ),
    ] = None,
    select: Annotated[
        bool,
        typer.Option("--select", help="Show what is new and ask which files to pull."),
    ] = False,
    dry_run: DryRunOpt = False,
    prefer_remote: Annotated[
        list[str] | None,
        typer.Option(
            "--prefer-remote",
            help="Resolve this conflicted file by taking the server copy (repeatable).",
        ),
    ] = None,
    yes: YesOpt = False,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
    verbose: VerboseOpt = False,
    quiet: QuietOpt = False,
    remote: RemoteOpt = None,
) -> None:
    """Download server changes and missing files (never overwrites local-only work).

    With PATH... or --select only those files are pulled; a conflict elsewhere does not block
    them, and everything else stays as it is.
    """
    g = _g(ctx, json_, no_color, verbose, quiet, remote)

    def run(out: Output) -> Report:
        if select and paths:
            raise UsageError("Use either --select or PATH..., not both", code="usage_error")
        choose = _chooser(g, out, yes=yes, dry_run=dry_run) if select else None
        return cmd_pull(
            _context(g, out, "Pulling"),
            dry_run=dry_run,
            prefer_remote=prefer_remote,
            yes=yes,
            confirm=_confirm(g, out),
            paths=paths,
            choose=choose,
        )

    _run(g, "pull", run)


@app.command()
def sync(
    ctx: typer.Context,
    dry_run: DryRunOpt = False,
    yes: YesOpt = False,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
    verbose: VerboseOpt = False,
    quiet: QuietOpt = False,
    remote: RemoteOpt = None,
) -> None:
    """Safe bidirectional sync using the same three-way planner."""
    g = _g(ctx, json_, no_color, verbose, quiet, remote)
    _run(
        g,
        "sync",
        lambda out: cmd_sync(
            _context(g, out, "Syncing"), dry_run=dry_run, yes=yes, confirm=_confirm(g, out)
        ),
    )


@app.command()
def status(
    ctx: typer.Context,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
    verbose: VerboseOpt = False,
    quiet: QuietOpt = False,
    remote: RemoteOpt = None,
) -> None:
    """Show per-file synchronization state (read-only)."""
    g = _g(ctx, json_, no_color, verbose, quiet, remote)
    _run(g, "status", lambda out: cmd_status(_context(g)))


@app.command("list")
def list_(
    ctx: typer.Context,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
    remote: RemoteOpt = None,
) -> None:
    """List registered paths with sizes and hashes."""
    g = _g(ctx, json_, no_color, remote=remote)
    _run(g, "list", lambda out: cmd_list(_context(g)))


@app.command()
def projects(ctx: typer.Context, json_: JsonOpt = False, no_color: NoColorOpt = False) -> None:
    """List all projects known to the server (no file contents)."""
    g = _g(ctx, json_, no_color)
    _run(g, "projects", lambda out: cmd_projects(load_config(), TRANSPORT_OVERRIDE))


@app.command()
def add(
    ctx: typer.Context,
    files: Annotated[
        list[str] | None,
        typer.Argument(
            help="Existing ignored files to register (directories when only -r is given).",
            show_default=False,
        ),
    ] = None,
    file: Annotated[
        list[str] | None,
        typer.Option(
            "-f",
            "--file",
            help="File to register (ignored, untracked). Accepts several after one -f.",
        ),
    ] = None,
    directory: Annotated[
        list[str] | None,
        typer.Option(
            "-r",
            "--dir",
            help="Directory whose Git-ignored, untracked files to register (recursive); "
            "files already registered are skipped. Accepts several after one -r.",
        ),
    ] = None,
    yes: YesOpt = False,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
    quiet: QuietOpt = False,
    remote: RemoteOpt = None,
) -> None:
    """Register more files (never overwrites an existing registration)."""
    g = _g(ctx, json_, no_color, quiet=quiet, remote=remote)
    paths, dirs = _files_and_dirs(g, "add", file, directory, files, bare=None)
    _run(
        g,
        "add",
        lambda out: cmd_add(_context(g), paths, dirs, yes=yes, confirm=_confirm(g)),
    )


@app.command()
def remove(
    ctx: typer.Context,
    files: Annotated[list[str], typer.Argument(help="Registered files to unregister.")],
    yes: YesOpt = False,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
    remote: RemoteOpt = None,
) -> None:
    """Unregister files on the server for all devices (local files and history are kept)."""
    g = _g(ctx, json_, no_color, remote=remote)
    _run(g, "remove", lambda out: cmd_remove(_context(g), files, yes=yes, confirm=_confirm(g)))


@app.command()
def diff(
    ctx: typer.Context,
    files: Annotated[
        list[str] | None,
        typer.Argument(
            help="Registered files (default: all differing). With --stat also directories and "
            "quoted globs."
        ),
    ] = None,
    stat: Annotated[
        bool,
        typer.Option(
            "--stat",
            help="List what the server has that this machine lacks, with sizes; downloads nothing.",
        ),
    ] = False,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
    remote: RemoteOpt = None,
) -> None:
    """Unified diff server -> local (read-only)."""
    g = _g(ctx, json_, no_color, remote=remote)
    _run(
        g, "diff", lambda out: (cmd_diff_stat if stat else cmd_diff)(_context(g), list(files or []))
    )


@app.command()
def history(
    ctx: typer.Context,
    file: Annotated[
        str | None, typer.Argument(help="Only revisions that changed this file.")
    ] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="Maximum revisions to show.")] = 20,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
    remote: RemoteOpt = None,
) -> None:
    """Show recent server revisions."""
    g = _g(ctx, json_, no_color, remote=remote)
    _run(g, "history", lambda out: cmd_history(_context(g), file, limit))


@app.command()
def restore(
    ctx: typer.Context,
    file: Annotated[str, typer.Argument(help="Registered file.")],
    revision: Annotated[
        int, typer.Option("--revision", "-r", help="Historical revision to publish.")
    ],
    yes: YesOpt = False,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
    remote: RemoteOpt = None,
) -> None:
    """Publish a historical version as a NEW server revision (local files untouched)."""
    g = _g(ctx, json_, no_color, remote=remote)
    _run(
        g,
        "restore",
        lambda out: cmd_restore(_context(g), file, revision, yes=yes, confirm=_confirm(g)),
    )


@app.command()
def retention(
    ctx: typer.Context,
    keep: Annotated[
        int | None,
        typer.Argument(help="Previous versions to keep of each file over 1 GiB (0 keeps none)."),
    ] = None,
    yes: YesOpt = False,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
    remote: RemoteOpt = None,
) -> None:
    """Show or set how many old versions of large files the server keeps."""
    g = _g(ctx, json_, no_color, remote=remote)
    _run(
        g,
        "retention",
        lambda out: cmd_retention(_context(g), keep, yes=yes, confirm=_confirm(g)),
    )


@app.command()
def rebaseline(
    ctx: typer.Context,
    yes: YesOpt = False,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
    remote: RemoteOpt = None,
) -> None:
    """Re-verify bases after a server restore/epoch change (never pushes, never edits files)."""
    g = _g(ctx, json_, no_color, remote=remote)
    _run(g, "rebaseline", lambda out: cmd_rebaseline(_context(g), yes=yes, confirm=_confirm(g)))


@app.command()
def doctor(ctx: typer.Context, json_: JsonOpt = False, no_color: NoColorOpt = False) -> None:
    """Check Git, SSH, configuration, server protocol, identity and backup health."""
    g = _g(ctx, json_, no_color)

    def run(out: Output) -> Report:
        try:
            cfg = load_config()
        except ConfigError as exc:
            rep = Report(command="doctor", exit_code=exc.exit_code, error=exc)
            return rep
        return cmd_doctor(cfg, transport=TRANSPORT_OVERRIDE)

    _run(g, "doctor", run)


@app.command()
def update(
    ctx: typer.Context,
    check: Annotated[
        bool, typer.Option("--check", help="Only report whether an update exists.")
    ] = False,
    version: Annotated[
        str | None, typer.Option("--version", help="Install this exact version.")
    ] = None,
    json_: JsonOpt = False,
    no_color: NoColorOpt = False,
) -> None:
    """Upgrade offgit to the latest release (with the tool that installed it)."""
    g = _g(ctx, json_, no_color)

    def run(out: Output) -> Report:
        import subprocess

        from offgit.errors import ConnectivityError, UsageError
        from offgit.updater import (
            UpdateError,
            client_install_method,
            client_upgrade_argv,
            is_newer,
            latest_version,
            validate_version,
        )

        try:
            target = validate_version(version) if version else latest_version()
        except UpdateError as exc:
            raise ConnectivityError(str(exc), code="update_check_failed") from exc
        report = Report(command="update")
        report.data.update({"current": __version__, "latest": target})
        newer = is_newer(target, __version__)
        if check or not (newer or version):
            report.summary = (
                f"offgit {__version__} → {target} available (run: offgit update)"
                if newer
                else f"offgit {__version__} is up to date"
            )
            report.summary_style = "warn" if newer else "ok"
            report.data["update_available"] = newer
            return report
        method = client_install_method()
        try:
            argv = client_upgrade_argv(method, target)
        except UpdateError as exc:
            raise UsageError(str(exc), code="update_unsupported") from exc
        out.debug("running: " + " ".join(argv))
        proc = subprocess.run(argv, check=False, stdout=sys.stderr if g.json else None)
        if proc.returncode != 0:
            raise OffgitError(
                f"upgrade via {method} failed (exit {proc.returncode})", code="update_failed"
            )
        report.data["method"] = method
        report.summary = f"Updated offgit {__version__} → {target} (via {method})"
        return report

    _run(g, "update", run)


@app.command("version")
def version_cmd() -> None:
    """Show the offgit version."""
    typer.echo(f"offgit {__version__}")


@app.command("help")
def help_cmd(ctx: typer.Context) -> None:
    """Show this help."""
    assert ctx.parent is not None
    typer.echo(ctx.parent.get_help())


def main() -> None:
    app(prog_name="offgit")


if __name__ == "__main__":  # pragma: no cover
    main()
