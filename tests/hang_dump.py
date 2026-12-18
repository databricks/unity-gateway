"""Opt-in stack dumps for unit tests that run too long, without stopping them.

Under ``UG_TEST_HANG_DIR``, each pytest process logs the node id of every test it starts to
``hang-<worker>-<pid>.log`` there. Once a test has run ``UG_TEST_HANG_SECONDS`` (default 120), a
watchdog thread appends every thread's stack, repeating at that interval. The watchdog holds the
GIL to read frames safely, so it cannot dump while another thread holds the GIL indefinitely.
Logging failures turn the log off; they never change a test's result.
"""

import faulthandler
import math
import os
import threading
from pathlib import Path

# Tests patch the time module; the watchdog keeps the real clock and never calls their sleep.
from time import monotonic, strftime

import pytest

DEFAULT_SECONDS = 120.0

# None until opened; False when the log is unusable.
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
            log = _log
            if not log:
                return
            try:
                log.write(f"{strftime('%H:%M:%S')} stuck {nodeid} for {now - started:.0f}s\n")
                log.flush()
                faulthandler.dump_traceback(log, all_threads=True)
            except (OSError, ValueError):
                return
            dumped = (running, now)


def _threshold():
    try:
        seconds = float(os.environ.get("UG_TEST_HANG_SECONDS", DEFAULT_SECONDS))
    except ValueError:
        return DEFAULT_SECONDS
    return seconds if math.isfinite(seconds) and seconds > 0 else DEFAULT_SECONDS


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
            _log = False
        else:
            threading.Thread(
                target=_watch, args=(_threshold(),), name="ug-hang-dump", daemon=True
            ).start()
    if not _log:
        return (yield)
    try:
        _log.write(f"{strftime('%H:%M:%S')} start {item.nodeid}\n")
        _log.flush()
    except (OSError, ValueError):
        _log = False
        return (yield)
    _running = (item.nodeid, monotonic())
    try:
        return (yield)
    finally:
        _running = None
