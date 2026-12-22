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

from unhunk.errors import UnhunkError

OUTPUT_LIMIT = 50_000_000
TAIL = 4000

Command = list[str] | str  # a string is a shell command line

# A group of its own keeps the terminal's Ctrl+C away from children: unhunk ends them itself.
NEW_GROUP = 0x200 if sys.platform == "win32" else 0  # CREATE_NEW_PROCESS_GROUP
NEW_SESSION = sys.platform != "win32"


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


def on_path(name: str, avoid: Path | None = None) -> str | None:
    """Find a program in the absolute folders of PATH, leaving out those below `avoid`.

    Naming each folder stops Windows from looking in the current directory first.
    """
    for folder in os.get_exec_path():
        place = Path(folder)
        if not place.is_absolute():
            continue
        hit = shutil.which(str(place / name))
        if hit and not (avoid and Path(hit).resolve().is_relative_to(avoid)):
            return hit
    return None


def resolve(argv: list[str], cwd: Path) -> list[str]:
    """Find the program: on PATH, or relative to the copy, never relative to the checkout."""
    name = argv[0]
    if Path(name).is_absolute():
        found = shutil.which(name)
    elif "/" in name or (os.name == "nt" and "\\" in name):
        found = shutil.which(str(cwd / name))
    else:
        found = on_path(name)
    if found is None:
        raise CannotStart(
            f"Cannot find an executable program {name!r}. The command runs in a clean copy of the "
            "repository, which has no untracked files: use a program on PATH or an absolute path. "
            "For shell syntax or shell built-ins add --shell."
        )
    return [found, *argv[1:]]


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _BasicLimits(ctypes.Structure):
        _fields_ = (
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        )

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = (
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        )

    class _Accounting(ctypes.Structure):
        _fields_ = (
            ("Times", ctypes.c_int64 * 4),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        )

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    _kernel32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    _kernel32.QueryInformationJobObject.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
    )
    _kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)

    CREATE_SUSPENDED = 0x4

    class Family:
        """A process and everything it starts, held in a job object.

        The process is created suspended and joins the job before its first instruction, so no
        child can be missed. If unhunk itself is killed, Windows ends the job with it.
        """

        flags = NEW_GROUP | CREATE_SUSPENDED

        def __init__(self) -> None:
            self.job = _kernel32.CreateJobObjectW(None, None)
            limits = _ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
            if not self.job or not _kernel32.SetInformationJobObject(
                self.job, 9, ctypes.byref(limits), ctypes.sizeof(limits)
            ):
                raise ctypes.WinError(ctypes.get_last_error())

        def adopt(self, process: subprocess.Popen[bytes]) -> None:
            handle = int(process._handle)  # type: ignore[attr-defined]
            if not _kernel32.AssignProcessToJobObject(self.job, handle):
                error = ctypes.WinError(ctypes.get_last_error())
                process.kill()
                raise error
            _ntdll.NtResumeProcess(handle)

        def end(self, process: subprocess.Popen[bytes] | None) -> None:
            _kernel32.TerminateJobObject(self.job, 1)
            state = _Accounting()
            for _ in range(200):
                _kernel32.QueryInformationJobObject(
                    self.job, 1, ctypes.byref(state), ctypes.sizeof(state), None
                )
                if not state.ActiveProcesses:
                    break
                time.sleep(0.02)
            _kernel32.CloseHandle(self.job)
            if process:
                process.wait()

else:

    class Family:
        """A process and everything it starts, unless it moves to a session of its own."""

        flags = 0

        def adopt(self, process: subprocess.Popen[bytes]) -> None:
            pass

        def end(self, process: subprocess.Popen[bytes] | None) -> None:
            if process:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()


def run(
    command: Command, cwd: Path, env: dict[str, str], timeout: float, cancel: threading.Event
) -> Finished:
    """Run one command to its end, its timeout, its output limit or cancellation."""
    if cancel.is_set():
        raise Cancelled
    argv = command if isinstance(command, str) else resolve(command, cwd)
    started = time.monotonic()
    # A file, not a pipe: a background process that keeps a pipe open would hang the reader.
    with tempfile.TemporaryFile() as output:
        process = None
        family = Family()
        problem = ""
        try:
            process = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                shell=isinstance(command, str),  # only with --shell
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                creationflags=family.flags,
                start_new_session=NEW_SESSION,
            )
            family.adopt(process)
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
        except OSError as error:
            raise CannotStart(f"Cannot start {command!r}: {error.strerror or error}.") from error
        finally:
            family.end(process)
        size = output.seek(0, os.SEEK_END)
        output.seek(max(0, size - TAIL))
        tail = output.read().decode("utf-8", "replace")
    code = None if problem else process.returncode
    return Finished(code, time.monotonic() - started, tail, problem)
