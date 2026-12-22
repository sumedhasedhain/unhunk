"""The change under test as a list of units that can be put back one by one.

Everything here is pure: bytes in, bytes out. Git and processes live elsewhere.
"""

import ast
import re
import threading
import warnings
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath

DEFAULT_SKIPS = (
    # tests
    "**/test/**",
    "**/tests/**",
    "**/__tests__/**",
    "**/__snapshots__/**",
    "**/spec/**",
    "**/testdata/**",
    "**/test_*.py",
    "**/*_test.*",
    "**/*.test.*",
    "**/*.spec.*",
    "**/*_spec.rb",
    "**/conftest.py",
    # documentation
    "docs/**",
    "**/*.md",
    "**/*.rst",
    "**/*.adoc",
    "**/LICENSE*",
    # lock files
    "**/package-lock.json",
    "**/npm-shrinkwrap.json",
    "**/yarn.lock",
    "**/pnpm-lock.yaml",
    "**/bun.lock",
    "**/bun.lockb",
    "**/poetry.lock",
    "**/uv.lock",
    "**/pdm.lock",
    "**/Pipfile.lock",
    "**/Cargo.lock",
    "**/go.sum",
    "**/Gemfile.lock",
    "**/composer.lock",
)

# Files above this size are reverted whole instead of being split into hunks.
SPLIT_LIMIT = 2_000_000


@dataclass(frozen=True)
class Entry:
    """One changed file. `status` is A, D, M, T or R, as printed by git diff-tree."""

    status: str
    old_path: str
    new_path: str
    old_mode: str
    new_mode: str
    old: bytes
    new: bytes


@dataclass(frozen=True)
class Unit:
    """One thing that is reverted on its own. Line ranges are 0-based and only set for hunks."""

    id: int
    entry: Entry
    kind: str  # hunk, new file, deleted file, binary, whole file, type change, rename, mode
    old_start: int = 0
    old_len: int = 0
    new_start: int = 0
    new_len: int = 0

    @property
    def path(self) -> str:
        return self.entry.new_path

    @property
    def where(self) -> str:
        if self.kind == "rename":
            return f"{self.entry.old_path} -> {self.path} (rename)"
        if self.kind == "mode":
            return f"{self.path} (mode {self.entry.old_mode} -> {self.entry.new_mode})"
        if self.kind != "hunk":
            return f"{self.path} ({self.kind})"
        if not self.new_len:  # a pure deletion: name the line it happened after
            return f"{self.path}:{self.new_start} (lines deleted)"
        first, last = self.new_start + 1, self.new_start + self.new_len
        return f"{self.path}:{first}" + (f"-{last}" if last > first else "")

    def removed(self) -> list[bytes]:
        if self.kind == "deleted file" and not is_binary(self.entry.old):
            return split_lines(self.entry.old)
        return split_lines(self.entry.old)[self.old_start : self.old_start + self.old_len]

    def added(self) -> list[bytes]:
        if self.kind == "new file" and not is_binary(self.entry.new):
            return split_lines(self.entry.new)
        return split_lines(self.entry.new)[self.new_start : self.new_start + self.new_len]


def is_binary(data: bytes) -> bool:
    """The rule git itself uses: a NUL byte near the start."""
    return b"\0" in data[:8000]


def split_lines(data: bytes) -> list[bytes]:
    """Split after LF only, as git does. bytes.splitlines would also split on a lone CR."""
    lines = data.split(b"\n")
    tail = lines.pop()
    return [line + b"\n" for line in lines] + ([tail] if tail else [])


def matches(path: str, globs: Iterable[str]) -> bool:
    return any(PurePosixPath(path).full_match(glob) for glob in globs)


_HEADER = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)

Range = tuple[int, int, int, int]


def parse_ranges(diff: bytes, context: int = 0) -> list[Range]:
    """Read hunk positions from `git diff -U0` output as 0-based (old, len, new, len).

    Hunks at most 2*context unchanged lines apart are joined, the way `git diff -U<context>`
    joins them. Body lines always start with '+', '-' or '\\', so a header cannot be forged.
    """
    ranges: list[Range] = []
    for match in _HEADER.finditer(diff):
        a, b, c, d = (1 if g is None else int(g) for g in match.groups())
        # With a length of 0 git gives the line before the position, not the line at it.
        old, new = a - (b > 0), c - (d > 0)
        if context and ranges and new - (ranges[-1][2] + ranges[-1][3]) <= 2 * context:
            first = ranges.pop()
            ranges.append((first[0], old + b - first[0], first[2], new + d - first[2]))
        else:
            ranges.append((old, b, new, d))
    return ranges


def units_of(entry: Entry, ranges: list[Range]) -> list[Unit]:
    """Split one file into units. Ids are assigned later, once skipping is done."""
    if entry.status == "A":
        return [Unit(0, entry, "new file")]
    if entry.status == "D":
        return [Unit(0, entry, "deleted file")]
    if entry.status == "T" or entry.old_mode[:3] != entry.new_mode[:3]:
        return [Unit(0, entry, "type change")]
    units = []
    if entry.old_path != entry.new_path:
        units.append(Unit(0, entry, "rename"))
    if entry.old_mode != entry.new_mode:
        units.append(Unit(0, entry, "mode"))
    if entry.old != entry.new:
        if is_binary(entry.old) or is_binary(entry.new):
            units.append(Unit(0, entry, "binary"))
        elif not splittable(entry):
            units.append(Unit(0, entry, "whole file"))
        else:
            units.extend(Unit(0, entry, "hunk", *r) for r in ranges)
    return units


def splittable(entry: Entry) -> bool:
    return (
        entry.status in "MR"
        and entry.old_mode.startswith("100")
        and entry.new_mode.startswith("100")
        and not is_binary(entry.old)
        and not is_binary(entry.new)
        and max(len(entry.old), len(entry.new)) <= SPLIT_LIMIT
    )


def revert_hunks(entry: Entry, hunks: Iterable[Unit]) -> bytes:
    old, new = split_lines(entry.old), split_lines(entry.new)
    for h in sorted(hunks, key=lambda h: h.new_start, reverse=True):
        new[h.new_start : h.new_start + h.new_len] = old[h.old_start : h.old_start + h.old_len]
    return b"".join(new)


@dataclass(frozen=True)
class Edits:
    """How a tree without some units differs from the head tree."""

    removed: frozenset[str]
    written: dict[str, tuple[str, bytes]]  # path -> (mode, content)


def revert(units: Iterable[Unit]) -> Edits:
    by_entry: dict[int, tuple[Entry, list[Unit]]] = {}
    for unit in units:
        by_entry.setdefault(id(unit.entry), (unit.entry, []))[1].append(unit)
    removed: set[str] = set()
    written: dict[str, tuple[str, bytes]] = {}
    for entry, group in by_entry.values():
        kinds = {u.kind for u in group}
        if "new file" in kinds:
            removed.add(entry.new_path)
        elif kinds & {"deleted file", "type change"}:
            written[entry.old_path] = (entry.old_mode, entry.old)
        else:
            path = entry.new_path
            if "rename" in kinds:
                removed.add(path)
                path = entry.old_path
            mode = entry.old_mode if "mode" in kinds else entry.new_mode
            whole = kinds & {"binary", "whole file"}
            hunks = [u for u in group if u.kind == "hunk"]
            written[path] = (mode, entry.old if whole else revert_hunks(entry, hunks))
    return Edits(frozenset(removed), written)


# warnings.catch_warnings changes the state of the whole process.
_warnings_are_global = threading.Lock()


def compiles(data: bytes) -> str | None:
    """Return "" when Python compiles this, a reason when it does not, None when it cannot tell.

    ast.parse is not enough: it accepts `await` outside an async function, among others.
    """
    with _warnings_are_global, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            compile(data, "revert", "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as error:
            return str(error.args[0]) or "syntax error"
        except (RecursionError, MemoryError):
            return None
    return ""


def python_problem(edits: Edits, units: Iterable[Unit]) -> str | None:
    """Say why a reverted Python file cannot be compiled, if it can be compiled at the head.

    Without this a revert that merely breaks the syntax would look like a caught regression.
    """
    heads = {u.path: u.entry.new for u in units if u.entry.status != "D"}
    heads |= {u.entry.old_path: u.entry.new for u in units if u.kind == "rename"}
    for path, (_, data) in edits.written.items():
        if path.endswith(".py") and path in heads:
            reason = compiles(data)
            if reason and compiles(heads[path]) == "":
                return f"{path} is not valid Python without it ({reason})"
    return None


def deleted_python_problem(units: Iterable[Unit]) -> str | None:
    """Say when a deleted Python file never compiled: a failure with it back proves nothing."""
    for unit in units:
        if unit.kind == "deleted file" and unit.path.endswith(".py") and compiles(unit.entry.old):
            return f"tests fail, but {unit.path} was not valid Python before it was deleted either"
    return None


def only_formatting(unit: Unit) -> bool:
    """True when reverting a hunk of Python changes comments or layout and nothing else."""
    if unit.kind != "hunk" or not unit.path.endswith(".py"):
        return False
    try:
        with _warnings_are_global, warnings.catch_warnings():
            warnings.simplefilter("ignore")
            both = (revert_hunks(unit.entry, [unit]), unit.entry.new)
            trees = [ast.dump(ast.parse(data)) for data in both]
        return trees[0] == trees[1]
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
