"""Exercise timeout evidence using real Linux processes and sockets."""

import json
import os
import signal
import socket
import subprocess
import sys

import pytest

from tests.pi_timeout_diagnostics import run_pi


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs diagnostics")
@pytest.mark.parametrize("connected", [False, True])
def test_timeout_retains_bounded_process_and_socket_state(tmp_path, connected):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    child_pid = tmp_path / "child-pid"
    script = (
        "import pathlib, socket, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid))\n"
        "sock = socket.socket() if sys.argv[2] != '0' else None\n"
        "if sock: sock.connect(('127.0.0.1', int(sys.argv[2])))\n"
        "time.sleep(30)\n"
    )
    env = {
        **os.environ,
        "GITHUB_ACTIONS": "true",
        "RUNNER_TEMP": str(tmp_path),
        "DATABRICKS_BEARER": "private-token",
        "AI_GATEWAY_REQUEST_TAGS": json.dumps({"ug_ci_case": "a" * 24}),
    }
    port = listener.getsockname()[1] if connected else 0
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            run_pi(
                [sys.executable, "-c", script, str(child_pid), str(port)],
                env,
                2,
                "codex",
                "system.ai.gpt-oss-120b",
            )
        artifact = (tmp_path / "pi-launch-diagnostics.jsonl").read_text()
        timeout = next(
            row for row in map(json.loads, artifact.splitlines()) if row["event"] == "timeout"
        )
        state = timeout["linux_process_state"]
        assert timeout["case_id"] == "a" * 24
        assert state["descendants"] == 1
        assert state["tcp"]["established"] == int(connected)
        assert state["sockets"] == int(connected)
        assert "private-token" not in artifact
        assert "127.0.0.1" not in artifact
        assert str(tmp_path) not in artifact
    finally:
        listener.close()
        if child_pid.exists():
            try:
                os.kill(int(child_pid.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs diagnostics")
def test_timeout_preserved_when_process_exceeds_capture_limit(tmp_path):
    env = {**os.environ, "GITHUB_ACTIONS": "true", "RUNNER_TEMP": str(tmp_path)}
    with pytest.raises(subprocess.TimeoutExpired):
        run_pi(
            [
                sys.executable,
                "-c",
                "import time; files = [open('/dev/null') for _ in range(300)]; time.sleep(30)",
            ],
            env,
            2,
            "codex",
            "system.ai.gpt-oss-120b",
        )
    rows = map(json.loads, (tmp_path / "pi-launch-diagnostics.jsonl").read_text().splitlines())
    timeout = next(row for row in rows if row["event"] == "timeout")
    assert timeout["linux_process_state"] is None
