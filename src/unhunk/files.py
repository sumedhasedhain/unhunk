"""File operations that never follow a link out of the folder they were given."""

import contextlib
import hashlib
import os
import shutil
import stat
import sys
import time
from collections.abc import Iterator
from pathlib import Path

# Windows marks every reparse point that stands for another path, junctions included.
_NAME_SURROGATE = 0x20000000


def is_link(path: str | Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    tag: int = getattr(info, "st_reparse_tag", 0)
    return stat.S_ISLNK(info.st_mode) or bool(tag & _NAME_SURROGATE)


def is_real(path: Path) -> bool:
    """True when neither `path` nor any folder above it has become a link."""
    return os.path.lexists(path) and os.path.realpath(path) == str(path)


def _kind(entry: os.DirEntry[str]) -> str:
    if is_link(entry.path):
        return f"link {os.readlink(entry.path)}"
    return "dir" if entry.is_dir(follow_symlinks=False) else "file"


def scan(folder: Path, prefix: str = "") -> Iterator[tuple[str, str]]:
    """Yield (relative path, kind) below a folder. A kind is dir, file or 'link <target>'."""
    with os.scandir(folder) as entries:
        for entry in entries:
            kind = _kind(entry)
            yield prefix + entry.name, kind
            if kind == "dir":
                yield from scan(Path(entry.path), prefix + entry.name + "/")


def _unlock(folder: str) -> None:
    """Make a tree deletable. Never changes a file that can also be reached from elsewhere."""
    if sys.platform != "win32":
        os.chmod(folder, stat.S_IRWXU)  # deleting needs a writable folder, not a writable file
    with os.scandir(folder) as entries:
        for entry in entries:
            if is_link(entry.path):
                continue
            if entry.is_dir(follow_symlinks=False):
                _unlock(entry.path)
            elif sys.platform == "win32":
                info = os.lstat(entry.path)  # Windows refuses to delete a read-only file
                if not info.st_mode & stat.S_IWRITE and info.st_nlink == 1:
                    os.chmod(entry.path, stat.S_IWRITE)


def remove(path: Path) -> bool:
    """Delete a file, a link (not its target) or a folder. Returns whether it is gone."""
    target = path
    if sys.platform == "win32" and not str(path).startswith("\\\\?\\"):
        target = Path(f"\\\\?\\{path}")
    for attempt in range(8):
        if attempt:
            time.sleep(0.25)  # a process that was just ended can hold files for a moment
        with contextlib.suppress(OSError):
            if is_link(target) or not target.is_dir():
                if sys.platform == "win32" and not is_link(target):
                    info = os.lstat(target)
                    if info.st_nlink == 1:
                        os.chmod(target, stat.S_IWRITE)
                os.unlink(target)
            else:
                _unlock(str(target))
                shutil.rmtree(target)  # does not follow links or junctions
        if not os.path.lexists(target):
            return True
    return False


def wipe(folder: Path, keep: dict[str, str]) -> bool:
    """Delete everything in a folder that is not in `keep`, as `scan` describes it.

    Returns False when something in `keep` is missing or something else could not be deleted.
    """
    found = 0
    gone = True

    def visit(place: Path, prefix: str) -> None:
        nonlocal found, gone
        with os.scandir(place) as entries:
            children = list(entries)
        for entry in children:
            name = prefix + entry.name
            if name not in keep or _kind(entry) != keep[name]:
                gone &= remove(Path(entry.path))
                continue
            found += 1
            if keep[name] == "dir":
                visit(Path(entry.path), name + "/")

    visit(folder, "")
    return gone and found == len(keep)


def digest(path: Path) -> str:
    """A hash of names and contents below a path, without following links."""
    total = hashlib.sha256()

    def add(name: str, file: Path) -> None:
        total.update(f"{name}\0".encode("utf-8", "surrogatepass"))
        if is_link(file):
            total.update(os.readlink(file).encode("utf-8", "surrogatepass"))
        elif file.is_file():
            with file.open("rb") as stream:
                total.update(hashlib.file_digest(stream, "sha256").digest())

    add("", path)
    if path.is_dir() and not is_link(path):
        for name, _ in sorted(scan(path)):
            add(name, path / name)
    return total.hexdigest()
