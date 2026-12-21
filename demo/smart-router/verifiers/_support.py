"""Trusted verifier utilities; never import candidate code in this process."""

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from contextlib import contextmanager

IGNORED_DIRECTORIES = {".git", "__pycache__", ".pytest_cache"}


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


@contextmanager
def _candidate_group(process):
    if os.name != "nt":
        try:
            yield
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        return

    # Assign the interpreter before giving it any code on stdin. The job keeps
    # tracking descendants even after their parent exits and its PID is reused.
    import ctypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = ctypes.c_void_p
    kernel.CreateJobObjectW.argtypes = [handle, ctypes.c_wchar_p]
    kernel.CreateJobObjectW.restype = handle
    kernel.AssignProcessToJobObject.argtypes = [handle, handle]
    kernel.TerminateJobObject.argtypes = [handle, ctypes.c_uint]
    kernel.CloseHandle.argtypes = [handle]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not kernel.AssignProcessToJobObject(job, int(process._handle)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            if not kernel.TerminateJobObject(job, 1):
                raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(job)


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


def _run_candidate(code, cwd, timeout):
    # Inherited output pipes would keep communicate() blocked on a background
    # child even when the test runner has already finished.
    with _forward_termination(), tempfile.TemporaryFile() as output:
        with subprocess.Popen(
            [sys.executable, "-I", "-B", "-"],
            cwd=cwd,
            env=candidate_environment(),
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        ) as process:
            try:
                with _candidate_group(process):
                    process.communicate(input=code.encode("utf-8"), timeout=timeout)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=10)
        size = output.seek(0, os.SEEK_END)
        output.seek(max(0, size - 32768))
        return process.returncode, output.read().decode("utf-8", errors="replace")


def candidate_environment():
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("TINYLEDGER_") and key != "TL_RETRIES"
    }


def run_suite(candidate, start, pattern, top, timeout, *, expect_failure=False):
    # Bind the runner before discovery imports project code. A successful
    # interpreter exit alone does not establish that unittest ran any tests.
    code = f"""
import sys, unittest
run = unittest.TextTestRunner(verbosity=2).run
sys.path.insert(0, {str(candidate)!r})
suite = unittest.TestLoader().discover({str(start)!r}, pattern={pattern!r}, top_level_dir={str(top)!r})
count = suite.countTestCases()
result = run(suite)
if not count or result.testsRun != count or result.errors or result.skipped:
    sys.exit(2)
print("UG_TEST_RESULT", result.testsRun, len(result.failures), flush=True)
sys.exit(0 if result.wasSuccessful() else 1)
"""
    rc, output = _run_candidate(code, candidate, timeout)
    lines = output.strip().splitlines()
    summary = re.fullmatch(r"UG_TEST_RESULT ([1-9][0-9]*) ([0-9]+)", lines[-1]) if lines else None
    if summary is None or not re.search(rf"^Ran {summary[1]} tests? in ", output, re.MULTILINE):
        return False, "Missing unittest completion summary. " + output[-7800:]
    if expect_failure:
        ok = rc == 1 and summary[2] != "0"
    else:
        ok = rc == 0 and summary[2] == "0"
    return ok, "\n".join(lines[:-1])[-8000:]


def run_test_checks(workdir, hidden_directory, *, timeout=60):
    _reject_symlinks(workdir)
    results = []
    with tempfile.TemporaryDirectory(prefix="tinyledger-verify-") as folder:
        candidate = Path(folder) / "project"
        shutil.copytree(workdir, candidate, ignore=_ignore)
        hidden = Path(folder) / "hidden"
        shutil.copytree(hidden_directory, hidden, ignore=_ignore)
        suites = [
            ("project_suite", candidate / "tests", "test*.py", candidate),
            ("hidden_suite", hidden, "test_hidden.py", hidden),
        ]
        for name, start, pattern, top in suites:
            try:
                ok, output = run_suite(candidate, start, pattern, top, timeout)
                results.append(check(name, ok, output))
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
