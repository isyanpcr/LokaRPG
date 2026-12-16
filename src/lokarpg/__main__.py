"""Module entrypoint for `python -m lokarpg`."""

from __future__ import annotations

from lokarpg.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
