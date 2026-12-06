"""Failure evidence observes real waiting threads without retaining their data."""

import json
import os
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from tests.worker_diagnostics import snapshot


@pytest.mark.parametrize("workers", [0, 2])
@pytest.mark.parametrize("outcome", ["failed", "passed", "rerun", "capture-denied"])
def test_worker_snapshot_survives_junit_without_private_data(tmp_path, outcome, workers):
    script = tmp_path / "test_wait.py"
    script.write_text(
        """import sys
import threading
import pytest

if "OUTCOME" == "capture-denied":
    def deny_frame_capture(event, args):
        if event == "sys._current_frames":
            raise PermissionError("controlled capture denial")
    sys.addaudithook(deny_frame_capture)

@pytest.fixture
def worker():
    entered = threading.Event()
    release = threading.Event()
    def waiting_for_release():
        private_local = "synthetic-private-local"
        entered.set()
        release.wait(10)
        assert private_local
    thread = threading.Thread(target=waiting_for_release, name="synthetic-private-thread")
    thread.start()
    assert entered.wait(5)
    try:
        yield
    finally:
        release.set()
        thread.join(5)
        assert not thread.is_alive()

def test_wait(worker, request):
    outcome = "OUTCOME"
    if outcome in ("failed", "capture-denied") or (outcome == "rerun" and request.node.execution_count == 1):
        pytest.fail("original failure", pytrace=False)
""".replace("OUTCOME", outcome),
        encoding="utf-8",
    )
    artifact = tmp_path / "junit.xml"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            os.devnull,
            "--confcutdir",
            str(tmp_path),
            "-p",
            "tests.worker_diagnostics",
            str(script),
            "-n",
            str(workers),
            "--reruns",
            "1" if outcome == "rerun" else "0",
            f"--junitxml={artifact}",
            "-q",
        ],
        cwd=Path(__file__).resolve().parents[1],
        env={
            **os.environ,
            "PYTEST_ADDOPTS": "",
            "SYNTHETIC_SECRET": "synthetic-private-environment",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == (1 if outcome in ("failed", "capture-denied") else 0), (
        result.stdout + result.stderr
    )
    assert "capture_thread" not in result.stdout + result.stderr
    root = ET.parse(artifact).getroot()
    records = [
        json.loads(p.attrib["value"])
        for p in root.iter("property")
        if p.attrib["name"] == "worker_thread_snapshot"
    ]
    if outcome == "passed":
        assert records == []
        return
    if outcome in ("failed", "capture-denied"):
        assert "original failure" in next(root.iter("failure")).attrib["message"]
    if outcome == "capture-denied":
        assert records == [{"capture": "unavailable"}]
        return
    assert len(records) == 1
    assert records[0]["phase"] == "call"
    assert records[0]["attempt"] == 1
    if outcome == "rerun":
        assert [
            len(case.findall("./properties/property[@name='worker_thread_snapshot']"))
            for case in root.iter("testcase")
        ] == [1, 0]
    assert any(
        frame["function"] == "waiting_for_release" and frame["file"] == "test_wait.py"
        for thread in records[0]["threads"]
        for frame in thread["frames"]
    )
    evidence = json.dumps(records)
    assert "synthetic-private" not in evidence
    assert str(tmp_path) not in evidence
    assert all(
        frame["file"] is None or ("/" not in frame["file"] and "\\" not in frame["file"])
        for thread in records[0]["threads"]
        for frame in thread["frames"]
    )
    assert len(records[0]["threads"]) <= 32
    assert all(len(thread["frames"]) <= 32 for thread in records[0]["threads"])


def test_snapshot_truncates_real_threads_and_deep_stacks():
    entered = threading.Barrier(34)
    release = threading.Event()

    def waiting_at_depth(depth):
        if depth:
            waiting_at_depth(depth - 1)
        else:
            entered.wait(timeout=10)
            release.wait(10)

    threads = [threading.Thread(target=waiting_at_depth, args=(40,)) for _ in range(33)]
    try:
        for thread in threads:
            thread.start()
        entered.wait(timeout=10)
        data = snapshot()
        assert data["threads_truncated"] is True
        assert len(data["threads"]) == 32
        assert all(len(thread["frames"]) <= 32 for thread in data["threads"])
        assert any(
            thread["truncated"] and len(thread["frames"]) == 32 for thread in data["threads"]
        )
    finally:
        release.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(timeout=5)
        assert not any(thread.is_alive() for thread in threads)
