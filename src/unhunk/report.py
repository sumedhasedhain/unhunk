"""Terminal, Markdown and JSON output."""

import json
import re
import subprocess
from collections.abc import Iterable

from unhunk import __version__
from unhunk.changes import Unit, is_binary
from unhunk.engine import COVERED, INCONCLUSIVE, UNPROVEN, Report, Verdict
from unhunk.process import Command

SNIPPET_LINES = 12
# Heuristic: keeps a report well inside what a pull request comment can hold.
MARKDOWN_LIMIT = 50_000

# Paths and code come from the change, so from whoever wrote it. C0, C1 and bidi controls could
# rewrite the terminal or disguise a line.
_CONTROL = re.compile("[\x00-\x08\x0a-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def safe(text: str) -> str:
    text = _CONTROL.sub(lambda m: m[0].encode("unicode_escape").decode(), text)
    return text.encode("utf-8", "backslashreplace").decode()


def show_command(command: Command) -> str:
    if isinstance(command, str):
        return f"{safe(command)}  (through the shell)"
    return f"{safe(subprocess.list2cmdline(command))}  (no shell)"


def snippet(unit: Unit) -> list[str]:
    if unit.kind not in ("hunk", "new file", "deleted file"):
        return []
    if is_binary(unit.entry.old) or is_binary(unit.entry.new):
        return ["(binary)"]
    lines = [
        sign + safe(line.decode("utf-8", "replace").rstrip("\r\n"))[:200]
        for sign, part in (("-", unit.removed()), ("+", unit.added()))
        for line in part
    ]
    if len(lines) > SNIPPET_LINES:
        lines = [*lines[:SNIPPET_LINES], f"... {len(lines) - SNIPPET_LINES} more lines"]
    return lines


def explain(verdict: Verdict, markdown: bool = False) -> str:
    # The reason can hold a file name, so in Markdown it must not become a link or a mention.
    reason = code(verdict.reason) if markdown else safe(verdict.reason)
    if verdict.together_with:
        others = ", ".join(f"#{i}" for i in verdict.together_with)
        reason += f"; cannot be reverted alone, so it was reverted together with {others}"
    return reason


def notes(report: Report) -> list[str]:
    found = []
    if report.dirty:
        found.append("Uncommitted changes in your checkout are not part of this run.")
    if not report.options.build:
        unsure = [
            f"#{v.unit.id}"
            for v in report.verdicts
            if v.status == COVERED and not v.unit.path.endswith(".py")
        ]
        if unsure:
            more = f" and {len(unsure) - 10} more" if len(unsure) > 10 else ""
            found.append(
                "Covered can also mean that the rest did not compile. unhunk checks that for "
                f"Python only, so it is open for {', '.join(unsure[:10])}{more}. Give the build "
                "or syntax check with --build to rule it out."
            )
    if report.verdicts and report.count(UNPROVEN) == len(report.verdicts):
        found.append(
            "No hunk was noticed at all. Either nothing tests this change, or the command does "
            "not test the copy: an editable install, for example, still points at your checkout."
        )
    return found


def summary(report: Report) -> str:
    counts = (f"{report.count(s)} {s}" for s in (UNPROVEN, COVERED, INCONCLUSIVE))
    total = len(report.units)
    return f"{total} hunk{'s' if total != 1 else ''}: {', '.join(counts)}"


def skipped_lines(report: Report) -> Iterable[str]:
    for where, reason in report.skipped:
        yield f"{safe(where)}: {reason}"


def as_text(report: Report) -> str:
    out = [
        f"unhunk {__version__}  {report.base[:10]}..{report.head[:10]}",
        f"command  {show_command(report.options.test)}",
    ]
    if report.options.build:
        out.append(f"build    {show_command(report.options.build)}")
    out.append("")
    if report.options.list_only:
        out += [f"#{u.id:<4} {safe(u.where)}" for u in report.units]
        out += ["", f"{len(report.units)} hunks to try. Nothing was run."]
    for status, title in (
        (UNPROVEN, "UNPROVEN: the tests pass without these"),
        (INCONCLUSIVE, "INCONCLUSIVE: no result"),
        (COVERED, "COVERED: the test command fails without these"),
    ):
        group = [v for v in report.verdicts if v.status == status]
        if not group:
            continue
        out.append(title)
        for v in group:
            out.append(f"  #{v.unit.id:<3} {safe(v.unit.where)}")
            out.append(f"       {explain(v)}")
            if status != COVERED:
                out += [f"         {line}" for line in snippet(v.unit)]
        out.append("")
    if report.skipped:
        out += ["Skipped", *(f"  {line}" for line in skipped_lines(report)), ""]
    out += [f"note: {note}" for note in notes(report)]
    if not report.options.list_only:
        out.append(summary(report))
    return "\n".join(out) + "\n"


def code(text: str) -> str:
    """A Markdown code span that the text cannot break out of."""
    text = safe(text).replace("|", "\\|")
    fence = "`" * (max((len(run) for run in re.findall("`+", text)), default=0) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def as_markdown(report: Report) -> str:
    out = ["### unhunk: does a test notice each hunk?", "", f"**{summary(report)}**", ""]
    if report.options.list_only:
        out += [f"- #{u.id} {code(u.where)}" for u in report.units]
    size = 0
    for status, title in (
        (UNPROVEN, "Unproven: the tests pass without these"),
        (INCONCLUSIVE, "Inconclusive"),
    ):
        group = [v for v in report.verdicts if v.status == status]
        if group:
            out += [f"#### {title}", ""]
        for at, v in enumerate(group):
            lines = snippet(v.unit)
            item = [f"- #{v.unit.id} {code(v.unit.where)}: {explain(v, True)}"]
            if lines:
                longest = max((len(r) for x in lines for r in re.findall("`+", x)), default=0)
                fence = "`" * max(3, longest + 1)
                item += ["", f"  {fence}diff", *(f"  {x}" for x in lines), f"  {fence}", ""]
            size += sum(len(x) + 1 for x in item)
            if size > MARKDOWN_LIMIT:
                out += [f"- and {len(group) - at} more; run unhunk locally to see them", ""]
                break
            out += item
        out.append("")
    covered = [v for v in report.verdicts if v.status == COVERED]
    for title, rows in (
        ("Covered", [f"#{v.unit.id} {code(v.unit.where)}: {explain(v, True)}" for v in covered]),
        ("Skipped", [f"{code(where)}: {reason}" for where, reason in report.skipped]),
    ):
        if rows:
            shown = rows[:50]
            if len(rows) > 50:
                shown.append(f"and {len(rows) - 50} more")
            out += ["<details>", f"<summary>{title} ({len(rows)})</summary>", ""]
            out += [*(f"- {row}" for row in shown), "", "</details>", ""]
    out += [f"> {note}\n" for note in notes(report)]
    out.append(
        f"Command: {code(show_command(report.options.test))}. "
        f"Range: `{report.base[:10]}..{report.head[:10]}`."
    )
    return re.sub("\n{3,}", "\n\n", "\n".join(out)) + "\n"


def as_json(report: Report) -> str:
    def describe(unit: Unit) -> dict[str, object]:
        def lines(part: list[bytes]) -> str:
            return b"".join(part).decode("utf-8", "replace")

        binary = is_binary(unit.entry.old) or is_binary(unit.entry.new)
        return {
            "id": unit.id,
            "kind": unit.kind,
            "path": unit.path,
            "old_path": unit.entry.old_path,
            "old_start": unit.old_start + 1 if unit.old_len else unit.old_start,
            "old_lines": unit.old_len,
            "new_start": unit.new_start + 1 if unit.new_len else unit.new_start,
            "new_lines": unit.new_len,
            "removed": "" if binary else lines(unit.removed()),
            "added": "" if binary else lines(unit.added()),
        }

    verdicts = {v.unit.id: v for v in report.verdicts}
    hunks = []
    for unit in report.units:
        item = describe(unit)
        if v := verdicts.get(unit.id):
            item |= {
                "status": v.status,
                "reason": v.reason,
                "seconds": round(v.seconds, 3),
                "cached": v.cached,
                "reverted_together_with": list(v.together_with),
            }
        hunks.append(item)
    data = {
        "schema": 1,
        "unhunk": __version__,
        "base": report.base,
        "head": report.head,
        "command": report.options.test,
        "shell": isinstance(report.options.test, str),
        "build": report.options.build,
        "baseline_seconds": [round(s, 3) for s in report.baseline_seconds],
        "summary": {s: report.count(s) for s in (UNPROVEN, COVERED, INCONCLUSIVE)},
        "hunks": hunks,
        "skipped": [{"where": w, "reason": r} for w, r in report.skipped],
        "notes": notes(report),
    }
    return json.dumps(data, indent=2) + "\n"  # ASCII only, so odd file names survive
