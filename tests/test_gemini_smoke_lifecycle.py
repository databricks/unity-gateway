"""Exercise smoke-request diagnostics over a real local HTTP connection."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


@pytest.mark.parametrize("outcome", ["success", "truncated", "http-error", "unwritable"])
def test_smoke_http_events_preserve_results_and_exclude_secrets(tmp_path, outcome):
    request_id = "01234567-89ab-cdef-0123-456789abcdef"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(503 if outcome == "http-error" else 200)
            self.send_header(
                "x-request-id", "private-token" if outcome == "http-error" else request_id
            )
            self.send_header("Set-Cookie", "private-cookie")
            if outcome == "truncated":
                self.send_header("Content-Length", "500")
            self.end_headers()
            self.wfile.write(b'{"candidates":[{"content":{"parts":[{"text":"private-reply"}]}}]}')

        def log_message(self, *args):
            pass

    artifact_dir = tmp_path / "evidence"
    if outcome == "unwritable":
        artifact_dir.write_text("not a directory")
    else:
        artifact_dir.mkdir()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from tests.test_e2e import _run_gemini_gateway_smoke; "
                "import sys; print(_run_gemini_gateway_smoke("
                "sys.argv[1], 'system.ai.gemini-4-argon', 'private-token'))",
                f"http://127.0.0.1:{server.server_port}",
            ],
            env={
                **os.environ,
                "GITHUB_ACTIONS": "true",
                "RUNNER_TEMP": str(artifact_dir),
                "GITHUB_RUN_ID": "12345",
                "GITHUB_RUN_ATTEMPT": "2",
                "GITHUB_SHA": "a" * 40,
                "AI_GATEWAY_REQUEST_TAGS": json.dumps({"ug_ci_case": "b" * 24}),
            },
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=15,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert (result.returncode == 0) is (outcome in ("success", "unwritable"))
    if result.returncode == 0:
        assert result.stdout.strip() == "private-reply"
    if outcome == "unwritable":
        return
    evidence = (artifact_dir / "gemini-smoke-diagnostics.jsonl").read_text()
    events = [json.loads(line) for line in evidence.splitlines()]
    assert [row["event"] for row in events] == {
        "success": ["request_start", "response_headers", "response_complete"],
        "truncated": ["request_start", "response_headers", "request_error"],
        "http-error": ["request_start", "request_error"],
    }[outcome]
    assert all(row["case_id"] == "b" * 24 and row["run_id"] == "12345" for row in events)
    assert all(row["run_attempt"] == "2" and row["commit"] == "a" * 40 for row in events)
    assert events[0]["request_id"] is None
    assert events[1]["request_id"] == (None if outcome == "http-error" else request_id)
    assert events[1]["status"] == (503 if outcome == "http-error" else 200)
    assert "private" not in evidence
    assert "127.0.0.1" not in evidence and "say hi" not in evidence
