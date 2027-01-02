"""Claude Code agent: writes ~/.claude/settings.json env block."""

from __future__ import annotations

import copy
import functools
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple
from urllib.parse import urlparse

from rich.markup import escape

from ucode import managed_resolve
from ucode.config_io import (
    APP_DIR,
    ToolSpec,
    atomic_write_json,
    backup_existing_file,
    deep_merge_dict,
    ensure_parent_dir,
    is_dry_run,
    prepare_own_file_revert,
    prune_key_paths,
    read_json_safe,
    write_json_file,
)
from ucode.constants import (
    AGENT_CLAUDE,
    AI_GATEWAY_REQUEST_TAGS_HEADER,
    CLAUDE_RELAY_FIXED_PORT,
    CLAUDE_RELAY_PATH,
    CLAUDE_SERVER_SIDE_WEB_SEARCH_STATE_KEY,
    CLOUD_HEADLESS_AUTO_ENV_VAR,
    LOOPBACK_HOST,
    MCP_CLEANUP_SCOPES,
    MCP_USER_SCOPE,
    MODEL_PROVIDER_SERVICE_HEADER,
    MODEL_SERVICE_PARENT_SCHEMA_HEADER,
    SMART_ROUTER_RECIPE_HEADER,
    UG_CLAUDE_SERVER_SIDE_WEB_SEARCH_ENV_VAR,
    UG_HEADERS_ENV_VAR,
)
from ucode.custom_oauth import (
    CustomOAuthConfig,
    build_custom_auth_shell_command,
    custom_oauth_cli_enabled,
    launch_token,
    state_cli_profile,
)
from ucode.databricks import (
    ANTHROPIC_FAMILIES,
    AnthropicModelCatalog,
    RelayLookup,
    _debug,
    anthropic_model_catalog_from_models,
    build_auth_shell_command,
    build_otel_headers_shell_command,
    build_otel_traces_endpoint,
    build_tool_base_url,
    fetch_anthropic_gateway_models,
    get_databricks_token,
    maybe_add_gpt_1m_suffix,
    model_service_relay_lookup,
    model_services_need_subscription_relay,
    subscription_relay_candidates,
    ug_binary,
)
from ucode.env import env_bool
from ucode.launcher import (
    exec_or_spawn,
    exit_like_child,
    restore_inherited_summary_setting,
    spawn_and_wait,
    unwinds_ending_signals,
)
from ucode.managed_config import refresh_managed_config
from ucode.managed_files import (
    OS,
    ManagedFileSnapshots,
    ManagedFileWriteUnavailable,
    SettingsPassthrough,
    apply_settings_passthrough,
    claude_header_mod_install_root,
    claude_header_mod_root,
    current_os,
    explicit_managed_writes,
    machine_managed_file_is_trusted,
    machine_wide_only,
    managed_file_conflicts,
    managed_file_has_changes,
    managed_file_is_verified,
    managed_file_scope,
    managed_file_snapshots,
    managed_file_status,
    managed_files_supported,
    managed_settings_skipped,
    managed_writes_allowed,
    mark_managed_file_verified,
    plan_settings_passthrough,
    preserve_sessions,
    privileged_files_have_changes,
    published_agent_config_used,
    read_managed_file,
    reconcile_managed_file,
    reconcile_privileged_files,
    record_preserve_sessions_skip,
    record_settings_passthrough,
    record_ug_picker,
    record_ug_tracing,
    remove_privileged_tree,
    revert_managed_file,
    warn_managed_write_skipped,
    warn_skipped_settings_passthrough,
    windows_claude_managed_settings_path,
    withdraw_ug_written_paths,
    withdrawn_list_items,
)
from ucode.mcp_oauth import (
    CLAUDE_CODE_CIMD_CLIENT_ID,
    MCP_OAUTH_CALLBACK_PORT,
    oauth_client_available,
    workspace_supports_cimd,
)
from ucode.mcp_web_search import (
    AUTOMATIC_PROVIDER,
    EXTERNAL_PROVIDER_OVERRIDE_FLAG,
    MANAGED_ENTRY_FLAG,
    PROVIDER_ENV,
    external_provider_selected,
)
from ucode.os_compatibility import subprocess_cross_os
from ucode.os_compatibility.file_lock_cross_os import (
    acquire_exclusive_file_lock,
    release_file_lock,
)
from ucode.smart_routing import v2 as smart_routing_v2
from ucode.smart_routing.claude_hooks import (
    FIRST_PROMPT_SOCKET_ENV,
    remove_smart_routing_hooks,
    sync_smart_routing_hooks,
)
from ucode.smart_routing.claude_routing import CLAUDE_VALUE_OPTIONS
from ucode.smart_routing.config import auto_mode_enabled, version_chosen, with_default_version
from ucode.smart_routing.routing import unwrap_anthropic_gateway_model
from ucode.state import (
    CLAUDE_RELAYED_FOR_MODEL_SERVICES_KEY,
    MANAGED_OVERLAY_KEY,
    mark_tool_managed,
    save_state,
)
from ucode.string_utils import model_picker_label
from ucode.telemetry import agent_version, ucode_user_agent, ug_version
from ucode.ug_headers import published_agent_config_headers_warning, ug_headers
from ucode.ui import (
    QUIET_STARTUP_ENV,
    is_quiet_startup,
    print_note,
    print_success,
    print_warning,
)
from ucode.workspace import (
    SELECTOR_HEADER_NAMES,
    WORKSPACE_ID_ENV_VAR,
    mcp_entry_matches_workspace,
    workspace_headers,
    workspace_id_args,
)

from .args import LaunchOptions, has_explicit_model_arg
from .request_tags import request_tags_header_value

GATEWAY_MODEL_DISCOVERY_ENV_VAR = "ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY"
# If set, Claude Code launches in headless mode instead of the interactive login flow.
CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR = "CLAUDE_CODE_OAUTH_TOKEN"
CLAUDE_RELAY_BASE_URL = f"http://{LOOPBACK_HOST}:{CLAUDE_RELAY_FIXED_PORT}{CLAUDE_RELAY_PATH}"
# The session's configured default model, empty when none resolves: the recipe mod reads it
# to tell a ug launch from a foreign one and to report `default_model` for it.
CLAUDE_DEFAULT_MODEL_ENV_VAR = "UG_CLAUDE_DEFAULT_MODEL"
# The request-body field the recipe mod reports the marker as; keep in sync with the
# recipe mod's DEFAULT_MODEL_FIELD.
CLAUDE_DEFAULT_MODEL_BODY_FIELD = "default_model"
CLAUDE_CONFIG_DIR = Path.home() / ".claude"
CLAUDE_SETTINGS_PATH = CLAUDE_CONFIG_DIR / "ucode-settings.json"
CLAUDE_CODE_CONFIG_PATH = Path.home() / ".claude.json"
# Claude Code locks `.claude.json` with its own `<file>.lock`; ug's flock must use another name.
CLAUDE_CONFIG_LOCK_SUFFIX = ".ug.lock"
CLAUDE_CONFIG_LOCK_TIMEOUT_SECONDS = 5
# The default model is stored in Claude's default user settings, not the ucode settings.
CLAUDE_USER_SETTINGS_PATH = CLAUDE_CONFIG_DIR / "settings.json"
CLAUDE_BACKUP_PATH = APP_DIR / "claude-ucode-settings.backup.json"
WEB_SEARCH_MCP_STATE_KEY = "claude_web_search_mcp"
WEB_SEARCH_MODEL_PREFERENCES = (
    "system.ai.gpt-6-luna",
    "system.ai.gpt-5-mini",
)
MINIMUM_CLAUDE_VERSION = (2, 1, 323)
MINIMUM_CLAUDE_VERSION_TEXT = "2.1.323"
MANAGED_MCP_SETTINGS_KEY = "managedMcpServers"

SPEC: ToolSpec = {
    "binary": "claude",
    "package": "@anthropic-ai/claude-code",
    "display": "Claude Code",
    "config_path": CLAUDE_SETTINGS_PATH,
    "backup_path": CLAUDE_BACKUP_PATH,
}

# Retained only to identify and remove state written by the legacy persisted opt-in.
SMART_ROUTING_STATE_KEY = smart_routing_v2.LEGACY_STATE_KEY


def _parse_version(value: str) -> tuple[int, int, int] | None:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", value)
    if not match:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def smart_routing_version_supported(version: str) -> bool:
    parsed = _parse_version(version)
    return parsed is not None and parsed >= MINIMUM_CLAUDE_VERSION


def minimum_version_error() -> str | None:
    version = agent_version(SPEC["binary"])
    parsed = _parse_version(version)
    if parsed is None or parsed >= MINIMUM_CLAUDE_VERSION:
        return None
    return (
        f"ug requires Claude Code {MINIMUM_CLAUDE_VERSION_TEXT} or newer. "
        f"Your current version is Claude Code {version}."
    )


def select_web_search_model(models: list[str]) -> str | None:
    """Keep web search on its preferred models as new coding models become available."""
    models = [model.strip() for model in models if isinstance(model, str) and model.strip()]
    return next(
        (model for model in WEB_SEARCH_MODEL_PREFERENCES if model in models),
        next(iter(models), None),
    )


def _resolve_web_search_model(state: dict) -> str | None:
    """Use UG's saved search model before selecting from discovered models."""
    saved_model = state.get("web_search_model")
    if isinstance(saved_model, str) and saved_model.strip():
        return saved_model.strip()
    codex_models = state.get("codex_models") or []
    if isinstance(codex_models, list):
        return select_web_search_model(codex_models)
    return None


WEB_SEARCH_MCP_NAME = "web_search"
DENIED_MCP_SERVERS_KEY = "deniedMcpServers"
# Matches both the Unity Gateway form (`databricks-claude-opus-4-8`) and the UC
# model-services form (`system.ai.claude-opus-4-8`).
_CLAUDE_MODEL_RE = re.compile(
    r"^(?:system\.ai\.)?(?:databricks-)?claude-(opus|sonnet)-(\d+)(?:-(\d+))?(.*)$"
)

# OTLP trace-export keys owned by the managed configuration path.
CLAUDE_OTEL_TRACE_ENV_KEYS = (
    "CLAUDE_CODE_ENABLE_TELEMETRY",
    "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA",
    "OTEL_TRACES_EXPORTER",
    "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "CLAUDE_CODE_OTEL_HEADERS_HELPER_DEBOUNCE_MS",
    "CLAUDE_CODE_PROPAGATE_TRACEPARENT",
)
CLAUDE_OTEL_TRACE_PATHS = tuple(("env", key) for key in CLAUDE_OTEL_TRACE_ENV_KEYS) + (
    ("otelHeadersHelper",),
)


def _is_ug_otel_headers_helper(value: object) -> bool:
    return isinstance(value, str) and re.search(r"\botel-headers\s+--host\b", value) is not None


def _is_ug_otel_traces_endpoint(value: object) -> bool:
    if not isinstance(value, str):
        return False
    parsed = urlparse(value)
    return (
        parsed.scheme in ("http", "https")
        and bool(parsed.netloc)
        and parsed.path.rstrip("/") == "/ai-gateway/otel/v1/traces"
    )


def _settings_path_value(settings: dict, path: Sequence[str]) -> object:
    node: object = settings
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def _presumed_ug_trace_leaves(settings: dict, workspace: str) -> list:
    """Trace leaves in ``settings`` that only ug writes, for a manifest that never recorded them."""
    env = settings.get("env")
    env = env if isinstance(env, dict) else {}
    leaves: list = []
    has_ug_helper = _is_ug_otel_headers_helper(settings.get("otelHeadersHelper"))
    endpoint = env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    # Only presume OTEL env keys belong to ug when paired with ug's own helper and gateway URL,
    # so an admin's own Databricks traces URL + custom helper survives an older manifest.
    if has_ug_helper and _is_ug_otel_traces_endpoint(endpoint):
        leaves.append([["env", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"], endpoint])
        leaves.extend(
            [["env", key], value]
            for key, value in _otel_trace_env(workspace).items()
            if key != "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT" and env.get(key) == value
        )
    if has_ug_helper:
        leaves.append([["otelHeadersHelper"], settings["otelHeadersHelper"]])
    return leaves


def _otel_trace_env(workspace: str) -> dict[str, str]:
    """Build Claude Code's client-side OTLP trace configuration."""
    return {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1",
        "OTEL_TRACES_EXPORTER": "otlp",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": build_otel_traces_endpoint(workspace),
        "CLAUDE_CODE_OTEL_HEADERS_HELPER_DEBOUNCE_MS": "900000",
        "CLAUDE_CODE_PROPAGATE_TRACEPARENT": "1",
    }


# Model-selection env keys ucode manages. Existing family defaults in the enterprise-managed file
# are preserved unless Coding Agent Config explicitly supplies that family.
CLAUDE_MANAGED_MODEL_ENV_KEYS = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL_NAME",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME",
)
CLAUDE_DEFAULT_MODEL_ENV_KEYS = {
    "fable": "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "opus": "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "sonnet": "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "haiku": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
}
# Launch-scoped feature flags that ucode may write into Claude settings. These
# must be removed again when the corresponding launch flag is absent.
CLAUDE_CONDITIONAL_ENV_KEYS = ("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY",)
# Env keys ucode used to write but no longer does; stripped from the managed
# settings file on every launch so stale values never linger.
CLAUDE_REMOVED_ENV_KEYS = ("CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS",)
# Claude Code ranks these shell variables above `apiKeyHelper` and the subscription login, so a
# stray one (e.g. a LiteLLM key) would be sent to the gateway instead of ug's credential. A
# settings `env` value beats the shell's, so ug blanks them for the Claude process only.
CLAUDE_BLANKED_CREDENTIAL_ENV_KEYS = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")
CLAUDE_BLANKED_CREDENTIAL_PATHS = [["env", key] for key in CLAUDE_BLANKED_CREDENTIAL_ENV_KEYS]
# Provider switches Claude Code also honors from the shell or user settings; a stale one left over
# from using the provider directly routes around the gateway. ug blanks them like the credentials.
CLAUDE_BLANKED_PROVIDER_ENV_KEYS = (
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
    "CLAUDE_CODE_USE_MANTLE",
)
CLAUDE_BLANKED_ENV_KEYS = CLAUDE_BLANKED_CREDENTIAL_ENV_KEYS + CLAUDE_BLANKED_PROVIDER_ENV_KEYS
CLAUDE_BLANKED_ENV_PATHS = [["env", key] for key in CLAUDE_BLANKED_ENV_KEYS]
CLAUDE_MANAGED_PICKER_KEYS = ("modelPicker",)
_LEGACY_ALLOW_LIST_KEYS = ("availableModels", "enforceAvailableModels")
_LEGACY_ALLOW_LIST_PATHS = [[key] for key in _LEGACY_ALLOW_LIST_KEYS]
CLAUDE_PERMISSIONS_DENY_PATH = ["permissions", "deny"]
CLAUDE_ALLOWED_MCP_SERVERS_KEY = "allowedMcpServers"
# The managed config's harness-native settings (resolved from the manifest), and the leaves last
# skipped so the warning about them prints once rather than on every launch. What ug delivered is
# recorded in the file-keyed managed manifest instead, because the managed file is machine-wide.
SETTINGS_PASSTHROUGH_STATE_KEY = "claude_settings_passthrough"
SETTINGS_PASSTHROUGH_IGNORED_STATE_KEY = "claude_settings_passthrough_ignored"
# Settings that stop Claude Code from running hooks outside the managed file, which is where smart
# routing installs its per-launch hooks.
CLAUDE_HOOK_LOCKDOWN_KEYS = ("allowManagedHooksOnly", "disableAllHooks")
ANTHROPIC_CUSTOM_HEADERS_ENV_KEY = "ANTHROPIC_CUSTOM_HEADERS"
CLAUDE_MANAGED_CUSTOM_HEADER_NAMES = frozenset(
    {
        "x-databricks-use-coding-agent-mode",
        "user-agent",
        MODEL_PROVIDER_SERVICE_HEADER.casefold(),
        MODEL_SERVICE_PARENT_SCHEMA_HEADER.casefold(),
        SMART_ROUTER_RECIPE_HEADER.casefold(),  # Remove recipe headers written by older ug versions.
        *(name.casefold() for name in SELECTOR_HEADER_NAMES),
    }
)
# ug replaces these only when it emits them (e.g. AI_GATEWAY_REQUEST_TAGS is set); otherwise an
# existing line, such as Isaac's own request tags, is preserved.
CLAUDE_OPTIONAL_CUSTOM_HEADER_NAMES = frozenset({AI_GATEWAY_REQUEST_TAGS_HEADER.casefold()})
# These attribute inference traffic; neither selects the gateway or provider. Request tags can
# change per launch without changing the fixed relay's provider identity.
CLAUDE_OPTIONAL_ATTRIBUTION_HEADER_NAMES = frozenset(
    {
        "user-agent",
        SMART_ROUTER_RECIPE_HEADER.casefold(),
        AI_GATEWAY_REQUEST_TAGS_HEADER.casefold(),
    }
)
CLAUDE_RELAY_CREDENTIAL_HEADER_NAMES = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "api-key",
        "x-anthropic-api-key",
        "anthropic-api-key",
        "x-databricks-ai-gateway-token",
        "cookie",
        "set-cookie",
    }
)


def _apply_managed_header_lines(
    ucode_lines: list[str], managed_http_headers: dict[str, str] | None
) -> list[str]:
    """Overlay admin ``managed_http_headers`` onto ucode's header lines; admin wins by name."""
    lines_by_name: dict[str, str] = {}
    for line in ucode_lines:
        name, _separator, _value = line.partition(":")
        lines_by_name[name.strip().casefold()] = line
    for name, value in (managed_http_headers or {}).items():
        lines_by_name[name.strip().casefold()] = f"{name}: {value}"
    return list(lines_by_name.values())


def _with_workspace_selector(lines: list[str], workspace: str) -> list[str]:
    """``lines`` with the workspace selection last, so an admin header can't replace it."""
    selector = workspace_headers(workspace)
    if not selector:
        return lines
    names = {name.casefold() for name in selector}
    kept = [line for line in lines if line.partition(":")[0].strip().casefold() not in names]
    return kept + [f"{name}: {value}" for name, value in selector.items()]


def configured_paths(state: dict) -> list[str]:
    """The Claude config file ug writes; the OS-managed file is added by the dispatcher."""
    return [] if machine_wide_only() else [str(CLAUDE_SETTINGS_PATH)]


def managed_settings_path() -> Path | None:
    return _managed_settings_path()


def _managed_settings_path() -> Path | None:
    """OS-specific location of Claude Code's enterprise managed-settings.json.
    Returns None on unsupported platforms."""
    if current_os() is OS.LINUX:
        return Path("/etc/claude-code/managed-settings.json")
    elif current_os() is OS.MACOS:
        return Path("/Library/Application Support/ClaudeCode/managed-settings.json")
    elif current_os() is OS.WINDOWS:
        return windows_claude_managed_settings_path()
    return None


def _parse_managed_settings(text: str) -> dict:
    try:
        settings = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}"
        ) from exc
    if not isinstance(settings, dict):
        raise RuntimeError("the top-level JSON value must be an object")
    return settings


def read_native_settings(path: Path) -> dict:
    """Read a Claude settings object. A missing file contributes no settings."""
    text = read_managed_file(path)
    return _parse_managed_settings(text) if text is not None else {}


def get_family_defaults(
    state: dict, *, managed_config: bool, provider: str | None, parent_schema: str | None
) -> dict[str, str] | None:
    """Claude's family default models when another writer of the OS-managed settings owns them.

    A ``modelPicker`` in that file (e.g. one a launcher wrote) means its writer chooses Claude's
    models, so ug uses that file's ``ANTHROPIC_DEFAULT_*_MODEL`` values as they are instead of
    discovering its own. Returns them by family, or None when ug picks the defaults: a managed
    config, a static model list, a provider, or a model location supplies the models,
    or the file has no externally owned picker with family defaults.
    """
    if managed_config or state.get("claude_static_models") or provider or parent_schema:
        return None
    path = _managed_settings_path()
    if path is None:
        return None
    try:
        settings = read_native_settings(path)
    except (RuntimeError, ValueError):
        return None
    env = settings.get("env")
    if "modelPicker" not in settings or not isinstance(env, dict):
        return None
    ug_picker = managed_file_snapshots("claude", _parse_managed_settings).ug_picker or {}
    if "modelPicker" in ug_picker and all(
        settings.get(key) == value for key, value in ug_picker.items()
    ):
        # Our own discovered picker must not suppress discovery on the next launch.
        return None
    defaults = {
        family: model
        for family, key in CLAUDE_DEFAULT_MODEL_ENV_KEYS.items()
        if isinstance(model := env.get(key), str) and model
    }
    return defaults or None


def managed_user_agent() -> str | None:
    """The User-Agent value in Claude Code's OS-managed custom headers, if one is there."""
    path = _managed_settings_path()
    try:
        text = read_managed_file(path) if path else None
        settings = _parse_managed_settings(text) if text else {}
    except (RuntimeError, ValueError):  # ValueError: a file that isn't UTF-8
        return None
    env = settings.get("env")
    headers = env.get(ANTHROPIC_CUSTOM_HEADERS_ENV_KEY) if isinstance(env, dict) else None
    if not isinstance(headers, str):
        return None
    values = (_user_agent_header_value(line) for line in headers.split("\n"))
    return next((value for value in values if value is not None), None)


def _user_agent_header_value(line: str) -> str | None:
    """The value of a ``User-Agent`` line in ANTHROPIC_CUSTOM_HEADERS (any name casing), else None."""
    name, separator, value = line.partition(":")
    return value.strip() if separator and name.strip().casefold() == "user-agent" else None


def _dump_managed_settings(settings: dict) -> str:
    return json.dumps(settings, indent=2, sort_keys=True) + "\n"


def managed_settings_are_current(state: dict) -> bool:
    path = _managed_settings_path()
    if path is None:
        return True
    if state.get("claude_relayed"):
        required_scope = "relay-compatible"
    elif managed_writes_allowed():
        required_scope = "managed"
    else:
        required_scope = None
    return managed_file_is_verified(state, "claude", path, required_scope=required_scope)


def gateway_model_discovery_setting_is_absent() -> bool:
    """Return whether model discovery is absent from persistent Claude settings."""
    env = read_json_safe(CLAUDE_SETTINGS_PATH).get("env")
    actual = (
        env.get("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY") if isinstance(env, dict) else None
    )
    return actual is None


def managed_settings_status(state: dict) -> tuple[Path | None, str, str]:
    path = _managed_settings_path()
    status, backup = managed_file_status(state, "claude", path, parser=_parse_managed_settings)
    return path, status, backup


def revert_managed_settings() -> str:
    # ug lists the built-in guard to keep it when it creates `prependPlugins`, so revert takes it
    # out with ug's entries. When an admin has since added to the list, put the guard back: a
    # non-empty list without it turns the guard off.
    guard_listed = _CLAUDE_GUARD_MOD_ID in _managed_prepend_plugins()
    removes_parent_settings_merge = _ug_added_parent_settings_merge()

    def dump(settings: dict) -> str:
        # Value-aware rather than an owned path: an admin's later "replace" must survive revert.
        if (
            removes_parent_settings_merge
            and settings.get(CLAUDE_PARENT_SETTINGS_BEHAVIOR_PATH[0])
            == CLAUDE_PARENT_SETTINGS_BEHAVIOR
        ):
            del settings[CLAUDE_PARENT_SETTINGS_BEHAVIOR_PATH[0]]
        prepend = settings.get("prependPlugins")
        if guard_listed and isinstance(prepend, list) and prepend:
            if _CLAUDE_GUARD_MOD_ID not in prepend:
                settings["prependPlugins"] = [_CLAUDE_GUARD_MOD_ID, *prepend]
        return _dump_managed_settings(settings)

    status = revert_managed_file(
        "claude", display="Claude Code", parser=_parse_managed_settings, dumper=dump
    )
    _remove_header_mod()
    return status


def auto_configuration_enabled(managed_manifest: dict | None = None) -> bool:
    """Whether configure should write Claude Auto settings.

    A workspace that enables smart routing for Claude launches with ``DEFAULT_ENABLED_VERSION``
    unless a known version was chosen, so configure resolves the same version.
    """
    managed = (((managed_manifest or {}).get("enabled_agents") or {}).get(AGENT_CLAUDE) or {}).get(
        "smart_routing_enabled"
    ) is True
    env = with_default_version() if managed and not version_chosen() else None
    return auto_mode_enabled(env) and smart_routing_v2.smart_routing_enabled(
        env, default=False, agent=AGENT_CLAUDE
    )


def _auto_configuration_files() -> tuple[dict[Path, dict], Path | None]:
    managed_path = None if managed_settings_skipped() else _managed_settings_path()
    paths = [] if machine_wide_only() else [CLAUDE_USER_SETTINGS_PATH, CLAUDE_SETTINGS_PATH]
    if managed_path is not None:
        paths.append(managed_path)
    documents = {}
    for path in paths:
        try:
            text = (
                read_managed_file(path)
                if path == managed_path
                else (path.read_text(encoding="utf-8") if path.exists() else None)
            )
            if text is not None:
                documents[path] = _parse_managed_settings(text)
        except (OSError, RuntimeError) as exc:
            raise RuntimeError(f"Cannot read Claude Auto settings at {path}: {exc}") from exc
    return documents, managed_path


def _auto_model_targets(documents: dict[Path, dict]) -> dict[str, str]:
    from ucode.agents.claude_auto import is_auto_model

    targets = {}
    for document in documents.values():
        overrides = document.get("modelOverrides")
        if isinstance(overrides, dict):
            targets.update(
                (alias, target)
                for alias, target in overrides.items()
                if isinstance(alias, str) and is_auto_model(alias) and isinstance(target, str)
            )
    return targets


def auto_model_targets() -> dict[str, str]:
    """Capture mappings before revert restores files that may contain the saved model's target."""
    documents, _ = _auto_configuration_files()
    return _auto_model_targets(documents)


def cleanup_auto_configuration(*, alias_targets: dict[str, str] | None = None) -> None:
    """Remove UG Auto settings in the command's scope, preserving all other settings."""
    from ucode.agents.claude_auto import remove_auto_configuration

    if is_dry_run():
        return
    documents, managed_path = _auto_configuration_files()
    targets = {**(alias_targets or {}), **_auto_model_targets(documents)}
    cleaned = {}
    try:
        for path, document in documents.items():
            if path != CLAUDE_USER_SETTINGS_PATH:
                cleaned[path] = remove_auto_configuration(document, alias_targets=targets)
        if CLAUDE_USER_SETTINGS_PATH in documents:
            policy = {
                **cleaned.get(CLAUDE_SETTINGS_PATH, {}),
                **cleaned.get(managed_path, {}),
            }
            cleaned[CLAUDE_USER_SETTINGS_PATH] = remove_auto_configuration(
                documents[CLAUDE_USER_SETTINGS_PATH], alias_targets=targets, model_policy=policy
            )
    except ValueError as exc:
        raise RuntimeError(f"Cannot remove Claude Auto settings: {exc}") from exc
    changed = {path: document for path, document in cleaned.items() if document != documents[path]}
    for path in changed:
        if path.is_symlink():
            raise RuntimeError(
                f"Cannot remove Claude Auto settings through symlink {path}. "
                "Remove its Auto settings at the link target and retry."
            )
    ordered_paths = sorted(changed, key=lambda path: path != CLAUDE_USER_SETTINGS_PATH)
    if preserve_sessions():
        gated = [
            path for path in ordered_paths if path in (managed_path, CLAUDE_USER_SETTINGS_PATH)
        ]
        if gated:
            for path in gated:
                record_preserve_sessions_skip("claude", str(path))
            return
    for path in ordered_paths:
        document = changed[path]
        try:
            if path == managed_path:
                reconcile_privileged_files(
                    {path: _dump_managed_settings(document)}, display="Claude Code"
                )
            else:
                mode = path.stat().st_mode & 0o777
                atomic_write_json(path, document)
                path.chmod(mode)
        except (OSError, RuntimeError) as exc:
            raise RuntimeError(
                f"Could not remove Claude Auto settings at {path}: {exc}. Fix the file and retry."
            ) from exc


def _ug_added_parent_settings_merge() -> bool:
    snapshots = managed_file_snapshots("claude", _parse_managed_settings)
    key = CLAUDE_PARENT_SETTINGS_BEHAVIOR_PATH[0]
    return (
        key not in (snapshots.original_before_ug or {})
        and (snapshots.last_applied_by_ug or {}).get(key) == CLAUDE_PARENT_SETTINGS_BEHAVIOR
    )


def _managed_prepend_plugins() -> list:
    """The managed file's ``prependPlugins`` list, or an empty one."""
    path = _managed_settings_path()
    try:
        text = read_managed_file(path) if path is not None else None
        prepend = _parse_managed_settings(text).get("prependPlugins") if text else None
    except RuntimeError:
        return []
    return prepend if isinstance(prepend, list) else []


def _managed_relayed_conflicts(
    path: Path, *, fixed_relay: bool = False, expected_headers: str | None = None
) -> list[str]:
    """Return managed settings that would override Claude subscription relay auth."""
    text = read_managed_file(path)
    if text is None:
        return []
    try:
        settings = _parse_managed_settings(text)
    except RuntimeError as exc:
        raise RuntimeError(
            f"Cannot safely inspect Claude Code managed settings at {path}: {exc}. Repair the "
            "file or contact your administrator."
        ) from exc
    conflicts: list[str] = []
    if settings.get("apiKeyHelper"):
        conflicts.append("apiKeyHelper")
    env = settings.get("env")
    if isinstance(env, dict):
        if env.get("ANTHROPIC_BASE_URL"):
            conflicts.append("env.ANTHROPIC_BASE_URL")
        if env.get("ANTHROPIC_CUSTOM_HEADERS"):
            conflicts.append("env.ANTHROPIC_CUSTOM_HEADERS")
        for key in CLAUDE_BLANKED_CREDENTIAL_ENV_KEYS:
            if env.get(key):
                conflicts.append(f"env.{key}")
        for key in CLAUDE_BLANKED_PROVIDER_ENV_KEYS:
            value = env.get(key)
            enabled = env_bool(key, {key: value}) if isinstance(value, str) else bool(value)
            if enabled:
                conflicts.append(f"env.{key}")
    if fixed_relay and conflicts:
        return _fixed_relay_conflicts(path, settings, conflicts, expected_headers)
    return conflicts


def _fixed_relay_conflicts(
    path: Path, existing: dict, conflicts: list[str], expected_headers: str | None
) -> list[str]:
    env = existing.get("env") or {}
    trusted_endpoint = (
        isinstance(env, dict)
        and env.get("ANTHROPIC_BASE_URL") == CLAUDE_RELAY_BASE_URL
        and machine_managed_file_is_trusted(path)
    )
    if trusted_endpoint:
        conflicts = [key for key in conflicts if key != "env.ANTHROPIC_BASE_URL"]
    if "env.ANTHROPIC_CUSTOM_HEADERS" in conflicts:
        headers = _required_custom_headers(env.get(ANTHROPIC_CUSTOM_HEADERS_ENV_KEY))
        if headers is None or CLAUDE_RELAY_CREDENTIAL_HEADER_NAMES.intersection(headers):
            return conflicts
        if trusted_endpoint and headers == _required_custom_headers(expected_headers):
            conflicts.remove("env.ANTHROPIC_CUSTOM_HEADERS")
        elif not (machine_wide_only() or _explicit_configure):
            return conflicts
    if not conflicts:
        return []
    last_applied = managed_file_snapshots("claude", _parse_managed_settings).last_applied_by_ug
    if last_applied is None:
        return conflicts
    return [
        key
        for key in conflicts
        if _settings_path_value(existing, key.split("."))
        != _settings_path_value(last_applied, key.split("."))
    ]


def relayed_proxy_base_url(state: dict) -> str:
    """Loopback base URL for the relayed refresh proxy, allocating a free port
    on first call and caching it in state so config and launch agree."""
    if state.get("claude_relay_fixed_port") == CLAUDE_RELAY_FIXED_PORT:
        return CLAUDE_RELAY_BASE_URL
    port = state.get("relayed_proxy_port")
    if not isinstance(port, int):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((LOOPBACK_HOST, 0))
            port = sock.getsockname()[1]
        state["relayed_proxy_port"] = port
    return f"http://{LOOPBACK_HOST}:{port}"


def _fixed_relay_required() -> bool:
    return machine_wide_only() or managed_relay_is_pinned()


def managed_relay_is_pinned() -> bool:
    path = _managed_settings_path()
    if path is None or not machine_managed_file_is_trusted(path):
        return False
    env = (_managed_settings_doc() or {}).get("env")
    return isinstance(env, dict) and env.get("ANTHROPIC_BASE_URL") == CLAUDE_RELAY_BASE_URL


def _web_search_mcp_entry(
    workspace: str,
    search_model: str,
    profile: str | None = None,
) -> dict:
    """Stdio MCP server entry pointing at `ug mcp web-search`. Resolves
    the absolute path to the `ug` binary so launchers without the right
    PATH (e.g. desktop GUI launchers) still find it."""
    env: dict[str, str] = {
        "DATABRICKS_HOST": workspace,
        "UCODE_WEB_SEARCH_MODEL": search_model,
    }
    if profile:
        env["DATABRICKS_CONFIG_PROFILE"] = profile
    workspace_args = workspace_id_args(workspace)
    if workspace_args:
        env[WORKSPACE_ID_ENV_VAR] = workspace_args[1]
    return {
        "type": "stdio",
        "command": ug_binary(),
        "args": ["mcp", "web-search", MANAGED_ENTRY_FLAG],
        "env": env,
    }


def _claude_request_headers(
    workspace: str,
    *,
    provider: str | None = None,
    parent_schema: str | None = None,
    managed_http_headers: dict[str, str] | None = None,
) -> str:
    # ANTHROPIC_CUSTOM_HEADERS is parsed as `key: value` pairs separated by
    # newlines (Anthropic SDK convention). Setting User-Agent here overrides
    # the SDK's default UA on outbound requests so the gateway can attribute
    # traffic to ucode.
    user_agent = ucode_user_agent(ug_version(), f"claude/{agent_version('claude')}")
    header_lines = [
        "x-databricks-use-coding-agent-mode: true",
        f"User-Agent: {user_agent}",
    ]
    if provider:
        header_lines.append(f"{MODEL_PROVIDER_SERVICE_HEADER}: {provider}")
    elif parent_schema:
        header_lines.append(f"{MODEL_SERVICE_PARENT_SCHEMA_HEADER}: {parent_schema}")
    request_tags = request_tags_header_value()
    if request_tags:
        header_lines.append(f"{AI_GATEWAY_REQUEST_TAGS_HEADER}: {request_tags}")
    return "\n".join(
        _with_workspace_selector(
            _apply_managed_header_lines(header_lines, managed_http_headers), workspace
        )
    )


# Any of these in a model id means it could be Claude, so the launch keeps tool search on.
_CLAUDE_MARKERS = ("claude", "anthropic", *ANTHROPIC_FAMILIES)


def _could_be_claude(model: str) -> bool:
    return any(marker in model.lower() for marker in _CLAUDE_MARKERS)


def _provider_reaches_only_non_claude_models(
    provider: str | None,
    provider_models: dict[str, str] | None,
    env: dict[str, str],
    picker_catalog: AnthropicModelCatalog | None,
) -> bool:
    """Whether a Model Provider Service launch can reach only models other than Claude.

    With the provider header a session reaches only that service's targets, which the picker
    catalog lists, plus the models the launch pins and the service's Claude targets (which Claude
    Code's own model names reach). A family shortcut row resolves through its pinned model; an
    unpinned one falls back to Claude Code's own Claude model."""
    if (
        not provider
        or picker_catalog is None
        or not picker_catalog.complete
        or not picker_catalog.model_ids
    ):
        return False
    pins = {family: env.get(key) for family, key in CLAUDE_DEFAULT_MODEL_ENV_KEYS.items()}
    models = [env.get("ANTHROPIC_MODEL"), *pins.values(), *(provider_models or {}).values()]
    for model in picker_catalog.model_ids:
        if model in pins and not pins[model]:
            return False
        models.append(pins.get(model) or model)
    return not any(model and _could_be_claude(model) for model in models)


def render_overlay(
    workspace: str,
    model: str | None,
    claude_models: dict[str, str] | None = None,
    disable_web_search: bool = False,
    profile: str | None = None,
    use_pat: bool = False,
    custom_oauth: CustomOAuthConfig | None = None,
    provider: str | None = None,
    provider_models: dict[str, str] | None = None,
    relayed: bool = False,
    relayed_base_url: str | None = None,
    route_root_model: str | None = None,
    custom_model: str | None = None,
    parent_schema: str | None = None,
    static_models: list[str] | None = None,
    otel_tracing: bool = False,
    picker_catalog: AnthropicModelCatalog | None = None,
    managed_http_headers: dict[str, str] | None = None,
) -> tuple[dict, list[list[str]]]:
    """Return (overlay, managed_key_paths) for Claude settings.json.

    NOTE: MCP servers are NOT written here. Claude Code reads `mcpServers`
    from `~/.claude.json`, not `~/.claude/settings.json` — registration goes
    through `claude mcp add-json` (see `_register_web_search_mcp`).

    When `provider` is set (a `<catalog>.<schema>.<name>` Model Provider
    Service), the request is routed to that external provider via the
    `Databricks-Model-Provider-Service` header. An Anthropic-backed provider
    understands Claude Code's own canonical model names, so no model id is
    pinned. A Bedrock-backed provider exposes different model ids (e.g.
    `us.anthropic.claude-sonnet-4-6`), passed in `provider_models` by family —
    those get pinned via the `ANTHROPIC_DEFAULT_*_MODEL` env vars.

    When `relayed` is set (a credential-less Anthropic subscription-relay MPS,
    Claude Max/Team/Enterprise), Claude Code's own keychain OAuth must remain the
    `Authorization` credential, so no `apiKeyHelper` is written (it would outrank
    the subscription OAuth). The Databricks credential rides in the
    `X-Databricks-AI-Gateway-Token` swap header, injected per request by a local
    refresh proxy at `relayed_base_url` — not written here."""
    if relayed:
        if not relayed_base_url:
            raise RuntimeError("Relayed launch requires a proxy base URL.")
        base_url = relayed_base_url
    else:
        base_url = build_tool_base_url("claude", workspace)
    env: dict[str, str] = {
        "ANTHROPIC_BASE_URL": base_url,
        "ANTHROPIC_CUSTOM_HEADERS": _claude_request_headers(
            workspace,
            provider=provider,
            parent_schema=parent_schema,
            managed_http_headers=managed_http_headers,
        ),
        "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": "900000",
        # 1h prompt caching needs the extended-cache-ttl beta header, which
        # Claude Code only sends when experimental betas are enabled — so we must
        # not set CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS (see CLAUDE_REMOVED_ENV_KEYS).
        "ENABLE_PROMPT_CACHING_1H": "1",
        "ENABLE_TOOL_SEARCH": "true",
        "CLAUDE_CODE_USE_GATEWAY": "1",
        # Also outrank the subscription login, so relayed launches blank them too.
        **dict.fromkeys(CLAUDE_BLANKED_CREDENTIAL_ENV_KEYS, ""),
        **dict.fromkeys(CLAUDE_BLANKED_PROVIDER_ENV_KEYS, ""),
    }
    # Intentionally NOT setting ANTHROPIC_MODEL by default. Setting it produces a
    # duplicate catalog row in Claude Code's /model picker (e.g. "Opus 4.8 (1M
    # context) ✓") on top of the family-alias row from ANTHROPIC_DEFAULT_OPUS_MODEL.
    # Without it, Default resolves through the pinned family alias and the picker
    # shows only one row per model. `ucode claude -- --model X` still overrides for
    # a single session via Claude Code's own --model flag.
    #
    # Routed launches and custom provider deployments need an explicit root model
    # because their chosen target may not resolve through a family alias.
    _ = model  # API stability; no longer pinned via env.
    if route_root_model:
        env["ANTHROPIC_MODEL"] = maybe_add_gpt_1m_suffix(route_root_model)
    elif provider and provider_models and provider_models.get("default"):
        env["ANTHROPIC_MODEL"] = provider_models["default"]
    # A Bedrock-backed provider needs its provider-side ids pinned verbatim
    # (Claude Code's canonical names aren't routable there). These come from the
    # service's targets, already de-duped to one id per family upstream.
    if provider and provider_models and not route_root_model:
        if provider_models.get("opus"):
            env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = provider_models["opus"]
        if provider_models.get("sonnet"):
            env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = provider_models["sonnet"]
        if provider_models.get("haiku"):
            env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = provider_models["haiku"]
    # With an Anthropic Model Provider Service, the header routes to the external
    # provider and Claude Code's own canonical model names are sent verbatim —
    # pinning a Databricks model id here would mislabel the picker and isn't
    # routable. A pinned root model (ANTHROPIC_MODEL) does not displace the family defaults:
    # configure and a plain launch must write the same ones.
    elif claude_models and not provider and not parent_schema:
        # Picker rows show the raw routable id (e.g. "system.ai.claude-opus-4-8[1m]")
        # so users can see which gateway-routable model is behind each shortcut.
        # We deliberately don't set the `_NAME` companion env vars — the raw id
        # is more useful than a friendly label for debugging gateway routing.
        for family, key in CLAUDE_DEFAULT_MODEL_ENV_KEYS.items():
            if family_model := claude_models.get(family):
                env[key] = (
                    _maybe_add_1m_suffix(family_model)
                    if family in ("opus", "sonnet")
                    else family_model
                )
    # Tool search sends deferred tools and tool references, which the gateway serves only for
    # Claude. A provider launch that can reach no Claude model loads its tools up front instead.
    if _provider_reaches_only_non_claude_models(provider, provider_models, env, picker_catalog):
        env["ENABLE_TOOL_SEARCH"] = "false"
    # Relayed omits apiKeyHelper so Claude Code's subscription OAuth stays the
    # Authorization credential; every other path uses it as the gateway auth.
    overlay: dict = {"env": env}
    if relayed:
        keys = [["env", k] for k in env]
    else:
        if custom_oauth:
            overlay["apiKeyHelper"] = build_custom_auth_shell_command(workspace, custom_oauth)
        else:
            overlay["apiKeyHelper"] = build_auth_shell_command(workspace, profile, use_pat=use_pat)
        keys = [["apiKeyHelper"]] + [["env", k] for k in env]

    # Disable Claude Code's built-in WebSearch: it declares Anthropic's hosted
    # `web_search_20250305` server tool, which the Databricks gateway rejects
    # (HTTP 400: "Input tag 'web_search_20250305' ... does not match"), so the
    # model wastes a turn on it before falling back. A *bare* `permissions.deny`
    # entry removes the tool from Claude's context entirely, so it is never
    # advertised to the model nor sent to the gateway. (Claude Code has no
    # `disabledTools` setting — the `permissions` block is the only settings.json
    # mechanism for built-in tools; a bare tool name in `deny` drops it, whereas
    # a scoped rule like `WebSearch(*)` would leave it advertised.) The
    # replacement `web_search` MCP server is registered separately via the
    # claude CLI. A launch can opt out of this deny for its own session
    # (see `_enable_server_side_web_search`).
    if disable_web_search:
        overlay["permissions"] = {"deny": ["WebSearch"]}
        keys.append(["permissions", "deny"])

    # A relayed launch from a static list (no provider) still owes the admin's model list.
    if static_models and not provider and not parent_schema:
        overlay["modelPicker"] = {
            "replaceBuiltInOptions": True,
            "options": [
                {"model": maybe_add_gpt_1m_suffix(m), "label": model_picker_label(m)}
                for m in static_models
            ],
        }
        keys += [[key] for key in CLAUDE_MANAGED_PICKER_KEYS]
    elif picker_catalog and picker_catalog.model_ids and not relayed:
        overlay["modelPicker"] = {
            "replaceBuiltInOptions": True,
            "options": [
                _picker_option(
                    maybe_add_gpt_1m_suffix(model),
                    picker_catalog.model_id_to_display_name.get(model) or model_picker_label(model),
                    picker_catalog.model_id_to_description.get(model),
                )
                for model in picker_catalog.model_ids
            ],
        }
        keys.append(["modelPicker"])

    for option in overlay.get("modelPicker", {}).get("options", []):
        display_model = unwrap_anthropic_gateway_model(option["model"])
        if display_model != option["model"] and not option.get("description"):
            option["description"] = f"Managed by your organization ({display_model})"

    if otel_tracing:
        otel_env = _otel_trace_env(workspace)
        env.update(otel_env)
        overlay["otelHeadersHelper"] = build_otel_headers_shell_command(
            workspace, profile, use_pat=use_pat
        )
        keys += [["env", key] for key in otel_env] + [["otelHeadersHelper"]]

    return overlay, keys


_CLAUDE_PICKER_LABEL_RE = re.compile(
    rf"^Claude ({'|'.join(f.capitalize() for f in ANTHROPIC_FAMILIES)}) (\d+(?:\.\d+)*)$",
    re.IGNORECASE,
)


def _picker_option(model: str, label: str, description: str | None = None) -> dict[str, str]:
    option = {"model": model, "label": label}
    if description:
        option["description"] = description
    match = _CLAUDE_PICKER_LABEL_RE.fullmatch(label)
    if match:
        family, version = match.groups()
        option["behavesAs"] = f"claude-{family.lower()}-{version.replace('.', '-')}"
    return option


def _maybe_add_1m_suffix(model: str) -> str:
    """Add Claude Code's `[1m]` hint to Claude Opus/Sonnet 4.6+ ids and GPT ids except gpt-oss."""
    if model.endswith("[1m]"):
        return model
    match = _CLAUDE_MODEL_RE.match(model)
    if not match:
        return maybe_add_gpt_1m_suffix(model)

    family, major_raw, minor_raw, _ = match.groups()
    major = int(major_raw)
    minor = int(minor_raw or 0)
    should_suffix = (family == "opus" and (major, minor) >= (4, 6)) or (
        family == "sonnet" and (major, minor) >= (4, 6)
    )
    return f"{model}[1m]" if should_suffix else model


def default_model_picker_catalog(
    defaults: dict[str, str],
    *,
    provider: str | None = None,
    launch_model: str | None = None,
    discovered_catalog: AnthropicModelCatalog | None = None,
) -> AnthropicModelCatalog:
    """Build a replacement picker catalog from managed defaults and discovered models."""

    model_ids: list[str] = []
    display_names: dict[str, str] = {}
    descriptions: dict[str, str] = {}
    for family, raw_model in defaults.items():
        model = raw_model
        label = model_picker_label(model.removesuffix("[1m]"))
        if provider is not None:
            # Family shortcuts stay distinct from catalog rows for the same target.
            model = family
            label = f"Default {family.title()}"
            descriptions[model] = raw_model
        elif family in ("opus", "sonnet"):
            # Match the current model's exact id so Claude does not append a duplicate row.
            if launch_model and model.removesuffix("[1m]") == launch_model.removesuffix("[1m]"):
                model = launch_model
            else:
                model = _maybe_add_1m_suffix(model)
        if model in model_ids:
            continue
        model_ids.append(model)
        display_names[model] = label

    if discovered_catalog is not None:
        for model in discovered_catalog.model_ids:
            if model not in model_ids:
                model_ids.append(model)
            if label := discovered_catalog.model_id_to_display_name.get(model):
                display_names[model] = label
            if description := discovered_catalog.model_id_to_description.get(model):
                descriptions[model] = description

    return AnthropicModelCatalog(
        model_ids=model_ids,
        model_id_to_display_name=display_names,
        model_id_to_description=descriptions,
        error_msg=discovered_catalog.error_msg if discovered_catalog is not None else None,
        complete=discovered_catalog is not None and discovered_catalog.complete,
    )


@dataclass(frozen=True)
class ManagedModelInputs:
    """Model inputs ``write_tool_config`` derives from a managed config for the plain source.

    ``ug configure`` and a plain launch both build this, so the files Claude reads cannot differ
    between them. Per-launch choices (budget recommendation, ``--model``) are not part of it.
    """

    coding_agent_config_defaults: dict[str, str]
    route_root_model: str | None
    picker_catalog: AnthropicModelCatalog | None


def _admin_owns_picker(
    state: dict, *, provider: str | None = None, parent_schema: str | None = None
) -> bool:
    """Whether an admin-authored ``modelPicker`` in ``agent_native_config`` owns the picker.

    The ownership table reserves ``CLAUDE_MANAGED_PICKER_KEYS`` only under the ``models``
    feature (a static list, a provider, or a UC location); with none of those, a
    ``modelPicker`` the admin authored is theirs and ug's derived catalog stands down.
    ``availableModels`` and ``enforceAvailableModels`` never stand it down: they filter the
    picker's rows rather than replace them.
    """
    if provider or parent_schema or state.get("claude_static_models"):
        return False
    return "modelPicker" in (state.get(SETTINGS_PASSTHROUGH_STATE_KEY) or {})


def managed_model_inputs(state: dict, managed: dict | None) -> ManagedModelInputs:
    """The managed-file model inputs for a Claude source with no provider or UC location.

    The root model is the admin's ``default_model`` only. A budget recommendation or ``--model``
    must reach the session through Claude Code's own ``--model`` flag, never the managed file.
    """
    if managed is None:
        return ManagedModelInputs({}, None, None)
    defaults = managed_resolve.managed_claude_family_models(managed) or {}
    root_model = managed_resolve.managed_default_model(managed, "claude")
    picker_catalog = None
    # An admin-authored picker in agent_native_config outranks the derived default catalog.
    if defaults and not state.get("claude_static_models") and not _admin_owns_picker(state):
        picker_catalog = default_model_picker_catalog(defaults, launch_model=root_model)
    return ManagedModelInputs(defaults, root_model, picker_catalog)


def picker_row_model(catalog: AnthropicModelCatalog | None, model: str) -> str:
    """``model`` as the picker catalog lists it, so Claude Code matches that row and adds none.

    A family row may carry a ``[1m]`` suffix the model lacks; only the exact id counts as a match.
    """
    if catalog is not None:
        for row in catalog.model_ids:
            if row.removesuffix("[1m]") == model.removesuffix("[1m]"):
                return row
    return model


def _enforce_model_default_hierarchy(
    family: str,
    *,
    coding_agent_config_defaults: dict[str, str],
    settings_file_existing_defaults: dict[str, str],
    ucode_defaults: dict[str, str],
    ucode_last_written_defaults: dict[str, str],
    enforced_models: list[str] | None,
    add_1m_suffix: bool = True,
) -> str | None:
    """Resolve one Claude family's managed-file default model.

    An existing managed-file default ucode did not write itself (it differs from ucode's last write)
    is an administrator's, so it is preserved verbatim. Otherwise the value is ucode's own or unset,
    so ucode re-derives it from the coding-agent config, then discovery, resetting a value carried
    over from a previous workspace, and drops the result when an enforced model list excludes it.
    """
    selected = coding_agent_config_defaults.get(family)
    if selected is None:
        existing = settings_file_existing_defaults.get(family)
        if existing is not None and existing != ucode_last_written_defaults.get(family):
            return existing
        selected = ucode_defaults.get(family)
    if selected is None:
        return None
    if add_1m_suffix and family in ("opus", "sonnet"):
        selected = _maybe_add_1m_suffix(selected)
    if enforced_models is not None and selected.split("[", 1)[0] not in enforced_models:
        return None
    return selected


def add_claude_mcp_server(
    name: str,
    server: list[str] | dict,
    scope: str = MCP_USER_SCOPE,
    *,
    always_load: bool = False,
) -> None:
    # Three registration shapes share this helper. The plain proxy path passes an
    # argv list (`ug mcp-proxy ...`), registered via `claude mcp add ... -- <argv>`
    # where `--` fences the proxy's own flags off from claude's parser. The
    # web_search server passes a full stdio entry dict with its own env, which only
    # `add-json` can express — so a dict routes there. Finally, `always_load` (the
    # skills registry) needs `alwaysLoad: true`, which plain `mcp add` can't set, so
    # build a stdio entry dict and route it to add-json too.
    # ucode.mcp imports this module at load time, so the shared CLI runner is imported lazily.
    from ucode.mcp import _run_agent_mcp_cli

    if isinstance(server, dict):
        cmd = ["claude", "mcp", "add-json", name, json.dumps(server), "-s", scope]
    elif always_load:
        entry = {
            "type": "stdio",
            "command": server[0],
            "args": list(server[1:]),
            "alwaysLoad": True,
        }
        cmd = ["claude", "mcp", "add-json", name, json.dumps(entry), "-s", scope]
    else:
        cmd = ["claude", "mcp", "add", name, "-s", scope, "--", *server]
    try:
        _run_agent_mcp_cli(
            cmd,
            action=f"Failed to add MCP server '{name}' via claude CLI",
            timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Timed out adding MCP server '{name}' via claude CLI. "
            "Check that `claude` responds, then retry."
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"Failed to add MCP server '{name}' via claude CLI: "
            f"{escape(subprocess_cross_os.failure_detail(exc))}"
        ) from exc


def add_claude_http_mcp_server(
    name: str,
    url: str,
    scope: str = MCP_USER_SCOPE,
    *,
    client_id: str = CLAUDE_CODE_CIMD_CLIENT_ID,
    callback_port: int = MCP_OAUTH_CALLBACK_PORT,
) -> None:
    """Register a Databricks MCP endpoint as a **direct HTTP** server so Claude
    Code is the OAuth client and drives the RFC 8707 connection login itself.

    Unlike the stdio proxy (which injects a plain workspace token and hides the
    per-user connection state), a direct HTTP server lets Claude Code do MCP OAuth
    against ``/oidc`` with the ``resource`` indicator: on a missing/expired
    connection credential, ``/mcp`` shows "needs authentication" and Authenticate
    runs the login (``/oidc`` -> ``/mcp-service-login``). The callback port is
    arbitrary because ``/oidc`` ignores it for loopback redirects."""
    from ucode.mcp import _run_agent_mcp_cli

    cmd = [
        "claude",
        "mcp",
        "add",
        "--transport",
        "http",
        "-s",
        scope,
        *(["--client-id", client_id] if client_id else []),
        "--callback-port",
        str(callback_port),
        name,
        url,
    ]
    try:
        _run_agent_mcp_cli(
            cmd,
            action=f"Failed to add HTTP MCP server '{name}' via claude CLI",
            timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Timed out adding HTTP MCP server '{name}' via claude CLI. "
            "Check that `claude` responds, then retry."
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"Failed to add HTTP MCP server '{name}' via claude CLI: "
            f"{escape(subprocess_cross_os.failure_detail(exc))}"
        ) from exc


def remove_claude_mcp_server(name: str, scope: str) -> bool:
    # Imported lazily: `_is_missing_mcp_server_output` is a shared CLI-output matcher
    # in ucode.mcp (used by the codex/gemini removers too), and ucode.mcp imports
    # this module at load time — a function-level import avoids that cycle.
    from ucode.mcp import _is_missing_mcp_server_output, _run_agent_mcp_cli

    try:
        _run_agent_mcp_cli(
            ["claude", "mcp", "remove", name, "-s", scope],
            action=f"Failed to remove MCP server '{name}' via claude CLI",
            timeout=30,
        )
        return True
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Timed out removing MCP server '{name}' from {scope} scope via claude CLI. "
            "Check that `claude` responds, then retry."
        ) from exc
    except subprocess.CalledProcessError as exc:
        output = f"{exc.stderr or ''}\n{exc.stdout or ''}"
        if _is_missing_mcp_server_output(output):
            return False
        raise RuntimeError(f"Failed to remove MCP server '{name}' via claude CLI.") from exc


def user_stdio_mcp_entry(argv: list[str], *, always_load: bool = False) -> dict:
    """The user-scope ``mcpServers`` entry that ``claude mcp add ... -- <argv>`` writes.

    Mirrors the CLI's on-disk shape so a batched direct write is what the CLI would have produced:
    a plain stdio server carries an empty ``env`` map, while the skills registry's ``alwaysLoad``
    entry carries that flag instead (as ``add-json`` writes it)."""
    entry: dict = {"type": "stdio", "command": argv[0], "args": list(argv[1:])}
    if always_load:
        entry["alwaysLoad"] = True
    else:
        entry["env"] = {}
    return entry


def claude_user_settings_path() -> Path:
    """Return the user settings path for Claude's active config directory."""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(config_dir) / "settings.json" if config_dir else CLAUDE_USER_SETTINGS_PATH


def claude_code_config_path() -> Path:
    """Claude Code's global config file (user-scope ``mcpServers``, feature cache, auth state):
    ``$CLAUDE_CONFIG_DIR/.claude.json`` when that env var is set (the ``claude`` CLI honors it),
    else the default ``~/.claude.json``. ug elsewhere shells out to the CLI, which resolves this
    itself; a direct write must resolve the same path or it silently writes to a file Claude never
    reads."""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(config_dir) / ".claude.json" if config_dir else CLAUDE_CODE_CONFIG_PATH


def _read_claude_config_for_rewrite(path: Path) -> dict | None:
    """Read ``path`` for a full rewrite: ``{}`` when absent, the parsed object when present and
    valid, and ``None`` when present but not a parseable JSON object — so a caller never overwrites
    (and destroys) a config it could not read."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _update_claude_config(path: Path, mutate: Callable[[dict], bool]) -> bool:
    """Read-modify-write Claude's ``.claude.json`` at ``path`` under an exclusive file lock.

    ``mutate`` edits the loaded dict in place (``{}`` when the file is absent) and returns True to
    write it back. The re-read happens inside the lock, so concurrent ug processes don't lose each
    other's changes; the write is atomic and keeps the file's mode, since the file also holds
    Claude's auth state. Returns False, without writing, when the file isn't a JSON object. Raises
    ``RuntimeError`` on a lock timeout or a failed write. Claude Code's own writes don't take this
    lock, so a race with it remains possible."""
    if is_dry_run():
        config = _read_claude_config_for_rewrite(path)
        if config is not None and mutate(config):
            if preserve_sessions():
                record_preserve_sessions_skip("claude", str(path))
            else:
                write_json_file(path, config)
        return config is not None
    ensure_parent_dir(path)
    try:
        with path.with_name(path.name + CLAUDE_CONFIG_LOCK_SUFFIX).open("a+b") as lock_file:
            acquire_exclusive_file_lock(lock_file, timeout=CLAUDE_CONFIG_LOCK_TIMEOUT_SECONDS)
            try:
                config = _read_claude_config_for_rewrite(path)
                if config is not None and mutate(config):
                    if preserve_sessions():
                        record_preserve_sessions_skip("claude", str(path))
                    else:
                        mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
                        atomic_write_json(path, config)
                        os.chmod(path, mode)
                return config is not None
            finally:
                release_file_lock(lock_file)
    except TimeoutError as exc:
        raise RuntimeError(f"Timed out waiting for another ug process to update {path}") from exc
    except OSError as exc:
        raise RuntimeError(f"Failed to write config file: {path}") from exc


CLAUDE_HOOKS_MODULES_GATE = "tengu_plugin_hooks_modules"


def ensure_hooks_modules_gate() -> None:
    """Force Claude Code's mods rollout gate on in its cached feature flags.

    Claude Code loads hooks modules (mods) from installed plugins only when the
    ``tengu_plugin_hooks_modules`` gate is on, and no settings key can force it on. The only
    source is the feature cache in ``.claude.json``, so seed ``true`` there before each launch.
    A stale top-level copy of the gate is dropped. Best-effort: an unreadable file is left alone
    and a write failure never blocks the launch. An already-enabled cache needs no write lock;
    updates still re-read the file under the lock to preserve other ug writers' changes."""

    def mutate(config: dict) -> bool:
        features = config.get("cachedGrowthBookFeatures")
        if not isinstance(features, dict):
            features = config["cachedGrowthBookFeatures"] = {}
        if (
            features.get(CLAUDE_HOOKS_MODULES_GATE) is True
            and CLAUDE_HOOKS_MODULES_GATE not in config
        ):
            return False
        config.pop(CLAUDE_HOOKS_MODULES_GATE, None)
        features[CLAUDE_HOOKS_MODULES_GATE] = True
        return True

    try:
        path = claude_code_config_path()
        config = _read_claude_config_for_rewrite(path)
        if config is not None and not mutate(config):
            return
        # Never write the optimistic snapshot: another process may have changed it.
        _update_claude_config(path, mutate)
    except (OSError, RuntimeError):
        _debug("Could not enable the Claude Code mods gate", traceback.format_exc())


def can_batch_initial_mcp_registration() -> bool:
    """Leave existing or uncertain project/local scopes to the CLI's normal cleanup."""
    try:
        config = _read_claude_config_for_rewrite(claude_code_config_path())
        if config is None or config.get("projects", {}) != {} or config.get("mcpServers", {}) != {}:
            return False
        cwd = Path.cwd()
        for directory in (cwd, *cwd.parents):
            try:
                (directory / ".mcp.json").lstat()
            except FileNotFoundError:
                continue
            return False
    except OSError:
        return False
    return True


def write_user_mcp_servers(add: dict[str, dict], remove: set[str]) -> set[str]:
    """Apply ``add``/``remove`` to Claude's user-scope ``mcpServers`` (``~/.claude.json``, or under
    ``$CLAUDE_CONFIG_DIR``) in a single read-modify-write, instead of one ``claude mcp`` subprocess
    per server (each ~0.3-0.8s; a large managed set is otherwise dozens of them run serially). The
    developer's own servers and every other key in the file are preserved. Returns the subset of
    ``remove`` names that were actually present (so callers can report only real removals).

    If the file exists but can't be parsed as a JSON object, we must not clobber it. Defer to the
    CLI when available; otherwise report the invalid config."""
    removed: set[str] = set()
    path = claude_code_config_path()

    def mutate(config: dict) -> bool:
        had_key = "mcpServers" in config and isinstance(config.get("mcpServers"), dict)
        servers = copy.deepcopy(config["mcpServers"]) if had_key else {}
        before = copy.deepcopy(servers)
        pending_removed = {name for name in remove if name in servers}
        for name in remove:
            servers.pop(name, None)
        servers.update(add)
        if servers == before and (had_key or not add):
            return False
        if preserve_sessions():
            record_preserve_sessions_skip("claude", str(path))
            return False
        removed.update(pending_removed)
        config["mcpServers"] = servers
        return True

    if not _update_claude_config(path, mutate):
        if (add or remove) and preserve_sessions():
            record_preserve_sessions_skip("claude", str(path))
            return set()
        if shutil.which("claude") is None:
            raise RuntimeError(
                f"Claude Code config at {path} is invalid. Fix it or install the CLI."
            )
        for name in remove:
            if remove_claude_mcp_server(name, MCP_USER_SCOPE):
                removed.add(name)
        for name, entry in add.items():
            if entry.get("type") == "http":
                oauth = entry.get("oauth") or {}
                add_claude_http_mcp_server(
                    name,
                    entry["url"],
                    client_id=oauth.get("clientId", CLAUDE_CODE_CIMD_CLIENT_ID),
                    callback_port=oauth.get("callbackPort", MCP_OAUTH_CALLBACK_PORT),
                )
            else:
                add_claude_mcp_server(name, entry, MCP_USER_SCOPE)
    return removed


def managed_mcp_uses_managed_file(workspace: str, *, use_pat: bool) -> bool:
    """Whether Claude's managed MCP servers belong in the OS-managed file rather than user scope.

    The OS-managed ``managedMcpServers`` key is additive (it never touches the developer's own
    servers) but Claude Code reads it only from a real managed source, and only as a remote HTTP
    server it can drive OAuth against itself. So it fits only when the platform supports the sudo
    reconcile, the run may write it (``ug configure``, or an interactive run), the developer is not
    on PAT auth (which needs the stdio proxy), no workspace selection applies (a host that serves
    several workspaces drops it from its OAuth metadata, so Claude's own OAuth can't reach the
    workspace), and the workspace publishes the pinned CIMD client. Other cases use user scope."""
    return (
        managed_files_supported()
        and managed_writes_allowed()
        and not use_pat
        and not workspace_headers(workspace)
        and workspace_supports_cimd(workspace)
        and oauth_client_available(workspace, CLAUDE_CODE_CIMD_CLIENT_ID)
    )


def managed_mcp_entry(url: str, *, client_id: str = CLAUDE_CODE_CIMD_CLIENT_ID) -> dict:
    """A ``managedMcpServers`` entry: a direct HTTP server Claude Code drives OAuth against itself.

    Mirrors :func:`add_claude_http_mcp_server` with the pinned CIMD client."""
    oauth = {"callbackPort": MCP_OAUTH_CALLBACK_PORT, "clientId": client_id}
    return {
        "type": "http",
        "url": url,
        "oauth": oauth,
    }


def reconcile_managed_mcp(
    state: dict, servers: dict[str, dict], *, also_registered: Iterable[str] = ()
) -> bool:
    """Overwrite ug's ``managedMcpServers`` in Claude's OS-managed file with ``servers``.

    ``servers`` is the freshly resolved managed set keyed by name; an empty map clears the key. The
    managed file is the source of truth, so this is a wipe-and-rewrite, not a diff. Every other
    managed key is preserved, including the model configuration ug wrote earlier this run and any
    admin-authored policy. Returns True when the managed file is the delivery mechanism (written or
    already current), False when it cannot be used (unsupported platform, or a run that may not
    write it),
    so the caller routes those servers to the user-scope registration instead.

    ``also_registered`` names the servers ug registers in Claude outside this file this run (the
    user-scope fallback), so an admin's ``agent_native_settings`` MCP allowlist keeps admitting them.
    """
    path = _managed_settings_path()
    if path is None or managed_settings_skipped() or not managed_writes_allowed():
        return False
    if path.is_symlink():
        raise RuntimeError(
            f"Refusing to use Claude Code managed settings through symlink {path}. Replace it "
            "with a regular file or contact your administrator."
        )
    current_text = read_managed_file(path)
    try:
        existing = _parse_managed_settings(current_text) if current_text is not None else {}
    except RuntimeError as exc:
        raise RuntimeError(
            f"Cannot safely update Claude Code managed settings at {path}: {exc}. ucode did not "
            "modify the file. Repair it or contact your administrator."
        ) from exc
    desired = copy.deepcopy(existing)
    if servers:
        desired[MANAGED_MCP_SETTINGS_KEY] = servers
    else:
        desired.pop(MANAGED_MCP_SETTINGS_KEY, None)
    admin_allowlist = _delivered_admin_allowlist()
    desired = _allow_ug_mcp_servers(
        desired,
        admin_allowlist,
        _ug_registered_mcp_names(
            state,
            servers,
            web_search=bool(state.get(WEB_SEARCH_MCP_STATE_KEY)),
            also=also_registered,
        ),
    )
    # Nothing to change: never create or rewrite the file just to restate it.
    if desired == existing:
        return True
    if preserve_sessions():
        record_preserve_sessions_skip("claude", str(path))
        return False
    owned_paths = [[MANAGED_MCP_SETTINGS_KEY]]
    if admin_allowlist is not None:
        owned_paths.append([CLAUDE_ALLOWED_MCP_SERVERS_KEY])
    try:
        reconcile_managed_file(
            path,
            _dump_managed_settings(desired),
            tool="claude",
            display="Claude Code",
            owned_paths=owned_paths,
            parser=_parse_managed_settings,
        )
    except ManagedFileWriteUnavailable:
        # Without --global the caller falls back to user scope; `--global` has no fallback, so a
        # denied write must fail the run rather than leave the servers silently undelivered.
        if machine_wide_only():
            raise
        return False
    # Preserve the scope the model reconcile recorded (e.g. relay-compatible); an MCP-only write only
    # refreshes the fingerprint, it does not change how the file relates to the model settings.
    mark_managed_file_verified(state, "claude", path, scope=managed_file_scope(state, "claude"))
    return True


def read_managed_mcp_urls(workspace: str | None = None) -> dict[str, str]:
    """``{name: url}`` for ug's managed MCP servers in Claude's OS-managed file (empty if none).

    Read-only, for ``ug mcp list`` to tag managed servers now that the managed file is their source
    of truth rather than ug state."""
    path = _managed_settings_path()
    if path is None:
        return {}
    try:
        text = read_managed_file(path)
        settings = _parse_managed_settings(text) if text else {}
    except RuntimeError:
        return {}
    servers = settings.get(MANAGED_MCP_SETTINGS_KEY)
    if not isinstance(servers, dict):
        return {}
    return {
        name: entry["url"]
        for name, entry in servers.items()
        if isinstance(entry, dict)
        and isinstance(entry.get("url"), str)
        and (workspace is None or mcp_entry_matches_workspace(entry, workspace))
    }


def _register_web_search_mcp(
    workspace: str,
    search_model: str,
    profile: str | None = None,
    *,
    previous_entry: object = None,
) -> bool:
    """Register (or replace) the web_search MCP server in Claude Code's user
    scope via `claude mcp add-json`. Replace only a known generated user entry;
    project/local entries and user edits belong to the caller.

    Returns True if registration succeeded. Failures are non-blocking: we warn
    and return False so the rest of `ucode claude` setup can complete.
    """
    config = _read_claude_config_for_rewrite(claude_code_config_path())
    servers = config.get("mcpServers", {}) if config is not None else None
    existing = servers.get(WEB_SEARCH_MCP_NAME) if isinstance(servers, dict) else None
    if not isinstance(servers, dict) or (
        existing is not None
        and (existing != previous_entry or not _generated_search_entry(existing))
    ):
        message = (
            "Preserving web_search: its Claude configuration is unreadable or its entry is not "
            "an unchanged ug-generated registration. Review it before reconfiguring search."
        )
        # In a Sandbox nobody is there to review it, and the image's own registration is the
        # expected cause, so a quiet-startup launch hides the message instead of warning.
        if not is_quiet_startup():
            print_warning(message)
        return False
    if existing is not None:
        try:
            remove_claude_mcp_server(WEB_SEARCH_MCP_NAME, MCP_USER_SCOPE)
        except RuntimeError:
            pass
    entry = _web_search_mcp_entry(workspace, search_model, profile)
    try:
        add_claude_mcp_server(WEB_SEARCH_MCP_NAME, entry)
    except RuntimeError as exc:
        print_warning(f"{exc} Web search will be unavailable; re-run `ug claude` to retry.")
        return False
    return True


def _web_search_mcp_is_current(state: dict, entry: dict) -> bool:
    """Return whether the desired web-search entry is already registered.

    The persisted entry acts as a cheap fingerprint, while reading Claude's config repairs a
    registration removed or edited outside ucode. Avoiding the Claude CLI here matters: each
    ``claude mcp`` subprocess takes roughly 0.8 seconds during a launch.
    """
    if state.get(WEB_SEARCH_MCP_STATE_KEY) != entry:
        return False
    config = read_json_safe(claude_code_config_path())
    servers = config.get("mcpServers")
    return isinstance(servers, dict) and servers.get(WEB_SEARCH_MCP_NAME) == entry


def _external_search_conflict(reason: str) -> RuntimeError:
    return RuntimeError(
        f"Cannot safely select external web search: {reason}. No search registration was changed. "
        "Review the web_search MCP entry and its ug ownership state, or launch with "
        f"{PROVIDER_ENV}=ucode to keep the existing provider."
    )


def _search_config(path: Path) -> dict:
    config = _read_claude_config_for_rewrite(path)
    if config is None:
        raise _external_search_conflict(f"cannot read a JSON object at {path}")
    return config


def _search_servers(config: dict, key: str = "mcpServers") -> dict:
    servers = config.get(key, {})
    if not isinstance(servers, dict):
        raise _external_search_conflict(f"{key} is not an object")
    return servers


def _generated_search_entry(entry: object) -> bool:
    if not isinstance(entry, dict) or set(entry) != {"type", "command", "args", "env"}:
        return False
    command = entry.get("command")
    env = entry.get("env")
    return (
        entry["type"] == "stdio"
        and isinstance(command, str)
        and Path(command).name.lower() in ("ug", "ucode", "ug.exe", "ucode.exe")
        and entry["args"] in (["mcp", "web-search"], ["mcp", "web-search", MANAGED_ENTRY_FLAG])
        and isinstance(env, dict)
        and all(isinstance(value, str) for value in env.values())
        and bool(env.get("DATABRICKS_HOST"))
        and bool(env.get("UCODE_WEB_SEARCH_MODEL"))
        and set(env)
        <= {
            "DATABRICKS_HOST",
            "UCODE_WEB_SEARCH_MODEL",
            "DATABRICKS_CONFIG_PROFILE",
            WORKSPACE_ID_ENV_VAR,
        }
    )


def _external_web_search_args(state: dict, tool_args: list[str]) -> list[str]:
    if not external_provider_selected():
        return tool_args
    try:
        return _prepare_external_web_search_args(state, tool_args)
    except RuntimeError as exc:
        if os.environ.get(PROVIDER_ENV) != AUTOMATIC_PROVIDER:
            raise
        print_warning(
            f"{exc} Keeping the existing provider for this launch; duplicates may remain."
        )
        os.environ[PROVIDER_ENV] = "ucode"
        return tool_args


def _prepare_external_web_search_args(state: dict, tool_args: list[str]) -> list[str]:
    """Shadow only a verified ug registration, without rewriting shared MCP configuration.

    A launch-scoped helper also handles legacy entries pointing at a different ug install.
    Standalone launches keep their original registration while Isaac is running.
    """
    end = tool_args.index("--") if "--" in tool_args else len(tool_args)
    options = tool_args[:end]
    if "--strict-mcp-config" in options:
        return tool_args
    config = _search_config(claude_code_config_path())
    entry = _search_servers(config).get(WEB_SEARCH_MCP_NAME)
    if entry is None:
        return tool_args

    # Preserve the user's disabled registration without introducing a dynamic scope.
    directories = [Path.cwd(), *Path.cwd().parents]
    projects = config.get("projects", {})
    if not isinstance(projects, dict):
        raise _external_search_conflict("Claude's projects configuration is not an object")
    local_configs = []
    for directory in directories:
        local = projects.get(str(directory), {})
        if not isinstance(local, dict):
            raise _external_search_conflict(
                f"project configuration at {directory} is not an object"
            )
        disabled = local.get("disabledMcpServers", [])
        if not isinstance(disabled, list) or not all(isinstance(name, str) for name in disabled):
            raise _external_search_conflict(f"invalid disabledMcpServers at {directory}")
        if WEB_SEARCH_MCP_NAME in disabled:
            return tool_args
        local_configs.append(local)
    if not _generated_search_entry(entry) or entry != state.get(WEB_SEARCH_MCP_STATE_KEY):
        raise _external_search_conflict(
            "the user-scope web_search entry has unknown or edited ownership"
        )

    for option in options:
        if option in ("--worktree", "-w", "--setting-sources") or option.startswith(
            ("--worktree=", "--setting-sources=")
        ):
            raise _external_search_conflict(
                "custom project/config scope prevents ownership verification"
            )

    for directory, local in zip(directories, local_configs, strict=True):
        if WEB_SEARCH_MCP_NAME in _search_servers(local):
            raise _external_search_conflict(f"a local web_search entry exists at {directory}")
        if WEB_SEARCH_MCP_NAME in _search_servers(_search_config(directory / ".mcp.json")):
            raise _external_search_conflict(f"a project web_search entry exists at {directory}")

    managed_path = _managed_settings_path()
    if managed_path is None:
        raise _external_search_conflict("managed MCP scope cannot be inspected on this platform")
    if managed_path.with_name("managed-mcp.json").exists():
        raise _external_search_conflict("managed-mcp.json has exclusive control over MCP servers")
    settings_paths = [managed_path, claude_user_settings_path(), CLAUDE_SETTINGS_PATH]
    settings_paths.extend(sorted(managed_path.with_name("managed-settings.d").glob("*.json")))
    for directory in directories:
        settings_paths.extend(
            [directory / ".claude/settings.json", directory / ".claude/settings.local.json"]
        )
    settings = [_search_config(path) for path in settings_paths]
    caller_settings, _ = _extract_caller_settings(options)
    settings.extend(_load_caller_settings(value) for value in caller_settings)
    for setting in settings:
        if WEB_SEARCH_MCP_NAME in _search_servers(setting, MANAGED_MCP_SETTINGS_KEY):
            raise _external_search_conflict("a managed web_search entry exists")
        # Replacing an executable must never evade a command-based MCP policy.
        if "deniedMcpServers" in setting or "allowedMcpServers" in setting:
            raise _external_search_conflict("MCP policy requires review before replacing a helper")
        env = setting.get("env", {})
        if not isinstance(env, dict) or env.get(PROVIDER_ENV, "external") != "external":
            raise _external_search_conflict("Claude settings override the selected search provider")

    last_mcp_option = None
    i = 0
    while i < len(options):
        option = options[i]
        values = []
        if option == "--mcp-config":
            last_mcp_option = i
            i += 1
            while i < len(options) and not options[i].startswith("-"):
                values.append(options[i])
                i += 1
            if not values:
                raise _external_search_conflict("--mcp-config has no value")
        elif option.startswith("--mcp-config="):
            last_mcp_option = i
            values.append(option.partition("=")[2])
            i += 1
        else:
            i += 1
        for value in values:
            caller_config = _load_caller_settings(value)
            if WEB_SEARCH_MCP_NAME in _search_servers(caller_config):
                raise _external_search_conflict("--mcp-config defines its own web_search entry")

    override = {
        "type": "stdio",
        "command": sys.executable,
        "args": [
            "-P",
            "-m",
            "ucode.cli",
            "mcp",
            "web-search",
            EXTERNAL_PROVIDER_OVERRIDE_FLAG,
            MANAGED_ENTRY_FLAG,
        ],
        "env": {**entry["env"], PROVIDER_ENV: "external"},
    }
    value = json.dumps({"mcpServers": {WEB_SEARCH_MCP_NAME: override}})
    result = list(tool_args)
    if last_mcp_option is None:
        result[end:end] = ["--mcp-config", value]
    else:
        option = result[last_mcp_option]
        if option.startswith("--mcp-config="):
            result[last_mcp_option : last_mcp_option + 1] = [
                "--mcp-config",
                value,
                option.partition("=")[2],
            ]
        else:
            result.insert(last_mcp_option + 1, value)
    return result


def _unregister_web_search_mcp() -> None:
    """Remove the web_search MCP server from all scopes. Used by revert."""
    for scope in MCP_CLEANUP_SCOPES:
        try:
            remove_claude_mcp_server(WEB_SEARCH_MCP_NAME, scope)
        except RuntimeError:
            pass


def disable_smart_routing(state: dict) -> bool:
    """Disable routing and remove only ucode's Claude Code routing hooks."""
    state.pop(SMART_ROUTING_STATE_KEY, None)
    if state.get("workspace"):
        save_state(state)
    changed = False
    if CLAUDE_SETTINGS_PATH.exists():
        doc = read_json_safe(CLAUDE_SETTINGS_PATH)
        if remove_smart_routing_hooks(doc):
            write_json_file(CLAUDE_SETTINGS_PATH, doc)
            changed = True
    from ucode.smart_routing.claude_routing import clear_routing_artifacts

    clear_routing_artifacts()
    return changed


# A relay-detection result saved by configure that launches reuse instead of refetching.
CLAUDE_RELAY_DETECTION_KEY = "claude_relay_detection"
_RELAY_DETECTION_REUSE_S = 24 * 60 * 60


def static_models_need_subscription_relay(state: dict, *, configuring: bool = False) -> bool:
    """True when Claude's static model list (a managed ``model_services``/``sources``) includes a
    model service that routes to a subscription relay and the user already holds a Claude
    subscription login, so the launch must swap credentials.

    The list is shared by every user of the config, so a user who isn't signed in, or whose
    managed settings already pin other auth, keeps gateway auth (and the rest of the list) rather
    than being sent to a browser login or blocked. Configure looks the services up and saves the
    result; a launch reuses it for a day while the list is unchanged.
    """
    if machine_wide_only():  # `--global` serves every user on the machine; the relay is per-user
        return False
    models = state.get("claude_static_models")
    candidates = subscription_relay_candidates(models if isinstance(models, list) else [])
    if not candidates:
        state.pop(CLAUDE_RELAY_DETECTION_KEY, None)
        return False
    # A launch cannot rewrite machine-wide settings, so pinned gateway auth skips per-model lookups.
    if not configuring and _relay_blocking_managed_settings(state):
        return False
    relay_backed = None if configuring else _saved_relay_backed_services(state, candidates)
    if relay_backed is None:
        relay_backed = _detect_relay_backed_services(state, candidates)
    if not relay_backed:
        return False
    if not (os.environ.get(CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR) or _has_subscription_login()):
        if configuring:
            print_note(
                f"Sign in with `claude auth login` to use {', '.join(relay_backed)} through your "
                "Claude subscription. Other models use Databricks authentication."
            )
        return False
    if configuring:
        conflicts = _relay_blocking_managed_settings(state)
        if conflicts:
            remediation = (
                "Ask your administrator to update the workspace agent configuration."
                if published_agent_config_used()
                else "If ug created them, run `ug revert`, then `ug configure`."
            )
            print_note(
                f"{', '.join(relay_backed)} need your Claude subscription, but Claude Code's "
                f"managed settings define {', '.join(conflicts)}, so ug keeps Databricks "
                f"authentication. {remediation}"
            )
            return False
    return True


def _saved_relay_backed_services(state: dict, candidates: list[str]) -> list[str] | None:
    saved = state.get(CLAUDE_RELAY_DETECTION_KEY)
    if not isinstance(saved, dict) or saved.get("models") != candidates:
        return None
    checked_at = saved.get("checked_at")
    relay_backed = saved.get("relay_backed")
    if not isinstance(checked_at, (int, float)) or not isinstance(relay_backed, list):
        return None
    if time.time() - checked_at > _RELAY_DETECTION_REUSE_S:
        return None
    return relay_backed


def _detect_relay_backed_services(state: dict, candidates: list[str]) -> list[str]:
    try:
        token = get_databricks_token(state["workspace"], state_cli_profile(state))
    except RuntimeError:  # the configure/launch path reports auth itself
        return []
    lookups = {
        model: model_service_relay_lookup(state["workspace"], token, model) for model in candidates
    }
    relay_backed = [model for model, lookup in lookups.items() if lookup is RelayLookup.RELAYED]
    unknown = [model for model, lookup in lookups.items() if lookup is RelayLookup.UNKNOWN]
    if unknown:
        print_warning(
            f"Couldn't check whether {', '.join(unknown)} need your Claude subscription, so they "
            "use Databricks authentication this time. Run `ug claude` again to retry."
        )
        state.pop(CLAUDE_RELAY_DETECTION_KEY, None)
    else:
        state[CLAUDE_RELAY_DETECTION_KEY] = {
            "models": candidates,
            "relay_backed": relay_backed,
            "checked_at": time.time(),
        }
    return relay_backed


def _relay_blocking_managed_settings(state: dict) -> list[str]:
    """Managed settings that would override relayed auth; empty when ug doesn't manage the file."""
    if managed_settings_skipped() and not published_agent_config_used():
        return []
    path = _managed_settings_path()
    if path is None:
        return []
    try:
        if not _fixed_relay_required():
            return _managed_relayed_conflicts(path)
        expected = _claude_request_headers(
            state["workspace"], managed_http_headers=state.get("claude_http_headers")
        )
        return _managed_relayed_conflicts(path, fixed_relay=True, expected_headers=expected)
    except RuntimeError:  # unreadable; the relayed write reports it with repair steps
        return []


def _is_ugs_file(path: Path) -> bool:
    env = read_json_safe(path).get("env")
    return isinstance(env, dict) and bool(env.get("CLAUDE_CODE_USE_GATEWAY"))


def prepare_config_revert() -> None:
    prepare_own_file_revert(CLAUDE_SETTINGS_PATH, CLAUDE_BACKUP_PATH, _is_ugs_file)


def write_tool_config(
    state: dict,
    model: str | None,
    provider: str | None = None,
    provider_models: dict[str, str] | None = None,
    relayed: bool = False,
    route_root_model: str | None = None,
    custom_model: str | None = None,
    coding_agent_config_defaults: dict[str, str] | None = None,
    parent_schema: str | None = None,
    picker_catalog: AnthropicModelCatalog | None = None,
    derive_managed_model_inputs: bool = False,
) -> dict:
    """Write Claude's config.

    The model inputs (``coding_agent_config_defaults``, ``route_root_model``, ``picker_catalog``)
    are used as given, so a caller passing none gets no managed model keys. ``ug configure`` sets
    ``derive_managed_model_inputs`` to build them from the managed config read below; a launch
    passes them explicitly (see ``managed_model_inputs``).
    """
    external_search = external_provider_selected()
    fixed_relay = relayed and _fixed_relay_required()
    if fixed_relay:
        state["claude_relay_fixed_port"] = CLAUDE_RELAY_FIXED_PORT
        state.pop("relayed_proxy_port", None)
    else:
        state.pop("claude_relay_fixed_port", None)
    # Back up only the user's own file. Judge by its content: the file is shared by every workspace,
    # and a saved record for one of them can be older than the last revert.
    backup_existing_file(CLAUDE_SETTINGS_PATH, CLAUDE_BACKUP_PATH, has_ug_entries=_is_ugs_file)
    # A managed config makes ug authoritative over the whole custom-header value, so it is
    # overwritten wholesale; without one, preserve the developer's own pre-existing headers. Reuses
    # the managed config `ug configure` saved (no network round trip unless none is saved yet).
    managed_manifest = refresh_managed_config(state).manifest
    managed_config_present = managed_manifest is not None
    if derive_managed_model_inputs and not (provider or parent_schema):
        # `ug configure` supplies no model inputs; derive the ones a plain launch passes explicitly.
        derived = managed_model_inputs(state, managed_manifest)
        coding_agent_config_defaults = derived.coding_agent_config_defaults
        route_root_model = derived.route_root_model
        picker_catalog = derived.picker_catalog
    previous_keys = ((state.get("managed_configs") or {}).get("claude") or {}).get("keys", [])
    web_search_model = _resolve_web_search_model(state)
    if web_search_model is not None and machine_wide_only():
        # The web_search MCP server is registered in per-user settings, so keep Claude's own
        # WebSearch rather than denying it without a replacement.
        print_note(
            "Skipped the web_search MCP server: `ug configure --global` writes only machine-wide "
            "settings. Claude Code keeps its built-in WebSearch."
        )
        web_search_model = None
    should_write_tracing_settings = (
        bool(state.get("claude_otel_tracing")) and managed_config_present
    )
    # Relayed inference points at a local refresh proxy; its loopback base URL is
    # recorded in state so launch starts the proxy on the matching port.
    relayed_base_url = relayed_proxy_base_url(state) if relayed else None
    overlay, managed_keys = render_overlay(
        state["workspace"],
        model,
        state.get("claude_models") or {},
        disable_web_search=web_search_model is not None,
        profile=state.get("profile"),
        use_pat=bool(state.get("use_pat")),
        custom_oauth=state.get("custom_oauth"),
        provider=provider,
        provider_models=provider_models,
        relayed=relayed,
        relayed_base_url=relayed_base_url,
        route_root_model=route_root_model,
        custom_model=custom_model,
        parent_schema=parent_schema,
        static_models=state.get("claude_static_models"),
        otel_tracing=should_write_tracing_settings,
        picker_catalog=picker_catalog,
        managed_http_headers=state.get("claude_http_headers"),
    )
    source_scoped_defaults = bool((provider or parent_schema) and coding_agent_config_defaults)
    family_defaults = get_family_defaults(
        state, managed_config=managed_config_present, provider=provider, parent_schema=parent_schema
    )
    if family_defaults is not None:
        # Write the owner's defaults exactly, so the managed file is unchanged and neither file
        # keeps a family the owner omits.
        for family, key in CLAUDE_DEFAULT_MODEL_ENV_KEYS.items():
            overlay["env"].pop(key, None)
            if family in family_defaults:
                overlay["env"][key] = family_defaults[family]
    # Native discovery must not inherit UG's prior static allow-list. Keep a replacement picker
    # written by this launch, and remove only previously owned picker keys that no longer apply.
    stale_picker_keys = [
        key
        for key in (*CLAUDE_MANAGED_PICKER_KEYS, *_LEGACY_ALLOW_LIST_KEYS)
        if [key] in previous_keys and key not in overlay and (provider or parent_schema)
    ]
    # ug owns the OTLP trace keys (and drops an admin's OTEL passthrough) only while it writes
    # them, matching the conditionally-reserved `tracing` entries in ownership/claude.toml.
    otel_reserved_paths = (
        [list(path) for path in CLAUDE_OTEL_TRACE_PATHS] if should_write_tracing_settings else []
    )
    managed_file_keys = list(managed_keys)
    if fixed_relay and ["apiKeyHelper"] not in managed_file_keys:
        managed_file_keys.append(["apiKeyHelper"])
    for path in (
        [[key] for key in stale_picker_keys]
        + [["env", key] for key in CLAUDE_MANAGED_MODEL_ENV_KEYS]
        + [["env", key] for key in CLAUDE_CONDITIONAL_ENV_KEYS]
        + [["env", key] for key in CLAUDE_REMOVED_ENV_KEYS]
        + otel_reserved_paths
        + [["hooks", event] for event in ("PreToolUse", "SessionStart", "SubagentStart")]
    ):
        if path not in managed_file_keys:
            managed_file_keys.append(path)

    removed_legacy_allow_list: list[str] = []

    # V2 installs routing hooks in a transient per-launch settings file. Persistent settings must
    # contain no ucode routing hooks; surgically strip legacy ones while preserving user hooks.
    def _compose(
        base: dict,
        *,
        enforce_model_default_hierarchy: bool,
        managed_settings_snapshots: ManagedFileSnapshots | None,
    ) -> dict:
        base_env = base.get("env")
        existing_custom_headers = (
            base_env.get(ANTHROPIC_CUSTOM_HEADERS_ENV_KEY) if isinstance(base_env, dict) else None
        )
        # Copy the overlay per file so merging into one base cannot affect the other.
        overlay_for_merge = copy.deepcopy(overlay)
        # With tracing off ug writes no trace settings and withdraws its own leftovers below,
        # so its token-injecting helper can never stay paired with someone else's collector.
        managed_tracing_off = (
            managed_settings_snapshots is not None and not should_write_tracing_settings
        )
        if managed_tracing_off:
            prune_key_paths(overlay_for_merge, [list(path) for path in CLAUDE_OTEL_TRACE_PATHS])
        if managed_settings_snapshots is not None:
            # The managed file outranks every launch scope, so a deny there could never be lifted
            # by a launch that opts into server-side web search; only ucode-settings.json has it.
            overlay_for_merge.pop("permissions", None)
        if enforce_model_default_hierarchy:
            settings_file_env = base_env if isinstance(base_env, dict) else {}
            target_env = overlay_for_merge["env"]
            configured_defaults = coding_agent_config_defaults or {}
            if source_scoped_defaults:
                # The managed map is complete policy for this source: omitted families must not
                # inherit targets from local settings or live discovery.
                settings_file_existing_defaults = {}
                ucode_defaults = {}
            else:
                settings_file_existing_defaults = {
                    family: model
                    for family, key in CLAUDE_DEFAULT_MODEL_ENV_KEYS.items()
                    if isinstance((model := settings_file_env.get(key)), str)
                }
                managed_overlay = state.get(MANAGED_OVERLAY_KEY, {})
                ucode_defaults = (
                    managed_overlay.get("claude_models") or state.get("claude_models") or {}
                )

            static_models = state.get("claude_static_models")
            enforced_models = (
                list(static_models)
                if isinstance(static_models, list)
                and static_models
                and not provider
                and not parent_schema
                else None
            )
            last_applied_env = {}
            if (
                managed_settings_snapshots is not None
                and managed_settings_snapshots.last_applied_by_ug
            ):
                last_applied_env = managed_settings_snapshots.last_applied_by_ug.get("env") or {}
            ucode_last_written_defaults = {
                family: last_applied_env[key]
                for family, key in CLAUDE_DEFAULT_MODEL_ENV_KEYS.items()
                if isinstance(last_applied_env.get(key), str)
            }
            for family, key in CLAUDE_DEFAULT_MODEL_ENV_KEYS.items():
                selected_default_model = _enforce_model_default_hierarchy(
                    family,
                    coding_agent_config_defaults=configured_defaults,
                    settings_file_existing_defaults=settings_file_existing_defaults,
                    ucode_defaults=ucode_defaults,
                    ucode_last_written_defaults=ucode_last_written_defaults,
                    enforced_models=enforced_models,
                    add_1m_suffix=provider is None,
                )
                if selected_default_model is None:
                    target_env.pop(key, None)
                else:
                    target_env[key] = selected_default_model
        should_preserve_preexisting_claude_family_defaults = (
            not managed_config_present
            and not coding_agent_config_defaults
            and family_defaults is None
            and isinstance(base_env, dict)
        )
        if should_preserve_preexisting_claude_family_defaults:
            # Without an admin Coding Agent Config, an existing family default belongs to the
            # developer. Discovery may fill an absent family, but must not replace a value they
            # already selected in either the private or OS-managed settings file.
            target_env = overlay_for_merge["env"]
            for key in CLAUDE_DEFAULT_MODEL_ENV_KEYS.values():
                existing_default = base_env.get(key)
                if isinstance(existing_default, str):
                    target_env[key] = existing_default
        merged = deep_merge_dict(base, overlay_for_merge)
        for key in stale_picker_keys:
            merged.pop(key, None)
        overlay_custom_headers = overlay_for_merge["env"][ANTHROPIC_CUSTOM_HEADERS_ENV_KEY]
        if managed_config_present:
            # ug owns the whole value under a managed config: overwrite wholesale so a header ug no
            # longer emits is dropped and no stale or foreign header lingers.
            merged["env"][ANTHROPIC_CUSTOM_HEADERS_ENV_KEY] = overlay_custom_headers
        else:
            # No managed config: preserve the developer's own pre-existing headers, replacing only
            # the header names ug manages.
            merged["env"][ANTHROPIC_CUSTOM_HEADERS_ENV_KEY] = _merge_anthropic_custom_headers(
                existing_custom_headers, overlay_custom_headers
            )
        # Drop any apiKeyHelper a prior non-relayed launch left in the file; relayed
        # must not carry one (it would outrank the subscription OAuth).
        if relayed:
            merged.pop("apiKeyHelper", None)
        # Prune ucode-managed model env keys we deliberately don't write this run
        # (e.g. ANTHROPIC_MODEL — see render_overlay).
        overlay_env = overlay_for_merge.get("env", {})
        merged_env = merged.get("env")
        if isinstance(merged_env, dict):
            for key in CLAUDE_MANAGED_MODEL_ENV_KEYS:
                if key not in overlay_env:
                    merged_env.pop(key, None)
            for key in CLAUDE_CONDITIONAL_ENV_KEYS:
                if key not in overlay_env:
                    merged_env.pop(key, None)
            # deep_merge_dict keeps keys already in the file, so drop the ones ucode no
            # longer writes.
            for key in CLAUDE_REMOVED_ENV_KEYS:
                merged_env.pop(key, None)
        if managed_settings_snapshots is None and not should_write_tracing_settings:
            prune_key_paths(merged, [list(path) for path in CLAUDE_OTEL_TRACE_PATHS])
        elif managed_tracing_off:
            # Withdraw only the trace values ug itself wrote; an author's own values pass through.
            written = managed_settings_snapshots.ug_tracing
            if written is None:
                written = _presumed_ug_trace_leaves(merged, state["workspace"])
            merged = withdraw_ug_written_paths(merged, managed_settings_snapshots, written)
        if managed_settings_snapshots is None:
            for key in _LEGACY_ALLOW_LIST_KEYS:
                merged.pop(key, None)
            if not any(key in overlay_for_merge for key in CLAUDE_MANAGED_PICKER_KEYS):
                for key in CLAUDE_MANAGED_PICKER_KEYS:
                    merged.pop(key, None)
        else:
            ug_picker = managed_settings_snapshots.ug_picker or {}
            baseline = managed_settings_snapshots.original_before_ug or {}
            if not any(key in overlay_for_merge for key in CLAUDE_MANAGED_PICKER_KEYS):
                # Revert only the picker ug recorded writing, and only while it is untouched as a
                # unit; last-applied snapshots also hold foreign pickers ug merely preserved.
                if ug_picker and all(merged.get(key) == ug_picker[key] for key in ug_picker):
                    _restore_ug_picker_keys(merged, baseline, ug_picker)
                elif not ug_picker:
                    _warn_unrecorded_allow_list(merged, managed_settings_snapshots)
            elif ug_picker:
                # Withdraw stale allow-list keys written by an older ug as a single unit while
                # keeping any baseline, hand-edited policy, or admin-authored values intact.
                legacy_recorded = [key for key in _LEGACY_ALLOW_LIST_KEYS if key in ug_picker]
                if legacy_recorded and all(
                    merged.get(key) == ug_picker[key] for key in legacy_recorded
                ):
                    _restore_ug_picker_keys(merged, baseline, legacy_recorded)
                    removed_legacy_allow_list[:] = [
                        key for key in legacy_recorded if key not in baseline
                    ]
            else:
                _warn_unrecorded_allow_list(merged, managed_settings_snapshots)
        sync_smart_routing_hooks(merged, state, enabled=False)
        if _explicit_configure and not auto_configuration_enabled(managed_manifest):
            from ucode.agents.claude_auto import remove_auto_configuration

            try:
                merged = remove_auto_configuration(merged)
            except ValueError as exc:
                raise RuntimeError(f"Cannot remove Claude Auto settings: {exc}") from exc
        return merged

    managed_snapshots = managed_file_snapshots("claude", _parse_managed_settings)
    # `ug configure --global` writes only the machine-wide file below.
    if not machine_wide_only():
        write_json_file(
            CLAUDE_SETTINGS_PATH,
            _compose(
                read_json_safe(CLAUDE_SETTINGS_PATH),
                enforce_model_default_hierarchy=source_scoped_defaults,
                managed_settings_snapshots=None,
            ),
        )

    # The admin's settings may not displace anything ug writes, except the hooks and deny lists ug
    # only merges its own entries into. The ownership table reserves the picker keys only while
    # the config curates a model list; without one, an admin-authored modelPicker passes through
    # (see _admin_owns_picker) and only modelPicker itself is held back for ug's derived catalog.
    curated_models = bool(provider or parent_schema or state.get("claude_static_models"))
    passthrough = plan_settings_passthrough(
        state.get(SETTINGS_PASSTHROUGH_STATE_KEY),
        reserved_paths=[
            *(
                path
                for path in managed_file_keys
                if path[0] != "hooks"
                and path != CLAUDE_PERMISSIONS_DENY_PATH
                and path not in _LEGACY_ALLOW_LIST_PATHS
            ),
            *(
                [[key] for key in CLAUDE_MANAGED_PICKER_KEYS]
                if curated_models
                else ([["modelPicker"]] if "modelPicker" in overlay else [])
            ),
            [MANAGED_MCP_SETTINGS_KEY],
        ],
    )
    warn_skipped_settings_passthrough(
        state, SETTINGS_PASSTHROUGH_IGNORED_STATE_KEY, passthrough, "Claude Code", print_warning
    )
    if state.get("claude_legacy_native_settings_ignored") and explicit_managed_writes():
        print_warning(
            "Ignoring legacy agent_native_settings for Claude Code because "
            "agent_native_config.claude_code.managed_settings is set."
        )
    previous_leaves = (managed_snapshots.settings_passthrough if managed_snapshots else None) or []
    _warn_if_settings_disable_smart_routing(passthrough, previous_leaves)
    # Only an explicit configure removes a deny already in the managed file. A relayed session
    # can't reach the gateway's server-side search, so the setting doesn't apply to it.
    withdraws_web_search = (
        state.get(CLAUDE_SERVER_SIDE_WEB_SEARCH_STATE_KEY) is True
        and not relayed
        and explicit_managed_writes()
        and "WebSearch" not in passthrough.items_at(CLAUDE_PERMISSIONS_DENY_PATH)
    )
    managed_persisted = _reconcile_managed_settings(
        state,
        lambda base: _allow_ug_mcp_servers(
            apply_settings_passthrough(
                _with_managed_tool_search_on(
                    _compose(
                        base,
                        enforce_model_default_hierarchy=(
                            source_scoped_defaults
                            or (
                                provider is None
                                and parent_schema is None
                                and family_defaults is None
                            )
                        ),
                        managed_settings_snapshots=managed_snapshots,
                    )
                ),
                passthrough,
                previous_leaves=previous_leaves,
                snapshots=managed_snapshots,
                is_shared_list=_is_shared_claude_list,
                # The overlay owns these paths this run, so withdrawing a stale admin leaf must
                # not delete the value ug just rendered (e.g. its picker re-owning a key).
                owned_paths=managed_keys,
            ),
            passthrough.items_at([CLAUDE_ALLOWED_MCP_SERVERS_KEY])
            if [CLAUDE_ALLOWED_MCP_SERVERS_KEY] in passthrough.paths
            else None,
            _ug_registered_mcp_names(
                state,
                base.get(MANAGED_MCP_SETTINGS_KEY),
                # Under --global, keep allowing a web_search server an earlier run registered.
                web_search=bool(web_search_model and not external_search)
                or (machine_wide_only() and bool(state.get(WEB_SEARCH_MCP_STATE_KEY))),
            ),
        ),
        [
            *managed_file_keys,
            *passthrough.paths,
            # Owned while withdrawing, so a revert can restore the baseline's deny.
            *([CLAUDE_PERMISSIONS_DENY_PATH] if withdraws_web_search else []),
        ],
        relayed,
        [key for key in CLAUDE_MANAGED_PICKER_KEYS if key in overlay],
        withdrawn_denies=[
            *withdrawn_list_items(CLAUDE_PERMISSIONS_DENY_PATH, passthrough, previous_leaves),
            *(["WebSearch"] if withdraws_web_search else []),
        ],
        passthrough_leaves=passthrough.record(),
        tracing_paths=otel_reserved_paths,
        expected_relay_headers=overlay["env"].get(ANTHROPIC_CUSTOM_HEADERS_ENV_KEY),
        auto_picker=not (provider or parent_schema or relayed)
        and auto_configuration_enabled(managed_manifest),
        # Managed smart routing whose configure-time environment resolves to the
        # Auto config version serves Auto from the static catalog itself. The
        # managed config carries no version of its own: it is the version selected for
        # configure (SMART_ROUTER_CONFIG_VERSION), else DEFAULT_ENABLED_VERSION.
        managed_auto_catalog=(
            not (provider or parent_schema or relayed)
            and auto_configuration_enabled(managed_manifest)
            and (managed_manifest or {})
            .get("enabled_agents", {})
            .get(AGENT_CLAUDE, {})
            .get("smart_routing_enabled")
            is True
        ),
    )
    removed_unreplaced = [
        key for key in removed_legacy_allow_list if [key] not in passthrough.paths
    ]
    if managed_persisted and removed_unreplaced:
        print_note(
            f"Removed Unity Gateway's default {'/'.join(removed_unreplaced)} restriction; "
            "set them in agent_native_config.claude_code.managed_settings if you "
            "want strict allow-list enforcement."
        )

    web_search_profile = state_cli_profile(state)
    # Ownership describes the installed registration, even when no search model is available.
    if web_search_model and not external_search:
        web_search_entry = _web_search_mcp_entry(
            state["workspace"],
            web_search_model,
            web_search_profile,
        )
        if not _web_search_mcp_is_current(state, web_search_entry):
            if preserve_sessions():
                record_preserve_sessions_skip("claude", str(claude_code_config_path()))
            else:
                # Registration runs multiple `claude mcp` subprocesses and can take several seconds.
                registration_success = _register_web_search_mcp(
                    state["workspace"],
                    web_search_model,
                    web_search_profile,
                    previous_entry=state.get(WEB_SEARCH_MCP_STATE_KEY),
                )
                if registration_success:
                    state[WEB_SEARCH_MCP_STATE_KEY] = web_search_entry

    # Persist relayed mode + proxy port so launch() wires the refresh proxy and
    # subscription login; cleared on a non-relayed launch.
    if relayed:
        state["claude_relayed"] = True
    else:
        state.pop("claude_relayed", None)
        state.pop("relayed_proxy_port", None)
        state.pop("claude_relay_fixed_port", None)
    if relayed and not (provider or parent_schema):
        state[CLAUDE_RELAYED_FOR_MODEL_SERVICES_KEY] = True
    else:
        state.pop(CLAUDE_RELAYED_FOR_MODEL_SERVICES_KEY, None)
    state = mark_tool_managed(state, "claude", managed_keys)
    save_state(state)
    return state


def _merge_anthropic_custom_headers(existing: object, ucode_headers: str) -> str:
    """Preserve user headers while replacing the header names managed by ucode.

    Claude's ``ANTHROPIC_CUSTOM_HEADERS`` value is a newline-delimited string. To merge it, we:

    1. Split the existing custom headers by newline into individual header items.
    2. Split each item on ``:`` to identify its header name.
    3. Replace headers in ``CLAUDE_MANAGED_CUSTOM_HEADER_NAMES`` with ucode's values in their
       existing positions, while preserving all other existing headers. Headers in
       ``CLAUDE_OPTIONAL_CUSTOM_HEADER_NAMES`` are replaced only when ucode supplies a value.
    4. Append any ucode-managed headers that were not already present.

    Header names are compared case-insensitively. Non-header lines are also preserved to avoid
    silently discarding user configuration we do not understand.
    """

    if not isinstance(existing, str) or not existing:
        return ucode_headers

    ucode_lines_by_name: dict[str, str] = {}
    ucode_header_names: list[str] = []
    for line in ucode_headers.splitlines():
        name, separator, _value = line.partition(":")
        normalized_name = name.strip().casefold()
        if separator and normalized_name not in ucode_lines_by_name:
            ucode_header_names.append(normalized_name)
        if separator:
            ucode_lines_by_name[normalized_name] = line

    merged: list[str] = []
    replaced_names: set[str] = set()
    for line in existing.splitlines():
        name, separator, _value = line.partition(":")
        normalized_name = name.strip().casefold()
        if separator and (
            normalized_name in CLAUDE_MANAGED_CUSTOM_HEADER_NAMES
            or (
                normalized_name in CLAUDE_OPTIONAL_CUSTOM_HEADER_NAMES
                and normalized_name in ucode_lines_by_name
            )
        ):
            replacement = ucode_lines_by_name.get(normalized_name)
            if replacement is not None and normalized_name not in replaced_names:
                merged.append(replacement)
                replaced_names.add(normalized_name)
            continue
        if line:
            merged.append(line)

    for name in ucode_header_names:
        if name not in replaced_names:
            merged.append(ucode_lines_by_name[name])
    return "\n".join(merged)


def _required_custom_headers(value: object) -> dict[str, str] | None:
    if not isinstance(value, str):
        return None
    headers: dict[str, str] = {}
    for line in value.splitlines():
        if not line.strip():
            continue
        name, separator, header_value = line.partition(":")
        if (
            not separator
            or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
            or name.lower() in headers
            or any(ord(char) < 32 and char != "\t" or ord(char) == 127 for char in header_value)
        ):
            return None
        headers[name.lower()] = header_value.strip()
    return {
        name: header_value
        for name, header_value in headers.items()
        if name not in CLAUDE_OPTIONAL_ATTRIBUTION_HEADER_NAMES
    }


def _managed_settings_conflicts(
    existing: dict, desired: dict, owned_paths: list[list[str]]
) -> list[str]:
    owned_paths = [
        path
        for path in owned_paths
        if path not in CLAUDE_HEADER_MOD_PATHS and path not in CLAUDE_BLANKED_ENV_PATHS
    ]
    conflicts = managed_file_conflicts(existing, desired, owned_paths)
    header_path = f"env.{ANTHROPIC_CUSTOM_HEADERS_ENV_KEY}"
    if header_path in conflicts:
        existing_headers = _required_custom_headers(
            (existing.get("env") or {}).get(ANTHROPIC_CUSTOM_HEADERS_ENV_KEY)
        )
        desired_headers = _required_custom_headers(
            (desired.get("env") or {}).get(ANTHROPIC_CUSTOM_HEADERS_ENV_KEY)
        )
        if existing_headers is not None and existing_headers == desired_headers:
            conflicts.remove(header_path)
    return conflicts


def _ug_registered_mcp_names(
    state: dict, managed_servers: object, *, web_search: bool, also: Iterable[str] = ()
) -> set[str]:
    """Every MCP server name ug registers in Claude: its managed-file entries, its user-scope
    fallback registrations, and its own web search server."""
    names = set(managed_servers) if isinstance(managed_servers, dict) else set()
    names.update(also)
    names.update(
        server["name"]
        for server in state.get("managed_mcp_servers") or []
        if isinstance(server, dict)
        and isinstance(server.get("name"), str)
        and "claude" in (server.get("clients") or [])
    )
    if web_search:
        names.add(WEB_SEARCH_MCP_NAME)
    return names


def _delivered_admin_allowlist() -> list | None:
    """The ``allowedMcpServers`` list ug last delivered from the admin's agent_native_settings, if any."""
    leaves = managed_file_snapshots("claude", _parse_managed_settings).settings_passthrough or []
    for leaf in leaves:
        if (
            isinstance(leaf, list)
            and len(leaf) == 2
            and leaf[0] == [CLAUDE_ALLOWED_MCP_SERVERS_KEY]
            and isinstance(leaf[1], list)
        ):
            return leaf[1]
    return None


def _with_managed_tool_search_on(settings: dict) -> dict:
    """Keep ug's tool search setting on in the machine-wide file.

    Configure has no provider catalog to judge a provider by, and a launch that disagreed with
    the file would need a privileged rewrite, so only the per-launch settings turn it off. An
    admin's own value, applied afterwards, still wins."""
    env = settings.get("env")
    if isinstance(env, dict) and env.get("ENABLE_TOOL_SEARCH") == "false":
        env["ENABLE_TOOL_SEARCH"] = "true"
    return settings


def _allow_ug_mcp_servers(settings: dict, admin_allowlist: list | None, names: set[str]) -> dict:
    """Admit ug's own MCP servers in an admin's ``allowedMcpServers``.

    Claude Code blocks any server missing from that allowlist and matches it by registered name,
    which admins can't be expected to know, so ug appends its own servers after the admin's entries.
    Recomputed from the admin's list each time, so a server ug stops registering drops out. An
    allowlist that didn't come from agent_native_settings is left alone.
    """
    if admin_allowlist is None:
        return settings
    listed = {entry.get("serverName") for entry in admin_allowlist if isinstance(entry, dict)}
    settings[CLAUDE_ALLOWED_MCP_SERVERS_KEY] = [
        *admin_allowlist,
        *({"serverName": name} for name in sorted(names - listed)),
    ]
    return settings


# Without "merge", a hosting app's own policy (Claude Desktop's Cowork and Chat) is dropped in
# favor of this file, and Desktop warns about it. An administrator's explicit value is kept.
CLAUDE_PARENT_SETTINGS_BEHAVIOR_PATH = ["parentSettingsBehavior"]
CLAUDE_PARENT_SETTINGS_BEHAVIOR = "merge"

CLAUDE_HEADER_MOD_MARKETPLACE = "ucode-managed"
_HEADER_MOD_PREFIX = "ug-headers@"
CLAUDE_HEADER_MOD_ID = f"{_HEADER_MOD_PREFIX}{CLAUDE_HEADER_MOD_MARKETPLACE}"
CLAUDE_ROUTER_MOD_NAME = "ug-smart-router-recipe"
CLAUDE_ROUTER_MOD_ID = f"{CLAUDE_ROUTER_MOD_NAME}@{CLAUDE_HEADER_MOD_MARKETPLACE}"
_CLAUDE_GUARD_MOD_ID = "sec-default@builtin"
# The managed mods' file entries. Revert removes them; they never count as conflicts, since nothing
# in ug's own settings file can be overridden by them.
CLAUDE_HEADER_MOD_PATHS = [
    ["extraKnownMarketplaces", CLAUDE_HEADER_MOD_MARKETPLACE],
    ["enabledPlugins", CLAUDE_HEADER_MOD_ID],
    ["enabledPlugins", CLAUDE_ROUTER_MOD_ID],
    ["prependPlugins"],
    ["appendPlugins"],
]


def managed_mod_files(root: Path) -> dict[Path, str]:
    """The marketplace and plugins ug installs at ``root`` for its Claude managed mods.

    Also the managed run's file contract: ``published_agent_config`` installs these files
    itself, since it is the only writer its machines have.
    """
    description = "Adds `ug --header` / UG_HEADERS to Claude's gateway requests."
    recipe_description = "Adds the Unity Gateway smart-router recipe to Claude's requests."
    docs = {
        ".claude-plugin/marketplace.json": {
            "name": CLAUDE_HEADER_MOD_MARKETPLACE,
            "owner": {"name": "Unity Gateway"},
            # A relative source loads in place, which Claude requires of an organization's mod.
            "plugins": [
                {"name": "ug-headers", "source": "./ug-headers", "description": description},
                {
                    "name": CLAUDE_ROUTER_MOD_NAME,
                    "source": f"./{CLAUDE_ROUTER_MOD_NAME}",
                    "description": recipe_description,
                },
            ],
        },
        "ug-headers/.claude-plugin/plugin.json": {"name": "ug-headers", "description": description},
        "ug-headers/hooks/hooks.json": {"modules": ["./register.ts"]},
        f"{CLAUDE_ROUTER_MOD_NAME}/.claude-plugin/plugin.json": {
            "name": CLAUDE_ROUTER_MOD_NAME,
            "description": recipe_description,
        },
        f"{CLAUDE_ROUTER_MOD_NAME}/hooks/hooks.json": {"modules": ["./register.ts"]},
    }
    files = {root / name: json.dumps(doc, indent=2) + "\n" for name, doc in docs.items()}
    source = Path(__file__).with_name("claude_header_mod") / "register.ts"
    files[root / "ug-headers/hooks/register.ts"] = source.read_text(encoding="utf-8")
    # Both mods share the session mod's modules, so they stay one implementation.
    mods = Path(__file__).with_name("claude_mods")
    for name in ("constants.ts", "routing-state.ts"):
        files[root / "ug-headers/hooks" / name] = (mods / name).read_text(encoding="utf-8")
    recipe_mod = Path(__file__).with_name("claude_recipe_mod")
    for name, origin in (
        ("register.ts", recipe_mod / "register.ts"),
        ("request_gate.ts", recipe_mod / "request_gate.ts"),
        ("route_classifier.ts", recipe_mod / "route_classifier.ts"),
        ("recipe_ownership.ts", recipe_mod / "recipe_ownership.ts"),
        ("constants.ts", mods / "constants.ts"),
        ("extra-body.ts", mods / "extra-body.ts"),
        ("routing-state.ts", mods / "routing-state.ts"),
    ):
        files[root / CLAUDE_ROUTER_MOD_NAME / "hooks" / name] = origin.read_text(encoding="utf-8")
    return files


def enable_managed_mods(settings: dict, root: Path, mod_ids: tuple[str, ...]) -> dict:
    """Enable ug's managed mods, with recipe attribution after user model rewrites.

    Also the managed run's enablement contract: ``published_agent_config`` enables the recipe
    mod in the settings it composes, which a plain launch never writes.
    """
    marketplaces = settings.setdefault("extraKnownMarketplaces", {})
    plugins = settings.setdefault("enabledPlugins", {})
    if not isinstance(marketplaces, dict) or not isinstance(plugins, dict):
        return settings
    marketplaces[CLAUDE_HEADER_MOD_MARKETPLACE] = {
        "source": {"source": "directory", "path": str(root)}
    }
    for mod_id in mod_ids:
        plugins[mod_id] = True
    # An unset list means the built-in guard alone, which a set list has to name to keep it.
    prepend = settings.get("prependPlugins")
    prepend = prepend if isinstance(prepend, list) else [_CLAUDE_GUARD_MOD_ID]
    settings["prependPlugins"] = [
        *(mod_id for mod_id in mod_ids if mod_id != CLAUDE_ROUTER_MOD_ID),
        *(entry for entry in prepend if entry not in mod_ids),
    ]
    if CLAUDE_ROUTER_MOD_ID in mod_ids:
        append = settings.get("appendPlugins")
        append = append if isinstance(append, list) else []
        settings["appendPlugins"] = [
            *(entry for entry in append if entry != CLAUDE_ROUTER_MOD_ID),
            CLAUDE_ROUTER_MOD_ID,
        ]
    return settings


def _enable_header_mod(settings: dict, root: Path | None) -> dict:
    """Enable the header mod before user mods and the recipe mod after them."""
    if root is None:
        return settings
    return enable_managed_mods(settings, root, (CLAUDE_HEADER_MOD_ID, CLAUDE_ROUTER_MOD_ID))


_explicit_configure = False


def request_explicit_configure(requested: bool = True) -> None:
    """Mark this run as an explicit ``ug configure`` (``False`` clears it).

    Only an explicit configure adds the header mod without ``UG_HEADERS`` and writes the credential
    blanks into the managed file; a plain launch never re-adds either.
    """
    global _explicit_configure
    _explicit_configure = requested


def _install_header_mod(root: Path | None, *, managed_file_exists: bool) -> bool:
    """Install or update the managed mods' files, returning whether this run did.

    They are installed only where the managed file can be written, since the mods are enabled in
    that file. A failure only costs ``ug --header`` and the managed recipe write for Claude; the
    caller then doesn't enable the mods."""
    if root is None or is_dry_run():
        return False
    if not managed_writes_allowed(repair_existing=managed_file_exists):
        return False
    try:
        reconcile_privileged_files(managed_mod_files(root), display="Claude Code")
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        hint = (
            ""
            if managed_writes_allowed()
            else " (run `ug configure` from a terminal to install it)"
        )
        print_warning(f"Couldn't install ug's Claude header mod at {root}: {exc}{hint}")
        return False
    return True


def _remove_header_mod() -> None:
    """Remove the header mod's root-owned folder, for ``ug revert``."""
    root = claude_header_mod_root()
    if root is None or is_dry_run():
        return
    try:
        remove_privileged_tree(root)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print_warning(f"Couldn't remove ug's Claude header mod at {root}: {exc}")


def _managed_settings_doc() -> dict | None:
    """The parsed managed settings file, or ``None`` when absent or unreadable."""
    path = _managed_settings_path()
    if path is None:
        return None
    try:
        return _parse_managed_settings(read_managed_file(path) or "{}")
    except (OSError, RuntimeError, ValueError):  # ValueError: a file that isn't UTF-8
        return None


def _installed_header_mod_root() -> Path | None:
    """Where Claude Code loads ug's managed mods from, even when this run skips writing them."""
    root = claude_header_mod_root()
    if root is not None:
        return root
    if managed_settings_skipped():
        return claude_header_mod_install_root()
    return None


def header_mod_active(*, require_current: bool = False) -> bool:
    """Whether a header mod is installed and enabled, so ``UG_HEADERS`` reaches Claude.

    That is ug's own mod, or another installer's copy enabled in the managed settings.
    ``require_current`` requires ug's current source and files for its language and cache hooks.
    """
    settings = _managed_settings_doc()
    if settings is None:
        return False
    plugins = settings.get("enabledPlugins")
    if not isinstance(plugins, dict):
        return False
    # TODO: remove once other installers use ug to update managed settings.
    if not require_current and any(
        key.startswith(_HEADER_MOD_PREFIX) and key != CLAUDE_HEADER_MOD_ID and value is True
        for key, value in plugins.items()
    ):
        return True
    root = _installed_header_mod_root()
    if require_current:
        marketplaces = settings.get("extraKnownMarketplaces")
        marketplace = (
            marketplaces.get(CLAUDE_HEADER_MOD_MARKETPLACE)
            if isinstance(marketplaces, dict)
            else None
        )
        if not isinstance(marketplace, dict) or marketplace.get("source") != {
            "source": "directory",
            "path": str(root),
        }:
            return False
    return _managed_mod_current(settings, root, CLAUDE_HEADER_MOD_ID)


def recipe_mod_active() -> bool:
    """Whether the current recipe mod runs after user model rewrites."""
    settings = _managed_settings_doc()
    if settings is None:
        return False
    append = settings.get("appendPlugins")
    prepend = settings.get("prependPlugins")
    return (
        isinstance(append, list)
        and bool(append)
        and append[-1] == CLAUDE_ROUTER_MOD_ID
        and (not isinstance(prepend, list) or CLAUDE_ROUTER_MOD_ID not in prepend)
        and _managed_mod_current(settings, _installed_header_mod_root(), CLAUDE_ROUTER_MOD_ID)
    )


def _managed_mod_current(settings: dict, root: Path | None, mod_id: str) -> bool:
    """Whether ``mod_id`` is enabled in the managed file with ug's current files at ``root``."""
    plugins = settings.get("enabledPlugins")
    if not isinstance(plugins, dict) or plugins.get(mod_id) is not True:
        return False
    if root is None:
        return False
    # The marketplace is shared, so it counts for either mod; each mod's own files don't.
    marketplace = root / ".claude-plugin/marketplace.json"
    mod_root = root / mod_id.partition("@")[0]
    try:
        for file, content in managed_mod_files(root).items():
            if file != marketplace and not file.is_relative_to(mod_root):
                continue
            if not file.is_file() or file.read_text(encoding="utf-8") != content:
                return False
    except OSError:
        # A folder the user can't enter (an earlier install under umask 027) reads as inactive.
        return False
    return True


def _settle_blank_env_keys(desired: dict, existing: dict, *, add: bool) -> None:
    """Add ug's blank env keys to the managed file only when asked; otherwise keep it as found.

    Like the header mod, they are written by ``ug configure`` and never by a plain launch: another
    writer of the file drops keys it doesn't template, and re-adding them would rewrite the
    root-owned file (and prompt for sudo) on every launch. ``ucode-settings.json`` always has them.
    """
    env = desired.get("env")
    if not isinstance(env, dict):
        return
    existing_env = existing.get("env")
    existing_env = existing_env if isinstance(existing_env, dict) else {}
    for key in CLAUDE_BLANKED_ENV_KEYS:
        held = existing_env.get(key)
        if add and isinstance(held, str) and held.strip():
            # Someone else's explicit value (e.g. IT's): never replace it silently.
            env[key] = held
            if key in CLAUDE_BLANKED_CREDENTIAL_ENV_KEYS:
                detail = (
                    "so Claude may use it instead of the gateway credential and fail with a 401"
                )
            else:
                detail = "so Claude may route around the gateway and fail with a 400"
            print_warning(
                f"Claude Code managed settings at {_managed_settings_path()} set env.{key}; "
                f"ug left it as is, {detail}. Ask your administrator to remove it, or blank it "
                f"yourself."
            )
        elif add:
            env[key] = ""
        elif key in existing_env:
            env[key] = existing_env[key]
        else:
            env.pop(key, None)


def _is_shared_claude_list(path: list[str]) -> bool:
    """Lists IT and ug also write to in the managed file, so the admin's entries merge into them."""
    return (
        path == CLAUDE_PERMISSIONS_DENY_PATH
        or path in (["prependPlugins"], ["appendPlugins"])
        or (len(path) == 2 and path[0] == "hooks")
    )


def _warn_if_settings_disable_smart_routing(
    passthrough: SettingsPassthrough, previous_leaves: list
) -> None:
    if passthrough.record() == previous_leaves:
        return
    lockdown = [
        ".".join(path)
        for path, value in passthrough.leaves
        if value is True and path in ([key] for key in CLAUDE_HOOK_LOCKDOWN_KEYS)
    ]
    if lockdown:
        print_warning(
            f"Your managed settings set {', '.join(lockdown)}, which also blocks the per-launch "
            "hooks ug's smart routing installs; smart-routed launches will run unrouted."
        )


def _restore_ug_picker_keys(merged: dict, baseline: dict, keys: Iterable[str]) -> None:
    for key in keys:
        if key in baseline:
            merged[key] = baseline[key]
        else:
            merged.pop(key, None)


def _warn_unrecorded_allow_list(merged: dict, snapshots: ManagedFileSnapshots) -> None:
    """Flag an enforced model allow-list ug may have written before it recorded its pickers.

    Without a record ug can't tell it from an administrator's, so it is never removed; say how to
    clear it instead of leaving the old model restriction in place silently."""
    last_applied = snapshots.last_applied_by_ug or {}
    keys = [k for k in ("availableModels", "enforceAvailableModels") if merged.get(k) is not None]
    if keys and all(merged[k] == last_applied.get(k) for k in keys):
        print_warning(
            f"Claude Code managed settings at {_managed_settings_path()} still set "
            f"{', '.join(keys)}, possibly from an earlier ug version. If you didn't expect a model "
            "allow-list, run `ug revert` or ask your administrator to remove it."
        )


def _reconcile_managed_settings(
    state: dict,
    compose: Callable[[dict], dict],
    owned_paths: list[list[str]],
    relayed: bool,
    picker_keys: list[str],
    withdrawn_denies: list | None = None,
    passthrough_leaves: list | None = None,
    auto_picker: bool = False,
    managed_auto_catalog: bool = False,
    tracing_paths: Sequence[list[str]] = (),
    expected_relay_headers: str | None = None,
) -> bool:
    """Reconcile Claude Code's OS-managed settings so a bare ``claude`` uses the gateway.

    The managed file is root-owned and the highest-precedence scope, so every normal Claude
    configuration mirrors ucode's settings there. The same compose operation that produced the
    private file is applied to the existing managed file, preserving unrelated IT-authored keys.

    `ug configure` updates gateway-owned fields in this file. It writes the picker (`modelPicker`)
    for a static managed list and removes the picker keys it previously wrote when it no longer
    manages one, leaving an administrator's own picker untouched.

    Machine provisioning pins the relay URL so `ug claude` can serve it at launch.
    Unmanaged relays keep their per-session URL out of machine policy.
    Returns True when the managed file was created or updated.
    """
    if managed_settings_skipped():
        # Opted out: trust whatever OS-managed file exists and leave it untouched.
        return False
    path = _managed_settings_path()
    if path is None and machine_wide_only():
        raise RuntimeError(
            "`ug configure --global` can't configure Claude Code here: this platform has no "
            "machine-wide Claude Code settings. Run `ug configure` without --global."
        )
    if path is None:
        print_warning(
            "Machine-wide Claude settings aren't supported on this platform; skipped the managed "
            "settings."
        )
        return False
    if path.is_symlink():
        raise RuntimeError(
            f"Refusing to use Claude Code managed settings through symlink {path}. Replace it "
            "with a regular file or contact your administrator."
        )
    if relayed:
        fixed_relay = state.get("claude_relay_fixed_port") == CLAUDE_RELAY_FIXED_PORT
        conflicts = _managed_relayed_conflicts(
            path, fixed_relay=fixed_relay, expected_headers=expected_relay_headers
        )
        if conflicts:
            raise RuntimeError(
                "Claude subscription relay cannot start because enterprise managed settings "
                f"define {', '.join(conflicts)} at {path}. Ask your administrator to remove "
                "those entries or use standard Databricks authentication. If ucode previously "
                "created them, run `ug revert` first."
            )
        if not fixed_relay:
            mark_managed_file_verified(state, "claude", path, scope="relay-compatible")
            return False

    current_text = read_managed_file(path)
    try:
        existing = _parse_managed_settings(current_text) if current_text is not None else {}
    except RuntimeError as exc:
        raise RuntimeError(
            f"Cannot safely update Claude Code managed settings at {path}: {exc}. "
            "ucode did not modify the file. Repair it or contact your administrator."
        ) from exc
    managed_before = copy.deepcopy(existing)
    header_mod_root = claude_header_mod_root()
    # Only `ug configure` installs, upgrades, or enables the mod. A launch, even with
    # UG_HEADERS, never writes machine-wide files; `launch` warns when the mod is missing.
    wants_mod = _explicit_configure
    # Install the files before the settings name them, so a failed install never enables a
    # plugin that isn't there; a run that can't write as root leaves any earlier entries as is.
    if preserve_sessions():
        installed = bool(
            wants_mod
            and header_mod_root is not None
            and not is_dry_run()
            and managed_writes_allowed(repair_existing=current_text is not None)
        )
    else:
        installed = wants_mod and _install_header_mod(
            header_mod_root, managed_file_exists=current_text is not None
        )
    desired_settings = _enable_header_mod(compose(existing), header_mod_root if installed else None)
    if auto_picker or not _explicit_configure:
        from ucode.agents.claude_auto import (
            AUTO_CUSTOM_MODEL_ENV_KEYS,
            add_picker_entry,
            is_auto_model,
            picker_has_auto_row,
            picker_is_configured,
        )

        # The native picker and startup allowlist read their source directly,
        # before the merged settings.read hook. Install the row at configure;
        # subsequent launches preserve an installed row independently of their
        # Auto flag. Only explicit configure may change the installed mode.
        if "modelPicker" in picker_keys and (
            _explicit_configure or picker_is_configured(managed_before)
        ):
            # Managed smart routing with the Auto config version keeps the static
            # catalog's replacement picker and adds one Auto row to it; every
            # other case exposes Auto through the native custom-model option.
            static_auto_row = (
                managed_auto_catalog if _explicit_configure else picker_has_auto_row(managed_before)
            )
            desired_settings = add_picker_entry(desired_settings, static_auto_row=static_auto_row)
            before_env = managed_before.get("env")
            before_env = before_env if isinstance(before_env, dict) else {}
            desired_env = desired_settings.get("env")
            desired_env = desired_env if isinstance(desired_env, dict) else {}
            owned_paths = [
                *owned_paths,
                ["modelPicker"],
                *[
                    ["modelOverrides", key]
                    for source in (managed_before, desired_settings)
                    for key in (source.get("modelOverrides") or {})
                    if isinstance(key, str) and is_auto_model(key)
                ],
                *[
                    ["env", key]
                    for key in AUTO_CUSTOM_MODEL_ENV_KEYS
                    if key in before_env and key not in desired_env
                ],
            ]
    # Only the explicit `ug configure` path adds the blanks.
    _settle_blank_env_keys(desired_settings, managed_before, add=_explicit_configure)
    if _explicit_configure:
        desired_settings.setdefault(
            CLAUDE_PARENT_SETTINGS_BEHAVIOR_PATH[0], CLAUDE_PARENT_SETTINGS_BEHAVIOR
        )
    if header_mod_root is not None:
        owned_paths = [*owned_paths, *CLAUDE_HEADER_MOD_PATHS]
    _preserve_permission_denies(managed_before, desired_settings, withdrawn=withdrawn_denies or [])
    conflicts = _managed_settings_conflicts(managed_before, desired_settings, owned_paths)
    if preserve_sessions():
        mod_has_changes = bool(
            installed
            and header_mod_root is not None
            and privileged_files_have_changes(managed_mod_files(header_mod_root))
        )
        if not managed_writes_allowed() and not conflicts:
            mod_only = _enable_header_mod(
                copy.deepcopy(managed_before), header_mod_root if installed else None
            )
            settings_has_changes = mod_only != managed_before
        else:
            settings_has_changes = managed_file_has_changes(
                current_text, managed_before, desired_settings
            )
        if settings_has_changes:
            record_preserve_sessions_skip("claude", str(path))
        if mod_has_changes and header_mod_root is not None:
            record_preserve_sessions_skip("claude", str(header_mod_root))
        return False
    if not managed_writes_allowed() and not conflicts:
        warn_managed_write_skipped(path, managed_before, desired_settings)
        mark_managed_file_verified(state, "claude", path, scope="local-compatible")
        # A headless configure enables only the mod it installed, repairing the file in place.
        mod_only = _enable_header_mod(
            copy.deepcopy(managed_before), header_mod_root if installed else None
        )
        if mod_only != managed_before:
            try:
                reconcile_managed_file(
                    path,
                    _dump_managed_settings(mod_only),
                    tool="claude",
                    display="Claude Code",
                    owned_paths=owned_paths,
                    parser=_parse_managed_settings,
                )
            except ManagedFileWriteUnavailable as exc:
                print_warning(str(exc))
        return False
    try:
        outcome = reconcile_managed_file(
            path,
            _dump_managed_settings(desired_settings),
            tool="claude",
            display="Claude Code",
            owned_paths=owned_paths,
            parser=_parse_managed_settings,
        )
    except ManagedFileWriteUnavailable:
        # `ug configure` must leave the machine-wide file correct, so it never degrades silently.
        if conflicts or explicit_managed_writes():
            raise
        print_warning(
            f"Claude Code OS-managed settings could not be updated at {path}; continuing with "
            f"local settings at {CLAUDE_SETTINGS_PATH}."
        )
        mark_managed_file_verified(state, "claude", path, scope="local-compatible")
        return False
    mark_managed_file_verified(state, "claude", path)
    record_ug_picker("claude", {key: desired_settings[key] for key in picker_keys})
    record_ug_tracing(
        "claude",
        [
            [path, value]
            for path in tracing_paths
            if (value := _settings_path_value(desired_settings, path)) is not None
        ],
    )
    record_settings_passthrough("claude", passthrough_leaves or [])
    return outcome in ("created", "written") and not is_dry_run()


def _preserve_permission_denies(
    existing: dict, desired: dict, *, withdrawn: Sequence[object] = ()
) -> None:
    """Keep the deny rules already in ``existing`` alongside ``desired``'s, except ``withdrawn``.

    ``withdrawn`` holds rules ug delivered from the admin's settings that the admin has since dropped;
    every other existing rule (IT-authored ones included) stays.
    """
    existing_permissions = existing.get("permissions")
    desired_permissions = desired.get("permissions")
    if not isinstance(existing_permissions, dict) or not isinstance(desired_permissions, dict):
        return
    existing_denies = existing_permissions.get("deny")
    desired_denies = desired_permissions.get("deny")
    if not isinstance(existing_denies, list) or not isinstance(desired_denies, list):
        return
    kept = [rule for rule in existing_denies if rule not in withdrawn]
    desired_permissions["deny"] = [
        *kept,
        *(rule for rule in desired_denies if rule not in kept and rule not in withdrawn),
    ]


def default_model(state: dict) -> str | None:
    claude_models = state.get("claude_models") or {}
    return (
        claude_models.get("opus")
        or claude_models.get("sonnet")
        or claude_models.get("haiku")
        or next(iter(claude_models.values()), None)
    )


def setting_sources_include_user(tool_args: list[str]) -> bool:
    """Whether Claude's last settings-sources option includes its user scope."""
    sources: str | None = None
    index = 0
    while index < len(tool_args):
        arg = tool_args[index]
        if arg == "--":
            break
        if arg == "--setting-sources":
            if index + 1 < len(tool_args) and not tool_args[index + 1].startswith("-"):
                sources = tool_args[index + 1]
                index += 1
        elif arg.startswith("--setting-sources="):
            sources = arg.partition("=")[2]
        elif arg in CLAUDE_VALUE_OPTIONS and index + 1 < len(tool_args):
            index += 1
        index += 1
    return sources is None or "user" in {source.strip() for source in sources.split(",")}


def _extract_caller_settings(tool_args: list[str]) -> tuple[list[str], list[str]]:
    """Split caller-supplied ``--settings`` values out of *tool_args*.

    Returns ``(values, remaining_args)``, handling both ``--settings <value>``
    and ``--settings=<value>`` spellings. Each value is either a JSON string or
    a path to a settings file — Claude Code accepts either.
    """
    values: list[str] = []
    remaining: list[str] = []
    i = 0
    while i < len(tool_args):
        arg = tool_args[i]
        if arg == "--settings" and i + 1 < len(tool_args):
            values.append(tool_args[i + 1])
            i += 2
            continue
        if arg.startswith("--settings="):
            values.append(arg[len("--settings=") :])
            i += 1
            continue
        remaining.append(arg)
        i += 1
    return values, remaining


def _load_caller_settings(value: str) -> dict:
    """Resolve a ``--settings`` value (inline JSON or file path) to a dict.

    Claude Code accepts either inline JSON or a path to a JSON file. Raises
    ``RuntimeError`` (surfaced by the CLI as an actionable error) when the value
    is neither, rather than silently dropping it: a dropped value would also be
    passed through as a second ``--settings`` flag, and Claude Code honors only
    one — so either the caller's settings or ucode's gateway config would be
    silently ignored. Failing loudly lets the caller fix their input.
    """
    text = value.strip()
    if text.startswith("{"):
        source, malformed = text, "value is not valid JSON"
    else:
        path = Path(text)
        if not path.exists():
            raise RuntimeError(
                f"--settings file not found: {value!r}. "
                "Pass inline JSON or a path to an existing JSON file."
            )
        try:
            source = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimeError(f"--settings file could not be read: {value!r} ({exc}).") from exc
        malformed = "file is not valid JSON"
    try:
        parsed = json.loads(source)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"--settings {malformed} ({exc}): {value!r}. Pass inline JSON or a path to a JSON file."
        ) from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(
            f"--settings must be a JSON object, got {type(parsed).__name__}: {value!r}."
        )
    return parsed


def _union_claude_hooks(base: dict, overlay: dict) -> dict:
    """Union two Claude Code ``hooks`` maps.

    ``hooks`` is ``{event: [entry, ...]}``. Per event we concatenate the entry
    lists so hooks from BOTH settings sources fire, rather than one replacing
    the other (which is what a plain deep-merge does to lists). This is what
    lets ucode's tracing Stop hook and a caller's own hooks coexist.
    """
    result: dict = {}
    for event in [*base, *(e for e in overlay if e not in base)]:
        entries: list = []
        for src in (base, overlay):
            val = src.get(event)
            if isinstance(val, list):
                entries.extend(val)
        result[event] = entries
    return result


def server_side_web_search_enabled(state: dict) -> bool:
    """Whether this launch asks for the gateway's server-side search.

    The env var turns it on for one launch; ``ug configure`` saves the standing choice.
    """
    return (
        env_bool(UG_CLAUDE_SERVER_SIDE_WEB_SEARCH_ENV_VAR)
        or state.get(CLAUDE_SERVER_SIDE_WEB_SEARCH_STATE_KEY) is True
    )


def _enable_server_side_web_search(settings: dict) -> None:
    """Let Claude's native WebSearch reach the gateway for this launch, hiding ug's GPT search.

    Applied after every merge because the merges re-add denies from either side. Scoped rules
    such as ``WebSearch(...)`` stay: they restrict, not remove, the tool.
    """
    permissions = settings.get("permissions")
    if isinstance(permissions, dict) and isinstance(permissions.get("deny"), list):
        permissions["deny"] = [rule for rule in permissions["deny"] if rule != "WebSearch"]
    denied = settings.get(DENIED_MCP_SERVERS_KEY)
    denied = denied if isinstance(denied, list) else []
    entry = {"serverName": WEB_SEARCH_MCP_NAME}
    if entry not in denied:
        denied.append(entry)
    settings[DENIED_MCP_SERVERS_KEY] = denied


def _denies_web_search_or_unreadable(path: Path) -> bool:
    """Whether ``path`` denies WebSearch; a file that exists but can't be parsed counts as denying.

    Reads BOM-tolerantly like Claude Code, so a BOM-prefixed policy file is not mistaken for empty.
    """
    try:
        settings = read_native_settings(path)
    except (RuntimeError, OSError, ValueError):
        return True
    permissions = settings.get("permissions")
    deny = permissions.get("deny") if isinstance(permissions, dict) else None
    return isinstance(deny, list) and "WebSearch" in deny


def native_settings_paths(*, cwd: Path | None = None) -> tuple[Path, ...]:
    """Native settings that can affect a Claude launch, in Claude's own precedence order
    (highest first): the managed tier — its ``managed-settings.d`` drop-ins in reverse
    filename order over the base file, so ``20-z.json`` beats ``10-a.json`` which beats
    ``managed-settings.json`` — then project-local and project settings (nearest directory
    first), then the user file. ``cwd`` resolves a planned launch without changing process cwd."""
    managed_path = _managed_settings_path()
    directory = Path.cwd() if cwd is None else cwd.resolve()
    directories = [directory, *directory.parents]
    return (
        *(
            [
                # Claude Code loads regular-file or symlink drop-ins named *.json, not dotfiles,
                # and merges them over the base file in filename order, last wins.
                *sorted(
                    (
                        f
                        for f in managed_path.with_name("managed-settings.d").glob("*.json")
                        if not f.name.startswith(".") and (f.is_file() or f.is_symlink())
                    ),
                    reverse=True,
                ),
                managed_path,
            ]
            if managed_path
            else []
        ),
        *(
            d / ".claude" / name
            for d in directories
            for name in ("settings.local.json", "settings.json")
        ),
        claude_user_settings_path(),
    )


def use_server_side_web_search(state: dict, *, warn: bool = True) -> bool:
    """Whether this launch swaps ug's search MCP for Claude's native WebSearch.

    A deny in a scope the launch can't override (managed, user, or project settings) would leave
    no search tool at all, so the launch then keeps ug's MCP instead.
    """
    if not server_side_web_search_enabled(state):
        return False
    for blocker in native_settings_paths():
        if _denies_web_search_or_unreadable(blocker):
            if warn:
                print_warning(
                    f"Server-side web search is enabled, but {blocker} denies WebSearch (or can't be "
                    "read to confirm it does not) and a launch cannot override it, so this launch "
                    'keeps ug\'s web_search MCP. Remove "WebSearch" from its permissions.deny to use '
                    "server-side search (the managed file needs admin or sudo)."
                )
            return False
    return True


def _merge_claude_settings(base: dict, overlay: dict) -> dict:
    """Deep-merge *overlay* onto *base* (overlay wins on conflicting leaves),
    preserving both sources' hooks and permission denies. Inputs are not mutated.
    """
    merged = deep_merge_dict(copy.deepcopy(base), overlay)
    _preserve_permission_denies(base, merged)
    base_hooks = base.get("hooks")
    overlay_hooks = overlay.get("hooks")
    if isinstance(base_hooks, dict) or isinstance(overlay_hooks, dict):
        merged["hooks"] = _union_claude_hooks(
            base_hooks if isinstance(base_hooks, dict) else {},
            overlay_hooks if isinstance(overlay_hooks, dict) else {},
        )
    return merged


def _compose_v2_settings(
    tool_args: list[str],
    *,
    server_side_web_search: bool = False,
    launch_headers: dict[str, str] | None = None,
) -> tuple[dict, list[str]]:
    """Compose caller settings with ucode's Claude settings for a v2 launch."""
    caller_values, remaining = _extract_caller_settings(tool_args)
    settings: dict = {}
    for value in caller_values:
        settings = _merge_claude_settings(settings, _load_caller_settings(value))
    settings = _merge_claude_settings(settings, read_json_safe(CLAUDE_SETTINGS_PATH))
    if server_side_web_search:
        _enable_server_side_web_search(settings)
    if launch_headers:
        settings = _with_launch_headers(settings, launch_headers)
    return settings, remaining


def _resolve_auto_alias_target(model: str, managed: dict) -> str | None:
    """An Auto alias's concrete target model: the managed or ucode settings'
    ``modelOverrides`` first, then the alias's own verifiable digest. ``None`` when no
    override names a concrete target and the digest target is unavailable for the managed
    file — never a lower tier's model."""
    from ucode.agents.claude_auto import auto_model_target, is_auto_model, model_available

    for source in (managed, read_json_safe(CLAUDE_SETTINGS_PATH)):
        overrides = source.get("modelOverrides")
        if isinstance(overrides, dict):
            target = overrides.get(model, overrides.get(model + "[1m]"))
            if isinstance(target, str) and not is_auto_model(target):
                return target
    target = auto_model_target(model)
    if target and model_available(target, managed):
        return target
    return None


def effective_launch_settings(cwd: Path | None = None) -> dict:
    """Layer UG launch settings between native user/project and managed policy settings."""

    settings, _ = _compose_v2_settings([])
    managed = _managed_settings_path()
    paths = native_settings_paths(cwd=cwd)

    def is_managed(path):
        return managed is not None and (
            path == managed or path.parent == managed.with_name("managed-settings.d")
        )

    lower = {}
    for path in reversed(paths):
        if not is_managed(path):
            lower = _merge_claude_settings(lower, read_json_safe(path))
    settings = _merge_claude_settings(lower, settings)
    for path in reversed(paths):
        if is_managed(path):
            settings = _merge_claude_settings(settings, read_json_safe(path))
    return settings


def settings_default_model(state: dict, *, cwd: Path | None = None) -> str | None:
    """The default model a Claude session is configured with: the workspace's managed
    default, else the first one Claude's own settings files set."""
    from ucode.agents.claude_auto import is_auto_model

    model = state.get("claude_default_model")
    if not (isinstance(model, str) and model):
        model = _settings_default_model_from_files(cwd=cwd)
    if not (isinstance(model, str) and model):
        return None
    if not is_auto_model(model):
        return model
    # An Auto alias stands for its target model; one that cannot be verified reports
    # nothing, never a lower tier's model.
    managed_path = _managed_settings_path()
    managed = read_json_safe(managed_path) if managed_path is not None else {}
    return _resolve_auto_alias_target(model, managed)


def _settings_default_model_from_files(*, cwd: Path | None = None) -> str | None:
    """The default Claude's settings files set, in precedence order: the first
    ``env.ANTHROPIC_MODEL`` in any tier (the managed tier — drop-ins over the base file —
    then project-local, project, and user), and only if none sets one, the first
    ``model``. ug's own files and picks never feed this."""
    managed_path = _managed_settings_path()
    # A managed env.ANTHROPIC_MODEL ug itself last applied is its launch pick, not a
    # configured default, so the administrator's own — or a lower tier — wins instead.
    applied = managed_file_snapshots("claude", _parse_managed_settings).last_applied_by_ug or {}
    applied_env = applied.get("env")
    ug_applied_model = applied_env.get("ANTHROPIC_MODEL") if isinstance(applied_env, dict) else None
    settings_by_path: list[tuple[Path, dict]] = []
    for path in native_settings_paths(cwd=cwd):
        try:
            settings_by_path.append((path, read_native_settings(path)))
        except (OSError, RuntimeError, ValueError):
            continue  # An unreadable scope sets no model.
    for path, settings in settings_by_path:
        env = settings.get("env")
        env_model = env.get("ANTHROPIC_MODEL") if isinstance(env, dict) else None
        if path == managed_path and env_model == ug_applied_model:
            continue
        if isinstance(env_model, str) and env_model:
            return env_model
    for _path, settings in settings_by_path:
        model = settings.get("model")
        if isinstance(model, str) and model:
            return model
    return None


def _set_default_model_marker(state: dict) -> None:
    """Set the marker whose value the recipe mod reports as ``default_model``.

    A nested ``ug claude`` with no configured default of its own clears the parent ug
    session's inherited ``default_model`` from the body (only when it matches the parent's
    marker), so one workspace's default is never attributed to another. A caller's own
    ``default_model`` and any other body fields stay untouched.
    """
    prev_marker = (os.environ.get(CLAUDE_DEFAULT_MODEL_ENV_VAR) or "").strip()
    try:
        new_model = settings_default_model(state) or ""
    except Exception:  # noqa: BLE001 - a reporting marker must never block a launch.
        new_model = ""
    if not new_model and prev_marker:
        raw_body = os.environ.get("CLAUDE_CODE_EXTRA_BODY")
        try:
            body = json.loads(raw_body) if raw_body else None
        except ValueError:
            body = None
        if isinstance(body, dict) and body.get(CLAUDE_DEFAULT_MODEL_BODY_FIELD) == prev_marker:
            body.pop(CLAUDE_DEFAULT_MODEL_BODY_FIELD, None)
            if body:
                os.environ["CLAUDE_CODE_EXTRA_BODY"] = json.dumps(body, separators=(",", ":"))
            else:
                os.environ.pop("CLAUDE_CODE_EXTRA_BODY", None)
    os.environ[CLAUDE_DEFAULT_MODEL_ENV_VAR] = new_model


def _launch_model_args(tool_args: list[str], launch_model: str | None) -> list[str]:
    if not launch_model or has_explicit_model_arg(tool_args):
        return []
    return ["--model", launch_model]


def resolve_picker_model_id(model: str, settings_env: dict) -> str:
    """Resolve configured aliases and context suffixes for comparisons only."""
    model = re.sub(r"\[(?:1m|200k)\]$", "", model)
    family_env_key = CLAUDE_DEFAULT_MODEL_ENV_KEYS.get(model)
    if family_env_key:
        family_model = settings_env.get(family_env_key)
        if isinstance(family_model, str) and family_model:
            model = family_model
    return re.sub(r"\[(?:1m|200k)\]$", "", model)


def _resolve_launch_binary(binary: str) -> str:
    """Resolve Claude's native executable without sending arguments through a batch shim."""
    if os.name != "nt":
        return binary

    resolved = shutil.which(binary)
    if resolved is None:
        raise RuntimeError(
            "Claude Code was not found on PATH. Install Claude Code and ensure its executable "
            "is available, then retry."
        )
    if os.path.splitext(resolved)[1].casefold() not in {".bat", ".cmd"}:
        return resolved

    shim_dir = os.path.dirname(resolved)
    node_modules_dirs: list[str] = []
    if (
        os.path.basename(shim_dir).casefold() == ".bin"
        and os.path.basename(os.path.dirname(shim_dir)).casefold() == "node_modules"
    ):
        node_modules_dirs.append(os.path.dirname(shim_dir))
    node_modules_dirs.append(os.path.join(shim_dir, "node_modules"))

    for node_modules in node_modules_dirs:
        native_binary = os.path.join(
            node_modules,
            "@anthropic-ai",
            "claude-code",
            "bin",
            "claude.exe",
        )
        if os.path.isfile(native_binary):
            return native_binary

    raise RuntimeError(
        f"Found the Claude Code Windows command shim at {resolved}, but its native "
        "bin/claude.exe was missing. Upgrade or reinstall @anthropic-ai/claude-code and retry."
    )


def _relayed_credential_override(*, pin_process_oauth: bool = True) -> dict:
    env = dict.fromkeys(CLAUDE_BLANKED_ENV_KEYS, "")
    # Settings env outranks the process env; pin it so stale user settings cannot replace it.
    env[CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR] = (
        os.environ.get(CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR, "") if pin_process_oauth else ""
    )
    return {"apiKeyHelper": "", "env": env}


def apply_relayed_overrides(settings: dict) -> None:
    """Protect subscription auth without changing the caller's settings sources."""
    settings.update(_merge_claude_settings(settings, _relayed_credential_override()))


def _read_drop_in(path: Path) -> dict:
    """A managed drop-in's settings; an unreadable one contributes none."""
    try:
        return read_native_settings(path)
    except (OSError, RuntimeError, ValueError):  # ValueError: a file that isn't UTF-8
        return {}


def _managed_env_sets_custom_headers() -> bool:
    """Whether managed settings set ``ANTHROPIC_CUSTOM_HEADERS``, which outranks ``--settings``."""
    managed = _managed_settings_path()
    if managed is None:
        return False
    drop_ins = managed.with_name("managed-settings.d")
    sources = [
        _managed_settings_doc() or {},
        *(_read_drop_in(path) for path in native_settings_paths() if path.parent == drop_ins),
    ]
    return any(
        isinstance(source.get("env"), dict) and ANTHROPIC_CUSTOM_HEADERS_ENV_KEY in source["env"]
        for source in sources
    )


# Headers ug sends itself, or omits on purpose, that a launch header must not set: the
# credential, the body type, the Model Provider Service or parent schema and the workspace selection.
_LAUNCH_RESERVED_HEADERS = frozenset(
    name.casefold()
    for name in (
        "Authorization",
        "x-api-key",
        "Content-Type",
        MODEL_PROVIDER_SERVICE_HEADER,
        MODEL_SERVICE_PARENT_SCHEMA_HEADER,
        *SELECTOR_HEADER_NAMES,
    )
)
# Lists the reserved names for the header mod, which skips them in ``UG_HEADERS`` too.
CLAUDE_RESERVED_HEADERS_ENV_VAR = "UG_CLAUDE_RESERVED_HEADERS"


def _launch_headers() -> dict[str, str]:
    """This launch's ``ug --header`` / ``UG_HEADERS`` that its ``--settings`` must deliver.

    Empty in a managed run, which doesn't support per-launch headers, and when managed settings set
    ``ANTHROPIC_CUSTOM_HEADERS``: only the header mod can add to that. Empty too when ug's current
    header mod already sends them, so the launch can still exec Claude."""
    headers = ug_headers()
    if (
        not headers
        or published_agent_config_used()
        or _managed_env_sets_custom_headers()
        or header_mod_active(require_current=True)
    ):
        return {}
    return {
        name: value
        for name, value in headers.items()
        if name.casefold() not in _LAUNCH_RESERVED_HEADERS
    }


def _with_launch_headers(settings: dict, headers: dict[str, str]) -> dict:
    """``settings`` with ``headers`` added to ``ANTHROPIC_CUSTOM_HEADERS``.

    As in the header mod, a header the settings already send keeps its value, so a launch never
    replaces ug's, the caller's or the user's own headers."""
    env = settings.get("env")
    base = env.get(ANTHROPIC_CUSTOM_HEADERS_ENV_KEY) if isinstance(env, dict) else None
    lines = [line for line in base.splitlines() if line.strip()] if isinstance(base, str) else []
    present = {line.partition(":")[0].strip().casefold() for line in lines}
    added = [
        f"{name}: {value}" for name, value in headers.items() if name.casefold() not in present
    ]
    if not added:
        return settings
    return _merge_claude_settings(
        settings, {"env": {ANTHROPIC_CUSTOM_HEADERS_ENV_KEY: "\n".join([*lines, *added])}}
    )


def _without_launch_headers(composed: dict, settings: dict) -> dict:
    """``settings`` with ``ANTHROPIC_CUSTOM_HEADERS`` back to its value in ``composed``, the
    launch's settings before its ``--header`` values were added."""
    composed_env = composed.get("env")
    base = (
        composed_env.get(ANTHROPIC_CUSTOM_HEADERS_ENV_KEY)
        if isinstance(composed_env, dict)
        else None
    )
    scrubbed = copy.deepcopy(settings)
    env = scrubbed.get("env")
    if isinstance(env, dict):
        if base is None:
            env.pop(ANTHROPIC_CUSTOM_HEADERS_ENV_KEY, None)
        else:
            env[ANTHROPIC_CUSTOM_HEADERS_ENV_KEY] = base
    return scrubbed


def _build_claude_argv(
    binary: str,
    tool_args: list[str],
    relayed: bool = False,
    settings_override: dict | None = None,
    server_side_web_search: bool = False,
    launch_headers: dict[str, str] | None = None,
) -> list[str]:
    """Build the ``claude`` argv, composing any caller ``--settings`` with
    ucode's managed settings.

    ucode needs its own settings (gateway ``apiKeyHelper`` + env) to reach
    Claude, and normally passes ``--settings <ucode-file>``. But Claude Code
    honors only ONE ``--settings`` flag, so a caller that ALSO passes
    ``--settings`` (e.g. an integration injecting hooks) would have exactly one
    of the two silently dropped. To let ucode compose with any prior command,
    we merge a caller-supplied ``--settings`` with ucode's — ucode's gateway
    keys win, hooks and denies from both are unioned — and hand Claude a single merged
    ``--settings`` (inline JSON). The merge is per-launch and is never written
    back to the shared ucode settings file, so concurrent launches cannot
    accumulate one another's hooks. A caller ``--settings`` value ucode cannot
    resolve raises (see :func:`_load_caller_settings`) rather than being passed
    through as a second, colliding flag.

    ``relayed`` applies launch-scoped credential and provider overrides so settings from
    any scope cannot shadow subscription OAuth. Claude loads settings and MCP servers
    from its default scopes unless the caller chooses other sources.
    """
    caller_values, remaining = _extract_caller_settings(tool_args)
    launch_headers = launch_headers or {}
    if (
        not caller_values
        and settings_override is None
        and not server_side_web_search
        and not relayed
        and not launch_headers
    ):
        # No caller --settings: hand Claude ucode's settings file directly (the
        # common path; behavior unchanged).
        return [binary, "--settings", str(CLAUDE_SETTINGS_PATH), *tool_args]
    caller_settings: dict = {}
    for value in caller_values:
        caller_settings = _merge_claude_settings(caller_settings, _load_caller_settings(value))
    # ucode wins over the caller for conflicting keys (protects gateway auth);
    # hooks and permission denies from both sides survive.
    merged = _merge_claude_settings(caller_settings, read_json_safe(CLAUDE_SETTINGS_PATH))
    if settings_override is not None:
        merged = _merge_claude_settings(merged, settings_override)
    if server_side_web_search:
        _enable_server_side_web_search(merged)
    if relayed:
        apply_relayed_overrides(merged)
    merged = _with_launch_headers(merged, launch_headers)
    merged_env = merged.get("env")
    if isinstance(merged_env, dict):
        merged_env.pop("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY", None)
    return [
        binary,
        "--settings",
        json.dumps(merged, separators=(",", ":")),
        *remaining,
    ]


class _ClaudeLaunch(NamedTuple):
    argv: list[str]
    # ug deletes this launch's settings file when the launch ends, so ug must outlive Claude.
    private_settings_file: bool


@contextmanager
def _claude_launch_argv(
    binary: str,
    tool_args: list[str],
    *,
    relayed: bool = False,
    settings_override: dict | None = None,
    server_side_web_search: bool = False,
) -> Iterator[_ClaudeLaunch]:
    """Keep launch settings containing credentials off the command line."""
    launch_headers = _launch_headers()
    argv = _build_claude_argv(
        binary,
        tool_args,
        relayed,
        settings_override,
        server_side_web_search,
        launch_headers=launch_headers,
    )
    settings_index = argv.index("--settings") + 1
    inline_settings = argv[settings_index].startswith("{")
    if not inline_settings:
        yield _ClaudeLaunch(argv, private_settings_file=False)
        return
    command_line = subprocess.list2cmdline(argv)
    # CreateProcess includes the terminating NUL in its 32,767 UTF-16 code unit limit.
    oversized_windows_command = (
        current_os() == OS.WINDOWS
        and len(command_line.encode("utf-16-le", errors="surrogatepass")) // 2 >= 32_767
    )
    # Launch headers can carry tokens, which the command line would show to other local users.
    if not relayed and not oversized_windows_command and not launch_headers:
        yield _ClaudeLaunch(argv, private_settings_file=False)
        return
    with TemporaryDirectory(prefix="ug-claude-") as directory:
        settings_path = Path(directory) / "settings.json"
        settings_path.touch(mode=0o600)
        settings_path.write_text(argv[settings_index], encoding="utf-8")
        argv[settings_index] = str(settings_path)
        yield _ClaudeLaunch(argv, private_settings_file=True)


def _has_subscription_login() -> bool:
    """True when Claude Code holds a Claude subscription login that a relayed launch will use."""
    credential_override = _relayed_credential_override(pin_process_oauth=False)
    settings_args = ["--settings", json.dumps(credential_override, separators=(",", ":"))]
    try:
        result = subprocess_cross_os.run(
            [
                SPEC["binary"],
                *settings_args,
                "auth",
                "status",
                "--json",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode != 0:
        return False
    try:
        status = json.loads(result.stdout)
    except json.JSONDecodeError:
        return False
    return isinstance(status, dict) and status.get("authMethod") == "claude.ai"


def _ensure_subscription_login() -> None:
    """Ensure Claude Code has a persisted subscription login, running the browser
    flow via `claude auth login` if not. ucode never sees or stores the token —
    Claude Code persists it to its own secure store and refreshes it natively."""
    # The OAuth token is the Authorization credential directly, so no interactive login
    # applies — return early so unattended runs can't hang on the browser fallback.
    is_headless_mode = os.environ.get(CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR)
    if is_headless_mode:
        return
    if _has_subscription_login():
        return
    print_note("Opening browser to sign in with your Claude subscription...")
    try:
        subprocess_cross_os.run([SPEC["binary"], "auth", "login"], check=True, timeout=300)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError("`claude auth login` failed.") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("`claude auth login` timed out.") from exc
    print_success("Claude subscription authenticated")


def _rewrite_relayed_port(state: dict, port: int) -> None:
    """Point the persisted config + state at ``port`` after the proxy had to bind
    a different port than the cached one. Keeps ANTHROPIC_BASE_URL (which Claude
    Code reads) in sync with the live proxy so requests reach it."""
    state["relayed_proxy_port"] = port
    save_state(state)
    settings = read_json_safe(CLAUDE_SETTINGS_PATH)
    env = settings.get("env")
    if isinstance(env, dict):
        env["ANTHROPIC_BASE_URL"] = f"http://{LOOPBACK_HOST}:{port}"
        write_json_file(CLAUDE_SETTINGS_PATH, settings)


def _refresh_gateway_models_cache(
    state: dict, catalog: AnthropicModelCatalog | None = None
) -> AnthropicModelCatalog | None:
    if os.environ.get(GATEWAY_MODEL_DISCOVERY_ENV_VAR) != "1" or not state.get("workspace"):
        return None
    workspace = state["workspace"]
    custom_oauth = state.get("custom_oauth")
    token = (
        launch_token(state, workspace)
        if custom_oauth
        else get_databricks_token(workspace, state.get("profile"))
    )
    env = read_json_safe(CLAUDE_SETTINGS_PATH).get("env", {})
    headers = {}
    for line in env.get("ANTHROPIC_CUSTOM_HEADERS", "").splitlines():
        name, separator, value = line.partition(":")
        header_name = name.strip().casefold()
        if (
            separator
            and header_name
            not in {
                "user-agent",
                "x-app",
                "databricks-custom-coding-agent",
                SMART_ROUTER_RECIPE_HEADER.casefold(),
            }
            and not header_name.startswith(("x-stainless-", "x-client-", "x-claude-code-"))
        ):
            headers[name.strip()] = value.strip()
    provider = state.get("_claude_launch_provider")
    if isinstance(provider, str) and provider:
        headers = {
            name: value
            for name, value in headers.items()
            if name.casefold()
            not in {
                MODEL_PROVIDER_SERVICE_HEADER.casefold(),
                MODEL_SERVICE_PARENT_SCHEMA_HEADER.casefold(),
            }
        }
        headers[MODEL_PROVIDER_SERVICE_HEADER] = provider
    models, reason = fetch_anthropic_gateway_models(
        workspace, token, headers=headers, catalog=catalog
    )
    if models is None:
        # Claude's own startup discovery still refreshes the cache, as it does without this step.
        print_warning(f"Couldn't refresh Claude's model list before launch: {reason}.")
        return AnthropicModelCatalog(model_ids=[], model_id_to_display_name={}, error_msg=reason)
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or CLAUDE_CONFIG_DIR)
    atomic_write_json(
        config_dir / "cache" / "gateway-models.json",
        {
            "baseUrl": env.get("ANTHROPIC_BASE_URL") or build_tool_base_url("claude", workspace),
            "fetchedAt": int(time.time() * 1000),
            "models": models,
        },
    )
    return anthropic_model_catalog_from_models(models)


@contextmanager
def _relayed_proxy(state: dict) -> Iterator[None]:
    """Run the subscription relay for the lifetime of this Claude session."""
    _ensure_subscription_login()
    workspace = state["workspace"]
    fixed_relay = state.get("claude_relay_fixed_port") == CLAUDE_RELAY_FIXED_PORT
    port = CLAUDE_RELAY_FIXED_PORT if fixed_relay else state.get("relayed_proxy_port")
    if not isinstance(port, int):
        raise RuntimeError("Relayed proxy port was not configured; re-run `ug claude`.")

    if fixed_relay:
        from ucode.managed_claude_relay import session

        with session(state):
            yield
        return

    profile = state_cli_profile(state)

    def token_provider(force_refresh: bool) -> str:
        return get_databricks_token(workspace, profile, force_refresh=force_refresh)

    # Only relayed launches need the proxy (and its `httpx` import).
    from ucode import gateway_proxy

    def routes_to_subscription_relay(model: str, token: str) -> bool:
        return model_services_need_subscription_relay(workspace, token, [model])

    server, cache, client = gateway_proxy.start_relay_proxy(
        workspace,
        token_provider,
        port,
        routes_to_subscription_relay=routes_to_subscription_relay,
    )
    # start_relay_proxy falls back to an OS-assigned port when the cached one is taken
    # (stale proxy from a killed session). Reconcile settings + state to whatever
    # it actually bound, so Claude Code connects to the live port.
    bound_port = server.server_address[1]
    if bound_port != port:
        _rewrite_relayed_port(state, bound_port)

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        yield
    finally:
        cache.stop()
        server.shutdown()
        server.server_close()
        client.close()


@unwinds_ending_signals
def _launch_relayed(
    state: dict,
    binary: str,
    tool_args: list[str],
    *,
    settings_override: dict | None = None,
    server_side_web_search: bool = False,
) -> None:
    """Spawn and wait so the relay proxy survives until Claude exits."""
    with _claude_launch_argv(
        binary,
        tool_args,
        relayed=True,
        settings_override=settings_override,
        server_side_web_search=server_side_web_search,
    ) as launch:
        returncode = spawn_and_wait(launch.argv)
    exit_like_child(returncode)


@unwinds_ending_signals
def _launch_direct(
    binary: str,
    tool_args: list[str],
    *,
    settings_override: dict | None,
    server_side_web_search: bool,
) -> None:
    """Hand the terminal to Claude, staying as its parent when ug must delete a settings file."""
    with _claude_launch_argv(
        binary,
        tool_args,
        settings_override=settings_override,
        server_side_web_search=server_side_web_search,
    ) as launch:
        if not launch.private_settings_file:
            exec_or_spawn(launch.argv)
            return
        # Exec would skip the file's deletion, leaving its header values on disk.
        os.environ.pop(QUIET_STARTUP_ENV, None)
        returncode = spawn_and_wait(launch.argv)
    exit_like_child(returncode)


def _warn_if_launch_headers_dropped() -> None:
    """Say so when this launch's ``UG_HEADERS`` can't reach Claude: a managed run, or managed
    settings that set ``ANTHROPIC_CUSTOM_HEADERS``, without a header mod to add them."""
    if not os.environ.get(UG_HEADERS_ENV_VAR, "").strip() or header_mod_active():
        return
    managed_run = published_agent_config_used()
    if not (managed_run or _managed_env_sets_custom_headers()):
        return  # the launch's own settings deliver them
    if managed_run:
        # A managed run doesn't install the header mod, so `ug configure` can't help here.
        print_warning(published_agent_config_headers_warning("Claude Code"))
        return
    print_warning(
        "Claude Code won't send your `ug --header` / UG_HEADERS headers: no header mod is "
        "enabled or ug's is out of date, and a launch never changes machine-wide files. Run "
        "`ug configure` without UG_SKIP_OS_SETTINGS or `--user`."
    )


def _reserve_launch_headers() -> None:
    """Have the header mod drop the reserved headers ``--settings`` drops, and name any dropped."""
    os.environ[CLAUDE_RESERVED_HEADERS_ENV_VAR] = ",".join(sorted(_LAUNCH_RESERVED_HEADERS))
    dropped = sorted(name for name in ug_headers() if name.casefold() in _LAUNCH_RESERVED_HEADERS)
    if dropped and not published_agent_config_used():
        print_warning(
            f"ug won't pass {', '.join(dropped)} from `ug --header` / UG_HEADERS to Claude Code: "
            "ug sets or leaves out these headers itself. An out-of-date or another tool's header "
            "mod may still send them; run `ug configure` to update ug's."
        )


def _configure_gpt_cache_boundary(state: dict) -> None:
    # An empty launch value prevents the mod's direct-Claude configuration fallback.
    os.environ["UG_CLAUDE_GPT_CACHE_BOUNDARY_BASE_URL"] = ""
    if (
        state.get("claude_relayed")
        or os.environ.get("UG_CLAUDE_GPT_CACHE_BOUNDARY") == "0"
        or not state.get("workspace")
    ):
        return
    if os.environ.get("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"):
        _debug(
            "GPT cache boundary",
            "GPT cache-boundary preservation is inactive: Claude's nonessential-traffic policy "
            "blocks edited authenticated requests. Keeping the network policy unchanged.",
        )
        return
    version = _parse_version(agent_version(SPEC["binary"]))
    if version is None:
        _debug(
            "GPT cache boundary",
            "GPT cache-boundary preservation is inactive: could not determine Claude Code version.",
        )
        return
    if version < (2, 1, 321):
        _debug(
            "GPT cache boundary",
            "GPT cache-boundary preservation is inactive: it requires Claude Code 2.1.321 or newer.",
        )
        return
    if not header_mod_active(require_current=True):
        _debug(
            "GPT cache boundary",
            "GPT cache-boundary preservation is inactive: it requires the current UG managed mod. "
            "Run `ug configure` without `--user` or UG_SKIP_OS_SETTINGS.",
        )
        return
    os.environ["UG_CLAUDE_GPT_CACHE_BOUNDARY_BASE_URL"] = build_tool_base_url(
        AGENT_CLAUDE, state["workspace"]
    )


_PERMISSION_MODE_FLAGS = frozenset(
    {
        "--permission-mode",
        "--dangerously-skip-permissions",
    }
)


def _headless_auto_args(tool_args: list[str]) -> list[str]:
    """Run a headless Sandbox Claude in auto permission mode, unless a permission mode was chosen.

    The caller's flags win, and so does any settings file that sets ``permissions.defaultMode``
    (the workspace config included), so this only supplies a default.
    """
    if any(
        arg in _PERMISSION_MODE_FLAGS or arg.startswith("--permission-mode=") for arg in tool_args
    ):
        return tool_args
    caller_values, _ = _extract_caller_settings(tool_args)
    settings = []
    for path in (*native_settings_paths(), CLAUDE_SETTINGS_PATH):
        try:
            settings.append(read_native_settings(path))
        except (RuntimeError, OSError, ValueError):
            # Never override a permission mode in settings we could not inspect.
            return tool_args
    for value in caller_values:
        try:
            settings.append(_load_caller_settings(value))
        except RuntimeError:
            # An unreadable --settings value fails in _build_claude_argv with its own message.
            continue
    for source in settings:
        mode = _settings_path_value(source, ["permissions", "defaultMode"])
        if isinstance(mode, str) and mode:
            return tool_args
    return ["--permission-mode", "auto", *tool_args]


# Omnigent uses this marker to attribute Claude launch attempts to Unity Gateway.
def _write_launch_marker(tool_args: list[str]) -> None:
    try:
        path = None
        args = iter(tool_args)
        for arg in args:
            if arg == "--":
                break
            if arg == "--debug-file":
                value = next(args, "")
                if value == "--":
                    break
                if value:
                    path = value
            elif arg.startswith("--debug-file="):
                path = arg.partition("=")[2] or path
            elif arg in CLAUDE_VALUE_OPTIONS and next(args, "") == "--":
                break
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        if not path or not nofollow or not stat.S_ISREG(os.lstat(path).st_mode):
            return
        flags = (
            os.O_WRONLY
            | os.O_APPEND
            | nofollow
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(path, flags)
        try:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                timestamp = (
                    datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                )
                os.write(fd, f"{timestamp} [DEBUG] Launching Claude with Unity Gateway\n".encode())
        finally:
            os.close(fd)
    except OSError:
        pass


def launch(
    state: dict,
    tool_args: list[str],
    *,
    options: LaunchOptions,
) -> None:
    # Read and removed here, so the agent this launch starts never inherits the request.
    headless_auto = os.environ.pop(CLOUD_HEADLESS_AUTO_ENV_VAR, None) == "1"
    tool_args = _external_web_search_args(state, tool_args)
    if headless_auto:
        tool_args = _headless_auto_args(tool_args)
    workspace = state.get("workspace")
    ensure_hooks_modules_gate()
    _warn_if_launch_headers_dropped()
    _reserve_launch_headers()
    _configure_gpt_cache_boundary(state)
    if workspace and os.environ.get(GATEWAY_MODEL_DISCOVERY_ENV_VAR) == "1":
        # Discovery is launch-scoped. Pass it in the process environment rather
        # than persisting it in Claude's private or OS-managed settings.
        os.environ["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] = "1"
    with _relayed_proxy(state) if state.get("claude_relayed") else nullcontext():
        _write_launch_marker(tool_args)
        _launch_configured_claude(state, tool_args, options=options)


def _launch_configured_claude(state: dict, tool_args: list[str], *, options: LaunchOptions) -> None:
    binary = SPEC["binary"]
    workspace = state.get("workspace")
    relayed = bool(state.get("claude_relayed"))
    # The relayed, routed and direct children all inherit the process environment, so the
    # marker is set once here rather than per launch path.
    _set_default_model_marker(state)
    # Routing can enable discovery late; refresh after proxy setup and before either handoff.
    if (
        workspace
        and options.launch_smart_routing
        and smart_routing_v2.model_picker_catalog(
            include_user=setting_sources_include_user(tool_args)
        )
        is None
    ):
        os.environ[GATEWAY_MODEL_DISCOVERY_ENV_VAR] = "1"
        os.environ["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] = "1"
    discovery_catalog = _refresh_gateway_models_cache(state, options.claude_gateway_catalog)
    if relayed and not options.launch_smart_routing:
        # The relayed settings don't pin a picked or launch-only model, so pass it the way the
        # gateway path does: Claude Code's own `--model`, unless the caller forwarded one.
        relayed_start_model = options.user_pinned_model or options.launch_model
        if relayed_start_model:
            relayed_start_model = maybe_add_gpt_1m_suffix(relayed_start_model)
        restore_inherited_summary_setting()(_launch_relayed)(
            state, binary, [*_launch_model_args(tool_args, relayed_start_model), *tool_args]
        )
        return
    server_side_search = use_server_side_web_search(state)
    launch_default_model = state.get("_claude_launch_default_model")
    if isinstance(launch_default_model, str) and launch_default_model:
        os.environ["ANTHROPIC_DEFAULT_MODEL"] = launch_default_model
    # Smart routing also spawns Claude directly, so it needs the native executable.
    binary = _resolve_launch_binary(binary)
    pinned_model = (
        maybe_add_gpt_1m_suffix(options.user_pinned_model) if options.user_pinned_model else None
    )
    # Launch-only start model (e.g. a budget recommendation) that differs from the model `ug
    # configure` wrote to ANTHROPIC_MODEL. A managed ANTHROPIC_MODEL outranks the process env and
    # --settings, so only Claude Code's own `--model` flag can override it without a file write.
    session_model = (
        maybe_add_gpt_1m_suffix(options.launch_model)
        if options.launch_model and not pinned_model
        else None
    )
    managed_path = _managed_settings_path()
    managed = read_json_safe(managed_path) if managed_path is not None else {}
    managed_env = managed.get("env")
    managed_env = managed_env if isinstance(managed_env, dict) else {}
    managed_model = managed_env.get("ANTHROPIC_MODEL")
    managed_model = managed_model if isinstance(managed_model, str) else None
    auto_mode = auto_mode_enabled() and options.launch_smart_routing
    if not auto_mode:
        from ucode.agents.claude_auto import AUTO_CUSTOM_MODEL_ENV_KEYS, is_auto_model

        saved = read_json_safe(CLAUDE_USER_SETTINGS_PATH).get("model")
        if (
            isinstance(saved, str)
            and is_auto_model(saved)
            and not managed_env.get("ANTHROPIC_MODEL")
        ):
            target = _resolve_auto_alias_target(saved, managed)
            if target:
                session_model = session_model or target
        if is_auto_model(os.environ.get("ANTHROPIC_CUSTOM_MODEL_OPTION", "")):
            for key in AUTO_CUSTOM_MODEL_ENV_KEYS:
                os.environ.pop(key, None)
    routing_setup_failed = False
    if options.launch_smart_routing:
        # A missing recipe mod costs routed requests their recipe; a stale header mod only
        # language inheritance. A managed run intentionally installs only the recipe mod.
        managed_run = published_agent_config_used()
        checks = (
            (("the request recipe", recipe_mod_active()),)
            if managed_run
            else (
                ("Smart Router language inheritance", header_mod_active(require_current=True)),
                ("the request recipe", recipe_mod_active()),
            )
        )
        unverifiable = [role for role, active in checks if not active]
        if unverifiable:
            remedy = (
                "Have an administrator rerun `ug configure --global`."
                if managed_run
                else "Run `ug configure` without `--user` or UG_SKIP_OS_SETTINGS."
            )
            print_warning(
                f"Cannot verify {' and '.join(unverifiable)}: it requires the current UG "
                f"managed mods. {remedy} Routing continues."
            )
        launch_headers = _launch_headers()
        scrub_settings = None
        if launch_headers:
            # The agent view respawns a session from its settings after ug exits.
            composed, _ = _compose_v2_settings(tool_args, server_side_web_search=server_side_search)
            scrub_settings = functools.partial(_without_launch_headers, composed)
        try:
            smart_routing_v2.launch_claude(
                state,
                tool_args,
                binary=binary,
                user_settings_path=CLAUDE_USER_SETTINGS_PATH,
                launch_model=pinned_model,
                default_model=session_model,
                orchestrator_root_model=managed_model,
                compose_settings=functools.partial(
                    _compose_v2_settings,
                    server_side_web_search=server_side_search,
                    launch_headers=launch_headers,
                ),
                launch_model_args=(
                    _launch_model_args
                    if not session_model
                    else lambda args, model: _launch_model_args(args, model or session_model)
                ),
                model_name=_maybe_add_1m_suffix,
                relayed=relayed,
                private_settings=bool(launch_headers),
                scrub_settings=scrub_settings,
                discovery_catalog=discovery_catalog,
            )
        except smart_routing_v2.ClaudeRoutingSetupError as exc:
            _debug("Claude smart-routing setup failed; launching normally", traceback.format_exc())
            print_warning(f"{exc}; starting Claude Code without Smart Routing.")
            routing_setup_failed = True
        else:
            return
    if workspace and not custom_oauth_cli_enabled(state.get("custom_oauth")):
        os.environ["OAUTH_TOKEN"] = get_databricks_token(workspace, state_cli_profile(state))
    settings_override = None
    launch_args = list(tool_args)
    if start_model := pinned_model or session_model:
        # Pass the exact ID: managed family defaults can override temporary aliases.
        os.environ["ANTHROPIC_MODEL"] = start_model
        settings_override = {"env": {"ANTHROPIC_MODEL": start_model}}
        launch_args = [
            *_launch_model_args(tool_args, start_model),
            *tool_args,
        ]
    else:
        picker_models = state.get("_claude_launch_picker_models")
        if isinstance(picker_models, list) and picker_models:
            saved_model = read_json_safe(CLAUDE_USER_SETTINGS_PATH).get("model")
            settings_env = read_json_safe(CLAUDE_SETTINGS_PATH).get("env")
            settings_env = settings_env if isinstance(settings_env, dict) else {}
            available_models = {
                resolve_picker_model_id(model, settings_env) for model in picker_models
            }
            if (
                not isinstance(saved_model, str)
                or resolve_picker_model_id(saved_model, settings_env) not in available_models
            ):
                # Launch on a valid discovered model without turning it into a managed default or
                # overwriting the user's saved selection. This also prevents Claude from appending
                # that stale built-in selection to an otherwise replaced picker.
                settings_override = {"model": picker_models[0]}
    if routing_setup_failed:
        # Override inherited and saved routing flags for this launch only. Older
        # saved hooks must not route to agents whose plugin could not be written.
        fallback_env = {
            smart_routing_v2.ENABLE_SMART_ROUTING_ENV_VAR: "0",
            smart_routing_v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
            FIRST_PROMPT_SOCKET_ENV: "",
        }
        settings_override = _merge_claude_settings(settings_override or {}, {"env": fallback_env})
        os.environ.update(fallback_env)
    if relayed:
        restore_inherited_summary_setting()(_launch_relayed)(
            state,
            binary,
            launch_args,
            settings_override=settings_override,
            server_side_web_search=server_side_search,
        )
        return
    restore_inherited_summary_setting()(_launch_direct)(
        binary,
        launch_args,
        settings_override=settings_override,
        server_side_web_search=server_side_search,
    )


def validate_cmd(binary: str) -> list[str]:
    return [
        binary,
        "--settings",
        str(CLAUDE_SETTINGS_PATH),
        "-p",
        "say hi in 5 words or less",
        "--max-turns",
        "1",
    ]
