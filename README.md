# unhunk

Reverts each hunk of your change and reports the ones no test notices.

The tests are green. Would they still be green if part of the change were missing? unhunk
splits the diff against a base branch into hunks, puts them back one at a time in a private
copy of the repository, and runs your test command each time. If the tests pass without a hunk,
nothing proves that the hunk is needed or right.

It is for people who review large pull requests, many of them written by AI agents now, and for
authors who want to know what to test before they ask for a review. It works with any language
and any test command that uses exit codes.

## Output

unhunk also [found two untested hunks in itself](docs/evidence/self.md). The example below is from a
small synthetic repository ([how it was recorded](docs/evidence/record.py),
[Markdown](docs/evidence/demo.md) and [JSON](docs/evidence/demo.json) versions):

```text
$ unhunk --base main --format text --no-cache -- python -m pytest -q
baseline green, 2 of 2 runs, 0.3 s
[1/3] unproven     #2 shop/cart.py:7-8 (0.3 s)
[2/3] covered      #1 shop/cart.py:1-2 (0.3 s)
[3/3] unproven     #3 shop/export.py (new file) (0.3 s)

unhunk 0.1.0  4fb46e898f..5d207884fa
command  python -m pytest -q  (no shell)

UNPROVEN: the tests pass without these
  #2   shop/cart.py:7-8
       tests still pass
         +    if weight > 20:
         +        return 9
  #3   shop/export.py (new file)
       tests still pass
         +def to_csv(rows):
         +    return "\n".join(",".join(map(str, row)) for row in rows)

COVERED: the test command fails without these
  #1   shop/cart.py:1-2
       tests fail (exit code 1)

Skipped
  shop/cart.py:5: only comments or layout
  tests/test_cart.py: matches a skip glob

3 hunks: 2 unproven, 1 covered, 0 inconclusive

$ echo $?
1
```

## Quick start

You need Python 3.13 or newer and git 2.31 or newer. There are no other dependencies.

```console
git clone https://github.com/sumedhasedhain/unhunk
cd unhunk
python -m pip install .
```

Then, in the repository you want to examine, with your work committed:

```console
unhunk --base main -- python -m pytest -q
```

If pip's script folder is not on your PATH, write `python -P -m unhunk` instead of `unhunk`. The `-P`
matters: without it Python looks for modules in the current directory first, which here is the
repository you are examining.

## Usage

```console
unhunk --base REF [options] -- TEST COMMAND
```

The change is everything from the merge base of `REF` and `HEAD` up to `HEAD`, as in a pull
request. Uncommitted work is not included; unhunk tells you when there is some.

Results:

| Result | Meaning |
|---|---|
| covered | The test command fails without the hunk. |
| unproven | The test command still passes without the hunk. |
| inconclusive | No answer: the result does not build, timed out, or exited with 125. |

"Covered" means that something failed. That can be an assertion, a crash on import because a name is
gone, or code that no longer compiles. unhunk rules out the last one for Python. For other languages
give `--build` a compiler or syntax check; without it the report says which hunks are in doubt.

Options that matter most:

| Option | Effect |
|---|---|
| `--build CMD` | Runs before the tests. If it fails, the hunk is not counted as covered. |
| `--setup CMD` | Runs once in each copy, for example `--setup "npm ci"`. |
| `--copy PATH` | Copies an untracked path such as `node_modules` into each copy. |
| `--jobs N` | Number of copies used at the same time, 1 to 16. The default is 2. |
| `--skip GLOB` | Leaves out more files. `**` crosses directories. Repeatable. |
| `--no-default-skips` | Also tries tests, documentation and lock files. |
| `--context N` | Joins nearby hunks as `git diff -U<N>` does: fewer runs, coarser answers. |
| `--timeout S` | Limit for one command. The default is 10 s plus 5 times the baseline. |
| `--broken-exit CODE` | Another exit code that means inconclusive, such as 2 for pytest collection errors. |
| `--format text\|markdown\|json` | What goes to standard output. Progress goes to standard error. |
| `--max-unproven N` | Exit with 1 above this number. The default is 0. |
| `--max-inconclusive N` | The same for inconclusive hunks. No limit by default. |
| `--shell` | Runs your commands through the shell. Without it no shell is involved. |
| `--list` | Shows the hunks and runs nothing. |
| `--no-cache` | Ignores earlier results. |

`unhunk --help` lists them all. Exit codes: 0 within the limits, 1 too many unproven or
inconclusive hunks, 2 no result (wrong usage, red or flaky baseline), 130 interrupted.

A Node.js project:

```console
unhunk --base main --setup "npm ci" --build "npx tsc --noEmit" -- npm test
```

A comment for a pull request, never failing the job because of unproven hunks:

```console
unhunk --base origin/main --max-unproven 100000 --format markdown -- npm test > comment.md
```

In CI, fetch the full history first (`fetch-depth: 0` with `actions/checkout`).

## How it works

1. A private repository is made in the temp directory. It reads objects from yours. Branch and tag
   names, line-ending settings, attributes and filter settings are copied; there is no stash, hook or remote.
   Everything happens in copies checked out from it, which hold committed files only.
2. The unchanged head is tested at least twice, on all copies at once. If it is red or flaky,
   unhunk stops: a revert would prove nothing.
3. Each hunk, new file, deletion, rename, mode change or binary change is reverted by itself, and
   the build and test commands run. Python hunks that change only comments or layout are skipped.
4. A hunk that cannot be reverted alone, because Python cannot compile the result, it does not pass
   `--build`, or puts a file where a folder is, is reverted together with other hunks,
   none of which can be left out. The report names them. If the tests fail because of those others
   already, the result is inconclusive.
5. After every 10 hunks per copy, and at the end, the unchanged head is tested again. If it fails now,
   the run stops and the results since the last such check are thrown away.

Results are kept per file tree and command in your cache directory (`%LOCALAPPDATA%\unhunk`, or
`$XDG_CACHE_HOME/unhunk`, or `~/.cache/unhunk`), so an interrupted run goes on from the last check.
Test output is not stored. Delete the directory whenever you like. The cache knows the contents of
`--copy` paths, but not about environment variables, installed packages or services: use
`--no-cache` after changing those.

More in [docs/architecture.md](docs/architecture.md).

## Safety

What unhunk itself does:

- It writes only to a new folder in the temp directory and to its cache. It refuses to run when either
  of them is inside a checkout of the repository.
- In your repository it runs git commands that read, without your hooks and filter programs. Your files,
  index, refs, stash and configuration stay the same bytes, also after Ctrl+C. The one trace git can
  leave is a newer timestamp on an object file that it was asked to write and already had.
- Before it uses a copy again, it deletes everything the tests left there, without following links or
  junctions, and it never trusts the copy's own `.git`.
- It never starts a git that lies in the repository under review.

What it cannot do:

- It runs your test command, and so the code of the change. That is not a sandbox: this code can do
  whatever you can do, including writing to your checkout by its absolute path. Run unhunk on changes
  whose tests you would run anyway.
- When files are checked out into a copy, git runs the filter programs from your configuration there,
  as it does for you. Git LFS files stay pointers.
- On Windows, `.cmd` programs such as `npm` are run by `cmd.exe` even without `--shell`. Windows works
  that way.

## Limits

- One failing test covers a whole hunk. Adjacent changed lines are one hunk, and a new file is one
  hunk however long it is: a single test that touches a new module of 500 lines makes it covered.
  Coverage or mutation testing tells you more about new files.
- An editable install (`pip install -e`) points at your checkout, so the tests would never see the
  copy and every hunk would look unproven. unhunk warns when nothing was noticed at all.
  Install into the copy with `--setup`, or set the import path relative to it.
- The run takes about (hunks + 3) x the time of your tests / jobs, and each run checks out all files
  again. Give a fast, relevant test command.
- A hunk may be right and unproven: logging, comments in languages other than Python, performance
  work. The report is a list of questions, not of defects.
- A test that fails at random during one revert makes that hunk look covered.
- Submodules are not checked out. On Windows, changes of the executable bit are skipped.
- Files that `--setup` or `--copy` made stay between runs, and tests can change their contents.

## Compared with

Based on the pages linked here, read on 22 December 2026.

| Tool | What it does | Difference |
|---|---|---|
| [mutmut](https://github.com/boxed/mutmut) | Mutates Python code and runs pytest. | One language; finer questions about each line. |
| [StrykerJS](https://stryker-mutator.io/docs/stryker-js/incremental/) | Mutates JavaScript and TypeScript, incrementally. | The same. |
| [cargo-mutants `--in-diff`](https://mutants.rs/in-diff.html) | Mutates Rust in the regions of a diff. | The same. |
| [teeth](https://pypi.org/project/teeth/) | Mutates changed lines in Python, JS/TS, Go and Rust. | Needs operators for the language; asks "what if this line were subtly wrong", not "what if it were missing". |
| [unfaked](https://github.com/cmun2/unfaked) | Reverts the changed source files and reports *added tests* that still pass. | The closest published tool found so far. It judges the tests; unhunk judges each hunk, and runs any command. |
| [hunkproof](https://github.com/JulienAu/hunkproof) | Reads agent transcripts and shows after which hunks something was run. | Needs no test run, and does not ask whether a test would notice. |

Reverting units of a patch and rerunning the tests is also the core of Delta Residue Attribution in
[Goel et al., arXiv:2611.34875](https://arxiv.org/abs/2611.34875), a study of unneeded edits by
coding agents, and some projects keep a script of their own for it. unhunk was written independently
and is a tool for a branch under review.

Mutation testing asks more of your tests than unhunk does. If you have it and it is fast enough,
keep it. unhunk needs no operators, so it covers configuration, SQL, templates and any language, and
one run per hunk is few runs.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md), [ROADMAP.md](ROADMAP.md) and
[docs/production-readiness.md](docs/production-readiness.md). MIT licence.
