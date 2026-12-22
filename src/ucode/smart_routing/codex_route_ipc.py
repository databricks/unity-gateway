"""Per-launch route selection for fixed Codex hooks using external auth."""

from __future__ import annotations

import atexit
import hmac
import json
import os
import re
import secrets
import signal
import socket
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ucode.smart_routing.routing import RoutingDecision

ROUTE_IPC_ENV = "UG_CODEX_ROUTE_DECISION_IPC"
_PROTOCOL = 1
_MAX_REQUEST_BYTES = 192 * 1024
_MAX_RESPONSE_BYTES = 96 * 1024
_MAX_TASK_BYTES = 64 * 1024
_MAX_CONTEXT_BYTES = 64 * 1024
_MAX_SESSION_ID_CHARS = 256
_MAX_MODELS = 1000
_PROMPT_TIMEOUT_S = 25.0
_HTTP_REASON = re.compile(r"^router returned HTTP ([1-5]\d\d)(?::|$)")


def _safe_route_reason(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return "routing failed"
    if match := _HTTP_REASON.match(value):
        return f"router returned HTTP {match[1]}"
    if value.startswith("router request failed:"):
        return "router request failed"
    if value.startswith("router selected a model it was not offered:"):
        return "router selected a model it was not offered"
    if value in {
        "router returned no model selection",
        "router request timed out",
        "routing failed",
    }:
        return value
    return "routing failed"


def is_supported() -> bool:
    if os.name == "nt" or not hasattr(socket, "AF_UNIX"):
        return False
    identity = (os.getuid(), os.geteuid(), os.getgid(), os.getegid())
    return identity[0] != 0 and identity[0] == identity[1] and identity[2] == identity[3]


def _clean_identity(value: object) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_SESSION_ID_CHARS
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError("invalid Codex request identity")
    return value


def _json_bytes(value: object, maximum: int) -> bytes:
    encoded = json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(encoded) > maximum:
        raise ValueError("Codex route message is too large")
    return encoded


def _decision_data(decision: RoutingDecision | None) -> dict[str, Any] | None:
    if decision is None:
        return None
    return asdict(decision)


def _decision_from_data(value: object, *, allowed_models: list[str]) -> RoutingDecision | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {
        "model",
        "rationale",
        "route_options",
        "router_name",
        "raw_rationale",
        "explanation",
        "reasoning_effort",
        "canonical_model",
    }:
        raise ValueError("invalid Codex route decision")
    model = value["model"]
    rationale = value["rationale"]
    router_name = value["router_name"]
    raw_rationale = value["raw_rationale"]
    explanation = value["explanation"]
    reasoning_effort = value["reasoning_effort"]
    canonical_model = value["canonical_model"]
    if (
        not isinstance(model, str)
        or model not in allowed_models
        or not isinstance(rationale, str)
        or len(rationale) > 16_384
        or not isinstance(router_name, str)
        or len(router_name) > 256
        or (
            raw_rationale is not None
            and (not isinstance(raw_rationale, str) or len(raw_rationale) > 16_384)
        )
        or (explanation is not None and not isinstance(explanation, dict))
        or (reasoning_effort is not None and not isinstance(reasoning_effort, str))
        or (canonical_model is not None and not isinstance(canonical_model, str))
    ):
        raise ValueError("invalid Codex route decision")
    options = value["route_options"]
    if not isinstance(options, list) or len(options) > _MAX_MODELS:
        raise ValueError("invalid Codex route options")
    normalized_options = []
    for option in options:
        if (
            not isinstance(option, list)
            or len(option) != 2
            or not isinstance(option[0], str)
            or option[0] not in allowed_models
            or (option[1] is not None and not isinstance(option[1], str))
        ):
            raise ValueError("invalid Codex route options")
        normalized_options.append((option[0], option[1]))
    return RoutingDecision(
        model=model,
        rationale=rationale,
        route_options=tuple(normalized_options),
        router_name=router_name,
        raw_rationale=raw_rationale,
        explanation=explanation,
        reasoning_effort=reasoning_effort,
        canonical_model=canonical_model,
    )


def _validate_request(
    value: object, *, capability: str, launch_models: list[str]
) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {
        "protocol",
        "capability",
        "purpose",
        "task",
        "models",
        "session_id",
        "agent_id",
        "attachment_context",
    }:
        raise ValueError("invalid Codex route request")
    if (
        value["protocol"] != _PROTOCOL
        or not isinstance(value["capability"], str)
        or not hmac.compare_digest(value["capability"], capability)
        or value["purpose"] not in {"prompt", "subagent"}
    ):
        raise ValueError("invalid Codex route request")
    task = value["task"]
    models = value["models"]
    attachment_context = value["attachment_context"]
    if (
        not isinstance(task, str)
        or not task.strip()
        or len(task.encode("utf-8")) > _MAX_TASK_BYTES
        or not isinstance(models, list)
        or not models
        or len(models) > _MAX_MODELS
        or any(not isinstance(model, str) or model not in launch_models for model in models)
        or len(models) != len(set(models))
        or (attachment_context is not None and not isinstance(attachment_context, dict))
    ):
        raise ValueError("invalid Codex route request")
    _json_bytes(attachment_context, _MAX_CONTEXT_BYTES)
    session_id = _clean_identity(value["session_id"])
    agent_id = _clean_identity(value["agent_id"])
    return {
        "purpose": value["purpose"],
        "task": task,
        "models": models,
        "session_id": session_id,
        "agent_id": agent_id,
        "attachment_context": attachment_context,
    }


class CodexRouteDecisionServer:
    """Serve fixed-session route selections while the unprivileged UG launch lives."""

    def __init__(self, launch: dict[str, Any]):
        from ucode.smart_routing.codex_admin import _validate_launch

        launch = _validate_launch(launch)
        self.host = launch["host"]
        self.profile = launch["profile"]
        self.use_pat = launch["use_pat"]
        self.provider = launch["provider"]
        self.models = list(launch["models"])
        self.prompt_route_launch = launch["prompt_route_launch"]
        self.directory = Path(tempfile.gettempdir()) / f"ug-codex-route-{secrets.token_hex(12)}"
        self.socket_path = self.directory / "route.sock"
        self.capability = secrets.token_urlsafe(32)
        self.listener: socket.socket | None = None
        self.thread: threading.Thread | None = None
        self.stopping = threading.Event()
        self.ready = threading.Event()
        self.handlers: set[threading.Thread] = set()
        self.handlers_lock = threading.Lock()
        self.handler_slots = threading.BoundedSemaphore(4)
        self.previous_sigterm_handler = None
        self.sigterm_handler = None
        self.atexit_registered = False

    @property
    def configuration(self) -> dict[str, str]:
        return {"socket": str(self.socket_path), "capability": self.capability}

    @property
    def environment_value(self) -> str:
        return json.dumps(self.configuration, separators=(",", ":"))

    def start(self) -> CodexRouteDecisionServer:
        if self.thread is not None:
            return self
        if not is_supported():
            raise RuntimeError("Private Codex route selection is unavailable on this platform")
        try:
            self._install_sigterm_cleanup()
            atexit.register(self.stop)
            self.atexit_registered = True
            if len(os.fsencode(self.socket_path)) > 100:
                raise RuntimeError("Private Codex route socket path is too long")
            self.directory.mkdir(mode=0o700)
            os.chmod(self.directory, 0o700)
            self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.listener.bind(str(self.socket_path))
            os.chmod(self.socket_path, 0o600)
            self.listener.listen(8)
            self.listener.settimeout(0.2)
            self.thread = threading.Thread(target=self._serve, daemon=True)
            self.thread.start()
            if not self.ready.wait(timeout=2):
                raise RuntimeError("Private Codex route selection did not start")
        except BaseException:
            self.stop()
            raise
        return self

    def __enter__(self) -> CodexRouteDecisionServer:
        return self.start()

    def __exit__(self, *_exc_info: object) -> None:
        self.stop()

    def stop(self) -> None:
        restore_sigterm = (
            self.sigterm_handler is not None
            and threading.current_thread() is threading.main_thread()
            and signal.getsignal(signal.SIGTERM) is self.sigterm_handler
        )
        if restore_sigterm:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        self.stopping.set()
        try:
            if self.listener is not None:
                self.listener.close()
                self.listener = None
            if self.thread is not None:
                self.thread.join(timeout=27)
                self.thread = None
            with self.handlers_lock:
                handlers = tuple(self.handlers)
            handler_deadline = time.monotonic() + 27
            for handler in handlers:
                handler.join(timeout=max(0, handler_deadline - time.monotonic()))
            self.socket_path.unlink(missing_ok=True)
            if self.directory.exists():
                self.directory.rmdir()
        finally:
            if self.atexit_registered:
                atexit.unregister(self.stop)
                self.atexit_registered = False
            if restore_sigterm:
                signal.signal(signal.SIGTERM, self.previous_sigterm_handler)
                self.sigterm_handler = None
                self.previous_sigterm_handler = None

    def _install_sigterm_cleanup(self) -> None:
        self.previous_sigterm_handler = signal.getsignal(signal.SIGTERM)

        def stop_on_sigterm(signum, _frame):
            self.stop()
            raise SystemExit(128 + signum)

        self.sigterm_handler = stop_on_sigterm
        signal.signal(signal.SIGTERM, stop_on_sigterm)

    def _serve(self) -> None:
        listener = self.listener
        if listener is None:
            return
        self.ready.set()
        while not self.stopping.is_set():
            try:
                connection, _address = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            if not self.handler_slots.acquire(blocking=False):
                connection.close()
                continue
            handler = threading.Thread(
                target=self._serve_connection, args=(connection,), daemon=True
            )
            with self.handlers_lock:
                self.handlers.add(handler)
            handler.start()

    def _serve_connection(self, connection: socket.socket) -> None:
        try:
            with connection:
                connection.settimeout(1)
                try:
                    request = self._read_request(connection)
                    response = self._handle(request)
                except Exception:  # noqa: BLE001 - the hook fails open to the native model
                    response = {"protocol": _PROTOCOL, "decision": None, "reason": "routing failed"}
                try:
                    connection.sendall(_json_bytes(response, _MAX_RESPONSE_BYTES) + b"\n")
                except (OSError, ValueError):
                    return
        finally:
            self.handler_slots.release()
            with self.handlers_lock:
                self.handlers.discard(threading.current_thread())

    def _read_request(self, connection: socket.socket) -> object:
        request = bytearray()
        while len(request) <= _MAX_REQUEST_BYTES:
            chunk = connection.recv(min(4096, _MAX_REQUEST_BYTES + 1 - len(request)))
            if not chunk:
                break
            request.extend(chunk)
            if b"\n" in chunk:
                break
        if len(request) > _MAX_REQUEST_BYTES or not request.endswith(b"\n"):
            raise ValueError("invalid Codex route frame")
        return json.loads(request)

    def _handle(self, raw_request: object) -> dict[str, Any]:
        request = _validate_request(
            raw_request, capability=self.capability, launch_models=self.models
        )
        if request["purpose"] == "prompt" and not self.prompt_route_launch:
            return {"protocol": _PROTOCOL, "decision": None, "reason": None}
        decision, reason = self._select(request)
        return {
            "protocol": _PROTOCOL,
            "decision": _decision_data(decision),
            "reason": _safe_route_reason(reason),
        }

    def _select(self, request: dict[str, Any]) -> tuple[RoutingDecision | None, str | None]:
        from ucode.codex_config import provider_http_headers
        from ucode.constants import AGENT_CODEX
        from ucode.smart_routing import (
            codex_routing,
            orchestrator,
            prompt_route,
            routing,
            session_env,
            v2,
        )
        from ucode.workspace import pin, split_workspace_key

        environment = session_env.effective_environment(agent=AGENT_CODEX, strict=True)
        if request["purpose"] == "subagent":
            if not v2.smart_routing_enabled(environment, default=False, agent=AGENT_CODEX):
                return None, None
        elif not orchestrator.prompt_route_active(
            AGENT_CODEX,
            environment=environment,
            revision=session_env.session_revision(environment),
        ):
            return None, None

        started = time.monotonic()
        timeout = (
            routing.SPAWN_ROUTE_BUDGET_S if request["purpose"] == "subagent" else _PROMPT_TIMEOUT_S
        )
        deadline = started + timeout
        host, workspace_id = split_workspace_key(self.host)
        if workspace_id:
            pin(host, workspace_id)
        token = prompt_route.router_hook_token(
            self.host,
            self.profile,
            self.use_pat,
            prompt_route.refresh_deadline(deadline),
            allow_short_refresh=True,
        )
        remaining = deadline - time.monotonic()
        if not token or remaining <= 0:
            return None, "routing failed"
        policy_version = routing.configured_policy_version()
        latest_user_instruction = None
        if policy_version:
            if request["purpose"] == "prompt":
                latest_user_instruction = request["task"]
            else:
                try:
                    latest_user_instruction = session_env.read_latest_user_instruction(
                        session_env.session_env_path()
                    )
                except (OSError, RuntimeError):
                    latest_user_instruction = None
        attribution_headers = None
        if request["purpose"] == "subagent":
            attribution_headers = routing.attribution_headers(
                "codex",
                session_id=request["session_id"],
                agent_id=request["agent_id"] or request["session_id"],
                harness_headers=provider_http_headers(),
            )
        return codex_routing.request_routing_decision(
            self.host,
            token,
            request["task"],
            request["models"],
            timeout=min(prompt_route.ROUTE_SELECTION_TIMEOUT_S, remaining),
            attribution_headers=attribution_headers,
            provider=self.provider,
            policy_version=policy_version,
            latest_user_instruction=latest_user_instruction,
            attachment_context=request["attachment_context"],
        )


def request_route_decision(
    configuration: object,
    *,
    purpose: str,
    task: str,
    models: list[str],
    session_id: str | None = None,
    agent_id: str | None = None,
    attachment_context: dict[str, Any] | None = None,
) -> tuple[RoutingDecision | None, str | None]:
    if (
        not is_supported()
        or not isinstance(configuration, dict)
        or set(configuration) != {"socket", "capability"}
        or not isinstance(configuration["socket"], str)
        or not Path(configuration["socket"]).is_absolute()
        or len(configuration["socket"]) > 100
        or not isinstance(configuration["capability"], str)
        or len(configuration["capability"]) != 43
    ):
        return None, "private route selection is unavailable"
    if purpose not in {"prompt", "subagent"}:
        return None, "unsupported route selection"
    try:
        request = {
            "protocol": _PROTOCOL,
            "capability": configuration["capability"],
            "purpose": purpose,
            "task": task,
            "models": models,
            "session_id": session_id,
            "agent_id": agent_id,
            "attachment_context": attachment_context,
        }
        encoded = _json_bytes(request, _MAX_REQUEST_BYTES) + b"\n"
    except (TypeError, ValueError, UnicodeError):
        return None, "invalid route request"
    timeout = routing_timeout(purpose)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(configuration["socket"])
            client.sendall(encoded)
            client.shutdown(socket.SHUT_WR)
            response = bytearray()
            while len(response) <= _MAX_RESPONSE_BYTES:
                chunk = client.recv(min(4096, _MAX_RESPONSE_BYTES + 1 - len(response)))
                if not chunk:
                    break
                response.extend(chunk)
        if len(response) > _MAX_RESPONSE_BYTES:
            return None, "invalid route response"
        payload = json.loads(response)
        if not isinstance(payload, dict) or set(payload) != {"protocol", "decision", "reason"}:
            return None, "invalid route response"
        if payload["protocol"] != _PROTOCOL:
            return None, "invalid route response"
        return (
            _decision_from_data(payload["decision"], allowed_models=models),
            _safe_route_reason(payload["reason"]),
        )
    except (OSError, ValueError, UnicodeError, TimeoutError):
        return None, "routing failed"


def routing_timeout(purpose: str) -> float:
    if purpose == "subagent":
        from ucode.smart_routing import routing

        return routing.SPAWN_ROUTE_BUDGET_S
    return _PROMPT_TIMEOUT_S + 2.0


def decision_provider_from_environment(
    purpose: str,
) -> Callable[..., tuple[RoutingDecision | None, str | None]] | None:
    if not is_supported() or purpose not in {"prompt", "subagent"}:
        return None
    raw = os.environ.get(ROUTE_IPC_ENV)
    if not raw or len(raw) > 4096:
        return None
    try:
        configuration = json.loads(raw)
    except ValueError:
        return None
    if (
        not isinstance(configuration, dict)
        or set(configuration) != {"socket", "capability"}
        or not isinstance(configuration["socket"], str)
        or not Path(configuration["socket"]).is_absolute()
        or len(configuration["socket"]) > 100
        or not isinstance(configuration["capability"], str)
        or len(configuration["capability"]) != 43
    ):
        return None

    def provide(
        task: str,
        models: list[str],
        *,
        session_id: str | None = None,
        agent_id: str | None = None,
        attachment_context: dict[str, Any] | None = None,
    ) -> tuple[RoutingDecision | None, str | None]:
        return request_route_decision(
            configuration,
            purpose=purpose,
            task=task,
            models=models,
            session_id=session_id,
            agent_id=agent_id,
            attachment_context=attachment_context,
        )

    return provide


@contextmanager
def managed_route_ipc_environment(server: CodexRouteDecisionServer | None):
    previous = os.environ.pop(ROUTE_IPC_ENV, None)
    if server is not None:
        os.environ[ROUTE_IPC_ENV] = server.environment_value
    try:
        yield
    finally:
        try:
            if server is not None:
                server.stop()
        finally:
            if previous is None:
                os.environ.pop(ROUTE_IPC_ENV, None)
            else:
                os.environ[ROUTE_IPC_ENV] = previous
