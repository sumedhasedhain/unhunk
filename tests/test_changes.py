import random
import subprocess
from pathlib import Path

import pytest

from unhunk.changes import (
    DEFAULT_SKIPS,
    Entry,
    Unit,
    matches,
    only_formatting,
    parse_ranges,
    python_problem,
    revert,
    revert_hunks,
    split_lines,
    units_of,
)
from unhunk.engine import shrink


def entry(old: bytes, new: bytes, path: str = "a.py", status: str = "M", **kw: str) -> Entry:
    return Entry(
        status,
        kw.get("old_path", path),
        path,
        kw.get("old_mode", "100644"),
        kw.get("new_mode", "100644"),
        old,
        new,
    )


def git_diff(folder: Path, old: bytes, new: bytes, context: int = 0) -> bytes:
    (folder / "old").write_bytes(old)
    (folder / "new").write_bytes(new)
    done = subprocess.run(
        ["git", "diff", "--no-index", "--text", f"-U{context}", "old", "new"],
        cwd=folder,
        capture_output=True,
        check=False,
    )
    assert done.returncode in (0, 1), done.stderr
    return done.stdout


def test_ranges_follow_the_zero_length_rule() -> None:
    diff = b"@@ -0,0 +1,2 @@\n+a\n+b\n@@ -5 +7 @@\n-x\n+y\n@@ -9,3 +10,0 @@\n-1\n-2\n-3\n"
    assert parse_ranges(diff) == [(0, 0, 0, 2), (4, 1, 6, 1), (8, 3, 10, 0)]


def test_a_header_inside_the_code_is_not_a_hunk() -> None:
    assert parse_ranges(b"@@ -1 +1 @@\n-@@ -9 +9 @@\n+@@ -8 +8 @@\n") == [(0, 1, 0, 1)]


def test_random_edits_split_and_revert_exactly_like_git(tmp_path: Path) -> None:
    rng = random.Random(4110)  # noqa: S311
    for _ in range(25):
        ends = rng.choice([[b"\n"], [b"\r\n"], [b"\n", b"\r\n", b"\r"]])
        old = b"".join(rng.choice(b"abcd").to_bytes() + rng.choice(ends) for _ in range(30))
        lines = split_lines(old)
        for _ in range(rng.randint(1, 8)):
            at = rng.randrange(len(lines) + 1)
            lines[at : at + rng.randint(0, 2)] = [b"new\n"] * rng.randint(0, 2)
        new = b"".join(lines)
        if rng.random() < 0.4:
            new = new.rstrip(b"\r\n")
        if b"\0" in new or old == new:
            continue
        e = entry(old, new)
        units = units_of(e, parse_ranges(git_diff(tmp_path, old, new)))
        assert revert_hunks(e, units) == old
        assert revert_hunks(e, []) == new
        # Reverting one hunk removes exactly that hunk's lines from the diff.
        one = revert_hunks(e, units[:1])
        assert len(split_lines(one)) == len(split_lines(new)) + units[0].old_len - units[0].new_len
        for context in (1, 3):
            joined = parse_ranges(git_diff(tmp_path, old, new), context)
            assert len(joined) == git_diff(tmp_path, old, new, context).count(b"\n@@ ")
            assert revert_hunks(e, units_of(e, joined)) == old


def test_rename_mode_and_content_are_separate_units() -> None:
    e = entry(b"a\nb\n", b"a\nc\n", "new", "R", old_path="old", new_mode="100755")
    rename, mode, hunk = units_of(e, [(1, 1, 1, 1)])
    assert [u.kind for u in (rename, mode, hunk)] == ["rename", "mode", "hunk"]
    assert revert([rename]).written == {"old": ("100755", b"a\nc\n")}
    assert revert([rename]).removed == {"new"}
    assert revert([mode]).written == {"new": ("100644", b"a\nc\n")}
    assert revert([rename, mode, hunk]).written == {"old": ("100644", b"a\nb\n")}


@pytest.mark.parametrize(
    ("e", "kind"),
    [
        (entry(b"", b"x", status="A", old_mode="000000"), "new file"),
        (entry(b"x", b"", status="D", new_mode="000000"), "deleted file"),
        (entry(b"x", b"y", status="T", new_mode="120000"), "type change"),
        (entry(b"x\0", b"y\0"), "binary"),
        (entry(b"target", b"other", old_mode="120000", new_mode="120000"), "whole file"),
    ],
)
def test_indivisible_changes(e: Entry, kind: str) -> None:
    assert [u.kind for u in units_of(e, [])] == [kind]


def test_python_syntax_check_only_blames_the_revert() -> None:
    e = entry(b"if x:\n    a()\n", b"if y:\n    a()\n    b()\n")
    good, bad = Unit(1, e, "hunk", 0, 1, 0, 1), Unit(2, e, "hunk", 2, 0, 1, 2)
    assert python_problem(revert([good]), [good]) is None
    assert "not valid Python" in (python_problem(revert([bad]), [bad]) or "")
    already = entry(b"print 'a'\n", b"print 'b'\n")  # Python 2: no opinion
    unit = Unit(1, already, "hunk", 0, 1, 0, 1)
    assert python_problem(revert([unit]), [unit]) is None


def test_only_formatting() -> None:
    comment = entry(b"a = 1  # one\n", b"a = 1  # two\n")
    code = entry(b"a = 1\n", b"a = 2\n")
    assert only_formatting(Unit(1, comment, "hunk", 0, 1, 0, 1))
    assert not only_formatting(Unit(1, code, "hunk", 0, 1, 0, 1))
    other = entry(b"# a\n", b"# b\n", "a.sh")
    assert not only_formatting(Unit(1, other, "hunk", 0, 1, 0, 1))


@pytest.mark.parametrize(
    ("path", "skipped"),
    [
        ("tests/a.py", True),
        ("pkg/tests/deep/a.py", True),
        ("test_a.py", True),
        ("src/a.test.ts", True),
        ("src/pay_test.go", True),
        ("docs/conf.py", True),
        ("README.md", True),
        ("web/package-lock.json", True),
        ("src/latest.py", False),
        ("src/contest.py", False),
        ("requirements.txt", False),
        ("package.json", False),
    ],
)
def test_default_skips(path: str, skipped: bool) -> None:
    assert matches(path, DEFAULT_SKIPS) is skipped


def test_shrink_finds_the_partners() -> None:
    e = entry(b"", b"")
    units = [Unit(i, e, "hunk") for i in range(1, 17)]
    need = {3, 7, 12}
    calls = 0

    def builds(group: list[Unit]) -> bool:
        nonlocal calls
        calls += 1
        return need <= {u.id for u in group}

    assert {u.id for u in shrink(units, units[6], builds)} == need
    assert calls < 40
