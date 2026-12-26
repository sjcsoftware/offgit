"""The live transfer line, drawn with a fake clock."""

from __future__ import annotations

import io

from rich.console import Console

from offgit.output import TransferProgress


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def make(width: int = 100) -> tuple[TransferProgress, Clock]:
    clock = Clock()
    # Not a terminal: nothing is animated, render() is called directly.
    console = Console(file=io.StringIO(), width=width, color_system=None)
    return TransferProgress(console, "Pulling", clock=clock), clock


def test_line_has_percent_bytes_speed_and_eta() -> None:
    bar, clock = make()
    bar.status("Connecting…")
    bar.start(53_100_000, 0)
    assert bar.render().plain == "Pulling  Connecting…"  # until the first byte
    for _ in range(40):
        clock.now += 0.25
        bar.received(500_000)
    line = bar.render().plain
    assert line.startswith("Pulling  37% ━")
    assert "20.0 / 53.1 MB  2.1 MB/s  ETA 0:16" in line
    bar.clear()


def test_speed_falls_to_zero_when_data_stops() -> None:
    bar, clock = make()
    bar.start(1000, 0)
    for _ in range(8):
        clock.now += 0.5
        bar.received(50)
    speeds = [bar.speed()]
    for _ in range(5):
        clock.now += 1
        speeds.append(bar.speed())
    assert speeds == sorted(speeds, reverse=True) and speeds[0] > 0 and speeds[-1] == 0
    assert "0 B/s  ETA -:--" in bar.render().plain
    bar.clear()


def test_resumed_bytes_count_as_done_but_not_as_speed() -> None:
    bar, clock = make()
    bar.start(1_000_000, 900_000)
    clock.now += 1
    bar.received(1000)
    clock.now += 1
    assert bar.done == 901_000
    assert bar.speed() <= 2000
    assert bar.render().plain.startswith("Pulling  90%")
    bar.clear()


def test_complete_empty_and_narrow() -> None:
    bar, _clock = make(width=60)
    bar.start(10, 0)
    bar.received(10)
    assert "100%" in bar.render().plain and "ETA 0:00" in bar.render().plain
    bar.received(5)  # never beyond the total
    assert bar.done == 10
    bar.start(0, 0)
    assert "100%" in bar.render().plain
    for width in (20, 40, 60, 200):
        narrow, _ = make(width)
        narrow.start(10**9, 10**8)
        assert len(narrow.render().plain) < width
        narrow.clear()
    bar.clear()
