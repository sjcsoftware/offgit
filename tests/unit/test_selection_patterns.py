"""Patterns, interactive input and the list shared by ``diff --stat`` and ``pull``."""

from __future__ import annotations

import pytest

from offgit.errors import OffgitError
from offgit.output import listing_markup
from offgit.selection import (
    Change,
    Listing,
    group_directories,
    match_pattern,
    parse_selection,
    resolve_patterns,
)
from offgit.sizes import si_bytes

PATHS = [
    ".env",
    "AGENTS.md",
    "docs/STATUS.md",
    "docs/a, b.md",
    "docs/deep/x.xml",
    "docs-old/y.md",
    "results/run1/r.xml",
    "results/run2/r.xml",
]


def listing(paths: list[str] = PATHS, unsafe: tuple[str, ...] = ()) -> Listing:
    return Listing(
        [Change(p, "new", 10, None) for p in paths],
        [Change(p, "unsafe", 10, None, "is a symlink") for p in unsafe],
    )


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("AGENTS.md", ["AGENTS.md"]),
        ("./AGENTS.md", ["AGENTS.md"]),
        ("docs", ["docs/STATUS.md", "docs/a, b.md", "docs/deep/x.xml"]),
        ("docs/", ["docs/STATUS.md", "docs/a, b.md", "docs/deep/x.xml"]),
        (".", PATHS),
        ("./", PATHS),
        ("*", PATHS),  # a glob that names a directory takes everything below it
        ("*.md", ["AGENTS.md"]),  # * stays within one component
        ("**/*.md", ["AGENTS.md", "docs/STATUS.md", "docs/a, b.md", "docs-old/y.md"]),
        ("results/*/r.xml", ["results/run1/r.xml", "results/run2/r.xml"]),
        ("results/run[2-9]", ["results/run2/r.xml"]),
        ("results/**", ["results/run1/r.xml", "results/run2/r.xml"]),
        ("docs/**/x.xml", ["docs/deep/x.xml"]),
        ("AGENTS.md/", []),  # not a directory
        ("*.md/", []),
        ("agents.md", []),
        ("doc", []),
    ],
)
def test_match_pattern(pattern: str, expected: list[str]) -> None:
    assert match_pattern(pattern, PATHS) == set(expected)


@pytest.mark.parametrize("pattern", ["", "/etc/passwd", "../x", "../*", "/x/*", "docs/../*.md"])
def test_patterns_stay_inside_the_project(pattern: str) -> None:
    with pytest.raises(OffgitError):
        match_pattern(pattern, PATHS)


def test_every_pattern_must_match() -> None:
    assert resolve_patterns(["docs/", "docs/STATUS.md", ".env"], PATHS) == {
        ".env",
        *(p for p in PATHS if p.startswith("docs/")),
    }
    with pytest.raises(OffgitError) as ei:
        resolve_patterns(["docs/", "nope", "*.zip"], PATHS)
    assert ei.value.code == "no_match" and "nope, *.zip" in ei.value.message


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1", [0]),
        ("1,3,5-7", [0, 2, 4, 5, 6]),
        ("2 3", [1, 2]),
        (" 1 , 2-2 ", [0, 1]),
        ("all", range(8)),
        ("docs/", [2, 3, 4]),
        ("results/*, .env", [0, 6, 7]),
        ("docs/a, b.md", [3]),  # a whole path wins over separators
        ("'docs/a, b.md',1", [0, 3]),
        ("1,1-2,.env", [0, 1]),
    ],
)
def test_parse_selection(text: str, expected: list[int]) -> None:
    assert parse_selection(text, listing()) == {PATHS[i] for i in expected}


@pytest.mark.parametrize(
    "text", ["0", "9", "3-1", "1-99", "nope", "1,nope", "*.zip", ",", "'open", "/etc", "../x"]
)
def test_invalid_selection(text: str) -> None:
    with pytest.raises(OffgitError):
        parse_selection(text, listing())


def test_numbers_and_unsafe_files() -> None:
    lst = listing(["1", "2", "all"], unsafe=("d/link",))
    assert parse_selection("2", lst) == {"2"}
    assert parse_selection("3", lst) == {"all"}
    assert parse_selection("./1", lst) == {"1"}
    assert parse_selection("all", lst) == {"1", "2", "all"}
    assert parse_selection("d/", lst) == {"d/link"}  # never silently dropped


def test_group_directories() -> None:
    changes = listing().changes
    assert group_directories(changes) == [
        ("docs/", 3, 30),
        ("docs-old/", 1, 10),
        ("results/", 2, 20),
    ]
    below = [c for c in changes if c.path.startswith("results/")]
    assert group_directories(below) == [
        ("results/", 2, 20),
        ("results/run1/", 1, 10),
        ("results/run2/", 1, 10),
    ]
    assert group_directories([changes[0]]) == []


@pytest.mark.parametrize(
    ("n", "text"),
    [
        (0, "0 B"),
        (999, "999 B"),
        (1000, "1.0 kB"),
        (14_100, "14.1 kB"),
        (999_960, "1.0 MB"),
        (3_200_000, "3.2 MB"),
        (5 * 10**12, "5.0 TB"),
    ],
)
def test_si_bytes(n: int, text: str) -> None:
    assert si_bytes(n) == text


def test_details_are_not_interpreted_as_markup() -> None:
    lst = Listing(others=[Change("x", "unsafe", 1, 1, "odd [bold] name")])
    assert any("\\[bold] name" in line for line in listing_markup(lst))
