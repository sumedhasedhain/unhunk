"""The promise: the checkout, index, refs, stash and configuration never change."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from helpers import PY, Repo, statuses

from unhunk.workspace import Source, config_lines, remove_tree, workspace

HOSTILE = """\
import pathlib, subprocess
def git(*a): subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@example.invalid", *a])
pathlib.Path("a.txt").write_text("vandalised")
pathlib.Path("junk").write_text("junk")
git("stash")
git("stash", "clear")
git("checkout", "-B", "main")
git("commit", "--allow-empty", "-am", "x")
git("branch", "-D", "side")
git("tag", "-d", "v1")
git("config", "user.name", "changed")
git("remote", "remove", "origin")
git("push", "--all", "origin")
git("worktree", "prune")
git("gc", "--prune=now", "-q")
"""


def busy_repo(repo: Repo) -> None:
    """A checkout in the middle of work: staged, unstaged, untracked, ignored and stashed."""
    repo.commit({"a.txt": "1\n", "b.txt": "1\n", ".gitignore": "ignored\n"})
    repo.commit({"a.txt": "2\n", "b.txt": "2\n"})
    repo.git("branch", "side", "main~1")
    repo.git("tag", "v1")
    repo.git("remote", "add", "origin", str(repo.root))
    repo.write({"a.txt": "stashed\n"})
    repo.git("stash", "-q")
    repo.write({"a.txt": "staged\n"})
    repo.git("add", "a.txt")
    repo.write({"a.txt": "unstaged\n", "untracked": "u", "ignored": "i"})
    # Make the index entry stale, so that a careless `git status` would rewrite the index.
    os.utime(repo.root / "b.txt", (1_000_000_000, 1_000_000_000))


def test_tests_that_attack_the_repository_only_hit_the_copy(repo: Repo) -> None:
    busy_repo(repo)
    refs = repo.git("for-each-ref")
    data = repo.result("--jobs", "1", "--no-cache", "--", PY, "-c", HOSTILE)
    assert statuses(data) == {"a.txt:1": "unproven", "b.txt:1": "unproven"}
    assert repo.git("for-each-ref") == refs
    assert len(repo.git("stash", "list").splitlines()) == 1
    assert len(repo.git("worktree", "list").splitlines()) == 1
    repo.git("fsck", "--strict")


def test_leftovers_of_one_run_do_not_reach_the_next(repo: Repo) -> None:
    busy_repo(repo)
    check = (
        "import pathlib\nassert not pathlib.Path('junk').exists()\n"
        "assert 'vandalised' not in pathlib.Path('a.txt').read_text()\n"
    )
    script = repo.temp.parent / "script.py"
    script.write_text(check + HOSTILE)
    data = repo.result("--jobs", "1", "--", PY, str(script))
    assert set(statuses(data).values()) == {"unproven"}


def test_hooks_and_git_variables_are_not_used(repo: Repo) -> None:
    busy_repo(repo)
    hook = repo.root / ".git/hooks/post-checkout"
    hook.parent.mkdir(exist_ok=True)
    marker = repo.temp.parent / "hook-ran"
    hook.write_text(f"#!/bin/sh\necho x > '{marker.as_posix()}'\n")
    hook.chmod(0o755)
    before = repo.snapshot()
    location = {
        "GIT_DIR": str(repo.root / ".git"),
        "GIT_WORK_TREE": str(repo.root),
        "GIT_INDEX_FILE": str(repo.root / ".git/index"),
    }
    done = repo.run("--base", "main~1", "--", PY, "-c", HOSTILE, env=location)
    assert done.returncode == 1, done.stderr
    assert repo.snapshot() == before
    assert not marker.exists()


def test_python_code_in_the_checkout_gets_no_bytecode(repo: Repo) -> None:
    busy_repo(repo)  # stands in for a virtual environment that lives in the checkout
    repo.write({"venv/helper.py": "x = 1\n"})
    code = f"import sys; sys.path.insert(0, {str(repo.root / 'venv')!r}); import helper"
    repo.result("--", PY, "-c", code)  # compares every file before and after


def test_linked_worktree_of_the_user(repo: Repo, tmp_path: Path) -> None:
    busy_repo(repo)
    linked = tmp_path / "linked"
    repo.git("worktree", "add", "-q", "--detach", str(linked), "main")
    data = repo.result("--", PY, "-c", "", cwd=linked)
    assert len(data["hunks"]) == 2


def test_temp_folder_inside_the_checkout_is_refused(repo: Repo) -> None:
    busy_repo(repo)
    inside = repo.root / "tmp"
    inside.mkdir()
    before = repo.snapshot()
    env = {"TMPDIR": str(inside), "TEMP": str(inside), "TMP": str(inside)}
    done = repo.run("--base", "main~1", "--", PY, "-c", "", env=env)
    assert done.returncode == 2
    assert "inside your checkout" in done.stderr
    assert repo.snapshot() == before


def link_folder(link: Path, target: Path) -> None:
    """A symlink, or on Windows a junction, which needs no privilege."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target)


def test_copy_refuses_links_into_the_checkout(repo: Repo) -> None:
    busy_repo(repo)
    (repo.root / "node_modules").mkdir()
    link_folder(repo.root / "node_modules/pkg", repo.root)
    done = repo.run("--base", "main~1", "--copy", "node_modules", "--", PY, "-c", "")
    assert done.returncode == 2
    assert "lead the tests out of the copy" in done.stderr


def test_cleaning_up_does_not_follow_links(tmp_path: Path) -> None:
    precious = tmp_path / "precious"
    precious.mkdir()
    (precious / "file").write_text("keep")
    folder = tmp_path / "folder"
    folder.mkdir()
    link_folder(folder / "link", precious)
    remove_tree(folder)
    assert not folder.exists()
    assert (precious / "file").read_text() == "keep"


def test_a_link_left_by_the_tests_is_not_followed_between_runs(repo: Repo, tmp_path: Path) -> None:
    busy_repo(repo)
    precious = tmp_path / "precious"
    precious.mkdir()
    (precious / "file").write_text("keep")
    if sys.platform == "win32":
        code = f"import _winapi; _winapi.CreateJunction({str(precious)!r}, 'link')"
    else:
        code = f"import os; os.symlink({str(precious)!r}, 'link')"
    data = repo.result("--jobs", "1", "--", PY, "-c", code)
    assert set(statuses(data).values()) == {"unproven"}
    assert (precious / "file").read_text() == "keep"


def test_settings_survive_the_copy(tmp_path: Path) -> None:
    file = tmp_path / "config"
    settings = {
        "core.eol": "lf",
        "filter.a b.c.clean": 'x "q" \\ # ; %f',
        'filter.q"\\.smudge': " two\nlines ",
    }
    file.write_bytes("".join(config_lines(k, v) for k, v in settings.items()).encode())
    for key, value in settings.items():
        command = ["git", "config", "-z", "--file", str(file), key]
        assert subprocess.run(command, capture_output=True).stdout == value.encode() + b"\0"


def test_workspace_is_removed_after_an_error(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    busy_repo(repo)
    monkeypatch.setattr("tempfile.tempdir", str(repo.temp))
    with pytest.raises(RuntimeError), workspace(Source(repo.root)) as space:
        assert space.repo.is_dir()
        raise RuntimeError
    assert list(repo.temp.iterdir()) == []


SLOW = "import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); time.sleep(60)"

# Runs in a console of its own, so that a real Ctrl+C reaches only this experiment.
WINDOWS_CTRL_C = """\
import ctypes, pathlib, subprocess, sys, time
marker, log, *command = sys.argv[1:]
ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
with open(log, "wb") as out:
    child = subprocess.Popen(command, stdout=out, stderr=out)
    while not pathlib.Path(marker).exists() and child.poll() is None:
        time.sleep(0.05)
    ctypes.windll.kernel32.SetConsoleCtrlHandler(None, True)
    ctypes.windll.kernel32.GenerateConsoleCtrlEvent(0, 0)
    sys.exit(child.wait(60))
"""


def wait_for(path: Path, process: subprocess.Popen[bytes]) -> None:
    end = time.monotonic() + 60
    while not path.exists():
        assert process.poll() is None, "unhunk ended before the tests started"
        assert time.monotonic() < end
        time.sleep(0.05)


def interrupted_command(repo: Repo, marker: Path) -> list[str]:
    return [PY, "-m", "unhunk", "--base", "main~1", "--", PY, "-c", SLOW, str(marker)]


def test_ctrl_c_cleans_up(repo: Repo, tmp_path: Path) -> None:
    busy_repo(repo)
    before = repo.snapshot()
    marker, log = tmp_path / "started", tmp_path / "log"
    command = interrupted_command(repo, marker)
    if sys.platform == "win32":
        script = tmp_path / "ctrl_c.py"
        script.write_text(WINDOWS_CTRL_C)
        hidden = subprocess.STARTUPINFO()
        hidden.dwFlags = subprocess.STARTF_USESHOWWINDOW
        code = subprocess.run(
            [PY, str(script), str(marker), str(log), *command],
            cwd=repo.root,
            env=repo.env(),
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            startupinfo=hidden,
            check=False,
            timeout=90,
        ).returncode
    else:
        with log.open("wb") as out:
            process = subprocess.Popen(
                command,
                cwd=repo.root,
                env=repo.env(),
                stdout=out,
                stderr=out,
                start_new_session=True,
            )
            wait_for(marker, process)
            os.killpg(process.pid, signal.SIGINT)
            code = process.wait(60)
    assert code == 130, log.read_text()
    assert "stopped: 0 of 2 hunks were done" in log.read_text()
    assert repo.snapshot() == before
    assert list(repo.temp.iterdir()) == []


def test_terminate_or_ctrl_break_cleans_up(repo: Repo, tmp_path: Path) -> None:
    busy_repo(repo)
    before = repo.snapshot()
    marker = tmp_path / "started"
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    process = subprocess.Popen(
        interrupted_command(repo, marker),
        cwd=repo.root,
        env=repo.env(),
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    wait_for(marker, process)
    process.send_signal(signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGTERM)
    assert process.wait(60) == 130
    assert repo.snapshot() == before
    assert list(repo.temp.iterdir()) == []


def test_interrupted_run_resumes(repo: Repo, tmp_path: Path) -> None:
    lines = [f"{i}\n" for i in range(9)]
    repo.commit({"a.txt": "".join(lines)})
    repo.commit({"a.txt": "".join(f"x{x}" if i % 2 else x for i, x in enumerate(lines))})
    marker, gate = tmp_path / "started", tmp_path / "gate"
    # Hangs on the third hunk until the gate opens. Same command both times, as the cache needs.
    code = (
        "import pathlib, sys, time\n"
        "if 'x5' not in open('a.txt').read():\n"
        "    pathlib.Path(sys.argv[1]).touch()\n"
        "    while not pathlib.Path(sys.argv[2]).exists(): time.sleep(0.05)\n"
    )
    args = ["--base", "main~1", "--jobs", "1", "--timeout", "60", "--format", "json"]
    args += ["--", PY, "-c", code, str(marker), str(gate)]
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    process = subprocess.Popen(
        [PY, "-m", "unhunk", *args],
        cwd=repo.root,
        env=repo.env(),
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    wait_for(marker, process)
    process.send_signal(signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGTERM)
    assert process.wait(60) == 130
    gate.touch()
    data = repo.result(*args[2:])
    assert [h["cached"] for h in data["hunks"]] == [True, True, False, False]
