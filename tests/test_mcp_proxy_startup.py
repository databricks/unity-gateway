"""How a relay waits for the shared MCP backend it starts, or that another relay is starting.

The real relay/backend processes are covered in `test_mcp_proxy_shared.py`. These tests
replace the backend process and the clock so that slow starts take no real time.
"""

from __future__ import annotations

import json
import socket
import threading
import time
import types

import pytest

from ucode import mcp_proxy_runtime
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock, release_file_lock


class _Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class _Backend:
    """A spawned backend that keeps loading until `exits_at`, if given."""

    def __init__(self, clock, exits_at=None):
        self.clock = clock
        self.exits_at = exits_at
        self.terminated_at = None

    def poll(self):
        if self.terminated_at is not None:
            return -15
        if self.exits_at is not None and self.clock.now >= self.exits_at:
            return 1
        return None

    def terminate(self):
        self.terminated_at = self.clock.now

    def wait(self, timeout=None):
        return self.poll()


@pytest.fixture
def directory(tmp_path):
    return tmp_path / "mcp-proxy" / "runtime"


@pytest.fixture
def slow_start(monkeypatch):
    """Run `connect_backend` on a fake clock; the backend is ready from `ready_at` seconds."""
    monkeypatch.delenv(mcp_proxy_runtime.STARTUP_TIMEOUT_ENV, raising=False)
    clock = _Clock()
    monkeypatch.setattr(
        mcp_proxy_runtime,
        "time",
        types.SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep),
    )
    state = types.SimpleNamespace(clock=clock, ready_at=None, exits_at=None, spawned=[])
    connection = object()

    def connect(_directory):
        if state.ready_at is not None and clock.now >= state.ready_at:
            return connection
        return None

    def popen(*_args, **_kwargs):
        backend = _Backend(clock, state.exits_at)
        state.spawned.append(backend)
        return backend

    monkeypatch.setattr(mcp_proxy_runtime, "_connect", connect)
    monkeypatch.setattr(mcp_proxy_runtime.subprocess_cross_os, "popen", popen)
    state.connection = connection
    return state


def _serve_handshakes(directory):
    """Publish a ready backend endpoint that answers the relay handshake."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    accepted = []

    def accept():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            accepted.append(conn)
            with conn.makefile("rb") as reader:
                reader.readline()
            conn.sendall(b'{"ready": true}\n')

    threading.Thread(target=accept, daemon=True).start()
    endpoint = {
        "protocol": mcp_proxy_runtime.PROTOCOL_VERSION,
        "port": listener.getsockname()[1],
        "secret": "a" * 64,
    }
    (directory / "endpoint.json").write_text(json.dumps(endpoint), encoding="utf-8")

    def close():
        listener.close()
        for conn in accepted:
            conn.close()

    return close


def _no_spawn(*_args, **_kwargs):
    raise AssertionError("a relay started a second backend while one was ready")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 60.0),
        ("", 60.0),
        ("90", 90.0),
        (" 45.5 ", 45.5),
        ("0", mcp_proxy_runtime.MIN_STARTUP_TIMEOUT_SECONDS),
        ("-30", mcp_proxy_runtime.MIN_STARTUP_TIMEOUT_SECONDS),
        ("100000", mcp_proxy_runtime.MAX_STARTUP_TIMEOUT_SECONDS),
        ("soon", 60.0),
        ("nan", 60.0),
        ("inf", 60.0),
    ],
)
def test_startup_window_comes_from_the_environment_within_bounds(
    monkeypatch, capsys, value, expected
):
    if value is None:
        monkeypatch.delenv(mcp_proxy_runtime.STARTUP_TIMEOUT_ENV, raising=False)
    else:
        monkeypatch.setenv(mcp_proxy_runtime.STARTUP_TIMEOUT_ENV, value)
    assert mcp_proxy_runtime.startup_timeout_seconds() == expected
    ignored = value is not None and value.strip() in {"soon", "nan", "inf"}
    assert (mcp_proxy_runtime.STARTUP_TIMEOUT_ENV in capsys.readouterr().err) == ignored


def test_slow_backend_is_left_running_until_it_is_ready(slow_start, directory):
    """A cold start slower than the old 20-second limit connects instead of being killed."""
    slow_start.ready_at = 45.0
    assert mcp_proxy_runtime.connect_backend(directory) is slow_start.connection
    (backend,) = slow_start.spawned
    assert backend.terminated_at is None


def test_backend_still_not_ready_after_the_window_is_stopped(slow_start, directory, monkeypatch):
    monkeypatch.setenv(mcp_proxy_runtime.STARTUP_TIMEOUT_ENV, "30")
    with pytest.raises(RuntimeError) as failure:
        mcp_proxy_runtime.connect_backend(directory)
    (backend,) = slow_start.spawned
    assert backend.terminated_at == pytest.approx(30.0, abs=0.1)
    message = str(failure.value)
    assert message.startswith("Shared MCP proxy did not start")
    assert "after 30s" in message
    assert "restart the agent" in message
    assert mcp_proxy_runtime.STARTUP_TIMEOUT_ENV in message
    assert str(directory / "backend.log") in message


def test_backend_that_exits_fails_without_waiting_for_the_window(slow_start, directory):
    slow_start.exits_at = 2.0
    with pytest.raises(RuntimeError, match="Shared MCP proxy did not start: the backend exited"):
        mcp_proxy_runtime.connect_backend(directory)
    (backend,) = slow_start.spawned
    assert backend.terminated_at is None
    assert slow_start.clock.now < 3.0


def test_ready_backend_is_used_without_the_start_lock(directory, monkeypatch):
    monkeypatch.setenv(mcp_proxy_runtime.STARTUP_TIMEOUT_ENV, "1")
    mcp_proxy_runtime.private_directory(directory.parent)
    mcp_proxy_runtime.private_directory(directory)
    close = _serve_handshakes(directory)
    monkeypatch.setattr(mcp_proxy_runtime.subprocess_cross_os, "popen", _no_spawn)
    try:
        with (directory / "start.lock").open("a+b") as lock:
            acquire_exclusive_file_lock(lock)
            try:
                with mcp_proxy_runtime.connect_backend(directory):
                    pass
            finally:
                release_file_lock(lock)
    finally:
        close()


def test_queued_relay_outlasts_a_start_longer_than_the_window(directory, monkeypatch):
    """A relay waiting on start.lock connects to the backend another relay started slowly."""
    monkeypatch.setenv(mcp_proxy_runtime.STARTUP_TIMEOUT_ENV, "1")
    monkeypatch.setattr(mcp_proxy_runtime.subprocess_cross_os, "popen", _no_spawn)
    mcp_proxy_runtime.private_directory(directory.parent)
    mcp_proxy_runtime.private_directory(directory)
    locked = threading.Event()
    closers = []

    def first_relay():
        with (directory / "start.lock").open("a+b") as lock:
            acquire_exclusive_file_lock(lock)
            locked.set()
            time.sleep(1.5)
            closers.append(_serve_handshakes(directory))
            release_file_lock(lock)

    holder = threading.Thread(target=first_relay)
    holder.start()
    try:
        assert locked.wait(5)
        started = time.monotonic()
        with mcp_proxy_runtime.connect_backend(directory):
            assert time.monotonic() - started >= 1.0
    finally:
        holder.join(10)
        for close in closers:
            close()


def test_queued_relay_reports_a_start_that_never_finishes(directory, monkeypatch):
    monkeypatch.setenv(mcp_proxy_runtime.STARTUP_TIMEOUT_ENV, "1")
    monkeypatch.setattr(mcp_proxy_runtime, "_LOCK_WAIT_MARGIN_SECONDS", 0.2)
    monkeypatch.setattr(mcp_proxy_runtime.subprocess_cross_os, "popen", _no_spawn)
    mcp_proxy_runtime.private_directory(directory.parent)
    mcp_proxy_runtime.private_directory(directory)
    with (directory / "start.lock").open("a+b") as lock:
        acquire_exclusive_file_lock(lock)
        try:
            with pytest.raises(RuntimeError) as failure:
                mcp_proxy_runtime.connect_backend(directory)
        finally:
            release_file_lock(lock)
    message = str(failure.value)
    assert message.startswith("Shared MCP proxy did not start")
    assert "another ug mcp-proxy was still starting it" in message
    assert mcp_proxy_runtime.STARTUP_TIMEOUT_ENV in message
