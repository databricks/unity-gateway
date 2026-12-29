"""Bounded operational metadata for the Desktop native connection."""

from __future__ import annotations

import json
import os
import re
import stat
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO, cast
from uuid import UUID

from ucode import config_io
from ucode.codex_args import codex_command_index

PREFIX = "UG_CODEX_DESKTOP_ADAPTER "
SESSION_ROOT_ENV = "UG_CODEX_DESKTOP_SESSION_ROOT"
MAX_RECORDS = 64
MAX_RECORD_BYTES = 2048
MAX_FILES = 16
_LOG_NAME = re.compile(r"adapter-[0-9]+\.log")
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
        "spawn_hook",
        "settings_activity",
    }
)
METHODS = frozenset(
    {
        "initialize",
        "config/read",
        "config/value/write",
        "config/batchWrite",
        "externalAgentConfig/import",
        "plugin/list",
        "plugin/install",
        "plugin/uninstall",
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
ERROR_REASONS = frozenset(
    {
        "invalid_thread_id",
        "missing_context",
        "cwd_missing",
        "project_override",
        "workspace_changed",
        "settings_changed",
        "unknown_resume",
        "static_state",
        "static_recipe",
        "model_provider",
        "request_overrides",
        "metadata_type",
        "cwd_changed",
        "other",
    }
)
ROOT_SETTINGS = frozenset(
    {
        "model",
        "model_reasoning_effort",
        "notice",
        "projects",
        "personality",
        "model_verbosity",
        "features",
        "model_provider",
        "model_providers",
        "model_catalog_json",
        "hooks",
        "responses_api_metadata",
        "approval_policy",
        "sandbox_mode",
        "sandbox_workspace_write",
        "permissions",
        "profile",
        "profiles",
        "mcp_servers",
        "history",
        "tui",
        "analytics",
        "check_for_update_on_startup",
        "notify",
        "other",
    }
)
BINDING_REASONS = frozenset(
    {
        "root_path",
        "path_type",
        "path_permissions",
        "thread_id",
        "parent_size",
        "parent_json",
        "parent_schema",
        "parent_chain",
        "parent_changed",
        "controls_missing",
        "controls_environment",
        "proof_size",
        "proof_json",
        "proof_record_schema",
        "proof_schema",
        "cwd_missing",
        "cwd_changed",
        "project_override",
        "configuration",
        "digest_mismatch",
        "other",
    }
)
BINDING_TARGETS = frozenset({"root", "thread", "parent", "controls", "proof"})
ENUM_FIELDS = {
    "mode": frozenset({"session", "passthrough"}),
    "method": METHODS,
    "ownership": frozenset({"adapter", "caller", "unavailable", "child", "unknown"}),
    "registration": frozenset({"ready", "unavailable", "caller", "child", "unmatched", "error"}),
    "action": ACTIONS,
    "error_kind": frozenset({"io", "value", "runtime", "unexpected"}),
    "error_reason": ERROR_REASONS,
    "setting": ROOT_SETTINGS,
    "binding_reason": BINDING_REASONS,
    "binding_target": BINDING_TARGETS,
    "stage": frozenset(
        {"entry", "payload", "binding", "preflight", "selection", "return", "error"}
    ),
    "hook_reason": frozenset(
        {
            "accepted",
            "invalid_payload",
            "invalid_launch",
            "invalid_cli",
            "invalid_binding",
            "invalid_transcript",
            "stale_config",
            "stale_policy",
            "stale_managed",
            "stale_hooks",
            "stale_system",
            "stale_user_config",
            "project_override",
            "disabled",
            "explicit_model",
            "state_changed",
            "policy_changed",
            "settings_changed",
            "models_changed",
            "managed_scope",
            "unsupported_tool",
            "missing_auth",
            "missing_candidates",
            "budget_expired",
            "no_decision",
            "unexpected",
            "other",
        }
    ),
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
        "tracking_complete",
    }
)
INTEGER_FIELDS = {
    "argument_count": (0, 256),
    "app_server_index": (-1, 256),
    "command_index": (-1, 256),
    "tool_count_before": (0, 256),
    "tool_count_after": (0, 256),
    "pending_count": (0, 16),
}

SETTINGS_WRITE_METHODS = frozenset(
    {
        "config/value/write",
        "config/batchWrite",
        "externalAgentConfig/import",
        "plugin/install",
        "plugin/uninstall",
    }
)
MAX_PENDING_SETTINGS = 16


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


class DesktopControlError(ValueError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason if reason in ERROR_REASONS else "other"


class DesktopBindingError(ValueError):
    def __init__(self, reason: str, message: str, *, target: str | None = None):
        super().__init__(message)
        self.reason = reason if reason in BINDING_REASONS else "other"
        self.target = target if target in BINDING_TARGETS else None


def is_bound_desktop_child(thread_id: object) -> bool:
    root = os.environ.get(SESSION_ROOT_ENV)
    if not root or not isinstance(thread_id, str):
        return False
    try:
        canonical = str(UUID(thread_id))
    except ValueError:
        return False
    return canonical == thread_id and (Path(root) / canonical / "root.json").is_file()


def binding_error_fields(
    error: Exception, *, reason: str | None = None, target: str | None = None
) -> dict[str, object]:
    if isinstance(error, DesktopBindingError):
        reason, target = error.reason, error.target
    elif isinstance(error, DesktopControlError):
        reason = {
            "invalid_thread_id": "thread_id",
            "missing_context": "controls_missing",
            "cwd_missing": "cwd_missing",
            "project_override": "project_override",
        }.get(error.reason, "other")
        target = "controls" if reason == "controls_missing" else None
    fields: dict[str, object] = {"binding_reason": reason if reason in BINDING_REASONS else "other"}
    if target in BINDING_TARGETS:
        fields["binding_target"] = target
    return fields


def error_reason(exc: Exception) -> str:
    if isinstance(exc, DesktopControlError) and exc.reason in ERROR_REASONS:
        return exc.reason
    return "other"


def record_spawn_hook(
    diagnostics: AdapterDiagnostics | None,
    stage: str,
    hook_reason: str,
    *,
    success: bool | None = None,
    error: Exception | None = None,
    binding_reason: str | None = None,
    binding_target: str | None = None,
) -> None:
    if diagnostics is None:
        return
    fields: dict[str, object] = {"stage": stage, "hook_reason": hook_reason}
    if success is not None:
        fields["success"] = success
    if error is not None:
        fields["error_kind"] = error_kind(error)
        if hook_reason == "invalid_binding":
            fields.update(binding_error_fields(error, reason=binding_reason, target=binding_target))
    diagnostics.emit("spawn_hook", **fields)


@contextmanager
def spawn_hook_errors(
    diagnostics: AdapterDiagnostics | None,
    reason: str,
    *,
    binding_reason: str | None = None,
    binding_target: str | None = None,
) -> Iterator[None]:
    try:
        yield
    except Exception as exc:  # noqa: BLE001 -- Record only a fixed category, then preserve the exception.
        record_spawn_hook(
            diagnostics,
            "error",
            "budget_expired" if isinstance(exc, TimeoutError) else reason,
            success=False,
            error=exc,
            binding_reason=binding_reason,
            binding_target=binding_target,
        )
        raise


class SettingsActivity:
    def __init__(self):
        self.pending: dict[str | int, str] = {}
        self.tracking_complete = True
        self.initialized = False

    def request(self, message: dict, diagnostics: AdapterDiagnostics) -> None:
        method = message.get("method")
        if not isinstance(method, str):
            return
        request_id = message.get("id")
        valid_id = type(request_id) in (str, int)
        collision = valid_id and request_id in self.pending
        if method == "initialize" and not self.initialized:
            self.initialized = True
            if collision:
                self.tracking_complete = False
        elif method in SETTINGS_WRITE_METHODS:
            if not valid_id or collision or len(self.pending) >= MAX_PENDING_SETTINGS:
                self.tracking_complete = False
            else:
                self.pending[cast(str | int, request_id)] = method
        elif collision:
            self.tracking_complete = False
        else:
            return
        diagnostics.emit(
            "settings_activity",
            stage="entry",
            method=method if method in METHODS else "other",
            pending_count=len(self.pending),
            tracking_complete=self.tracking_complete,
        )

    def response(self, message: dict, diagnostics: AdapterDiagnostics) -> None:
        request_id = message.get("id")
        if (
            message.get("method") is not None
            or type(request_id) not in (str, int)
            or not ("result" in message or "error" in message)
        ):
            return
        method = self.pending.pop(request_id, None)
        if method is None:
            return
        diagnostics.emit(
            "settings_activity",
            stage="return",
            method=method,
            pending_count=len(self.pending),
            tracking_complete=self.tracking_complete,
            success="result" in message and "error" not in message,
        )


class AdapterDiagnostics:
    def __init__(self, stream: TextIO | None = None):
        self.stream = stream
        self.count = 0
        self.lock = threading.Lock()
        self.lines: list[str] = []

    def _write_file(self) -> None:
        try:
            directory = config_io.APP_DIR / "codex-desktop"
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if directory.is_symlink():
                return
            if os.name != "nt":
                directory.chmod(0o700)
            path = directory / f"adapter-{os.getpid()}.log"
            if path.is_symlink():
                return
            config_io.atomic_write_text(path, "".join(self.lines))
            self._prune(directory, path)
        except OSError:
            pass

    @staticmethod
    def _prune(directory: Path, current: Path) -> None:
        older = []
        for path in directory.iterdir():
            if path == current or _LOG_NAME.fullmatch(path.name) is None:
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                older.append((info.st_mtime_ns, path.name, path))
        for _, _, path in sorted(older, reverse=True)[MAX_FILES - 1 :]:
            try:
                path.unlink()
            except OSError:
                pass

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
            self.lines.append(line + "\n")
            if self.stream is None:
                self._write_file()
                return
            try:
                self.stream.write(line + "\n")
                self.stream.flush()
            except (OSError, RuntimeError, ValueError):
                pass
