"""Collect savings when a local UG app-server's terminal attaches through ug."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import stat
import threading
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from ucode import metrics
from ucode.codex_config import codex_config_args
from ucode.config_io import APP_DIR
from ucode.constants import AGENT_CODEX, ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR, LOOPBACK_HOST
from ucode.launcher import run_child
from ucode.smart_routing import (
    codex_interposer,
    codex_savings,
    codex_statusline,
    pricing,
    savings,
    session_env,
)
from ucode.smart_routing.config import resolve_environment
from ucode.smart_routing.v2 import CODEX_INTERPOSER_TOKEN_ENV_VAR, start_attachment_price_refresh
from ucode.ui import print_warning_err
from ucode.workspace import state_workspace_key

_DIRECTORY = re.compile(r"ug-session-env-[a-z0-9_]+")


@dataclass(frozen=True)
class Attachment:
    url: str
    token_environment: str | None
    arguments: list[str]


@dataclass(frozen=True)
class Session:
    controls: Path
    tui_args: list[str]
    model_services: list[str] = field(default_factory=list)


def has_remote_option(arguments: list[str]) -> bool:
    """Check native options without interpreting the prompt after `--`."""
    for arg in arguments:
        if arg == "--":
            return False
        if arg == "--remote" or arg.startswith("--remote="):
            return True
    return False


def attachment(arguments: list[str]) -> Attachment | None:
    """Remove only a single native remote address and its optional auth selector."""
    values: dict[str, str] = {}
    remaining: list[str] = []
    args = iter(arguments)
    for arg in args:
        if arg == "--":
            remaining.extend([arg, *args])
            break
        key, separator, value = arg.partition("=")
        if key not in {"--remote", "--remote-auth-token-env"}:
            remaining.append(arg)
            continue
        value = value if separator else next(args, "")
        if key in values or not value or value.startswith("-"):
            return None
        values[key] = value
    url = values.get("--remote")
    if url is None:
        return None
    parsed = urlsplit(url)
    # The publication is local to its owning app-server. Remote machines and
    # other transports retain their native attach behavior.
    if (
        parsed.scheme != "ws"
        or parsed.hostname not in {"127.0.0.1", "::1"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return None
    return Attachment(url, values.get("--remote-auth-token-env"), remaining)


def _session(response: dict, workspace: str) -> Session | None:
    provider = response["result"]["config"]["mcp_servers"][codex_statusline.SERVER_NAME]
    if provider.get("enabled") is False:
        return None
    controls = Path(provider["env"][session_env.SESSION_ENV_VAR])
    root = session_env.codex_app_server_root(create=False)
    if (
        root is None
        or controls.parent.parent != root
        or controls.name != "env.json"
        or _DIRECTORY.fullmatch(controls.parent.name) is None
    ):
        return None
    with ExitStack() as cleanup:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        cleanup.callback(os.close, directory)
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            return None
        directory = os.open(
            controls.parent.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
        )
        cleanup.callback(os.close, directory)
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            return None

        def read(name: str) -> object:
            fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Invalid savings configuration")
                raw = os.read(fd, 65537)
            finally:
                os.close(fd)
            if len(raw) > 65536:
                raise ValueError("Oversized savings configuration")
            return json.loads(raw)

        config = read(codex_savings.config_path(controls).name)
        if (
            not isinstance(config, dict)
            or config.get("workspace") != workspace
            or type(config.get("first_prompt")) is not bool
        ):
            return None
        services = config.get("model_services", [])
        if not isinstance(services, list) or any(
            not isinstance(name, str) or not name for name in services
        ):
            return None
        if config.get("usage_directory") != str(
            savings.usage_directory(APP_DIR, workspace, agent=AGENT_CODEX)
        ) or config.get("price_cache") != str(
            pricing.price_cache_path(APP_DIR / "price-cache", workspace)
        ):
            return None
        values = session_env.validate_overrides(read(controls.name))
        if (
            not session_env.routing_enabled_from_overrides(values)
            or values.get(ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR) == "0"
        ):
            return None
        pid = read(session_env.CODEX_APP_SERVER_PID_FILE)
        if type(pid) is not int or pid <= 1 or not session_env.process_alive(pid):
            return None
    # Native remote terminals replace the app-server's features table. Carry
    # its routing hooks and other choices forward before enabling the footer.
    features = response["result"]["config"].get("features", {})
    if not isinstance(features, dict):
        return None
    overlay = {"features": _without_nulls(features)}
    overlay.update(codex_statusline.tui_config(codex_statusline.launch_config(controls)))
    return Session(controls, codex_config_args(overlay), services)


def _without_nulls(value: object) -> object:
    # config/read includes optional fields as null; TOML has no null value.
    if isinstance(value, dict):
        return {key: _without_nulls(item) for key, item in value.items() if item is not None}
    return value


async def _discover(remote: Attachment, token: str | None, workspace: str) -> Session | None:
    headers = {"Authorization": f"Bearer {token}"} if token else None
    async with asyncio.timeout(2):
        async with connect(
            remote.url,
            additional_headers=headers,
            open_timeout=1,
            close_timeout=0.1,
            max_size=1024 * 1024,
        ) as client:

            async def request(request_id: int, method: str, params: dict) -> dict:
                await client.send(
                    json.dumps({"id": request_id, "method": method, "params": params})
                )
                async for raw in client:
                    message = json.loads(raw)
                    if isinstance(message, dict) and message.get("id") == request_id:
                        if "error" in message:
                            raise ValueError("App-server rejected savings discovery")
                        return message
                raise OSError("App-server closed during savings discovery")

            await request(
                1,
                "initialize",
                {"clientInfo": {"name": "ug-savings-attach", "version": "1"}},
            )
            await client.send(json.dumps({"method": "initialized"}))
            response = await request(2, "config/read", {"includeLayers": False})
    return _session(response, workspace)


def launch(state: dict, base_argv: list[str], tool_args: list[str]) -> None:
    """Attach the existing collector, or leave an unsupported native launch alone."""
    if resolve_environment(agent=AGENT_CODEX).get(ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR) != "1":
        return
    if not hasattr(os, "getuid"):
        return
    try:
        remote = attachment(tool_args)
        workspace = state_workspace_key(state)
        if remote is None or workspace is None:
            return
        upstream_token = (
            os.environ.get(remote.token_environment) if remote.token_environment else None
        )
        if remote.token_environment and not upstream_token:
            return
        found: list[Session | None] = []

        def discover() -> None:
            try:
                found.append(asyncio.run(_discover(remote, upstream_token, workspace)))
            except (
                KeyError,
                AttributeError,
                TypeError,
                ValueError,
                OSError,
                RuntimeError,
                WebSocketException,
            ):
                found.append(None)

        # A remote filesystem can stall even a nonblocking regular-file read.
        # A daemon keeps discovery off native startup after the short wait.
        worker = threading.Thread(target=discover, daemon=True, name="ug-remote-savings")
        worker.start()
        worker.join(timeout=2.5)
        session = found[0] if found else None
        if session is None:
            return
        tui_token = secrets.token_urlsafe(32)
        port, stop = codex_interposer.start_interposer_thread(
            LOOPBACK_HOST,
            remote.url,
            session_controls=session.controls,
            ws_token=upstream_token,
            tui_ws_token=tui_token,
        )
    except (
        KeyError,
        AttributeError,
        TypeError,
        ValueError,
        OSError,
        RuntimeError,
        WebSocketException,
    ) as exc:
        metrics.failure(metrics.SAVINGS_SETUP_OPERATION, exc, continued_with_fallback=True)
        print_warning_err(
            "Smart Routing savings could not attach; continuing with the native terminal."
        )
        return
    writes = session_env.SessionFileWrites()
    try:
        start_attachment_price_refresh(state, session.model_services, writes)
        metrics.agent_handoff()
        code = run_child(
            [
                *base_argv,
                *session.tui_args,
                "--remote",
                f"ws://{LOOPBACK_HOST}:{port}",
                "--remote-auth-token-env",
                CODEX_INTERPOSER_TOKEN_ENV_VAR,
                *remote.arguments,
            ],
            env={**os.environ, CODEX_INTERPOSER_TOKEN_ENV_VAR: tui_token},
        )
    finally:
        writes.close()
        stop()
    raise SystemExit(code)
