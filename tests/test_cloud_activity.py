"""Exercise the remote, session-scoped workload activity reporter."""

import contextlib
import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from ucode import cloud
from ucode import cloud_activity as activity
from ucode.agents import claude
from ucode.codex_config import codex_config_args


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_only_the_new_interactive_pane_enables_activity(agent):
    target = cloud.Target("https://example.org", None, None, "/project")
    launch = cloud.modern_launch_argv(agent, [], target.host, "ug")
    terminal = uuid.uuid4().hex
    assert activity.LAUNCH in cloud.remote_command(
        target, launch, tty=True, terminal=terminal, agent=agent
    )
    assert activity.LAUNCH not in cloud.remote_command(target, launch)
    assert activity.LAUNCH not in cloud.remote_command(target, launch, tty=True)
    assert activity.LAUNCH not in cloud.remote_command(
        target, [], tty=True, terminal=terminal, attach=True
    )


def test_missing_socket_or_nested_launch_skips_hooks(monkeypatch, tmp_path):
    monkeypatch.setattr(activity, "SOCKET", tmp_path / "absent")
    monkeypatch.setenv(activity.LAUNCH, "1")
    monkeypatch.setenv(activity.CHANNEL, "inherited")
    activity.start()
    assert not activity.hooks("claude")
    assert not activity.hooks("codex")
    assert activity.LAUNCH not in os.environ


def test_hooks_preserve_existing_settings_and_codex_trust(monkeypatch, tmp_path):
    monkeypatch.setenv(activity.CHANNEL, "first")
    user_stop = {"hooks": [{"type": "command", "command": "echo existing"}]}
    config = {"hooks": {"Stop": [user_stop]}}
    path = tmp_path / "settings.json"
    original = json.dumps(config)
    path.write_text(original)
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", path)
    argv = claude._build_claude_argv("claude", [])
    normal = json.loads(argv[argv.index("--settings") + 1])
    routed, _ = claude._compose_v2_settings([])
    assert path.read_text() == original
    activity.add_codex_hooks(config)
    for settings in (normal, routed, config):
        assert user_stop in settings["hooks"]["Stop"]
        assert len(settings["hooks"]["Stop"]) == 2
        assert settings["hooks"]["PermissionRequest"]
    assert "state" not in config["hooks"]
    assert "--dangerously-bypass-hook-trust" not in codex_config_args(config)
    first = activity.hooks("codex")
    monkeypatch.setenv(activity.CHANNEL, "second")
    assert activity.hooks("codex") == first


@pytest.mark.skipif(sys.platform != "linux", reason="Sandbox hooks use Linux abstract sockets")
@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_real_hook_commands_signal_only_turn_state(monkeypatch, agent):
    name = uuid.uuid4().hex
    monkeypatch.setenv(activity.CHANNEL, name)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as events:
        events.bind(b"\0" + name.encode())
        events.settimeout(2)
        question = "AskUserQuestion" if agent == "claude" else "request_user_input"
        cases = [
            ("UserPromptSubmit", "", b"1"),
            ("PreToolUse", "Bash", b"1"),
            ("PermissionRequest", "", b"0"),
            ("PostToolUse", "", b"1"),
            ("PreToolUse", question, b"0"),
            ("Stop", "", b"0"),
        ]
        if agent == "claude":
            cases.extend(
                [("Notification", "", b"0"), ("StopFailure", "", b"0"), ("SessionEnd", "", b"0")]
            )
        else:
            cases.append(("Interrupt", "", b"0"))
        for event, tool, expected in cases:
            command = activity.hooks(agent)[event][0]["hooks"][0]["command"]
            result = subprocess.run(
                shlex.split(command),
                input=json.dumps({"prompt": "private", "tool_name": tool}),
                capture_output=True,
                text=True,
                check=True,
                timeout=5,
            )
            assert result.stdout == result.stderr == ""
            assert events.recv(512) == expected


@contextlib.contextmanager
def _pair(kind):
    left, right = socket.socketpair(type=kind)
    with left, right:
        yield left, right


@pytest.mark.skipif(os.name != "posix", reason="Sandbox runs Linux")
def test_busy_refreshes_idle_expires_and_owner_exit_ends_the_reporter(monkeypatch):
    with (
        tempfile.TemporaryDirectory(dir="/tmp") as tmp,
        socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sandbox,
        _pair(socket.SOCK_DGRAM) as events,
        _pair(socket.SOCK_STREAM) as owner,
    ):
        path = Path(tmp) / "pulse"
        sandbox.bind(str(path))
        monkeypatch.setattr(activity, "SOCKET", path)
        # Keep real datagram delivery but advance the reporter clock across the
        # entire stale-turn limit without depending on the test host's scheduling.
        clock = 0
        pulses = []
        closing = owner[0].fileno()
        incoming = iter([(1, b"1"), (34, b"0"), (100, b"1"), (1100, b"1"), (1101, None)])
        event_at, data = next(incoming)

        def wait(*args):
            nonlocal clock, event_at, data
            while True:
                try:
                    pulses.append((clock, sandbox.recv(1024)))
                except BlockingIOError:
                    break
            timeout = args[-1]
            if timeout is not None and clock + timeout < event_at:
                assert timeout > 0
                clock += timeout
                return [], [], []
            clock = event_at
            if data is None:
                return [closing], [], []
            events[1].send(data)
            event_at, data = next(incoming)
            return [events[0]], [], []

        sandbox.setblocking(False)
        monkeypatch.setattr(activity, "select", SimpleNamespace(select=wait))
        monkeypatch.setattr(activity, "time", SimpleNamespace(monotonic=lambda: clock))
        activity._watch(closing, events[0])
        assert pulses == [(when, b"\x01") for when in [1, 16, 31, *range(100, 1000, 15), 1100]]
