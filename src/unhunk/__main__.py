import sys

if __name__ == "__main__":
    # `python -m` puts the current directory first, which here is the repository under review: its
    # queue.py would be imported instead of Python's. `python -P -m unhunk` avoids it entirely.
    if not sys.flags.safe_path:
        del sys.path[0]

    from unhunk.cli import main

    sys.exit(main())
