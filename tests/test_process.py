import os
import sys
import threading
import time
from pathlib import Path

import pytest
from helpers import PY

from unhunk import process
from unhunk.errors import UnhunkError
from unhunk.process import CannotStart, run, split_command
from unhunk.workspace import clean_env

SPAWN = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c",
    "import time, pathlib\\nwhile True:\\n    pathlib.Path('beat').write_text(str(time.time()))\\n"
    "    time.sleep(0.05)"])
time.sleep({wait})
"""


def go(cwd: Path, code: str, timeout: float = 30) -> process.Finished:
    return run([PY, "-c", code], cwd, clean_env(), timeout, threading.Event())


def beating(folder: Path) -> bool:
    beat = folder / "beat"
    first = beat.read_text() if beat.exists() else ""
    time.sleep(0.5)
    return (beat.read_text() if beat.exists() else "") != first


def test_timeout_ends_the_whole_process_tree(tmp_path: Path) -> None:
    done = go(tmp_path, SPAWN.format(wait=60), timeout=2)
    assert done.code is None
    assert "timed out after 2 s" in done.problem
    assert (tmp_path / "beat").exists()
    assert not beating(tmp_path)


def test_output_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process, "OUTPUT_LIMIT", 1_000_000)
    done = go(tmp_path, "while True: print('x' * 1000)")
    assert done.code is None
    assert "printed more than" in done.problem


def test_arguments_reach_the_program_unchanged(tmp_path: Path) -> None:
    done = run(
        [PY, "-c", "import sys; print(sys.argv[1:])", "a b", "$HOME", "&&", "*"],
        tmp_path,
        clean_env(),
        30,
        threading.Event(),
    )
    assert done.code == 0
    assert "['a b', '$HOME', '&&', '*']" in done.tail


def test_missing_program_says_what_to_do(tmp_path: Path) -> None:
    with pytest.raises(UnhunkError, match="use a program on PATH"):
        run(["./nope"], tmp_path, clean_env(), 5, threading.Event())


def test_program_that_cannot_be_started(tmp_path: Path) -> None:
    program = tmp_path / "broken.exe"
    program.write_bytes(b"\0 not a program")
    program.chmod(0o755)
    with pytest.raises(CannotStart, match="Cannot start"):
        run([str(program)], tmp_path, clean_env(), 5, threading.Event())


def test_split_command() -> None:
    assert split_command("npm run 'a b' --x=\"c d\"") == ["npm", "run", "a b", "--x=c d"]
    with pytest.raises(UnhunkError, match="Cannot read the command"):
        split_command("npm 'open")


@pytest.mark.skipif(os.name != "nt", reason="backslash is an escape character elsewhere")
def test_split_command_keeps_windows_paths() -> None:
    assert split_command(r"C:\tools\x.exe a\b") == [r"C:\tools\x.exe", r"a\b"]


def test_git_variables_do_not_reach_the_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_DIR", "somewhere")
    monkeypatch.setenv("GIT_INDEX_FILE", "somewhere")
    env = clean_env()
    assert "GIT_DIR" not in env
    assert "GIT_INDEX_FILE" not in env
    assert sys.platform != "win32" or "SYSTEMROOT" in env
