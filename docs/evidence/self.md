# unhunk on its own second commit

Range `729f334edb..d9f900be72` of this repository, Windows 11, 22 December 2026. Because unhunk is
installed in editable mode here, each copy got an environment of its own through `--setup`:

```console
unhunk --base 729f334edb --jobs 1 --no-cache --timeout 200 --skip "docs/**" --skip ".github/**" --shell
  --setup "python -m venv .venv && .venv\Scripts\python -m pip install -q -e . pytest pytest-xdist"
  -- ".venv\Scripts\python -m pytest -q -n 2 tests/test_report.py tests/test_process.py
      tests/test_end_to_end.py -k \"report or command or markdown or missing or shell\""
```

```text
baseline green, 2 of 2 runs, 8.1 s
[1/6] covered      #1 src/unhunk/engine.py:26 (9.0 s)
[2/6] covered      #2 src/unhunk/engine.py:280-281 (7.8 s)
[3/6] covered      #3 src/unhunk/process.py:35-38 (2.5 s)
[4/6] covered      #4 src/unhunk/process.py:78 (8.4 s)
[5/6] unproven     #5 src/unhunk/process.py:126 (8.9 s)
[6/6] unproven     #6 src/unhunk/report.py:162 (8.7 s)
```

Both unproven hunks were real gaps: the error for a program that exists but cannot be started, and the
removal of extra blank lines in the Markdown report. The next commit adds a test for each. The whole
run, with setup, took 2 minutes and 6 seconds.
