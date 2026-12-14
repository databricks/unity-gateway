"""The seat relay for the GitHub Copilot desktop app's own GitHub Copilot models.

From Copilot runtime 1.0.119 the app refuses the plugin's redirect of its Copilot API calls. The
runtime instead sends its built-in inference (chat completions, responses and Anthropic messages)
to the admin-managed ``copilotInferenceUrl``, which ug points at this relay:
``http://127.0.0.1:<login service port>/<path secret>``. The relay is ug's Copilot seat relay
(:mod:`ucode.copilot_relay`), served by ug's login service (:mod:`ucode.login_service`), so it is
up before the app's first turn: the runtime doesn't fall back to GitHub when nothing answers.

The managed settings file is machine-wide and readable by every local user, so the path secret
keeps out only browsers and blind callers. The relay serves only connections from processes of the
user who runs it; another local user's Copilot gets a 400 that says so, never this user's
Databricks token.
"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx

from ucode import config_io, copilot_relay, login_service
from ucode.config_io import atomic_write_json
from ucode.constants import LOOPBACK_HOST

LISTENER = "copilot-app-relay"
_ENTRYPOINT = "ucode.copilot_app_relay:route"
_MODELS_CALL = ("GET", "/v1/models")
# The saved state a relay's token and headers come from.
STATE_KEYS = ("workspace_id", "use_pat", "custom_oauth", "copilot_http_headers")
_OTHER_USER_MESSAGE = (
    "This machine's GitHub Copilot inference goes through another user's Unity Gateway relay, "
    "which serves only that user. Ask your administrator to remove copilotInferenceUrl from "
    "GitHub Copilot's managed settings, or use this machine with that user's account."
)


def status_path() -> Path:
    return config_io.APP_DIR / "copilot-app-relay-status.json"


@dataclass(frozen=True)
class RelayConfig:
    workspace: str
    profile: str | None
    provider_service: str
    secret: str
    # What the relay authenticates with, saved at configure: the relay serves the app's setup even
    # after ug is configured for another workspace.
    state: dict[str, Any] = field(default_factory=dict)

    @property
    def prefix(self) -> str:
        return f"/{self.secret}/"

    def listener(self) -> login_service.Listener:
        workspace_id = self.state.get("workspace_id")
        return login_service.Listener(
            LISTENER,
            self.prefix,
            _ENTRYPOINT,
            asdict(self),
            host=self.workspace,
            workspace_id=workspace_id if isinstance(workspace_id, str) else None,
        )


def new_config(
    workspace: str,
    profile: str | None,
    provider_service: str,
    previous: RelayConfig | None = None,
    state: dict[str, Any] | None = None,
) -> RelayConfig:
    """A config for these settings, keeping ``previous``'s path secret."""
    return RelayConfig(
        workspace=workspace,
        profile=profile,
        provider_service=provider_service,
        secret=previous.secret if previous else secrets.token_urlsafe(24),
        state={name: value for name, value in (state or {}).items() if name in STATE_KEYS},
    )


def _config(args: object) -> RelayConfig | None:
    try:
        return RelayConfig(**args) if isinstance(args, dict) else None
    except TypeError:
        return None


def load_config() -> RelayConfig | None:
    """The relay registered with ug's login service, if any."""
    entry = login_service.listener(LISTENER)
    return _config(entry.args) if entry is not None else None


def inference_url(config: RelayConfig) -> str:
    """``copilotInferenceUrl`` for ``config``: below its path secret on the login service's port."""
    return login_service.url(f"/{config.secret}")


def read_status(path: Path | None = None) -> dict[str, Any]:
    path = path or status_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _write_status(path: Path, **fields: object) -> None:
    try:
        atomic_write_json(path, {**read_status(path), **fields})
    except (OSError, RuntimeError):
        pass


class _AppRelayHandler(copilot_relay._CopilotRelayHandler):
    # Set by the server factory.
    status_path: Path
    caller_allowed: Callable[[int, int], bool]
    _caller_ok: bool | None = None

    def _handle(self) -> None:
        if self._caller_ok is None:
            port = cast("tuple[str, int]", self.server.server_address)[1]
            self._caller_ok = self.caller_allowed(self.client_address[1], port)
        if not self._caller_ok:
            self._reject(400, _OTHER_USER_MESSAGE)
            return
        if (self.command, self._local_call()) == _MODELS_CALL:
            # The runtime lists GitHub's own models; the relay adds none.
            self._send_json(200, {"object": "list", "data": []})
            return
        super()._handle()

    def _local_call(self) -> str | None:
        raw_path = self.path.partition("?")[0]
        port = cast("tuple[str, int]", self.server.server_address)[1]
        if (
            not copilot_relay._is_normalized(raw_path)
            or self.headers.get_all("Host") != [f"{LOOPBACK_HOST}:{port}"]
            or self.headers.get("Origin") is not None
        ):
            return None
        return self._relay_path(raw_path)

    def _send_json(self, status: int, payload: object) -> None:
        self._drain()
        body = json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def _forward(self) -> None:
        if self._gateway_call and not self.cache.token:
            try:
                self.cache.refresh()
            except RuntimeError as exc:
                self._drain()
                if self._on_refresh_failure(exc):
                    return
        super()._forward()

    def _relay_response(self, resp: httpx.Response, **kwargs: Any) -> None:
        if self._gateway_call:
            path = self.path.split("?", 1)[0]
            _write_status(
                self.status_path,
                last_turn={"time": _now(), "path": path, "status": resp.status_code},
            )
        return super()._relay_response(resp, **kwargs)

    def _on_refresh_failure(self, exc: RuntimeError) -> bool:
        _write_status(
            self.status_path, last_turn={"time": _now(), "path": None, "status": "sign_in_failed"}
        )
        return super()._on_refresh_failure(exc)


def start(
    config: RelayConfig,
    token_provider: Callable[[bool], str],
    port: int,
    *,
    headers: dict[str, str],
    request_headers_adder: Callable[[Any, bytes | None], dict[str, str]] | None,
    caller_allowed: Callable[[int, int], bool],
    status_file: Path | None = None,
    copilot_host: Callable[[str], str | None] | None = None,
    bind: bool = False,
) -> Any:
    """The relay's request server for ``port``; with ``bind`` it listens there itself (raising
    OSError when the port is taken), otherwise ug's login service passes it the connections."""
    handler = type(
        "BoundAppRelayHandler",
        (_AppRelayHandler,),
        {
            "status_path": status_file or status_path(),
            "caller_allowed": staticmethod(caller_allowed),
        },
    )
    server, cache, client = copilot_relay.start_copilot_relay_proxy(
        config.workspace,
        token_provider,
        session_secret=config.secret,
        provider_service=config.provider_service,
        sign_in_hint=(
            f"Run `databricks auth login --host {config.workspace}` or `ug configure --agents "
            "copilot`, then try again."
        ),
        added_headers=headers,
        request_headers_adder=request_headers_adder,
        copilot_host=copilot_host,
        port=port,
        handler_type=handler,
        bind=bind,
    )
    _write_status(status_file or status_path(), pid=os.getpid(), started=_now())
    return server, cache, client


def _first_token_may_fail(provider: Callable[[bool], str]) -> Callable[[bool], str]:
    # The relay starts at login, maybe before the Databricks login is usable; the first turn then
    # gets the sign-in hint instead of a relay that isn't there.
    started = False

    def tokens(force: bool) -> str:
        nonlocal started
        if started:
            return provider(force)
        started = True
        try:
            return provider(force)
        except RuntimeError:
            return ""

    return tokens


def route(args: dict[str, Any], port: int) -> Any:
    """The login service's entry point for the relay."""
    from ucode.agents.copilot import (
        _token_provider,
        managed_http_headers,
        proxy_headers,
        seat_runtime_headers,
    )
    from ucode.managed_config import load_managed_state
    from ucode.managed_resolve import resolve_state
    from ucode.os_compatibility.loopback_peer_cross_os import same_user
    from ucode.workspace import pin, state_workspace_key

    config = _config(args)
    if config is None:
        raise RuntimeError("the GitHub Copilot app relay's settings are unreadable")
    state: dict[str, Any] = {
        "workspace": config.workspace,
        "profile": config.profile,
        **config.state,
    }
    workspace_id = state.get("workspace_id")
    if isinstance(workspace_id, str) and workspace_id:
        pin(config.workspace, workspace_id)
    if managed := load_managed_state(state_workspace_key(state)):
        state = resolve_state(managed, state, "copilot")
    server, _cache, _client = start(
        config,
        _first_token_may_fail(login_service.listener_token(state, _token_provider(state))),
        port,
        headers=proxy_headers(state, user_agent=False),
        request_headers_adder=seat_runtime_headers(managed_http_headers(state)),
        caller_allowed=same_user,
    )
    return server
