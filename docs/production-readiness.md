# Production readiness

Version 0.1.0 is an early release. This is what has been checked, and what has not.

| Area | State |
|---|---|
| Checkout, index, refs, stash and configuration unchanged | Tested by hashing every file before and after, with a test command that runs `git stash clear`, `branch -D`, `push`, `gc` and more; also after Ctrl+C, with links and junctions left in the copy, and with a filter program configured. |
| Windows 11, Python 3.13, git 2.55 | Full suite run. |
| Linux (Ubuntu under WSL 2), Python 3.14, git 2.53 | Full suite run, without the Node.js test. |
| macOS | Not run. |
| Repositories used | Small synthetic ones made by the tests. Not measured on large repositories. |
| Python and Node.js projects | Tested end to end. Other languages use the same path but have no test of their own. |
| Untrusted changes | Not a sandbox. File names and code in reports are escaped. |

Known weak spots:

- On Linux and macOS, a background process that starts its own session outlives the test command.
- On Windows, a read-only file that the tests hard-linked into the copy from elsewhere cannot be deleted
  without changing the original. unhunk leaves it, stops and names the folder.
- A flaky test that fails during exactly one revert is not detected.
- With `--jobs` above 1, tests that share a port or a database can clash. The baseline runs all copies
  at once to show this early, but a rare clash can get through.
- Each run checks out the whole tree. Large repositories need the disk space and time for that.
- Many small git processes are started. On Windows that adds a noticeable fraction of a second to
  each hunk.
