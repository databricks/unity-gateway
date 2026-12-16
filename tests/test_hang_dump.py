"""A unit test that outlives the hang threshold leaves its node id and stacks on disk."""

import os
import subprocess
import sys
from pathlib import Path


def run_plugin(tmp_path, test_body, hang_dir):
    tests_dir = Path(__file__).resolve().parent
    module = tmp_path / "test_case.py"
    module.write_text("import time\n\ndef test_case():\n" + test_body, encoding="utf-8")
    env = dict(os.environ)
    # The child is a standalone session even when this test runs on an xdist worker.
    for name in (
        "UG_TEST_SHARD",
        "UG_TEST_SHARD_REPORT",
        "UG_QUARANTINE_FILE",
        "PYTEST_ADDOPTS",
        "PYTEST_XDIST_WORKER",
    ):
        env.pop(name, None)
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(tests_dir.parent), env.get("PYTHONPATH")])
    )
    if hang_dir is None:
        env.pop("UG_TEST_HANG_DIR", None)
    else:
        env["UG_TEST_HANG_DIR"] = str(hang_dir)
    env["UG_TEST_HANG_SECONDS"] = "0.3"
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "tests.hang_dump",
            "-n",
            "0",
            "--reruns",
            "0",
            "-q",
            "-p",
            "no:cacheprovider",
            "--rootdir",
            str(tmp_path),
            "-c",
            os.devnull,
            str(module),
        ],
        cwd=tests_dir.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def read_only_log(hang_dir):
    (path,) = hang_dir.glob("hang-main-*.log")
    return path.read_text(encoding="utf-8")


def test_slow_test_dumps_its_stack_and_still_passes(tmp_path):
    hang_dir = tmp_path / "hang"
    result = run_plugin(tmp_path, "    time.sleep(1.2)\n", hang_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    log = read_only_log(hang_dir)
    assert "start test_case.py::test_case" in log
    # The dump repeats while the test is still stuck and points at the blocking line.
    assert log.count('test_case.py", line 4 in test_case') >= 2, log


def test_fast_test_records_only_its_start(tmp_path):
    hang_dir = tmp_path / "hang"
    result = run_plugin(tmp_path, "    pass\n", hang_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    log = read_only_log(hang_dir)
    assert "start test_case.py::test_case" in log
    assert "most recent call first" not in log


def test_failure_is_reported_unchanged(tmp_path):
    result = run_plugin(tmp_path, "    time.sleep(0.6)\n    assert False\n", tmp_path / "hang")
    assert result.returncode == 1
    assert "1 failed" in result.stdout


def test_disabled_without_directory(tmp_path):
    result = run_plugin(tmp_path, "    time.sleep(0.6)\n", None)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not list(tmp_path.glob("**/hang-*.log"))


def test_unusable_directory_leaves_the_test_running(tmp_path):
    taken = tmp_path / "hang"
    taken.write_text("", encoding="utf-8")
    result = run_plugin(tmp_path, "    pass\n", taken)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
