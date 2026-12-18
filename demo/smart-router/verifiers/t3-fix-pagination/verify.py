"""Check API regression constraints and hidden pagination boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _support import entrypoint, run_test_checks, unchanged_check


def verify(workdir, original):
    return [unchanged_check(workdir, original, subtree="tests")] + run_test_checks(
        workdir, Path(__file__).resolve().parent,
    )


if __name__ == "__main__":
    raise SystemExit(entrypoint("t3-fix-pagination", verify))
