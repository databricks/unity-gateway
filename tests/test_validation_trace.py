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
import http.client
import json
import os
import threading
from http.server import BaseHTTPRequestHandler

from tests.validation_trace import ValidationTraceServer


def test_stalled_request():
    received = threading.Event()
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.server.record("headers_received")
            self.rfile.read(int(self.headers["Content-Length"]))
            self.server.record("request_received")
            received.set()
            release.wait(10)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")
            self.server.record("response_ended")

        def log_message(self, *args):
            pass

    server = ValidationTraceServer(("127.0.0.1", 0), Handler)
    assert json.loads(server.diagnostics())["server_events"] == []
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    def send():
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        try:
            connection.request("POST", "/routes:validate", os.environ["BODY"], {"Authorization": os.environ["TOKEN"]})
            connection.getresponse().read()
        finally:
            connection.close()

    worker = threading.Thread(target=send, daemon=True)
    worker.start()
    try:
        assert received.wait(10), "server did not receive request"
        evidence = server.diagnostics()
    finally:
        release.set()
        worker.join(10)
        server.shutdown()
        server.server_close()
        server_thread.join(10)
    assert not worker.is_alive()
    recorded = len(json.loads(server.diagnostics())["server_events"])
    for _ in range(65):
        server.record("request_received")
    bounded = json.loads(server.diagnostics())
    assert len(bounded["server_events"]) == 64
    assert bounded["dropped_events"] == recorded + 1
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
        "TOKEN": "private-token",
        "BODY": "private-body",
    }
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
    events = [event for event, _ in evidence["server_events"]]
    assert {"connection_accepted_unclassified", "headers_received", "request_received"} <= set(
        events
    )
    assert "response_ended" not in events
