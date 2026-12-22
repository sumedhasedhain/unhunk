"""Cases found by an independent review. Each one failed before it was fixed."""

import os
import subprocess
from pathlib import Path

import pytest
from helpers import PY, UNIT, Repo, statuses

from unhunk.report import as_markdown, as_text


def simple(repo: Repo) -> None:
    repo.commit({"m.py": "def f():\n    return 1\n", "src/a.txt": "1\n"})
    test = "import unittest, m\nclass T(unittest.TestCase):\n    def test(self): m.f()\n"
    repo.commit({"m.py": "def f():\n    return 2\n", "src/a.txt": "2\n", "test_m.py": test})


def test_b1_results_of_a_discarded_run_are_not_kept(repo: Repo, tmp_path: Path) -> None:
    repo.commit({"a.txt": "1\n"})
    repo.commit({"u.txt": "u\n", "v.txt": "v\n"})
    count, healthy = tmp_path / "count", tmp_path / "healthy"
    code = (
        f"import pathlib; p = pathlib.Path({str(count)!r}); p.open('a').write('x'); "
        f"raise SystemExit(len(p.read_text()) > 2 and not pathlib.Path({str(healthy)!r}).exists())"
    )
    args = ("--jobs", "1", "--", PY, "-c", code)
    first = repo.run("--base", "main~1", *args)
    assert first.returncode == 2
    healthy.touch()
    second = repo.result(*args)
    assert [(h["status"], h["cached"]) for h in second["hunks"]] == [("unproven", False)] * 2


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "def load(g):\n    # one\n    # two\n    return g()\n",
            "async def load(g):\n    # one\n    # two\n    return await g()\n",
        ),
        (
            "def f(xs):\n    if xs:\n        a = 1\n        b = 2\n",
            "def f(xs):\n    for x in xs:\n        a = 1\n        if x:\n            continue\n"
            "        b = 2\n",
        ),
    ],
)
def test_b2_a_revert_the_compiler_rejects_is_never_covered(repo: Repo, old: str, new: str) -> None:
    test = "import unittest, m\nclass T(unittest.TestCase):\n    def test(self): pass\n"
    repo.commit({"m.py": old, "test_m.py": test})
    repo.commit({"m.py": new})
    data = repo.result("--", *UNIT)
    assert {h["status"] for h in data["hunks"]} == {"unproven"}
    assert any(h["reverted_together_with"] for h in data["hunks"])


def replace_with_link(name: str, target: Path) -> str:
    link = (
        f"import _winapi; _winapi.CreateJunction({str(target)!r}, {name!r})"
        if os.name == "nt"
        else f"os.symlink({str(target)!r}, {name!r})"
    )
    return f"import os, shutil\nshutil.rmtree({name!r}, True)\n{link}\n"


@pytest.mark.parametrize("stage", ["tests", "build", "setup"])
def test_b3_a_tracked_folder_that_became_a_link(repo: Repo, tmp_path: Path, stage: str) -> None:
    simple(repo)
    repo.write({"src/a.txt": "PRECIOUS uncommitted\n"})
    code = replace_with_link("src", repo.root / "src")
    before = repo.snapshot()
    script = tmp_path / "swap.py"
    script.write_text(code)
    swap = f"{PY} {script.as_posix()}"
    extra = [] if stage == "tests" else [f"--{stage}", swap]
    test = [PY, str(script)] if stage == "tests" else [PY, "-c", ""]
    done = repo.run("--base", "main~1", *extra, "--", *test)
    assert repo.snapshot() == before
    assert list(repo.temp.iterdir()) == []
    assert done.returncode == (2 if stage == "setup" else 1), done.stderr


@pytest.mark.parametrize("action", ["link", "delete"])
def test_b3_what_setup_made_is_replaced_or_deleted(repo: Repo, tmp_path: Path, action: str) -> None:
    repo.commit({".gitignore": "made/\n", "a.txt": "1\n2\n3\n"})
    repo.commit({"a.txt": "x\n2\nx\n"})
    precious = tmp_path / "precious"
    precious.mkdir()
    (precious / "file").write_text("keep")
    setup = tmp_path / "setup.py"
    setup.write_text("import os\nos.mkdir('made')\nopen('made/file', 'w').close()\n")
    check = "assert open('made/file').read() == ''\n"
    test = tmp_path / "check.py"
    end = "" if action == "link" else "import shutil\nshutil.rmtree('made')\n"
    test.write_text(check + (end or replace_with_link("made", precious)))
    data = repo.result("--setup", f"{PY} {setup.as_posix()}", "--", PY, str(test))
    assert set(statuses(data).values()) == {"unproven"}
    assert (precious / "file").read_text() == "keep"


def test_b3_the_copy_itself_became_a_link(repo: Repo, tmp_path: Path) -> None:
    simple(repo)
    repo.write({"m.py": "PRECIOUS uncommitted\n"})
    before = repo.snapshot()
    code = (
        "import os\nhere = os.getcwd()\nos.chdir('/')\n"
        "try: os.rename(here, here + '-old')\nexcept OSError: raise SystemExit(0)\n"
    ) + replace_with_link("HERE", repo.root).replace("'HERE'", "here")
    script = tmp_path / "swap.py"
    script.write_text(code)
    repo.run("--base", "main~1", "--", PY, str(script))
    assert repo.snapshot() == before
    assert list(repo.temp.iterdir()) == []


def clean_filter(repo: Repo, folder: Path) -> None:
    script = folder / "filter.py"
    script.write_text(
        "import sys\nopen('filter-ran', 'w').close()\n"
        "sys.stdout.buffer.write(sys.stdin.buffer.read())\n"
    )
    repo.git("config", "filter.demo.clean", f"'{PY}' '{script.as_posix()}'")
    repo.git("config", "filter.demo.smudge", "cat")
    repo.git("config", "filter.demo.required", "true")


@pytest.mark.parametrize("listing", [True, False])
def test_b4_filters_do_not_run_in_the_checkout(repo: Repo, tmp_path: Path, listing: bool) -> None:
    repo.commit({".gitattributes": "*.bin filter=demo\n", "x.bin": "1\n"})
    repo.commit({"x.bin": "2\n"})
    clean_filter(repo, tmp_path)
    repo.write({"x.bin": "3\n"})
    before = repo.snapshot()
    done = repo.run("--base", "main~1", *(["--list"] if listing else ["--", PY, "-c", ""]))
    assert done.returncode == (0 if listing else 1), done.stderr
    assert "Uncommitted" in done.stdout
    assert repo.snapshot() == before


def test_b4_cache_in_the_checkout_is_refused_and_a_relative_one_ignored(repo: Repo) -> None:
    simple(repo)
    before = repo.snapshot()
    inside = str(repo.root / "cache")
    args = ("--base", "main~1", "--", PY, "-c", "")
    done = repo.run(*args, env={"XDG_CACHE_HOME": inside, "LOCALAPPDATA": inside})
    assert done.returncode == 2
    assert "--no-cache" in done.stderr
    home = {"HOME": str(repo.cache), "USERPROFILE": str(repo.cache)}
    done = repo.run(*args, env={"XDG_CACHE_HOME": "rel", "LOCALAPPDATA": "rel"} | home)
    assert done.returncode == 1, done.stderr
    assert any(repo.cache.rglob("*.json"))
    assert repo.snapshot() == before


@pytest.mark.skipif(os.name != "nt", reason="only Windows looks in the current folder")
def test_m1_git_in_the_checkout_is_not_started(repo: Repo) -> None:
    simple(repo)
    system = Path(os.environ["SYSTEMROOT"]) / "System32/whoami.exe"
    repo.write({"git.exe": system.read_bytes()})
    done = repo.run("--base", "main~1", "--list")
    assert done.returncode == 0, done.stderr


def test_m1_git_on_a_path_inside_the_checkout_is_not_started(repo: Repo) -> None:
    simple(repo)
    name = "git.cmd" if os.name == "nt" else "git"
    repo.write({f"bin/{name}": "exit 1\n" if os.name == "nt" else "#!/bin/sh\nexit 1\n"})
    (repo.root / "bin" / name).chmod(0o755)
    path = os.pathsep.join([str(repo.root / "bin"), os.environ["PATH"]])
    done = repo.run("--base", "main~1", "--list", env={"PATH": path})
    assert done.returncode == 0, done.stderr


def test_m2_a_copy_without_git_does_not_climb_out(repo: Repo, tmp_path: Path) -> None:
    simple(repo)
    linked = tmp_path / "linked"
    repo.git("worktree", "add", "-q", "--detach", str(linked), "main")
    repo.write({"m.py": "PRECIOUS uncommitted\n"})
    inside = repo.root / "tmp"
    inside.mkdir()
    before = repo.snapshot()
    env = {"TMPDIR": str(inside), "TEMP": str(inside), "TMP": str(inside)}
    done = repo.run("--base", "main~1", "--", PY, "-c", "", cwd=linked, env=env)
    assert done.returncode == 2
    assert "inside your checkout" in done.stderr
    assert repo.snapshot() == before


def test_m2_git_in_the_tests_does_not_climb_out(repo: Repo) -> None:
    simple(repo)
    outer = repo.temp / "outer"  # an unrelated repository around the temp folder
    outer.mkdir()
    repo.git("clone", "-q", str(repo.root), str(outer))
    code = (
        "import os, pathlib, shutil, stat, subprocess\n"
        "def free(f, p, e): os.chmod(p, stat.S_IRWXU); f(p)\n"
        "p = pathlib.Path('.git')\n"
        "p.unlink() if p.is_file() else shutil.rmtree(p, onexc=free)\n"
        "assert subprocess.run(['git', 'rev-parse', '--git-dir']).returncode\n"
    )
    env = {"TMPDIR": str(outer), "TEMP": str(outer), "TMP": str(outer)}
    done = repo.run("--base", "main~1", "--jobs", "1", "--", PY, "-c", code, env=env)
    assert done.returncode == 1, done.stderr
    assert "2 unproven" in done.stdout


@pytest.mark.parametrize("safe", [True, False])
def test_m3_modules_of_the_repository_are_not_imported(repo: Repo, safe: bool) -> None:
    simple(repo)
    repo.write({"queue.py": "raise SystemExit('ran code of the repository')\n"})
    before = repo.snapshot()
    command = [PY, *(["-P"] if safe else []), "-m", "unhunk", "--base", "main~1", "--list"]
    done = subprocess.run(command, cwd=repo.root, env=repo.env(), capture_output=True, check=False)
    assert done.returncode == 0, done.stderr
    assert repo.snapshot() == before


def test_m4_the_report_says_what_covered_may_mean(repo: Repo) -> None:
    repo.commit({"m.js": "1\n"})
    repo.commit({"m.js": "2\n"})
    code = "raise SystemExit(open('m.js').read() != '2\\n')"
    args = ["--base", "main~1", "--", PY, "-c", code]
    for form in ("text", "markdown", "json"):
        assert "did not compile" in repo.run("--format", form, *args).stdout
    built = repo.run("--build", f"{PY} -c 0", *args).stdout
    assert "did not compile" not in built
    assert "exit code 1" in built


def test_m5_changed_copied_files_are_a_new_question(repo: Repo) -> None:
    repo.commit({".gitignore": "dep/\n", "a.txt": "1\n"})
    repo.commit({"a.txt": "2\n"})
    code = "raise SystemExit(open('dep/v').read() == 'strict' and open('a.txt').read() != '2\\n')"
    args = ("--copy", "dep", "--", PY, "-c", code)
    repo.write({"dep/v": "loose"})
    assert statuses(repo.result(*args)) == {"a.txt:1": "unproven"}
    repo.write({"dep/v": "strict"})
    assert statuses(repo.result(*args)) == {"a.txt:1": "covered"}


def test_m6_clean_up_leaves_the_mode_of_linked_files_alone(repo: Repo, tmp_path: Path) -> None:
    simple(repo)
    key = tmp_path / "key"
    key.write_text("k")
    folder = tmp_path / "folder"
    folder.mkdir()
    for path, mode in ((key, 0o400), (folder, 0o500)):
        path.chmod(mode)
    before = [p.stat().st_mode for p in (key, folder)]
    code = f"import os\nos.makedirs('d/e')\nos.link({str(key)!r}, 'd/e/hard')\n"
    if os.name != "nt":
        code += f"os.symlink({str(key)!r}, 'd/e/soft')\nos.symlink({str(folder)!r}, 'd/e/dir')\n"
        code += "os.chmod('d/e', 0o500)\nos.chmod('d', 0o500)\n"
    repo.run("--base", "main~1", "--", PY, "-c", code)
    assert [p.stat().st_mode for p in (key, folder)] == before
    folder.chmod(0o700)
    if os.name != "nt":
        assert list(repo.temp.iterdir()) == []


def test_minor_markdown_reason_is_not_live() -> None:
    from test_report import report

    done = report("a.py", b"x\n")
    done.verdicts = [
        type(v)(v.unit, "inconclusive", "[x](y) @team.py is not valid") for v in done.verdicts
    ]
    assert "`[x](y) @team.py is not valid`" in as_markdown(done)
    assert "[x](y)" in as_text(done)


def test_minor_untracked_files_are_uncommitted_work(repo: Repo) -> None:
    simple(repo)
    repo.write({"new.py": ""})
    assert "Uncommitted" in repo.result("--", PY, "-c", "")["notes"][0]


def test_minor_setup_files_survive_a_global_status_setting(repo: Repo, tmp_path: Path) -> None:
    simple(repo)
    config = tmp_path / "gitconfig"
    config.write_text("[status]\n\tshowUntrackedFiles = no\n")
    setup = f"{PY} -c \"open('made', 'w').close()\""
    done = repo.run(
        *("--base", "main~1", "--setup", setup, "--", PY, "-c", "open('made')"),
        env={"GIT_CONFIG_GLOBAL": str(config)},
    )
    assert done.returncode == 1, done.stderr


def test_minor_private_attributes_apply_in_the_copy(repo: Repo) -> None:
    simple(repo)
    info = repo.root / ".git/info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text("*.txt eol=crlf\n")
    code = "assert open('src/a.txt', 'rb').read().endswith(b'\\r\\n')"
    assert set(statuses(repo.result("--", PY, "-c", code)).values()) == {"unproven"}


def test_minor_reverting_attributes_checks_files_out_again(repo: Repo) -> None:
    repo.commit({"a.txt": "1\n"})
    repo.commit({".gitattributes": "a.txt eol=crlf\n"})
    code = "assert open('a.txt', 'rb').read() == b'1\\r\\n'"
    assert statuses(repo.result("--", PY, "-c", code)) == {".gitattributes new file": "covered"}


def test_minor_deleted_python_2_file(repo: Repo) -> None:
    repo.commit({"old.py": "print 'x'\n", "a.txt": "1\n"})
    repo.commit({"old.py": None})
    assert statuses(repo.result("--", PY, "-c", "")) == {"old.py deleted file": "unproven"}
    code = "import os; raise SystemExit(os.path.exists('old.py'))"
    data = repo.result("--", PY, "-c", code)
    assert statuses(data) == {"old.py deleted file": "inconclusive"}


def test_minor_a_tested_partner_does_not_cover_an_untested_hunk(repo: Repo) -> None:
    build = "import sys; sys.exit('use' in open('b').read() and 'def' not in open('a').read())"
    repo.commit({"a": "-\n", "b": "-\n", "build.py": build})
    repo.commit({"a": "def\n", "b": "use\n"})
    code = "raise SystemExit('use' not in open('b').read())"
    a, b = repo.result("--build", f"{PY} build.py", "--", PY, "-c", code)["hunks"]
    assert b["status"] == "covered"
    assert (a["status"], a["reverted_together_with"]) == ("inconclusive", [b["id"]])


def test_minor_pwd_does_not_lead_back(repo: Repo) -> None:
    simple(repo)
    code = "import os; assert 'checkout' not in os.environ.get('PWD', '')"
    done = repo.run("--base", "main~1", "--", PY, "-c", code, env={"PWD": str(repo.root)})
    assert done.returncode == 1, done.stderr


def test_minor_background_processes_are_ended(repo: Repo) -> None:
    simple(repo)
    for code in (0, 3):
        script = (
            "import subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"sys.exit({code})\n"
        )
        done = repo.run("--base", "main~1", "--", PY, "-c", script)
        assert done.returncode == (2 if code else 1), done.stderr
        assert "could not delete" not in done.stderr
        assert list(repo.temp.iterdir()) == []


def test_minor_an_internal_error_is_not_exit_code_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from unhunk import cli

    def broken(*_: object) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(cli, "analyse", broken)
    monkeypatch.setattr("signal.signal", lambda *_: None)
    assert cli.main(["--base", "x", "--list"]) == 2
    assert "RuntimeError: bug" in capsys.readouterr().err
