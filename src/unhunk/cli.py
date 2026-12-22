"""Command line."""

import argparse
import io
import math
import signal
import sys
import traceback
from pathlib import Path
from types import FrameType

from unhunk import __version__
from unhunk.engine import INCONCLUSIVE, UNPROVEN, Options, analyse, default_cache
from unhunk.errors import UnhunkError
from unhunk.process import Command, split_command
from unhunk.report import as_json, as_markdown, as_text, safe
from unhunk.workspace import STOP_SIGNALS

FORMATS = {"text": as_text, "markdown": as_markdown, "json": as_json}


def whole(low: int, high: int) -> type:
    def parse(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            value = low - 1
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"{text!r} is not a number from {low} to {high}")
        return value

    return parse  # type: ignore[return-value]


def seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not 0 < value <= 86400:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds up to 86400")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="unhunk",
        usage="unhunk --base REF [options] -- TEST COMMAND",
        description="Put each hunk of a change back, run the tests, and report the hunks no test "
        "notices. Works in a temporary copy, not in your checkout.",
        epilog="Exit codes: 0 within the limits, 1 too many unproven or inconclusive hunks, "
        "2 no result (wrong usage, red or flaky baseline), 130 interrupted.",
    )
    add = parser.add_argument
    add("--version", action="version", version=f"unhunk {__version__}")
    add("--base", required=True, metavar="REF", help="compare with the merge base of REF and head")
    add("--head", default="HEAD", metavar="REF", help="the commit to examine (default: HEAD)")
    add("--build", metavar="CMD", help="run before the tests; if it fails, the hunk is not covered")
    add("--setup", metavar="CMD", help='run once in each copy, for example "npm ci"')
    add(
        "--copy",
        action="append",
        default=[],
        metavar="PATH",
        help="copy an untracked path, for example node_modules, into each copy (repeatable)",
    )
    add(
        "--shell",
        action="store_true",
        help="run all commands through the shell; give the test command as one quoted word",
    )
    add(
        "--skip",
        action="append",
        default=[],
        metavar="GLOB",
        help="leave out matching files; ** crosses directories (repeatable)",
    )
    add(
        "--no-default-skips",
        action="store_true",
        help="also try tests, documentation and lock files",
    )
    add(
        "--context",
        type=whole(0, 1000),
        default=0,
        metavar="N",
        help="join hunks as `git diff -U<N>` does; fewer runs, coarser answers (default: 0)",
    )
    add("--jobs", type=whole(1, 16), default=2, metavar="N", help="copies to use (default: 2)")
    add("--timeout", type=seconds, metavar="S", help="per command (default: 10 s + 5 x baseline)")
    add(
        "--baseline-runs",
        type=whole(1, 20),
        default=2,
        metavar="N",
        help="runs of the unchanged head, at least one per job (default: 2)",
    )
    add(
        "--broken-exit",
        action="append",
        type=whole(1, 2**32 - 1),
        default=[],
        metavar="CODE",
        help="test exit code that means inconclusive, as 125 always does (repeatable)",
    )
    add("--max-hunks", type=whole(1, 100000), default=500, metavar="N", help="(default: 500)")
    add("--max-unproven", type=whole(0, 100000), default=0, metavar="N", help="(default: 0)")
    add("--max-inconclusive", type=whole(0, 100000), metavar="N", help="(default: no limit)")
    add("--format", choices=FORMATS, default="text", help="what to print (default: text)")
    add("--no-cache", action="store_true", help="neither read nor write earlier results")
    add("--list", action="store_true", help="show the hunks and run no command")
    add("command", nargs="*", metavar="TEST COMMAND", help="after --")
    return parser


def options_from(args: argparse.Namespace, parser: argparse.ArgumentParser) -> Options:
    if not args.command and not args.list:
        parser.error("give the test command after --, for example: -- python -m pytest -q")
    if args.shell and len(args.command) > 1:
        parser.error('with --shell give the test command as one quoted word: --shell -- "a && b"')

    def command(text: str | None) -> Command | None:
        if text is None:
            return None
        if not text.strip():
            parser.error("an empty command cannot be run")
        return text if args.shell else split_command(text)

    if args.command and not args.command[0].strip():
        parser.error("an empty command cannot be run")
    return Options(
        test=(args.command or [""])[0] if args.shell else args.command,
        base=args.base,
        head=args.head,
        build=command(args.build),
        setup=command(args.setup),
        copy=tuple(args.copy),
        skip=tuple(args.skip),
        default_skips=not args.no_default_skips,
        context=args.context,
        jobs=args.jobs,
        baseline_runs=args.baseline_runs,
        timeout=args.timeout,
        broken_exit=tuple(args.broken_exit),
        max_hunks=args.max_hunks,
        cache=None if args.no_cache else default_cache(),
        list_only=args.list,
    )


def interrupt(number: int, frame: FrameType | None) -> None:
    for other in STOP_SIGNALS:  # one is enough; more would interrupt the clean-up
        signal.signal(other, signal.SIG_IGN)
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    for number in STOP_SIGNALS:
        signal.signal(number, interrupt)
    parser = build_parser()
    args = parser.parse_args(argv)

    def log(line: str) -> None:
        print(safe(line), file=sys.stderr, flush=True)

    try:
        report = analyse(Path.cwd(), options_from(args, parser), log)
    except UnhunkError as error:
        lines = str(error).splitlines()
        print("unhunk: " + "\n".join(safe(line) for line in lines), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception:  # a bug, which must not look like exit code 1
        traceback.print_exc()
        print("unhunk: this is a bug in unhunk; there is no result.", file=sys.stderr)
        return 2
    print(FORMATS[args.format](report), end="")
    limit = args.max_inconclusive
    too_many = report.count(UNPROVEN) > args.max_unproven or (
        limit is not None and report.count(INCONCLUSIVE) > limit
    )
    return 1 if too_many else 0
