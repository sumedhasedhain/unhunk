"""Running commands so that a timeout or Ctrl+C takes the whole process tree with it."""

import contextlib
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from unhunk.errors import UnhunkError

OUTPUT_LIMIT = 50_000_000
TAIL = 4000

Command = list[str] | str  # a string is a shell command line

# A group of its own keeps the terminal's Ctrl+C away from children: unhunk ends them itself.
if sys.platform == "win32":
    OWN_GROUP: dict[str, Any] = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
else:
    OWN_GROUP = {"start_new_session": True}


class Cancelled(Exception):
    pass


class CannotStart(UnhunkError):
    pass


@dataclass(frozen=True)
class Finished:
    code: int | None  # None: it was stopped, and `problem` says why
    seconds: float
    tail: str
    problem: str = ""


def split_command(text: str) -> list[str]:
    """shlex.split, except that a backslash is an ordinary character on Windows."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if os.name == "nt":
        lexer.escape = ""
    try:
        return list(lexer)
    except ValueError as error:
        raise UnhunkError(f"Cannot read the command {text!r}: {error}.") from None


def resolve(argv: list[str], cwd: Path) -> list[str]:
    """Find the program: on PATH, or relative to the copy, never relative to the checkout."""
    name = argv[0]
    if Path(name).is_absolute():
        found = shutil.which(name)
    elif "/" in name or (os.name == "nt" and "\\" in name):
        found = shutil.which(str(cwd / name))
    else:
        # An explicit path stops Windows from looking in the current directory first.
        found = next(
            (
                hit
                for folder in os.get_exec_path()
                if Path(folder).is_absolute() and (hit := shutil.which(str(Path(folder) / name)))
            ),
            None,
        )
    if found is None:
        raise CannotStart(
            f"Cannot find an executable program {name!r}. The command runs in a clean copy of the "
            "repository, which has no untracked files: use a program on PATH or an absolute path. "
            "For shell syntax or shell built-ins add --shell."
        )
    return [found, *argv[1:]]


def kill_tree(process: subprocess.Popen[bytes]) -> None:
    if sys.platform == "win32":
        if process.poll() is None:
            taskkill = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32/taskkill.exe"
            subprocess.run(
                [str(taskkill), "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                check=False,
            )
            process.kill()
    else:
        # Also reached after a normal exit, to end anything left running in the background.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def run(
    command: Command, cwd: Path, env: dict[str, str], timeout: float, cancel: threading.Event
) -> Finished:
    """Run one command to its end, its timeout, its output limit or cancellation."""
    if cancel.is_set():
        raise Cancelled
    cwd.mkdir(parents=True, exist_ok=True)
    argv = command if isinstance(command, str) else resolve(command, cwd)
    started = time.monotonic()
    # A file, not a pipe: a background process that keeps a pipe open would hang the reader.
    with tempfile.TemporaryFile() as output:
        try:
            process = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                shell=isinstance(command, str),  # only with --shell
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                **OWN_GROUP,
            )
        except OSError as error:
            raise CannotStart(f"Cannot start {command!r}: {error.strerror or error}.") from error
        problem = ""
        try:
            while True:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(0.1)
                    break
                if cancel.is_set():
                    raise Cancelled
                if time.monotonic() - started > timeout:
                    problem = f"timed out after {timeout:.0f} s"
                    break
                if os.fstat(output.fileno()).st_size > OUTPUT_LIMIT:
                    problem = f"printed more than {OUTPUT_LIMIT // 1_000_000} MB"
                    break
        finally:
            kill_tree(process)
        size = output.seek(0, os.SEEK_END)
        output.seek(max(0, size - TAIL))
        tail = output.read().decode("utf-8", "replace")
    code = None if problem else process.returncode
    return Finished(code, time.monotonic() - started, tail, problem)
