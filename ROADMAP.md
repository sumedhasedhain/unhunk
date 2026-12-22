# Roadmap

Not in 0.1, in rough order of use:

- Rerun a failing revert to rule out a flaky test before calling the hunk covered.
- Include staged or uncommitted work.
- Group hunks for exit codes given with `--broken-exit`, not only for `--build` and Python syntax.
- A configuration file. It has to come from the base commit, because a pull request must not be able to
  choose the command that judges it.
- End background processes on Windows after a successful run (job objects).
- Check out submodules and Git LFS files.
