"""Verify loopback validation diagnostics survive a controlled CI-style failure."""

import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def test_stalled_request_diagnostics_reach_junit_without_request_data(tmp_path):
    case = tmp_path / "test_stalled_request.py"
    case.write_text(
        """
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests.validation_trace import ValidationTrace


def test_stalled_request():
    received = threading.Event()
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            received.set()
            release.wait(10)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    trace = ValidationTrace()
    worker = threading.Thread(
        target=trace.post,
        args=(f"http://127.0.0.1:{server.server_port}/routes:validate", os.environ["TOKEN"], {"value": os.environ["BODY"]}),
        kwargs={"timeout": 10},
        daemon=True,
    )
    worker.start()
    try:
        assert received.wait(10), "server did not receive request"
        received_at = time.monotonic()
        deadline = received_at + 5
        while True:
            evidence = trace.diagnostics([("request_received", received_at)])
            events = json.loads(evidence)["events"]
            if any(event == "http11.send_request_body.complete" for _, event, _ in events):
                break
            assert time.monotonic() < deadline, evidence
            release.wait(0.01)
    finally:
        release.set()
        worker.join(10)
        server.shutdown()
        server.server_close()
        server_thread.join(10)
    assert not worker.is_alive()
    assert False, evidence
""",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[1]
    junit = tmp_path / "junit.xml"
    env = {
        **os.environ,
        "PYTHONPATH": str(root),
        "PYTEST_ADDOPTS": "",
        "NO_PROXY": "*",
        "no_proxy": "*",
        "UG_TLS_TRUST_STORE": "os",
        "TOKEN": "private-token",
        "BODY": "private-body",
    }
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "UG_NO_POOLED_HTTP",
    ):
        env.pop(key, None)
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            os.devnull,
            f"--confcutdir={tmp_path}",
            "--junitxml",
            str(junit),
            str(case),
        ],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert process.returncode == 1, process.stdout + process.stderr
    xml = junit.read_text(encoding="utf-8")
    assert "private-token" not in xml
    assert "private-body" not in xml
    failure = ET.fromstring(xml).find(".//failure")
    assert failure is not None
    message = failure.get("message", "")
    assert "{" in message and "}" in message, message + process.stdout + process.stderr
    evidence = json.loads(message[message.index("{") : message.rindex("}") + 1])
    events = [event for _, event, _ in evidence["events"]]
    assert "probe_entered" in events
    assert "http11.send_request_body.complete" in events
    assert "probe_finished" not in events
    assert evidence["server_events"][0][0] == "request_received"
