"""Human (Rich) and machine (JSON) rendering of command reports.

Human output goes to stdout; diagnostics, warnings and errors to stderr.  JSON
mode prints exactly one document on stdout and never emits ANSI codes.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from rich.console import Console
from rich.live import Live
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from offgit.errors import EXIT_OK, OffgitError
from offgit.progress import Progress
from offgit.selection import Change, Listing
from offgit.sizes import si_bytes

STYLES = {
    "ok": ("✓", "green"),
    "same": ("–", "grey50"),
    "warn": ("!", "yellow"),
    "error": ("✗", "red"),
    "info": ("•", "cyan"),
}


@dataclass
class Item:
    path: str
    message: str
    style: str = "info"
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "result": self.message, "level": self.style, **self.data}


@dataclass
class Report:
    command: str
    repository: str | None = None
    server: str | None = None
    items: list[Item] = field(default_factory=list)
    summary: str | None = None
    summary_style: str = "ok"
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)
    exit_code: int = EXIT_OK
    error: OffgitError | None = None
    text: str | None = None  # raw text body (diff) printed verbatim
    table: dict[str, Any] | None = None  # {"columns": [...], "rows": [[...]]}
    listing: Listing | None = None  # human form of ``items`` (diff --stat)

    def add(self, path: str, message: str, style: str = "info", **data: Any) -> None:
        self.items.append(Item(path, message, style, data))

    def to_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "ok": self.exit_code == EXIT_OK,
            "command": self.command,
            "exit_code": self.exit_code,
            "repository": self.repository,
            "server": self.server,
            "files": [i.to_dict() for i in self.items],
            "summary": self.summary,
            "warnings": self.warnings,
            **self.data,
        }
        if self.text is not None:
            doc["text"] = self.text
        if self.table is not None:
            doc["table"] = self.table
        if self.error is not None:
            doc["error"] = self.error.to_dict()
        return doc


# ---------------------------------------------------------------------------
# what the server has that this machine lacks (diff --stat, pull --select)

_STATE_COLORS = {"new": "green", "changed": "yellow", "conflict": "red", "unsafe": "red"}


def plural(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def listing_summary(listing: Listing) -> str:
    t = listing.totals()
    parts = [
        f"{t['pull_count']} to pull, {si_bytes(t['pull_bytes'])}"
        if t["pull_count"]
        else "Nothing to pull"
    ]
    if t["conflict_count"]:
        parts.append(plural(t["conflict_count"], "conflict"))
    for state in ("local_ahead", "unsafe"):
        if n := len(listing.having(state)):
            parts.append(f"{n} {state.replace('_', ' ')}")
    return " · ".join(parts)


def _size(n: int | None) -> str:
    return "-" if n is None else si_bytes(n)


def listing_markup(listing: Listing, *, problems_only: bool = False) -> list[str]:
    """Lines of Rich markup: the numbered list, then the files a pull never touches."""
    changes = [
        (n, c)
        for n, c in enumerate(listing.changes, 1)
        if not problems_only or c.state == "conflict"
    ]
    others = [c for c in listing.others if not problems_only or c.state == "unsafe"]
    lines = []
    if changes:
        num = max(3, len(str(len(listing.changes))))
        # Only rows that carry a note are aligned with each other.
        width = max((len(c.path) for _n, c in changes if c.local_size is not None), default=0)
        lines.append(f"[bold]{'#':>{num}}  {'STATE':<8}  {'SIZE':<8}  PATH[/]")
        for n, c in changes:
            line = (
                f"{n:>{num}}  [{_STATE_COLORS[c.state]}]{c.state:<8}[/]  {_size(c.size):<8}  "
                f"{escape(c.path)}"
            )
            if c.local_size is not None:
                line += " " * (width - len(c.path)) + f"  [grey50](local {_size(c.local_size)})[/]"
            lines.append(line)
    if others:
        lines += ["", "[bold]Not to pull:[/]"] if lines else ["[bold]Not to pull:[/]"]
        lines += [_other_markup(c) for c in others]
    return lines


def _other_markup(c: Change) -> str:
    label = c.state.replace("_", " ").replace("unregistered modified", "unregistered")
    color = _STATE_COLORS.get(c.state, "cyan")
    return f"  [{color}]{label:<12}[/]  {_size(c.local_size):<8}  {escape(c.path)}" + (
        f"  [grey50]({escape(c.detail)})[/]" if c.detail else ""
    )


# ---------------------------------------------------------------------------
# live transfer line


class TransferProgress(Progress):
    """One live line on stderr: a status text, or percent, bytes, speed and ETA.

    Rich redraws it from a background thread, so the speed also falls while nothing arrives.
    """

    WINDOW = 4.0  # seconds the speed is averaged over

    def __init__(
        self,
        console: Console,
        label: str,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.console = console
        self.label = label
        self.clock = clock
        self.text: str | None = None
        self.total = 0
        self.done = 0
        self._lock = threading.Lock()  # received() runs here, speed() in the drawing thread
        self._recent: deque[tuple[float, int]] = deque()
        self._since = 0.0  # when bytes started to flow (again)
        self._live: Live | None = None
        encoding = (console.encoding or "").lower()
        self._bar_chars = ("━", "─") if encoding.startswith("utf") else ("#", "-")

    # -- events --------------------------------------------------------------

    def status(self, text: str) -> None:
        self.text = text
        self._show()

    def start(self, total: int, done: int) -> None:
        self.total = total
        self.done = done
        with self._lock:
            self._recent.clear()
        self._show()

    def received(self, n: int) -> None:
        now = self.clock()
        with self._lock:
            if not self._recent:
                self._since = now
            self._recent.append((now, n))
            self._trim(now)
        self.done = min(self.total, self.done + n)
        self.text = None
        if self._live is None:
            self._show()

    def clear(self) -> None:
        live, self._live = self._live, None
        if live is not None:
            live.stop()

    # -- drawing -------------------------------------------------------------

    def _show(self) -> None:
        if self._live is None:
            self._live = Live(
                get_renderable=self.render,
                console=self.console,
                refresh_per_second=8,
                transient=True,
                redirect_stdout=False,
                redirect_stderr=False,
            )
            self._live.start()

    def _trim(self, now: float) -> None:
        while self._recent and self._recent[0][0] < now - self.WINDOW:
            self._recent.popleft()

    def speed(self) -> float:
        now = self.clock()
        with self._lock:
            self._trim(now)
            if not self._recent:
                return 0.0
            elapsed = max(0.5, now - self._since)
            return sum(n for _t, n in self._recent) / min(self.WINDOW, elapsed)

    def render(self) -> Text:
        width = max(1, self.console.width - 1)
        if self.text is not None:
            line = Text(f"{self.label}  {self.text}")
        else:
            total, done = self.total, self.done
            speed = self.speed()
            percent = done * 100 // total if total else 100
            head = f"{self.label} {percent:3d}% "
            tail = (
                f"  {si_bytes(done, unit_for=total, with_unit=False)} / {si_bytes(total)}"
                f"  {_rate(speed)}  ETA {_eta(total - done, speed)}"
            )
            # Room for the longest tail, so the bar keeps its length while the numbers change.
            size = min(24, width - len(head) - max(len(tail), 42))
            line = Text(head)
            if size >= 5:
                filled = size * done // total if total else size
                line.append(self._bar_chars[0] * filled, "cyan")
                line.append(self._bar_chars[1] * (size - filled), "grey50")
            line.append(tail)
        line.truncate(width)
        line.no_wrap = True
        return line


def _rate(speed: float) -> str:
    text = si_bytes(speed)
    number, _, unit = text.partition(" ")
    return f"{float(number):.0f} {unit}/s" if float(number) >= 100 else f"{text}/s"


def _eta(left: int, speed: float) -> str:
    if left <= 0:
        return "0:00"
    if speed < 1:
        return "-:--"
    minutes, seconds = divmod(int(left / speed + 0.5), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


class Output:
    def __init__(self, *, json_mode: bool, no_color: bool, quiet: bool, verbose: bool) -> None:
        self.json_mode = json_mode
        self.quiet = quiet
        self.verbose = verbose
        color_off = no_color or json_mode or bool(os.environ.get("NO_COLOR"))
        self.out = Console(
            file=sys.stdout,
            no_color=color_off,
            color_system=None if color_off else "auto",
            highlight=False,
            soft_wrap=True,
        )
        self.err = Console(
            file=sys.stderr,
            no_color=color_off,
            color_system=None if color_off else "auto",
            highlight=False,
            soft_wrap=True,
        )

        self._progress: Progress | None = None

    def progress(self, label: str) -> Progress:
        """A live line on stderr, or a silent one unless a person is watching a terminal."""
        if (
            self.json_mode
            or self.quiet
            or not sys.stderr.isatty()
            or not self.err.is_terminal
            or self.err.is_dumb_terminal
        ):
            self._progress = Progress()
        else:
            self._progress = TransferProgress(self.err, label)
        return self._progress

    def end_progress(self) -> None:
        if self._progress is not None:
            self._progress.clear()

    def debug(self, msg: str) -> None:
        if self.verbose and not self.json_mode:
            self.err.print(f"[grey50]{escape(msg)}[/]")

    def emit(self, report: Report) -> None:
        if self.json_mode:
            sys.stdout.write(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n")
            sys.stdout.flush()
            return
        o = self.out
        if not self.quiet:
            if report.repository:
                o.print(f"[cyan]Repository:[/] {escape(report.repository)}")
            if report.server:
                o.print(f"[cyan]Server:[/] {escape(report.server)}")
        if report.listing is not None:
            lines = listing_markup(report.listing, problems_only=self.quiet)
            for line in lines:
                o.print(line)
            if lines and not self.quiet:
                o.print()
        items = report.items if report.listing is None else []
        width = max((len(i.path) for i in items), default=0)
        for item in items:
            if self.quiet and item.style in ("same", "info", "ok"):
                continue
            sym, color = STYLES.get(item.style, STYLES["info"])
            o.print(
                f"[{color}]{sym}[/] {escape(item.path.ljust(width))}  [{color}]{escape(item.message)}[/]"
            )
        if report.table and not self.quiet:
            t = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
            for col in report.table["columns"]:
                t.add_column(col)
            for row in report.table["rows"]:
                t.add_row(*[escape(str(c)) for c in row])
            o.print(t)
        if report.text:
            # raw text (diffs) without markup interpretation
            sys.stdout.write(report.text if report.text.endswith("\n") else report.text + "\n")
            sys.stdout.flush()
        for note in report.notes:
            if not self.quiet:
                o.print(f"[cyan]•[/] {escape(note)}")
        for w in report.warnings:
            self.err.print(f"[yellow]![/] {escape(w)}")
        if report.error is not None:
            self.print_error(report.error)
        elif report.summary:
            sym, color = STYLES.get(report.summary_style, STYLES["info"])
            o.print(f"[{color}]{sym} {escape(report.summary)}[/]")

    def print_error(self, err: OffgitError) -> None:
        if self.json_mode:
            return
        self.err.print(f"[red]✗ {escape(err.message)}[/]")
        if err.hint:
            self.err.print(f"  [cyan]hint:[/] {escape(err.hint)}")

    def emit_error(self, command: str, err: OffgitError) -> None:
        if self.json_mode:
            rep = Report(command=command, exit_code=err.exit_code, error=err)
            sys.stdout.write(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2) + "\n")
            sys.stdout.flush()
        else:
            self.print_error(err)
