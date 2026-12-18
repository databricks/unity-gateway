"""Check export previews, normal exports, and candidate regression tests."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _support import entrypoint, run_test_checks, tests_added_check


def verify(workdir, original):
    return [tests_added_check(workdir, original)] + run_test_checks(
        workdir, Path(__file__).resolve().parent,
    )


if __name__ == "__main__":
    raise SystemExit(entrypoint("t5-add-dry-run", verify))
