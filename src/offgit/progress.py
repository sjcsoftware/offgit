"""Transfer progress events, without any UI.

The client reports what happens through a :class:`Progress`; the CLI passes one that draws
a live line (:class:`offgit.output.TransferProgress`).  This base class ignores everything.
"""

from __future__ import annotations


class Progress:
    def status(self, text: str) -> None:
        """A phase without byte counts, such as ``Connecting…``."""

    def start(self, total: int, done: int) -> None:
        """A download of ``total`` bytes begins; ``done`` of them were already here."""

    def received(self, n: int) -> None:
        """``n`` more bytes of content arrived."""

    def clear(self) -> None:
        """Remove anything drawn (before a prompt, or at the end)."""
