"""Tests for the cross-platform agent launcher (issue #173)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ucode import launcher


@pytest.mark.parametrize("explicit_environment", [False, True])
def test_run_child_does_not_inherit_quiet_startup(monkeypatch, explicit_environment):
    monkeypatch.setenv("UCODE_QUIET_STARTUP", "1")
    monkeypatch.setenv("UG_HANDOFF_TEST_VALUE", "kept")
    environment = dict(os.environ) if explicit_environment else None
    command = [
        sys.executable,
        "-c",
        "import os; assert 'UCODE_QUIET_STARTUP' not in os.environ; "
        "assert os.environ['UG_HANDOFF_TEST_VALUE'] == 'kept'",
    ]

    assert launcher.run_child(command, env=environment) == 0
    assert "UCODE_QUIET_STARTUP" not in os.environ
    if environment is not None:
        assert environment["UCODE_QUIET_STARTUP"] == "1"


@pytest.mark.skipif(os.name == "nt", reason="POSIX foreground process-group signals")
def test_run_child_receives_one_interrupt_from_foreground_group(tmp_path):
    ready = tmp_path / "ready"
    child = """
import signal, sys, time
from pathlib import Path
received = []
def interrupt(signum, frame):
    received.append(signum)
signal.signal(signal.SIGINT, interrupt)
Path(sys.argv[1]).touch()
while not received:
    time.sleep(0.01)
time.sleep(0.6)
print(len(received), flush=True)
sys.exit(0 if len(received) == 1 else 42)
"""
    parent = (
        "import sys; from ucode.launcher import run_child; "
        f"sys.exit(run_child([sys.executable, '-c', {child!r}, {str(ready)!r}]))"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(launcher.__file__).resolve().parent.parent)}
    proc = subprocess.Popen(
        [sys.executable, "-c", parent],
        env=env,
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        os.killpg(proc.pid, signal.SIGINT)
        stdout, stderr = proc.communicate(timeout=5)
        assert proc.returncode == 0, (stdout, stderr)
        assert stdout.strip() == "1"
    finally:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


class TestExecOrSpawn:
    def test_posix_uses_execvp(self):
        # On POSIX the agent process replaces ucode via execvp — no Popen.
        with (
            patch.object(launcher.os, "name", "posix"),
            patch.object(launcher.os, "execvp") as execvp,
            patch.object(launcher.subprocess_cross_os, "popen") as popen,
        ):
            launcher.exec_or_spawn(["claude", "--settings", "x"])
        execvp.assert_called_once_with("claude", ["claude", "--settings", "x"])
        popen.assert_not_called()

    def test_quiet_startup_is_not_inherited_by_the_agent(self, monkeypatch):
        # Quiet startup hides ug's own status output only; the agent (and any ug it runs)
        # must print normally.
        monkeypatch.setenv("UCODE_QUIET_STARTUP", "1")
        with (
            patch.object(launcher.os, "name", "posix"),
            patch.object(launcher.os, "execvp") as execvp,
        ):
            launcher.exec_or_spawn(["claude"])
        execvp.assert_called_once()
        assert "UCODE_QUIET_STARTUP" not in os.environ

    def test_windows_spawns_and_waits(self):
        # On Windows there is no real exec; we must spawn + wait so the parent
        # shell does not resume and corrupt the terminal (issue #173).
        proc = MagicMock()
        proc.wait.return_value = 0
        with (
            patch.object(launcher.os, "name", "nt"),
            patch.object(launcher.os, "execvp") as execvp,
            patch.object(launcher.subprocess_cross_os, "popen", return_value=proc) as popen,
        ):
            with pytest.raises(SystemExit) as exc:
                launcher.exec_or_spawn(["claude.exe", "--settings", "x"])
        execvp.assert_not_called()
        popen.assert_called_once_with(["claude.exe", "--settings", "x"])
        proc.wait.assert_called_once()
        assert exc.value.code == 0

    def test_windows_propagates_child_exit_code(self):
        proc = MagicMock()
        proc.wait.return_value = 42
        with (
            patch.object(launcher.os, "name", "nt"),
            patch.object(launcher.subprocess_cross_os, "popen", return_value=proc),
        ):
            with pytest.raises(SystemExit) as exc:
                launcher.exec_or_spawn(["claude.exe"])
        assert exc.value.code == 42

    def test_windows_passes_prompt_metacharacters_without_a_shell(self):
        proc = MagicMock()
        proc.wait.return_value = 0
        prompt = 'keep "quotes" & pipes | and %PATH% literal'
        argv = [r"C:\Program Files\Claude\claude.exe", "--print", prompt]
        with (
            patch.object(launcher.os, "name", "nt"),
            patch.object(launcher.subprocess_cross_os, "popen", return_value=proc) as popen,
        ):
            with pytest.raises(SystemExit) as exc:
                launcher.exec_or_spawn(argv)

        popen.assert_called_once_with(argv)
        assert exc.value.code == 0

    def test_windows_keyboard_interrupt_forwards_sigint(self):
        proc = MagicMock()
        # First wait() is interrupted; after forwarding SIGINT the child exits 130.
        proc.wait.side_effect = [KeyboardInterrupt(), 130]
        with (
            patch.object(launcher.os, "name", "nt"),
            patch.object(launcher.subprocess_cross_os, "popen", return_value=proc),
        ):
            with pytest.raises(SystemExit) as exc:
                launcher.exec_or_spawn(["claude.exe"])
        proc.send_signal.assert_called_once_with(launcher.signal.SIGINT)
        assert exc.value.code == 130

    def test_windows_spawns_resolved_npm_shim(self):
        proc = MagicMock()
        proc.wait.return_value = 0
        shim = r"C:\Users\me\AppData\Roaming\npm\codex.CMD"
        with (
            patch.object(launcher.os, "name", "nt"),
            patch.object(launcher.subprocess_cross_os.shutil, "which", return_value=shim),
            patch.object(
                launcher.subprocess_cross_os.subprocess, "Popen", return_value=proc
            ) as popen,
        ):
            with pytest.raises(SystemExit) as exc:
                launcher.exec_or_spawn(["codex", "--model", "m"])

        assert exc.value.code == 0
        popen.assert_called_once_with([shim, "--model", "m"])
