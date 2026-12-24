"""Bounded operational metadata for the Desktop native connection."""

from __future__ import annotations

import json
import sys
import threading
from typing import TextIO

from ucode.codex_args import codex_command_index

PREFIX = "UG_CODEX_DESKTOP_ADAPTER "
MAX_RECORDS = 64
MAX_RECORD_BYTES = 2048
EVENTS = frozenset(
    {
        "entry",
        "dispatch",
        "client_method",
        "tool_injection",
        "registration",
        "tool_call",
        "error",
        "limit",
    }
)
METHODS = frozenset(
    {
        "initialize",
        "thread/start",
        "thread/resume",
        "thread/fork",
        "turn/start",
        "turn/steer",
        "turn/interrupt",
        "newConversation",
        "resumeConversation",
        "forkConversation",
        "sendUserMessage",
        "sendUserTurn",
        "other",
    }
)
ACTIONS = frozenset({"on", "off", "status", "logs", "usage", "cancel", "other"})
ENUM_FIELDS = {
    "mode": frozenset({"session", "passthrough"}),
    "method": METHODS,
    "ownership": frozenset({"adapter", "caller", "unavailable", "child", "unknown"}),
    "registration": frozenset({"ready", "unavailable", "caller", "child", "unmatched", "error"}),
    "action": ACTIONS,
    "error_kind": frozenset({"io", "value", "runtime", "unexpected"}),
}
BOOLEAN_FIELDS = frozenset(
    {
        "known_config_flag",
        "known_enable_flag",
        "known_disable_flag",
        "known_stdio_flag",
        "known_listen_flag",
        "known_startup_config_flag",
        "known_help_flag",
        "known_version_flag",
        "experimental_api",
        "success",
    }
)
INTEGER_FIELDS = {
    "argument_count": (0, 256),
    "app_server_index": (-1, 256),
    "command_index": (-1, 256),
    "tool_count_before": (0, 256),
    "tool_count_after": (0, 256),
}


def _valid_field(key: str, value: object) -> bool:
    if key in ENUM_FIELDS:
        return isinstance(value, str) and value in ENUM_FIELDS[key]
    if key in BOOLEAN_FIELDS:
        return type(value) is bool
    if key in INTEGER_FIELDS:
        lower, upper = INTEGER_FIELDS[key]
        return type(value) is int and lower <= value <= upper
    return False


def argument_shape(argv: list[str]) -> dict:
    flags = {arg.partition("=")[0] for arg in argv if arg.startswith("-")}
    command_index = codex_command_index(argv)
    return {
        "argument_count": min(len(argv), 256),
        "app_server_index": min(argv.index("app-server"), 256) if "app-server" in argv else -1,
        "command_index": min(command_index, 256) if command_index is not None else -1,
        "known_config_flag": bool(flags & {"-c", "--config"})
        or any(arg.startswith("-c") and not arg.startswith("--") for arg in argv),
        "known_enable_flag": "--enable" in flags,
        "known_disable_flag": "--disable" in flags,
        "known_stdio_flag": "--stdio" in flags,
        "known_listen_flag": "--listen" in flags,
        "known_startup_config_flag": "--print-startup-config" in flags,
        "known_help_flag": bool(flags & {"-h", "--help"}),
        "known_version_flag": bool(flags & {"-V", "--version"}),
    }


def error_kind(exc: Exception) -> str:
    if isinstance(exc, OSError):
        return "io"
    if isinstance(exc, ValueError):
        return "value"
    if isinstance(exc, RuntimeError):
        return "runtime"
    return "unexpected"


class AdapterDiagnostics:
    def __init__(self, stream: TextIO | None = None):
        self.stream = stream
        self.count = 0
        self.lock = threading.Lock()

    def emit(self, event: str, **fields: object) -> None:
        if not isinstance(event, str) or event not in EVENTS:
            return
        if any(not _valid_field(key, value) for key, value in fields.items()):
            return
        with self.lock:
            if self.count >= MAX_RECORDS:
                return
            self.count += 1
            row = {"event": event, "sequence": self.count, **fields}
            if self.count == MAX_RECORDS:
                row = {"event": "limit", "sequence": self.count}
            line = PREFIX + json.dumps(row, ensure_ascii=True, separators=(",", ":"))
            if len((line + "\n").encode("utf-8")) > MAX_RECORD_BYTES:
                return
            try:
                stream = self.stream if self.stream is not None else sys.stderr
                stream.write(line + "\n")
                stream.flush()
            except (OSError, RuntimeError, ValueError):
                pass
