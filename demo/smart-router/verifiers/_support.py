"""Trusted verifier utilities; never import candidate code in this process."""

import argparse
import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from contextlib import contextmanager

IGNORED_DIRECTORIES = {".git", "__pycache__"}


def check(name, ok, detail):
    return {"name": name, "ok": bool(ok), "detail": str(detail)}


def snapshot(root, exclude_answer=False):
    """Compare file contents and permissions, excluding harness and Python caches."""
    result = {}
    for directory, directories, files in os.walk(root, followlinks=False):
        directories[:] = sorted(d for d in directories if d not in IGNORED_DIRECTORIES)
        for name in directories + sorted(files):
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if exclude_answer and relative == "ANSWER.json":
                continue
            if name.endswith((".pyc", ".pyo")):
                continue
            mode = stat.S_IMODE(path.lstat().st_mode)
            if path.is_symlink():
                result[relative] = ("symlink", os.readlink(path), mode)
            elif path.is_file():
                result[relative] = ("file", hashlib.sha256(path.read_bytes()).hexdigest(), mode)
    return result


def unchanged_check(workdir, original, subtree=None, exclude_answer=False):
    left = workdir / subtree if subtree else workdir
    right = original / subtree if subtree else original
    actual = snapshot(left, exclude_answer=exclude_answer)
    expected = snapshot(right, exclude_answer=exclude_answer)
    changed = sorted(
        key for key in actual.keys() | expected.keys() if actual.get(key) != expected.get(key)
    )
    return check(
        "tests_unchanged" if subtree else "project_unchanged",
        not changed,
        "unchanged" if not changed else "changed files: " + ", ".join(changed),
    )


def tests_added_check(workdir, original):
    actual = snapshot(workdir / "tests")
    expected = snapshot(original / "tests")
    changed = sorted(
        key
        for key in actual
        if key.endswith(".py")
        and Path(key).name.startswith("test_")
        and actual[key] != expected.get(key)
    )
    return check(
        "regression_tests_added",
        bool(changed),
        ", ".join(changed) if changed else "add or extend a test module under tests/",
    )


def _ignore(directory, names):
    return [
        name for name in names if name in IGNORED_DIRECTORIES or name.endswith((".pyc", ".pyo"))
    ]


def _reject_symlinks(root):
    for directory, directories, files in os.walk(root, followlinks=False):
        directories[:] = [name for name in directories if name not in IGNORED_DIRECTORIES]
        for name in directories + files:
            path = Path(directory) / name
            if path.is_symlink():
                raise ValueError(f"candidate contains a symlink: {path.relative_to(root)}")


def _kill_group(process):
    if os.name == "nt":
        taskkill = shutil.which("taskkill.exe")
        if taskkill:
            subprocess.run(
                [taskkill, "/T", "/F", "/PID", str(process.pid)], capture_output=True, timeout=10
            )
        if process.poll() is None:
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(timeout=10)


@contextmanager
def _forward_termination():
    # Candidate tests own a separate group. Give an outer verifier timeout a chance
    # to stop that group before this process exits.
    previous = signal.getsignal(signal.SIGTERM)

    def interrupted(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _run_candidate(argv, cwd, environ, timeout):
    with _forward_termination():
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=environ,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if os.name == "nt"
            else 0,
        )
        try:
            stdout, stderr = process.communicate(timeout=timeout)
            return process.returncode, stdout + stderr
        except BaseException:
            _kill_group(process)
            process.communicate(timeout=10)
            raise
        finally:
            _kill_group(process)


def run_test_checks(workdir, hidden_directory, *, timeout=60):
    _reject_symlinks(workdir)
    results = []
    with tempfile.TemporaryDirectory(prefix="tinyledger-verify-") as folder:
        candidate = Path(folder) / "project"
        shutil.copytree(workdir, candidate, ignore=_ignore)
        suites = [
            ("project_suite", candidate / "tests", "test*.py", candidate),
            ("hidden_suite", hidden_directory, "test_hidden.py", hidden_directory),
        ]
        for name, start, pattern, top in suites:
            code = (
                "import sys, unittest; "
                f"sys.path.insert(0, {str(candidate)!r}); "
                f"suite = unittest.TestLoader().discover({str(start)!r}, "
                f"pattern={pattern!r}, top_level_dir={str(top)!r}); "
                "count = suite.countTestCases(); "
                "result = unittest.TextTestRunner(verbosity=2).run(suite); "
                "sys.exit(0 if count > 0 and result.wasSuccessful() else 1)"
            )
            # Configuration inherited from the user's shell must not change a task.
            environ = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith("TINYLEDGER_") and key != "TL_RETRIES"
            }
            try:
                returncode, output = _run_candidate(
                    [sys.executable, "-I", "-B", "-c", code], candidate, environ, timeout
                )
                results.append(check(name, returncode == 0, output.strip()[-8000:]))
            except subprocess.TimeoutExpired:
                results.append(check(name, False, f"test suite exceeded {timeout} seconds"))
    return results


def entrypoint(task, verify):
    parser = argparse.ArgumentParser()
    parser.add_argument("--workdir", required=True, type=Path)
    parser.add_argument("--original", required=True, type=Path)
    args = parser.parse_args()
    try:
        workdir = args.workdir.resolve(strict=True)
        original = args.original.resolve(strict=True)
        if not workdir.is_dir() or not original.is_dir():
            raise ValueError("workdir and original must be directories")
        checks = verify(workdir, original)
    except Exception as exc:
        checks = [check("verifier_error", False, f"{type(exc).__name__}: {exc}")]
    passed = bool(checks) and all(item["ok"] for item in checks)
    print(json.dumps({"task": task, "passed": passed, "checks": checks}, sort_keys=True))
    return 0 if passed else 1
