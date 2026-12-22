# Architecture

| Module | Job |
|---|---|
| `changes.py` | Pure functions: diff positions to units, units to file contents, syntax checks. |
| `workspace.py` | Everything that calls git: the private repository, trees, copies. |
| `files.py` | Deleting, listing and hashing files without following links. |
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
objects go to the private store. Branch, tag and remote-tracking names are copied into its
`packed-refs`, for tests that call `git describe`; no remote is configured, so nothing leads back.

Commands in the user's repository are `rev-parse`, `for-each-ref`, `config --get-regexp`, `ls-files`,
`worktree list` and `status`. `status` gets `GIT_OPTIONAL_LOCKS=0`, because it otherwise refreshes the
index file, and all `filter.*` drivers switched off, because it otherwise runs the user's clean filters
(Git LFS writes objects from there). Hooks and fsmonitor are off. Variables such as `GIT_DIR` and `PWD`
are removed from the environment of git and of the tests. The git program is looked up once in the
absolute folders of PATH, leaving out the repository itself, because Windows would try the current
directory first.

When git is asked to write an object that already exists in the borrowed store, it may update the
timestamp of that object file. Its content does not change.

If unhunk is killed outright (`kill -9`, power loss), a folder `unhunk-*` stays in the temp directory.
Nothing refers to it, and it can be deleted. On Windows the test processes end with unhunk.

## Copies are not trusted

The tests can leave anything in a copy: a junction to the checkout in place of a source folder, a deleted
or rewritten `.git`, `core.worktree` pointing elsewhere. So git never works on a copy as the tests left
it. Before each run:

1. The copy, the private repository and the template must still be real folders where unhunk made them.
2. Everything is deleted, except files that `--setup` or `--copy` made. Links and junctions are removed as
   links. A kept folder that has become a link is removed too, and the copy is made again.
3. If a kept file or link is where the wanted tree has a file or folder, the result is inconclusive.
4. `git read-tree --reset -u` writes all files of the wanted tree. `GIT_DIR`, `GIT_WORK_TREE`,
   `GIT_INDEX_FILE` and `GIT_CEILING_DIRECTORIES` are given explicitly.
5. A fresh `.git` for the tests is put in from a template. unhunk never reads it.

Writing all files again costs time, but attributes, line endings and timestamps are right for each
tree. `GIT_CEILING_DIRECTORIES` is also set for the tests, so their git cannot find a repository above the
copy.

Commands are ended with everything they started before step 1: with a job object on Windows, with the
process group elsewhere. A process that starts a session of its own on Linux or macOS escapes this.

`PYTHONDONTWRITEBYTECODE=1` is set for the tests because Python checks `.pyc` files by modification time
and size ([import reference](https://docs.python.org/3/reference/import.html#cached-bytecode-invalidation)),
so a quick revert of the same length could be missed in kept files, and because an interpreter inside the
user's checkout would write there.

## Units

`git diff-tree --raw -M` gives the changed files. For text files `git diff -U0` between the two blobs
gives positions, and only the `@@` headers are read. The reverted file is made by swapping line
ranges between the two versions as bytes, so there is no patch to apply, no fuzz, and line endings are
kept. The random test in `tests/test_changes.py` checks this against git.

A new file, a deletion, a type change, a binary change and a text file above 2 MB are one unit each. A
rename and a mode change are units next to the content hunks of the same file.

The result is written as a git tree. Its hash, with the commands and options that influence the
outcome, is the cache key.

## Cache

A result is written only after the unchanged head has passed again behind it; until then it is held in
memory. The check runs after every 10 hunks per copy and at the end, so an interruption loses at most that
many results. The key also has the contents of `--copy` paths.

## Verdicts

- Exit code 0 is a pass and anything else a failure, except 125 and `--broken-exit`, which mean "cannot
  be tested". `git bisect run` gives 125 the same meaning
  ([git-bisect](https://git-scm.com/docs/git-bisect)).
- A unit "cannot be reverted alone" when a Python file that compiled at the head does not compile any more,
  when a file would sit where a folder is, or when `--build` fails.
- For such a unit, all units together are tried first. If that builds, halves, quarters and so on of
  the others are dropped while it still builds. This is the idea of delta debugging (Zeller and
  Hildebrandt, [Simplifying and Isolating Failure-Inducing
  Input](https://www.st.cs.uni-saarland.de/papers/tse2002/), 2002), reduced to one direction. The result
  cannot be reduced by a single unit, but a smaller set of others may exist. At most
  60 builds are spent on one unit; past that the group is valid but may be larger than needed.
- A group's result is given to the unit that needed the group. Its partners keep their own results.
  If the partners alone make the tests fail, the unit is inconclusive.
- A deleted Python file that never compiled is tried, but a failure with it back is inconclusive.

The check calls `compile()` of the Python that runs unhunk, since `ast.parse` accepts code that the compiler
rejects. If the head version of a file does not compile with it either, the check has no opinion.

## Interruption

Child processes get their own process group, so the terminal's Ctrl+C reaches only unhunk. The first
signal switches further ones off. Then unhunk ends the children with their descendants, waits for the
workers and deletes the folder.
