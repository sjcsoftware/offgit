"""Size thresholds shared by the client and the server.

Read these as module attributes (``sizes.LARGE_FILE_BYTES``) so tests can lower them.
"""

from __future__ import annotations

MIB = 1024 * 1024
GIB = 1024 * MIB

# Files up to this size travel inside JSON messages (base64) and are kept in memory;
# bigger files are hashed and transferred as streams.
INLINE_FILE_BYTES = 8 * MIB
# Raw bytes inlined in one message (base64 makes it ~4/3 of this; the cap is 64 MiB).
INLINE_BUDGET_BYTES = 16 * MIB
# Retention applies to blobs above this size; the client also asks before registering one.
LARGE_FILE_BYTES = 1 * GIB
# The client asks for confirmation above these project totals.
WARN_PROJECT_BYTES = 5 * GIB
WARN_PATHS = 512
# Streaming chunk size.
CHUNK_BYTES = 1 * MIB


def human_bytes(n: int) -> str:
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{n} B"  # pragma: no cover


def si_bytes(n: float, *, unit_for: float | None = None, with_unit: bool = True) -> str:
    """Decimal size (``3.2 MB``); ``unit_for`` picks the unit that suits another value."""
    units = ("B", "kB", "MB", "GB", "TB")
    ref = float(n if unit_for is None else unit_for)
    i = 0
    while i < len(units) - 1 and ref >= (1000 if i == 0 else 999.95):
        ref /= 1000
        i += 1
    value = n / 1000**i
    text = f"{int(value)}" if i == 0 else f"{value:.1f}"
    return f"{text} {units[i]}" if with_unit else text
