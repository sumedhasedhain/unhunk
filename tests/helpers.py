"""Temporary repositories. No test touches a repository it did not create."""

import hashlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

PY = Path(sys.executable).as_posix()
PYTEST = [PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist"]
UNIT = [PY, "-m", "unittest", "-q"]


if sys.platform == "win32":
    STOP = signal.CTRL_BREAK_EVENT
else:
    STOP = signal.SIGTERM


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root / "checkout"
        self.temp = root / "temp"
        self.cache = root / "cache"
        for folder in (self.root, self.temp, self.cache):
            folder.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args: str, stdin: bytes | None = None) -> str:
        done = subprocess.run(
            ["git", *args], cwd=self.root, input=stdin, capture_output=True, check=True
        )
        return done.stdout.decode("utf-8", "surrogateescape").strip()

    def write(self, files: dict[str, str | bytes | None]) -> None:
        for name, content in files.items():
            path = self.root / name
            if content is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode() if isinstance(content, str) else content)

    def commit(self, files: dict[str, str | bytes | None], message: str = "change") -> str:
        self.write(files)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def env(self) -> dict[str, str]:
        temp = str(self.temp)
        cache = str(self.cache)
        # Set by some terminals; most users do not have its protection.
        inherited = {
            k: v for k, v in os.environ.items() if k.upper() != "NODEFAULTCURRENTDIRECTORYINEXEPATH"
        }
        return inherited | {
            "TMPDIR": temp,
            "TEMP": temp,
            "TMP": temp,
            "XDG_CACHE_HOME": cache,
            "LOCALAPPDATA": cache,
        }

    def run(
        self, *args: str, cwd: Path | None = None, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [PY, "-m", "unhunk", *args],
            cwd=cwd or self.root,
            env=self.env() | (env or {}),
            capture_output=True,
            encoding="utf-8",
            check=False,
            timeout=120,
        )

    def result(self, *args: str, cwd: Path | None = None) -> dict[str, Any]:
        """Run with JSON output and check that nothing in the checkout or temp changed."""
        before = self.snapshot()
        done = self.run("--base", "main~1", "--format", "json", *args, cwd=cwd)
        assert done.returncode in (0, 1), done.stderr
        assert self.snapshot() == before
        assert list(self.temp.iterdir()) == []
        data: dict[str, Any] = json.loads(done.stdout)
        return data

    def snapshot(self) -> dict[str, tuple[str, int]]:
        """Every byte in the checkout and in .git; timestamps too, except for git's objects."""
        found = {}
        for folder, folders, names in os.walk(self.root):
            for name in folders:
                found[os.path.join(folder, name) + "/"] = ("dir", 0)
            for name in names:
                path = Path(folder, name)
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                is_object = "objects" in path.relative_to(self.root).parts[:2]
                stamp = 0 if is_object else path.stat().st_mtime_ns
                found[str(path)] = (digest, stamp)
        return found


def statuses(data: dict[str, Any]) -> dict[str, str]:
    """Map 'path:line' (or 'path kind') to the verdict."""
    out = {}
    for h in data["hunks"]:
        key = f"{h['path']}:{h['new_start']}" if h["kind"] == "hunk" else f"{h['path']} {h['kind']}"
        out[key] = h["status"]
    return out


def link_folder(link: Path, target: Path) -> None:
    """A symlink, or on Windows a junction, which needs no privilege."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target)
