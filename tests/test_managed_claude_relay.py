"""Real process/loopback regressions for managed launcher overlap (synthetic credentials)."""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from ucode import managed_claude_relay as relay
from ucode.constants import CLAUDE_RELAY_PATH

_WRAPPER = """
import json, sys
from pathlib import Path
from ucode import config_io, managed_claude_relay
from ucode.agents import claude
state = json.loads(sys.argv[1])
config_io.APP_DIR = Path(sys.argv[2])
claude.CLAUDE_RELAY_FIXED_PORT = managed_claude_relay.CLAUDE_RELAY_FIXED_PORT = state['claude_relay_fixed_port']
claude._ensure_subscription_login = lambda: None
with claude._relayed_proxy(state):
    print('ready', flush=True)
    sys.stdin.readline()
"""


def _free_port():
    with socket.socket() as connection:
        connection.bind(("127.0.0.1", 0))
        return connection.getsockname()[1]


def _wait(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "relay lifecycle deadline exceeded"
        time.sleep(0.025)


def _port_free(port):
    with socket.socket() as connection:
        try:
            if os.name != "nt":
                connection.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            connection.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


@contextlib.contextmanager
def _wrapper(state, directory):
    process = subprocess.Popen(
        [sys.executable, "-c", _WRAPPER, json.dumps(state), str(directory)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "DATABRICKS_BEARER": "synthetic-databricks-token"},
    )
    try:
        # A thread keeps the readiness deadline portable to Windows pipes.
        ready = []
        thread = threading.Thread(
            target=lambda: ready.append(process.stdout.readline()), daemon=True
        )
        thread.start()
        thread.join(20)
        assert ready == ["ready\n"], (
            process.stderr.read() if process.poll() is not None else "startup timed out"
        )
        yield process
    finally:
        if process.poll() is None:
            process.stdin.close()
            process.wait(timeout=10)
        for pipe in (process.stdin, process.stdout, process.stderr):
            pipe.close()


@pytest.fixture
def upstream():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.path.endswith("/v1/messages"):
                requests.append((dict(self.headers), json.loads(body)))
                response = b'data: {"type":"message_start"}\n\ndata: {"type":"message_stop"}\n\n'
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                for part in response.splitlines(keepends=True):
                    self.wfile.write(part)
                    self.wfile.flush()
            else:
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def _state(workspace, port):
    return {
        "workspace": workspace,
        "claude_relay_fixed_port": port,
        "_claude_launch_provider": "cat.schema.provider",
    }


def _request(port, tag):
    with httpx.Client(trust_env=False, timeout=10) as client:
        with client.stream(
            "POST",
            f"http://127.0.0.1:{port}{CLAUDE_RELAY_PATH}/v1/messages",
            json={"model": "claude-sonnet-4-5", "stream": True, "max_tokens": 1, "messages": []},
            headers={
                "Authorization": f"Bearer anthropic-{tag}",
                "X-Api-Key": f"key-{tag}",
                "Databricks-Model-Provider-Service": "cat.schema.provider",
                "Databricks-Ai-Gateway-Request-Tags": f"session={tag}",
            },
        ) as response:
            assert response.status_code == 200
            assert [line for line in response.iter_lines() if line] == [
                'data: {"type":"message_start"}',
                'data: {"type":"message_stop"}',
            ]


@pytest.mark.parametrize("kill_first", [False, True])
def test_overlap_first_exit_retains_b_headers_and_stream_then_final_release(
    tmp_path, upstream, kill_first
):
    workspace, requests = upstream
    port = _free_port()
    state = _state(workspace, port)
    with _wrapper(state, tmp_path) as first:
        saved = json.loads((tmp_path / "managed-claude-relay.json").read_text())
        with _wrapper(state, tmp_path) as second:
            assert json.loads((tmp_path / "managed-claude-relay.json").read_text()) == saved
            _request(port, "A")
            _request(port, "B-before")
            if kill_first:
                first.kill()
            else:
                first.stdin.close()
            first.wait(timeout=10)
            _request(port, "B-after")
            if kill_first:
                second.kill()
                second.wait(timeout=10)
        _wait(lambda: _port_free(port))
        _wait(lambda: not (tmp_path / "managed-claude-relay.json").exists())
    assert len(requests) == 3
    for (headers, body), tag in zip(requests, ["A", "B-before", "B-after"], strict=True):
        lowered = {name.lower(): value for name, value in headers.items()}
        assert lowered["authorization"] == f"Bearer anthropic-{tag}"
        assert lowered["x-api-key"] == f"key-{tag}"
        assert lowered["databricks-ai-gateway-request-tags"] == f"session={tag}"
        assert lowered["x-databricks-ai-gateway-token"] == "Bearer synthetic-databricks-token"
        assert lowered["databricks-model-provider-service"] == "cat.schema.provider"
        assert body["stream"] is True


def test_simultaneous_join_and_last_exit_new_join(tmp_path, upstream):
    workspace, _ = upstream
    port = _free_port()
    state = _state(workspace, port)
    barrier = threading.Barrier(2)

    def launch():
        with _wrapper(state, tmp_path):
            barrier.wait(timeout=20)
            _request(port, "overlap")

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(launch) for _ in range(2)]
        for future in futures:
            future.result(timeout=30)
    # Race a new join with the helper's final-release shutdown on repeated handoffs.
    for _ in range(4):
        with _wrapper(state, tmp_path):
            _request(port, "handoff")
    _wait(lambda: _port_free(port))


def test_unrelated_port_refused_without_credentials_and_startup_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABRICKS_BEARER", "synthetic-databricks-token")
    port = _free_port()
    with socket.socket() as other:
        other.bind(("127.0.0.1", port))
        other.listen()
        with pytest.raises(RuntimeError, match="already in use"):
            with relay.session(_state("http://localhost", port), directory=tmp_path, port=port):
                pytest.fail("must not launch")
        other.settimeout(0.1)
        with pytest.raises(TimeoutError):
            other.accept()
    # A failed bind must not prevent a subsequent successful launch.
    invocations = []
    popen = relay.subprocess_cross_os.popen

    def record_popen(args, **kwargs):
        invocations.append(args)
        return popen(args, **kwargs)

    monkeypatch.setattr(relay.subprocess_cross_os, "popen", record_popen)
    with relay.session(_state("http://localhost", port), directory=tmp_path, port=port):
        pass
    assert invocations == [[sys.executable, "-P", "-m", "ucode.managed_claude_relay"]]
    _wait(lambda: _port_free(port))


def test_unverified_listener_bounded_probe_and_no_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(relay, "_HANDSHAKE_TIMEOUT", 0.2)
    port = _free_port()
    metadata = tmp_path / "managed-claude-relay.json"
    metadata.write_text(json.dumps({"key": "never-send-this-key", "identity": {}}))
    received = []
    with socket.socket() as other:
        other.bind(("127.0.0.1", port))
        other.listen()

        def accept():
            with other.accept()[0] as connection:
                received.append(connection.recv(4096))
                connection.recv(1)

        thread = threading.Thread(target=accept)
        thread.start()
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="Could not join"):
            with relay.session(_state("http://localhost", port), directory=tmp_path, port=port):
                pytest.fail("must not launch")
        assert time.monotonic() - started < 3
        thread.join(3)
        assert not thread.is_alive()
    assert received and b"X-UG-Nonce:" in received[0]
    assert b"never-send-this-key" not in received[0]
    assert b"Authorization" not in received[0]
    assert b"http://localhost" not in received[0]


def test_different_identity_refused_without_disrupting_existing_session(tmp_path, upstream):
    workspace, _ = upstream
    port = _free_port()
    state = _state(workspace, port)
    with _wrapper(state, tmp_path):
        with pytest.raises(RuntimeError, match="another workspace, profile or provider"):
            with relay.session(
                {**state, "_claude_launch_provider": "other"}, directory=tmp_path, port=port
            ):
                pytest.fail("must not launch")
        _request(port, "original")
    _wait(lambda: _port_free(port))


def test_launch_failure_releases_new_helper(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABRICKS_BEARER", "synthetic-databricks-token")
    port = _free_port()
    with pytest.raises(ValueError, match="agent launch failed"):
        with relay.session(_state("http://localhost", port), directory=tmp_path, port=port):
            raise ValueError("agent launch failed")
    _wait(lambda: _port_free(port))
    _wait(lambda: not (tmp_path / "managed-claude-relay.json").exists())
