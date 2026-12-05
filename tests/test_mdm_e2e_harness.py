"""The MDM E2E harness must not print a minted credential, or leave processes, when a command
times out or is interrupted."""

import importlib.util
import os
import subprocess
import time

import pytest

try:
    from tests.e2e_mdm import conftest as harness
except ImportError:
    # Only a missing pwd, which Windows lacks, may skip the file, so it stays collectable
    # and its tests count as skipped. Any other broken import fails collection instead.
    if importlib.util.find_spec("pwd") is None:
        harness = None
    else:
        raise

pytestmark = pytest.mark.skipif(harness is None, reason="Runs only on Linux and macOS")


def test_timeout_failure_masks_registered_credentials(monkeypatch):
    token = "registered-secret-value"
    monkeypatch.setattr(harness, "SECRETS", [token])

    with pytest.raises(pytest.fail.Exception) as failure:
        harness.run(
            ["sh", "-c", 'echo "$1"; exec sleep 5', "sh", f"DATABRICKS_BEARER={token}"],
            timeout=0.5,
        )

    message = str(failure.value)
    assert "timed out after 0.5s" in message
    assert "DATABRICKS_BEARER=***" in message
    assert token not in message
    assert failure.value.__context__ is None


def test_output_masks_unregistered_jwt():
    token = "eyJfake-header.fake-payload.fake-signature"
    result = harness.run(["sh", "-c", 'echo "bearer $1"', "sh", token], timeout=10)
    assert result.output.strip() == "bearer ***"


# A leader that exits leaves its child to init, outside the descendant walk.
@pytest.mark.parametrize("leader", ["wait", "exit 0"], ids=["leader_waits", "leader_exits"])
def test_timeout_kills_descendants(tmp_path, leader):
    pid_file = tmp_path / "child.pid"
    started = time.monotonic()

    with pytest.raises(pytest.fail.Exception):
        harness.run(
            ["sh", "-c", f'sleep 30 & echo $! > "$1"; {leader}', "sh", str(pid_file)], timeout=1
        )

    # A surviving child keeps the output pipe open, so the timeout would wait for it to exit.
    assert time.monotonic() - started < 10
    child = int(pid_file.read_text())
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if not _running(child):
            return
        time.sleep(0.1)
    pytest.fail(f"Background child {child} survived the timeout")


def test_interrupt_kills_the_command(tmp_path, monkeypatch):
    pid_file = tmp_path / "child.pid"
    communicate = subprocess.Popen.communicate

    def interrupted(proc, *args, **kwargs):
        deadline = time.monotonic() + 5
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        # Only this call: kill_tree's own ps must run normally.
        monkeypatch.setattr(subprocess.Popen, "communicate", communicate)
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
    with pytest.raises(KeyboardInterrupt):
        harness.run(
            ["sh", "-c", 'sleep 30 & echo $! > "$1"; wait', "sh", str(pid_file)], timeout=30
        )

    child = int(pid_file.read_text())
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if not _running(child):
            return
        time.sleep(0.1)
    pytest.fail(f"Background child {child} survived the interrupt")


def _running(pid: int) -> bool:
    # A killed orphan can wait as a zombie for whichever process adopted it to reap it.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")
