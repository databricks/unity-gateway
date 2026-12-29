"""Exercise Pi's HTTP observer through a real Node subprocess."""

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.pi_timeout_diagnostics import run_pi


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
@pytest.mark.parametrize("send_request", [False, True])
def test_pi_http_diagnostics_survive_timeout_without_private_data(tmp_path, send_request):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"private-response")
            self.wfile.flush()
            released.wait(5)

        def log_message(self, *_args):
            pass

    released = threading.Event()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = {
        **os.environ,
        "GITHUB_ACTIONS": "true",
        "RUNNER_TEMP": str(tmp_path),
        "AI_GATEWAY_REQUEST_TAGS": json.dumps({"ug_ci_case": "a" * 24}),
    }
    script = (
        f"fetch('http://127.0.0.1:{server.server_port}/private-path:streamGenerateContent?private-query', "
        "{method:'POST',headers:{authorization:'private-token'},body:'private-prompt'})"
        ".then(r=>r.text());setTimeout(()=>{},10000)"
        if send_request
        else "setTimeout(()=>{},10000)"
    )
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            run_pi([shutil.which("node"), "-e", script], env, 2, "gemini", "system.ai.test")
    finally:
        released.set()
        server.shutdown()
        server.server_close()
        thread.join()
    files = list(tmp_path.glob("pi-launch-diagnostics-http-*.jsonl"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    events = [json.loads(line) for line in text.splitlines()]
    assert all(event["case_id"] == "a" * 24 for event in events)
    kinds = {event["event"] for event in events}
    assert "observer_ready" in kinds
    if send_request:
        assert {"request_created", "request_body_sent", "response_headers"} <= kinds
        headers = next(event for event in events if event["event"] == "response_headers")
        assert headers["status"] == 200 and headers["request_kind"] == "gemini_generate"
        assert headers["local_request_id"] is not None
    else:
        assert kinds == {"observer_ready"}
    assert "private" not in text


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_pi_http_diagnostics_write_failure_preserves_process_result(tmp_path):
    env = {
        **os.environ,
        "GITHUB_ACTIONS": "true",
        "RUNNER_TEMP": str(tmp_path / "missing"),
        "NODE_OPTIONS": "--no-warnings",
    }
    result = run_pi(
        [
            shutil.which("node"),
            "-e",
            "console.log(process.env.NODE_OPTIONS.includes('--no-warnings'))",
        ],
        env,
        5,
        "gemini",
        "system.ai.test",
    )
    assert result.returncode == 0 and result.stdout.strip() == "true"
