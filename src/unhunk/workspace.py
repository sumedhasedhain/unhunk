"""A throwaway repository next to nothing the user owns.

`git worktree add` in the user's repository would share its refs, stash and configuration with
whatever the tests do. So unhunk makes a private repository in the temp directory which borrows
the user's objects read-only (objects/info/alternates), and adds its worktrees to that one.
The user's repository only ever sees commands that read.
"""

import contextlib
import itertools
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from unhunk.changes import Edits, Entry, Range, parse_ranges, splittable
from unhunk.errors import UnhunkError
from unhunk.process import OWN_GROUP

STOP_SIGNALS = [
    getattr(signal, name)
    for name in ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP")
    if hasattr(signal, name)
]

# Checkout has to produce the same bytes as in the user's repository.
_CONFIG = r"^(core\.(autocrlf|eol|safecrlf|symlinks|filemode|longpaths)|filter\..*)$"

# Variables that would point git at some repository; set, for example, inside a git hook.
_GIT_LOCATION = {
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CEILING_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_DIFF_OPTS",
    "GIT_DIR",
    "GIT_EXTERNAL_DIFF",
    "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_INTERNAL_SUPER_PREFIX",
    "GIT_NAMESPACE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_QUARANTINE_PATH",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
}


def clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() not in _GIT_LOCATION}
    # Bytecode is validated by mtime and size, so a quick same-size revert could go unseen.
    # It also keeps an interpreter that lives in the user's checkout from writing there.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def git(
    *args: str, cwd: Path, stdin: bytes | None = None, env: dict[str, str] | None = None
) -> bytes:
    command = ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", *args]
    extra = {
        "GIT_OPTIONAL_LOCKS": "0",  # or `git status` would rewrite the user's index
        "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",  # in a partial clone, fail instead of downloading
        "GIT_DEFAULT_REF_FORMAT": "files",
        "LC_ALL": "C",
    }
    source: dict[str, Any] = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
    try:
        done: subprocess.CompletedProcess[bytes] = subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            check=False,
            env=clean_env() | extra | (env or {}),
            **source,
            **OWN_GROUP,
        )
    except FileNotFoundError:
        raise UnhunkError("git was not found on PATH. Install git 2.31 or newer.") from None
    if done.returncode:
        raise UnhunkError(
            f"git {args[0]} failed: {done.stderr.decode('utf-8', 'replace').strip()[-1000:]}"
        )
    return done.stdout


def config_lines(key: str, value: str) -> str:
    """One setting in git's configuration syntax. `key` is section[.subsection].name."""

    def quote(part: str) -> str:
        return '"' + part.replace("\\", "\\\\").replace('"', '\\"') + '"'

    section, _, rest = key.partition(".")
    subsection, _, name = rest.rpartition(".")
    head = f"{section} {quote(subsection)}" if subsection else section
    return f"[{head}]\n\t{name} = {quote(value).replace('\n', '\\n')}\n"


def text(data: bytes) -> str:
    return data.decode("utf-8", "surrogateescape")


def raw(data: str) -> bytes:
    return data.encode("utf-8", "surrogateescape")


def remove_tree(path: Path) -> None:
    """Delete a directory that this process created. rmtree does not follow links or junctions."""

    def retry(function: Callable[..., Any], name: str, _: BaseException) -> None:
        # Git marks objects read-only, which Windows refuses to delete.
        with contextlib.suppress(OSError):
            os.chmod(name, stat.S_IRWXU)
            function(name)

    target = Path(f"\\\\?\\{path}") if sys.platform == "win32" else path
    for attempt in range(8):
        if attempt:
            time.sleep(0.25)  # a process that was just ended can hold files for a moment
        shutil.rmtree(target, onexc=retry)
        if not os.path.lexists(target):
            return
    print(f"unhunk: could not delete {path}; delete it by hand.", file=sys.stderr)


class Source:
    """The user's repository. Every command here only reads."""

    def __init__(self, cwd: Path) -> None:
        try:
            top = git("rev-parse", "--show-toplevel", cwd=cwd)
        except UnhunkError as error:
            raise UnhunkError(f"{cwd} is not inside a git checkout ({error})") from None
        self.root = Path(text(top).rstrip("\r\n")).resolve()
        self.cwd = cwd
        self.prefix = text(git("rev-parse", "--show-prefix", cwd=cwd)).rstrip("\r\n")

    def git(self, *args: str) -> bytes:
        return git(*args, cwd=self.root)

    def path(self, name: str) -> Path:
        out = self.git("rev-parse", "--path-format=absolute", "--git-path", name)
        return Path(text(out).rstrip("\r\n"))

    def commit(self, ref: str) -> str:
        try:
            out = self.git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
        except UnhunkError:
            raise UnhunkError(
                f"{ref!r} is not a commit here. Check the name, or fetch it first."
            ) from None
        return out.decode().strip()

    def dirty(self) -> bool:
        return bool(self.git("status", "--porcelain", "--untracked-files=no"))


class Workspace:
    """The private repository and its worktrees. Use through `workspace()`."""

    def __init__(self, source: Source, folder: Path) -> None:
        self.source = source
        self.folder = folder
        self.repo = folder / "repo"
        self._names = itertools.count()
        self._base_index: dict[str, Path] = {}
        self._shas: dict[Entry, tuple[str, str]] = {}
        self._git_dirs: dict[Path, Path] = {}
        self._kept: dict[Path, list[str]] = {}
        source_format = source.git("rev-parse", "--show-object-format").decode().strip()
        self.repo.mkdir()
        git("init", "-q", "--template=", f"--object-format={source_format}", ".", cwd=self.repo)
        dot_git = self.repo / ".git"
        (dot_git / "objects/info").mkdir(exist_ok=True)
        (dot_git / "objects/info/alternates").write_bytes(
            raw(source.path("objects").as_posix()) + b"\n"
        )
        shallow = source.path("shallow")
        if shallow.is_file():
            shutil.copyfile(shallow, dot_git / "shallow")
        # Branches and tags, for tests that call `git describe`. Copies: nothing leads back.
        refs = source.git(
            "for-each-ref",
            "--format=%(objectname) %(refname)",
            "refs/heads",
            "refs/tags",
            "refs/remotes",
        )
        (dot_git / "packed-refs").write_bytes(refs)
        try:
            settings = source.git("config", "-z", "--get-regexp", _CONFIG)
        except UnhunkError:  # exit code 1: none are set
            settings = b""
        pairs = []
        for item in settings.split(b"\0")[:-1]:
            key, equals, value = text(item).partition("\n")
            pairs.append((key, value if equals else "true"))  # a bare key means true
        pairs += [
            ("core.hooksPath", os.devnull),
            ("core.longpaths", "true"),
            ("gc.auto", "0"),
            ("maintenance.auto", "false"),
        ]
        with (dot_git / "config").open("ab") as file:  # one write instead of a process per key
            file.write(raw("".join(config_lines(key, value) for key, value in pairs)))

    def git(self, *args: str, stdin: bytes | None = None, index: Path | None = None) -> bytes:
        env = {"GIT_INDEX_FILE": str(index)} if index else None
        return git(*args, cwd=self.repo, stdin=stdin, env=env)

    def merge_base(self, base: str, head: str) -> str:
        try:
            return self.git("merge-base", base, head).decode().strip()
        except UnhunkError:
            raise UnhunkError(
                "The base and the head have no common ancestor here. In a shallow clone, fetch "
                "the full history first (in GitHub Actions: fetch-depth: 0)."
            ) from None

    def blob(self, sha: str, mode: str) -> bytes:
        if mode in ("000000", "160000"):
            return b""
        return self.git("cat-file", "blob", sha)

    def entries(self, base: str, head: str) -> list[Entry]:
        out = self.git("diff-tree", "-r", "-z", "-M", "--raw", "--no-abbrev", base, head)
        fields = iter(out.split(b"\0"))
        found = []
        for meta in fields:
            if not meta:
                break
            old_mode, new_mode, old_sha, new_sha, status = meta.decode().lstrip(":").split()
            old_path = new_path = text(next(fields))
            if status[0] == "R":
                new_path = text(next(fields))
            old = self.blob(old_sha, old_mode)
            new = old if old_sha == new_sha else self.blob(new_sha, new_mode)
            entry = Entry(status[0], old_path, new_path, old_mode, new_mode, old, new)
            self._shas[entry] = (old_sha, new_sha)
            found.append(entry)
        return found

    def ranges(self, entry: Entry, context: int) -> list[Range]:
        if not splittable(entry) or entry.old == entry.new:
            return []
        diff = self.git(
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--text",
            "-U0",
            "--inter-hunk-context=0",
            *self._shas[entry],
        )
        return parse_ranges(diff, context)

    def store(self, data: bytes) -> str:
        return self.git("hash-object", "-w", "--stdin", stdin=data).decode().strip()

    def prepare_index(self, commit: str) -> None:
        path = self.folder / "index-head"
        self.git("read-tree", commit, index=path)
        self._base_index[commit] = path

    def tree(self, commit: str, edits: Edits) -> str:
        """Write the commit's tree with the edits applied. Never touches a worktree."""
        index = self.folder / f"index-{next(self._names)}"
        shutil.copyfile(self._base_index[commit], index)
        null = "0" * len(commit)
        lines = [raw(f"0 {null}\t{path}") for path in sorted(edits.removed - edits.written.keys())]
        lines += [
            raw(f"{mode} {self.store(data)}\t{path}")
            for path, (mode, data) in sorted(edits.written.items())
        ]
        self.git(
            "update-index",
            "-z",
            "--index-info",
            stdin=b"".join(x + b"\0" for x in lines),
            index=index,
        )
        tree = self.git("write-tree", index=index).decode().strip()
        index.unlink()
        return tree

    def paths(self, commit: str) -> frozenset[str]:
        out = self.git("ls-tree", "-r", "-z", "--name-only", commit)
        return frozenset(text(name) for name in out.split(b"\0") if name)

    def add_worktree(self, commit: str) -> Path:
        path = self.folder / f"w{next(self._names)}"
        self.git("worktree", "add", "-q", "--detach", str(path), commit)
        git_dir = git("rev-parse", "--absolute-git-dir", cwd=path)
        self._git_dirs[path] = Path(text(git_dir).rstrip("\r\n"))
        return path

    def keep_untracked(self, worktree: Path) -> None:
        """Remember what setup and --copy put there, so that `checkout` leaves it in place."""
        out = git("status", "--porcelain", "-z", "--ignored", "--no-renames", cwd=worktree)
        self._kept[worktree] = [text(x[3:]) for x in out.split(b"\0") if x[:2] in (b"??", b"!!")]

    def checkout(self, worktree: Path, commit: str, tree: str) -> None:
        """Make the worktree hold exactly `tree`, whatever the last test run left behind."""
        (self._git_dirs[worktree] / "index.lock").unlink(missing_ok=True)
        git("checkout", "-q", "-f", "--detach", commit, cwd=worktree)
        keep = [f"--exclude=/{_escape(path)}" for path in self._kept.get(worktree, [])]
        git("clean", "-ffdxq", *keep, cwd=worktree)
        git("read-tree", "--reset", "-u", tree, cwd=worktree)
        if git("ls-files", "--deleted", cwd=worktree):
            git("checkout-index", "-a", "-f", cwd=worktree)


def _escape(path: str) -> str:
    return "".join(f"\\{c}" if c in "\\*?[ !#" else c for c in path)


def copy_into(source: Source, name: str, worktree: Path) -> None:
    """Copy an untracked path, such as node_modules, from the checkout into a worktree."""
    origin = Path(os.path.normpath(source.cwd.resolve() / name))
    if origin == source.root or not origin.is_relative_to(source.root):
        raise UnhunkError(f"--copy {name}: the path must be inside the repository.")
    relative = origin.relative_to(source.root)
    if relative.parts[0].lower() == ".git":
        raise UnhunkError("--copy cannot copy .git.")
    if not os.path.lexists(origin):
        raise UnhunkError(f"--copy {name}: {origin} does not exist.")
    if source.git("ls-files", "-z", "--", f":(literal){relative.as_posix()}"):
        raise UnhunkError(f"--copy {name}: it holds tracked files, which are already in the copy.")
    for link in _links(origin):
        target = Path(os.path.normpath(link.parent / os.readlink(link)))
        absolute = link.is_junction() or Path(os.readlink(link)).is_absolute()
        if absolute or not target.is_relative_to(source.root):
            raise UnhunkError(
                f"--copy {name}: {link} is a link that would lead the tests out of the copy, "
                "possibly into your checkout. Install into the copy with --setup instead."
            )
    destination = worktree / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    if origin.is_dir() and not origin.is_symlink():
        shutil.copytree(origin, destination, symlinks=True)
    else:
        shutil.copy2(origin, destination, follow_symlinks=False)


def _links(path: Path) -> Iterator[Path]:
    if path.is_symlink() or path.is_junction():
        yield path
    elif path.is_dir():
        for child in path.iterdir():
            yield from _links(child)


@contextlib.contextmanager
def workspace(source: Source) -> Iterator[Workspace]:
    """Create the workspace, and delete it however the block ends."""
    temp = Path(tempfile.gettempdir()).resolve()
    if temp.is_relative_to(source.root):
        raise UnhunkError(
            f"The temporary directory {temp} is inside your checkout, where unhunk must not "
            "write. Point TMPDIR (TEMP on Windows) somewhere else."
        )
    folder = temp / f"unhunk-{uuid.uuid4().hex[:12]}"
    try:
        folder.mkdir(mode=0o700)
        yield Workspace(source, folder)
    finally:
        # A second Ctrl+C must not leave half of it behind.
        before = {number: signal.signal(number, signal.SIG_IGN) for number in STOP_SIGNALS}
        try:
            if folder.exists():
                remove_tree(folder)
        finally:
            for number, handler in before.items():
                signal.signal(number, handler)
