"""Decide, for every unit of a change, whether the tests notice when it is put back."""

import hashlib
import json
import os
import queue
import sys
import threading
import uuid
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from pathlib import Path

from unhunk import __version__
from unhunk.changes import (
    DEFAULT_SKIPS,
    Unit,
    deleted_python_problem,
    matches,
    only_formatting,
    python_problem,
    revert,
    units_of,
)
from unhunk.errors import UnhunkError
from unhunk.process import Cancelled, CannotStart, Command, Finished, run
from unhunk.workspace import (
    Blocked,
    Source,
    Workspace,
    clean_env,
    copy_digests,
    copy_into,
    copy_origin,
    workspace,
)

COVERED, UNPROVEN, INCONCLUSIVE = "covered", "unproven", "inconclusive"

# git bisect gives 125 the same meaning: "the current source code cannot be tested".
CANNOT_TEST = 125

# ponytail: a cap on builds per group search; a large tangle ends up in a group that is valid
# but bigger than needed. Raise it if real changes hit it.
GROUP_BUILDS = 60

# Results are kept only once the unchanged head has passed again after them. Doing that every so
# many hunks per copy bounds what an interruption can lose, for about a tenth more runs.
HUNKS_PER_CHECK = 10


@dataclass(frozen=True)
class Options:
    test: Command
    base: str
    head: str = "HEAD"
    build: Command | None = None
    setup: Command | None = None
    copy: tuple[str, ...] = ()
    skip: tuple[str, ...] = ()
    default_skips: bool = True
    context: int = 0
    jobs: int = 2
    baseline_runs: int = 2
    timeout: float | None = None
    broken_exit: tuple[int, ...] = ()
    max_hunks: int = 500
    cache: Path | None = None
    list_only: bool = False


@dataclass(frozen=True)
class Verdict:
    unit: Unit
    status: str
    reason: str
    seconds: float = 0.0
    cached: bool = False
    together_with: tuple[int, ...] = ()


@dataclass
class Report:
    options: Options
    base: str
    head: str
    dirty: bool
    units: list[Unit]
    skipped: list[tuple[str, str]]
    baseline_seconds: list[float] = field(default_factory=list)
    verdicts: list[Verdict] = field(default_factory=list)

    def count(self, status: str) -> int:
        return sum(v.status == status for v in self.verdicts)


@dataclass(frozen=True)
class Outcome:
    status: str  # pass, fail, broken (the build failed), stopped (no result)
    reason: str
    seconds: float = 0.0
    cached: bool = False
    tail: str = ""


class Cache:
    """One small JSON file per tried tree. Holds results, never test output.

    `put` only holds a result back. `keep` writes what is held, after a check has shown that the
    environment was still sound.
    """

    def __init__(self, folder: Path | None, scope: object) -> None:
        self.folder = folder
        self.scope = json.dumps(scope, sort_keys=True)
        self.pending: dict[str, Outcome] = {}

    def _file(self, tree: str) -> Path | None:
        name = hashlib.sha256(f"{self.scope}\0{tree}".encode("utf-8", "replace")).hexdigest()
        return self.folder / name[:2] / f"{name}.json" if self.folder else None

    def get(self, tree: str) -> Outcome | None:
        if tree in self.pending:
            return self.pending[tree]
        file = self._file(tree)
        try:
            data = json.loads(file.read_text("utf-8")) if file else None
            if data is None or data["status"] not in ("pass", "fail", "broken"):
                return None
            return Outcome(data["status"], str(data["reason"]), float(data["seconds"]), True)
        except (OSError, ValueError, KeyError, TypeError):
            return None  # absent or damaged: run it again

    def put(self, tree: str, outcome: Outcome) -> None:
        self.pending[tree] = outcome

    def keep(self) -> None:
        for tree, outcome in self.pending.items():
            self._write(tree, outcome)
        self.pending.clear()

    def _write(self, tree: str, outcome: Outcome) -> None:
        file = self._file(tree)
        if file is None or outcome.status == "stopped":
            return
        try:
            file.parent.mkdir(parents=True, exist_ok=True)
            part = file.with_suffix(f".{uuid.uuid4().hex}")
            part.write_text(
                json.dumps(
                    {
                        "status": outcome.status,
                        "reason": outcome.reason,
                        "seconds": outcome.seconds,
                    }
                ),
                "utf-8",
            )
            part.replace(file)
        except OSError as error:
            print(f"unhunk: cannot write the cache ({error}); continuing.", file=sys.stderr)
            self.folder = None


def default_cache() -> Path:
    name = "LOCALAPPDATA" if os.name == "nt" else "XDG_CACHE_HOME"
    root = Path(os.environ.get(name, ""))
    if not root.is_absolute():  # the XDG specification says to ignore a relative path
        root = Path.home() / ("AppData/Local" if os.name == "nt" else ".cache")
    return root / "unhunk"


def collect(
    space: Workspace, base: str, head: str, options: Options
) -> tuple[list[Unit], list[tuple[str, str]]]:
    """List the units to try and, with a reason each, what is left out."""
    globs = options.skip + (DEFAULT_SKIPS if options.default_skips else ())
    units: list[Unit] = []
    skipped: list[tuple[str, str]] = []
    for entry in space.entries(base, head):
        if matches(entry.new_path, globs) and matches(entry.old_path, globs):
            skipped.append((entry.new_path, "matches a skip glob"))
            continue
        if "160000" in (entry.old_mode, entry.new_mode):
            skipped.append((entry.new_path, "submodule: not checked out in the copy"))
            continue
        for unit in units_of(entry, space.ranges(entry, options.context)):
            if unit.kind == "mode" and os.name == "nt":
                skipped.append((unit.where, "Windows files have no executable bit to revert"))
            elif only_formatting(unit):
                skipped.append((unit.where, "only comments or layout"))
            else:
                units.append(
                    Unit(
                        len(units) + 1,
                        entry,
                        unit.kind,
                        unit.old_start,
                        unit.old_len,
                        unit.new_start,
                        unit.new_len,
                    )
                )
    if len(units) > options.max_hunks:
        raise UnhunkError(
            f"The change has {len(units)} hunks, more than --max-hunks {options.max_hunks}. "
            "Skip generated files with --skip, join neighbouring hunks with --context, "
            "or raise the limit."
        )
    return units, skipped


def shrink(units: Sequence[Unit], keep: Unit, builds: Callable[[list[Unit]], bool]) -> list[Unit]:
    """Find a set that contains `keep`, builds when all of it is reverted, and has no spare part.

    It is not always the smallest: it is one from which no single unit can be left out.

    `units` as a whole must build. Drops halves, then quarters, and so on, as in delta debugging.
    """
    group = [u for u in units if u != keep]
    size = max(1, len(group) // 2)
    while group:
        at, dropped = 0, False
        while at < len(group):
            smaller = group[:at] + group[at + size :]
            if builds([keep, *smaller]):
                group, dropped = smaller, True
            else:
                at += size
        if size == 1 and not dropped:
            break
        size = max(1, size // 2)
    return [keep, *group]


class Engine:
    def __init__(
        self,
        space: Workspace,
        head: str,
        options: Options,
        units: list[Unit],
        log: Callable[[str], None],
    ) -> None:
        self.space = space
        self.head = head
        self.options = options
        self.units = units
        self.log = log
        self.jobs = min(options.jobs, max(options.baseline_runs, len(units)))
        self.cancel = threading.Event()
        self.env = clean_env() | {"GIT_CEILING_DIRECTORIES": str(space.folder)}
        self.origins = [copy_origin(space.source, name) for name in options.copy]
        self.timeout = options.timeout or 600.0
        self.idle: queue.SimpleQueue[Path] = queue.SimpleQueue()
        self.cache = Cache(
            options.cache,
            [
                2,  # the format and meaning of an entry
                __version__,
                options.test,
                options.build,
                options.setup,
                options.copy,
                copy_digests(self.origins),
                options.broken_exit,
                space.source.prefix,
                sys.platform,
            ],
        )

    def _command(self, command: Command, copy: Path) -> Finished:
        return run(command, copy / self.space.source.prefix, self.env, self.timeout, self.cancel)

    def add_copy(self) -> Path:
        copy = self.space.add_copy()
        self.space.checkout(copy, self.head)
        for origin in self.origins:
            copy_into(self.space.source, origin, copy)
        if self.options.setup:
            done = self._command(self.options.setup, copy)
            if done.code != 0:
                what = done.problem or f"exit code {done.code}"
                raise UnhunkError(f"The setup command failed ({what}).\n{done.tail}")
        self.space.keep(copy)
        return copy

    def execute(self, tree: str, written: Iterable[str] = (), build_only: bool = False) -> Outcome:
        """Build and test one tree in a free copy."""
        copy = self.idle.get()
        try:
            if not self.space.checkout(copy, tree, written):
                # The last run deleted something that setup had made.
                self.space.discard(copy)
                copy = self.add_copy()
                self.space.checkout(copy, tree, written)
            seconds = 0.0
            if self.options.build:
                done = self._command(self.options.build, copy)
                seconds = done.seconds
                if done.code is None:
                    return Outcome("stopped", f"the build {done.problem}", seconds, tail=done.tail)
                if done.code:
                    reason = f"does not build (exit code {done.code})"
                    return Outcome("broken", reason, seconds, tail=done.tail)
            if build_only:
                return Outcome("pass", "builds", seconds)
            done = self._command(self.options.test, copy)
            seconds += done.seconds
            if done.code is None:
                return Outcome("stopped", f"the tests {done.problem}", seconds, tail=done.tail)
            if done.code == 0:
                return Outcome("pass", "tests still pass", seconds, tail=done.tail)
            if done.code == CANNOT_TEST or done.code in self.options.broken_exit:
                reason = f"exit code {done.code} means it cannot be tested"
                return Outcome("stopped", reason, seconds, tail=done.tail)
            return Outcome("fail", f"tests fail (exit code {done.code})", seconds, tail=done.tail)
        except (CannotStart, Blocked) as error:  # the program itself can be part of the change
            return Outcome("stopped", str(error))
        finally:
            self.idle.put(copy)

    def problem(self, units: list[Unit]) -> str:
        """Say why these units cannot be reverted without others, or return ""."""
        edits = revert(units)
        reason = python_problem(edits, units)
        if reason:
            return reason
        paths = (self.space.head_paths - edits.removed) | edits.written.keys()
        for path in edits.written:
            parts = path.split("/")
            above = any("/".join(parts[:i]) in paths for i in range(1, len(parts)))
            if above or any(other.startswith(path + "/") for other in paths):
                return f"{path} cannot exist next to the rest of the change"
        return ""

    def attempt(self, units: list[Unit]) -> Outcome:
        reason = self.problem(units)
        if reason:
            return Outcome("broken", reason)
        edits = revert(units)
        tree = self.space.tree(edits)
        outcome = self.cache.get(tree)
        if outcome is None:
            outcome = self.execute(tree, edits.written)
            self.cache.put(tree, outcome)
        doubt = deleted_python_problem(units) if outcome.status == "fail" else None
        return replace(outcome, status="stopped", reason=doubt) if doubt else outcome

    def judge(self, unit: Unit) -> Verdict:
        outcome = self.attempt([unit])
        if outcome.status == "broken":
            return self.judge_group(unit, outcome)
        return self.verdict(unit, outcome)

    def judge_group(self, unit: Unit, alone: Outcome) -> Verdict:
        """The unit cannot be reverted alone: find what has to go with it, and test that."""
        left = GROUP_BUILDS

        def builds(units: list[Unit]) -> bool:
            nonlocal left
            if self.problem(units):
                return False
            if not self.options.build:
                return True
            if left <= 0:
                return False
            left -= 1
            edits = revert(units)
            tree = self.space.tree(edits)
            return self.execute(tree, edits.written, build_only=True).status == "pass"

        if len(self.units) < 2 or not builds(self.units):
            return Verdict(unit, INCONCLUSIVE, alone.reason, alone.seconds, alone.cached)
        group = shrink(self.units, unit, builds)
        outcome = self.attempt(group)
        if outcome.status == "fail" and self.attempt(group[1:]).status == "fail":
            # The partners alone make the tests fail, so this says nothing about the unit.
            reason = "the tests already fail without the hunks it had to be reverted with"
            outcome = replace(outcome, status="stopped", reason=reason)
        return self.verdict(unit, outcome, tuple(sorted(u.id for u in group[1:])))

    def verdict(self, unit: Unit, outcome: Outcome, others: tuple[int, ...] = ()) -> Verdict:
        status = {"pass": UNPROVEN, "fail": COVERED}.get(outcome.status, INCONCLUSIVE)
        return Verdict(unit, status, outcome.reason, outcome.seconds, outcome.cached, others)

    def gather[T](
        self, pool: ThreadPoolExecutor, jobs: list[Callable[[], T]], done: Callable[[T], None]
    ) -> None:
        """Run jobs in the pool; stop everything on the first error or on Ctrl+C."""
        waiting: set[Future[T]] = {pool.submit(job) for job in jobs}
        try:
            while waiting:
                # A timeout, because Windows does not deliver Ctrl+C to a thread that blocks.
                finished, waiting = wait(waiting, timeout=0.2, return_when=FIRST_COMPLETED)
                for future in finished:
                    done(future.result())
        except BaseException:
            self.cancel.set()
            pool.shutdown(wait=True, cancel_futures=True)
            raise

    def baseline(self, pool: ThreadPoolExecutor, report: Report) -> None:
        """Run the unchanged head on all workers at once, so that a clash between them shows."""
        runs = max(self.options.baseline_runs, self.jobs)
        outcomes: list[Outcome] = []
        self.gather(pool, [lambda: self.execute(self.head)] * runs, outcomes.append)
        bad = [o for o in outcomes if o.status != "pass"]
        if bad:
            red = len(bad) == runs
            say = "is red" if red else "is flaky"
            advice = self.red_advice() if red else self.flaky_advice()
            raise UnhunkError(
                f"The baseline {say}: {len(bad)} of {runs} runs of the unchanged head did not "
                f"pass ({bad[0].reason}). Nothing was tested. {advice}\n"
                f"--- last output ---\n{bad[0].tail.strip()}"
            )
        report.baseline_seconds = [o.seconds for o in outcomes]
        if self.options.timeout is None:
            self.timeout = 10 + 5 * max(report.baseline_seconds)

    def red_advice(self) -> str:
        root = self.space.source.cwd
        if (root / "node_modules").is_dir() and not (self.options.copy or self.options.setup):
            return (
                "The copy holds only committed files, so not your node_modules: "
                'try --setup "npm ci" or --copy node_modules.'
            )
        return "The copy holds only committed files; use --setup or --copy for anything else."

    def flaky_advice(self) -> str:
        if self.jobs > 1:
            return (
                f"{self.jobs} copies ran at the same time and may share a port, a file "
                "or a database: try --jobs 1."
            )
        return "A flaky suite cannot tell a noticed hunk from bad luck: fix it first."

    def run(self, report: Report) -> None:
        for _ in range(self.jobs):
            self.idle.put(self.add_copy())
        with ThreadPoolExecutor(self.jobs) as pool:
            self.baseline(pool, report)
            runs = len(report.baseline_seconds)
            self.log(f"baseline green, {runs} of {runs} runs, {report.baseline_seconds[0]:.1f} s")

            def record(verdict: Verdict) -> None:
                report.verdicts.append(verdict)
                total, note = len(self.units), ", cached" if verdict.cached else ""
                self.log(
                    f"[{len(report.verdicts)}/{total}] {verdict.status:<12} "
                    f"#{verdict.unit.id} {verdict.unit.where} ({verdict.seconds:.1f} s{note})"
                )

            size = HUNKS_PER_CHECK * self.jobs
            for at in range(0, len(self.units), size):
                batch = self.units[at : at + size]
                self.gather(pool, [lambda u=u: self.judge(u) for u in batch], record)  # type: ignore[misc]
                if self.cache.pending:
                    self.check(pool)
                    self.cache.keep()
        report.verdicts.sort(key=lambda v: v.unit.id)

    def check(self, pool: ThreadPoolExecutor) -> None:
        """Test the unchanged head again: only then do the failures before it mean anything."""
        last: list[Outcome] = []
        self.gather(pool, [lambda: self.execute(self.head)], last.append)
        if last[0].status != "pass":
            raise UnhunkError(
                "The unchanged head passed at the start and does not pass any more "
                f"({last[0].reason}), so the failures in between prove nothing and were not kept. "
                "Look for state outside the repository.\n"
                f"--- last output ---\n{last[0].tail.strip()}"
            )


def analyse(cwd: Path, options: Options, log: Callable[[str], None]) -> Report:
    source = Source(cwd)
    base, head = source.commit(options.base), source.commit(options.head)
    if options.cache and not options.list_only and source.owns(options.cache):
        raise UnhunkError(
            f"The cache directory {options.cache} is inside your checkout, where unhunk must not "
            "write. Set LOCALAPPDATA (Windows) or XDG_CACHE_HOME to another place, or use "
            "--no-cache."
        )
    dirty = options.head == "HEAD" and source.dirty()
    with workspace(source) as space:
        fork = space.merge_base(base, head)
        units, skipped = collect(space, fork, head, options)
        report = Report(options, fork, head, dirty, units, skipped)
        if not options.list_only and units:
            space.use_head(head)
            engine = Engine(space, head, options, units, log)
            try:
                engine.run(report)
            except (KeyboardInterrupt, Cancelled):
                log(
                    f"stopped: {len(report.verdicts)} of {len(units)} hunks were done"
                    + (
                        ". Run the same command to go on from the last check."
                        if options.cache
                        else "."
                    )
                )
                raise KeyboardInterrupt from None
        return report
