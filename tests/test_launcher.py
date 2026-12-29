"""Tests for the cross-platform agent launcher (issue #173)."""

from __future__ import annotations

import os
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from ucode import launcher


class TestExecOrSpawn:
    @pytest.mark.parametrize(
        ("marker", "expected"),
        [("null", None), (None, "1"), ("{}", "1"), ('"bad\\u0000value"', None)],
    )
    def test_codex_handoff_clears_only_ug_owned_summary_flag(self, monkeypatch, marker, expected):
        from ucode import agents

        flag = "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES"
        owner = "UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL"
        monkeypatch.setenv(flag, "1")
        if marker is None:
            monkeypatch.delenv(owner, raising=False)
        else:
            monkeypatch.setenv(owner, marker)
        observed = []
        monkeypatch.setattr(launcher.os, "name", "posix")
        monkeypatch.setattr(launcher.os, "execvp", lambda *_: observed.append(os.environ.get(flag)))
        monkeypatch.setattr(
            agents.codex, "launch", lambda *_args, **_kwargs: launcher.exec_or_spawn(["codex"])
        )
        agents.launch("codex", {}, [], options=agents.LaunchOptions())
        assert observed == [expected]
        assert os.environ.get(flag) == "1" and os.environ.get(owner) == marker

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


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_relay_child_launch_respects_outer_summary_policy(monkeypatch, agent):
    from ucode import agents
    from ucode.agents import claude, codex

    flag = "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES"
    marker = "UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL"
    monkeypatch.setenv(flag, "1")
    monkeypatch.setenv(marker, "null")
    observed = []

    def stop(*_args, **_kwargs):
        observed.append((os.environ.get(flag), os.environ.get(marker)))
        raise RuntimeError("stop at launch boundary")

    if agent == "claude":
        monkeypatch.setattr(claude, "_claude_launch_argv", stop)
        monkeypatch.setattr(
            claude, "launch", lambda *_args, **_kwargs: claude._launch_relayed({}, "claude", [])
        )
    else:
        monkeypatch.setattr(codex.metrics, "agent_handoff", stop)
        monkeypatch.setattr(
            codex,
            "launch",
            lambda *_args, **_kwargs: codex._launch_codex_with_otel_proxy(
                {}, ["codex"], [], "https://example.com", otel_tracing=False, relay=None
            ),
        )
    with pytest.raises(RuntimeError, match="stop at launch boundary"):
        agents.launch(agent, {}, [], options=agents.LaunchOptions())
    assert observed == ([("1", "null")] if agent == "claude" else [(None, None)])
    assert os.environ[flag] == "1" and os.environ[marker] == "null"


class TestSpawnDetached:
    def test_posix_spawns_detached_without_waiting(self, monkeypatch):
        monkeypatch.setenv("UCODE_QUIET_STARTUP", "1")
        proc = MagicMock()
        with (
            patch.object(launcher.os, "name", "posix"),
            patch.object(launcher.subprocess_cross_os, "popen", return_value=proc) as popen,
            patch.object(launcher.metrics, "agent_handoff") as handoff,
        ):
            launcher.spawn_detached(["/Applications/Cursor.app/Contents/MacOS/Cursor"])

        proc.wait.assert_not_called()
        handoff.assert_called_once()
        popen.assert_called_once()
        args, kwargs = popen.call_args
        assert args == (["/Applications/Cursor.app/Contents/MacOS/Cursor"],)
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["stdout"] is subprocess.DEVNULL
        assert kwargs["stderr"] is subprocess.DEVNULL
        assert kwargs["close_fds"] is True
        assert kwargs["start_new_session"] is True
        assert "creationflags" not in kwargs
        assert "UCODE_QUIET_STARTUP" not in kwargs["env"]
        assert os.environ.get("UCODE_QUIET_STARTUP") == "1"

    def test_windows_uses_detached_process_flags_and_passes_custom_env(self):
        proc = MagicMock()
        custom_env = {"FOO": "bar", "UCODE_QUIET_STARTUP": "1"}
        with (
            patch.object(launcher.os, "name", "nt"),
            patch.object(launcher.subprocess, "DETACHED_PROCESS", 0x00000008, create=True),
            patch.object(launcher.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200, create=True),
            patch.object(launcher.subprocess_cross_os, "popen", return_value=proc) as popen,
            patch.object(launcher.metrics, "agent_handoff") as handoff,
        ):
            launcher.spawn_detached([r"C:\Cursor\Cursor.exe", "."], env=custom_env)

        proc.wait.assert_not_called()
        handoff.assert_called_once()
        args, kwargs = popen.call_args
        assert args == ([r"C:\Cursor\Cursor.exe", "."],)
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["stdout"] is subprocess.DEVNULL
        assert kwargs["stderr"] is subprocess.DEVNULL
        assert kwargs["close_fds"] is True
        assert kwargs["creationflags"] == (0x00000008 | 0x00000200)
        assert "start_new_session" not in kwargs
        assert kwargs["env"] == {"FOO": "bar"}
        assert custom_env["UCODE_QUIET_STARTUP"] == "1"

    def test_os_error_skips_handoff_metric(self):
        with (
            patch.object(launcher.os, "name", "posix"),
            patch.object(launcher.subprocess_cross_os, "popen", side_effect=OSError("bad binary")),
            patch.object(launcher.metrics, "agent_handoff") as handoff,
        ):
            with pytest.raises(OSError, match="bad binary"):
                launcher.spawn_detached(["/nonexistent/cursor"])
        handoff.assert_not_called()
