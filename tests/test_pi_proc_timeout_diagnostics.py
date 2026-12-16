"""Exercise timeout evidence using real Linux processes and sockets."""

import json
import os
import select
import signal
import socket
import subprocess
import sys
import time

import pytest

from tests.pi_timeout_diagnostics import (
    _linux_timeout_state,
    _record,
    _snapshot,
    _socket_ids,
    run_pi,
)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs diagnostics")
@pytest.mark.parametrize("connected", [False, True])
def test_timeout_retains_bounded_process_and_socket_state(tmp_path, connected):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    script = (
        "import socket, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "sock = socket.socket() if sys.argv[1] != '0' else None\n"
        "if sock: sock.connect(('127.0.0.1', int(sys.argv[1])))\n"
        "print(child.pid, flush=True)\n"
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
    started = time.monotonic()
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(port)],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert select.select([process.stdout], [], [], 10)[0], "process did not become ready"
        assert int(process.stdout.readline()) > 0
        with pytest.raises(subprocess.TimeoutExpired):
            process.communicate(timeout=0.2)
        snapshot = _snapshot(started, process)
        snapshot["linux_process_state"] = _linux_timeout_state(process.pid)
        _record(
            env, "timeout", started, "codex", "system.ai.gpt-oss-120b", process, snapshot=snapshot
        )
        artifact = (tmp_path / "pi-launch-diagnostics.jsonl").read_text()
        timeout = json.loads(artifact)
        state = timeout["linux_process_state"]
        assert timeout["case_id"] == "a" * 24
        assert state["descendants"] == 1 and not state["partial"]
        assert state["tcp"]["established"] == int(connected)
        assert state["sockets"] == int(connected)
        assert "private-token" not in artifact
        assert "127.0.0.1" not in artifact
        assert str(tmp_path) not in artifact
    finally:
        listener.close()
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate(timeout=10)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs diagnostics")
def test_run_pi_retains_state_without_changing_timeout(tmp_path):
    env = {**os.environ, "GITHUB_ACTIONS": "true", "RUNNER_TEMP": str(tmp_path)}
    with pytest.raises(subprocess.TimeoutExpired):
        run_pi(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            env,
            1,
            "codex",
            "system.ai.gpt-oss-120b",
        )
    rows = map(json.loads, (tmp_path / "pi-launch-diagnostics.jsonl").read_text().splitlines())
    timeout = next(row for row in rows if row["event"] == "timeout")
    assert timeout["linux_process_state"] is not None


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs diagnostics")
def test_process_exceeding_fd_limit_has_no_snapshot():
    script = (
        "import time\n"
        "files = [open('/dev/null') for _ in range(300)]\n"
        "print('ready', flush=True)\n"
        "time.sleep(30)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert select.select([process.stdout], [], [], 10)[0], "process did not become ready"
        assert process.stdout.readline().strip() == "ready"
        assert _linux_timeout_state(process.pid) is None
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=10)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs diagnostics")
def test_disappearing_fd_preserves_other_sockets_and_marks_partial(tmp_path):
    live_fd = tmp_path / "live-fd"
    live_fd.symlink_to("socket:[42]")
    sockets, partial = _socket_ids([live_fd, tmp_path / "vanished-fd"])
    assert sockets == {"42"}
    assert partial
