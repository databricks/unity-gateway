"""Exercise timeout evidence using real Linux processes and sockets."""

import json
import os
import select
import signal
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.pi_timeout_diagnostics import _linux_timeout_state, _socket_ids, run_pi


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs diagnostics")
@pytest.mark.parametrize("connected", [False, True])
def test_timeout_retains_bounded_process_and_socket_state(tmp_path, connected):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    script = (
        "import pathlib, socket, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "pathlib.Path(sys.argv[2]).write_text(str(child.pid))\n"
        "sock = socket.socket() if sys.argv[1] != '0' else None\n"
        "if sock: sock.connect(('127.0.0.1', int(sys.argv[1])))\n"
        "pathlib.Path(sys.argv[3]).touch()\n"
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
    child_pid = tmp_path / "child-pid"
    ready = tmp_path / "ready"
    command = [sys.executable, "-c", script, str(port), str(child_pid), str(ready)]
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(run_pi, command, env, 10, "codex", "system.ai.gpt-oss-120b")
            deadline = time.monotonic() + 8
            while not ready.exists() and not future.done() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert ready.exists(), "process did not become ready before its timeout"
            with pytest.raises(subprocess.TimeoutExpired):
                future.result(timeout=12)
        artifact = (tmp_path / "pi-launch-diagnostics.jsonl").read_text()
        rows = [json.loads(line) for line in artifact.splitlines()]
        assert [row["event"] for row in rows] == ["spawn", "timeout", "exit"]
        timeout = rows[1]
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
        if child_pid.exists():
            try:
                os.kill(int(child_pid.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs diagnostics")
def test_run_pi_records_linux_timeout_state(tmp_path):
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
@pytest.mark.parametrize("fd_count", [10, 300])
def test_snapshot_is_bounded_by_fd_limit(fd_count):
    script = (
        "import sys, time\n"
        "files = [open('/dev/null') for _ in range(int(sys.argv[1]))]\n"
        "print('ready', flush=True)\n"
        "time.sleep(30)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(fd_count)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert select.select([process.stdout], [], [], 10)[0], "process did not become ready"
        assert process.stdout.readline().strip() == "ready"
        state = _linux_timeout_state(process.pid)
        if fd_count > 256:
            assert state is None
        else:
            assert state is not None and not state["partial"]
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
