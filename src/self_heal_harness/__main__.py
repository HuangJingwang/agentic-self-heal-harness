"""Module entrypoint for `python3 -m self_heal_harness`."""

from __future__ import annotations

import sys

from self_heal_harness.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
