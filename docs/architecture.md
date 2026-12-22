# Architecture

| Module | Job |
|---|---|
| `changes.py` | Pure functions: diff positions to units, units to file contents, syntax checks. |
| `workspace.py` | Everything that calls git: the private repository, trees, worktrees, clean-up. |
| `process.py` | Runs a command with a timeout, an output limit, and an end for its child processes. |
| `engine.py` | Baseline, workers, cache, grouping, verdicts. |
| `report.py` | Text, Markdown, JSON. |
| `cli.py` | Options, signals, exit codes. |

## Why not `git worktree add` in the user's repository

A linked worktree shares the repository. The git manual says that "all refs starting with `refs/` are
shared" apart from three prefixes, and that "by default, the repository `config` file is shared across
all worktrees" ([git-worktree](https://git-scm.com/docs/git-worktree)). `refs/stash` is one of the
shared refs. A test suite that runs `git stash`, `git tag` or `git config` in such a worktree changes
the user's repository, and a killed run leaves an entry in `.git/worktrees`.

So unhunk runs `git init` in the temp directory and names the user's object directory in
`objects/info/alternates`, which "records paths to alternate object stores that this object store
borrows objects from" ([gitrepository-layout](https://git-scm.com/docs/gitrepository-layout)). New
objects go to the private store. The worktrees belong to the private repository. Branch, tag and
remote-tracking names are copied into its `packed-refs`, for tests that call `git describe`; no remote
is configured, so nothing leads back.

Commands in the user's repository are `rev-parse`, `for-each-ref`, `config --get-regexp`, `ls-files`
and `status`, with `GIT_OPTIONAL_LOCKS=0`, because `status` otherwise refreshes the index file.
Variables such as `GIT_DIR` are removed from the environment of git and of the tests. Hooks are off.

One visible trace is possible: when git is asked to write an object that already exists in the
borrowed store, it may update the timestamp of that object file. Its content does not change.

If unhunk is killed outright (`kill -9`, power loss), a folder `unhunk-*` stays in the temp directory.
Nothing refers to it, and it can be deleted.

## Units

`git diff-tree --raw -M` gives the changed files. For text files `git diff -U0` between the two blobs
gives positions, and only the `@@` headers are read. The reverted file is made by swapping line
ranges between the two versions as bytes, so there is no patch to apply, no fuzz, and line endings are
kept. The random test in `tests/test_changes.py` checks this against git.

A new file, a deletion, a type change, a binary change and a text file above 2 MB are one unit each. A
rename and a mode change are units next to the content hunks of the same file.

The result is written as a git tree. Its hash, with the commands and options that influence the
outcome, is the cache key.

## Between two runs in the same copy

Forced checkout of the head commit, `git clean -ffdx` except for what `--setup` and `--copy` made, then
`git read-tree --reset -u` to the wanted tree. `PYTHONDONTWRITEBYTECODE=1` is set because Python
checks `.pyc` files by modification time and size
([import reference](https://docs.python.org/3/reference/import.html#cached-bytecode-invalidation)), so
a quick revert of the same length could be missed, and because an interpreter inside the user's
checkout would write there.

## Verdicts

- Exit code 0 is a pass and anything else a failure, except 125 and `--broken-exit`, which mean "cannot
  be tested". `git bisect run` gives 125 the same meaning
  ([git-bisect](https://git-scm.com/docs/git-bisect)).
- A unit "cannot be reverted alone" when a Python file that parsed before does not parse any more,
  when a file would sit where a folder is, or when `--build` fails.
- For such a unit, all units together are tried first. If that builds, halves, quarters and so on of
  the others are dropped while it still builds. This is the idea of delta debugging (Zeller and
  Hildebrandt, [Simplifying and Isolating Failure-Inducing
  Input](https://www.st.cs.uni-saarland.de/papers/tse2002/), 2002), reduced to one direction. At most
  60 builds are spent on one unit; past that the group is valid but may be larger than needed.
- A group's result is given to the unit that needed the group. Its partners keep their own results.
  If a partner is covered by itself, the group is covered as well, and the report shows the partners.

The syntax check uses the Python that runs unhunk. If the head version of a file does not parse with it
either, the check has no opinion.

## Interruption

Child processes get their own process group, so the terminal's Ctrl+C reaches only unhunk. It stops the
children with their descendants (`taskkill /T` on Windows, `killpg` elsewhere), waits for the workers,
and deletes the folder while further signals are ignored. Finished results are already in the cache.
