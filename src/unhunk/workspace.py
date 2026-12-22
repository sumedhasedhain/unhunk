"""A throwaway repository next to nothing the user owns.

`git worktree add` in the user's repository would share its refs, stash and configuration with
whatever the tests do. So unhunk makes a private repository in the temp directory which borrows
the user's objects (objects/info/alternates), and checks files out from there into copies.

The tests can do anything to a copy. Therefore git is never run on one as the tests left it: first
everything that unhunk did not put there is deleted without following links, and git is always
told its directory and its work tree. Each copy has a `.git` of its own, for tests that call git.
It is replaced before every run and unhunk itself never reads it.
"""

import contextlib
import functools
import itertools
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterable, Iterator
from pathlib import Path

from unhunk.changes import Edits, Entry, Range, parse_ranges, splittable
from unhunk.errors import UnhunkError
from unhunk.files import digest, is_link, is_real, remove, scan, wipe
from unhunk.process import NEW_GROUP, NEW_SESSION, on_path

STOP_SIGNALS = [
    getattr(signal, name)
    for name in ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP")
    if hasattr(signal, name)
]

# Checkout has to produce the same bytes as in the user's repository.
_CONFIG = r"^(core\.(autocrlf|eol|safecrlf|symlinks|filemode|longpaths|attributesfile)|filter\..*)$"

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
    # Not git's, but they too can lead back to the checkout.
    "OLDPWD",
    "PWD",
}


def clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() not in _GIT_LOCATION}
    # Bytecode is validated by mtime and size, so a quick same-size revert could go unseen.
    # It also keeps an interpreter that lives in the user's checkout from writing there.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


@functools.cache
def git_program(cwd: Path) -> str:
    """The git on PATH, but never one that the repository under review brings along."""
    here = cwd.resolve()
    tops = [folder for folder in (here, *here.parents) if os.path.lexists(folder / ".git")]
    found = on_path("git", avoid=tops[0] if tops else None)
    if found is None:
        raise UnhunkError("git was not found on PATH. Install git 2.31 or newer.")
    return found


def git(
    *args: str, cwd: Path, stdin: bytes = b"", env: dict[str, str] | None = None, program: str = ""
) -> bytes:
    command = [
        program or git_program(cwd),
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "core.fsmonitor=false",
        *args,
    ]
    extra = {
        "GIT_OPTIONAL_LOCKS": "0",  # or `git status` would rewrite the user's index
        "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",  # in a partial clone, fail instead of downloading
        "GIT_DEFAULT_REF_FORMAT": "files",
        "LC_ALL": "C",
    }
    done = subprocess.run(
        command,
        cwd=cwd,
        input=stdin,
        capture_output=True,
        check=False,
        env=clean_env() | extra | (env or {}),
        creationflags=NEW_GROUP,
        start_new_session=NEW_SESSION,
    )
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


class Source:
    """The user's repository. Every command here only reads."""

    def __init__(self, cwd: Path) -> None:
        try:
            top = git("rev-parse", "--show-toplevel", "--show-prefix", cwd=cwd)
        except UnhunkError as error:
            raise UnhunkError(f"{cwd} is not inside a git checkout ({error})") from None
        root, self.prefix = text(top).split("\n")[:2]
        self.root = Path(root).resolve()
        self.cwd = cwd
        names = ("objects", "shallow", "info/attributes")
        asked = [part for name in names for part in ("--git-path", name)]
        out = self.git(
            "rev-parse",
            "--show-object-format",
            "--path-format=absolute",
            "--git-dir",
            "--git-common-dir",
            *asked,
        )
        self.object_format, *paths = text(out).rstrip("\n").split("\n")
        self.git_dir, self.common_dir, self.objects, self.shallow, self.attributes = map(
            Path, paths
        )
        # Also the other checkouts of the repository: a copy must not end up in any of them.
        listed = self.git("worktree", "list", "--porcelain").splitlines()
        places = [Path(text(x[9:])) for x in listed if x.startswith(b"worktree ")]
        places += [self.root, self.git_dir, self.common_dir]
        self._places = [place.resolve() for place in places]
        try:
            out = self.git("config", "-z", "--get-regexp", _CONFIG)
        except UnhunkError:  # exit code 1: none are set
            out = b""
        self.settings = []
        for item in out.split(b"\0")[:-1]:
            key, equals, value = text(item).partition("\n")
            self.settings.append((key, value if equals else "true"))  # a bare key means true

    def git(self, *args: str) -> bytes:
        return git(*args, cwd=self.root)

    def commit(self, ref: str) -> str:
        try:
            out = self.git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
        except UnhunkError:
            raise UnhunkError(
                f"{ref!r} is not a commit here. Check the name, or fetch it first."
            ) from None
        return out.decode().strip()

    def owns(self, path: Path) -> bool:
        """Whether a path is inside any checkout of this repository or its git directory."""
        resolved = path.resolve()
        return any(resolved.is_relative_to(place) for place in self._places)

    def dirty(self) -> bool:
        """Whether there is uncommitted work. The user's filter programs are not run for this.

        Without its filter a file that was touched but not changed can count as changed.
        """
        filters = {k.rpartition(".")[0] for k, _ in self.settings if k.startswith("filter.")}
        off = [
            (f"{name}.{key}", value)
            for name in sorted(filters)
            for key, value in (
                ("clean", ""),
                ("smudge", ""),
                ("process", ""),
                ("required", "false"),
            )
        ]
        env = {"GIT_CONFIG_COUNT": str(len(off))}
        for at, (key, value) in enumerate(off):
            env |= {f"GIT_CONFIG_KEY_{at}": key, f"GIT_CONFIG_VALUE_{at}": value}
        out = git(
            "status",
            "--porcelain",
            "--untracked-files=normal",
            "--ignore-submodules=dirty",
            cwd=self.root,
            env=env,
        )
        return bool(out)


class Blocked(Exception):
    """Files made by --setup or --copy are where the reverted change has to go."""


class Workspace:
    """The private repository and the copies made from it. Use through `workspace()`."""

    def __init__(self, source: Source, folder: Path) -> None:
        self.source = source
        self.folder = folder
        self.repo = folder / "repo"
        self.template = folder / "template"  # what becomes .git in a copy
        self._program = git_program(source.cwd)
        self._names = itertools.count()
        self._shas: dict[Entry, tuple[str, str]] = {}
        self._kept: dict[Path, dict[str, str]] = {}
        self._sha_length = 64 if source.object_format == "sha256" else 40
        self.repo.mkdir()
        self.git("init", "-q", "--template=", f"--object-format={source.object_format}", ".")
        dot_git = self.repo / ".git"
        info = dot_git / "objects/info"
        info.mkdir(exist_ok=True)
        borrowed = raw(source.objects.as_posix()) + b"\n"
        (info / "alternates").write_bytes(borrowed)
        (dot_git / "info").mkdir(exist_ok=True)
        for file, name in ((source.shallow, "shallow"), (source.attributes, "info/attributes")):
            if file.is_file():
                shutil.copyfile(file, dot_git / name)
        # Branches and tags, for tests that call `git describe`. Copies: nothing leads back.
        refs = source.git(
            "for-each-ref",
            "--format=%(objectname) %(refname)",
            "refs/heads",
            "refs/tags",
            "refs/remotes",
        )
        (dot_git / "packed-refs").write_bytes(refs)
        pairs = [
            *source.settings,
            ("core.hooksPath", os.devnull),
            ("core.fsmonitor", "false"),
            ("core.longpaths", "true"),
            ("core.splitIndex", "false"),
            ("core.untrackedCache", "false"),
            ("gc.auto", "0"),
            ("maintenance.auto", "false"),
        ]
        with (dot_git / "config").open("ab") as config:  # one write instead of a process per key
            config.write(raw("".join(config_lines(key, value) for key, value in pairs)))
        shutil.copytree(dot_git, self.template)
        (self.template / "objects/info/alternates").write_bytes(
            borrowed + raw((dot_git / "objects").as_posix()) + b"\n"
        )

    def git(
        self,
        *args: str,
        stdin: bytes = b"",
        index: Path | None = None,
        work_tree: Path | None = None,
    ) -> bytes:
        env = {
            "GIT_CEILING_DIRECTORIES": str(self.folder),
            "GIT_DIR": str(self.repo / ".git"),
            "GIT_WORK_TREE": str(work_tree or self.repo),
        }
        if index:
            env["GIT_INDEX_FILE"] = str(index)
        return git(*args, cwd=self.repo, stdin=stdin, env=env, program=self._program)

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

    def use_head(self, commit: str) -> None:
        """Set the commit that copies are made of."""
        self.git("read-tree", commit, index=self.folder / "index-head")
        (self.template / "HEAD").write_text(commit + "\n")
        out = self.git("ls-tree", "-r", "-z", "--name-only", commit)
        self.head_paths = frozenset(text(name) for name in out.split(b"\0") if name)
        self._head_folders = frozenset(f for name in self.head_paths for f in _parents(name))

    def tree(self, edits: Edits) -> str:
        """Write the head tree with the edits applied. Never touches a copy."""
        index = self.folder / f"index-{next(self._names)}"
        shutil.copyfile(self.folder / "index-head", index)
        null = "0" * self._sha_length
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

    def add_copy(self) -> Path:
        path = self.folder / f"w{next(self._names)}"
        path.mkdir()
        self._kept[path] = {}
        return path

    def keep(self, copy: Path) -> None:
        """Remember what setup and --copy put there, so that `checkout` leaves it in place."""
        self._check(copy)
        found = {name: kind for name, kind in scan(copy) if name.partition("/")[0] != ".git"}
        kept = {n: k for n, k in found.items() if n not in self.head_paths | self._head_folders}
        kept |= {folder: found[folder] for name in kept for folder in _parents(name)}
        # A folder of the repository that is a link now: git would write through it.
        kept |= {n: k for n, k in found.items() if n in self._head_folders and k != "dir"}
        self._kept[copy] = kept
        blocker = self._blocker(copy, self.head_paths)
        if blocker:
            raise UnhunkError(
                f"--setup or --copy put {blocker} where the repository has files of its own."
            )

    def _blocker(self, copy: Path, paths: Iterable[str]) -> str | None:
        """Find something kept that git would have to replace or write through."""
        kept = {name.casefold(): (name, kind) for name, kind in self._kept[copy].items()}
        if not kept:
            return None
        for path in paths:
            for place in (path, *_parents(path)):
                name, kind = kept.get(place.casefold(), ("", "dir"))
                if kind != "dir" or (name and place == path):
                    return name
        return None

    def _check(self, copy: Path) -> None:
        """Stop unless these are still the folders unhunk made, in the place it made them."""
        for path in (copy, self.repo / ".git/objects", self.template, self.folder / "index-head"):
            if not is_real(path):
                raise UnhunkError(
                    f"The commands moved or replaced {path}, which unhunk works in. Nothing more "
                    "was written there."
                )

    def checkout(self, copy: Path, tree: str, written: Iterable[str] = ()) -> bool:
        """Make the copy hold exactly `tree` and what `keep` remembered.

        Returns False when some of the latter is gone, so that the copy has to be made again.
        """
        self._check(copy)
        if not wipe(copy, self._kept[copy]):
            return False
        blocker = self._blocker(copy, written)
        if blocker:
            raise Blocked(f"--setup or --copy put {blocker} where the reverted files belong")
        # All files are written again, so attributes and timestamps are right for this tree.
        index = self.folder / f"index-{copy.name}"
        index.unlink(missing_ok=True)
        self.git("read-tree", "--reset", "-u", tree, index=index, work_tree=copy)
        shutil.copytree(self.template, copy / ".git")
        shutil.copy2(index, copy / ".git/index")
        (copy / self.source.prefix).mkdir(parents=True, exist_ok=True)
        return True

    def discard(self, copy: Path) -> None:
        self._check(copy)
        if not remove(copy):
            raise UnhunkError(f"Could not delete {copy}: a program may still be using it.")


def _parents(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def copy_origin(source: Source, name: str) -> Path:
    """Check a --copy path and return it as an absolute one."""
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
        absolute = not link.is_symlink() or Path(os.readlink(link)).is_absolute()
        if absolute or not target.is_relative_to(source.root):
            raise UnhunkError(
                f"--copy {name}: {link} is a link that would lead the tests out of the copy, "
                "possibly into your checkout. Install into the copy with --setup instead."
            )
    return origin


def copy_into(source: Source, origin: Path, copy: Path) -> None:
    """Copy an untracked path, such as node_modules, from the checkout into a copy."""
    destination = copy / origin.relative_to(source.root)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if origin.is_dir() and not is_link(origin):
        shutil.copytree(origin, destination, symlinks=True)
    else:
        shutil.copy2(origin, destination, follow_symlinks=False)


def copy_digests(origins: Iterable[Path]) -> list[str]:
    return [digest(origin) for origin in origins]


def _links(path: Path) -> Iterator[Path]:
    if is_link(path):
        yield path
    elif path.is_dir():
        for child in path.iterdir():
            yield from _links(child)


@contextlib.contextmanager
def workspace(source: Source) -> Iterator[Workspace]:
    """Create the workspace, and delete it however the block ends."""
    temp = Path(tempfile.gettempdir()).resolve()
    if source.owns(temp):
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
            if os.path.lexists(folder) and not remove(folder):
                print(f"unhunk: could not delete {folder}; delete it by hand.", file=sys.stderr)
        finally:
            for number, handler in before.items():
                signal.signal(number, handler)
