from pathlib import Path

from unhunk.changes import Entry, Unit
from unhunk.engine import UNPROVEN, Options, Report, Verdict
from unhunk.report import MARKDOWN_LIMIT, as_json, as_markdown, as_text, code


def report(path: str, new: bytes, copies: int = 1) -> Report:
    entry = Entry("A", path, path, "000000", "100644", b"", new)
    units = [Unit(i + 1, entry, "new file") for i in range(copies)]
    done = Report(Options(["t"], "b", cache=Path("x")), "b" * 40, "h" * 40, False, units, [])
    done.verdicts = [Verdict(u, UNPROVEN, "tests still pass") for u in units]
    return done


def test_control_characters_do_not_reach_the_terminal() -> None:
    page = as_text(report("a\x1b[2J\u202e\udcff.py", b"x\x1b]0;title\x07\ry\n"))
    assert not set("\x1b\x07\r\u202e\udcff") & set(page)
    assert "\\x1b[2J" in page


def test_markdown_cannot_be_broken_out_of() -> None:
    page = as_markdown(report("a`|\n# b.py", b"````\n# heading\n"))
    assert "\n# " not in page
    assert "\n\n\n" not in page
    assert "**1 hunk: 1 unproven" in page
    assert "  `````diff\n  +````\n  +# heading\n  `````" in page
    assert code("a`b") == "``a`b``"


def test_markdown_is_bounded() -> None:
    page = as_markdown(report("a.py", b"x" * 199 + b"\n", copies=1000))
    assert len(page) < MARKDOWN_LIMIT + 5000
    assert "more; run unhunk locally" in page


def test_json_survives_odd_names() -> None:
    assert as_json(report("a\udcff.py", b"\0")).isascii()


def test_nothing_noticed_at_all_gets_a_warning() -> None:
    assert "editable install" in as_text(report("a.py", b"x\n"))
