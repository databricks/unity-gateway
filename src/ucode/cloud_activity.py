"""Report active turns from inside a cloud terminal, independently of the SSH client."""

from __future__ import annotations

import contextlib
import json
import os
import select
import shlex
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

SOCKET = Path("/run/databricks-sandbox-activity.sock")
LAUNCH = "_UG_CLOUD_TERMINAL"
CHANNEL = "_UG_CLOUD_ACTIVITY"
INTERVAL = 15
# A missing Stop hook (e.g. an interrupted turn) must not keep an idle TUI alive forever.
MAX_SILENCE = 15 * 60


def start() -> None:
    """Only the remote ug in a new tmux pane owns the reporter. No files survive restart."""
    os.environ.pop(CHANNEL, None)
    if os.environ.pop(LAUNCH, None) != "1" or sys.platform != "linux":
        return
    from ucode.os_compatibility.subprocess_cross_os import popen

    try:
        if not SOCKET.is_socket():
            return
        # A pidfd follows ug across exec into the agent and cannot be reused by another PID.
        name = f"ug-cloud-{uuid.uuid4().hex}"
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.bind(b"\0" + name.encode())
            owner = os.pidfd_open(os.getpid())
            try:
                popen(
                    [sys.executable, "-I", __file__, "watch", str(owner), str(channel.fileno())],
                    pass_fds=(owner, channel.fileno()),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    env={},
                )
            finally:
                os.close(owner)
        os.environ[CHANNEL] = name
    except (OSError, AttributeError):
        # Old kernels and images without a working endpoint still support live resume.
        return


def hooks(agent: str) -> dict:
    """Per-launch only. Keep hook definitions stable across sessions for Codex trust."""
    if not os.environ.get(CHANNEL):
        return {}
    events = {
        "UserPromptSubmit": "busy",
        "PreToolUse": "tool",
        "PostToolUse": "busy",
        "PermissionRequest": "idle",
        "Stop": "idle",
    }
    if agent == "claude":
        events.update(
            PostToolUseFailure="busy", StopFailure="idle", SessionEnd="idle", Notification="idle"
        )
    else:
        # Codex skips Stop when the user cancels a turn with Escape.
        events["Interrupt"] = "idle"
    groups = {}
    for event, action in events.items():
        command = shlex.join([sys.executable, "-I", __file__, action])
        group: dict = {"hooks": [{"type": "command", "command": command, "timeout": 2}]}
        if event == "Notification":
            group["matcher"] = "idle_prompt|permission_prompt"
        groups[event] = [group]
    return groups


def add_codex_hooks(config: dict) -> None:
    for event, groups in hooks("codex").items():
        config.setdefault("hooks", {}).setdefault(event, []).extend(groups)


def _notify(action: str) -> None:
    # No prompt, tool arguments, session identifiers or credentials go to the daemon.
    if action == "tool":
        tool = json.load(sys.stdin).get("tool_name")
        action = "idle" if tool in ("AskUserQuestion", "request_user_input") else "busy"
    name = os.environ.get(CHANNEL)
    if name:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.setblocking(False)
            channel.sendto(b"1" if action == "busy" else b"0", b"\0" + name.encode())


def _watch(owner: int, channel: socket.socket) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sandbox:
        sandbox.setblocking(False)
        deadline = next_pulse = 0.0
        while True:
            now = time.monotonic()
            wait = max(0.0, next_pulse - now) if now < deadline else None
            ready, _, _ = select.select([owner, channel], [], [], wait)
            if owner in ready:
                return
            now = time.monotonic()
            if channel in ready:
                deadline = now + MAX_SILENCE if channel.recv(2) == b"1" else 0.0
            if next_pulse <= now < deadline:
                with contextlib.suppress(OSError):
                    sandbox.sendto(b"\x01", str(SOCKET))
                next_pulse = now + INTERVAL


if __name__ == "__main__":
    if sys.argv[1] == "watch":
        with socket.socket(fileno=int(sys.argv[3])) as channel:
            _watch(int(sys.argv[2]), channel)
    else:
        with contextlib.suppress(OSError, ValueError, AttributeError):
            _notify(sys.argv[1])
