"""MCP (Model Context Protocol) server registration for coding tools."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlparse

import questionary
from rich.markup import escape
from rich.table import Table

from ucode.agents import antigravity, claude, codex, copilot, cursor, gemini, genie, kilo, opencode
from ucode.config_io import read_json_safe, read_toml_safe
from ucode.constants import MCP_CLEANUP_SCOPES, MCP_USER_SCOPE
from ucode.databricks import (
    _MCP_SERVICES_WALK_DEADLINE_SECONDS,
    _MCP_SERVICES_WALK_TIMEOUT_REASON,
    AIGW_MCP_SERVICES_SEGMENT,
    INCOMPLETE_LISTING_PREFIX,
    AuthTokenError,
    McpConnectionCheck,
    PermissionDeniedError,
    apply_pat_environment,
    build_mcp_proxy_argv,
    build_mcp_service_url,
    build_skills_mcp_url,
    ensure_databricks_auth,
    get_databricks_token,
    list_all_mcp_services,
    list_databricks_apps,
    list_mcp_services,
    mcp_service_connection_problem,
    mcp_service_needs_connection_login,
    raise_for_invalid_access_token,
    workspace_hostname,
)
from ucode.managed_config import MCP_SOURCE_NAME, MCP_SOURCE_SCHEMA, mcp_source_kind
from ucode.managed_files import (
    ManagedFileWriteUnavailable,
    explicit_managed_writes,
    machine_wide_only,
    preserve_sessions_skips,
    published_agent_config_used,
)
from ucode.mcp_connection_login import connection_from_url
from ucode.mcp_oauth import (
    CLAUDE_CODE_CIMD_CLIENT_ID,
    CODEX_CIMD_CLIENT_ID,
    CURSOR_CIMD_CLIENT_ID,
    oauth_client_available,
    workspace_supports_cimd,
)
from ucode.os_compatibility import subprocess_cross_os
from ucode.skills_api import (
    _SKILLS_WALK_DEADLINE_SECONDS,
    _SKILLS_WALK_TIMEOUT_REASON,
    SkillRef,
    list_all_skills,
)
from ucode.state import (
    ALIAS_OF_KEY,
    load_full_state,
    load_state,
    load_user_mcp_delivery,
    pending_user_mcp_delivery_target,
    save_pending_user_mcp_delivery,
    save_state,
    save_user_mcp_delivery,
    user_mcp_delivery_pending,
)
from ucode.ui import (
    _BACK,
    _Back,
    console,
    picker_style,
    print_kv,
    print_note,
    print_section,
    print_success,
    print_warning,
    scrolling_checkbox,
    spinner,
)
from ucode.ui.interactive_picker import CatalogChoice, picker_details
from ucode.workspace import state_workspace_key, workspace_headers

# Workspace-relative path fragments for the V2 Unity Gateway MCP endpoints, shared by the URL-shape
# checks (`_is_app_mcp_server`, `_mcp_server_location`) so the set stays in one place.
MCP_EXTERNAL_PATH = "/api/2.0/mcp/external/"
MCP_GENIE_PATH = "/api/2.0/mcp/genie/"
MCP_VECTOR_SEARCH_PATH = "/api/2.0/mcp/vector-search/"
MCP_FUNCTIONS_PATH = "/api/2.0/mcp/functions/"
MCP_SQL_PATH = "/api/2.0/mcp/sql"

PINNED_CIMD_CLIENT_IDS = {
    "claude": CLAUDE_CODE_CIMD_CLIENT_ID,
    "codex": CODEX_CIMD_CLIENT_ID,
    "cursor": CURSOR_CIMD_CLIENT_ID,
}

MCP_CLIENTS = {
    "claude": {
        "binary": "claude",
        "display": "Claude Code",
        "list_command": "claude mcp list",
    },
    "codex": {
        "binary": "codex",
        "display": "Codex",
        "list_command": "codex mcp list",
    },
    "gemini": {
        "binary": "gemini",
        "display": "Gemini CLI",
        "list_command": "gemini mcp list",
    },
    "opencode": {
        "binary": "opencode",
        "display": "OpenCode",
        "list_command": "opencode mcp list",
    },
    "kilo": {
        "binary": "kilo",
        "display": "Kilo",
        "list_command": "kilo mcp list",
    },
    "copilot": {
        "binary": "copilot",
        # VS Code and the desktop app read the same user MCP file; `cli_display` names the CLI
        # that `mcp list` probes.
        "display": "GitHub Copilot (CLI, VS Code and app)",
        "cli_display": "GitHub Copilot CLI",
        "list_command": "copilot mcp list --json",
    },
    "cursor": {
        "binary": "cursor-agent",
        "display": "Cursor",
        "list_command": "cursor-agent mcp list",
    },
    "genie": {
        "binary": "genie",
        "display": "Genie Code CLI",
        "list_command": "genie mcp list",
    },
    "antigravity": {
        "binary": "agy",
        "display": "Antigravity CLI",
        "list_command": "agy mcp list",
    },
}

# These clients read their user MCP files on every supported OS. UG can write those files
# directly, including when a desktop app exists without a CLI on PATH.
CONFIG_WRITABLE_MCP_CLIENTS: dict[str, Callable[[], Path]] = {
    "claude": lambda: claude.claude_code_config_path(),
    "codex": lambda: codex.user_mcp_config_path(),
    "gemini": lambda: gemini.GEMINI_SETTINGS_PATH,
    "genie": lambda: genie.config_path(),
}
SKILLS_MCP_KIND = "skills"
SKILLS_MCP_SERVER_NAME = "databricks-skill-registry"
SKILL_LOCATIONS_BY_CLIENT_KEY = "skill_locations_by_client"
# MCP-only clients ucode never launches for model routing, so they never land in
# `available_tools`; they're eligible for MCP config purely on being installed.
MCP_ONLY_CLIENTS = ("cursor", "genie")
EXTERNAL_MCP_SELECTION_PREFIX = "external:"
SQL_MCP_VALUE = "managed:sql"
GENIE_SPACE_SELECTION_PREFIX = "genie-space:"
APP_MCP_SELECTION_PREFIX = "app:"
MCP_SERVICE_SELECTION_PREFIX = "mcp-service:"
VECTOR_SEARCH_SELECTION_PREFIX = "vector-search:"
UC_FUNCTIONS_SELECTION_PREFIX = "uc-functions:"
MCP_ADD_PREFIX = "add:"


def _is_missing_mcp_server_output(output: str) -> bool:
    normalized = output.lower()
    return (
        "not found" in normalized
        or "no mcp server" in normalized
        or "no server named" in normalized
        or ("mcp server found with name" in normalized and "no " in normalized)
    )


def _run_agent_mcp_cli(
    command: list[str],
    *,
    action: str,
    timeout: float,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Launch one agent CLI MCP command, reporting a missing binary the way the caller's own
    failures are reported, instead of a raw FileNotFoundError that aborts the whole run."""
    try:
        return subprocess_cross_os.run(
            command, check=check, capture_output=True, text=True, timeout=timeout, env=env
        )
    except FileNotFoundError as exc:
        # Only a binary PATH can't resolve is "not installed". One that resolves but cannot
        # launch (e.g. a shim whose shebang names a missing interpreter) is a real failure.
        if shutil.which(command[0]) is not None:
            raise RuntimeError(f"{action}: `{command[0]}` could not be launched.") from exc
        raise RuntimeError(f"{action}: `{command[0]}` was not found.") from exc


def add_codex_mcp_server(name: str, argv: list[str]) -> None:
    # `--` fences the proxy argv off from codex's own flag parser, registering
    # it as a stdio server (codex spawns the command and speaks MCP over it).
    try:
        _run_agent_mcp_cli(
            ["codex", "mcp", "add", name, "--", *argv],
            action=f"Failed to add MCP server '{name}' via codex CLI",
            timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Timed out adding MCP server '{name}' via codex CLI. "
            "Check that `codex` responds, then retry."
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"Failed to add MCP server '{name}' via codex CLI: "
            f"{escape(subprocess_cross_os.failure_detail(exc))}"
        ) from exc


def remove_codex_mcp_server(name: str) -> bool:
    try:
        result = _run_agent_mcp_cli(
            ["codex", "mcp", "remove", name],
            action=f"Failed to remove MCP server '{name}' via codex CLI",
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Timed out removing MCP server '{name}' via codex CLI. "
            "Check that `codex` responds, then retry."
        ) from exc

    output = f"{result.stderr or ''}\n{result.stdout or ''}"
    if _is_missing_mcp_server_output(output):
        return False
    if result.returncode != 0:
        raise RuntimeError(f"Failed to remove MCP server '{name}' via codex CLI.")
    return True


def _gemini_cli_env() -> dict[str, str]:
    # Pin GEMINI_CLI_HOME to the same directory the launcher.
    env = os.environ.copy()
    env["GEMINI_CLI_HOME"] = str(gemini.GEMINI_HOME_DIR)
    return env


def _kilo_cli_env() -> dict[str, str]:
    # Pin XDG_CONFIG_HOME to the isolated dir ug writes Kilo's config into, so
    # `kilo mcp list` reads the same config (matches kilo.build_runtime_env).
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = str(kilo.KILO_XDG_CONFIG_HOME)
    return env


def _opencode_cli_env() -> dict[str, str]:
    # OpenCode also reads its MCP servers from the isolated XDG config ug writes.
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = str(opencode.OPENCODE_XDG_CONFIG_HOME)
    return env


def add_gemini_mcp_server(name: str, argv: list[str]) -> None:
    # Register the proxy as a stdio server: `gemini mcp add <name> <cmd> <args…>
    # --type stdio`. The scope/type flags trail the captured command + args.
    try:
        _run_agent_mcp_cli(
            [
                "gemini",
                "mcp",
                "add",
                name,
                *argv,
                "--type",
                "stdio",
                "--scope",
                MCP_USER_SCOPE,
            ],
            action=f"Failed to add MCP server '{name}' via gemini CLI",
            timeout=30,
            env=_gemini_cli_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Timed out adding MCP server '{name}' via gemini CLI. "
            "Check that `gemini` responds, then retry."
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"Failed to add MCP server '{name}' via gemini CLI: "
            f"{escape(subprocess_cross_os.failure_detail(exc))}"
        ) from exc


def remove_gemini_mcp_server(name: str) -> bool:
    try:
        result = _run_agent_mcp_cli(
            ["gemini", "mcp", "remove", name, "--scope", MCP_USER_SCOPE],
            action=f"Failed to remove MCP server '{name}' via gemini CLI",
            timeout=30,
            env=_gemini_cli_env(),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Timed out removing MCP server '{name}' via gemini CLI. "
            "Check that `gemini` responds, then retry."
        ) from exc

    output = f"{result.stderr or ''}\n{result.stdout or ''}"
    if _is_missing_mcp_server_output(output):
        return False
    if result.returncode != 0:
        raise RuntimeError(f"Failed to remove MCP server '{name}' via gemini CLI.")
    return True


def available_mcp_clients() -> list[str]:
    return [
        client
        for client in MCP_CLIENTS
        if _mcp_cli_available(client) or _config_only_mcp_client(client)
    ]


def _mcp_cli_available(client: str) -> bool:
    if shutil.which(str(MCP_CLIENTS[client]["binary"])) is not None:
        return True
    if client == "cursor":
        from ucode.agents.desktop import cursor_ide

        return cursor_ide.find_cursor_ide_binary() is not None
    return False


def _config_only_mcp_client(client: str) -> bool:
    """A client with a readable user config and no CLI; presence is not live health."""
    path = CONFIG_WRITABLE_MCP_CLIENTS.get(client)
    return path is not None and path().is_file()


def configured_mcp_clients(state: dict, installed_clients: list[str]) -> list[str]:
    configured_tools = state.get("available_tools") or []
    if not isinstance(configured_tools, list):
        configured_tools = []
    configured = set(configured_tools) | set(state.get("mcp_clients") or [])
    return [
        client
        for client in MCP_CLIENTS
        if client in installed_clients and (client in configured or client in MCP_ONLY_CLIENTS)
    ]


def _oauth_http_client(client: str, workspace: str, *, use_pat: bool) -> str | None:
    """The OAuth client choice for a native HTTP MCP entry, or ``None`` for the proxy.

    Claude Code, Codex, and supported Cursor builds use their published CIMD
    client IDs. PAT always uses the proxy.
    This is the client-level half of the choice, shared by the per-server
    (:func:`configure_client_mcp_server`) and batched (:func:`_managed_mcp_entry`) paths. It is
    URL-independent, so callers can compute it once per (client, workspace); the per-server half
    (:func:`_native_oauth_http_entry`) decides whether a *specific* URL warrants the native entry."""
    # A multi-workspace host's OAuth metadata doesn't carry the workspace selection, so an agent's
    # own OAuth login can't reach the workspace there; the proxy sends the selection instead.
    if use_pat or workspace_headers(workspace):
        return None
    if client not in PINNED_CIMD_CLIENT_IDS:
        return None
    if client == "cursor" and not cursor.supports_cimd():
        return None
    if workspace_supports_cimd(workspace):
        client_id = PINNED_CIMD_CLIENT_IDS[client]
        return client_id if oauth_client_available(workspace, client_id) else None
    return None


def _native_oauth_http_entry(
    oauth_client: str | None,
    url: str,
    workspace: str,
    profile: str | None,
    *,
    login_required: Mapping[str, bool] | None = None,
    token: str | None = None,
) -> str | None:
    """The OAuth app id to register ``url`` as a native HTTP+OAuth entry, or ``None`` for the proxy.

    ``oauth_client`` is the precomputed :func:`_oauth_http_client` result for this (client,
    workspace). Native OAuth applies only when that client is set AND ``url`` is a *connection-backed*
    mcp-service — one whose backing UC connection uses per-user OAuth (U2M) and thus needs a one-time
    sign-in (e.g. ``system.ai.github``). A no-login service like ``system.ai.web_search`` has no such
    connection, so it (and non-mcp-services URLs) uses the stdio proxy, which injects the Databricks
    token with no sign-in prompt. Giving a no-login service the native entry would push the agent into
    a connection-login OAuth flow it can't complete (AIGTWY-4856). A missing token or lookup failure
    also falls back to the proxy — the safe default, since the proxy works for every service."""
    if oauth_client is None:
        return None
    connection = connection_from_url(url)
    if connection is None:
        return None
    if login_required is not None:
        return oauth_client if login_required.get(url, False) else None
    if token is None:
        try:
            token = get_databricks_token(workspace, profile)
        except RuntimeError:
            return None
    if not mcp_service_needs_connection_login(workspace, token, connection):
        return None
    return oauth_client


def _managed_connection_login_requirements(
    servers: list[dict],
    workspace: str,
    profile: str | None,
    oauth_clients: Mapping[str, str | None],
) -> dict[str, bool]:
    """Resolve connection login once per service for this configure run, with bounded concurrency."""
    if not any(oauth_clients.values()):
        return {}
    connections: dict[str, str] = {}
    for server in servers:
        url = server.get("url")
        if isinstance(url, str) and (connection := connection_from_url(url)):
            connections[url] = connection
    if not connections:
        return {}
    try:
        token = get_databricks_token(workspace, profile)
    except RuntimeError:
        return {}

    def lookup(url: str) -> tuple[str, bool]:
        return url, mcp_service_needs_connection_login(workspace, token, connections[url])

    with ThreadPoolExecutor(max_workers=min(4, len(connections))) as pool:
        return dict(pool.map(lookup, sorted(connections)))


def _needs_native_cimd_rewrite(client: str, name: str, url: str, client_id: str) -> bool:
    """An existing UG server lacks the desired native CIMD registration."""
    if client == "claude":
        servers = read_json_safe(claude.claude_code_config_path()).get("mcpServers")
        entry = servers.get(name) if isinstance(servers, dict) else None
        oauth = entry.get("oauth") if isinstance(entry, dict) else None
        return not (
            isinstance(entry, dict)
            and entry.get("type") == "http"
            and entry.get("url") == url
            and isinstance(oauth, dict)
            and oauth.get("clientId") == client_id
        )
    if client == "codex":
        servers = read_toml_safe(codex.user_mcp_config_path()).get("mcp_servers")
        entry = servers.get(name) if isinstance(servers, Mapping) else None
        oauth = entry.get("oauth") if isinstance(entry, Mapping) else None
        return not (
            isinstance(entry, Mapping)
            and entry.get("url") == url
            and entry.get("oauth_resource") == url
            and isinstance(oauth, Mapping)
            and oauth.get("client_id") == client_id
        )
    servers = read_json_safe(cursor.CURSOR_MCP_CONFIG_PATH).get("mcpServers")
    entry = servers.get(name) if isinstance(servers, dict) else None
    auth = entry.get("auth") if isinstance(entry, dict) else None
    return not (
        isinstance(entry, dict)
        and entry.get("url") == url
        and isinstance(auth, dict)
        and auth.get("CLIENT_ID") == client_id
    )


def configure_client_mcp_server(
    client: str,
    name: str,
    url: str,
    workspace: str,
    profile: str | None = None,
    *,
    use_pat: bool = False,
    always_load: bool = False,
) -> list[str]:
    # The desktop apps read these files on every OS. An explicitly selected client can be
    # configured before its CLI is on PATH; the writer creates the user config if needed.
    if client in CONFIG_WRITABLE_MCP_CLIENTS and not _mcp_cli_available(client):
        entry = _managed_mcp_entry(
            client,
            url,
            workspace,
            profile,
            use_pat=use_pat,
            always_load=always_load,
            http_client=_oauth_http_client(client, workspace, use_pat=use_pat),
        )
        removed = _MCP_CLIENT_MODULES[client].write_user_mcp_servers({name: entry}, {name})
        return [MCP_USER_SCOPE] if removed else []
    # Connection-backed services use native HTTP OAuth for CIMD-capable agents.
    # Other cases keep the stdio proxy: no-login services, unrelated URLs, PAT,
    # unsupported agents, and workspaces without CIMD support.
    http_client = _native_oauth_http_entry(
        _oauth_http_client(client, workspace, use_pat=use_pat), url, workspace, profile
    )
    if http_client is not None:
        if client == "claude":
            removed_scopes = [
                scope
                for scope in MCP_CLEANUP_SCOPES
                if claude.remove_claude_mcp_server(name, scope)
            ]
            claude.add_claude_http_mcp_server(name, url, client_id=http_client)
            return removed_scopes
        if client == "cursor":
            removed = cursor.write_http_mcp_server_config(name, url, client_id=http_client)
            return [MCP_USER_SCOPE] if removed else []
        if client == "codex":
            # The CLI's `mcp add --url` starts OAuth immediately. Write its TOML
            # entry so registration can finish before the user signs in.
            removed = codex.write_user_mcp_servers(
                {name: codex.managed_mcp_http_entry(url, http_client)}, {name}
            )
            return [MCP_USER_SCOPE] if removed else []

    # Every other case registers the `ug mcp-proxy ...` stdio command; the proxy
    # forwards to `url` and refreshes the token through the Databricks CLI profile.
    # Connection login uses the CLI's own registered OAuth client. Only the
    # per-client registration syntax differs. `always_load` (skills registry) is
    # a Claude-only hint to load the server's tools at session start; other
    # clients don't support it and ignore it.
    argv = build_mcp_proxy_argv(url, workspace, profile, use_pat=use_pat)
    if client == "claude":
        removed_scopes = [
            scope for scope in MCP_CLEANUP_SCOPES if claude.remove_claude_mcp_server(name, scope)
        ]
        claude.add_claude_mcp_server(name, argv, MCP_USER_SCOPE, always_load=always_load)
        return removed_scopes
    if client == "codex":
        removed = remove_codex_mcp_server(name)
        add_codex_mcp_server(name, argv)
        return [MCP_USER_SCOPE] if removed else []
    if client == "gemini":
        removed = remove_gemini_mcp_server(name)
        add_gemini_mcp_server(name, argv)
        return [MCP_USER_SCOPE] if removed else []
    if client == "opencode":
        removed = opencode.write_mcp_server_config(name, argv)
        return [MCP_USER_SCOPE] if removed else []
    if client == "kilo":
        removed = kilo.write_mcp_server_config(name, argv)
        return [MCP_USER_SCOPE] if removed else []
    if client == "copilot":
        removed = copilot.write_mcp_server_config(name, argv)
        return [MCP_USER_SCOPE] if removed else []
    if client == "cursor":
        removed = cursor.write_mcp_server_config(name, argv)
        return [MCP_USER_SCOPE] if removed else []
    if client == "genie":
        removed = genie.write_user_mcp_servers({name: genie.build_mcp_server_entry(argv)}, {name})
        return [MCP_USER_SCOPE] if removed else []
    if client == "antigravity":
        removed = antigravity.write_mcp_server_config(name, argv)
        return [MCP_USER_SCOPE] if removed else []
    raise RuntimeError(f"Unsupported MCP client '{client}'.")


def remove_client_mcp_server(client: str, name: str) -> list[str]:
    if client in CONFIG_WRITABLE_MCP_CLIENTS and not _mcp_cli_available(client):
        removed = _MCP_CLIENT_MODULES[client].write_user_mcp_servers({}, {name})
        return [MCP_USER_SCOPE] if removed else []
    if client == "claude":
        return [
            scope for scope in MCP_CLEANUP_SCOPES if claude.remove_claude_mcp_server(name, scope)
        ]
    if client == "codex":
        return [MCP_USER_SCOPE] if remove_codex_mcp_server(name) else []
    if client == "gemini":
        return [MCP_USER_SCOPE] if remove_gemini_mcp_server(name) else []
    if client == "opencode":
        return [MCP_USER_SCOPE] if opencode.remove_mcp_server_config(name) else []
    if client == "kilo":
        return [MCP_USER_SCOPE] if kilo.remove_mcp_server_config(name) else []
    if client == "copilot":
        return [MCP_USER_SCOPE] if copilot.remove_mcp_server_config(name) else []
    if client == "cursor":
        return [MCP_USER_SCOPE] if cursor.remove_mcp_server_config(name) else []
    if client == "genie":
        return [MCP_USER_SCOPE] if genie.write_user_mcp_servers({}, {name}) else []
    if client == "antigravity":
        return [MCP_USER_SCOPE] if antigravity.remove_mcp_server_config(name) else []
    raise RuntimeError(f"Unsupported MCP client '{client}'.")


class McpRevertResult(NamedTuple):
    removed: dict[str, bool]
    cleanup_failed: bool


def revert_mcp_configs(state: dict) -> McpRevertResult:
    results: dict[str, bool] = {}
    cleanup_failed = False
    delivery = load_user_mcp_delivery()
    if user_mcp_delivery_pending() or (
        delivery.workspace is not None and delivery.workspace != state_workspace_key(state)
    ):
        # A partial write or failed workspace switch may leave entries outside current state.
        stale: dict[str, set[str]] = {}
        for server in delivery.servers:
            name = _server_name(server)
            if name:
                for client in _mcp_server_clients(server):
                    if client in _MCP_CLIENT_MODULES:
                        stale.setdefault(client, set()).add(name)
        removed_by_client: dict[str, set[str]] = {}
        try:
            _batch_remove_stale_servers(
                stale, fail_closed=True, removed_by_client=removed_by_client
            )
        except RuntimeError as exc:
            print_warning(f"Could not remove prior MCP entries: {exc}")
            cleanup_failed = True
        for client, removed_names in removed_by_client.items():
            if removed_names:
                results[client] = True
    # Both the developer's own servers and any registered from the workspace's managed config, so a
    # revert leaves no ucode-added MCP server behind in an agent's config.
    all_servers = list(state.get("mcp_servers") or []) + list(
        state.get("managed_mcp_servers") or []
    )
    # One agent's unreadable config must not stop the revert of the others.
    try:
        if copilot.remove_legacy_mcp_config():
            results["copilot"] = True
    except RuntimeError as exc:
        print_warning(f"Could not remove ug's old Copilot MCP file: {exc}")
    for server in all_servers:
        name = server.get("name")
        if not isinstance(name, str) or not name:
            continue
        for client in server.get("clients") or []:
            if client not in MCP_CLIENTS:
                continue
            try:
                removed_scopes = remove_client_mcp_server(client, name)
            except RuntimeError as exc:
                display = MCP_CLIENTS[client]["display"]
                print_warning(f"Could not remove MCP server `{name}` from {display}: {exc}")
                continue
            results[client] = bool(removed_scopes) or results.get(client, False)

    return McpRevertResult(results, cleanup_failed)


def discover_mcp_service_names(
    workspace: str, profile: str | None = None, *, metadata: dict[str, dict] | None = None
) -> list[str]:
    """Curated `system.ai.*` MCP services. Empty list if discovery fails so
    callers can fall back to legacy connection discovery without surfacing
    every error to the picker.

    A rejected token is the exception: it raises :class:`AuthTokenError` so an
    expired/invalid credential surfaces loudly instead of masquerading as an empty
    workspace (AIGTWY-4843)."""
    token = get_databricks_token(workspace, profile)
    kwargs = {"metadata": metadata} if metadata is not None else {}
    names, reason = list_mcp_services(workspace, token, **kwargs)
    raise_for_invalid_access_token(workspace, reason)
    return names


def discover_all_mcp_service_names(
    workspace: str,
    profile: str | None = None,
    on_progress: Callable[[int, int, int], None] | None = None,
    on_services: Callable[[list[str]], None] | None = None,
    cancel_event: threading.Event | None = None,
    metadata: dict[str, dict] | None = None,
) -> tuple[list[str], str | None]:
    """All MCP services across every `<catalog>.<schema>` in the workspace. This
    walks the workspace (see `list_all_mcp_services`) and is the workspace-wide
    counterpart to `discover_mcp_service_names`. `on_progress` is forwarded to
    the walk for live count reporting, and `on_services` to stream newly-found
    service names into the picker as the walk progresses. Returns names and an optional
    incomplete-discovery reason."""
    token = get_databricks_token(workspace, profile)
    kwargs = {"metadata": metadata} if metadata is not None else {}
    names, reason = list_all_mcp_services(
        workspace,
        token,
        on_progress=on_progress,
        on_services=on_services,
        cancel_event=cancel_event,
        **kwargs,
    )
    raise_for_invalid_access_token(workspace, reason)
    return names, reason


def _normalize_workspace_title(text: str) -> str:
    """Collapse a Databricks workspace title to lowercase alphanumerics joined
    by single hyphens, trimmed at the edges. Output is safe to use as an MCP
    server-name token across every supported agent CLI."""
    chars: list[str] = []
    for ch in text.lower():
        if ch.isalnum():
            chars.append(ch)
        elif chars and chars[-1] != "-":
            chars.append("-")
    return "".join(chars).strip("-")


def app_mcp_servers(apps: list[dict]) -> list[dict]:
    servers: list[dict] = []
    seen_names: set[str] = set()
    for app in apps:
        app_name = app.get("name")
        app_url = app.get("url")
        if not isinstance(app_name, str) or not app_name.strip():
            continue
        if not app_name.strip().startswith("mcp-"):
            continue
        if not isinstance(app_url, str) or not app_url.strip():
            continue
        name = app_name.strip()
        server_name = f"databricks-app-{name}"
        if server_name in seen_names:
            continue
        seen_names.add(server_name)
        servers.append(
            {
                "name": server_name,
                "title": name,
                "url": f"{app_url.strip().rstrip('/')}/mcp",
            }
        )
    return sorted(servers, key=lambda server: str(server["title"]).lower())


def discover_app_mcp_servers(workspace: str, profile: str | None = None) -> list[dict]:
    return app_mcp_servers(list_databricks_apps(workspace, profile))


def _catalog_schema_server_name(prefix: str, catalog: str, schema: str, taken: set[str]) -> str:
    """Stable server name for a per-(catalog, schema) managed MCP entry.

    Prefers the lowercase alphanumeric slug; falls back to a numeric suffix on
    collision so two schemas that slug to the same value still both render."""
    slug = f"{_normalize_workspace_title(catalog)}-{_normalize_workspace_title(schema)}".strip("-")
    candidate = f"{prefix}-{slug}" if slug else prefix
    if candidate not in taken:
        return candidate
    counter = 2
    while f"{candidate}-{counter}" in taken:
        counter += 1
    return f"{candidate}-{counter}"


def _server_name(server: dict) -> str | None:
    name = server.get("name")
    return name if isinstance(name, str) and name else None


def _servers_by_name(mcp_servers: list[dict]) -> dict[str, dict]:
    servers: dict[str, dict] = {}
    for server in mcp_servers:
        name = _server_name(server)
        if name:
            servers[name] = server
    return servers


def _mcp_entry_url_host(entry: dict) -> str | None:
    """Return the host of an MCP entry's URL, or ``None`` if missing/malformed."""
    url = entry.get("url")
    if not isinstance(url, str) or not url:
        return None
    try:
        return urlparse(url).hostname
    except ValueError:
        return None


def _partition_mcp_entries_by_workspace(
    entries: list[dict], workspace: str, *, same_host_switch: bool = False
) -> tuple[list[dict], list[dict]]:
    """Split MCP entries into ones that belong to ``workspace`` and ones that don't.

    ``same_host_switch``: the entries came from another workspace on the same multi-workspace
    host, so none of them belong.
    """
    workspace_host = workspace_hostname(workspace)
    current: list[dict] = []
    foreign: list[dict] = []
    for entry in entries:
        if not same_host_switch and _mcp_entry_url_host(entry) == workspace_host:
            current.append(entry)
        else:
            foreign.append(entry)
    return current, foreign


def _mcp_entries_only_in_other_workspaces(current_workspace: str) -> dict[str, set[str]]:
    """Return clients with a user MCP entry only in another workspace, grouped by name."""
    full_state = load_full_state()
    workspaces = full_state.get("workspaces")
    if not isinstance(workspaces, dict):
        return {}

    current_pairs: set[tuple[str, str]] = set()
    current_bucket = workspaces.get(current_workspace)
    if isinstance(current_bucket, dict):
        # Include the current workspace's managed servers too — the `system.ai` default lives in
        # `managed_mcp_servers`, a separate key. Their names collide with other workspaces' managed
        # servers, and the agent config is keyed by name, so treating them as cross-workspace residue
        # would delete the current workspace's own server every run — which the managed reconcile then
        # re-adds, churning and re-warning on every `configure`.
        for key in ("mcp_servers", "managed_mcp_servers"):
            for entry in current_bucket.get(key) or []:
                name = _server_name(entry)
                if name:
                    current_pairs.update((name, client) for client in _mcp_server_clients(entry))

    external_entries: dict[str, set[str]] = {}
    for ws, bucket in workspaces.items():
        if ws == current_workspace or not isinstance(bucket, dict) or ALIAS_OF_KEY in bucket:
            continue
        for entry in bucket.get("mcp_servers") or []:
            name = _server_name(entry)
            if not name:
                continue
            for client in _mcp_server_clients(entry):
                if (name, client) not in current_pairs:
                    external_entries.setdefault(name, set()).add(client)
    return external_entries


def _server_choice(name: str, checked: bool, title: str | None = None) -> questionary.Choice:
    return questionary.Choice(
        title=title or name,
        value=name,
        checked=checked,
    )


def _add_choice(selection: str, title: str) -> questionary.Choice:
    return questionary.Choice(title=title, value=f"{MCP_ADD_PREFIX}{selection}")


def _mcp_service_choice(
    name: str,
    known_names: set[str],
    additive: bool,
    managed_names: set[str] | None = None,
    metadata: dict | None = None,
) -> CatalogChoice:
    """Picker choice for one MCP-service full name (`<catalog>.<schema>.<id>`).

    Shared by initial and streamed rows. Configured services stay visible with their
    status. In add mode they are read-only; managed services are always read-only.
    Replace mode keeps ug's own registrations checked so they can still be removed."""
    registered_as = name.replace(".", "-")
    managed = registered_as in (managed_names or set())
    configured = registered_as in known_names or managed
    status = "✓ Managed" if managed else "✓ Configured" if configured else "✗ Not configured"
    details = metadata or {}
    description = (
        picker_details(
            name,
            details.get("comment"),
            created_by=details.get("created_by"),
            create_time=details.get("create_time"),
            update_time=details.get("update_time"),
        )
        + f"\nStatus: {status}"
    )
    location, _, leaf = name.rpartition(".")
    return CatalogChoice(
        # The title is the filter corpus in table mode. Avoid a common "MCP:" prefix,
        # which would make searches such as "mcp" match every service.
        title=name,
        value=registered_as
        if configured
        else f"{MCP_ADD_PREFIX}{MCP_SERVICE_SELECTION_PREFIX}{name}",
        name=leaf,
        location=location,
        status=status,
        checked=configured and not additive and not managed,
        disabled="Managed by workspace"
        if managed
        else "Already configured"
        if configured and additive
        else None,
        description=description,
    )


def build_mcp_picker_choices(
    available_external_names: list[str],
    available_genie_servers: list[dict],
    available_app_servers: list[dict],
    original_servers: list[dict],
    available_mcp_service_names: list[str] | None = None,
    available_vector_search_servers: list[dict] | None = None,
    available_uc_functions_servers: list[dict] | None = None,
    additive: bool = False,
    managed_names: set[str] | None = None,
    service_metadata: dict[str, dict] | None = None,
) -> list[questionary.Choice | questionary.Separator]:
    original_by_name = _servers_by_name(original_servers)
    managed = managed_names or set()
    # Managed servers aren't in ug's own `mcp_servers` state, so add them here to make every
    # source's already-configured branch pick them up.
    known_names = set(original_by_name) | managed

    def known_choice(name: str, title: str | None = None) -> questionary.Choice | None:
        # The picker shows only actionable rows. A managed server is never ug's to add or remove,
        # and under `ug mcp add` an already-configured server has nothing to add — hide both.
        # Replace mode keeps ug's own as a pre-checked toggle so unchecking removes it.
        if name in managed or additive:
            return None
        return _server_choice(name, True, title)

    choices: list[questionary.Choice | questionary.Separator] = []
    displayed_names: set[str] = set()

    def push(choice: questionary.Choice | None) -> None:
        if choice is not None:
            choices.append(choice)

    # Databricks SQL is intentionally NOT offered as an up-front add-choice — we don't promote
    # it. If it's exposed as a `system.ai` MCP service it shows like any other service, and an
    # already-configured `databricks-sql` still appears (removable) via the known-server fallback
    # at the end. The `managed:sql` selection value is still resolvable for managed configs.

    for name in available_mcp_service_names or []:
        # Picker shows the dotted UC name; state/agents store the dashed form
        # (see resolver). The shared helper is also used by the background walk that
        # streams more services in, so up-front and streamed rows match exactly.
        push(
            _mcp_service_choice(
                name, known_names, additive, managed, (service_metadata or {}).get(name)
            )
        )
        displayed_names.add(name.replace(".", "-"))

    for name in available_external_names:
        display_title = f"Connection: {name}"
        if name in known_names:
            push(known_choice(name, display_title))
        else:
            choices.append(_add_choice(f"{EXTERNAL_MCP_SELECTION_PREFIX}{name}", display_title))
        displayed_names.add(name)

    for server in available_genie_servers:
        name = _server_name(server)
        title = server.get("title")
        if not name:
            continue
        display_title = f"Genie: {title}" if isinstance(title, str) and title else name
        if name in known_names:
            push(known_choice(name, display_title))
        else:
            choices.append(
                _add_choice(
                    f"{GENIE_SPACE_SELECTION_PREFIX}{name.removeprefix('databricks-genie-')}",
                    display_title,
                )
            )
        displayed_names.add(name)

    for server in available_app_servers:
        name = _server_name(server)
        title = server.get("title")
        if not name:
            continue
        display_title = f"App: {title}" if isinstance(title, str) and title else name
        if name in known_names:
            push(known_choice(name, display_title))
        else:
            choices.append(
                _add_choice(
                    f"{APP_MCP_SELECTION_PREFIX}{name.removeprefix('databricks-app-')}",
                    display_title,
                )
            )
        displayed_names.add(name)

    for server in available_vector_search_servers or []:
        name = _server_name(server)
        catalog = server.get("catalog")
        schema = server.get("schema")
        if not name or not isinstance(catalog, str) or not isinstance(schema, str):
            continue
        display_title = f"Vector Search: {catalog}.{schema}"
        if name in known_names:
            push(known_choice(name, display_title))
        else:
            choices.append(
                _add_choice(
                    f"{VECTOR_SEARCH_SELECTION_PREFIX}{catalog}.{schema}",
                    display_title,
                )
            )
        displayed_names.add(name)

    for server in available_uc_functions_servers or []:
        name = _server_name(server)
        catalog = server.get("catalog")
        schema = server.get("schema")
        if not name or not isinstance(catalog, str) or not isinstance(schema, str):
            continue
        display_title = f"UC Functions: {catalog}.{schema}"
        if name in known_names:
            push(known_choice(name, display_title))
        else:
            choices.append(
                _add_choice(
                    f"{UC_FUNCTIONS_SELECTION_PREFIX}{catalog}.{schema}",
                    display_title,
                )
            )
        displayed_names.add(name)

    for name in sorted(known_names - displayed_names):
        push(known_choice(name))
    return choices


def prompt_for_mcp_server_choices(
    available_external_names: list[str],
    available_genie_servers: list[dict],
    available_app_servers: list[dict],
    original_servers: list[dict],
    available_mcp_service_names: list[str] | None = None,
    available_vector_search_servers: list[dict] | None = None,
    available_uc_functions_servers: list[dict] | None = None,
    allow_back: bool = False,
    additive: bool = False,
    managed_names: set[str] | None = None,
    service_metadata: dict[str, dict] | None = None,
    background_loader: Callable[
        [Callable[[list[questionary.Choice]], None], threading.Event], str | None
    ]
    | None = None,
) -> list[str] | None | _Back:
    """Show the MCP server picker. Returns the list of selected values, `None`
    if cancelled (Ctrl-C), or `_BACK` if `allow_back` and the user pressed Left
    to return to the previous wizard step.

    ``additive`` (``ug mcp add``) shows configured services as read-only table rows
    instead of pre-checked, removable boxes.

    ``managed_names`` are servers managed configuration already provides; they show as
    non-toggleable in either mode, since there is nothing to add and ug can't remove them here.

    ``background_loader`` streams more choices in after the picker opens (see
    `scrolling_checkbox`) — used to load the workspace-wide MCP-service pages without
    blocking on it up front."""
    instruction = "(space toggle, ^A all, enter save, type filter, pgup/pgdn details)"
    if allow_back:
        instruction = "(space to toggle, ctrl-a all, ← back, enter to save, type to filter)"
    selection = scrolling_checkbox(
        "MCP:",
        choices=build_mcp_picker_choices(
            available_external_names,
            available_genie_servers,
            available_app_servers,
            original_servers,
            available_mcp_service_names,
            available_vector_search_servers,
            available_uc_functions_servers,
            additive=additive,
            managed_names=managed_names,
            service_metadata=service_metadata,
        ),
        style=picker_style(),
        instruction=instruction,
        allow_back=allow_back,
        background_loader=background_loader,
        show_description=True,
        table=True,
    ).ask()
    if selection is None:
        return None
    if selection is _BACK:
        return _BACK
    return [str(value) for value in selection]


def _mcp_server_clients(server: dict) -> list[str]:
    return [client for client in (server.get("clients") or []) if client in MCP_CLIENTS]


def _is_app_mcp_server(server: dict) -> bool:
    """Whether a registered server points at a Databricks app (an off-workspace ``*/mcp`` host).

    Apps are the residual ``/mcp`` URL shape — everything else ucode registers is a known
    workspace-relative path. Used to hide already-registered apps from the picker where they can't be
    published (``ucode setup``)."""
    url = server.get("url")
    if not isinstance(url, str):
        return False
    stripped = url.rstrip("/")
    known = (
        AIGW_MCP_SERVICES_SEGMENT,
        MCP_EXTERNAL_PATH,
        MCP_GENIE_PATH,
        MCP_VECTOR_SEARCH_PATH,
        MCP_FUNCTIONS_PATH,
    )
    if any(fragment in url for fragment in known):
        return False
    if stripped.endswith(MCP_SQL_PATH):
        return False
    return stripped.endswith("/mcp")


def _resolve_managed_mcp_servers(
    selector: dict,
    workspace: str,
    profile: str | None,
    clients: list[str],
    *,
    token: str | None = None,
) -> list[dict]:
    """Resolve a managed ``mcp_servers`` selector into MCP server entries for ``clients``.

    ``selector`` is the normalized ``NamesOrLocation`` (``{names?, unity_catalog_location?,
    sources?}``). The API sets exactly one; if several are present, ``sources`` wins, then
    ``unity_catalog_location``, then ``names``:

    - ``sources`` mixes exact ``<catalog>.<schema>.<service>`` names with ``<catalog>.<schema>.*``
      patterns, so one config can span several schemas (e.g. ``system.ai`` plus a team schema);
      see :func:`_resolve_managed_mcp_sources`.
    - a ``unity_catalog_location`` (deprecated) registers every MCP service under that one schema
      via :func:`_resolve_location_mcp_servers` (with no ``original_servers``);
    - ``names`` registers exactly those services, built directly (see
      :func:`_named_mcp_server_entries`).

    The managed set is tracked on its own and never entangles the developer's own servers or the
    skills connection. A malformed entry is skipped with a warning, so an admin's typo in one entry
    never blocks the developer from the valid entries.
    """
    sources = [s for s in (selector.get("sources") or []) if isinstance(s, str) and s]
    if sources:
        return _resolve_managed_mcp_sources(sources, workspace, profile, clients, token=token)
    location = selector.get("unity_catalog_location")
    if isinstance(location, str) and location:
        return _discover_managed_location(location, workspace, profile, clients, token=token)
    names = [n for n in (selector.get("names") or []) if isinstance(n, str) and n]
    return _named_mcp_server_entries(_drop_malformed_mcp_names(names), workspace, clients)


def _resolve_managed_mcp_sources(
    sources: list[str],
    workspace: str,
    profile: str | None,
    clients: list[str],
    *,
    token: str | None = None,
) -> list[dict]:
    """Resolve managed ``mcp_servers.sources`` into one deduplicated server list.

    Each ``.*`` pattern discovers its schema; each exact name is built directly. A schema that
    doesn't exist or isn't readable (HTTP 404) is skipped with a warning, so one bad entry doesn't
    drop the other schemas; if every schema is missing and no exact name remains, the first
    :class:`McpLocationNotFound` is raised so reconcile keeps the registered servers. Any other discovery failure, including a rate limit or a failed later
    page, propagates, so a partial listing never unregisters servers from a schema that only
    failed transiently. A persistent non-404 failure on one schema therefore blocks managed MCP
    setup for the run, as it does for a single ``unity_catalog_location``.
    """
    kinds = {source: mcp_source_kind(source) for source in sources}
    malformed = sorted(source for source, kind in kinds.items() if kind is None)
    if malformed:
        print_warning(
            "Skipping managed mcp_servers source(s) that aren't `<catalog>.<schema>.<service>` "
            f"or `<catalog>.<schema>.*`: {', '.join(malformed)}."
        )
    locations = sorted(
        {source[: -len(".*")] for source, kind in kinds.items() if kind == MCP_SOURCE_SCHEMA}
    )
    names = [source for source, kind in kinds.items() if kind == MCP_SOURCE_NAME]
    if locations and token is None:
        token = get_databricks_token(workspace, profile)
    working: list[dict] = []
    missing: list[McpLocationNotFound] = []
    for location in locations:
        try:
            working.extend(
                _discover_managed_location(
                    location, workspace, profile, clients, token=token, strict_listing=True
                )
            )
        except McpLocationNotFound as exc:
            missing.append(exc)
            print_warning(f"Skipping managed mcp_servers source `{location}.*`: {exc}")
    # When nothing is left, treat it like a missing single location: fail, so reconcile keeps the
    # registered servers rather than unregistering all of them.
    if missing and len(missing) == len(locations) and not names:
        raise missing[0]
    working.extend(_named_mcp_server_entries(names, workspace, clients))
    # A name can also be covered by a schema pattern; register it once. Entry names replace dots
    # with dashes, so two different services (`main.a-b.c`, `main.a.b-c`) can map to one name.
    deduped: list[dict] = []
    url_by_name: dict[str, object] = {}
    for server in working:
        name = _server_name(server)
        if name in url_by_name:
            if url_by_name[name] != server.get("url"):
                print_warning(
                    f"Skipping managed MCP service at {server.get('url')}: its entry name `{name}` "
                    "is already used by another service."
                )
            continue
        if name:
            url_by_name[name] = server.get("url")
        deduped.append(server)
    return deduped


def _discover_managed_location(
    location: str,
    workspace: str,
    profile: str | None,
    clients: list[str],
    *,
    token: str | None = None,
    strict_listing: bool = False,
) -> list[dict]:
    """Every MCP service under ``location``.

    Passes no ``original_servers``: the managed set is tracked separately from the user's servers.
    """
    kwargs: dict = {}
    if token is not None:
        kwargs["token"] = token
    if strict_listing:
        kwargs["strict_listing"] = True
    return _resolve_location_mcp_servers(workspace, profile, clients, location, [], **kwargs)


def _drop_malformed_mcp_names(names: list[str]) -> list[str]:
    """Drop entries that aren't full ``<catalog>.<schema>.<service>`` names, with one warning."""
    malformed = sorted(
        n for n in names if n.count(".") != 2 or not all(part for part in n.split("."))
    )
    if malformed:
        print_warning(
            "Skipping managed mcp_servers name(s) that aren't full "
            f"`<catalog>.<schema>.<service>` names: {', '.join(malformed)}."
        )
    return [n for n in names if n not in set(malformed)]


def _named_mcp_server_entries(names: list[str], workspace: str, clients: list[str]) -> list[dict]:
    """Proxy entries for explicit MCP service FQNs, built without discovery.

    Explicit FQNs need no runtime discovery: the proxy URL is deterministic from the name, and
    access is enforced when a tool is actually called. So build the entries directly and skip the
    per-schema ListMcpServices round-trip (and the Atlas load it drives at scale) that narrowing a
    discovered list would require. A since-removed name simply fails at call time rather than
    slowing every `ug configure`. Whole-schema selectors (a location or a ``.*`` source) are the one
    path that still discovers, since they have no explicit set to register.
    """
    working: list[dict] = []
    seen: set[str] = set()
    for full_name in sorted(set(names)):
        entry_name = full_name.replace(".", "-")
        if entry_name in seen:
            print_warning(
                f"Skipping managed MCP service `{full_name}`: its entry name `{entry_name}` is "
                "already used by another service."
            )
            continue
        seen.add(entry_name)
        working.append(
            {
                "name": entry_name,
                "url": build_mcp_service_url(workspace, full_name),
                "auth": "proxy",
                "clients": list(clients),
            }
        )
    return working


# Agents whose managed MCP goes to an OS-managed file (name -> module); drives the guard and loop.
_MANAGED_FILE_AGENTS = {"claude": claude, "codex": codex}


def _managed_file_in_scope(agent: str, managed_file_agents: set[str] | None) -> bool:
    return managed_file_agents is None or agent in managed_file_agents


class ManagedMcpNativeConflict(RuntimeError):
    """A user-only launch cannot replace a stale same-name machine MCP entry."""


def managed_mcp_servers(state: dict, agents: set[str] | None = None) -> list[dict]:
    """Every MCP server that managed config already provides, as server dicts.

    Managed servers live in two places, so both are merged here: the ``managed_mcp_servers``
    fallback state, and each agent's OS-managed file. ``agents`` narrows the result to servers
    registered for those clients.

    `ug mcp list`, `ug status`, and the `ug mcp add` picker all use this, so they can't disagree
    about what managed config provides."""
    servers: list[dict] = [
        server
        for server in (state.get("managed_mcp_servers") or [])
        if isinstance(server, dict)
        and (agents is None or any(c in agents for c in _mcp_server_clients(server)))
    ]
    for agent, module in _MANAGED_FILE_AGENTS.items():
        if agents is not None and agent not in agents:
            continue
        for name, url in module.read_managed_mcp_urls().items():
            servers.append({"name": name, "url": url, "clients": [agent]})
    return servers


def managed_mcp_server_names(state: dict, agents: set[str] | None = None) -> set[str]:
    """Registered names of the servers managed config provides (see :func:`managed_mcp_servers`)."""
    return {name for server in managed_mcp_servers(state, agents) if (name := _server_name(server))}


def _drop_managed_servers(servers: list[dict], managed_names: set[str]) -> list[dict]:
    """Drop the servers managed config already provides, and name them so the skip isn't silent.

    The non-interactive counterpart to the picker's `already configured (managed)` row. Adding one
    anyway would write a second, user-scope registration that shadows the managed one."""
    if not managed_names:
        return servers
    kept: list[dict] = []
    skipped: set[str] = set()
    for server in servers:
        name = _server_name(server)
        if name and name in managed_names:
            skipped.add(name)
        else:
            kept.append(server)
    if skipped:
        print_note(
            "Already provided by your managed configuration; skipping: "
            f"{', '.join(sorted(skipped))}."
        )
    return kept


def _servers_without_clients(servers: list[dict], drop: set[tuple[str, str]]) -> list[dict]:
    """Copy ``servers`` dropping each ``(name, client)`` in ``drop`` from that server's ``clients``.

    Keyed on ``(name, client)`` pairs so one agent can keep some servers on the fallback while others
    go to its managed file: only the servers actually delivered to the managed file are dropped, and a
    server left with no clients is omitted."""
    scoped: list[dict] = []
    for server in servers:
        name = _server_name(server)
        clients = [c for c in (server.get("clients") or []) if (name, c) not in drop]
        if clients:
            scoped.append({**server, "clients": clients})
    return scoped


def _agent_managed_file_entries(
    agent: str,
    servers: list[dict],
    workspace: str,
    profile: str | None,
    use_pat: bool,
    *,
    oauth_clients: Mapping[str, str | None] | None = None,
    login_required: Mapping[str, bool] | None = None,
    token: str | None = None,
) -> dict[str, dict]:
    """Build the OS-managed-file entry map (name -> entry) for ``agent`` from the resolved set.

    Claude and Codex get native HTTP OAuth entries for connection-backed services.
    No-login services and other URLs use the proxy. Only servers naming ``agent``
    in their ``clients`` are included.
    """
    oauth_client = None
    if agent in ("claude", "codex"):
        oauth_client = (
            oauth_clients.get(agent)
            if oauth_clients is not None
            else _oauth_http_client(agent, workspace, use_pat=use_pat)
        )
    entries: dict[str, dict] = {}
    for server in servers:
        name = _server_name(server)
        url = server.get("url")
        if not name or not isinstance(url, str) or agent not in (server.get("clients") or []):
            continue
        if agent in ("claude", "codex"):
            # Native HTTP+OAuth only for a connection-backed mcp-service; a no-login service
            # (web_search) or non-mcp-services URL stays on the stdio proxy, so both delivery
            # paths resolve identically and no-login services aren't forced into an OAuth flow.
            native_client = _native_oauth_http_entry(
                oauth_client,
                url,
                workspace,
                profile,
                login_required=login_required,
                token=token,
            )
            if native_client is None:
                if agent == "claude":
                    continue
                entries[name] = codex.managed_mcp_entry(
                    build_mcp_proxy_argv(url, workspace, profile, use_pat=use_pat)
                )
            elif agent == "claude":
                entries[name] = claude.managed_mcp_entry(url, client_id=native_client)
            else:
                entries[name] = codex.managed_mcp_http_entry(url, native_client)
    return entries


def resolve_machine_mcp_entries(
    manifest: dict,
    workspace: str,
    *,
    profile: str | None = None,
    token: str | None = None,
    use_pat: bool = False,
) -> tuple[dict[str, dict[str, dict]], set[str]]:
    """The managed config's ``mcp_servers`` as machine-wide entries, for a managed run.

    Returns ``{agent: {name: entry}}`` for Claude and Codex, and the name of every server ug
    registers for Claude, in the managed file or for each developer. A ``unity_catalog_location``
    is listed as the run's own identity (``token``, else ``profile``). Entries carry no Databricks
    CLI profile, since one machine file serves every developer and each signs in as themselves:
    Claude gets only the native HTTP entries Claude Code signs in to itself, and Codex every server
    ug registers for it. Raises ``RuntimeError`` when the servers can't be resolved.
    """
    selector = manifest.get("mcp_servers")
    if not isinstance(selector, dict) or not selector:
        return {"claude": {}, "codex": {}}, set()
    servers = _resolve_managed_mcp_servers(
        selector, workspace, profile, ["claude", "codex"], token=token
    )
    entries = {
        agent: _agent_managed_file_entries(agent, servers, workspace, None, use_pat, token=token)
        for agent in ("claude", "codex")
    }
    claude_names = {
        name
        for server in servers
        if "claude" in _mcp_server_clients(server)
        if (name := _server_name(server))
    }
    return entries, claude_names


def reconcile_managed_mcp_servers(
    managed: dict,
    agents: set[str],
    *,
    user_only: bool = False,
    launch_agent: str | None = None,
    managed_file_agents: set[str] | None = None,
) -> list[dict]:
    """Register the managed config's ``mcp_servers`` for ``agents`` and reconcile removals.

    Called from ``ug configure`` once the enabled agents are configured, or in ``user_only`` mode
    on a developer's first launch after MDM setup. Resolves the managed
    ``mcp_servers`` selector (see :func:`_resolve_managed_mcp_servers`) into server entries, then
    delivers each server through one of two mechanisms per agent:

    - **OS-managed file** (Claude ``managedMcpServers``, Codex ``[mcp_servers]``): the additive,
      admin-owned files that never touch the developer's own servers. The managed file is the source
      of truth, so ug overwrites its own entries from the freshly resolved set every run (a dropped
      server disappears, a switch to an unmanaged workspace clears them). Used when the agent
      qualifies (see :func:`claude.managed_mcp_uses_managed_file` / :func:`codex...`). Claude
      requires a published MDM policy or explicit global configure; otherwise user scope is used.
    - **User-scope registration** (today's model, diffed against ``managed_mcp_servers`` state): the
      fallback for agents that can't use the managed file this run (a non-interactive run, an old
      Claude CLI, PAT auth, or a workspace without the OAuth client), plus every non-Claude/Codex
      MCP client, which keeps its existing behavior.

    Returns the servers resolved this run. Propagates the distinct
    :class:`McpServiceListingRateLimited` when discovery is rate-limited (HTTP 429), so the caller
    can skip MCP setup for the run without treating it as a hard failure; any other discovery
    failure raises plain ``RuntimeError``. Launch handles expected discovery errors as
    best-effort, but a conflicting Codex machine entry and programming errors stop that launch.
    ``ug configure`` also fails on a denied machine-wide write
    (:class:`ManagedFileWriteUnavailable`).
    ``launch_agent`` identifies which agent must fail closed on a conflicting machine MCP entry;
    other agents can complete their own user-scope registrations while cleanup ownership stays
    pending for a later retry. ``managed_file_agents`` limits the OS-managed file writes (and the
    reads that decide delivery) to those agents, so a subset run leaves other agents' files alone;
    None writes every configured agent's file.
    """
    selector = managed.get("mcp_servers")
    selector = selector if isinstance(selector, dict) else {}
    state = load_state()
    delivery_workspace, shared_previous = load_user_mcp_delivery()
    retry_pending = user_mcp_delivery_pending()
    previous = (
        shared_previous
        if delivery_workspace is not None
        else [
            server
            for server in (state.get("managed_mcp_servers") or [])
            if isinstance(server, dict)
        ]
    )
    configured = set(configured_mcp_clients(state, available_mcp_clients()))
    for explicit_client in ("genie", "cursor"):
        if explicit_client in agents and explicit_client in (state.get("mcp_clients") or []):
            # Explicitly configured Genie/Cursor can receive user MCP entries even without the CLI on PATH.
            configured.add(explicit_client)
    scope = {agent for agent in agents if agent in configured}
    # A managed file can hold a prior workspace's entries even when the fallback state is empty, so
    # reconcile whenever claude/codex is configured (to clear on a switch), not only on selector/scope.
    if not (selector or previous or scope or (configured & _MANAGED_FILE_AGENTS.keys())):
        return []
    if scope:
        workspace, profile, clients = setup_mcp_clients(
            state,
            "Managed MCP Servers",
            agents=scope,
            action_note="Registering for",
            require_auth=not user_only,
            quiet=user_only,
            warn_missing_clients=True,
        )
        with nullcontext() if user_only else spinner("Loading workspace MCP servers..."):
            working = _resolve_managed_mcp_servers(selector, workspace, profile, clients)
    else:
        # No MCP client configured: nothing to register, but still clear what a prior configure left.
        workspace = state.get("workspace")
        if not workspace:
            return []
        profile, clients, working = state.get("profile"), [], []
    # Leave Genie One to Genie's native integration to avoid exposing its tools twice.
    # Keep the previous set intact so reconfigure removes any UG-owned duplicate.
    working = _servers_without_clients(
        working,
        {
            (name, "genie")
            for server in working
            if server.get("url") == build_mcp_service_url(workspace, "system.ai.genie_one_mcp")
            if (name := _server_name(server))
        },
    )
    delivery_key = state_workspace_key(state) or workspace
    use_pat = bool(state.get("use_pat"))

    oauth_clients = (
        {
            client: _oauth_http_client(client, workspace, use_pat=use_pat)
            for client in clients
            if client in PINNED_CIMD_CLIENT_IDS
        }
        if working
        else {}
    )
    with nullcontext() if user_only else spinner("Checking workspace MCP connections..."):
        login_required = _managed_connection_login_requirements(
            working, workspace, profile, oauth_clients
        )

    published = published_agent_config_used()
    eligible = set()
    if not user_only:
        # Claude only reads managedMcpServers from a managed policy source. A normal per-user
        # configure can write the file, but that alone does not make the entries visible to Claude.
        if (
            "claude" in scope
            and (machine_wide_only() or published)
            and claude.managed_mcp_uses_managed_file(workspace, use_pat=use_pat)
        ):
            eligible.add("claude")
        if "codex" in scope and codex.managed_mcp_uses_managed_file():
            eligible.add("codex")

    # Write each configured agent's managed file (resolved entries when eligible, else empty to clear
    # a prior run). Only a successful write counts as delivered; a failure leaves it on the fallback.
    # Tracked per (name, client) so Claude can keep native mcp-services entries here while its other
    # servers fall back to the proxy.
    delivered: set[tuple[str, str]] = set()
    deferred_managed_agents: set[str] = set()
    for agent, module in _MANAGED_FILE_AGENTS.items():
        if user_only:
            continue  # A first launch may update this user's MCP config, never MDM-owned files.
        if agent not in configured or not _managed_file_in_scope(agent, managed_file_agents):
            continue
        is_eligible = agent in eligible
        entries = (
            _agent_managed_file_entries(
                agent,
                working,
                workspace,
                profile,
                use_pat,
                oauth_clients=oauth_clients,
                login_required=login_required,
            )
            if is_eligible
            else {}
        )
        # Claude also needs every server ug registers elsewhere, so an admin MCP allowlist keeps them.
        extra = (
            {
                "also_registered": [
                    n
                    for s in working
                    if "claude" in _mcp_server_clients(s)
                    if (n := _server_name(s))
                ]
            }
            if agent == "claude"
            else {}
        )
        skips_before = len(preserve_sessions_skips())
        try:
            written = module.reconcile_managed_mcp(state, entries, **extra)
        except RuntimeError as exc:
            # `ug configure` must leave the machine-wide file correct, as for agent settings.
            if isinstance(exc, ManagedFileWriteUnavailable) and explicit_managed_writes():
                raise
            print_warning(f"Could not update {MCP_CLIENTS[agent]['display']} managed MCP: {exc}")
            written = False
        if not written and len(preserve_sessions_skips()) > skips_before:
            deferred_managed_agents.add(agent)
        if is_eligible and written:
            delivered.update((name, agent) for name in entries)

    if published or user_only:
        # A published MDM config may already have installed native entries. Codex also reads its
        # machine file without a published policy; Claude does not, so an unmarked Claude file
        # cannot suppress a user registration on launch.
        previous_user_urls = {
            (_server_name(server), client): server.get("url")
            for server in previous
            for client in _mcp_server_clients(server)
        }
        for agent, module in _MANAGED_FILE_AGENTS.items():
            if agent not in configured or not _managed_file_in_scope(agent, managed_file_agents):
                continue
            if agent == "claude" and not published:
                continue
            in_managed_file = module.read_managed_mcp_urls(delivery_key)
            for server in working:
                name = _server_name(server)
                if name is None:
                    continue
                user_entry_already_matches = previous_user_urls.get((name, agent)) == server.get(
                    "url"
                )
                owned_by_managed_file = (
                    name in in_managed_file
                    and in_managed_file[name] == server.get("url")
                    and agent in _mcp_server_clients(server)
                    and (published or not user_entry_already_matches)
                )
                if owned_by_managed_file:
                    delivered.add((name, agent))

    if machine_wide_only():
        # `ug configure --global` leaves per-user MCP registrations alone, so neither the fallback
        # nor the cleanup below runs, and the saved fallback list stays as the last run left it.
        skipped = sorted(
            {
                name
                for server in working
                if (name := _server_name(server))
                for client in _mcp_server_clients(server)
                if client in clients and (name, client) not in delivered
            }
        )
        if skipped:
            # Don't claim managed-only servers deferred by --preserve-sessions are user-only.
            user_only_skipped = [
                name
                for name in skipped
                if any(
                    client in clients
                    and client not in deferred_managed_agents
                    and (name, client) not in delivered
                    for server in working
                    if _server_name(server) == name
                    for client in _mcp_server_clients(server)
                )
            ]
            if user_only_skipped:
                print_warning(
                    "Skipped your workspace's MCP servers that can only be registered in per-user "
                    f"settings: {', '.join(user_only_skipped)}. Run `ug configure` without "
                    "--global to register them."
                )
        return working

    # Drop prior user-scope registrations for servers now on a managed file, but keep a (name,
    # client) the developer also owns in their own mcp_servers (managed precedence covers it; Codex
    # drops that copy itself when its transport differs, see codex.reconcile_managed_mcp).
    developer_owned = {
        (_server_name(server), client)
        for server in (state.get("mcp_servers") or [])
        if _server_name(server)
        for client in (server.get("clients") or [])
    }
    user_removals: dict[str, set[str]] = {agent: set() for agent in _MANAGED_FILE_AGENTS}
    for server in previous:
        name = _server_name(server)
        if not name:
            continue
        for client in server.get("clients") or []:
            if (name, client) not in delivered or (name, client) in developer_owned:
                continue
            user_removals[client].add(name)
    # User-scope path for what the managed files don't deliver, diffed so drops apply. Removals key on
    # each server's own clients, so a client that is no longer configured is still unregistered.
    previous_fallback = _servers_without_clients(previous, delivered)
    working_fallback = _servers_without_clients(working, delivered)
    ignored_user_pairs: set[tuple[str, str]] = {
        (name, agent)
        for server in (*previous_fallback, *working_fallback)
        if (name := _server_name(server))
        for agent in deferred_managed_agents
        if agent in _mcp_server_clients(server)
    }
    if user_only and "codex" in configured:
        machine_urls = codex.read_managed_mcp_urls()
        current_machine_urls = codex.read_managed_mcp_urls(delivery_key)
        conflicts = sorted(
            name
            for server in working_fallback
            if "codex" in _mcp_server_clients(server)
            if (name := _server_name(server))
            and name in machine_urls
            and current_machine_urls.get(name) != server.get("url")
        )
        if conflicts:
            resolution = (
                "Ask your administrator to update the published MDM policy."
                if published
                else "Run `ug configure` to update them before launching Codex."
            )
            message = (
                "Codex's machine-wide MCP settings conflict with this workspace for "
                f"{', '.join(conflicts)}. {resolution}"
            )
            if launch_agent is None or launch_agent == "codex":
                raise ManagedMcpNativeConflict(message)
            print_warning(message)
            ignored_user_pairs.update((name, "codex") for name in conflicts)
    apply_previous = _servers_without_clients(previous_fallback, ignored_user_pairs)
    apply_working = _servers_without_clients(working_fallback, ignored_user_pairs)
    # A client write may succeed before another client fails. Record all names and clients that
    # could exist on disk before the first write, so a workspace switch can remove either set.
    pending_by_name: dict[str, dict] = {}
    for server in (*previous, *apply_working):
        name = _server_name(server)
        if not name:
            continue
        if name not in pending_by_name:
            pending_by_name[name] = dict(server)
            pending_by_name[name]["clients"] = []
        clients_for_name = pending_by_name[name]["clients"]
        for client in _mcp_server_clients(server):
            if client not in clients_for_name:
                clients_for_name.append(client)
    save_pending_user_mcp_delivery(
        delivery_workspace or delivery_key, list(pending_by_name.values()), target=delivery_key
    )
    cleanup_failed = False
    try:
        _batch_remove_stale_servers(user_removals, fail_closed=True)
    except RuntimeError as exc:
        if user_only:
            raise
        # A regular configure can still register the other agents. Keep the pending
        # ownership record until the failed removal succeeds on a later run.
        print_warning(str(exc))
        cleanup_failed = True
    # A managed-file agent stays a fallback target only while it still has an undelivered server here
    # (e.g. a non-mcp-services Claude server on the proxy); a fully-delivered agent drops out.
    fallback_agents = {
        client
        for server in apply_working
        for client in _mcp_server_clients(server)
        if client in _MANAGED_FILE_AGENTS
    }
    fallback_clients = [c for c in clients if c not in _MANAGED_FILE_AGENTS or c in fallback_agents]
    # The managed set can register a whole `system.ai` schema, so batch every agent into one config
    # write each instead of a `claude mcp`/`codex mcp`/`gemini mcp` subprocess (or per-server file
    # write) per server. Interactive `ug mcp` commands keep the per-server path (they change few
    # servers and their output narrates each).
    batch_agents = set(fallback_clients) | {
        client
        for server in apply_previous
        for client in _mcp_server_clients(server)
        if client in _MCP_CLIENT_MODULES
    }
    skips_before_apply = len(preserve_sessions_skips())
    apply_mcp_server_changes(
        apply_previous,
        apply_working,
        fallback_clients,
        workspace,
        profile,
        use_pat=use_pat,
        batch_agents=frozenset(batch_agents),
        oauth_clients=oauth_clients,
        login_required=login_required,
        force_reapply=retry_pending or delivery_workspace != delivery_key,
    )
    deferred_user_agents = {agent for agent, _ in preserve_sessions_skips()[skips_before_apply:]}
    if deferred_user_agents:
        # Keep prior user-scope ownership for deferred agents and leave the pending delivery
        # ledger intact so the next ordinary configure applies pending additions and removals.
        retained_previous = [
            {
                **server,
                "clients": [c for c in _mcp_server_clients(server) if c in deferred_user_agents],
            }
            for server in apply_previous
            if any(c in deferred_user_agents for c in _mcp_server_clients(server))
        ]
        applied_other = _servers_without_clients(
            apply_working,
            {
                (name, client)
                for server in apply_working
                if (name := _server_name(server))
                for client in deferred_user_agents
            },
        )
        merged_state: dict[str, dict] = {}
        for server in (*applied_other, *retained_previous):
            name = _server_name(server)
            if not name:
                continue
            if name not in merged_state:
                merged_state[name] = {**server, "clients": list(_mcp_server_clients(server))}
            else:
                for client in _mcp_server_clients(server):
                    if client not in merged_state[name]["clients"]:
                        merged_state[name]["clients"].append(client)
        state["managed_mcp_servers"] = list(merged_state.values())
    else:
        state["managed_mcp_servers"] = apply_working
    save_state(state)
    if not ignored_user_pairs and not deferred_user_agents and not cleanup_failed:
        save_user_mcp_delivery(delivery_key, working_fallback)
    return working


def _resolve_mcp_selection(
    selection: str,
    workspace: str,
    available_app_servers: list[dict] | None = None,
    available_genie_servers: list[dict] | None = None,
    available_vector_search_servers: list[dict] | None = None,
    available_uc_functions_servers: list[dict] | None = None,
) -> tuple[str, str]:
    if selection.startswith(APP_MCP_SELECTION_PREFIX):
        app_name = selection.removeprefix(APP_MCP_SELECTION_PREFIX)
        if not app_name:
            raise RuntimeError("missing Databricks app name")
        server = _servers_by_name(available_app_servers or []).get(f"databricks-app-{app_name}")
        if not server:
            raise RuntimeError(f"Databricks app `{app_name}` was not in the discovered app list")
        url = server.get("url")
        if not isinstance(url, str) or not url:
            raise RuntimeError(f"Databricks app `{app_name}` has no MCP URL")
        return f"databricks-app-{app_name}", url

    if selection.startswith(GENIE_SPACE_SELECTION_PREFIX):
        suffix = selection.removeprefix(GENIE_SPACE_SELECTION_PREFIX)
        if not suffix:
            raise RuntimeError("missing Genie space id")
        server_name = f"databricks-genie-{suffix}"
        server = _servers_by_name(available_genie_servers or []).get(server_name)
        if server:
            url = server.get("url")
            if isinstance(url, str) and url:
                return server_name, url
        # Fallback for legacy picker values that carried the raw space_id.
        return server_name, f"{workspace}/api/2.0/mcp/genie/{suffix}"

    if selection.startswith(EXTERNAL_MCP_SELECTION_PREFIX):
        server_name = selection.removeprefix(EXTERNAL_MCP_SELECTION_PREFIX)
        if not server_name:
            raise RuntimeError("missing external connection name")
        return server_name, f"{workspace}/api/2.0/mcp/external/{server_name}"

    if selection.startswith(MCP_SERVICE_SELECTION_PREFIX):
        full_name = selection.removeprefix(MCP_SERVICE_SELECTION_PREFIX)
        if not full_name:
            raise RuntimeError("missing MCP service name")
        # Agent CLIs (claude/codex/gemini) reject dots in registered names.
        # URL keeps the UC `<cat>.<schema>.<id>` form; entry name uses dashes.
        return full_name.replace(".", "-"), build_mcp_service_url(workspace, full_name)

    if selection.startswith(VECTOR_SEARCH_SELECTION_PREFIX):
        return _resolve_catalog_schema_selection(
            selection.removeprefix(VECTOR_SEARCH_SELECTION_PREFIX),
            kind="vector search",
            url_path="vector-search",
            name_prefix="databricks-vector-search",
            workspace=workspace,
            available_servers=available_vector_search_servers,
        )

    if selection.startswith(UC_FUNCTIONS_SELECTION_PREFIX):
        return _resolve_catalog_schema_selection(
            selection.removeprefix(UC_FUNCTIONS_SELECTION_PREFIX),
            kind="UC functions",
            url_path="functions",
            name_prefix="databricks-functions",
            workspace=workspace,
            available_servers=available_uc_functions_servers,
        )

    if selection == SQL_MCP_VALUE:
        return "databricks-sql", f"{workspace}/api/2.0/mcp/sql"

    raise RuntimeError(f"unrecognized selection prefix in `{selection}`")


def _resolve_catalog_schema_selection(
    payload: str,
    *,
    kind: str,
    url_path: str,
    name_prefix: str,
    workspace: str,
    available_servers: list[dict] | None,
) -> tuple[str, str]:
    """Map a `catalog.schema` picker value back to the discovered server's name
    and URL, falling back to a deterministic slug when discovery has been lost
    (e.g. picker reopened on a stale workspace)."""
    if not payload or "." not in payload:
        raise RuntimeError(f"missing catalog.schema for {kind}")
    catalog, _, schema = payload.partition(".")
    if not catalog or not schema:
        raise RuntimeError(f"missing catalog.schema for {kind}")
    for server in available_servers or []:
        if server.get("catalog") == catalog and server.get("schema") == schema:
            name = _server_name(server)
            url = server.get("url")
            if name and isinstance(url, str) and url:
                return name, url
    name = _catalog_schema_server_name(name_prefix, catalog, schema, set())
    return name, f"{workspace}/api/2.0/mcp/{url_path}/{catalog}/{schema}"


def _discover_mcp_source(label: str, discover: Callable[[], list[Any]]) -> list[Any]:
    try:
        with spinner(f"Discovering {label}..."):
            return discover()
    except AuthTokenError:
        # The token itself was rejected (expired/invalid). Unlike a permission or
        # transient failure, skipping the source would hide a blocker the user must
        # fix, so let it propagate and abort with actionable re-auth guidance
        # instead of silently discovering nothing (AIGTWY-4843).
        raise
    except PermissionDeniedError:
        # Consumer-only identities lack workspace access, so this source 403s for them.
        # Skip it quietly (not as a scary warning) so setup completes (AIGTWY-4471).
        print_note(f"Skipped {label} (no workspace access).")
        return []
    except (RuntimeError, OSError) as exc:
        # Discovery is best-effort: a failure here (network timeout, transient error)
        # skips just this source so the rest of the picker still works.
        print_warning(f"Skipped {label} ({exc}).")
        return []


def _mcp_services_background_loader(
    workspace: str,
    profile: str | None,
    known_names: set[str],
    additive: bool,
    managed_names: set[str] | None = None,
) -> Callable[[Callable[[list[questionary.Choice]], None], threading.Event], str | None]:
    """Stream each page of workspace-wide MCP services into the open picker.

    The catalog/schema walk remains a fallback when the metastore listing is unavailable.
    The picker deduplicates rows already shown by the fast `system.ai` list."""

    metadata: dict[str, dict] = {}

    def loader(
        append: Callable[[list[questionary.Choice]], None], cancel_event: threading.Event
    ) -> str | None:
        def on_services(new_names: list[str]) -> None:
            append(
                [
                    _mcp_service_choice(
                        name, known_names, additive, managed_names, metadata.get(name)
                    )
                    for name in new_names
                ]
            )

        names, reason = discover_all_mcp_service_names(
            workspace,
            profile,
            on_services=on_services,
            cancel_event=cancel_event,
            metadata=metadata,
        )
        if not cancel_event.is_set() and reason not in (None, "no MCP services found"):
            detail = (
                f"Timed out after {int(_MCP_SERVICES_WALK_DEADLINE_SECONDS)}s"
                if reason == _MCP_SERVICES_WALK_TIMEOUT_REASON
                else "Discovery stopped before the full list loaded"
            )
            return (
                f"⚠️ {detail}; found {len(names)} MCP services. "
                "Use `ug mcp add --names <catalog.schema.service>` to add a known service."
            )
        return None

    return loader


def _discover_selected_mcp_sources(
    workspace: str, profile: str | None, sources: set[str]
) -> dict[str, Any]:
    """Discover the picker's sources. The picker searches a single source — MCP services — so
    this fetches the fast curated `system.ai` list synchronously (the slow workspace-wide walk
    streams in afterward via the picker's background loader). The other keys stay in the returned
    dict as empty lists so the picker call is unchanged and can still render/remove
    already-registered servers of any type."""
    services: list[str] = []
    metadata: dict[str, dict] = {}
    if MCP_SERVICES_SOURCE in sources:
        services = _discover_mcp_source(
            "MCP services",
            lambda: discover_mcp_service_names(workspace, profile, metadata=metadata),
        )
    return {
        "external": [],
        "apps": [],
        "services": services,
        "service_metadata": metadata,
        "genie": [],
        "vector_search": [],
        "uc_functions": [],
    }


# Every MCP client's module, keyed by client name — the batched-writer dispatch table (the MCP
# analogue of `configure_tool`'s per-agent `write_tool_config`). Each module exposes
# ``write_user_mcp_servers(add, remove)`` and an entry builder used by `_managed_mcp_entry`.
_MCP_CLIENT_MODULES = {
    "claude": claude,
    "codex": codex,
    "gemini": gemini,
    "copilot": copilot,
    "cursor": cursor,
    "genie": genie,
    "opencode": opencode,
    "kilo": kilo,
    "antigravity": antigravity,
}


def _managed_mcp_entry(
    client: str,
    url: str,
    workspace: str,
    profile: str | None,
    *,
    use_pat: bool,
    always_load: bool,
    http_client: str | None,
    login_required: Mapping[str, bool] | None = None,
) -> dict:
    """The user-scope config entry one MCP server registers as for ``client``, mirroring the
    delivery choice in :func:`configure_client_mcp_server` so a batched direct write matches exactly
    what the per-server CLI/config path would have registered.

    ``http_client`` is the precomputed :func:`_oauth_http_client` result for this (client,
    workspace) (or ``None``); the caller computes it once per client so the batch loop doesn't
    re-fetch authorization metadata per server. HTTP+OAuth applies here only when that client is
    set AND this server's URL is a *connection-backed* mcp-service (:func:`_native_oauth_http_entry`);
    a no-login service (e.g. web_search) or any other URL uses the stdio proxy."""
    native_client = _native_oauth_http_entry(
        http_client, url, workspace, profile, login_required=login_required
    )
    if client == "claude":
        if native_client is not None:
            return claude.managed_mcp_entry(url, client_id=native_client)
        argv = build_mcp_proxy_argv(url, workspace, profile, use_pat=use_pat)
        return claude.user_stdio_mcp_entry(argv, always_load=always_load)
    if client == "cursor" and native_client is not None:
        return cursor.build_http_mcp_server_entry(url, native_client)
    if client == "codex" and native_client is not None:
        return codex.managed_mcp_http_entry(url, native_client)
    argv = build_mcp_proxy_argv(url, workspace, profile, use_pat=use_pat)
    if client == "codex":
        return codex.managed_mcp_entry(argv)
    if client == "cursor":
        return cursor.build_mcp_server_entry(argv)
    if client == "genie":
        return genie.build_mcp_server_entry(argv)
    if client == "gemini":
        return gemini.build_mcp_server_entry(argv)
    if client == "copilot":
        return copilot.build_mcp_server_entry(argv)
    if client == "opencode":
        return opencode.build_mcp_server_entry(argv)
    if client == "kilo":
        return kilo.build_mcp_server_entry(argv)
    if client == "antigravity":
        return antigravity.build_mcp_server_entry(argv)
    raise RuntimeError(f"Unsupported MCP client '{client}'.")


def apply_mcp_server_changes(
    original_servers: list[dict],
    working_servers: list[dict],
    clients: list[str],
    workspace: str,
    profile: str | None = None,
    *,
    use_pat: bool = False,
    batch_agents: frozenset[str] = frozenset(),
    oauth_clients: Mapping[str, str | None] | None = None,
    login_required: Mapping[str, bool] | None = None,
    force_reapply: bool = False,
) -> bool:
    original_by_name = _servers_by_name(original_servers)
    working_by_name = _servers_by_name(working_servers)

    # Work runs concurrently ACROSS clients but SERIALLY within a client, since every operation for
    # one client mutates that client's single shared config and concurrent read-modify-writes would
    # clobber each other. Each per-server add/remove is a `claude mcp`/`codex mcp`/`gemini mcp`
    # subprocess (~0.3-0.8s) or its own config read-modify-write, so a large set is dozens of them
    # run serially. Agents named in ``batch_agents`` (the workspace-managed path, which can register
    # a whole `system.ai` schema) instead collapse their whole diff into ONE write each via the
    # per-agent ``write_user_mcp_servers`` (the MCP analogue of models' `write_tool_config`). Every
    # agent by default, and any agent not listed, keeps the per-server CLI/config path.
    work: dict[str, list[Callable[[], object]]] = {client: [] for client in clients}
    batched = {c for c in batch_agents if c in _MCP_CLIENT_MODULES}
    batch_add: dict[str, dict[str, dict]] = {c: {} for c in batched}
    batch_remove: dict[str, set[str]] = {c: set() for c in batched}
    # The HTTP+OAuth choice is URL-independent, so read CIMD metadata once per batched
    # client here rather than once per server inside the entry-building loop below.
    # Skip clients with no servers to register or migrate (empty/removal-only runs).
    working_clients = {
        client
        for server in working_by_name.values()
        if isinstance(server.get("url"), str) and server.get("url")
        for client in _mcp_server_clients(server)
    }
    batch_http_client = {
        c: oauth_clients[c]
        if oauth_clients is not None and c in oauth_clients
        else _oauth_http_client(c, workspace, use_pat=use_pat)
        for c in batched
        if c in clients and c in working_clients
    }
    migration_http_client: dict[str, str | None] = {}
    changed = False

    for name, server in original_by_name.items():
        if name not in working_by_name:
            for client in _mcp_server_clients(server):
                if client in batched:
                    batch_remove[client].add(name)
                else:
                    work.setdefault(client, []).append(
                        lambda c=client, n=name: remove_client_mcp_server(c, n)
                    )
            changed = True

    for name, server in working_by_name.items():
        original = original_by_name.get(name)
        if original is not None:
            for client in set(_mcp_server_clients(original)) - set(_mcp_server_clients(server)):
                if client in batched:
                    batch_remove[client].add(name)
                else:
                    work.setdefault(client, []).append(
                        lambda c=client, n=name: remove_client_mcp_server(c, n)
                    )
                changed = True
        url = server.get("url")
        if not isinstance(url, str) or not url:
            continue
        if original == server and not force_reapply:
            # The selection is unchanged, but an older ug may have left a proxy
            # or an unpinned Claude HTTP entry. Reapply only when the native CIMD
            # entry is usable and the on-disk entry differs.
            for client in clients:
                if client not in PINNED_CIMD_CLIENT_IDS or client not in _mcp_server_clients(
                    server
                ):
                    continue
                if client not in migration_http_client:
                    migration_http_client[client] = batch_http_client.get(client)
                    if client not in batched:
                        migration_http_client[client] = (
                            oauth_clients[client]
                            if oauth_clients is not None and client in oauth_clients
                            else _oauth_http_client(client, workspace, use_pat=use_pat)
                        )
                native_client = _native_oauth_http_entry(
                    migration_http_client[client],
                    url,
                    workspace,
                    profile,
                    login_required=login_required,
                )
                if native_client is None or not _needs_native_cimd_rewrite(
                    client, name, url, native_client
                ):
                    continue
                if client in batched:
                    batch_add[client][name] = _managed_mcp_entry(
                        client,
                        url,
                        workspace,
                        profile,
                        use_pat=use_pat,
                        always_load=False,
                        http_client=native_client,
                        login_required=login_required,
                    )
                else:
                    work[client].append(
                        lambda c=client, n=name, u=url: configure_client_mcp_server(
                            c, n, u, workspace, profile, use_pat=use_pat
                        )
                    )
                changed = True
            continue
        # alwaysLoad (Claude-only) keeps the skills registry's utility tools
        # discoverable without an explicit mention; other clients ignore it.
        always_load = server.get("kind") == SKILLS_MCP_KIND
        for client in clients:
            if client not in _mcp_server_clients(server):
                continue
            if client in batched:
                batch_add[client][name] = _managed_mcp_entry(
                    client,
                    url,
                    workspace,
                    profile,
                    use_pat=use_pat,
                    always_load=always_load,
                    http_client=batch_http_client[client],
                    login_required=login_required,
                )
            else:
                work[client].append(
                    lambda c=client, n=name, u=url, al=always_load: configure_client_mcp_server(
                        c, n, u, workspace, profile, use_pat=use_pat, always_load=al
                    )
                )
        changed = True

    for client in batched:
        adds, removes = batch_add[client], batch_remove[client]
        if not adds and not removes:
            continue
        module = _MCP_CLIENT_MODULES[client]
        work.setdefault(client, []).append(
            lambda m=module, a=adds, r=removes: m.write_user_mcp_servers(a, r)
        )

    _run_client_work(work)
    return changed


def clear_previous_workspace_user_mcp_servers(state: dict) -> None:
    """Remove the last workspace's user MCP entries before any launch path can use them.

    This is local cleanup: a skipped preflight or failed discovery must not retain tools from
    another workspace. Keep the delivery record unchanged when a config write fails so the next
    launch retries and the current launch can fail closed.
    """
    workspace = state_workspace_key(state)
    previous_workspace, previous = load_user_mcp_delivery()
    if workspace is None or previous_workspace is None:
        return
    if previous_workspace == workspace and pending_user_mcp_delivery_target() in (None, workspace):
        return
    clients = {
        client
        for server in previous
        for client in _mcp_server_clients(server)
        if client in _MCP_CLIENT_MODULES
    }
    apply_mcp_server_changes(
        previous,
        [],
        [],
        workspace,
        batch_agents=frozenset(clients),
    )
    # A prior failed configure can leave the delivery marker on A even after B restored a
    # same-named developer server. Put B's entry back before letting the agent launch.
    old_names = {name for server in previous if (name := _server_name(server))}
    current_names = {
        name for server in (state.get("mcp_servers") or []) if (name := _server_name(server))
    }
    if collisions := old_names & current_names:
        restore_workspace_mcp_servers(state, set(MCP_CLIENTS), only_names=collisions)
    save_user_mcp_delivery(workspace, [])


def restore_workspace_mcp_servers(
    state: dict, agents: set[str], *, only_names: set[str] | None = None
) -> None:
    """Reapply this workspace's saved user MCP entries after an explicit workspace switch."""
    workspace = state.get("workspace")
    if not workspace:
        return
    installed = set(available_mcp_clients()) & agents
    managed_names = managed_mcp_server_names(state, installed)
    servers = list(state.get("mcp_servers") or [])
    for client in sorted(installed):
        selected = [
            server
            for server in servers
            if client in _mcp_server_clients(server)
            and (name := _server_name(server))
            and (only_names is None or name in only_names)
            and name not in managed_names
        ]
        if selected:
            apply_mcp_server_changes(
                [],
                selected,
                [client],
                workspace,
                state.get("profile"),
                use_pat=bool(state.get("use_pat")),
                batch_agents=frozenset({client}),
            )


class _Counter:
    """Thread-safe monotonic counter for cross-thread progress reporting."""

    def __init__(self) -> None:
        self._value = 0
        self._lock = threading.Lock()

    def increment(self) -> None:
        with self._lock:
            self._value += 1

    def value(self) -> int:
        with self._lock:
            return self._value


def _run_client_work(work: dict[str, list[Callable[[], object]]]) -> None:
    total_ops = sum(len(ops) for ops in work.values())
    if total_ops == 0:
        return

    completed = _Counter()

    def run_client_ops(ops: list[Callable[[], object]]) -> None:
        # Serial within one client: every op mutates that client's single shared config.
        for op in ops:
            op()
            completed.increment()

    def message() -> str:
        return f"Configuring MCP servers... {completed.value()}/{total_ops}"

    with spinner(message):
        with ThreadPoolExecutor(max_workers=max(1, len(work))) as pool:
            futures = [pool.submit(run_client_ops, ops) for ops in work.values() if ops]
            # Surface the first failure (if any) once all client threads finish.
            for future in as_completed(futures):
                future.result()


def _batch_remove_stale_servers(
    batch_remove: dict[str, set[str]],
    *,
    fail_closed: bool = False,
    removed_by_client: dict[str, set[str]] | None = None,
) -> set[str]:
    """Remove ``{client: {names}}`` from each agent's user-scope config in ONE read-modify-write per
    client (the ``write_user_mcp_servers`` batched path), instead of a ``claude mcp remove`` /
    ``codex mcp remove`` subprocess per (client, name) — for Claude that was one subprocess per
    cleanup scope per name, so the ~11 servers the ``system.ai`` default registers turned a workspace
    switch into dozens of serial subprocesses and a multi-second stall. ``ug`` only ever *adds* MCP
    servers at user scope, so a user-scope removal covers everything it wrote.

    Returns the union of names that were actually present and removed from at least one client's
    config, so the caller reports only real removals — a repeat run, where the entries are already
    gone, removes nothing and stays silent. Best-effort: a client whose write fails is warned about
    and skipped so the switch still completes. Managed reconciliation fails closed so its pending
    ownership record remains available for the next retry."""
    removed: set[str] = set()
    failures: list[tuple[str, Exception]] = []
    lock = threading.Lock()

    def remove_for(client: str, names: set[str]) -> None:
        try:
            client_removed = _MCP_CLIENT_MODULES[client].write_user_mcp_servers({}, names)
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
            if fail_closed:
                with lock:
                    failures.append((client, exc))
            else:
                print_warning(
                    f"Failed to remove stale MCP entries from {MCP_CLIENTS[client]['display']}: {exc}"
                )
            return
        with lock:
            removed.update(client_removed or set())
            if removed_by_client is not None and client_removed:
                removed_by_client[client] = set(client_removed)

    work: dict[str, list[Callable[[], object]]] = {}
    for client, names in batch_remove.items():
        if names:
            work[client] = [lambda c=client, n=names: remove_for(c, n)]
    _run_client_work(work)
    if failures:
        details = "; ".join(
            f"{MCP_CLIENTS[client]['display']}: {exc}"
            for client, exc in sorted(failures, key=lambda failure: failure[0])
        )
        raise RuntimeError(f"Failed to remove stale MCP entries: {details}") from failures[0][1]
    return removed


def purge_cross_workspace_mcp_residue(
    state: dict, workspace: str, *, same_host_switch: bool = False
) -> None:
    if machine_wide_only():
        # `ug configure --global` leaves per-user MCP registrations, and their saved records, alone;
        # the next run without --global purges them.
        return
    installed = set(available_mcp_clients())
    # Collect every removal as {client: {names}} and apply it as one batched write per client below,
    # rather than a CLI/config removal per server (see `_batch_remove_stale_servers`).
    batch_remove: dict[str, set[str]] = {}

    def queue_removal(client: str, name: str) -> None:
        if client in installed and client in _MCP_CLIENT_MODULES:
            batch_remove.setdefault(client, set()).add(name)

    raw_mcp_servers = list(state.get("mcp_servers") or [])
    current_mcp_servers, foreign_mcp_servers = _partition_mcp_entries_by_workspace(
        raw_mcp_servers, workspace, same_host_switch=same_host_switch
    )
    foreign_names = {name for server in foreign_mcp_servers if (name := _server_name(server))}
    if foreign_mcp_servers:
        display_names = ", ".join(
            (_server_name(server) or "(unnamed)") for server in foreign_mcp_servers
        )
        noun = "entry" if len(foreign_mcp_servers) == 1 else "entries"
        print_warning(
            f"Dropping {len(foreign_mcp_servers)} stale MCP {noun} "
            f"not bound to this workspace: {display_names}."
        )
        for server in foreign_mcp_servers:
            name = _server_name(server)
            if not name:
                continue
            for client in server.get("clients") or []:
                queue_removal(client, name)
        state["mcp_servers"] = current_mcp_servers
        save_state(state)

    other_ws_mcps = _mcp_entries_only_in_other_workspaces(state_workspace_key(state) or workspace)
    for name, clients in other_ws_mcps.items():
        for client in clients:
            queue_removal(client, name)

    removed = _batch_remove_stale_servers(batch_remove) if batch_remove else set()

    # Report only entries that were actually in an agent's config and came from another workspace
    # (the foreign block above announced its own removals). A repeat configure finds the same records
    # but removes nothing, so this stays silent instead of re-printing the warning every run.
    reported = sorted((set(other_ws_mcps) & removed) - foreign_names)
    if reported:
        noun = "entry" if len(reported) == 1 else "entries"
        print_warning(
            f"Removed {len(reported)} MCP {noun} left over from "
            f"previously-configured workspaces: {', '.join(reported)}."
        )


def _skills_entries(servers: list[dict]) -> list[dict]:
    return [s for s in servers if s.get("kind") == SKILLS_MCP_KIND]


class McpLocationNotFound(RuntimeError):
    """MCP-service discovery found no such schema, or no USE permission on it (HTTP 404).

    A ``RuntimeError`` subtype: a single-location configure fails on it, while a multi-schema
    ``sources`` resolve skips just that schema.
    """


class McpServiceListingRateLimited(RuntimeError):
    """MCP-service discovery (`ListMcpServices`) was rate-limited (HTTP 429).

    A distinct ``RuntimeError`` subtype so the managed reconcile path can skip MCP setup for this
    run gracefully — an info note, no config change — rather than surfacing a hard failure. A
    transient 429 (e.g. many clients calling `ug configure` at once) must not break configure or
    unregister already-configured servers; the next `ug configure` retries."""

    def __init__(self, location: str) -> None:
        self.location = location
        super().__init__(
            f"MCP service discovery for `{location}` was rate-limited (HTTP 429); try again shortly."
        )


def _resolve_location_mcp_servers(
    workspace: str,
    profile: str | None,
    clients: list[str],
    location: str,
    original_servers: list[dict],
    services: set[str] | None = None,
    *,
    token: str | None = None,
    strict_listing: bool = False,
) -> list[dict]:
    """Build the desired MCP server list for ``--location <cat>.<schema>``.

    Strict replacement for mcp-services: the returned list is exactly the ones
    discovered at ``location`` (any previously-registered mcp-service outside it
    is removed by ``apply_mcp_server_changes``), plus any existing skills
    connection, preserved untouched. Raises the distinct
    :class:`McpServiceListingRateLimited` when discovery is rate-limited (HTTP 429) so callers can
    skip gracefully, :class:`McpLocationNotFound` (a ``RuntimeError``) for an invalid location
    (HTTP 404 from the listing API), and plain ``RuntimeError`` for any other listing failure.

    ``strict_listing`` fails on any incomplete listing (see ``list_mcp_services(strict=True)``)
    instead of returning the pages that succeeded.

    When ``services`` is given, the discovered set is narrowed to exactly that
    subset (matched by full name like ``system.ai.github`` or bare short name
    like ``github``); names not found at ``location`` are skipped with a
    warning rather than failing, so a saved selection that references a
    since-removed service still configures the rest. An empty set selects
    nothing (every previously-registered service in the location is removed).
    ``None`` keeps the whole schema."""
    if location.count(".") != 1 or not all(part.strip() for part in location.split(".")):
        raise RuntimeError(f"--location must be `<catalog>.<schema>`, got `{location}`.")

    token = token if token is not None else get_databricks_token(workspace, profile)
    with spinner(f"Discovering MCP services in {location}..."):
        if strict_listing:
            names, reason = list_mcp_services(workspace, token, parent=location, strict=True)
        else:
            names, reason = list_mcp_services(workspace, token, parent=location)

    if reason and reason.startswith("HTTP 404"):
        raise McpLocationNotFound(
            f"Invalid location: `{location}` is not a valid Unity Catalog schema "
            "in this workspace (or you lack USE permission on it)."
        )
    if reason and reason.removeprefix(INCOMPLETE_LISTING_PREFIX).startswith("HTTP 429"):
        # A transient rate-limit must not break `ug configure` or unregister already-configured
        # servers. Raise a distinct type so the managed path skips MCP setup this run with an info
        # note (leaving existing servers untouched) and retries on the next configure.
        raise McpServiceListingRateLimited(location)
    if reason:
        raise RuntimeError(f"Failed to list MCP services at `{location}`: {reason}")
    if not names:
        print_note(f"No MCP services exist at `{location}`.")

    if services is not None:
        discovered_full = set(names)
        discovered_short = {full_name.split(".")[-1] for full_name in names}
        unknown = services - discovered_full - discovered_short
        if unknown:
            print_warning(
                f"Ignoring requested MCP services not found in `{location}`: "
                f"{', '.join(sorted(unknown))}."
            )
        names = [
            full_name
            for full_name in names
            if full_name in services or full_name.split(".")[-1] in services
        ]

    original_by_name = _servers_by_name(original_servers)
    working_servers: list[dict] = []
    for full_name in names:
        entry_name = full_name.replace(".", "-")
        original = original_by_name.get(entry_name)
        original_clients = list((original or {}).get("clients") or [])
        merged_clients = original_clients + [c for c in clients if c not in original_clients]
        candidate = {
            "name": entry_name,
            "url": build_mcp_service_url(workspace, full_name),
            "auth": "proxy",
            "clients": merged_clients,
        }
        if original is not None and original == candidate:
            working_servers.append(original.copy())
        else:
            working_servers.append(candidate)
    return [*working_servers, *_skills_entries(original_servers)]


# The interactive picker searches a single source: MCP services (the `/ai-gateway/mcp-services/`
# path), the one source a consumer-only identity can reach. The V2 Unity Gateway sources — external
# connections, Databricks apps, Genie spaces, Vector Search, and UC functions, all served under
# `/api/2.0/mcp/*` — aren't offered in the picker because consumer entitlements don't grant access
# to them; workspace users add one non-interactively with a typed `--names` selector (see
# `V2_MCP_SELECTOR_PREFIXES` and `_configure_v2_mcp_selectors`). Since there's a single source,
# there is no "choose sources" wizard step.
MCP_SERVICES_SOURCE = "mcp-services"

# Typed `--names` selectors that name a V2 Unity Gateway MCP server directly, e.g.
# `vector-search:main.docs` or `uc-functions:main.tools`. These bypass the interactive
# picker (which no longer offers V2 sources) so workspace users can still add them on
# request; a consumer-only identity is blocked with a clear error before registering.
V2_MCP_SELECTOR_PREFIXES = (
    VECTOR_SEARCH_SELECTION_PREFIX,
    UC_FUNCTIONS_SELECTION_PREFIX,
    EXTERNAL_MCP_SELECTION_PREFIX,
    GENIE_SPACE_SELECTION_PREFIX,
    APP_MCP_SELECTION_PREFIX,
)


def _is_v2_mcp_selector(service: str) -> bool:
    """Whether a `--names` entry is a typed V2 MCP selector (see `V2_MCP_SELECTOR_PREFIXES`)."""
    return service.startswith(V2_MCP_SELECTOR_PREFIXES)


def setup_mcp_clients(
    state: dict,
    section: str,
    *,
    require_auth: bool = True,
    action_note: str = "Configuring for",
    agents: set[str] | None = None,
    quiet: bool = False,
    purge_foreign: bool = True,
    warn_missing_clients: bool | None = None,
) -> tuple[str, str | None, list[str]]:
    """Validate the workspace, resolve configured MCP clients, and prepare auth.

    Returns ``(workspace, profile, clients)`` and prints the section header, the
    ``action_note`` line, and a warning per configured-but-uninstalled client.

    ``require_auth`` forces a Databricks login (needed to register a server); the
    removal path passes ``False`` since unregistering a server is purely local and
    should work even when the workspace token has expired.

    ``agents`` (from ``--agents``) scopes the returned clients to that subset of
    the configured MCP clients, so the operation touches only those agents instead
    of every configured one. Requested agents that aren't configured/installed
    raise a clear error.

    ``quiet`` suppresses the section header and the ``action_note`` line so a repeat,
    no-op registration prints nothing; the missing-client warnings are kept.
    """
    workspace = state.get("workspace")
    if not workspace:
        raise RuntimeError("Workspace is not configured. Run `ug configure` first.")

    if purge_foreign:
        purge_cross_workspace_mcp_residue(state, workspace)

    installed_clients = available_mcp_clients()
    explicit_direct = (
        set(state.get("mcp_clients") or [])
        & (agents or set())
        & (CONFIG_WRITABLE_MCP_CLIENTS.keys() | {"cursor"})
    )
    if not installed_clients and not explicit_direct:
        raise RuntimeError(
            "No supported MCP clients are available. Install a client CLI or select "
            "Claude Code, Codex, Gemini, or Genie Code with `ug mcp add --agents`."
        )
    clients = configured_mcp_clients(state, installed_clients)
    clients.extend(
        client for client in MCP_CLIENTS if client in explicit_direct and client not in clients
    )
    if agents is not None:
        missing = sorted(a for a in agents if a not in clients)
        if missing:
            raise RuntimeError(
                f"Requested agent(s) not configured for MCP: {', '.join(missing)}. "
                f"Configure them first with `ug configure --agents {','.join(missing)}`."
            )
        clients = [client for client in clients if client in agents]
    if not clients:
        raise RuntimeError(
            "No configured MCP-capable coding agents are installed. Run `ug configure` "
            "for Codex, Claude, Gemini, OpenCode, or GitHub Copilot CLI first."
        )
    configured_tools = set(state.get("available_tools") or [])
    installed_set = set(installed_clients) | explicit_direct
    # When `--agents` scopes the run, unrequested tools were intentionally excluded. Callers that
    # pass an inferred scope without `--agents` (e.g. `mcp add --workspace X` or managed MCP sync)
    # opt back in, while installed-but-out-of-scope tools are never reported as uninstalled.
    should_warn_missing = agents is None if warn_missing_clients is None else warn_missing_clients
    missing_clients = (
        [
            client
            for client in MCP_CLIENTS
            if client in configured_tools and client not in clients and client not in installed_set
        ]
        if should_warn_missing
        else []
    )

    profile = state.get("profile")
    if require_auth:
        apply_pat_environment(state)
        ensure_databricks_auth(workspace, profile)

    if not quiet:
        print_section(section)
        client_names = ", ".join(str(MCP_CLIENTS[client]["display"]) for client in clients)
        print_note(f"{action_note}: {client_names}")
    for client in missing_clients:
        print_warning(
            f"{MCP_CLIENTS[client]['display']} is configured in ug but not installed; "
            "skipping MCP config."
        )
    return workspace, profile, clients


def _warn_broken_mcp_service_connections(
    workspace: str, profile: str | None, servers: list[dict], original_servers: list[dict]
) -> None:
    """Warn about newly added mcp-services whose source connection is deleted or broken.

    Advisory only: the services stay registered, since the user asked for them and the
    connection can be fixed later."""
    already_registered = {server.get("url") for server in original_servers}
    connections = sorted(
        {
            connection
            for server in servers
            if isinstance(url := server.get("url"), str)
            and url not in already_registered
            and (connection := connection_from_url(url))
        }
    )
    if not connections:
        return
    try:
        token = get_databricks_token(workspace, profile)
    except RuntimeError:
        print_note(f"Couldn't check the connection status of: {', '.join(connections)}.")
        return

    def lookup(name: str) -> McpConnectionCheck:
        return mcp_service_connection_problem(workspace, token, name)

    with spinner("Checking MCP service connections..."):
        with ThreadPoolExecutor(max_workers=min(8, len(connections))) as pool:
            results = list(pool.map(lookup, connections))
    unchecked: list[str] = []
    for name, check in zip(connections, results, strict=True):
        if check.problem:
            print_warning(
                f"MCP service `{name}`: {check.problem}; its tools may fail until the "
                "connection is fixed."
            )
        elif check.lookup_error:
            unchecked.append(name)
    if unchecked:
        print_note(f"Couldn't check the connection status of: {', '.join(unchecked)}.")


def _union_missing(base: list[dict], selected: list[dict]) -> list[dict]:
    """Return ``selected`` followed by every ``base`` server whose name isn't
    already in it. Used by ``ucode mcp add`` so registering new servers never
    removes ones that are already configured (append semantics)."""
    have = _servers_by_name(selected)
    extra = [s for s in base if (_server_name(s) or "") not in have]
    return [*selected, *extra]


def add_mcp_command(
    location: str | None = None,
    services: set[str] | None = None,
    agents: set[str] | None = None,
    *,
    warn_missing_clients: bool | None = None,
) -> int:
    """`ucode mcp add`: register Databricks MCP servers WITHOUT removing any that
    are already configured.

    Runs the same discovery — the interactive picker, or the non-interactive
    `--location`/`--names` paths — as the shared configure flow, but is purely additive: it
    never removes servers outside the selection (use `ucode mcp remove` for that).

    ``agents`` scopes the registration to that subset of configured MCP clients
    (the agents must already be configured — the `--agents` CLI option sets up any
    that aren't before calling this)."""
    if services is not None and not services:
        # An empty `--names` selects nothing. In replace mode that means
        # "remove all"; for the additive `add` there is simply nothing to register,
        # so it's a no-op (and doesn't need --location the way a real subset does).
        print_note("No MCP services given to add (empty --names); nothing to do.")
        return 0
    return configure_mcp_command(
        location=location,
        services=services,
        append=True,
        agents=agents,
        warn_missing_clients=warn_missing_clients,
    )


def _configure_v2_mcp_selectors(
    selectors: list[str],
    *,
    append: bool,
    agents: set[str] | None,
    warn_missing_clients: bool | None = None,
) -> int:
    """Non-interactive add for V2 Unity Gateway MCP servers named by typed `--names`
    selectors (`vector-search:`/`uc-functions:`/`external:`/`genie-space:`/`app:`).

    The interactive picker no longer offers these sources; this is how a workspace user adds one
    on request. These require workspace access, which consumer-only identities lack — but that's
    enforced upstream at the Unity Gateway (which ucode already hits during model setup), not here:
    the listing calls this uses don't reliably signal consumer access (see `PermissionDeniedError`).
    Registration mirrors the interactive add path: additive under ``append`` (`ucode mcp add`),
    replacing unselected names otherwise. A selected name keeps registrations on other agents;
    the skills connection is always preserved."""
    state = load_state()
    workspace, profile, clients = setup_mcp_clients(
        state,
        "Add MCP Servers" if append else "MCP Servers",
        agents=agents,
        purge_foreign=not append,
        warn_missing_clients=warn_missing_clients,
    )

    # `app:` selectors need the app's off-workspace URL, which only discovery knows. A 403 here
    # means the caller can't list apps (no workspace access, or no apps permission).
    available_app_servers: list[dict] = []
    if any(s.startswith(APP_MCP_SELECTION_PREFIX) for s in selectors):
        try:
            available_app_servers = discover_app_mcp_servers(workspace, profile)
        except PermissionDeniedError as exc:
            raise RuntimeError(
                f"{exc} This needs workspace access to the Databricks apps listing; ask a "
                "workspace admin if you're missing it."
            ) from exc

    original_mcp_servers: list[dict] = list(state.get("mcp_servers") or [])
    skills_servers = _skills_entries(original_mcp_servers)
    picker_servers = [s for s in original_mcp_servers if s.get("kind") != SKILLS_MCP_KIND]
    original_by_name = _servers_by_name(picker_servers)

    managed_names = managed_mcp_server_names(state, set(clients))
    working_mcp_servers: list[dict] = list(skills_servers)
    working_names: set[str] = set()
    skipped_managed: set[str] = set()
    for selection in selectors:
        entry_name, url = _resolve_mcp_selection(selection, workspace, available_app_servers)
        if entry_name in working_names:
            continue
        if entry_name in managed_names:
            skipped_managed.add(entry_name)
            continue
        selected_clients = list(clients)
        if (original := original_by_name.get(entry_name)) is not None:
            selected_clients = list(dict.fromkeys([*_mcp_server_clients(original), *clients]))
        working_mcp_servers.append(
            {"name": entry_name, "url": url, "auth": "proxy", "clients": selected_clients}
        )
        working_names.add(entry_name)
    if skipped_managed:
        print_note(
            "Already provided by your managed configuration; skipping: "
            f"{', '.join(sorted(skipped_managed))}."
        )

    if append:
        working_mcp_servers = _union_missing(original_mcp_servers, working_mcp_servers)

    changed = apply_mcp_server_changes(
        original_mcp_servers,
        working_mcp_servers,
        clients,
        workspace,
        profile,
        use_pat=bool(state.get("use_pat")),
    )
    if changed or original_mcp_servers != working_mcp_servers:
        state["mcp_servers"] = working_mcp_servers
        save_state(state)
        added = sorted(working_names - set(original_by_name))
        removed = [] if append else sorted(set(original_by_name) - working_names)
        print_success(_mcp_change_summary(added, removed, clients))
    return 0


def configure_mcp_command(
    location: str | None = None,
    services: set[str] | None = None,
    *,
    exclude_sources: set[str] | None = None,
    append: bool = False,
    agents: set[str] | None = None,
    warn_missing_clients: bool | None = None,
) -> int:
    """Interactive MCP picker. ``exclude_sources`` hides search sources the caller can't use —
    `ucode setup` passes ``{"apps"}`` because a managed config can't carry an app's off-workspace
    host, so an app picked here would be silently dropped from the published config.

    ``append`` (used by `ucode mcp add`) makes the command purely additive: the
    final server list is unioned with the already-configured servers, so nothing
    outside the current selection is removed. ``agents`` scopes the operation to
    that subset of configured MCP clients."""
    if services is not None:
        # A typed V2 MCP selector (`vector-search:main.docs`, `uc-functions:main.tools`,
        # `external:conn`, `genie-space:<id>`, `app:<name>`) names a server the picker no
        # longer offers. Route it through the dedicated non-interactive path so workspace
        # users can still add it on request; consumer-only identities are blocked there.
        v2_selectors = sorted(s for s in services if _is_v2_mcp_selector(s))
        if v2_selectors:
            other = sorted(s for s in services if not _is_v2_mcp_selector(s))
            if other or location is not None:
                raise RuntimeError(
                    "V2 MCP selectors (vector-search:/uc-functions:/external:/genie-space:/app:) "
                    "can't be combined with --location or plain MCP-service names in one call; add "
                    "them in a separate command."
                )
            return _configure_v2_mcp_selectors(
                v2_selectors,
                append=append,
                agents=agents,
                warn_missing_clients=warn_missing_clients,
            )
    if services is not None and location is None:
        # `--names` works standalone with full names (`system.ai.github`): the
        # `<catalog>.<schema>` to configure is derived from them. Bare short names
        # (`github`) can't be located without `--location`.
        schemas = {".".join(s.split(".")[:2]) for s in services if s.count(".") >= 2}
        bare = sorted(s for s in services if s.count(".") < 2)
        if bare:
            raise RuntimeError(
                "--names short names need --location (or pass full names like "
                f"`system.ai.<name>`): {', '.join(bare)}"
            )
        if len(schemas) != 1:
            raise RuntimeError(
                "--names without --location must all share one `<catalog>.<schema>` "
                f"(got: {', '.join(sorted(schemas)) or 'none'}); pass --location instead."
            )
        location = next(iter(schemas))
    state = load_state()
    workspace, profile, clients = setup_mcp_clients(
        state,
        "Add MCP Servers" if append else "MCP Servers",
        agents=agents,
        purge_foreign=not append,
        warn_missing_clients=warn_missing_clients,
    )

    managed_names = managed_mcp_server_names(state, set(clients))

    original_mcp_servers_for_location: list[dict] = list(state.get("mcp_servers") or [])
    if location is not None:
        working_mcp_servers = _resolve_location_mcp_servers(
            workspace, profile, clients, location, original_mcp_servers_for_location, services
        )
        working_mcp_servers = _drop_managed_servers(working_mcp_servers, managed_names)
        if append:
            working_mcp_servers = _union_missing(
                original_mcp_servers_for_location, working_mcp_servers
            )
        changed = apply_mcp_server_changes(
            original_mcp_servers_for_location,
            working_mcp_servers,
            clients,
            workspace,
            profile,
            use_pat=bool(state.get("use_pat")),
            batch_agents=frozenset({"claude"})
            if services
            and state.get("use_pat")
            and not original_mcp_servers_for_location
            and "claude" in clients
            and claude.can_batch_initial_mcp_registration()
            else frozenset(),
        )
        if changed or original_mcp_servers_for_location != working_mcp_servers:
            state["mcp_servers"] = working_mcp_servers
            save_state(state)
            print_success("Saved")
        _warn_broken_mcp_service_connections(
            workspace,
            profile,
            working_mcp_servers,
            original_mcp_servers_for_location,
        )
        return 0

    excluded_sources = exclude_sources or set()
    original_mcp_servers: list[dict] = list(state.get("mcp_servers") or [])
    # Skills connections are managed by the `ug skills` commands, so keep them out of
    # the picker and carry them through untouched.
    skills_servers = _skills_entries(original_mcp_servers)
    picker_servers = [s for s in original_mcp_servers if s.get("kind") != SKILLS_MCP_KIND]
    # Drop already-registered servers from an excluded source too (e.g. a previously-added app under
    # `ucode setup`), so the picker never shows a server the caller couldn't re-add.
    if "apps" in excluded_sources:
        picker_servers = [s for s in picker_servers if not _is_app_mcp_server(s)]
    original_by_name = _servers_by_name(picker_servers)

    # Single source (MCP services), so there's no "choose sources" step — discover the fast
    # `system.ai` list, show the picker immediately, and let workspace-wide pages stream in
    # behind it via the background loader so the picker never blocks on it.
    discovered = _discover_selected_mcp_sources(workspace, profile, {MCP_SERVICES_SOURCE})
    services_loader = _mcp_services_background_loader(
        workspace,
        profile,
        set(original_by_name) | managed_names,
        additive=append,
        managed_names=managed_names,
    )
    selections = prompt_for_mcp_server_choices(
        discovered["external"],
        discovered["genie"],
        discovered["apps"],
        picker_servers,
        discovered["services"],
        discovered["vector_search"],
        discovered["uc_functions"],
        additive=append,
        managed_names=managed_names,
        background_loader=services_loader,
        service_metadata=discovered.get("service_metadata"),
    )
    if selections is None or isinstance(selections, _Back):
        # No back-navigation without the source step; `_Back` can't occur, but keep the guard
        # so the type narrows to a selection list below.
        return 0

    available_app_mcp_servers = discovered["apps"]
    available_genie_mcp_servers = discovered["genie"]
    available_vector_search_servers = discovered["vector_search"]
    available_uc_functions_servers = discovered["uc_functions"]

    working_mcp_servers: list[dict] = list(skills_servers)
    working_names: set[str] = set()
    add_selections: list[str] = []
    for selection in selections:
        if selection.startswith(MCP_ADD_PREFIX):
            add_selections.append(selection.removeprefix(MCP_ADD_PREFIX))
            continue
        original = original_by_name.get(selection)
        if original and selection not in working_names:
            working_mcp_servers.append(original.copy())
            working_names.add(selection)

    for selection in add_selections:
        try:
            entry_name, url = _resolve_mcp_selection(
                selection,
                workspace,
                available_app_mcp_servers,
                available_genie_mcp_servers,
                available_vector_search_servers,
                available_uc_functions_servers,
            )
        except RuntimeError as exc:
            print_warning(f"Skipped MCP selection `{selection}`: {exc}.")
            continue
        if entry_name in working_names:
            continue
        working_mcp_servers.append(
            {
                "name": entry_name,
                "url": url,
                "auth": "proxy",
                "clients": clients,
            }
        )
        working_names.add(entry_name)

    if append:
        working_mcp_servers = _union_missing(original_mcp_servers, working_mcp_servers)

    changed = apply_mcp_server_changes(
        original_mcp_servers,
        working_mcp_servers,
        clients,
        workspace,
        profile,
        use_pat=bool(state.get("use_pat")),
    )
    if changed or original_mcp_servers != working_mcp_servers:
        state["mcp_servers"] = working_mcp_servers
        save_state(state)
        added = sorted(working_names - set(original_by_name))
        # `add` never removes; the union above re-keeps unselected servers.
        removed = [] if append else sorted(set(original_by_name) - working_names)
        print_success(_mcp_change_summary(added, removed, clients))
    elif not selections and not original_mcp_servers:
        # User submitted the picker without toggling anything --> make it clear nothing was selected
        print_note("No MCP servers selected. Press space to toggle an item, then enter to save.")
    _warn_broken_mcp_service_connections(
        workspace, profile, working_mcp_servers, original_mcp_servers
    )
    return 0


def _mcp_change_summary(added: list[str], removed: list[str], clients: list[str]) -> str:
    """Human-readable one-liner describing what the MCP add/replace flow just saved, e.g.
    `Added 2, removed 1 MCP server across Claude Code, Codex`. Falls back to a
    plain `Saved` when only client bindings changed (no add/remove)."""
    client_names = ", ".join(str(MCP_CLIENTS[c]["display"]) for c in clients if c in MCP_CLIENTS)
    parts: list[str] = []
    if added:
        parts.append(f"added {len(added)}")
    if removed:
        parts.append(f"removed {len(removed)}")
    if not parts:
        return "Saved"
    total = len(added) + len(removed)
    noun = "MCP server" if total == 1 else "MCP servers"
    summary = ", ".join(parts).capitalize()
    return f"{summary} {noun} across {client_names}" if client_names else f"{summary} {noun}"


def _prompt_for_mcp_removal(servers: list[dict]) -> list[str] | None:
    """Checklist of already-configured MCP servers to remove. Each item shows the
    registered name and the tools it's currently on. Returns the selected server
    names, ``None`` if cancelled (Ctrl-C), or ``[]`` if nothing was checked."""
    choices: list[questionary.Choice | questionary.Separator] = []
    for server in servers:
        name = _server_name(server)
        if not name:
            continue
        on_clients = [str(MCP_CLIENTS[c]["display"]) for c in _mcp_server_clients(server)]
        title = f"{name} ({', '.join(on_clients)})" if on_clients else name
        choices.append(questionary.Choice(title=title, value=name, checked=False))
    if not choices:
        return []
    selection = scrolling_checkbox(
        "Remove MCP:",
        choices=choices,
        style=picker_style(),
        instruction="(space to toggle, ctrl-a all, enter to remove, type to filter)",
    ).ask()
    if selection is None:
        return None
    return [str(value) for value in selection]


def remove_mcp_command(agents: set[str] | None = None) -> int:
    """`ucode mcp remove`: interactively unregister configured MCP servers.

    Shows the servers currently configured (skills connections excluded — they're
    owned by the `ug skills` commands) and removes the ones you select. It never adds or
    reconfigures anything, and needs no Databricks auth.

    Without ``agents``, a selected server is removed from every coding tool it's
    registered on. With ``agents`` (from ``--agents``), removal is scoped to those
    agents: a server registered on several agents is unregistered only from the
    named ones and kept on the rest; only servers registered on a named agent are
    offered."""
    state = load_state()
    workspace, profile, clients = setup_mcp_clients(
        state, "Remove MCP Servers", require_auth=False, action_note="Removing from", agents=agents
    )

    original_mcp_servers = list(state.get("mcp_servers") or [])
    removable = [
        s
        for s in original_mcp_servers
        if s.get("kind") != SKILLS_MCP_KIND
        and (agents is None or bool(set(_mcp_server_clients(s)) & agents))
    ]
    if not removable:
        scope = "" if agents is None else f" for {', '.join(sorted(agents))}"
        print_note(f"No MCP servers are configured to remove{scope}.")
        return 0

    selection = _prompt_for_mcp_removal(removable)
    if selection is None:
        return 0
    if not selection:
        print_note("No MCP servers selected.")
        return 0
    remove_names = set(selection)

    # Present each removed server to `apply_mcp_server_changes` with its client list
    # narrowed to just the agents we're removing from (all recorded clients when
    # `agents` is None), and drop it from the working list — so the machinery
    # unregisters it from exactly those agents and no others.
    removal_view: list[dict] = []
    for server in original_mcp_servers:
        name = _server_name(server)
        if name not in remove_names:
            continue
        recorded = _mcp_server_clients(server)
        targets = recorded if agents is None else [c for c in recorded if c in agents]
        if targets:
            removal_view.append({**server, "clients": targets})
    changed = apply_mcp_server_changes(
        removal_view, [], clients, workspace, profile, use_pat=bool(state.get("use_pat"))
    )

    # Update saved state: drop a fully-removed server, or keep it with the named
    # agents stripped from its client list when the removal was agent-scoped.
    new_servers: list[dict] = []
    for server in original_mcp_servers:
        name = _server_name(server)
        if name not in remove_names:
            new_servers.append(server)
            continue
        remaining = (
            [] if agents is None else [c for c in (server.get("clients") or []) if c not in agents]
        )
        if remaining:
            new_servers.append({**server, "clients": remaining})

    if changed or new_servers != original_mcp_servers:
        state["mcp_servers"] = new_servers
        save_state(state)
        print_success(_mcp_change_summary([], sorted(remove_names), clients))
    return 0


# ---------------------------------------------------------------------------
# `ug mcp list`: configured MCP servers + their live per-agent connection status
# ---------------------------------------------------------------------------

# Per-(server, agent) live states surfaced by `ug mcp list`. Every agent's `mcp list`
# health-checks its servers and reports connected/failed, except Codex, Antigravity and
# Copilot, whose listings report only whether an entry is enabled/disabled (no probe).
# NOT_REGISTERED means the agent is installed but doesn't list the server; a server maps to
# None (rendered "agent not installed") when the agent binary isn't installed at all.
LIVE_CONNECTED = "connected"
LIVE_FAILED = "failed"
LIVE_ENABLED = "enabled"
LIVE_DISABLED = "disabled"
LIVE_UNKNOWN = "unknown"
LIVE_NOT_REGISTERED = "not-registered"
LIVE_NEEDS_APPROVAL = "needs-approval"
# A registered (usually HTTP OAuth) server the agent reached but that needs a one-time per-user
# connection sign-in before it vends tools — e.g. Claude's "! Needs authentication". Distinct from
# `unknown` so `ug mcp list` tells the developer to sign in instead of showing an opaque status.
LIVE_NEEDS_AUTH = "needs-auth"

# Some agent CLIs (e.g. cursor-agent) redraw progress with ANSI escapes that otherwise leak into
# parsed server names; strip them before parsing.
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# Glyphs agent CLIs use for MCP health (claude: ✔/✘; others commonly ✓/✗ or 🟢/🔴).
_HEALTH_OK_MARKERS = ("✔", "✓", "🟢")
_HEALTH_FAIL_MARKERS = ("✘", "✗", "🔴")
_CODEX_STATUS_BY_LABEL = {"enabled": LIVE_ENABLED, "disabled": LIVE_DISABLED}


def _classify_health_line(rest: str) -> str:
    """Map the text trailing a server name in an agent's `mcp list` to a live state.

    Prefer the explicit health glyph (✔/✘); only fall back to keyword text when no glyph is present,
    so a healthy server whose name or URL happens to contain "fail"/"error" isn't misread as failed.
    """
    if any(marker in rest for marker in _HEALTH_FAIL_MARKERS):
        return LIVE_FAILED
    if any(marker in rest for marker in _HEALTH_OK_MARKERS):
        return LIVE_CONNECTED
    low = rest.lower()
    if "needs approval" in low:
        return LIVE_NEEDS_APPROVAL
    if "disabled" in low:
        return LIVE_DISABLED
    if "fail" in low or "error" in low or "disconnect" in low:
        return LIVE_FAILED
    # A glyph-less "needs authentication" (Claude's HTTP-OAuth sign-in prompt) is not a failure —
    # the server is reachable and just needs the one-time connection login.
    if "authenticat" in low:
        return LIVE_NEEDS_AUTH
    if "connected" in low or "ready" in low:
        return LIVE_CONNECTED
    return LIVE_UNKNOWN


def _parse_health_mcp_list(output: str) -> dict[str, str]:
    """Parse a health-checking `mcp list` (claude and, best-effort, the others) into
    ``{server_name: state}``.

    Claude prints ``<name>: <command|url …> - <glyph> <status>`` per server, so the name is the
    token before the first colon. Some agents use a colon-less ``<glyph> <name> - <status>`` shape;
    that is handled as a fallback. Prose and headers (which have spaces in the leading token) are
    skipped, so an unrecognized line contributes nothing rather than a bogus entry.
    """
    statuses: dict[str, str] = {}
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        if ":" in line:
            name, _, rest = line.partition(":")
            # Gemini prefixes rows with a status symbol, such as "○ name: ... - Disabled".
            name = re.sub(r"^[○●✔✓✘✗🟢🔴]\s+", "", name.strip())
        elif line.startswith(_HEALTH_OK_MARKERS + _HEALTH_FAIL_MARKERS):
            # Colon-less shape, e.g. `🟢 serverName - Ready`: take the token after the leading
            # glyph as the name (best-effort for agents beyond claude). Requiring the leading
            # glyph skips prose like claude's "Checking MCP server health…" header.
            tokens = line.lstrip(
                "".join(_HEALTH_OK_MARKERS + _HEALTH_FAIL_MARKERS) + "•*- "
            ).split()
            if not tokens:
                continue
            name, rest = tokens[0], line
        else:
            continue
        # Registered MCP server names are single tokens; a leading token with spaces is prose.
        if not name or " " in name:
            continue
        statuses[name] = _classify_health_line(rest)
    return statuses


def _parse_codex_mcp_list(output: str) -> dict[str, str]:
    """Parse `codex mcp list`'s columnar table into ``{server_name: state}``.

    Codex reports config state (``enabled``/``disabled``), not a health probe. Columns are
    separated by runs of two-plus spaces; the name is the first column and the state column holds
    ``enabled`` or ``disabled``. The header row and prose lines are skipped, so an unrecognized
    line contributes nothing rather than a bogus entry.
    """
    statuses: dict[str, str] = {}
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        fields = re.split(r"\s{2,}", line)
        name = fields[0].strip()
        # Registered MCP server names are single tokens (the health parser assumes the same), so a
        # first column with a space is prose: the header, or the "no servers configured" message.
        # Antigravity's header is upper-case (`NAME  TYPE  STATUS  COMMAND/URL`).
        if not name or name.lower() == "name" or " " in name:
            continue
        state = LIVE_UNKNOWN
        for field in fields[1:]:
            mapped = _CODEX_STATUS_BY_LABEL.get(field.strip().lower())
            if mapped is not None:
                state = mapped
                break
        statuses[name] = state
    return statuses


def _parse_tree_mcp_list(output: str) -> dict[str, str]:
    """Parse Kilo and OpenCode's tree output into ``{server_name: state}``.

    Kilo prints one server per line as ``●  <glyph> <name> <status>`` (glyph ✓/✗), with indented
    ``│``-prefixed detail lines (the proxy command, error text) that must be skipped so the command
    URL isn't misread as a server.
    """
    statuses: dict[str, str] = {}
    for raw in output.splitlines():
        line = raw.strip()
        # Server rows start with the ● bullet; ┌/│/└ tree lines are headers/details.
        if not line.startswith("●"):
            continue
        tokens = line.lstrip("● ").split()
        # Expect: <glyph> <name> <status…>; require the health glyph so headers don't slip through.
        if len(tokens) < 2 or tokens[0] not in (_HEALTH_OK_MARKERS + _HEALTH_FAIL_MARKERS):
            continue
        name = tokens[1]
        if " " in name:
            continue
        statuses[name] = _classify_health_line(line)
    return statuses


def _parse_copilot_mcp_list(output: str) -> dict[str, str]:
    """Parse `copilot mcp list --json` into ``{server_name: state}``.

    Like Codex, Copilot reports config state (``enabled``), not a health probe. Only the leading
    JSON object is read, since stderr follows it; output without one contributes nothing."""
    start = output.find("{")
    if start < 0:
        return {}
    try:
        data, _ = json.JSONDecoder().raw_decode(output, start)
    except json.JSONDecodeError:
        return {}
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        return {}
    return {
        name: LIVE_ENABLED if entry.get("enabled", True) else LIVE_DISABLED
        for name, entry in servers.items()
        if isinstance(entry, dict)
    }


def parse_mcp_list_output(client: str, output: str) -> dict[str, str]:
    """Parse an agent's `mcp list` output into ``{server_name: live-state}`` (best-effort).

    Parse the rows first, and read the output as "no servers configured" only when none parsed.
    That check looks for phrases like "not found", which also appear inside a single server's
    failure detail (``Failed to connect - HTTP 404 Not Found``), so checking it up front would
    let one broken server empty the whole listing.
    """
    if client in ("codex", "antigravity"):
        # Both print a columnar table with an enabled/disabled state column.
        parsed = _parse_codex_mcp_list(output)
    elif client == "copilot":
        parsed = _parse_copilot_mcp_list(output)
    elif client in ("kilo", "opencode"):
        parsed = _parse_tree_mcp_list(output)
    else:
        parsed = _parse_health_mcp_list(output)
    if not parsed and _is_missing_mcp_server_output(output):
        return {}
    return parsed


def _run_mcp_list(client: str) -> str | None:
    """Run an installed agent's `mcp list`, returning combined stdout+stderr, or None on failure.

    Best-effort and read-only: a missing binary, timeout, or non-zero exit yields None so the
    caller shows configured servers without live status rather than erroring out.
    """
    spec = MCP_CLIENTS.get(client)
    if not spec:
        return None
    argv = str(spec["list_command"]).split()
    # Gemini, Kilo and OpenCode read their MCP config from ug's isolated directories.
    if client == "gemini":
        env = _gemini_cli_env()
    elif client == "kilo":
        env = _kilo_cli_env()
    elif client == "opencode":
        env = _opencode_cli_env()
    else:
        env = None
    try:
        result = subprocess_cross_os.run(
            argv,
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
            env=env,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    return _ANSI_ESCAPE_RE.sub("", f"{result.stdout or ''}\n{result.stderr or ''}")


def query_live_mcp_status(client: str) -> dict[str, str]:
    """MCP ``{server_name: state}`` for one client, including config-only status."""
    config_only = _config_only_mcp_client(client) and not _mcp_cli_available(client)
    output = None if config_only else _run_mcp_list(client)
    statuses = parse_mcp_list_output(client, output) if output is not None else {}
    if config_only:
        # A config-only client has no CLI to probe. Report config presence, not connection
        # health. Codex exposes a local enabled bit; the others remain unknown.
        if client == "claude":
            servers = read_json_safe(claude.claude_code_config_path()).get("mcpServers")
            managed = claude.read_managed_mcp_urls()
        elif client == "gemini":
            servers = read_json_safe(gemini.GEMINI_SETTINGS_PATH).get("mcpServers")
            managed = []
        elif client == "genie":
            servers = read_toml_safe(genie.config_path()).get("mcp_servers")
            managed = []
        else:
            servers = read_toml_safe(codex.user_mcp_config_path()).get("mcp_servers")
            managed = codex.read_managed_mcp_urls()
        if isinstance(servers, Mapping):
            for name, entry in servers.items():
                state = LIVE_UNKNOWN
                if client == "codex":
                    state = (
                        LIVE_DISABLED
                        if isinstance(entry, Mapping) and entry.get("enabled") is False
                        else LIVE_ENABLED
                    )
                statuses.setdefault(name, state)
        for name in managed:
            statuses.setdefault(name, LIVE_UNKNOWN)
    return statuses


def _query_live_statuses(clients: list[str]) -> dict[str, dict[str, str]]:
    """Query every client's live MCP status concurrently (each `mcp list` is independent)."""
    if not clients:
        return {}
    results: dict[str, dict[str, str]] = {}
    with spinner("Checking MCP connection status..."):
        with ThreadPoolExecutor(max_workers=len(clients)) as pool:
            futures = {pool.submit(query_live_mcp_status, client): client for client in clients}
            for future in as_completed(futures):
                results[futures[future]] = future.result()
    return results


def _mcp_server_location(server: dict) -> str:
    """Concise LOCATION label for a configured MCP server, derived from its Databricks URL shape."""
    if server.get("kind") == SKILLS_MCP_KIND:
        return "skills"
    url = str(server.get("url") or "")
    stripped = url.rstrip("/")
    if AIGW_MCP_SERVICES_SEGMENT in url:
        return connection_from_url(url) or "mcp-service"
    if MCP_EXTERNAL_PATH in url:
        return f"connection:{stripped.rsplit('/', 1)[-1]}"
    if MCP_GENIE_PATH in url:
        return f"genie:{stripped.rsplit('/', 1)[-1]}"
    if MCP_VECTOR_SEARCH_PATH in url:
        return f"vector-search:{'.'.join(stripped.split('/')[-2:])}"
    if MCP_FUNCTIONS_PATH in url:
        return f"uc-functions:{'.'.join(stripped.split('/')[-2:])}"
    if stripped.endswith(MCP_SQL_PATH):
        return "databricks-sql"
    if _is_app_mcp_server(server):
        return "app"
    return url or "unknown"


def _resolve_live_status(
    client: str, name: str, installed: list[str], live: dict[str, dict[str, str]]
) -> str | None:
    """The live state of server ``name`` in ``client``: None if the agent isn't installed,
    NOT_REGISTERED if installed but the server isn't in its listing, else the parsed state."""
    if client not in installed:
        return None
    return live.get(client, {}).get(name, LIVE_NOT_REGISTERED)


# Compact one-word label + color per live state for the STATUS column. ``None`` (agent not
# installed) is handled separately in `_status_token`.
_LIVE_LABEL = {
    LIVE_CONNECTED: "connected",
    LIVE_FAILED: "failed",
    LIVE_ENABLED: "enabled",
    LIVE_DISABLED: "disabled",
    LIVE_UNKNOWN: "unknown",
    LIVE_NOT_REGISTERED: "missing",
    LIVE_NEEDS_AUTH: "needs sign-in",
    LIVE_NEEDS_APPROVAL: "needs approval",
}
_LIVE_STYLE = {
    LIVE_CONNECTED: "green",
    LIVE_ENABLED: "green",
    LIVE_FAILED: "red",
    LIVE_DISABLED: "yellow",
    LIVE_UNKNOWN: "yellow",
    LIVE_NOT_REGISTERED: "yellow",
    LIVE_NEEDS_AUTH: "yellow",
    LIVE_NEEDS_APPROVAL: "yellow",
}


# Live states that mean the same thing for the STATUS column, so a server that is `connected` on
# one agent and `enabled` on Codex (which can't health-check) collapses to a single token instead
# of splitting the common case. ``None`` (agent not installed) maps to "absent".
_LIVE_CLASS = {
    LIVE_CONNECTED: "ok",
    LIVE_ENABLED: "ok",
    LIVE_DISABLED: "off",
    LIVE_FAILED: "bad",
    LIVE_NOT_REGISTERED: "missing",
    LIVE_UNKNOWN: "unknown",
    LIVE_NEEDS_AUTH: "needs-auth",
    LIVE_NEEDS_APPROVAL: "needs-approval",
}


def _state_class(state: str | None) -> str:
    return "absent" if state is None else _LIVE_CLASS.get(state, "unknown")


def _status_token(state: str | None) -> str:
    """Colored one-word status token; ``None`` renders as a dim 'not installed'."""
    if state is None:
        return "[dim]not installed[/dim]"
    label = _LIVE_LABEL.get(state, "unknown")
    style = _LIVE_STYLE.get(state, "yellow")
    return f"[{style}]{label}[/{style}]"


def _row_status(
    clients: list[str], name: str, installed: list[str], live: dict[str, dict[str, str]]
) -> str:
    """STATUS cell for a server: one token when every agent agrees (treating connected/enabled as
    the same healthy state), else per-agent ``agent:state`` so a divergent failure stands out."""
    states = [_resolve_live_status(client, name, installed, live) for client in clients]
    if len({_state_class(state) for state in states}) == 1:
        # Uniform class. For the healthy class prefer the stronger 'connected' when any agent
        # actually health-checked it; otherwise any state in the class is representative.
        if LIVE_CONNECTED in states:
            return _status_token(LIVE_CONNECTED)
        return _status_token(states[0])
    return " ".join(
        f"{client}:{_status_token(state)}" for client, state in zip(clients, states, strict=True)
    )


def configured_mcp_servers_by_name(
    state: dict, agents: set[str] | None = None
) -> dict[str, dict[str, Any]]:
    """Merge the developer- and workspace-managed MCP servers ug has configured, keyed by
    registered name, unioning the agents each is on. Skills connections are excluded (they are
    reported/handled separately). ``agents`` drops agents outside that scope, and a server left
    with no in-scope agent is omitted. Each value is ``{"server", "clients", "managed"}``.

    Managed servers (the ``managed_mcp_servers`` fallback state and each agent's OS-managed file)
    come from the shared ``managed_mcp_servers`` helper, so this stays in agreement with ``ug mcp
    list`` and the ``ug mcp add`` picker. Used by ``ug mcp list`` and ``ug status`` so both see the
    same configured-server set regardless of how a managed server was delivered."""
    configured: dict[str, dict[str, Any]] = {}

    def _collect(server: dict, *, managed: bool) -> None:
        name = _server_name(server)
        if not name or server.get("kind") == SKILLS_MCP_KIND:
            return
        clients = [
            client for client in _mcp_server_clients(server) if agents is None or client in agents
        ]
        if not clients:
            return
        entry = configured.setdefault(name, {"server": server, "clients": [], "managed": managed})
        entry["clients"] = _merge_clients(entry["clients"], clients)
        entry["managed"] = entry["managed"] or managed

    for server in state.get("mcp_servers") or []:
        _collect(server, managed=False)
    # Fallback ``managed_mcp_servers`` state + each agent's OS-managed file, via the shared helper
    # (keeps the isinstance guard and _MANAGED_FILE_AGENTS set, so this can't drift from `ug mcp list`).
    for server in managed_mcp_servers(state, agents):
        _collect(server, managed=True)
    return configured


def list_mcp_command(agents: set[str] | None = None) -> int:
    """`ug mcp list`: show configured Databricks MCP servers and each agent's known
    connection or registration status, one row per server.

    Read-only: it reads ug's saved state and installed agents' MCP listings, and needs no
    Databricks login. Each row's STATUS aggregates the agents the server is registered on
    (connected/failed; Codex reports enabled/disabled since its listing does not health-check),
    splitting into ``agent:state`` only when they disagree. ``agents`` (from ``--agents``) scopes
    the report to that subset of agents.
    """
    if agents is not None:
        unknown = sorted(agent for agent in agents if agent not in MCP_CLIENTS)
        if unknown:
            raise RuntimeError(
                f"Unknown agent(s): {', '.join(unknown)}. Known: {', '.join(MCP_CLIENTS)}."
            )

    state = load_state()
    installed = available_mcp_clients()
    probe_clients = [client for client in installed if agents is None or client in agents]
    scope_note = "" if agents is None else f" for {', '.join(sorted(agents))}"

    print_section("MCP servers")
    print_kv("Workspace", state.get("workspace") or "not configured")
    if not installed:
        print_warning(
            "No supported MCP clients are installed; showing configured servers without live status."
        )

    live = _query_live_statuses(probe_clients)

    # Merge developer- and workspace-managed servers by registered name, unioning their agents
    # (shared with `ug status` so both see the same configured-server set, including the servers
    # delivered through the agents' OS-managed files).
    configured = configured_mcp_servers_by_name(state, agents)

    if configured:
        table = Table(box=None, pad_edge=False, header_style="bold")
        table.add_column("NAME", no_wrap=True)
        table.add_column("LOCATION")
        table.add_column("AGENTS")
        table.add_column("STATUS")
        for name in sorted(configured):
            entry = configured[name]
            location = _mcp_server_location(entry["server"])
            if entry["managed"]:
                location += " [magenta](managed)[/magenta]"
            table.add_row(
                name,
                location,
                ", ".join(entry["clients"]),
                _row_status(entry["clients"], name, installed, live),
            )
        console.print(table)
    else:
        print_note(f"No MCP servers are configured by ug{scope_note}.")

    # Anything an agent lists that ug didn't configure (e.g. hand-added servers): a one-line count
    # per agent, so the developer sees them without a long name dump conflated with ug's. The skills
    # registry is ug-managed (shown by the skill commands), so it's never counted here either.
    ug_names = set(configured) | {SKILLS_MCP_SERVER_NAME}
    other_counts = [
        (client, sum(1 for name in live.get(client, {}) if name not in ug_names))
        for client in probe_clients
    ]
    other_summary = ", ".join(f"{client}: {count}" for client, count in other_counts if count)
    if other_summary:
        print_note(f"Other MCP servers not configured by ug — {other_summary}.")

    config_only = {
        client
        for client in probe_clients
        if _config_only_mcp_client(client) and not _mcp_cli_available(client)
    }
    live_note = (
        "Status uses each CLI's `mcp list` when available; config-only status is from config, "
        "not live health"
        if config_only
        else "Status is from each agent's `mcp list`"
    )
    # Only mention the enabled/disabled caveat for the agents actually probed through their CLI.
    config_state_clients = [
        MCP_CLIENTS[client].get("cli_display", MCP_CLIENTS[client]["display"])
        for client in ("codex", "copilot")
        if client in probe_clients and client not in config_only
    ]
    if config_state_clients:
        verb = "reports" if len(config_state_clients) == 1 else "report"
        live_note += f"; {' and '.join(config_state_clients)} {verb} enabled/disabled"
    print_note(f"{live_note}.")
    # A `needs sign-in` server is registered fine but needs the one-time per-user connection login;
    # point the developer at it rather than leaving an opaque status.
    if any(
        state == LIVE_NEEDS_AUTH
        for client in probe_clients
        for state in live.get(client, {}).values()
    ):
        print_note(
            "`needs sign-in` means the server needs a one-time connection login: authenticate it in "
            "the agent (Claude Code: `/mcp` → the server → Authenticate)."
        )
    if any(
        state == LIVE_NEEDS_APPROVAL
        for client in probe_clients
        for state in live.get(client, {}).values()
    ):
        print_note(
            "`needs approval` means Cursor has not approved the server yet: "
            "run `cursor-agent mcp enable <server-name>`."
        )
    print_note("Use `ug mcp add` / `ug mcp remove` to change the servers ug configures.")
    return 0


def _merge_clients(prior: list[str] | None, new: list[str]) -> list[str]:
    """Order-preserving union of a prior client list with newly-configured ones."""
    prior = list(prior or [])
    return prior + [c for c in new if c not in prior]


def _dedupe_locations(locations: list[str]) -> list[str]:
    """Return valid locations once each, preserving their input order."""
    return list(dict.fromkeys(loc for loc in locations if isinstance(loc, str) and loc))


def _skill_locations_by_client(entry: dict | None) -> dict[str, list[str]]:
    """Per-client skill locations. Reads the stored per-client map when present; otherwise derives
    it from a legacy flat ``skill_locations``, mirrored to every client, so reads work on both shapes."""
    stored = (entry or {}).get(SKILL_LOCATIONS_BY_CLIENT_KEY)
    if isinstance(stored, dict):
        return {
            client: _dedupe_locations(locations)
            for client, locations in stored.items()
            if client in MCP_CLIENTS and isinstance(locations, list)
        }
    flat = (entry or {}).get("skill_locations")
    flat = _dedupe_locations(flat if isinstance(flat, list) else [])
    return {
        client: list(flat)
        for client in ((entry or {}).get("clients") or [])
        if client in MCP_CLIENTS
    }


def _skill_locations_by_client_from_state(state: dict) -> dict[str, list[str]]:
    return _skill_locations_by_client(_skills_entry(list(state.get("mcp_servers") or [])))


def skill_locations_for_client(entry: dict | None, client: str) -> list[str]:
    """One client's skills scope from a persisted skills entry."""
    return _skill_locations_by_client(entry).get(client, [])


def configured_skill_workspace_and_mcp_locations(
    state: dict,
) -> tuple[str, dict[str, list[str]]] | None:
    """The skills MCP connection's workspace and its per-client ``<catalog>.<schema>`` locations.

    None when no skills connection is registered. The workspace comes from the
    connection so the locations are read against the workspace they belong to.
    """
    entry = _skills_entry(list(state.get("mcp_servers") or []))
    if entry is None:
        return None
    return _skills_workspace(entry), _skill_locations_by_client(entry)


def agents_share_one_scope(scopes: dict[str, list[str]]) -> bool:
    return len({tuple(locations) for locations in scopes.values()}) <= 1


def _build_skills_entry(
    workspace: str,
    locations_by_client: dict[str, list[str]],
    clients: list[str],
) -> dict:
    """Build the skills-registry entry from a per-client developer scope. ``skill_locations`` mirrors
    the union across clients so legacy readers and a downgrade to a flat-scope build stay coherent."""
    by_client = {
        client: _dedupe_locations(locations)
        for client, locations in (locations_by_client or {}).items()
        if client in MCP_CLIENTS and _dedupe_locations(locations)
    }
    mirror: list[str] = []
    for locations in by_client.values():
        mirror = _union_locations(mirror, locations)
    return {
        "name": SKILLS_MCP_SERVER_NAME,
        "kind": SKILLS_MCP_KIND,
        "skill_locations": mirror,
        SKILL_LOCATIONS_BY_CLIENT_KEY: by_client,
        "url": build_skills_mcp_url(workspace, mirror),
        "auth": "proxy",
        "clients": clients,
    }


def _skills_entry(servers: list[dict]) -> dict | None:
    """Return the skills-registry entry, if one is present."""
    return next((server for server in servers if server.get("kind") == SKILLS_MCP_KIND), None)


def _resolve_skills_mcp_servers(
    workspace: str,
    clients: list[str],
    locations_by_client: dict[str, list[str]],
    original_servers: list[dict],
) -> list[dict]:
    """Rebuild the MCP server list around exactly one skills entry.

    Drops every prior ``kind=="skills"`` entry and any entry named
    ``SKILLS_MCP_SERVER_NAME`` (single-connection invariant; also sweeps up a
    stray old-named entry via ``apply_mcp_server_changes``), keeps everything
    else, and appends one rebuilt entry whose clients merge the prior skills
    entry's clients with ``clients``.
    """
    prior = _skills_entry(original_servers)
    merged = _merge_clients((prior or {}).get("clients"), clients)
    kept = [
        s
        for s in original_servers
        if s.get("kind") != SKILLS_MCP_KIND and _server_name(s) != SKILLS_MCP_SERVER_NAME
    ]
    return [*kept, _build_skills_entry(workspace, locations_by_client, merged)]


def _join_with_and(items: list[str]) -> str:
    if len(items) <= 1:
        return items[0] if items else ""
    return ", ".join(items[:-1]) + " and " + items[-1]


def _skills_tools_description(locations: list[str]) -> str:
    if not locations:
        return "UC skill utility tools"
    return f"UC skill utility tools + skills tools in schema {_join_with_and(locations)}"


def _skills_workspace(entry: dict) -> str:
    """Extract the workspace base URL from a skills-registry entry."""
    url = str(entry.get("url") or "")
    return url.split("/ai-gateway/skills/", 1)[0]


def _print_skills_summary(entry: dict) -> None:
    """Report the registered skills connection and how to start using it."""
    clients = [
        str(MCP_CLIENTS[client]["display"])
        for client in (entry.get("clients") or [])
        if client in MCP_CLIENTS
    ]
    console.print()
    print_success("Skills MCP registered")
    print_kv("Server", str(entry.get("name") or SKILLS_MCP_SERVER_NAME))
    scopes = {
        client: skill_locations_for_client(entry, client)
        for client in (entry.get("clients") or [])
        if client in MCP_CLIENTS
    }
    if agents_share_one_scope(scopes):
        locations = next(iter(scopes.values()), [])
        print_kv("URL", build_skills_mcp_url(_skills_workspace(entry), locations))
        print_kv("Configured", ", ".join(clients) if clients else "none")
        print_kv("Tools", _skills_tools_description(locations))
    else:
        print_kv("Configured", ", ".join(clients) if clients else "none")
        workspace = _skills_workspace(entry)
        for client, locations in scopes.items():
            display = str(MCP_CLIENTS[client]["display"])
            print_kv(f"{display} URL", build_skills_mcp_url(workspace, locations))
            print_kv(f"{display} tools", _skills_tools_description(locations))
    print_note(
        "Run `ug <agent>` to use the skills MCP. For existing sessions, "
        "restart the agent for the skills to take effect."
    )


def apply_skills_mcp_changes(
    original_entry: dict | None,
    working_entry: dict,
    clients: list[str],
    workspace: str,
    profile: str | None = None,
    *,
    use_pat: bool = False,
) -> bool:
    """Register the skills connection for every client in one concurrent batch, each with its own scoped URL."""
    configured_before = set(original_entry.get("clients") or []) if original_entry else set()
    work: dict[str, list[Callable[[], object]]] = {}
    changed = False
    for client in clients:
        locations = skill_locations_for_client(working_entry, client)
        unchanged = (
            client in configured_before
            and skill_locations_for_client(original_entry, client) == locations
        )
        if unchanged:
            continue
        url = build_skills_mcp_url(workspace, locations)
        work[client] = [
            lambda c=client, u=url: configure_client_mcp_server(
                c, SKILLS_MCP_SERVER_NAME, u, workspace, profile, use_pat=use_pat, always_load=True
            )
        ]
        changed = True

    _run_client_work(work)
    return changed


def _update_skills_mcp(
    state: dict,
    workspace: str,
    profile: str | None,
    clients: list[str],
    locations_by_client: dict[str, list[str]],
    *,
    print_summary: bool = True,
    use_pat: bool | None = None,
) -> bool:
    """Persist one skills entry and update only clients whose scope changed."""
    original = list(state.get("mcp_servers") or [])
    working = _resolve_skills_mcp_servers(workspace, clients, locations_by_client, original)
    original_entry = _skills_entry(original)
    working_entry = _skills_entry(working)
    if working_entry is None:
        raise RuntimeError("Failed to build the Skills MCP connection.")

    changed = apply_skills_mcp_changes(
        original_entry,
        working_entry,
        clients,
        workspace,
        profile,
        use_pat=bool(state.get("use_pat")) if use_pat is None else use_pat,
    )
    if changed or original != working:
        state["mcp_servers"] = working
        save_state(state)
    if print_summary:
        _print_skills_summary(working_entry)
    return changed or original != working


def _skill_mcp_locations(state: dict) -> list[str]:
    """The skills MCP connection's ``skill_locations``, or ``[]`` if none exists."""
    entry = _skills_entry(list(state.get("mcp_servers") or []))
    locations = (entry or {}).get("skill_locations")
    return _dedupe_locations(locations if isinstance(locations, list) else [])


def register_schemaless_skills_connection(
    state: dict,
    workspace: str,
    profile: str | None,
    clients: list[str],
    *,
    print_summary: bool = True,
) -> None:
    """Register/keep the skills MCP connection without changing its schema set.

    Download mode calls this after writing files: it preserves each client's prior
    ``--mcp`` scope and otherwise registers the bare schema-less route (utility tools only).
    Downloads pass ``print_summary=False`` so the connection summary never buries any
    per-skill download failures the download step already reported."""
    _update_skills_mcp(
        state,
        workspace,
        profile,
        clients,
        _skill_locations_by_client_from_state(state),
        print_summary=print_summary,
    )


def configure_bare_skills_mcp_command() -> bool:
    """Register the schema-less skills MCP connection for every configured agent.

    The simple entrypoint behind a bare ``ug skills``. Re-registers on every run,
    preserving any client's existing ``--mcp`` scope, but only the first run prints
    anything (the setup header and the connection summary) -- a repeat ``ug skills``
    re-registers silently. Returns whether no skills connection existed beforehand, so
    the caller can also show first-run guidance only then.
    """
    state = load_state()
    first_time = _skills_entry(list(state.get("mcp_servers") or [])) is None
    workspace, profile, clients = setup_mcp_clients(state, "Skills", quiet=not first_time)
    register_schemaless_skills_connection(
        state, workspace, profile, clients, print_summary=first_time
    )
    return first_time


def _union_locations(base: list[str], new: list[str]) -> list[str]:
    """Return an order-preserving union of two skill-location lists."""
    have = set(base)
    merged = list(base)
    for location in new:
        if location not in have:
            merged.append(location)
            have.add(location)
    return merged


def add_skill_locations_to_mcp(
    state: dict,
    workspace: str,
    profile: str | None,
    clients: list[str],
    locations: list[str],
) -> None:
    """Add ``locations`` to each client's skill MCP scope, keeping any already configured."""
    locations_by_client = _skill_locations_by_client_from_state(state)
    for client in clients:
        locations_by_client[client] = _union_locations(
            locations_by_client.get(client, []), locations
        )
    _update_skills_mcp(state, workspace, profile, clients, locations_by_client)


def remove_skill_locations_from_mcp(
    state: dict,
    workspace: str,
    profile: str | None,
    clients: list[str],
    locations: set[str],
) -> list[str]:
    """Drop ``locations`` from each targeted client's skill MCP scope, returning the schemas removed."""
    locations_by_client = _skill_locations_by_client_from_state(state)
    removed = sorted(
        {
            location
            for client in clients
            for location in locations_by_client.get(client, [])
            if location in locations
        }
    )
    for client in clients:
        locations_by_client[client] = [
            location
            for location in locations_by_client.get(client, [])
            if location not in locations
        ]
    _update_skills_mcp(state, workspace, profile, clients, locations_by_client, print_summary=False)
    return removed


def configured_skill_locations(state: dict, clients: list[str]) -> set[str]:
    """The union of skill schemas already in the MCP scope across ``clients``."""
    locations_by_client = _skill_locations_by_client_from_state(state)
    return {location for client in clients for location in locations_by_client.get(client, [])}


def add_skills_command(locations: list[str], agents: set[str] | None = None) -> int:
    """Add ``locations`` to each targeted client's skill scope, keeping any already configured.

    ``agents`` (from ``--agents``) scopes the update to that subset of configured clients; omitting
    it targets every configured client. This mirrors ``ucode mcp add`` exactly: the client set is
    the only thing ``--agents`` changes."""
    state = load_state()
    workspace, profile, clients = setup_mcp_clients(state, "Add Skills MCP", agents=agents)
    add_skill_locations_to_mcp(state, workspace, profile, clients, locations)
    return 0


def _skill_schema_choice(location: str, skill_count: int, in_scope: bool) -> questionary.Choice:
    """Picker row for one schema: value is ``<catalog>.<schema>``, title carries the skill count.

    An already-scoped schema is flagged and stays selectable; re-selecting it is a no-op, since
    adding to the MCP scope is additive (removal is ``ug skills remove --via mcp``).
    """
    noun = "skill" if skill_count == 1 else "skills"
    scope_flag = "  (already in skill MCP)" if in_scope else ""
    return questionary.Choice(
        title=f"{location}  ({skill_count} {noun}){scope_flag}", value=location
    )


def _skill_schema_background_loader(
    workspace: str, token: str, in_scope: set[str]
) -> Callable[[Callable[[list[questionary.Choice]], None], threading.Event], str | None]:
    """A picker ``background_loader`` that streams the workspace-wide skill walk in as schema rows.

    ``list_all_skills`` probes one schema per call, so each ``on_skills`` batch is that schema's
    complete skill set: one row per schema, carrying its exact skill count.
    """

    def loader(
        append: Callable[[list[questionary.Choice]], None], cancel_event: threading.Event
    ) -> str | None:
        def on_skills(refs: list[SkillRef]) -> None:
            location = f"{refs[0].catalog}.{refs[0].schema}"
            append([_skill_schema_choice(location, len(refs), location in in_scope)])

        found, reason = list_all_skills(
            workspace, token, on_skills=on_skills, cancel_event=cancel_event
        )
        if reason == _SKILLS_WALK_TIMEOUT_REASON:
            schemas = len({(ref.catalog, ref.schema) for ref in found})
            return (
                f"⚠️ Timed out after {int(_SKILLS_WALK_DEADLINE_SECONDS)}s, "
                f"found {schemas} skill schemas"
            )
        return None

    return loader


def prompt_for_skill_schema_choices(
    background_loader: Callable[
        [Callable[[list[questionary.Choice]], None], threading.Event], str | None
    ],
) -> list[str] | None:
    """Show the skill-schema picker, returning the selected schemas or None on Ctrl-C."""
    selection = scrolling_checkbox(
        "Skill schemas:",
        choices=[],
        instruction="(space to toggle, ctrl-a all, enter to save, type to filter)",
        style=picker_style(),
        background_loader=background_loader,
        loading_noun="skill schemas",
    ).ask()
    if selection is None:
        return None
    return [str(value) for value in selection]


def configure_skills_mcp_picker_command(agents: set[str] | None = None) -> int:
    """Pick skill schemas from an interactive workspace-wide list and add them to the MCP scope.

    Opens the picker immediately and streams schemas in as discovery finds them. Ctrl-C changes
    nothing. ``agents`` scopes the addition to that subset of configured clients.
    """
    state = load_state()
    workspace, profile, clients = setup_mcp_clients(state, "Add Skills MCP", agents=agents)
    token = get_databricks_token(workspace, profile)

    loader = _skill_schema_background_loader(
        workspace, token, configured_skill_locations(state, clients)
    )
    locations = prompt_for_skill_schema_choices(loader)
    if not locations:
        return 0

    add_skill_locations_to_mcp(state, workspace, profile, clients, locations)
    return 0


def _prompt_for_skill_removal(locations_by_client: dict[str, list[str]]) -> list[str] | None:
    """Checklist of skill schemas to remove, each annotated with the clients it's scoped to.
    Returns the selected locations, ``None`` if cancelled (Ctrl-C), or ``[]`` if nothing checked."""
    choices: list[questionary.Choice | questionary.Separator] = []
    ordered_locations = list(
        dict.fromkeys(
            location for locations in locations_by_client.values() for location in locations
        )
    )
    for location in ordered_locations:
        displays = [
            str(MCP_CLIENTS[client]["display"])
            for client, locations in locations_by_client.items()
            if location in locations
        ]
        choices.append(
            questionary.Choice(
                title=f"{location} ({', '.join(displays)})",
                value=location,
                checked=False,
            )
        )
    if not choices:
        return []
    selection = scrolling_checkbox(
        "Remove skill schemas:",
        choices=choices,
        style=picker_style(),
        instruction="(space to toggle, ctrl-a all, enter to remove, type to filter)",
    ).ask()
    if selection is None:
        return None
    return [str(value) for value in selection]


def _removed_schemas_summary(count: int) -> str:
    return f"Removed {count} skill schema{'s' if count != 1 else ''}."


def remove_skills_command(agents: set[str] | None = None) -> int:
    """`ucode skills remove --via mcp`: interactively drop skill schemas from clients' skills scopes.

    Shows the schemas in each targeted client's skills scope and removes the ones you select from
    those clients. Without ``agents`` a selected schema is removed from every configured client;
    with ``agents`` (from ``--agents``) removal is scoped to the named clients and kept on the rest.
    It never adds or reconfigures anything, and needs no Databricks auth."""
    state = load_state()
    workspace, profile, clients = setup_mcp_clients(
        state,
        "Remove Skills MCP",
        require_auth=False,
        action_note="Removing from",
        agents=agents,
    )
    locations_by_client = _skill_locations_by_client_from_state(state)
    offered = {client: locations_by_client.get(client, []) for client in clients}
    if not any(offered.values()):
        scope = "" if agents is None else f" for {', '.join(sorted(agents))}"
        print_note(f"No skill schemas are configured to remove{scope}.")
        return 0

    selection = _prompt_for_skill_removal(offered)
    if selection is None:
        return 0
    if not selection:
        print_note("No skill schemas selected.")
        return 0

    removed = remove_skill_locations_from_mcp(state, workspace, profile, clients, set(selection))
    print_success(_removed_schemas_summary(len(removed)))
    return 0


def remove_skills_locations_command(locations: list[str], agents: set[str] | None = None) -> int:
    """`ucode skills remove --via mcp --location`: drop the named schemas from clients' skills scopes.

    Non-interactive counterpart to ``remove_skills_command``. ``agents`` (from ``--agents``) scopes
    removal to that subset of configured clients; omitting it targets every configured client. A
    schema not in scope is a no-op. Needs no Databricks auth."""
    state = load_state()
    workspace, profile, clients = setup_mcp_clients(
        state,
        "Remove Skills MCP",
        require_auth=False,
        action_note="Removing from",
        agents=agents,
    )
    removed = remove_skill_locations_from_mcp(state, workspace, profile, clients, set(locations))
    if removed:
        print_success(_removed_schemas_summary(len(removed)))
    else:
        print_note("None of the given schemas were in the skills MCP scope.")
    return 0
