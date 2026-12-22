"""Build a small synthetic repository in the temp directory, run unhunk on it, save the output.

Usage, from the repository root:  python docs/evidence/record.py
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).parent

BASE = {
    "shop/cart.py": """\
def total(prices):
    return sum(prices)


def shipping(weight):
    return 5
""",
    "tests/test_cart.py": """\
from shop.cart import shipping, total


def test_total():
    assert total([1, 2]) == 3


def test_shipping():
    assert shipping(1) == 5
""",
}
CHANGE = {
    "shop/cart.py": """\
def total(prices, discount=0):
    return max(sum(prices) - discount, 0)


# Flat rate, except for heavy parcels.
def shipping(weight):
    if weight > 20:
        return 9
    return 5
""",
    "shop/export.py": """\
def to_csv(rows):
    return "\\n".join(",".join(map(str, row)) for row in rows)
""",
    "tests/test_cart.py": BASE["tests/test_cart.py"]
    + """

def test_discount():
    assert total([10, 5], discount=2) == 13
""",
}


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        root = Path(folder)

        def git(*args: str) -> None:
            identity = ["-c", "user.name=Demo", "-c", "user.email=demo@example.invalid"]
            subprocess.run(["git", *identity, *args], cwd=root, check=True, capture_output=True)

        git("init", "-b", "main")
        git("config", "core.autocrlf", "false")
        for number, files in enumerate((BASE, CHANGE)):
            for name, content in files.items():
                path = root / name
                path.parent.mkdir(exist_ok=True)
                path.write_text(content, encoding="utf-8", newline="\n")
            git("add", "-A")
            git("commit", "-m", f"step {number}")
            if number == 0:
                git("switch", "-c", "feature")

        # `python` must mean this interpreter, wherever it is installed.
        path = os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]])
        command = ["python", "-m", "pytest", "-q"]
        for form, name in (("text", "demo.txt"), ("markdown", "demo.md"), ("json", "demo.json")):
            shown = f"unhunk --base main --format {form} --no-cache -- {' '.join(command)}"
            args = shown.removesuffix(f" -- {' '.join(command)}").split()[1:]
            done = subprocess.run(
                [sys.executable, "-m", "unhunk", *args, "--", *command],
                cwd=root,
                env=os.environ | {"PATH": path},
                capture_output=True,
                encoding="utf-8",
                check=False,
            )
            text = done.stdout
            if form == "text":
                text = f"$ {shown}\n{done.stderr}\n{done.stdout}\n$ echo $?\n{done.returncode}\n"
            (HERE / name).write_text(text, encoding="utf-8", newline="\n")
            print(f"{name}: exit code {done.returncode}")


if __name__ == "__main__":
    main()
