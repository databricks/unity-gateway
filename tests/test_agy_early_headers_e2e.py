"""The real Antigravity CLI keeps one request open while Gemini is slow to send headers.

Antigravity retries a request that gets no response headers within 60 s. These cases run the
real `agy` against ug's gateway-auth proxy and a local fake Gemini upstream that holds its
headers past that limit, because a real model's thinking time is not deterministic and needs no
workspace credential. They need only an `agy` binary (on PATH, or `UG_TEST_AGY`) and are skipped
without one; the integration suite's pinned build is not on the unit-test jobs' PATH.
"""

import json
import os
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.owners import TestOwner
from ucode import gateway_proxy
from ucode.agents import antigravity

AGY = os.environ.get("UG_TEST_AGY") or shutil.which("agy")
pytestmark = pytest.mark.skipif(not AGY, reason="needs the real Antigravity CLI (agy)")

MODEL = "gemini-3.8-flash"
SECRET = "early-headers-session-secret"
REPLY = "EARLY-HEADERS-REPLY-7431"
# Past Antigravity's 60 s header timeout, and past ug's 30 s default early-headers threshold.
HEADLESS_ARGS = ("--output-format", "stream-json", "--print-timeout", "240s")
SLOW_HEADERS_S = 75
ERROR_AFTER_S = 32


class FakeGemini(ThreadingHTTPServer):
    """Counts `streamGenerateContent` requests and answers each after `delay_s`."""

    daemon_threads = True

    def __init__(self, delay_s: float, status: int, body: bytes):
        self.delay_s, self.status, self.body = delay_s, status, body
        self.stream_requests = 0
        self.lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), _Handler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        if ":streamGenerateContent" not in self.path:
            self._send(404, b'{"error": {"code": 404, "message": "unused", "status": "NOT_FOUND"}}')
            return
        with self.server.lock:
            self.server.stream_requests += 1
        time.sleep(self.server.delay_s)
        self._send(self.server.status, self.server.body)

    def _send(self, status: int, body: bytes):
        try:
            self.send_response(status)
            content_type = "text/event-stream" if status == 200 else "application/json"
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass  # The client gave up on this attempt.


def _sse_reply(text: str) -> bytes:
    event = {
        "candidates": [
            {"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}
        ],
        "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 4, "totalTokenCount": 7},
        "modelVersion": MODEL,
    }
    return f"data: {json.dumps(event)}\r\n\r\n".encode()


@contextmanager
def _upstream_and_proxy(fake: FakeGemini, early_after_s: float):
    """Serve `fake`, with ug's gateway-auth proxy in front of it; yield the proxy's gateway URL."""
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    server, cache, client = gateway_proxy.start_gateway_auth_proxy(
        fake.url,
        lambda _force_refresh: "fake-databricks-token",
        session_secret=SECRET,
        added_headers={},
        sign_in_hint="not used",
        allowed_path_prefixes=(antigravity.GEMINI_GATEWAY_PATH,),
        early_headers_after_s=early_after_s,
        early_keepalive_s=antigravity.EARLY_KEEPALIVE_S,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/ai-gateway/gemini"
    finally:
        server.shutdown()
        server.server_close()
        cache.stop()
        client.close()
        fake.shutdown()
        fake.server_close()


def _agy(tmp_path: Path, gateway_url: str):
    """Run `agy -p` in gateway mode against `gateway_url` with an empty home."""
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        **antigravity.build_runtime_env(gateway_url, SECRET, [MODEL]),
        "HOME": str(home),
        "USERPROFILE": str(home),
    }
    started = time.monotonic()
    result = subprocess.run(  # noqa: S603 (fixed argv; the binary is the test's own input)
        [AGY, "-p", "Say the reply.", "--model", MODEL, *HEADLESS_ARGS],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=280,
        stdin=subprocess.DEVNULL,
    )
    return result, time.monotonic() - started


def _events(stdout: str) -> list[dict]:
    events = []
    for line in stdout.splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and "event" in value:
            events.append(value)
    return events


def _results(stdout: str) -> list[dict]:
    return [e.get("result") or {} for e in _events(stdout) if e.get("event") == "result"]


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_agy_waits_for_gemini_headers_past_its_60s_timeout_without_retrying(tmp_path):
    """Scenario: the Gemini upstream holds its response headers for 75 s, then streams a reply.

    Expected: ug's proxy sends 200 and keepalives after 30 s, so Antigravity never reaches its
    60 s header timeout. The upstream sees exactly one request, and `agy` exits successfully
    with the reply text.
    """
    fake = FakeGemini(SLOW_HEADERS_S, 200, _sse_reply(REPLY))
    with _upstream_and_proxy(fake, antigravity.DEFAULT_EARLY_HEADERS_AFTER_S) as gateway_url:
        result, elapsed = _agy(tmp_path, gateway_url)

    assert elapsed >= SLOW_HEADERS_S, f"upstream was not held: {elapsed:.0f}s"
    assert fake.stream_requests == 1, f"agy retried: {fake.stream_requests} requests"
    assert result.returncode == 0, (result.stdout[-2000:], result.stderr[-2000:])
    final = _results(result.stdout)
    assert final and final[-1].get("status") == "SUCCESS", final
    assert REPLY in str(final[-1].get("response")), final


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_agy_surfaces_a_gemini_error_that_arrives_after_early_headers(tmp_path):
    """Scenario: the upstream answers 404 after 32 s, when ug has already sent its early 200.

    Expected: the error travels as an in-stream event. `agy` reports it (a failed run or an
    error result naming the message) and does not retry without bound.
    """
    message = "early-headers-model-not-found"
    body = json.dumps({"error": {"code": 404, "message": message, "status": "NOT_FOUND"}}).encode()
    fake = FakeGemini(ERROR_AFTER_S, 404, body)
    with _upstream_and_proxy(fake, antigravity.DEFAULT_EARLY_HEADERS_AFTER_S) as gateway_url:
        result, _ = _agy(tmp_path, gateway_url)

    reported = result.returncode != 0 or any(
        r.get("status") == "ERROR" for r in _results(result.stdout)
    )
    assert reported, (result.returncode, result.stdout[-2000:])
    assert REPLY not in result.stdout
    assert 1 <= fake.stream_requests <= 3, f"unbounded retries: {fake.stream_requests}"
