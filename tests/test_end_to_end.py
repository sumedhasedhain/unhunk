import json
import os
import shutil
from pathlib import Path

import pytest
from helpers import PY, PYTEST, UNIT, Repo, statuses

CART_OLD = """\
def total(prices):
    result = sum(prices)
    return result


def label(count):
    return str(count)


def shipping(weight):
    return 5
"""
CART_NEW = """\
def total(prices, discount=0):
    result = sum(prices)
    return result - discount


def label(count):
    return f"{count} items"


def shipping(weight):
    if weight > 20:
        return 9
    return 5
"""
CART_TEST = """\
from cart import label, shipping, total


def test_total():
    assert total([1, 2]) == 3
    assert total([10, 5], discount=2) == 13


def test_label():
    assert label(3)


def test_shipping():
    assert shipping(1) == 5
"""


def cart(repo: Repo) -> None:
    repo.commit({"cart.py": CART_OLD, "test_cart.py": "def test_ok():\n    pass\n"})
    repo.commit({"cart.py": CART_NEW, "test_cart.py": CART_TEST})


def test_python_planted_hunks_are_identified_exactly(repo: Repo) -> None:
    cart(repo)
    data = repo.result("--", *PYTEST)
    assert statuses(data) == {
        "cart.py:1": "covered",
        "cart.py:3": "covered",
        "cart.py:7": "unproven",
        "cart.py:11": "unproven",
    }
    assert data["skipped"] == [{"where": "test_cart.py", "reason": "matches a skip glob"}]
    assert data["shell"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
def test_node_planted_hunks_are_identified_exactly(repo: Repo) -> None:
    package = '{"name": "x", "type": "module"}\n'
    old = "export const a = () => 1;\n\nexport const b = () => 1;\n"
    new = "export const a = () => 2;\n\nexport const b = () => 2;\n"
    check = (
        "import test from 'node:test';\nimport assert from 'node:assert';\n"
        "import { a, b } from '../src/m.js';\n"
        "test('a', () => assert.equal(a(), 2));\ntest('b', () => assert.ok(b()));\n"
    )
    repo.commit({"package.json": package, "src/m.js": old, "test/m.test.js": ""})
    repo.commit({"src/m.js": new, "test/m.test.js": check})
    data = repo.result("--build", "node --check src/m.js", "--", "node", "--test")
    assert statuses(data) == {"src/m.js:1": "covered", "src/m.js:3": "unproven"}


def test_new_deleted_renamed_crlf_and_binary_files(repo: Repo) -> None:
    body = "".join(f"line {i}\n" for i in range(20))
    repo.commit(
        {
            "gone.txt": "old\n",
            "gone too.txt": "old\n",
            "from.txt": body,
            "a.txt": "keep\n" + body,
            "crlf.txt": b"one\r\ntwo\r\nthree\r\nfour\r\n",
            "logo.bin": b"\0\1\2",
            "icon.bin": b"\0\1\2",
        }
    )
    test = """\
import pathlib, unittest

class T(unittest.TestCase):
    def test_all(self):
        p = pathlib.Path
        self.assertTrue(p("new.txt").exists())
        self.assertFalse(p("gone.txt").exists())
        self.assertTrue(p("to é.txt").exists())
        self.assertEqual(p("crlf.txt").read_bytes().split(b"\\r\\n")[0], b"ONE")
        self.assertEqual(p("crlf.txt").read_bytes().count(b"\\r\\n"), 4)
        self.assertEqual(p("logo.bin").read_bytes(), b"\\0\\1\\3")
"""
    repo.commit(
        {
            "new.txt": "new\n",
            "unused.txt": "new\n",
            "gone.txt": None,
            "gone too.txt": None,
            "from.txt": None,
            "to é.txt": body.replace("line 9\n", "line nine\n"),
            "a.txt": None,
            "b.txt": "keep\n" + body,
            "crlf.txt": b"ONE\r\ntwo\r\nTHREE\r\nfour\r\n",
            "logo.bin": b"\0\1\3",
            "icon.bin": b"\0\1\3",
            "test_all.py": test,
        }
    )
    assert statuses(repo.result("--", *UNIT)) == {
        "new.txt new file": "covered",
        "unused.txt new file": "unproven",
        "gone.txt deleted file": "covered",
        "gone too.txt deleted file": "unproven",
        "to é.txt rename": "covered",
        "to é.txt:10": "unproven",
        "b.txt rename": "unproven",
        "crlf.txt:1": "covered",
        "crlf.txt:3": "unproven",
        "logo.bin binary": "covered",
        "icon.bin binary": "unproven",
    }


def test_autocrlf_checkout_matches_the_user(repo: Repo) -> None:
    with (repo.root / ".git/config").open("a") as file:
        file.write("[core]\n\tautocrlf\n")  # a bare key means true
    test = (
        "import unittest\nclass T(unittest.TestCase):\n    def test(self):\n"
        "        self.assertEqual(open('a.txt', 'rb').read(), b'x\\r\\nB\\r\\n')\n"
    )
    repo.commit({"a.txt": "x\nb\n"})
    repo.commit({"a.txt": "x\nB\n", "test_a.py": test})
    assert statuses(repo.result("--", *UNIT)) == {"a.txt:2": "covered"}


def test_hunks_that_need_each_other_are_grouped(repo: Repo) -> None:
    # `try:` and `except` are separate hunks, and neither is valid Python without the other.
    old = "def f(x):\n    if x:\n        return 1\n    return 2\n\n\ndef g():\n    return 1\n"
    new = (
        "def f(x):\n    try:\n        return 1\n    except ValueError:\n        pass\n"
        "    return 2\n\n\ndef g():\n    return 2\n"
    )
    test = "import unittest, m\nclass T(unittest.TestCase):\n    def test(self):\n        {}\n"
    repo.commit({"m.py": old, "test_m.py": test.format("pass")})
    repo.commit({"m.py": new, "test_m.py": test.format("self.assertEqual(m.f('1'), 1)")})
    data = repo.result("--", *UNIT)
    first, second, third = data["hunks"]
    assert [h["status"] for h in data["hunks"]] == ["unproven"] * 3
    assert first["reverted_together_with"] == [second["id"]]
    assert second["reverted_together_with"] == [first["id"]]
    assert third["reverted_together_with"] == []


def test_build_command_separates_broken_from_covered_and_groups(repo: Repo) -> None:
    # "define" must exist while "use" does: the build checks it, across two files.
    build = (
        "import sys; sys.exit('use' in open('b.txt').read() and 'def' not in open('a.txt').read())"
    )
    repo.commit({"a.txt": "-\n", "b.txt": "-\n", "c.txt": "-\n", "build.py": build})
    repo.commit({"a.txt": "def\n", "b.txt": "use\n", "c.txt": "other\n"})
    data = repo.result("--build", f"{PY} build.py", "--", PY, "-c", "")
    a, b, c = data["hunks"]
    assert (a["status"], a["reverted_together_with"]) == ("unproven", [b["id"]])
    assert (b["status"], b["reverted_together_with"]) == ("unproven", [])
    assert (c["status"], c["reverted_together_with"]) == ("unproven", [])


def test_file_replaced_by_folder_is_grouped(repo: Repo) -> None:
    repo.commit({"x": "file\n" * 5})
    repo.commit({"x": None, "x_": "1"})
    repo.write({"x/y": "completely different"})
    repo.commit({})
    repo.git("reset", "-q", "--soft", "HEAD~2")
    repo.git("commit", "-q", "-m", "one change")
    data = repo.result("--", PY, "-c", "")
    old = next(h for h in data["hunks"] if h["kind"] == "deleted file")
    new = next(h for h in data["hunks"] if h["path"] == "x/y")
    assert old["reverted_together_with"] == [new["id"]]
    assert old["status"] == "unproven"


def test_inconclusive_build_timeout_and_exit_code(repo: Repo) -> None:
    script = """\
import sys, time
text = open("a.txt").read().split()
if text[0] == "old": sys.exit(7)
if text[2] == "old": time.sleep(60)
if text[4] == "old": sys.exit(125)
"""
    repo.commit({"run.py": script, "a.txt": "old\n-\nold\n-\nold\n"})
    repo.commit({"a.txt": "new\n-\nnew\n-\nnew\n"})
    args = ("--format", "json", "--broken-exit", "7", "--timeout", "2", "--", PY, "run.py")
    done = repo.run("--base", "main~1", "--max-inconclusive", "2", *args)
    assert done.returncode == 1, done.stderr
    data = json.loads(done.stdout)
    assert [h["status"] for h in data["hunks"]] == ["inconclusive"] * 3
    reasons = [h["reason"] for h in data["hunks"]]
    assert "exit code 7" in reasons[0]
    assert "timed out after 2 s" in reasons[1]
    assert "exit code 125" in reasons[2]
    assert repo.run("--base", "main~1", *args).returncode == 0


def test_mode_symlink_case_rename_and_submodule(repo: Repo) -> None:
    body = "".join(f"line {i}\n" for i in range(9))
    first = repo.commit({"run.sh": "echo\n", "Name.txt": body})
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{first},sub")
    repo.git("commit", "-q", "-m", "add submodule entry")
    target = repo.git("hash-object", "-w", "--stdin", stdin=b"run.sh")
    repo.git("mv", "Name.txt", "name.txt")
    repo.git("update-index", "--chmod=+x", "run.sh")
    repo.git("update-index", "--add", "--cacheinfo", f"120000,{target},link")
    repo.git("update-index", "--cacheinfo", f"160000,{repo.git('rev-parse', 'HEAD')},sub")
    repo.git("commit", "-q", "-m", "change")
    code = "import os, sys; sys.exit('name.txt' not in os.listdir('.'))"
    data = repo.result("--", PY, "-c", code)
    found = {"link new file": "unproven", "name.txt rename": "covered"}
    skipped = ["sub"]
    if os.name == "nt":  # a copy there cannot show the difference
        skipped.insert(0, "run.sh (mode 100644 -> 100755)")
    else:
        found["run.sh mode"] = "unproven"
    assert statuses(data) == found
    assert [s["where"] for s in data["skipped"]] == skipped


def test_command_that_is_part_of_the_change(repo: Repo) -> None:
    repo.commit({"a.txt": "1\n"})
    name = "check.cmd" if os.name == "nt" else "check.sh"
    repo.write({"a.txt": "2\n", name: "exit 0\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n"})
    (repo.root / name).chmod(0o755)
    repo.commit({})
    data = repo.result("--", f"./{name}")
    assert statuses(data) == {"a.txt:1": "unproven", f"{name} new file": "inconclusive"}
    assert "Cannot find an executable program" in data["hunks"][1]["reason"]


def test_red_baseline_stops(repo: Repo) -> None:
    cart(repo)
    done = repo.run("--base", "main~1", "--", PY, "-c", "print('why'); raise SystemExit(3)")
    assert done.returncode == 2
    assert "baseline is red" in done.stderr
    assert "why" in done.stderr
    assert done.stdout == ""


def test_flaky_baseline_stops(repo: Repo, tmp_path: Path) -> None:
    cart(repo)
    # The first run creates the marker and passes, the second finds it and fails.
    code = f"open({str(tmp_path / 'marker')!r}, 'x')"
    done = repo.run("--base", "main~1", "--jobs", "1", "--", PY, "-c", code)
    assert done.returncode == 2
    assert "baseline is flaky" in done.stderr


def test_a_suite_that_breaks_half_way_is_not_reported_as_covered(
    repo: Repo, tmp_path: Path
) -> None:
    cart(repo)
    count = str(tmp_path / "count")
    code = (
        f"f = open({count!r}, 'a+'); f.write('x'); f.seek(0); raise SystemExit(len(f.read()) > 2)"
    )
    done = repo.run("--base", "main~1", "--jobs", "1", "--", PY, "-c", code)
    assert done.returncode == 2
    assert "prove nothing" in done.stderr


def test_cache_resumes_and_no_cache_does_not(repo: Repo) -> None:
    cart(repo)
    first = repo.result("--", *PYTEST)
    second = repo.result("--", *PYTEST)
    assert not any(h["cached"] for h in first["hunks"])
    assert all(h["cached"] for h in second["hunks"])
    assert statuses(first) == statuses(second)
    for file in repo.cache.rglob("*.json"):
        file.write_text("{damaged")
    third = repo.result("--", *PYTEST)
    assert not any(h["cached"] for h in third["hunks"])
    fourth = repo.result("--no-cache", "--", *PYTEST)
    assert not any(h["cached"] for h in fourth["hunks"])
    other_command = repo.result("--", *PYTEST, "-x")
    assert not any(h["cached"] for h in other_command["hunks"])


def test_threshold_exit_code(repo: Repo) -> None:
    cart(repo)
    assert repo.run("--base", "main~1", "--", *PYTEST).returncode == 1
    assert repo.run("--base", "main~1", "--max-unproven", "2", "--", *PYTEST).returncode == 0


def test_skip_context_list_and_subfolder(repo: Repo) -> None:
    repo.commit({"sub/a.txt": "1\n2\n3\n4\n", "gen/b.txt": "1\n"})
    repo.commit({"sub/a.txt": "x\n2\nx\n4\n", "gen/b.txt": "2\n", "sub/README.md": "hi"})
    listed = repo.run("--base", "main~1", "--skip", "gen/**", "--list")
    assert listed.returncode == 0
    assert "sub/a.txt:1" in listed.stdout
    assert "sub/a.txt:3" in listed.stdout
    assert "2 hunks to try. Nothing was run." in listed.stdout
    assert "gen/b.txt: matches a skip glob" in listed.stdout
    code = "import sys; sys.exit(open('a.txt').read()[0] != 'x')"
    data = repo.result(
        "--context", "1", "--no-default-skips", "--", PY, "-c", code, cwd=repo.root / "sub"
    )
    assert statuses(data) == {
        "sub/a.txt:1": "covered",
        "gen/b.txt:1": "unproven",
        "sub/README.md new file": "unproven",
    }


def test_setup_and_copy(repo: Repo) -> None:
    repo.commit({".gitignore": "deps/\nmade/\n", "a.txt": "1\n"})
    repo.commit({"a.txt": "2\n"})
    repo.write({"deps/x": "dep"})
    code = "assert open('deps/x').read() == 'dep'; assert open('made/y').read() == 'ok'"
    setup = f"{PY} -c \"import os; os.mkdir('made'); open('made/y', 'w').write('ok')\""
    data = repo.result("--copy", "deps", "--setup", setup, "--", PY, "-c", code)
    assert statuses(data) == {"a.txt:1": "unproven"}
    without = repo.run("--base", "main~1", "--setup", setup, "--", PY, "-c", code)
    assert without.returncode == 2
    failed = repo.run("--base", "main~1", "--setup", f"{PY} -c 1/0", "--", PY, "-c", "")
    assert "setup command failed" in failed.stderr
    assert "ZeroDivisionError" in failed.stderr


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--copy", "../x"), "must be inside the repository"),
        (("--copy", ".git/config"), "cannot copy .git"),
        (("--copy", "missing"), "does not exist"),
        (("--copy", "cart.py"), "holds tracked files"),
        (("--base", "nope"), "'nope' is not a commit"),
        (("--base", "--upload-pack=x"), "expected one argument"),
        (("--base=--all",), "is not a commit"),
        (("--max-hunks", "1"), "more than --max-hunks 1"),
        (("--jobs", "99"), "not a number from 1 to 16"),
        (("--timeout", "nan"), "not a number of seconds"),
        (("--shell",), "one quoted word"),
        (("--build", " "), "empty command"),
    ],
)
def test_wrong_input_is_explained(repo: Repo, args: tuple[str, ...], message: str) -> None:
    cart(repo)
    before = repo.snapshot()
    done = repo.run("--base", "main~1", *args, "--", PY, "-c", "")
    assert done.returncode == 2
    assert message in done.stderr
    assert "Traceback" not in done.stderr
    assert repo.snapshot() == before
    assert list(repo.temp.iterdir()) == []


def test_not_a_repository(repo: Repo, tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    done = repo.run("--base", "x", "--", PY, cwd=tmp_path / "plain")
    assert done.returncode == 2
    assert "not inside a git checkout" in done.stderr


def test_shell_is_used_only_on_request(repo: Repo) -> None:
    cart(repo)
    line = "exit 0" if os.name == "nt" else "true && exit 0"
    data = repo.result("--shell", "--", line)
    assert data["shell"] is True
    assert (
        "cannot find an executable program"
        in repo.run("--base", "main~1", "--", "exit").stderr.lower()
    )


def test_nothing_changed(repo: Repo) -> None:
    cart(repo)
    done = repo.run("--base", "main", "--", PY, "-c", "")
    assert done.returncode == 0
    assert "0 hunks" in done.stdout


def test_uncommitted_changes_are_named(repo: Repo) -> None:
    cart(repo)
    repo.write({"cart.py": "broken("})
    data = repo.result("--", *PYTEST)
    assert "Uncommitted changes" in data["notes"][0]
    assert statuses(data)["cart.py:1"] == "covered"


def test_shallow_clone_explains_itself(repo: Repo, tmp_path: Path) -> None:
    cart(repo)
    repo.git("branch", "other", "main~1")
    clone = tmp_path / "clone"
    url = repo.root.as_uri()
    repo.git("clone", "-q", "--depth", "1", "--no-single-branch", url, str(clone))
    done = repo.run("--base", "origin/other", "--", PY, "-c", "", cwd=clone)
    assert done.returncode == 2
    assert "fetch-depth: 0" in done.stderr


def test_json_and_markdown(repo: Repo) -> None:
    cart(repo)
    data = json.loads(repo.run("--base", "main~1", "--format", "json", "--", *PYTEST).stdout)
    hunk = data["hunks"][2]
    assert (hunk["removed"], hunk["added"]) == (
        "    return str(count)\n",
        '    return f"{count} items"\n',
    )
    assert data["summary"] == {"unproven": 2, "covered": 2, "inconclusive": 0}
    page = repo.run("--base", "main~1", "--format", "markdown", "--", *PYTEST).stdout
    assert "**4 hunks: 2 unproven, 2 covered, 0 inconclusive**" in page
    assert "- #3 `cart.py:7`: `tests still pass`" in page
    assert '  +    return f"{count} items"' in page
