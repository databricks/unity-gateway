"""ug's GitHub Copilot seat relay, shared by every GitHub Copilot client on this machine.

ug's Copilot seat relay (:mod:`ucode.copilot_relay`) runs as one listener of ug's background service
(:mod:`ucode.background_service`) at ``http://127.0.0.1:<background service port>/copilot-seat-relay``:
- Copilot CLI (`ug copilot`) and VS Code's seat-relay runtime get it as ``COPILOT_API_URL`` and send
  it every Copilot API call: the model catalog, Copilot Fusion's model choice, inference, GitHub
  MCP and their OTLP traces.
- The GitHub Copilot app sends it its built-in inference through GitHub Copilot's managed
  ``copilotInferenceUrl`` (:mod:`ucode.agents.desktop.copilot_inference_url`), which every Copilot
  client on the machine also reads for inference.

The background service starts it at login, so it is up before the first turn: Copilot doesn't fall back
to GitHub when nothing answers. The background service serves only connections addressed to it, from no
browser origin, by processes of the user who runs it; another local user's Copilot gets a 400
that says so, never this user's Databricks token. GitHub MCP arrives below ``/github-mcp/``
(``GITHUB_MCP_URL_OVERRIDE``), and goes straight to the caller's GitHub Copilot API host.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx

from ucode import background_service, config_io, copilot_relay
from ucode.config_io import atomic_write_json
from ucode.constants import LOOPBACK_HOST

LISTENER = "copilot-seat-relay"
DISPLAY = "GitHub Copilot seat relay"
# The listener's name before the CLI, VS Code and the app shared it.
_LEGACY_LISTENERS = ("copilot-app-relay",)
_ENTRYPOINT = "ucode.copilot_seat_relay:route"
PREFIX = "/copilot-seat-relay/"
_MODELS_CALL = ("GET", "/v1/models")
# The saved state a relay's token and headers come from.
STATE_KEYS = ("workspace_id", "use_pat", "custom_oauth", "copilot_http_headers", "launch_headers")


def status_path() -> Path:
    return config_io.APP_DIR / "copilot-seat-relay-status.json"


@dataclass(frozen=True)
class RelayConfig:
    workspace: str
    profile: str | None
    provider_service: str
    # What the relay authenticates with, saved at configure: the relay serves this setup even after
    # ug is configured for another workspace.
    state: dict[str, Any] = field(default_factory=dict)
    # An earlier relay's path secret, so a managed URL ug wrote with it is still recognised as ug's.
    legacy_secret: str | None = None

    def listener(self) -> background_service.Listener:
        workspace_id = self.state.get("workspace_id")
        return background_service.Listener(
            LISTENER,
            PREFIX,
            _ENTRYPOINT,
            asdict(self),
            host=self.workspace,
            workspace_id=workspace_id if isinstance(workspace_id, str) else None,
            display=DISPLAY,
        )


def new_config(
    workspace: str,
    profile: str | None,
    provider_service: str,
    state: dict[str, Any] | None = None,
    legacy: str | None = None,
) -> RelayConfig:
    """A config for these settings. The relay adds the configuring shell's ``UG_HEADERS`` and
    request tags to every gateway call: the sessions it serves can't hand it their own."""
    saved = {name: value for name, value in (state or {}).items() if name in STATE_KEYS}
    saved["launch_headers"] = launch_headers()
    return RelayConfig(
        workspace=workspace,
        profile=profile,
        provider_service=provider_service,
        state=saved,
        legacy_secret=legacy,
    )


def launch_headers() -> dict[str, str]:
    """This shell's ``UG_HEADERS`` and ``AI_GATEWAY_REQUEST_TAGS``, as the relay sends them."""
    from ucode.agents.request_tags import request_tags_header_value
    from ucode.constants import AI_GATEWAY_REQUEST_TAGS_HEADER
    from ucode.ug_headers import ug_headers

    headers = ug_headers()
    if tags := request_tags_header_value():
        headers[AI_GATEWAY_REQUEST_TAGS_HEADER] = tags
    return headers


def _config(args: object) -> RelayConfig | None:
    if not isinstance(args, dict):
        return None
    fields = dict(args)
    # An earlier relay served below a path secret instead of its fixed prefix.
    if isinstance(secret := fields.pop("secret", None), str):
        fields.setdefault("legacy_secret", secret)
    try:
        return RelayConfig(**fields)
    except TypeError:
        return None


def legacy_secret() -> str | None:
    """The path secret of an earlier relay, while a managed URL may still name it."""
    config = load_config()
    return config.legacy_secret if config is not None else None


def load_config() -> RelayConfig | None:
    """The relay registered with ug's background service, if any (under its earlier name too)."""
    for name in (LISTENER, *_LEGACY_LISTENERS):
        if (entry := background_service.listener(name)) is not None:
            return _config(entry.args)
    return None


def url(config: RelayConfig) -> str:
    """The relay's URL on the background service's port: ``COPILOT_API_URL`` for the CLI and VS Code,
    and ``copilotInferenceUrl`` for the app."""
    return background_service.url(PREFIX.rstrip("/"))


def configure(state: dict, provider: str) -> str | None:
    """Register the relay for ``provider`` with ug's background service and wait until it serves.

    Returns None once it does, else why not (problems only warn)."""
    from ucode.config_io import is_dry_run
    from ucode.managed_files import machine_wide_only

    if is_dry_run():
        return "dry run"
    if machine_wide_only():
        return (
            "the relay runs as one user, so `ug configure --global` doesn't set it up. Run `ug "
            "configure --agents copilot` as the user who uses GitHub Copilot"
        )
    config = new_config(
        state["workspace"], state.get("profile"), provider, state=state, legacy=legacy_secret()
    )
    try:
        background_service.enable(config.listener(), replaces=_LEGACY_LISTENERS)
    except (OSError, RuntimeError, ValueError) as exc:
        return f"ug couldn't start its background service: {exc}"
    up = background_service.wait_until_up(LISTENER)
    if up not in ("ours", "stale"):
        return "ug's background service didn't answer" + (
            " (another program holds its port)" if up == "other" else ""
        )
    return None


def remove() -> bool:
    """Take the relay out of ug's background service; returns whether it was there. Callers take the
    app's managed ``copilotInferenceUrl`` out first."""
    removed = False
    for name in (LISTENER, *_LEGACY_LISTENERS):
        removed = background_service.disable(name) or removed
    status_path().unlink(missing_ok=True)
    return removed


def _same_workspace(left: str, right: object) -> bool:
    return isinstance(right, str) and left.rstrip("/").lower() == right.rstrip("/").lower()


def launch_url(state: dict, provider_service: str) -> tuple[str | None, str | None]:
    """The relay URL a Copilot CLI or VS Code seat session for ``provider_service`` on ``state``'s
    workspace sends all its Copilot API calls to, or why the session must not start, as
    ``(url, refusal)``.

    A relay that isn't registered yet (a first launch, or one set up before the relay moved into
    ug's background service) is registered here, as `ug configure` does. The session refuses to
    start when the one relay serves another provider or workspace, when another program holds the
    background service's port (it would receive the session's GitHub token), when the app's managed
    ``copilotInferenceUrl`` names another port, or when ug's background service can't be started."""
    from ucode.agents.desktop.copilot_inference_url import managed_port

    config = load_config()
    if config is None or background_service.listener(LISTENER) is None:
        if problem := configure(state, provider_service):
            return None, (
                f"ug couldn't set up its {DISPLAY} for {provider_service}: {problem}. Run `ug "
                "configure --agents copilot`."
            )
        config = load_config()
        if config is None:
            return None, (
                f"ug's {DISPLAY} isn't set up for this machine. Run `ug configure --agents copilot`."
            )
    # One relay serves every Copilot client on this machine, so a launch doesn't re-point it.
    if config.provider_service != provider_service or not _same_workspace(
        config.workspace, state.get("workspace")
    ):
        return None, (
            f"ug's {DISPLAY} is set up for {config.provider_service} on {config.workspace}, and it "
            "serves every GitHub Copilot client on this machine, so ug won't send this session's "
            f"turns there. Run `ug configure --agents copilot --provider {provider_service}` to use "
            f"{provider_service} for all of them."
        )
    relay = url(config)
    where = relay.split("/")[2]
    managed = managed_port(config)
    if managed is not None and managed != background_service.port():
        return None, (
            f"GitHub Copilot's managed copilotInferenceUrl names 127.0.0.1:{managed}, but ug's "
            f"background service runs on {where}, so GitHub Copilot would send your GitHub token to "
            "whatever holds that port. Run `ug configure --agents copilot`."
        )
    served = background_service.ensure_running(LISTENER)
    if served == "other":
        return None, (
            f"Another program holds {where}, the port of ug's {DISPLAY}, so it would receive "
            "your GitHub token. ug won't start Copilot: stop that program, then run `ug status`."
        )
    if served == "down":
        return None, (
            f"ug's background service isn't answering on {where}, so ug's {DISPLAY} can't serve "
            "Copilot. Run `ug status`, then `ug configure --agents copilot`."
        )
    if launch_headers() != config.state.get("launch_headers", {}):
        from ucode.ui import print_warning

        print_warning(
            "This session's UG_HEADERS / AI_GATEWAY_REQUEST_TAGS aren't sent: ug's seat relay sends "
            "the ones `ug configure --agents copilot` last saw. Run it again in this shell to "
            "change them."
        )
    return relay, None


def status() -> tuple[bool, tuple[str, ...], tuple[str, ...]]:
    """Whether the relay serves, and the warnings and notes for ``ug status``."""
    rerun = "Run `ug configure --agents copilot` again."
    if load_config() is None or background_service.listener(LISTENER) is None:
        return False, (f"ug's {DISPLAY} isn't set up. {rerun}",), ()
    holder, served = background_service.probe()
    warnings: list[str] = []
    if holder == "other":
        warnings.append(
            f"Another program holds 127.0.0.1:{background_service.port()}, the port of ug's login "
            f"service. Stop it, or set {background_service.PORT_ENV} to a free port. {rerun}"
        )
    elif holder == "down" or LISTENER not in served:
        warnings.append(
            f"ug's {DISPLAY} isn't running, so GitHub Copilot's turns through it fail. {rerun}"
        )
    elif holder == "stale":
        warnings.append(f"ug's background service runs an earlier ug. {rerun}")
    last = read_status().get("last_turn")
    note = (
        f"Last relayed turn: {last['time']} ({last.get('status')})"
        if isinstance(last, dict) and isinstance(last.get("time"), str)
        else "Last relayed turn: none yet"
    )
    serving = holder in ("ours", "stale") and LISTENER in served
    return serving, tuple(warnings), (note,)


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

    def _handle(self) -> None:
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
    status_file: Path | None = None,
    copilot_host: Callable[[str], str | None] | None = None,
    direct_base_url: Callable[[str], str] | None = None,
    bind: bool = False,
) -> Any:
    """The relay's request server for ``port``; with ``bind`` it listens there itself (raising
    OSError when the port is taken), otherwise ug's background service passes it the connections."""
    handler = type(
        "BoundAppRelayHandler",
        (_AppRelayHandler,),
        {
            "status_path": status_file or status_path(),
        },
    )
    server, cache, client = copilot_relay.start_copilot_relay_proxy(
        config.workspace,
        token_provider,
        # The relay's fixed base path, in the place of a session's path secret.
        session_secret=PREFIX.strip("/"),
        provider_service=config.provider_service,
        sign_in_hint=(
            f"Run `databricks auth login --host {config.workspace}` or `ug configure --agents "
            "copilot`, then try again."
        ),
        added_headers=headers,
        request_headers_adder=request_headers_adder,
        copilot_host=copilot_host,
        **({"direct_base_url": direct_base_url} if direct_base_url else {}),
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
    """The background service's entry point for the relay."""
    from ucode.agents.copilot import (
        _token_provider,
        managed_http_headers,
        proxy_headers,
        seat_runtime_headers,
    )
    from ucode.managed_config import load_managed_state
    from ucode.managed_resolve import resolve_state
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
    saved_headers = state.get("launch_headers")
    server, _cache, _client = start(
        config,
        _first_token_may_fail(background_service.listener_token(state, _token_provider(state))),
        port,
        headers={
            **(saved_headers if isinstance(saved_headers, dict) else {}),
            **proxy_headers(state, user_agent=False),
        },
        request_headers_adder=seat_runtime_headers(managed_http_headers(state)),
    )
    return server
