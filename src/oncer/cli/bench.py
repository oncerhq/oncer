"""`oncer bench`: the published benchmark, which lives in the repository."""

import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

CLONE_HINT = (
    "oncer bench runs from a checkout of the repository: git clone"
    " https://github.com/oncerhq/oncer && cd oncer && uv run oncer bench"
)


USAGE = """\
usage: oncer bench [BENCHMARK OPTIONS]

Run the published benchmark: naive retries, check-then-retry and Oncer
against the demo CRM.
It runs from a checkout of the repository; there, oncer bench --help lists
the benchmark's own options."""


def find_checkout(start: Path) -> Path | None:
    """The nearest folder at or above `start` that holds apps/bench."""
    for folder in (start, *start.parents):
        if (folder / "apps" / "bench" / "__main__.py").is_file():
            return folder
    return None


def run_bench(arguments: Sequence[str], start: Path | None = None) -> int:
    """Run `python -m apps.bench` in the checkout; without one, say how to get it."""
    checkout = find_checkout(start or Path.cwd())
    if checkout is None:
        if "-h" in arguments or "--help" in arguments:
            print(USAGE)
            return 0
        print(CLONE_HINT, file=sys.stderr)
        return 1
    command = [sys.executable, "-m", "apps.bench", *arguments]
    return subprocess.run(command, cwd=checkout, check=False).returncode
