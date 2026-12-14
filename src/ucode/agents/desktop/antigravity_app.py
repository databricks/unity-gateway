"""The Antigravity desktop app, pointed at the AI Gateway through Enterprise Gateway mode.

The app (2.15.0+) reads a ``gateway`` block from ``~/.antigravity/settings.json`` and sends a
single static API key as its bearer token. A Databricks token expires within the hour, and an app
launched from the Dock or Start menu doesn't see a shell's environment, so ug runs a small
loopback relay as a per-user background service (see ``login_service``). The app's key is a
random secret only that relay accepts; the relay forwards to the workspace's Gemini route with a
fresh Databricks token, as ``ug antigravity`` does for a session.

Sources: https://docs.cloud.google.com/gemini/enterprise/docs/ai-developer-tools/deploy-enterprise-gateway
and .../connect-enterprise-gateway.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import secrets
import socket
from pathlib import Path

from ucode.agents import antigravity
from ucode.agents.desktop import login_service
from ucode.config_io import APP_DIR, atomic_write_json, is_dry_run, read_json_safe
from ucode.constants import LOOPBACK_HOST, MODEL_PROVIDER_SERVICE_HEADER
from ucode.managed_files import OS, current_os
from ucode.state import get_provider_service
from ucode.telemetry import ucode_user_agent, ug_version
from ucode.workspace import workspace_id_args

SERVICE = login_service.ServiceSpec(
    label="com.databricks.ug-antigravity-app", systemd_name="ug-antigravity-app.service"
)
# Enterprise Gateway mode first shipped in the desktop app in 2.15.0.
MINIMUM_APP_VERSION_TEXT = "2.15.0"
MINIMUM_APP_VERSION = (2, 15, 0)
RELAY_COMMAND = "antigravity-app-relay"
# ug's record of the relay: the port and secret the app's settings hold, plus the model catalog
# and provider the relay applies. The relay re-reads it per request, so a later configure takes
# effect without restarting the service.
RELAY_CONFIG_PATH = APP_DIR / "antigravity-app-relay.json"
_MACOS_APP = "Antigravity.app"
_LINUX_BINARIES = (Path("/usr/bin/antigravity"), Path("/usr/share/antigravity/antigravity"))


def settings_path() -> Path:
    return Path.home() / ".antigravity" / "settings.json"


def app_location() -> Path | None:
    """Where the Antigravity desktop app was found for this user, or None."""
    system = current_os()
    if system == OS.MACOS:
        for root in (Path("/Applications"), Path.home() / "Applications"):
            if (root / _MACOS_APP).is_dir():
                return root / _MACOS_APP
    elif system == OS.WINDOWS:
        base = os.environ.get("LOCALAPPDATA")
        if base and (Path(base) / "Programs" / "Antigravity").is_dir():
            return Path(base) / "Programs" / "Antigravity"
    elif system == OS.LINUX:
        for binary in _LINUX_BINARIES:
            if binary.is_file():
                return binary
    return None


def app_installed() -> bool:
    return app_location() is not None


def _relay_url(port: int) -> str:
    # The app appends /v1beta/models/<model>:..., so the path stops at the gateway's Gemini route.
    return f"http://{LOOPBACK_HOST}:{port}{antigravity.GEMINI_GATEWAY_PATH.rstrip('/')}"


def read_relay_config() -> dict:
    return read_json_safe(RELAY_CONFIG_PATH)


def _write_relay_config(config: dict) -> None:
    # mkstemp creates the file private to the user, which suits the secret it holds.
    atomic_write_json(RELAY_CONFIG_PATH, config)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK_HOST, 0))
        return int(sock.getsockname()[1])


def _is_ours(gateway: object, port: int | None) -> bool:
    return port is not None and isinstance(gateway, dict) and gateway.get("url") == _relay_url(port)


def _read_settings(path: Path) -> dict:
    """The settings object; raises RuntimeError for a file that exists but isn't a JSON object,
    since ug doesn't rewrite a file it can't read."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, UnicodeError, ValueError) as exc:
        raise RuntimeError(f"{path} is not valid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"{path} is not a JSON object")
    return data


def desired_models(state: dict) -> tuple[dict[str, str], str | None]:
    """``({app_model_name: gateway_model}, default app model name)`` for this workspace."""
    provider = get_provider_service(state, "antigravity")
    catalog = antigravity.model_catalog(state, provider)
    default = antigravity.default_model(state) if not provider else None
    default = next(
        (name for name, model in catalog.items() if model == default), next(iter(catalog), None)
    )
    return catalog, default


def relay_argv(workspace: str, port: int) -> list[str]:
    """The service's command line; ``workspace_id_args`` pins the workspace on a shared host."""
    return [RELAY_COMMAND, "--host", workspace, "--port", str(port), *workspace_id_args(workspace)]


def _service_environment() -> dict[str, str]:
    """Shell settings the relay's token provider needs. A Windows scheduled task can't carry them
    in its definition, so the relay record does and the relay applies it on every token mint."""
    return login_service.service_env()


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((LOOPBACK_HOST, port))
        except OSError:
            return False
    return True


def _usable_port(saved: object) -> int:
    """The saved port while it is free or ug's own relay holds it, else a new free one."""
    if isinstance(saved, int) and (_port_is_free(saved) or login_service.owned(SERVICE)):
        return saved
    return _free_port()


def installed_app_version() -> tuple[int, ...] | None:
    """The macOS app's version from its Info.plist; None where ug can't read one."""
    location = app_location()
    if location is None or current_os() != OS.MACOS:
        return None
    try:
        info = plistlib.loads((location / "Contents" / "Info.plist").read_bytes())
    except (OSError, ValueError):
        return None
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", str(info.get("CFBundleShortVersionString", "")))
    return tuple(int(part) for part in match.groups()) if match else None


def too_old_reason() -> str | None:
    version = installed_app_version()
    if version is not None and version < MINIMUM_APP_VERSION:
        found = ".".join(str(part) for part in version)
        return f"Antigravity app {found} is older than {MINIMUM_APP_VERSION_TEXT}"
    return None


def configure(state: dict) -> str:
    """Point the app at ug's relay. Returns a one-line result; raises RuntimeError on a problem."""
    path = settings_path()
    catalog, default = desired_models(state)
    if not catalog:
        raise RuntimeError(
            "No Gemini model is available for Antigravity on this workspace. "
            "Run `ug configure --agent antigravity` to rediscover models."
        )
    previous = read_relay_config()
    settings = _read_settings(path)
    gateway = settings.get("gateway")
    if gateway and not _is_ours(gateway, previous.get("port")):
        raise RuntimeError(
            f"{path} already sets its own gateway, and ug doesn't replace one it didn't write"
        )
    models = settings.get("models")
    # ug's models block until the user edits it: only a block that still matches what ug wrote is
    # replaced (and later removed).
    models_owned = not models or models == previous.get("models_written")
    workspace = state["workspace"]
    port = _usable_port(previous.get("port"))
    secret = previous.get("secret") if isinstance(previous.get("secret"), str) else None
    models_block = {"defaultModelId": default, "list": [{"modelId": name} for name in catalog]}
    config = {
        "workspace": workspace,
        "port": port,
        "secret": secret or secrets.token_urlsafe(32),
        "catalog": catalog,
        "provider": get_provider_service(state, "antigravity"),
        "env": _service_environment(),
        "models_written": models_block if models_owned else None,
    }
    # Service first: a failure to start it leaves the app's settings as they were, and the
    # previous record, which the still-running relay reads, comes back.
    _write_relay_config(config)
    try:
        login_service.ensure(SERVICE, relay_argv(workspace, port))
    except (OSError, RuntimeError, ValueError):
        if previous:
            _write_relay_config(previous)
        else:
            RELAY_CONFIG_PATH.unlink(missing_ok=True)
        raise
    settings["gateway"] = {
        "enabled": True,
        "url": _relay_url(port),
        "apiKey": config["secret"],
        "wireProtocol": "genai",
    }
    if models_owned:
        settings["models"] = models_block
    atomic_write_json(path, settings)
    return f"routing through the AI Gateway with {len(catalog)} models"


def revert() -> str:
    """Remove ug's gateway block, models, relay service and record. Returns the revert status.

    A failure raises before the relay record is deleted, so a later revert can retry with the port
    and ownership it needs."""
    previous = read_relay_config()
    changed = login_service.remove(SERVICE)
    path = settings_path()
    # An unreadable file may still hold ug's block: keep the record and let the user repair it.
    settings = _read_settings(path)
    if _is_ours(settings.get("gateway"), previous.get("port")):
        del settings["gateway"]
        if previous.get("models_written") and settings.get("models") == previous["models_written"]:
            del settings["models"]
        if settings:
            atomic_write_json(path, settings)
        else:
            path.unlink(missing_ok=True)
        changed = True
    if RELAY_CONFIG_PATH.exists():
        RELAY_CONFIG_PATH.unlink()
        changed = True
    return "removed" if changed else "unchanged"


def status(state: dict) -> str | None:
    """The app's row for ``ug status``, or None when ug hasn't set it up for this workspace."""
    relay = read_relay_config()
    port = relay.get("port")
    if not _is_ours(read_json_safe(settings_path()).get("gateway"), port):
        return None
    if relay.get("workspace") != state.get("workspace"):
        return f"AI Gateway relay serves {relay.get('workspace')}"
    running = login_service.owned(SERVICE)
    return f"AI Gateway relay on {LOOPBACK_HOST}:{port}" + ("" if running else " (service missing)")


def relay_headers(config: dict) -> dict[str, str]:
    """Headers added to every request the relay forwards."""
    headers = {"User-Agent": ucode_user_agent(ug_version(), "antigravity-app")}
    from ucode.agents.request_tags import request_tags_header_value
    from ucode.constants import AI_GATEWAY_REQUEST_TAGS_HEADER

    if tags := request_tags_header_value():
        headers[AI_GATEWAY_REQUEST_TAGS_HEADER] = tags
    if provider := config.get("provider"):
        headers[MODEL_PROVIDER_SERVICE_HEADER] = provider
    return headers


def _mint_token(state: dict, host: str, launch_token, force_refresh: bool) -> str:
    """Mint a token with the profile and shell settings of the latest ``ug configure``, which a
    running relay would otherwise keep using as of its start."""
    from ucode.state import load_full_state
    from ucode.workspace_key import workspace_key

    os.environ.update(read_relay_config().get("env") or {})
    latest = (
        load_full_state().get("workspaces", {}).get(workspace_key(host, state.get("workspace_id")))
    )
    return launch_token(latest or state, host, force_refresh=force_refresh)


def start_relay(state: dict, host: str, port: int):
    """Bind the relay on ``port`` and return ``(server, token_cache, http_client)``; the caller
    serves it."""
    from ucode import gateway_proxy
    from ucode.custom_oauth import launch_token

    config = read_relay_config()
    secret = config.get("secret")
    if not isinstance(secret, str) or not secret:
        raise RuntimeError("No Antigravity app relay is configured. Run `ug configure` first.")

    def catalog() -> dict[str, str]:
        current = read_relay_config().get("catalog")
        return current if isinstance(current, dict) else {}

    return gateway_proxy.start_gateway_auth_proxy(
        host,
        lambda force_refresh: _mint_token(state, host, launch_token, force_refresh),
        session_secret=secret,
        added_headers={},
        sign_in_hint=f"Run `databricks auth login --host {host}`, then reopen Antigravity.",
        allowed_path_prefixes=(antigravity.GEMINI_GATEWAY_PATH,),
        path_rewriter=lambda path: antigravity.rewrite_model_path(path, catalog()),
        body_rewriter=antigravity.rewrite_request_body,
        request_headers_adder=lambda _headers, _body: relay_headers(read_relay_config()),
        early_headers_after_s=antigravity.early_headers_after_s(),
        early_keepalive_s=antigravity.EARLY_KEEPALIVE_S,
        port=port,
    )


def run_relay(state: dict, host: str, port: int) -> None:
    """Serve the relay until the service is stopped."""
    server, _cache, _client = start_relay(state, host, port)
    server.serve_forever()


def configure_if_installed(state: dict) -> None:
    """Best effort, after the Antigravity CLI is configured: the app never fails configure."""
    from ucode.ui import print_kv, print_note, print_warning

    if not app_installed():
        print_note("Antigravity app: not found, skipped.")
        return
    if is_dry_run():
        print_note("Dry run: the Antigravity app isn't changed.")
        return
    if reason := too_old_reason():
        print_warning(
            f"Skipped the Antigravity app: {reason}, which has no Enterprise Gateway mode."
        )
        return
    try:
        result = configure(state)
    except (OSError, RuntimeError, ValueError) as exc:
        print_warning(f"Skipped the Antigravity app: {exc}")
        return
    print_kv("Antigravity app", result)
    print_note(
        f"Restart the Antigravity app (version {MINIMUM_APP_VERSION_TEXT} or newer); its status "
        "bar then shows Connected: Enterprise Gateway."
    )
