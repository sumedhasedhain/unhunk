# Contributing

```console
python -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e . build mypy pip-audit pytest pytest-xdist ruff
.venv/bin/python -m ruff format --check .
.venv/bin/python -m ruff check .
.venv/bin/python -m mypy --platform linux
.venv/bin/python -m mypy --platform win32
.venv/bin/python -m pytest
.venv/bin/python -m pip_audit --skip-editable
```

On Windows the interpreter is `.venv\Scripts\python.exe`. The Node.js test is skipped without Node.js.

- Runtime code uses the standard library only.
- Tests work on repositories they create themselves. `Repo.result` compares every file of the checkout
  before and after a run; use it for new end-to-end tests.
- A change to a command that runs in the user's repository needs a test in `tests/test_safety.py`.
- After changing the output, run `python docs/evidence/record.py` and update the README.
