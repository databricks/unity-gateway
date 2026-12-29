"""Verify loopback validation diagnostics survive a controlled CI-style failure."""

import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def test_blocked_client_diagnostics_reach_junit_without_request_data(tmp_path):
    case = tmp_path / "test_blocked_client.py"
    case.write_text(
        """
import os
import threading
import time

from tests.validation_trace import ValidationTrace
from ucode import databricks


def test_blocked_client():
    trace = ValidationTrace()
    with databricks._HTTP_CLIENT_LOCK:
        worker = threading.Thread(
            target=trace.post,
            args=("http://127.0.0.1:1/routes:validate", os.environ["TOKEN"], {"value": os.environ["BODY"]}),
            kwargs={"timeout": 1},
            daemon=True,
        )
        worker.start()
        deadline = time.monotonic() + 10
        while not any(event[1] == "transport.pooled" for event in trace.events):
            assert time.monotonic() < deadline, "pooled client was not reached"
            threading.Event().wait(0.01)
        evidence = trace.diagnostics([])
    worker.join(5)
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
        "UG_TLS_TRUST_STORE",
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
    evidence = json.loads(message[message.index("{") : message.rindex("}") + 1])
    events = [event for _, event, _ in evidence["events"]]
    assert events == ["probe_entered", "transport.pooled"]
    assert evidence["server_events"] == []
    assert evidence["unavailable"] == ["job_url", "request_id"]
