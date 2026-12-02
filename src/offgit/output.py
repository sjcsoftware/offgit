"""Human (Rich) and machine (JSON) rendering of command reports.

Human output goes to stdout; diagnostics, warnings and errors to stderr.  JSON
mode prints exactly one document on stdout and never emits ANSI codes.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from typing import Any

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from offgit.errors import EXIT_OK, OffgitError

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
        width = max((len(i.path) for i in report.items), default=0)
        for item in report.items:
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
