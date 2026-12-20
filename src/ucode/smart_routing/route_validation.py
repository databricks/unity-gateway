"""Smart Router model-list check at startup and on `/smart-router on`, shared by both harnesses.

At startup, an unsupported model list or a failed check turns routing off for the session. HTTP 404
is the flag-off answer from the endpoint, so it leaves routing on and records nothing. On
`/smart-router on`, the caller reads the verdict before turning routing on.
"""

from __future__ import annotations

import contextvars
import re
import threading
import time
from collections.abc import Iterable, Mapping
from concurrent.futures import Future
from contextlib import suppress
from pathlib import Path
from threading import Lock
from typing import Any, cast

from ucode import metrics
from ucode.config_io import atomic_write_json
from ucode.constants import (
    ISAAC_LAUNCH_MODE_ENV_VAR,
    ISAAC_OMNI_LAUNCH_MODE,
    MODEL_PROVIDER_SERVICE_HEADER,
    ROUTER_HARNESS_CLAUDE_CODE,
    SMART_ROUTING_ENV_KEYS,
)
from ucode.databricks import _HTTP_TRACE, _http_post_json, workspace_origin
from ucode.smart_routing import routing
from ucode.smart_routing.session_env import SessionFileWrites, validation_result_path
from ucode.workspace import WorkspaceSelectionReason

# The Claude mod shows routing ON after 11 s without a result, so the check must publish sooner.
VALIDATION_TIMEOUT_SECONDS = 10
NOT_FOUND_REASON_PREFIX = "HTTP 404"
HTTP_STATUS_PATTERN = re.compile(r"HTTP (\d{3})\b")
ROUTE_VALIDATION_TIMED_OUT = "route validation timed out"
TIMED_OUT_MARKER = "timed out"
NETWORK_ERROR_PREFIX = "network error:"
CHECK_FAILED_REASON = "Smart Router check failed unexpectedly"
TIMED_OUT_FAILURE_REASON = "Smart Router didn't respond in time"
HTTP_ERROR_FAILURE_REASON = "Smart Router returned an error (HTTP {status})"
UNREACHABLE_FAILURE_REASON = "Smart Router couldn't be reached"
UNEXPECTED_RESPONSE_FAILURE_REASON = "Smart Router returned an unexpected response"
_REQUEST_ID_HEADERS = ("x-request-id", "request-id", "x-databricks-request-id")


def safe_request_id(headers: Iterable[tuple[str | bytes, str | bytes]]) -> str | None:
    values: dict[str, str] = {}
    for key, value in headers:
        try:
            name = key.decode("ascii") if isinstance(key, bytes) else key
            request_id = value.decode("ascii") if isinstance(value, bytes) else value
        except UnicodeDecodeError:
            continue
        if name.lower() in _REQUEST_ID_HEADERS and re.fullmatch(
            r"[A-Za-z0-9._:-]{1,128}", request_id
        ):
            values.setdefault(name.lower(), request_id)
    return next((values[name] for name in _REQUEST_ID_HEADERS if name in values), None)


class _NetworkTimings:
    """Capture only timing and an allowlisted request ID from one validation probe."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.started: dict[str, float] = {}
        self.elapsed: dict[str, float] = {}
        self.transport = "unknown"
        self.sent = False
        self.request_id = "unavailable"
        self.ttfb_source = "unobserved"

    def mark(self, phase: str, starting: bool, *, source: str = "") -> None:
        now = time.monotonic()
        with self.lock:
            if starting:
                self.started[phase] = now
            elif phase in self.started:
                self.elapsed[phase] = self.elapsed.get(phase, 0) + now - self.started.pop(phase)
                if phase == "ttfb" and source:
                    self.ttfb_source = source

    def trace(self, event: str, info: dict[str, Any]) -> None:
        for phase, name in (("connect_dns_tcp", "connect_tcp"), ("tls", "start_tls")):
            if event.endswith(f"{name}.started"):
                self.mark(phase, True)
            elif event.endswith((f"{name}.complete", f"{name}.failed")):
                self.mark(phase, False)
        if event.startswith("transport."):
            with self.lock:
                self.transport = event.removeprefix("transport.")
        if event.endswith("send_request_headers.started"):
            with self.lock:
                self.sent = True
        if event.endswith("receive_response_headers.started"):
            self.mark("ttfb", True)
        if event.endswith("receive_response_headers.complete"):
            self.mark("ttfb", False, source="headers-complete")
        elif event.endswith("receive_response_headers.failed"):
            self.mark("ttfb", False, source="headers-failed")
        headers = info.get("headers", [])
        if event.endswith("receive_response_headers.complete"):
            response = info.get("return_value")
            headers = response[3] if isinstance(response, tuple) and len(response) > 3 else []
        request_id = safe_request_id(headers)
        if request_id:
            with self.lock:
                self.request_id = request_id

    def summary(self) -> str:
        now = time.monotonic()
        with self.lock:
            fields = []
            for phase in ("connect_dns_tcp", "tls", "ttfb"):
                total = self.elapsed.get(phase, 0.0)
                if phase in self.started:
                    fields.append(f"{phase}={round((total + now - self.started[phase]) * 1000)}ms+")
                elif phase in self.elapsed:
                    fields.append(f"{phase}={round(total * 1000)}ms")
                else:
                    fields.append(f"{phase}=not-observed")
            connection = (
                "new"
                if "connect_dns_tcp" in self.started or "connect_dns_tcp" in self.elapsed
                else ("reused" if self.transport == "pooled" and self.sent else "unknown")
            )
            return ", ".join(
                [
                    *fields,
                    f"ttfb_source={self.ttfb_source}",
                    f"transport={self.transport}",
                    f"connection={connection}",
                    f"request_id={self.request_id}",
                ]
            )


def is_route_validation_enabled(source: Mapping[str, str]) -> bool:
    """Omnigent launches skip route validation until Omnigent shows its result."""
    return source.get(ISAAC_LAUNCH_MODE_ENV_VAR) != ISAAC_OMNI_LAUNCH_MODE


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def parse_route_options(
    options: object, *, harness: str | None = None, with_reason: bool = False
) -> list[dict[str, str | None]]:
    return [
        {
            "model": option["model"],
            "harness": _text(option.get("harness")),
            **({"reason": _text(option.get("reason"))} if with_reason else {}),
        }
        for option in (options if isinstance(options, list) else [])
        if isinstance(option, dict)
        and isinstance(option.get("model"), str)
        and (harness is None or option.get("harness") == harness)
    ]


def _is_unsupported(payload: object) -> bool:
    return isinstance(payload, dict) and payload.get("is_supported") is False


def _unsupported_details(
    payload: dict[str, Any], router_name: str, available_harness: str
) -> dict[str, Any]:
    metadata = payload.get("metadata")
    return {
        "router_name": router_name,
        "routing_unsupported_reason": _text(
            metadata.get("routing_unsupported_reason") if isinstance(metadata, dict) else None
        ),
        "eligible_route_options": parse_route_options(payload.get("eligible_route_options")),
        "ineligible_route_options": parse_route_options(
            payload.get("ineligible_route_options"), with_reason=True
        ),
        "available_route_options": parse_route_options(
            payload.get("available_route_options"), harness=available_harness
        ),
    }


def _failure_details(failure: str, router_name: str) -> dict[str, Any]:
    return {
        "router_name": router_name,
        "validation_failed": True,
        "validation_failure_reason": failure,
        "eligible_route_options": [],
        "ineligible_route_options": [],
        "available_route_options": [],
    }


def _failure_reason(payload: object, reason: str | None) -> str | None:
    if reason is None:
        supported = payload.get("is_supported") if isinstance(payload, dict) else None
        return None if isinstance(supported, bool) else UNEXPECTED_RESPONSE_FAILURE_REASON
    if isinstance(reason, WorkspaceSelectionReason):
        return str(reason)
    if status := HTTP_STATUS_PATTERN.match(reason):
        return HTTP_ERROR_FAILURE_REASON.format(status=status.group(1))
    if reason == CHECK_FAILED_REASON:
        return CHECK_FAILED_REASON
    if TIMED_OUT_MARKER in reason:
        return TIMED_OUT_FAILURE_REASON
    if reason.startswith(NETWORK_ERROR_PREFIX):
        return UNREACHABLE_FAILURE_REASON
    return UNEXPECTED_RESPONSE_FAILURE_REASON


def _validate_route_options(
    workspace: str,
    token: str,
    body: dict[str, Any],
    provider: str | None,
    *,
    accept_late: bool = False,
    timeout: float | None = None,
) -> tuple[object, str | None]:
    deadline = VALIDATION_TIMEOUT_SECONDS if timeout is None else timeout
    started = time.monotonic()
    payload, reason = _http_post_json(
        workspace_origin(workspace) + routing.VALIDATION_PATH,
        token,
        body,
        timeout=deadline,
        headers={MODEL_PROVIDER_SERVICE_HEADER: provider} if provider else None,
    )
    # Unaccepted late results cannot overwrite their attempt's deadline.
    if not accept_late and not reason and time.monotonic() - started > deadline:
        return None, ROUTE_VALIDATION_TIMED_OUT
    return payload, reason


def _publish(path: Path, result: dict[str, Any]) -> None:
    with suppress(OSError, RuntimeError):
        atomic_write_json(path, result, create_parent=False)


def _probe(
    workspace: str,
    token: str,
    body: dict[str, Any],
    provider: str | None,
    outcome: dict[str, Any],
    timings: _NetworkTimings,
    *,
    accept_late: bool,
    timeout: float | None = None,
) -> None:
    def trace(event: str, info: dict[str, Any]) -> None:
        # Diagnostic failures must not turn a successful validation into a failure.
        with suppress(Exception):
            timings.trace(event, info)

    trace_token = _HTTP_TRACE.set(trace)
    try:
        outcome["response"] = _validate_route_options(
            workspace, token, body, provider, accept_late=accept_late, timeout=timeout
        )
    except Exception:
        outcome["response"] = (None, CHECK_FAILED_REASON)
    finally:
        _HTTP_TRACE.reset(trace_token)


def _isolated_probe(
    workspace: str,
    token: str,
    body: dict[str, Any],
    provider: str | None,
    outcome: dict[str, Any],
    timings: _NetworkTimings,
    *,
    accept_late: bool,
    timeout: float | None = None,
) -> None:
    # Detached from the measurement so late annotations cannot label a moved-on attempt.
    with metrics.without_measurement():
        _probe(
            workspace,
            token,
            body,
            provider,
            outcome,
            timings,
            accept_late=accept_late,
            timeout=timeout,
        )


def _check_route_options_once(
    workspace: str,
    token: str,
    body: dict[str, Any],
    provider: str | None,
    *,
    retried: bool = False,
    outcome: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> tuple[object, str | None, str | None]:
    outcome = {} if outcome is None else outcome
    timings = _NetworkTimings()
    # A retried attempt runs an isolated probe that accepts late results within its
    # larger retry budget; a single attempt's late result cannot overwrite its deadline.
    probe = threading.Thread(
        target=contextvars.copy_context().run,
        args=(
            _isolated_probe if retried else _probe,
            workspace,
            token,
            body,
            provider,
            outcome,
            timings,
        ),
        kwargs={"accept_late": retried, "timeout": timeout},
        daemon=True,
    )
    probe.start()
    probe.join(VALIDATION_TIMEOUT_SECONDS if timeout is None else timeout)
    payload, reason = outcome.get("response", (None, ROUTE_VALIDATION_TIMED_OUT))
    diagnostics = (
        timings.summary() if _failure_reason(payload, reason) == TIMED_OUT_FAILURE_REASON else None
    )
    return payload, diagnostics, reason


@metrics.timed(
    metrics.ROUTE_VALIDATION_DURATION_MS, reason_result=True, continued_with_fallback=True
)
def _check_route_options(
    workspace: str,
    token: str,
    body: dict[str, Any],
    provider: str | None,
    *,
    retry_on_timeout: bool = False,
    timeout: float | None = None,
) -> tuple[object, str | None, str | None]:
    if not retry_on_timeout:
        return _check_route_options_once(workspace, token, body, provider, timeout=timeout)
    return _check_route_options_with_retry(workspace, token, body, provider, timeout)


def _late_first_verdict(first: dict[str, Any]) -> tuple[object, str | None] | None:
    """A late attempt-1 answer beats a double timeout only if it is a real verdict or a
    definitive HTTP answer; an inconclusive transport failure is skipped."""
    late = first.get("response")
    if not isinstance(late, tuple):
        return None
    if _failure_reason(late[0], late[1]) is None:
        return late[0], None
    if isinstance(late[1], str) and HTTP_STATUS_PATTERN.match(late[1]):
        return late[0], late[1]
    return None


def _check_route_options_with_retry(
    workspace: str,
    token: str,
    body: dict[str, Any],
    provider: str | None,
    timeout: float | None = None,
) -> tuple[object, str | None, str | None]:
    """One bounded retry of a timed-out attempt inside the caller's single measurement.

    Attempts are `http_attempt`-silent; a final transport failure reports at `routes_validate`,
    deadline and check failures as `route_validation`."""
    operation = metrics.api_operation(routing.VALIDATION_PATH)
    first: dict[str, Any] = {}
    with metrics.http_attempt(1):
        payload, diagnostics, reason = _check_route_options_once(
            workspace, token, body, provider, retried=True, outcome=first, timeout=timeout
        )
    if _failure_reason(payload, reason) == TIMED_OUT_FAILURE_REASON:
        metrics.record(metrics.HTTP_RETRY_COUNT, 1, api_operation=operation, http_method="POST")
        with metrics.http_attempt(2):
            payload, diagnostics, reason = _check_route_options_once(
                workspace, token, body, provider, retried=True, timeout=timeout
            )
    if _failure_reason(payload, reason) == TIMED_OUT_FAILURE_REASON:
        if (late := _late_first_verdict(first)) is not None:
            payload, reason = late
            diagnostics = None
    if reason and reason not in (ROUTE_VALIDATION_TIMED_OUT, CHECK_FAILED_REASON):
        metrics.failure(operation, reason, continued_with_fallback=True)
    # The probes are measurement-isolated, so the final attempt's status labels this
    # operation, from the final reason — mirroring _http_send_json's own labeling.
    if status := HTTP_STATUS_PATTERN.match(reason or ""):
        metrics.annotate(http_status_code=int(status.group(1)))
    elif reason is None:
        metrics.annotate(http_status_code=200)
    return payload, diagnostics, reason


def _request_body(route_options: list[tuple[str, str]], router_name: str) -> dict[str, Any]:
    return {
        "route_options": [{"model": model, "harness": harness} for model, harness in route_options],
        "route_selector": {"router_name": router_name},
    }


def _verdict(
    payload: object,
    reason: str | None,
    router_name: str,
    started: float,
    available_harness: str,
    *,
    diagnostics: str | None = None,
) -> dict[str, Any]:
    if reason and reason.startswith(NOT_FOUND_REASON_PREFIX):
        return {"routing_disabled": False}
    failure = _failure_reason(payload, reason)
    if failure is None and not _is_unsupported(payload):
        return {"routing_disabled": False}
    details = (
        _failure_details(failure, router_name)
        if failure is not None
        else _unsupported_details(cast(dict, payload), router_name, available_harness)
    )
    result = {
        "routing_disabled": True,
        **details,
        "validation_ms": round((time.monotonic() - started) * 1000),
    }
    if failure == TIMED_OUT_FAILURE_REASON and diagnostics:
        result["validation_diagnostics"] = diagnostics
    return result


def check_failed(router_name: str, started: float) -> dict[str, Any]:
    """Return the verdict for a check that could not run."""
    return {
        "routing_disabled": True,
        **_failure_details(CHECK_FAILED_REASON, router_name),
        "validation_ms": round((time.monotonic() - started) * 1000),
    }


def inspect_route_options(
    workspace: str,
    token: str,
    route_options: list[tuple[str, str]],
    *,
    router_name: str,
    provider: str | None = None,
) -> tuple[object, str | None]:
    """Return the full gateway payload for diagnostics, including supported recipe lists.

    Launch verdicts intentionally retain their existing compact shape; diagnostic callers need
    the original eligibility metadata even when the router accepts the offered options.
    """
    payload, _diagnostics, reason = _check_route_options_once(
        workspace, token, _request_body(route_options, router_name), provider
    )
    return payload, reason


def validate(
    workspace: str,
    token: str,
    route_options: list[tuple[str, str]],
    *,
    router_name: str,
    provider: str | None = None,
    available_harness: str = ROUTER_HARNESS_CLAUDE_CODE,
    retry_on_timeout: bool = False,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Return the verdict; an unsupported list or a failed check disables routing.

    ``retry_on_timeout`` adds one bounded retry of a timed-out attempt, for callers
    whose budget covers a second deadline (Cowork's SessionStart hook)."""
    started = time.monotonic()
    try:
        payload, diagnostics, reason = _check_route_options(
            workspace,
            token,
            _request_body(route_options, router_name),
            provider,
            retry_on_timeout=retry_on_timeout,
            timeout=timeout,
        )
    except Exception:
        payload, diagnostics, reason = None, None, CHECK_FAILED_REASON
    return _verdict(
        payload, reason, router_name, started, available_harness, diagnostics=diagnostics
    )


def start(
    workspace: str,
    token: str,
    route_options: list[tuple[str, str]],
    *,
    router_name: str,
    session_controls: Path,
    file_writes: SessionFileWrites | None = None,
    provider: str | None = None,
    available_harness: str = ROUTER_HARNESS_CLAUDE_CODE,
) -> Future[dict[str, Any]]:
    """Run the check in the background; the future resolves with the published verdict."""
    writer = file_writes or SessionFileWrites()
    body = _request_body(route_options, router_name)
    verdict: Future[dict[str, Any]] = Future()

    def check() -> None:
        started = time.monotonic()
        try:
            payload, diagnostics, reason = _check_route_options(workspace, token, body, provider)
            result = _verdict(
                payload, reason, router_name, started, available_harness, diagnostics=diagnostics
            )
        except Exception:
            result = check_failed(router_name, started)
        with writer.publish() as active:
            if active:
                if result["routing_disabled"]:
                    try:
                        atomic_write_json(
                            session_controls,
                            dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"),
                            create_parent=False,
                        )
                    except (OSError, RuntimeError):
                        result = {"routing_disabled": False}
                _publish(validation_result_path(session_controls), result)
        verdict.set_result(result)

    try:
        threading.Thread(target=check, daemon=True).start()
    except RuntimeError:
        verdict.set_result(check_failed(router_name, time.monotonic()))
    return verdict
