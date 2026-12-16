"""Dump every thread's stack when one unit test runs too long, without stopping it.

A unit shard that hangs is cancelled at the job timeout with no log, JUnit or shard report, so
the stuck test is unknown. Under ``UG_TEST_HANG_DIR``, each pytest process writes the node id of
every test it starts to its own file there (named by xdist worker and pid, so a child pytest that
a test starts cannot write into its parent's file). A daemon watchdog appends all stacks to that
file once a test has run ``UG_TEST_HANG_SECONDS`` (default 120; the slowest Windows unit test has
taken 80 s), repeating at that interval. CI uploads the directory when a shard fails or is
cancelled. Test results, timeouts and retries are unchanged.
"""

import faulthandler
import os
import threading
from pathlib import Path

# Tests patch the time module; the watchdog keeps the real clock and never calls their sleep.
from time import monotonic, strftime

import pytest

# None until opened; False when the directory is unusable.
_log = None
# (node id, monotonic start) of the running test.
_running = None
# Never set: a sleep that tests patching time.sleep cannot observe.
_tick = threading.Event()


def _watch(seconds):
    # faulthandler.dump_traceback_later dumps without the GIL and can crash a running test;
    # dumping from a Python thread holds the GIL, so the frames it reads are consistent.
    dumped = None
    while True:
        _tick.wait(min(seconds / 4, 5))
        running = _running
        if running is None:
            continue
        nodeid, started = running
        since = started if dumped is None or dumped[0] != running else dumped[1]
        now = monotonic()
        if now - since >= seconds:
            _log.write(f"{strftime('%H:%M:%S')} stuck {nodeid} for {now - started:.0f}s\n")
            _log.flush()
            faulthandler.dump_traceback(_log, all_threads=True)
            dumped = (running, now)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    directory = os.environ.get("UG_TEST_HANG_DIR")
    if not directory:
        return (yield)
    global _log, _running
    if _log is None:
        worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
        try:
            Path(directory).mkdir(parents=True, exist_ok=True)
            # faulthandler writes to the descriptor, so the file stays open for the session.
            _log = open(Path(directory) / f"hang-{worker}-{os.getpid()}.log", "a", encoding="utf-8")
        except OSError:
            # An unusable directory must not stop the tests it observes.
            _log = False
        else:
            seconds = float(os.environ.get("UG_TEST_HANG_SECONDS", "120"))
            threading.Thread(
                target=_watch, args=(seconds,), name="ug-hang-dump", daemon=True
            ).start()
    if not _log:
        return (yield)
    _log.write(f"{strftime('%H:%M:%S')} start {item.nodeid}\n")
    _log.flush()
    _running = (item.nodeid, monotonic())
    try:
        return (yield)
    finally:
        _running = None
