"""Bounded performance observations; OTel aggregation and uploads run out of process."""

from __future__ import annotations

import inspect
import json
import math
import os
import re
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from functools import wraps
from typing import Any
from urllib.parse import urlsplit

UG_STARTUP_DURATION_MS = "ug_startup_duration_ms"
UG_CONFIGURE_DURATION_MS = "ug_configure_duration_ms"
CLI_IMPORT_DURATION_MS = "cli_import_duration_ms"
DEPENDENCY_SETUP_DURATION_MS = "dependency_setup_duration_ms"
DEPENDENCY_INSTALL_OPERATION = "dependency_install"
DEPENDENCY_INSTALL_DURATION_MS = f"{DEPENDENCY_INSTALL_OPERATION}_duration_ms"
AGENT_CONFIGURATION_DURATION_MS = "agent_configuration_duration_ms"
SKILLS_REFRESH_OPERATION = "skills_refresh"
SKILLS_REFRESH_DURATION_MS = f"{SKILLS_REFRESH_OPERATION}_duration_ms"
COMMAND_OPERATION = "command"
UG_CLI_ERROR = "ug_cli_error"
CLAUDE_ANSWER_DELIVERY_OPERATION = "claude_answer_delivery"
DATABRICKS_TOKEN_FETCH_OPERATION = "databricks_token_fetch"
DATABRICKS_TOKEN_FETCH_DURATION_MS = f"{DATABRICKS_TOKEN_FETCH_OPERATION}_duration_ms"
# Scope slot, not a label: `record_awaited_duration` stashes it on the measure scope and
# `measure` records it as the operation's duration instead of the wall time around the
# call, so a caller that awaited another thread's fetch reports that fetch's duration
# (see the Databricks token fetch's in-process single flight) without the per-sample ms
# value ever shipping as an exported attribute.
AWAITED_DURATION_MS = "awaited_duration_ms"
DATABRICKS_LOGIN_OPERATION = "databricks_login"
# The api_operation label for the gateway's model listing (`/models`).
MODELS_LIST_OPERATION = "models_list"
DATABRICKS_LOGIN_DURATION_MS = f"{DATABRICKS_LOGIN_OPERATION}_duration_ms"
CODING_AGENT_CONFIG_FETCH_DURATION_MS = "coding_agent_config_fetch_duration_ms"
CODING_AGENT_CONFIG_RESOLVE_OPERATION = "coding_agent_config_resolve"
CODING_AGENT_CONFIG_RESOLVE_DURATION_MS = f"{CODING_AGENT_CONFIG_RESOLVE_OPERATION}_duration_ms"
MANAGED_MCP_RECONCILE_OPERATION = "managed_mcp_reconcile"
MANAGED_MCP_RECONCILE_DURATION_MS = f"{MANAGED_MCP_RECONCILE_OPERATION}_duration_ms"
MODEL_SERVICE_ACCESS_CHECK_DURATION_MS = "model_service_access_check_duration_ms"
MODEL_SERVICE_DISCOVERY_OPERATION = "model_service_discovery"
MODEL_SERVICE_DISCOVERY_DURATION_MS = f"{MODEL_SERVICE_DISCOVERY_OPERATION}_duration_ms"
CLAUDE_GATEWAY_CATALOG_REFRESH_DURATION_MS = "claude_gateway_catalog_refresh_duration_ms"
MESSAGES_TRANSLATED_LISTING_DURATION_MS = "messages_translated_listing_duration_ms"
HTTP_REQUEST_DURATION_MS = "http_request_duration_ms"
HTTP_RETRY_COUNT = "http_retry_count"
UG_USAGE_DURATION_MS = "ug_usage_duration_ms"
ROUTING_DECISION_OPERATION = "routing_decision"
ROUTING_DECISION_DURATION_MS = f"{ROUTING_DECISION_OPERATION}_duration_ms"
SAVINGS_PRICE_REFRESH_OPERATION = "savings_price_refresh"
ATTACHMENT_CONTEXT_RESOLVE_OPERATION = "attachment_context_resolve"
SAVINGS_PRICE_REFRESH_DURATION_MS = f"{SAVINGS_PRICE_REFRESH_OPERATION}_duration_ms"
SAVINGS_SETUP_OPERATION = "savings_setup"
ROUTE_VALIDATION_DURATION_MS = "route_validation_duration_ms"
PROXY_REQUEST_OPERATION = "proxy_request"
PROXY_REQUEST_DURATION_MS = f"{PROXY_REQUEST_OPERATION}_duration_ms"
PROXY_UPSTREAM_HEADERS_DURATION_MS = "proxy_upstream_headers_duration_ms"
PROXY_FIRST_BYTE_DURATION_MS = "proxy_first_byte_duration_ms"
PROXY_AUTH_RETRY_COUNT = "proxy_auth_retry_count"
PROXY_RESPONSE_BYTES = "proxy_response_bytes"
PUBLISHED_AGENT_CONFIG_DURATION_MS = "published_agent_config_duration_ms"
MANAGED_SKILLS_CONFIGURE_DURATION_MS = "managed_skills_configure_duration_ms"
MCP_RESTORE_DURATION_MS = "mcp_restore_duration_ms"
CLAUDE_DESKTOP_CONFIGURE_DURATION_MS = "claude_desktop_configure_duration_ms"
CLAUDE_COWORK_PLUGIN_SYNC_DURATION_MS = "claude_cowork_plugin_sync_duration_ms"
DATABRICKS_CLI_DISCOVERY_DURATION_MS = "databricks_cli_discovery_duration_ms"
# Best-effort probes that fall back silently. `probe` times each one and reports a timeout as a
# continued-with-fallback failure; the operation names double as the duration metric prefixes.
DATABRICKS_CLI_VERSION_OPERATION = "databricks_cli_version"
CURSOR_CLI_VERSION_OPERATION = "cursor_cli_version"
CURSOR_IDE_VERSION_OPERATION = "cursor_ide_version"
AGENT_VERSION_CHECK_OPERATION = "agent_version_check"
WORKSPACE_CIMD_PROBE_OPERATION = "workspace_cimd_probe"
OAUTH_CLIENT_PROBE_OPERATION = "oauth_client_probe"

MAX_OBSERVATIONS = 1000
MAX_HANDOFF_BYTES = 2 * 1024 * 1024
EXPORT_INTERVAL_SECONDS = 60
DURATION_METRICS = frozenset(
    {
        UG_STARTUP_DURATION_MS,
        UG_CONFIGURE_DURATION_MS,
        CLI_IMPORT_DURATION_MS,
        DEPENDENCY_SETUP_DURATION_MS,
        DEPENDENCY_INSTALL_DURATION_MS,
        DATABRICKS_TOKEN_FETCH_DURATION_MS,
        DATABRICKS_LOGIN_DURATION_MS,
        CODING_AGENT_CONFIG_FETCH_DURATION_MS,
        CODING_AGENT_CONFIG_RESOLVE_DURATION_MS,
        MANAGED_MCP_RECONCILE_DURATION_MS,
        MODEL_SERVICE_ACCESS_CHECK_DURATION_MS,
        MODEL_SERVICE_DISCOVERY_DURATION_MS,
        CLAUDE_GATEWAY_CATALOG_REFRESH_DURATION_MS,
        MESSAGES_TRANSLATED_LISTING_DURATION_MS,
        AGENT_CONFIGURATION_DURATION_MS,
        SKILLS_REFRESH_DURATION_MS,
        ROUTING_DECISION_DURATION_MS,
        ROUTE_VALIDATION_DURATION_MS,
        SAVINGS_PRICE_REFRESH_DURATION_MS,
        UG_USAGE_DURATION_MS,
        HTTP_REQUEST_DURATION_MS,
        PROXY_UPSTREAM_HEADERS_DURATION_MS,
        PROXY_FIRST_BYTE_DURATION_MS,
        PROXY_REQUEST_DURATION_MS,
        PUBLISHED_AGENT_CONFIG_DURATION_MS,
        MANAGED_SKILLS_CONFIGURE_DURATION_MS,
        MCP_RESTORE_DURATION_MS,
        CLAUDE_DESKTOP_CONFIGURE_DURATION_MS,
        CLAUDE_COWORK_PLUGIN_SYNC_DURATION_MS,
        DATABRICKS_CLI_DISCOVERY_DURATION_MS,
        f"{DATABRICKS_CLI_VERSION_OPERATION}_duration_ms",
        f"{CURSOR_CLI_VERSION_OPERATION}_duration_ms",
        f"{CURSOR_IDE_VERSION_OPERATION}_duration_ms",
        f"{AGENT_VERSION_CHECK_OPERATION}_duration_ms",
        f"{WORKSPACE_CIMD_PROBE_OPERATION}_duration_ms",
        f"{OAUTH_CLIENT_PROBE_OPERATION}_duration_ms",
    }
)
COUNTER_METRICS = frozenset({HTTP_RETRY_COUNT, PROXY_AUTH_RETRY_COUNT, UG_CLI_ERROR})
METRICS = DURATION_METRICS | COUNTER_METRICS | {PROXY_RESPONSE_BYTES}
STRING_LABELS = frozenset(
    {
        "command",
        "agent",
        "dependency",
        "action",
        "token_source",
        "login_method",
        "config_scope",
        "routing_trigger",
        "api_operation",
        "http_method",
        "proxy_mode",
        "phase",
        "operation",
        "error_code",
    }
)
BOOL_LABELS = frozenset(
    {
        "preflight_skipped",
        "first_time_setup",
        "interactive_login",
        "cli_version_check_skipped",
        "interactive_wait",
        "in_process_cache_hit",
        "cache_hit",
        "deadline_reached",
        "show_all",
        "client_disconnected",
        "continued_with_fallback",
    }
)
INT_LABELS = frozenset({"http_status_code", "attempt", "process_exit_code"})
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.+\-]{1,128}\Z")
_scope: ContextVar[dict[str, Any] | None] = ContextVar("ug_metric_scope", default=None)
_runtime: Recorder | None = None
_AGENT_SESSION_COMMANDS = frozenset(
    {
        "auth-token",
        "otel-proxy",
        "otel-headers",
        "mcp-proxy",
        "claude-router-hook",
        "codex-router-hook",
        "cowork-hook",
        "copilot-seat-runtime",
        "copilot-app-restart",
        "claude-desktop-auth",
        "smart-router-describe",
        "smart-router-logs",
        "smart-router-first-prompt-route",
    }
)


def _best_effort(fn: Callable[..., None]) -> Callable[..., None]:
    # Use only for telemetry operations, never for the command being measured.
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with suppress(Exception):
            fn(*args, **kwargs)

    return wrapped


def _labels(values: dict[str, Any]) -> dict[str, str | bool | int]:
    result = {}
    for key, value in values.items():
        if key in STRING_LABELS and isinstance(value, str) and _IDENTIFIER.fullmatch(value):
            result[key] = value
        elif key in BOOL_LABELS and type(value) is bool:
            result[key] = value
        elif key in INT_LABELS and type(value) is int and -(2**31) <= value < 2**31:
            result[key] = value
    return result


class Recorder:
    def __init__(self, command: str, started: float):
        self.common = _labels({"command": command})
        self.started = started
        self.startup = False
        self.agent_handed_off = False
        self.startup_labels: dict[str, Any] = {
            "interactive_login": False,
            "interactive_wait": False,
            "first_time_setup": False,
            "preflight_skipped": False,
        }
        self.phase = "command"
        self.workspace: str | None = None
        self.credentials: dict[str, tuple[str, dict[str, str]]] = {}
        self.pending: deque[tuple[str | None, str, float | int, dict]] = deque(
            maxlen=MAX_OBSERVATIONS
        )
        self.lock = threading.Lock()
        self.worker_lock = threading.Lock()
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.test_idle = (
            threading.Event() if os.environ.get("UG_TEST_METRICS_DIAGNOSTICS") else None
        )
        self.thread: threading.Thread | None = None
        self.reporter = None
        self.unsent = b""
        self.dirty = False
        self.credentials_dirty = True
        self.flush_requested = False

    def record(self, name: str, value: float | int, workspace: str | None, labels: dict) -> None:
        if name not in METRICS or not math.isfinite(value) or value < 0:
            return
        if not self.lock.acquire(blocking=False):
            return
        try:
            self.pending.append(
                (
                    destination(workspace) if workspace else self.workspace,
                    name,
                    value,
                    {**self.common, **_labels(labels)},
                )
            )
            self.dirty = True
            self._handoff_locked()
        finally:
            self.lock.release()
            if self.reporter is None or self.unsent:
                self.wake.set()

    def bind(self, workspace: str, token: str) -> None:
        from ucode.workspace import split_workspace_key, workspace_headers

        host, selected = split_workspace_key(workspace)
        headers = workspace_headers(host)
        if selected:
            from ucode.workspace import selector_headers

            headers = selector_headers(selected)
        key = destination(workspace)
        if not self.lock.acquire(blocking=False):
            return
        try:
            first_workspace = self.workspace is None
            self.workspace = key
            if len(self.credentials) >= 16 and key not in self.credentials:
                self.credentials.pop(next(iter(self.credentials)))
            self.credentials_dirty |= self.credentials.get(key) != (token, headers)
            self.credentials[key] = (token, headers)
            if first_workspace:
                self.pending = deque(
                    ((w or key, n, v, a) for w, n, v, a in self.pending), maxlen=MAX_OBSERVATIONS
                )
            self.dirty = True
            self._handoff_locked()
        finally:
            self.lock.release()
            if self.reporter is None or self.unsent:
                self.wake.set()

    def set_context(self, **labels: Any) -> None:
        self.common.update(_labels(labels))
        self.dirty = True
        if not self.lock.acquire(blocking=False):
            return
        try:
            for _, _, _, attrs in self.pending:
                if "command" in labels:
                    attrs["command"] = self.common["command"]
                if "agent" in labels and attrs.get("agent") in (None, "unknown"):
                    attrs["agent"] = self.common["agent"]
            self.dirty = True
            self._handoff_locked()
        finally:
            self.lock.release()
            if self.reporter is None or self.unsent:
                self.wake.set()

    def _write_locked(self) -> bool:
        assert self.reporter is not None
        try:
            written = os.write(self.reporter.stdin.fileno(), self.unsent)
            self.unsent = self.unsent[written:]
        except BlockingIOError:
            return False
        except OSError:
            self.reporter.stdin.close()
            self.unsent = b""
            return False
        return not self.unsent

    def _handoff_locked(self) -> None:
        if self.reporter is None or self.reporter.stdin.closed:
            return
        # Finish a partial frame before sending another; EOF discards an incomplete frame.
        if self.unsent and not self._write_locked():
            return
        if not self.dirty and not self.flush_requested:
            return
        message = {
            "observations": list(self.pending),
            "workspace": self.workspace,
            "context": self.common,
            "flush": self.flush_requested,
        }
        if self.credentials_dirty:
            message["credentials"] = self.credentials
        payload = json.dumps(message, separators=(",", ":")).encode() + b"\n"
        self.pending.clear()
        self.dirty = False
        self.flush_requested = False
        if len(payload) > MAX_HANDOFF_BYTES:
            return
        self.credentials_dirty = False
        self.unsent = payload
        self._write_locked()

    def flush(self) -> None:
        self.start_periodic()
        if self.lock.acquire(blocking=False):
            try:
                self.flush_requested = True
                self._handoff_locked()
            finally:
                self.lock.release()
        if self.reporter is None or self.unsent:
            self.wake.set()

    def close(self) -> None:
        self.stop.set()
        if self.lock.acquire(blocking=False):
            try:
                self._handoff_locked()
                if self.reporter is not None:
                    self.reporter.stdin.close()
            finally:
                self.lock.release()
        self.wake.set()

    def start_periodic(self) -> None:
        if self.thread is not None or self.stop.is_set():
            return
        if not self.worker_lock.acquire(blocking=False):
            return
        try:
            if self.thread is None:
                thread = threading.Thread(target=self._export_loop, name="ug-metrics", daemon=True)
                thread.start()
                self.thread = thread
        finally:
            self.worker_lock.release()

    def _export_loop(self) -> None:
        from ucode.metrics.exporter import start_exporter

        try:
            while not self.stop.is_set():
                self.wake.clear()
                with suppress(Exception):
                    if self.reporter is None or self.reporter.poll() is not None:
                        with self.lock:
                            if self.reporter is not None:
                                self.reporter.stdin.close()
                                self.reporter = None
                        reporter = start_exporter()
                        with self.lock:
                            self.reporter = reporter
                            self.unsent = b""
                            self.credentials_dirty = True
                            self.dirty = True
                            self._handoff_locked()
                    else:
                        with self.lock:
                            self._handoff_locked()
                if not self.stop.is_set():
                    if (
                        self.test_idle is not None
                        and self.reporter is not None
                        and not self.unsent
                        and not self.wake.is_set()
                    ):
                        self.test_idle.set()
                    # Retry backpressure only in the daemon, never on a command thread.
                    self.wake.wait(1 if self.unsent else None)
                    if self.test_idle is not None:
                        self.test_idle.clear()
        finally:
            with self.lock:
                if self.reporter is not None:
                    self.reporter.stdin.close()


@_best_effort
def begin(command: str, started: float | None = None) -> None:
    global _runtime
    from ucode.env import env_bool

    if "UG_ENABLE_METRICS_EXPORT" in os.environ and not env_bool("UG_ENABLE_METRICS_EXPORT"):
        return
    runtime = Recorder(command, time.perf_counter() if started is None else started)
    if command in _AGENT_SESSION_COMMANDS:
        runtime.phase = "agent_session"
    runtime.start_periodic()
    _runtime = runtime


@_best_effort
def set_command(command: str) -> None:
    runtime = _runtime
    if runtime is None:
        return
    runtime.phase = "agent_session" if command in _AGENT_SESSION_COMMANDS else "command"
    runtime.set_context(command=command)


@_best_effort
def set_context(**labels: Any) -> None:
    if _runtime is not None:
        _runtime.set_context(**labels)


def bind(workspace: str, token: str) -> None:
    if _runtime is not None:
        try:
            _runtime.bind(workspace, token)
        except Exception:
            pass


def record(name: str, value: float | int, *, workspace: str | None = None, **labels: Any) -> None:
    if _runtime is not None:
        try:
            current = _scope.get() or {}
            _runtime.record(name, value, workspace or current.get("workspace"), labels)
        except Exception:
            pass


@_best_effort
def annotate(**labels: Any) -> None:
    """Update the current measurement's labels; None clears an earlier value."""
    if current := _scope.get():
        for key, value in labels.items():
            if value is None:
                current["labels"].pop(key, None)
        current["labels"].update(_labels(labels))


@_best_effort
def record_awaited_duration(name: str, duration_ms: float) -> None:
    """Attribute the measurement named `name` to the awaited operation's own duration
    instead of the wall time around the call — an untimed fetch's duration, reported once
    by the first timed caller that reuses it. The value rides the measure scope outside
    the label set, so it is never exported as a sample attribute; the innermost scope
    named `name` wins when measurements nest."""
    current = _scope.get()
    while current is not None:
        if current["name"] == name:
            current[AWAITED_DURATION_MS] = duration_ms
            return
        current = current["parent"]


def error_code(error: BaseException | str) -> str:
    # Categorize locally; exception messages, URLs, response bodies and prompts are never exported.
    text = str(error).lower()
    status = re.search(r"\bhttp (\d{3})\b", text)
    if status:
        return f"http_{status[1]}"
    if "timeout" in text or "timed out" in text or isinstance(error, TimeoutError):
        return "timeout"
    if "permission" in text or isinstance(error, PermissionError):
        return "permission_denied"
    if isinstance(error, OSError) or "network" in text:
        return "network_error"
    if "token" in text or "auth" in text or "login" in text or "oauth" in text:
        return "authentication_failed"
    if getattr(error, "returncode", None) is not None:
        return "process_failed"
    return "operation_failed"


def failure(
    operation: str,
    error: BaseException | str,
    *,
    continued_with_fallback: bool = False,
    **labels: Any,
) -> None:
    runtime = _runtime
    if runtime is None:
        return
    # Error classification must not replace an operation's result or original exception.
    with suppress(Exception):
        if isinstance(error, BaseException) and _is_cancellation(error):
            return
        if isinstance(error, SystemExit):
            if error.code in (None, 0):
                return
            # Child exit codes are propagated after handoff; spawn/UG errors still arrive as exceptions.
            if operation == COMMAND_OPERATION and runtime.agent_handed_off:
                return
        if operation == COMMAND_OPERATION:
            operation = str(runtime.common.get("command", COMMAND_OPERATION))
        current = _scope.get()
        if isinstance(error, str) and current is not None:
            code = error_code(error)
            if current.get("recorded_error") == code:
                return
            current["recorded_error"] = code
        if isinstance(error, BaseException):
            if already_reported(error):
                return
            # Tag the exception instead of retaining tracebacks (and their request bodies).
            vars(error)["_ug_metric_reported"] = True
            code = getattr(error, "returncode", None)
            if type(code) is int:
                labels["process_exit_code"] = code
        record(
            UG_CLI_ERROR,
            1,
            phase=labels.pop("phase", runtime.phase),
            operation=operation,
            error_code=error_code(error),
            continued_with_fallback=continued_with_fallback,
            **labels,
        )


@contextmanager
def probe(operation: str) -> Iterator[None]:
    """Time a best-effort probe whose caller falls back on failure.

    Records `<operation>_duration_ms` when the probe returns, and a timeout as a
    continued-with-fallback failure. Other errors (such as a missing binary) propagate
    unrecorded, since nothing ran.
    """
    started = time.perf_counter()
    try:
        yield
    except Exception as exc:
        # urllib wraps connect timeouts as URLError(reason=TimeoutError), which is an OSError.
        reason = getattr(exc, "reason", None)
        if isinstance(exc, (subprocess.TimeoutExpired, TimeoutError)):
            cause = exc
        elif isinstance(reason, TimeoutError):
            cause = reason
        else:
            raise
        record(f"{operation}_duration_ms", (time.perf_counter() - started) * 1000)
        failure(operation, cause, continued_with_fallback=True)
        raise
    record(f"{operation}_duration_ms", (time.perf_counter() - started) * 1000)


@contextmanager
def measure(
    name: str,
    *,
    workspace: str | None = None,
    operation: str | None = None,
    continued_with_fallback: bool = False,
    **labels: Any,
) -> Iterator[dict[str, Any]]:
    values: dict[str, Any] = {}
    scope: dict[str, Any] | None = None
    scope_token = None
    started = None
    with suppress(Exception):
        values = _labels(labels)
        if _runtime is not None:
            if workspace:
                workspace = destination(workspace)
            started = time.perf_counter()
            scope = {
                "workspace": workspace,
                "labels": values,
                "fallback": continued_with_fallback,
                "name": name,
                "parent": _scope.get(),
            }
            scope_token = _scope.set(scope)
    try:
        yield values
    except Exception as exc:
        if operation and scope is not None:
            failure(operation, exc, continued_with_fallback=continued_with_fallback)
        raise
    finally:
        with suppress(Exception):
            if scope is not None and started is not None:
                awaited = scope.pop(AWAITED_DURATION_MS, None)
                record(
                    name,
                    awaited
                    if isinstance(awaited, (int, float))
                    else (time.perf_counter() - started) * 1000,
                    workspace=workspace,
                    **values,
                )
        with suppress(Exception):
            if scope_token is not None:
                _scope.reset(scope_token)


def timed(
    name: str,
    *,
    label_args: dict[str, str] | None = None,
    reason_result: bool = False,
    continued_with_fallback: bool = False,
    **labels: Any,
):
    """Time an operation, including its retries; optional returned reasons are final failures."""

    def decorate(fn: Callable):
        signature = inspect.signature(fn)

        @wraps(fn)
        def wrapped(*args, **kwargs):
            if _runtime is None:
                return fn(*args, **kwargs)
            try:
                arguments = signature.bind(*args, **kwargs)
                arguments.apply_defaults()
                params = arguments.arguments
                state = params.get("state") or {}
                workspace = params.get("workspace") or state.get("workspace")
                token = params.get("token")
                if workspace and token:
                    bind(workspace, token)
                values = {
                    **labels,
                    **{label: params[arg] for arg, label in (label_args or {}).items()},
                }
                operation = name.removesuffix("_duration_ms")
            except Exception:
                return fn(*args, **kwargs)
            with measure(
                name,
                workspace=workspace,
                operation=operation,
                continued_with_fallback=continued_with_fallback,
                **values,
            ):
                result = fn(*args, **kwargs)
                with suppress(Exception):
                    if reason_result and isinstance(result, tuple) and isinstance(result[-1], str):
                        failure(
                            operation, result[-1], continued_with_fallback=continued_with_fallback
                        )
                return result

        return wrapped

    return decorate


@_best_effort
def mark_login() -> None:
    if _runtime is not None:
        _runtime.startup_labels["interactive_login"] = True


@_best_effort
def mark_interactive_wait() -> None:
    if _runtime is not None:
        _runtime.startup_labels["interactive_wait"] = True
    current = _scope.get()
    while current is not None:
        if current["name"] in {DEPENDENCY_SETUP_DURATION_MS, AGENT_CONFIGURATION_DURATION_MS}:
            current["labels"]["interactive_wait"] = True
        current = current["parent"]


@_best_effort
def start_agent(
    agent: str, *, preflight_skipped: bool = False, first_time_setup: bool = False
) -> None:
    runtime = _runtime
    if runtime is not None:
        runtime.startup = True
        runtime.phase = "startup"
        set_context(agent=agent)
        runtime.startup_labels.update(
            preflight_skipped=preflight_skipped, first_time_setup=first_time_setup
        )


@_best_effort
def agent_handoff() -> None:
    runtime = _runtime
    if runtime is not None and runtime.startup:
        record(
            UG_STARTUP_DURATION_MS,
            (time.perf_counter() - runtime.started) * 1000,
            **runtime.startup_labels,
        )
        runtime.startup = False
        runtime.agent_handed_off = True
        runtime.phase = "agent_session"
        flush()
        start_periodic()


def flush() -> None:
    if _runtime is not None:
        try:
            _runtime.flush()
        except Exception:
            pass


@_best_effort
def finish() -> None:
    global _runtime
    runtime = _runtime
    _runtime = None
    if runtime is None:
        return
    with suppress(Exception):
        if runtime.startup:
            runtime.record(
                UG_STARTUP_DURATION_MS,
                (time.perf_counter() - runtime.started) * 1000,
                None,
                runtime.startup_labels,
            )
        elif runtime.common.get("command") == "configure":
            runtime.record(
                UG_CONFIGURE_DURATION_MS,
                (time.perf_counter() - runtime.started) * 1000,
                None,
                {
                    key: runtime.startup_labels[key]
                    for key in ("interactive_login", "interactive_wait")
                },
            )
    # Closing the nonblocking pipe lets the already-running helper flush after CLI exit.
    with suppress(Exception):
        runtime.flush()
    with suppress(Exception):
        runtime.close()


def api_operation(url: str) -> str:
    path = urlsplit(url).path.lower()
    for fragment, name in (
        ("resolvecodingagentconfig", CODING_AGENT_CONFIG_RESOLVE_OPERATION),
        ("coding-agent-config", "coding_agent_config_fetch"),
        ("budget", "budget_spend_statuses"),
        ("routes:select", "routes_select"),
        ("endpoint-rates:queryendpointrates", "endpoint_rates_query"),
        ("routes:validate", "routes_validate"),
        ("model-provider-services", "model_provider_services_list"),
        ("model-services", "model_services_list"),
        ("/messages", "messages"),
        ("/responses", "responses"),
        ("/chat/completions", "chat_completions"),
        ("/traces", "otel_traces"),
        ("/metrics", "otel_metrics"),
        ("/logs", "otel_logs"),
        ("/models", MODELS_LIST_OPERATION),
        ("/skills", "skills"),
        ("/mcp", "mcp"),
        ("/scim/", "scim_me"),
        ("/apps", "apps_list"),
    ):
        if fragment in path:
            return name
    return "other"


def start_periodic() -> None:
    if _runtime is not None:
        try:
            _runtime.start_periodic()
        except Exception:
            pass


def destination(workspace: str) -> str:
    from ucode.workspace import split_workspace_key, workspace_headers, workspace_key

    host, selected = split_workspace_key(workspace)
    return workspace_key(host, selected or workspace_headers(host).get("X-Databricks-Workspace-Id"))


def _is_cancellation(error: BaseException | None) -> bool:
    # Click can wrap KeyboardInterrupt in Abort and then SystemExit(1).
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if (
            isinstance(error, KeyboardInterrupt)
            or getattr(error, "exit_code", None) == 130
            or (isinstance(error, SystemExit) and error.code == 130)
        ):
            return True
        error = error.__cause__ or error.__context__
    return False


def already_reported(error: BaseException | None) -> bool:
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if getattr(error, "_ug_metric_reported", False):
            return True
        error = error.__cause__ or error.__context__
    return False


_routing_trigger = ContextVar("ug_routing_trigger", default="first_prompt")


def routing_trigger() -> str:
    return _routing_trigger.get()


@contextmanager
def capture_labels() -> Iterator[dict[str, Any]]:
    """Collect the labels annotated inside the block, leaving publication to the caller."""
    parent = _scope.get()
    values: dict[str, Any] = {}
    token = _scope.set(
        {
            "workspace": parent["workspace"] if parent else None,
            "labels": values,
            "fallback": False,
            "name": None,
            "parent": parent,
        }
    )
    try:
        yield values
    finally:
        _scope.reset(token)


@contextmanager
def subagent_routing() -> Iterator[None]:
    token = _routing_trigger.set("subagent")
    try:
        yield
    finally:
        _routing_trigger.reset(token)


_http_attempt: ContextVar[int | None] = ContextVar("ug_http_attempt", default=None)


@contextmanager
def http_attempt(attempt: int) -> Iterator[None]:
    token = _http_attempt.set(attempt)
    try:
        yield
    finally:
        _http_attempt.reset(token)


_http_failure_reported_by_caller: ContextVar[bool] = ContextVar(
    "ug_http_failure_reported_by_caller", default=False
)


@contextmanager
def http_failure_reported_by_caller() -> Iterator[None]:
    """Leave a failed request's error to the caller, which reports it with ``failure`` once it
    knows whether a fallback recovered. Unlike ``http_attempt``, retries keep their own labels."""
    token = _http_failure_reported_by_caller.set(True)
    try:
        yield
    finally:
        _http_failure_reported_by_caller.reset(token)


@contextmanager
def without_measurement() -> Iterator[None]:
    """Run detached from the enclosing measurement, keeping only its workspace binding.

    For a helper thread whose attempt an outer boundary may have abandoned (a retried
    validation probe), or a fallback request whose status shouldn't relabel the caller's
    measurement: its annotations are dropped, while its own samples still attribute to the
    bound workspace instead of whichever workspace was bound last.
    """
    current = _scope.get()
    detached = (
        {
            "workspace": current["workspace"],
            "labels": {},
            "fallback": False,
            "name": None,
            "parent": None,
        }
        if current
        else None
    )
    token = _scope.set(detached)
    try:
        yield
    finally:
        _scope.reset(token)


def continuing_with_fallback() -> bool:
    """Whether the enclosing measurement continues with a fallback when its requests fail."""
    current = _scope.get() or {}
    return bool(current.get("fallback", False))


def attempt_number(default: int) -> int:
    return _http_attempt.get() or default


def http_result(fn: Callable):
    signature = inspect.signature(fn)

    @wraps(fn)
    def wrapped(*args, **kwargs):
        result = fn(*args, **kwargs)
        with suppress(Exception):
            if (
                _runtime is not None
                and result[-1]
                and _http_attempt.get() is None
                and not _http_failure_reported_by_caller.get()
            ):
                params = signature.bind(*args, **kwargs).arguments
                failure(
                    api_operation(params["url"]),
                    result[-1],
                    continued_with_fallback=continuing_with_fallback(),
                )
        return result

    return wrapped
