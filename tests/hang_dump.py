"""Dump every thread's stack when one unit test runs too long, without stopping it.

A unit shard that hangs is cancelled at the job timeout with no log, JUnit or shard report, so
the stuck test is unknown. Under ``UG_TEST_HANG_DIR``, each pytest process writes the node id of
every test it starts to its own file there (named by xdist worker and pid, so a child pytest that
a test starts cannot write into its parent's file), and faulthandler appends all stacks to that
file after the test has run ``UG_TEST_HANG_SECONDS`` (default 120; the slowest Windows unit test has
taken 80 s), repeating at that interval. CI uploads the directory when a shard fails or is
cancelled. Test results, timeouts and retries are unchanged.
"""

import faulthandler
import os
import time
from pathlib import Path

import pytest

# None until opened; False when the directory is unusable.
_log = None


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    directory = os.environ.get("UG_TEST_HANG_DIR")
    if not directory:
        return (yield)
    global _log
    if _log is None:
        worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
        try:
            Path(directory).mkdir(parents=True, exist_ok=True)
            # faulthandler writes to the descriptor, so the file stays open for the session.
            _log = open(Path(directory) / f"hang-{worker}-{os.getpid()}.log", "a", encoding="utf-8")
        except OSError:
            # An unusable directory must not stop the tests it observes.
            _log = False
    if not _log:
        return (yield)
    _log.write(f"{time.strftime('%H:%M:%S')} start {item.nodeid}\n")
    _log.flush()
    faulthandler.dump_traceback_later(
        float(os.environ.get("UG_TEST_HANG_SECONDS", "120")), repeat=True, file=_log
    )
    try:
        return (yield)
    finally:
        faulthandler.cancel_dump_traceback_later()
