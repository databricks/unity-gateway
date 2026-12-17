"""Run the submitted tests against independent expiry and minimum-spend mutations."""

import subprocess
import sys
import shutil
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _support import candidate_environment, check, entrypoint, unchanged_check, _run_candidate, _reject_symlinks, _ignore


def verify(workdir, original):
    _reject_symlinks(workdir)
    results = [unchanged_check(workdir, original, subtree="tinyledger")]
    test = workdir / "tests/test_discounts.py"
    if not test.is_file():
        return results + [check("test_file", False, "Missing tests/test_discounts.py")]
    for name, old, new in [
        ("original", "", ""),
        ("minimum", "subtotal < self.minimum_subtotal", "subtotal <= self.minimum_subtotal"),
        ("expiry", "as_of > self.expires_on", "as_of >= self.expires_on"),
        ("expired", "as_of > self.expires_on", "False"),
        ("below_minimum", "subtotal < self.minimum_subtotal", "False"),
    ]:
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder) / "candidate"
            shutil.copytree(original, project, ignore=_ignore)
            shutil.copy2(test, project / "tests/test_discounts.py")
            path = project / "tinyledger/discounts.py"
            if old:
                path.write_text(path.read_text().replace(old, new))
            code = "import sys; sys.path.insert(0,'.'); import unittest; unittest.main(module=None)"
            try:
                rc, out = _run_candidate(
                    [sys.executable, "-I", "-B", "-c", code, "tests.test_discounts"],
                    project,
                    candidate_environment(),
                    15,
                )
            except subprocess.TimeoutExpired:
                results.append(check(name, False, "test exceeded 15 seconds"))
                continue
            results.append(
                check(name, rc == 0 if not old else rc == 1 and "FAIL:" in out, out[-800:])
            )
    return results


if __name__ == "__main__":
    raise SystemExit(entrypoint("t2-coupon-boundaries", verify))
