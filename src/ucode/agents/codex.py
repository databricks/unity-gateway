"""Codex agent: writes ~/.codex/ucode.config.toml for Databricks-backed Codex."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import signal
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from subprocess import CalledProcessError, SubprocessError, TimeoutExpired
from xml.sax.saxutils import unescape

import tomlkit
from tomlkit.exceptions import ParseError

from ucode import agents, background_service, config_io, databricks, metrics
from ucode.codex_config import (
    CODEX_MODEL_PROVIDER_NAME,
    ModelVisibility,
    catalog_slugs,
    codex_config_args,
    codex_managed_config_path,
    custom_catalog_models,
    first_config_value,
    is_codex_app_server_launch,
    is_codex_exec_launch,
    report_default_model,
    skip_codex_catalog_build,
    strip_hook_trust_state,
)
from ucode.config_io import (
    APP_DIR,
    ToolSpec,
    backup_existing_file,
    deep_merge_dict,
    is_dry_run,
    prune_key_paths,
    read_json_safe,
    read_toml_safe,
    write_json_file,
    write_toml_file,
)
from ucode.constants import (
    AGENT_CODEX,
    AI_GATEWAY_REQUEST_TAGS_HEADER,
    API_MLFLOW_RESPONSES,
    LOOPBACK_HOST,
    MODEL_PROVIDER_SERVICE_HEADER,
    MODEL_SERVICE_PARENT_SCHEMA_HEADER,
    SMART_ROUTER_RECIPE_HEADER,
)
from ucode.custom_oauth import (
    CUSTOM_OAUTH_TIMEOUT_MS,
    CustomOAuthConfig,
    build_custom_auth_token_argv,
    launch_token,
    launch_token_uses_bearer_command,
    state_cli_profile,
)
from ucode.databricks import (
    CODEX_RELAY_LOOKUP_MAX_AGE_S,
    CodexCatalogSource,
    CodexMpsModelCatalogUnavailable,
    RelayLookup,
    _fetch_codex_model_catalog,
    build_auth_token_argv,
    build_mcp_proxy_argv,
    build_mcp_service_url,
    build_tool_base_url,
    custom_model_services,
    get_model_provider_service,
)
from ucode.launcher import exec_or_spawn
from ucode.managed_files import (
    CODEX_MODEL_CATALOG_NAME,
    CODEX_REQUIREMENTS_FILE,
    OS,
    ManagedFileWriteUnavailable,
    SettingsPassthrough,
    apply_settings_passthrough,
    codex_model_catalog_path,
    codex_system_config_path,
    current_os,
    explicit_managed_writes,
    is_semantically_equal,
    machine_wide_only,
    managed_companion_file,
    managed_file_conflicts,
    managed_file_has_changes,
    managed_file_is_verified,
    managed_file_scope,
    managed_file_snapshots,
    managed_file_status,
    managed_files_supported,
    managed_settings_skipped,
    managed_write_session,
    managed_writes_allowed,
    mark_managed_file_verified,
    preserve_sessions,
    privileged_files_have_changes,
    published_agent_config_agent_state,
    published_agent_config_marker,
    published_agent_config_used,
    read_managed_file,
    reconcile_privileged_files,
    record_preserve_sessions_skip,
    record_settings_passthrough,
    revert_managed_file,
    same_ug_user_agent,
    unversioned_ug_user_agent,
    warn_managed_write_skipped,
    withdraw_ug_managed_paths,
)
from ucode.managed_files import (
    _reconcile_managed_file as reconcile_managed_file,
)
from ucode.os_compatibility import subprocess_cross_os
from ucode.smart_routing import routing
from ucode.smart_routing import v2 as smart_routing_v2
from ucode.smart_routing.codex_hooks import (
    codex_catalog_is_bundled,
    remove_smart_routing_hooks,
    routing_models,
    sync_smart_routing_hooks,
)
from ucode.smart_routing.codex_routing import codex_model_id, prioritize_gpt_models
from ucode.smart_routing.routing import configured_router_name
from ucode.smart_routing.session_env import SESSION_DIRECTORY_PREFIX
from ucode.state import (
    get_model_location,
    get_provider_service,
    is_tool_managed,
    load_full_state,
    mark_tool_managed,
    save_state,
)
from ucode.telemetry import agent_version, ucode_user_agent, ug_version
from ucode.ug_headers import published_agent_config_headers_warning, ug_headers
from ucode.ui import (
    print_important,
    print_note,
    print_success,
    print_warning,
    print_warning_err,
)
from ucode.workspace import (
    mcp_entry_matches_workspace,
    pin,
    workspace_headers,
    workspace_id_args,
)
from ucode.workspace_key import workspace_key

from .args import CodexConfigCatalog, LaunchOptions, explicit_model_arg_value
from .codex_catalog import (
    CodexNotInstalledError,
    enable_desktop_collaboration,
    prepare_codex_catalog,
    validate_codex_catalog,
)
from .request_tags import request_tags_header_value

CODEX_CONFIG_DIR = Path.home() / ".codex"
CODEX_PROFILE_NAME = "ucode"
CODEX_CONFIG_PATH = CODEX_CONFIG_DIR / f"{CODEX_PROFILE_NAME}.config.toml"
CODEX_BACKUP_PATH = APP_DIR / "codex-ucode-config.backup.toml"
CODEX_MODEL_CATALOG_PATH = APP_DIR / "codex-model-catalog.json"
# The static catalog `ug configure` names in the machine-wide config.toml for every user; the
# single constant managed_files derives every OS's catalog path from.
MANAGED_MODEL_CATALOG_NAME = CODEX_MODEL_CATALOG_NAME
LEGACY_CODEX_CONFIG_PATH = CODEX_CONFIG_DIR / "config.toml"
LEGACY_CODEX_BACKUP_PATH = APP_DIR / "codex-config.backup.toml"
LEGACY_CODEX_MODEL_PROVIDER_NAME = "ucode-databricks"
# Relay sessions use a separate provider so managed `Databricks` authentication remains intact.
CODEX_APP_RELAY_PROVIDER_NAME = "DatabricksRelay"
# ug owns the provider http_headers table and its auth/requires_openai_auth mode, so they are
# pruned before each merge and rewritten from render_overlay — dropping stale routing and admin
# headers or a previous relayed/non-relayed mode that deep_merge cannot delete.
_PROVIDER_HTTP_HEADERS_KEY_PATHS = [
    ["model_providers", CODEX_MODEL_PROVIDER_NAME, key]
    for key in ("http_headers", "auth", "requires_openai_auth")
]
# Windows requirements.toml replaces the whole provider entry, so launch-scoped headers set with
# `-c` would be dropped; Codex reads them from these variables instead.
_LAUNCH_ROUTING_HEADER_ENV_VARS = {
    MODEL_PROVIDER_SERVICE_HEADER: "UG_CODEX_MODEL_PROVIDER_SERVICE",
    MODEL_SERVICE_PARENT_SCHEMA_HEADER: "UG_CODEX_MODEL_SERVICE_PARENT_SCHEMA",
    SMART_ROUTER_RECIPE_HEADER: "UG_CODEX_SMART_ROUTER_RECIPE",
    AI_GATEWAY_REQUEST_TAGS_HEADER: "UG_CODEX_REQUEST_TAGS",
}
# Codex 0.156.0 first enforces requirements.toml's provider lock, which a managed run writes;
# older releases ignore it and would leave developers free to bypass the gateway.
MINIMUM_CODEX_VERSION = (0, 156, 0)
MINIMUM_CODEX_VERSION_TEXT = "0.156.0"
MINIMUM_SMART_ROUTING_CODEX_VERSION = (0, 171, 0)
MINIMUM_SMART_ROUTING_CODEX_VERSION_TEXT = "0.171.0"
# Codex 0.134.0 introduced per-profile config files; older releases use the legacy layout.
LEGACY_LAYOUT_CODEX_VERSION = (0, 134, 0)
LEGACY_LAYOUT_CODEX_VERSION_TEXT = "0.134.0"
# Retained only to identify and remove state written by the legacy persisted opt-in.
SMART_ROUTING_STATE_KEY = smart_routing_v2.LEGACY_STATE_KEY
APP_SERVER_SMART_ROUTING_STARTING_MODEL = "gpt-5.6-luna"

SPEC: ToolSpec = {
    "binary": "codex",
    "package": "@openai/codex",
    "display": "Codex",
    "config_path": CODEX_CONFIG_PATH,
    "backup_path": CODEX_BACKUP_PATH,
}

MANAGED_KEYS: list[list[str]] = [
    ["model_provider"],
    ["model"],
    ["model_providers", CODEX_MODEL_PROVIDER_NAME],
    ["model_providers", CODEX_MODEL_PROVIDER_NAME, "http_headers"],
]

LEGACY_MANAGED_KEYS: list[list[str]] = [
    ["profile"],
    ["profiles", CODEX_PROFILE_NAME],
    ["model_providers", CODEX_MODEL_PROVIDER_NAME],
    ["model_providers", CODEX_MODEL_PROVIDER_NAME, "http_headers"],
]


def _parse_version(value: str) -> tuple[int, int, int] | None:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", value)
    if not match:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def smart_routing_version_supported(version: str) -> bool:
    parsed = _parse_version(version)
    return parsed is not None and (
        parsed > MINIMUM_SMART_ROUTING_CODEX_VERSION
        or (parsed == MINIMUM_SMART_ROUTING_CODEX_VERSION and "-" not in version.partition("+")[0])
    )


def minimum_version_error(*, smart_routing_enabled: bool = False) -> str | None:
    version = agent_version(SPEC["binary"])
    parsed = _parse_version(version)
    if smart_routing_enabled:
        if parsed is None:
            # The short telemetry probe can time out on a cold npm wrapper.
            version = agent_version(SPEC["binary"], timeout=10)
            parsed = _parse_version(version)
        if parsed is None:
            raise RuntimeError(
                "Could not determine the installed Codex version. "
                f"Smart routing requires Codex {MINIMUM_SMART_ROUTING_CODEX_VERSION_TEXT} "
                "or newer. Run `codex --version` to check the installation, "
                "or launch with --disable-smart-routing."
            )
        if smart_routing_version_supported(version):
            return None
        return (
            f"Codex smart routing requires Codex {MINIMUM_SMART_ROUTING_CODEX_VERSION_TEXT} "
            f"or newer for native delegation and status-line provider support; found {version}. "
            "Upgrade Codex or launch with --disable-smart-routing."
        )
    if parsed is None or parsed >= MINIMUM_CODEX_VERSION:
        return None
    return f"ug requires Codex {MINIMUM_CODEX_VERSION_TEXT} or newer; found {version}."


def _use_legacy_layout() -> bool:
    """Return True when the installed Codex CLI predates per-profile config files.

    Codex 0.134.0 introduced support for `--profile <name>` resolving to
    `~/.codex/<name>.config.toml`. Older releases only honor a single
    `~/.codex/config.toml` with `[profiles.<name>]` sections. When the version
    is unknown we keep the new layout (matches the prior "unknown does not
    block" semantic).
    """
    parsed = _parse_version(agent_version(SPEC["binary"]))
    if parsed is None:
        return False
    return parsed < LEGACY_LAYOUT_CODEX_VERSION


def has_ucode_config() -> bool:
    """Return whether ucode has already written a Codex configuration."""
    if CODEX_CONFIG_PATH.exists():
        return True
    if not LEGACY_CODEX_CONFIG_PATH.exists():
        return False
    doc = read_toml_safe(LEGACY_CODEX_CONFIG_PATH)
    profiles = doc.get("profiles")
    return (
        doc.get("profile") == CODEX_PROFILE_NAME
        and isinstance(profiles, dict)
        and isinstance(profiles.get(CODEX_PROFILE_NAME), dict)
    )


def _apply_managed_headers(http_headers: dict[str, str], managed: dict[str, str] | None) -> None:
    """Merge admin ``managed`` headers into ``http_headers`` in place; admin wins case-insensitively."""
    for name, value in (managed or {}).items():
        for existing in [key for key in http_headers if key.casefold() == name.casefold()]:
            del http_headers[existing]
        http_headers[name] = value


def _provider_block(
    workspace: str,
    databricks_profile: str | None,
    use_pat: bool = False,
    provider: str | None = None,
    parent_schema: str | None = None,
    custom_oauth: CustomOAuthConfig | None = None,
    managed_http_headers: dict[str, str] | None = None,
    relayed: bool = False,
) -> dict:
    if custom_oauth:
        auth_argv = build_custom_auth_token_argv(workspace, custom_oauth)
    else:
        auth_argv = build_auth_token_argv(workspace, databricks_profile, use_pat=use_pat)
        if not use_pat:
            # Desktop helpers have no terminal for interactive sign-in.
            auth_argv.append("--browser-login")
    # A relayed launch points base_url at its loopback proxy's bound port.
    base_url = f"http://{LOOPBACK_HOST}/v1" if relayed else build_tool_base_url("codex", workspace)
    http_headers = {
        "User-Agent": ucode_user_agent(ug_version(), f"codex/{agent_version('codex')}"),
    }
    if provider:
        http_headers[MODEL_PROVIDER_SERVICE_HEADER] = provider
    elif parent_schema:
        http_headers[MODEL_SERVICE_PARENT_SCHEMA_HEADER] = parent_schema
    if smart_routing_v2.smart_routing_enabled(None, default=False, agent=AGENT_CODEX):
        http_headers[SMART_ROUTER_RECIPE_HEADER] = configured_router_name()
    request_tags = request_tags_header_value()
    if request_tags:
        http_headers[AI_GATEWAY_REQUEST_TAGS_HEADER] = request_tags
    _apply_managed_headers(http_headers, managed_http_headers)
    # Last, so an admin header can't select another workspace.
    _apply_managed_headers(http_headers, workspace_headers(workspace))
    block = {
        "name": "Databricks Unity Gateway",
        "base_url": base_url,
        "wire_api": "responses",
        "http_headers": http_headers,
    }
    if relayed:
        # Codex sends its own ChatGPT login; a provider `auth` command can't be combined with it.
        block["requires_openai_auth"] = True
        return block
    return {
        **block,
        # Run the `ug auth-token` executable directly (not via `sh -c`) so the
        # helper works on Windows, where there is no POSIX shell (issue #116).
        "auth": {
            "command": auth_argv[0],
            "args": auth_argv[1:],
            "timeout_ms": CUSTOM_OAUTH_TIMEOUT_MS if custom_oauth or not use_pat else 5000,
            "refresh_interval_ms": 900000,
        },
    }


def render_overlay(
    workspace: str,
    model: str | None = None,
    databricks_profile: str | None = None,
    use_pat: bool = False,
    provider: str | None = None,
    parent_schema: str | None = None,
    custom_oauth: CustomOAuthConfig | None = None,
    managed_http_headers: dict[str, str] | None = None,
    relayed: bool = False,
) -> dict:
    provider_name = CODEX_APP_RELAY_PROVIDER_NAME if relayed else CODEX_MODEL_PROVIDER_NAME
    overlay: dict = {"model_provider": provider_name}
    if model:
        overlay["model"] = model
    overlay["model_providers"] = {
        provider_name: _provider_block(
            workspace,
            databricks_profile,
            use_pat=use_pat,
            provider=provider,
            parent_schema=parent_schema,
            custom_oauth=custom_oauth,
            managed_http_headers=managed_http_headers,
            relayed=relayed,
        ),
    }
    return overlay


def render_legacy_overlay(
    workspace: str,
    model: str | None = None,
    databricks_profile: str | None = None,
    use_pat: bool = False,
    provider: str | None = None,
    parent_schema: str | None = None,
    custom_oauth: CustomOAuthConfig | None = None,
    managed_http_headers: dict[str, str] | None = None,
) -> dict:
    """Overlay for Codex CLI < 0.134.0, which only reads `~/.codex/config.toml`.

    The shared file uses `profile = "ucode"` to select `[profiles.ucode]`, which
    points at the shared `[model_providers.Databricks]` block.
    """
    profile_block: dict = {"model_provider": CODEX_MODEL_PROVIDER_NAME}
    if model:
        profile_block["model"] = model
    return {
        "profile": CODEX_PROFILE_NAME,
        "profiles": {CODEX_PROFILE_NAME: profile_block},
        "model_providers": {
            CODEX_MODEL_PROVIDER_NAME: _provider_block(
                workspace,
                databricks_profile,
                use_pat=use_pat,
                provider=provider,
                parent_schema=parent_schema,
                custom_oauth=custom_oauth,
                managed_http_headers=managed_http_headers,
            ),
        },
    }


def _legacy_config_path() -> Path:
    return CODEX_CONFIG_PATH.parent / "config.toml"


def _legacy_backup_path() -> Path:
    return CODEX_BACKUP_PATH.with_name("codex-legacy-config.backup.toml")


def _has_legacy_ucode_entries(doc: dict) -> bool:
    profiles = doc.get("profiles")
    providers = doc.get("model_providers")
    return (
        doc.get("profile") == CODEX_PROFILE_NAME
        or (isinstance(profiles, dict) and CODEX_PROFILE_NAME in profiles)
        or (isinstance(providers, dict) and LEGACY_CODEX_MODEL_PROVIDER_NAME in providers)
    )


def _strip_legacy_ucode_entries(path: Path) -> bool:
    """Surgically remove ucode's keys from a shared Codex config.

    Drops the top-level ``profile = "ucode"`` selector, ``[profiles.ucode]``,
    and ``[model_providers.ucode-databricks]`` while leaving everything else the
    user has in the file untouched. Returns True if anything was removed.

    Surgical removal beats restoring the backup: ``backup_existing_file`` only
    keeps the first-ever snapshot, so a whole-file restore would clobber edits
    made since ucode first ran.
    """
    if not path.exists():
        return False

    doc = read_toml_safe(path)
    changed = False

    if doc.get("profile") == CODEX_PROFILE_NAME:
        doc.pop("profile", None)
        changed = True

    profiles = doc.get("profiles")
    if isinstance(profiles, dict) and CODEX_PROFILE_NAME in profiles:
        profiles.pop(CODEX_PROFILE_NAME, None)
        if not profiles:
            doc.pop("profiles", None)
        changed = True

    providers = doc.get("model_providers")
    if isinstance(providers, dict) and LEGACY_CODEX_MODEL_PROVIDER_NAME in providers:
        providers.pop(LEGACY_CODEX_MODEL_PROVIDER_NAME, None)
        if not providers:
            doc.pop("model_providers", None)
        changed = True

    if changed:
        write_toml_file(path, doc)
    return changed


def _remove_legacy_ucode_profile() -> None:
    """Remove ucode's old shared-config entries when configuring modern Codex.

    Strips the legacy ``profile``/``[profiles.ucode]`` selector and the
    ``[model_providers.ucode-databricks]`` provider block that older ucode
    versions deep-merged into ``~/.codex/config.toml``.
    """
    path = _legacy_config_path()
    if path == CODEX_CONFIG_PATH or not path.exists():
        return

    if _has_legacy_ucode_entries(read_toml_safe(path)):
        backup_existing_file(path, _legacy_backup_path())
        _strip_legacy_ucode_entries(path)


def revert_legacy_shared_config() -> bool:
    """Undo legacy in-place edits to ``~/.codex/config.toml`` on revert.

    Codex CLI < 0.134.0 had ucode deep-merge ``profile = "ucode"``,
    ``[profiles.ucode]``, and ``[model_providers.ucode-databricks]`` into the
    user's real shared config, which routes every bare ``codex`` invocation
    through the workspace gateway. ``ucode revert`` only restored the
    per-profile file, leaving those edits in place. Surgically strip them here.

    Also remove the shared app catalog reference, ug's own model catalog, the per-launch
    model catalogs, and the desktop trace exporter installed by modern ucode. Returns True if
    anything was removed from config.
    """
    from ucode.agents.desktop import codex_routing

    try:
        routing_changed = codex_routing.remove_user_hook(removal=codex_routing.HookRemoval.REVERT)
    except (OSError, RuntimeError, ValueError) as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc, continued_with_fallback=True)
        print_warning_err(f"Could not remove the Codex Desktop routing hook: {exc}")
        routing_changed = False
    legacy_changed = _strip_legacy_ucode_entries(_legacy_config_path())
    app_catalog_changed = detach_app_model_catalog()
    # ug's own catalog is always removed on revert, even when the shared config now names a
    # different catalog or no reference at all.
    CODEX_MODEL_CATALOG_PATH.unlink(missing_ok=True)
    # Launch-scoped catalogs from _model_catalog_path; only the reverted ug profile names them.
    for path in CODEX_MODEL_CATALOG_PATH.parent.glob(f"{CODEX_MODEL_CATALOG_PATH.stem}-*.json"):
        if path != _desktop_relay_catalog_path():
            path.unlink(missing_ok=True)
    # The relay first: it takes an earlier ug's Codex service out without starting ug's login
    # service just to stop it again.
    desktop_changed = _sync_desktop_relay(
        {},
        None,
        None,
        parent_schema=None,
        catalog=None,
        model_service_relay=False,
    ) | _sync_desktop_tracing(None)
    from ucode.published_agent_config import revert_codex_windows_user_config

    windows_user_changed = revert_codex_windows_user_config()
    return (
        routing_changed
        or legacy_changed
        or app_catalog_changed
        or desktop_changed
        or windows_user_changed
    )


def configured_paths(state: dict) -> list[str]:
    """The Codex config files ug writes; the OS-managed file is added by the dispatcher.

    Includes the model catalog only when a managed static list drives it (same condition as
    :func:`write_tool_config`), so the summary names it exactly when it was written."""
    if machine_wide_only():
        return []
    paths = [str(CODEX_CONFIG_PATH)]
    static_models = state.get("codex_static_models")
    provider = get_provider_service(state, "codex")
    if (
        isinstance(static_models, list)
        and static_models
        and not provider
        and not skip_codex_catalog_build(
            static_models, provider, get_model_location(state, "codex")
        )
    ):
        paths.append(str(CODEX_MODEL_CATALOG_PATH))
    return paths


def write_tool_config(
    state: dict,
    model: str | None = None,
    provider: str | None = None,
    parent_schema: str | None = None,
    relayed: bool = False,
) -> dict:
    workspace = state["workspace"]
    # Leave model selection to Codex. The gateway still receives the configured
    # provider and authentication settings, while Codex uses its own default.
    # A managed default is the sole exception.
    managed_model = state.get("codex_default_model")
    chosen_model = managed_model if isinstance(managed_model, str) else None
    databricks_profile = state.get("profile")
    static_models = state.get("codex_static_models")
    static_models = static_models if isinstance(static_models, list) and static_models else None
    # A launch on a provider or UC location discovers its own catalog, which a managed one would
    # override, so only a plain static list is enforced machine-wide.
    managed_catalog_path = (
        _managed_catalog_path() if static_models and not provider and not parent_schema else None
    )
    # A managed launch drops its saved location, so read it here too, like configured_paths.
    skip_catalog_build = skip_codex_catalog_build(
        static_models, provider, parent_schema or get_model_location(state, "codex")
    )

    if machine_wide_only():
        if relayed:
            # The relay provider is written only to per-user settings; it skips the managed file.
            raise RuntimeError(
                "`ug configure --global` can't configure a Codex ChatGPT subscription relay: it "
                "runs only through per-user settings. Run `ug configure` without --global."
            )
        if _use_legacy_layout():
            raise RuntimeError(
                f"`ug configure --global` needs Codex {LEGACY_LAYOUT_CODEX_VERSION_TEXT} or "
                "newer: earlier versions read only per-user settings. Upgrade Codex and retry."
            )
        if static_models and not provider and managed_catalog_path is None:
            # Without a managed catalog the list reaches Codex only through a per-user reference.
            print_warning_err(
                "Skipped your workspace's Codex model list: `ug configure --global` writes only "
                "machine-wide settings, and Codex reads that list from per-user settings."
            )
            static_models = None

    if _use_legacy_layout():
        if relayed:
            raise RuntimeError(
                "A ChatGPT subscription relay needs Codex "
                f"{LEGACY_LAYOUT_CODEX_VERSION_TEXT} or newer. Upgrade Codex and retry."
            )
        if static_models and not provider:
            raise RuntimeError(
                "This Codex version cannot use the managed static model catalog. "
                "Upgrade Codex and verify `codex debug models --bundled` works, then retry."
            )
        # Codex < 0.134.0 only reads ~/.codex/config.toml. Write the shared
        # config with [profiles.ucode] + shared [model_providers.Databricks]
        # and skip the per-profile-file cleanup that would normally strip
        # ucode's entry from the shared file.
        backup_existing_file(LEGACY_CODEX_CONFIG_PATH, LEGACY_CODEX_BACKUP_PATH)
        overlay = render_legacy_overlay(
            workspace,
            chosen_model,
            databricks_profile,
            use_pat=bool(state.get("use_pat")),
            provider=provider,
            parent_schema=parent_schema,
            custom_oauth=state.get("custom_oauth"),
            managed_http_headers=state.get("codex_http_headers"),
        )
        doc = read_toml_safe(LEGACY_CODEX_CONFIG_PATH)
        prune_key_paths(doc, _PROVIDER_HTTP_HEADERS_KEY_PATHS)
        deep_merge_dict(doc, overlay)
        # deep_merge can't drop keys, so clear model preferences from an earlier run.
        profiles = doc.get("profiles")
        if (
            chosen_model is None
            and isinstance(profiles, dict)
            and isinstance(profiles.get(CODEX_PROFILE_NAME), dict)
        ):
            for key in ("model", "model_reasoning_effort"):
                profiles[CODEX_PROFILE_NAME].pop(key, None)
        _set_provider_header(doc, None)
        write_toml_file(LEGACY_CODEX_CONFIG_PATH, doc)
        state = mark_tool_managed(state, "codex", LEGACY_MANAGED_KEYS)
        save_state(state)
        return state

    if relayed and _explicit_configure and not is_dry_run():
        if agents.skip_agent_installs() and shutil.which(SPEC["binary"]) is None:
            # --skip-installs provisions before Codex exists: write the settings now and run the
            # relay sign-in on the first configure or launch with Codex installed.
            print_warning(
                "Skipped the ChatGPT relay sign-in: Codex is not installed. It runs on the "
                "first `ug configure` or `ug codex` after Codex is installed."
            )
        else:
            _ensure_chatgpt_login(SPEC["binary"])
    catalog_path = str(CODEX_MODEL_CATALOG_PATH) if static_models and not provider else None
    # Build and validate before modifying config so failure cannot leave a stale
    # catalog enabled or partially rewrite the user's configuration.
    try:
        if static_models and not provider and not skip_catalog_build:
            catalog = prepare_codex_catalog(
                SPEC["binary"],
                static_models,
                workspace=workspace,
                get_token=lambda: launch_token(state, workspace),
            )
        else:
            catalog = None
    except CodexNotInstalledError as exc:
        # Only the missing binary degrades, and only under --skip-installs, which provisions
        # before Codex exists: write the settings without the catalog like the published run.
        # Any other failure still blocks, so a broken build never silently drops the list.
        if not agents.skip_agent_installs():
            _detach_app_catalog_after_failure()
            raise
        print_warning(
            f"Codex's static model list isn't enforced: {exc} The settings files are still written."
        )
        catalog = None
        catalog_path = None
    except RuntimeError:
        _detach_app_catalog_after_failure()
        raise

    relay_compatible = relayed
    if _explicit_configure and not relayed and not provider and not parent_schema:
        # Prepare managed settings from the model list, independently of the user's login.
        models = (static_models or []) + ([chosen_model] if chosen_model else [])
        relay_compatible = bool(models and relay_model_services(state, models, configuring=False))

    system_catalog = catalog if managed_catalog_path is not None else None
    if catalog and not (provider or parent_schema or relay_compatible):
        from ucode.agents.desktop.codex_routing import ENABLED_STATE_KEY
        from ucode.managed_resolve import managed_smart_routing_enabled

        policy = state.get("codex_native_config_manifest")
        if managed_smart_routing_enabled(policy, "codex"):
            enable_desktop_collaboration(catalog)
        elif not machine_wide_only() and state.get(ENABLED_STATE_KEY) is True:
            catalog = copy.deepcopy(catalog)
            enable_desktop_collaboration(catalog)
    desktop_catalog = catalog
    desktop_model_service_relay = relayed and provider is None
    desktop_schema = (
        parent_schema
        if parent_schema and not parent_schema.startswith("system.") and not provider
        else None
    )
    if (
        _explicit_configure
        and desktop_schema
        and not machine_wide_only()
        and not is_dry_run()
        and (os.environ.get("CODEX_ACCESS_TOKEN") or _has_chatgpt_login(SPEC["binary"]))
    ):
        try:
            schema_catalog = _fetch_codex_model_catalog(
                workspace,
                _launch_token(state, workspace),
                source=CodexCatalogSource.PARENT_SCHEMA,
                identifier=desktop_schema,
            )
            models = catalog_slugs(schema_catalog)
            if use_model_service_relay(
                {**state, "codex_static_models": models, "codex_default_model": None},
                None,
                configuring=True,
                selected_only=False,
            ).relayed:
                validate_codex_catalog(SPEC["binary"], schema_catalog)
                desktop_model_service_relay = True
                desktop_catalog = schema_catalog
        except RuntimeError as exc:
            relay = background_service.listener(CODEX_RELAY_LISTENER)
            if relay is not None and relay.args.get("model_service"):
                raise RuntimeError(
                    f"Could not refresh the Codex Desktop model location: {exc}. "
                    "Existing settings were preserved; retry `ug configure`."
                ) from exc
            print_warning_err(
                f"Could not check the Codex Desktop model location for relay auth: {exc}"
            )

    if not machine_wide_only():
        _remove_legacy_ucode_profile()
    # Back up only a file that predates ucode's management of the tool. A
    # re-configure would otherwise snapshot ucode's own generated file, and
    # revert would restore that snapshot instead of deleting the file.
    # The backup goes under ~/.ucode, so `--global` keeps it: revert deletes an unbacked file.
    if not is_tool_managed(state, "codex"):
        backup_existing_file(CODEX_CONFIG_PATH, CODEX_BACKUP_PATH)
    overlay = render_overlay(
        workspace,
        chosen_model,
        databricks_profile,
        use_pat=bool(state.get("use_pat")),
        provider=provider,
        parent_schema=parent_schema,
        custom_oauth=state.get("custom_oauth"),
        managed_http_headers=state.get("codex_http_headers"),
        relayed=relayed,
    )

    def compose(base: dict, *, include_catalog: bool = True) -> dict:
        prune_key_paths(base, _PROVIDER_HTTP_HEADERS_KEY_PATHS)
        base.get("model_providers", {}).pop(CODEX_APP_RELAY_PROVIDER_NAME, None)
        deep_merge_dict(base, copy.deepcopy(overlay))
        # deep_merge can't drop keys, so clear model preferences from an earlier run.
        if chosen_model is None and not smart_routing_v2.smart_routing_enabled(
            None, default=False, agent=AGENT_CODEX
        ):
            for key in ("model", "model_reasoning_effort"):
                base.pop(key, None)
        if include_catalog:
            if skip_catalog_build:
                # Stop naming ug's own catalog; a reference to anything else is the user's.
                if _is_ucode_catalog_reference(base.get("model_catalog_json")):
                    base.pop("model_catalog_json", None)
            elif catalog_path:
                base["model_catalog_json"] = catalog_path
            else:
                base.pop("model_catalog_json", None)
        _set_provider_header(base, None)
        return base

    # `ug configure --global` writes only the machine-wide file below.
    if not machine_wide_only():
        if catalog is not None:
            if _explicit_configure and desktop_model_service_relay:
                # Desktop owns a separate catalog so later CLI discovery cannot replace its picker.
                if catalog_path:
                    _write_model_catalog(CODEX_MODEL_CATALOG_PATH, catalog)
            else:
                sync_app_model_catalog(catalog)
        elif not skip_catalog_build and not is_dry_run():
            detach_app_model_catalog()
            if CODEX_MODEL_CATALOG_PATH.exists():
                CODEX_MODEL_CATALOG_PATH.unlink()

        doc = read_toml_safe(CODEX_CONFIG_PATH)
        # This file is ug's own profile layer; a stale hooks.state snapshot here
        # would otherwise override Codex's saved hook approvals forever.
        strip_hook_trust_state(doc)
        compose(doc)
        sync_smart_routing_hooks(
            doc,
            state,
            enabled=False,
        )
        write_toml_file(CODEX_CONFIG_PATH, doc)

    system_config = codex_system_config_path()
    # Defer removing a legacy lock reference until the system config.toml actually names a catalog
    # (or we are dropping the static list). Updating system config.toml first keeps the legacy lock
    # usable if publication fails or is skipped headless. A skipped build never rewrites the system
    # file, so it keeps the lock reference too.
    keep_legacy_catalog = skip_catalog_build

    def compose_managed(base: dict) -> dict:
        if relayed:
            # Keep the ordinary gateway provider available to native Codex and other users.
            base.setdefault("model_providers", {}).setdefault(
                CODEX_MODEL_PROVIDER_NAME,
                _provider_block(
                    workspace,
                    databricks_profile,
                    use_pat=bool(state.get("use_pat")),
                    custom_oauth=state.get("custom_oauth"),
                    managed_http_headers=state.get("codex_http_headers"),
                ),
            )
        else:
            compose(base, include_catalog=False)
        if not keep_legacy_catalog and _named_managed_catalog(base):
            # An earlier ug named its catalog in this lock file, which outranks every user's own
            # settings; the overridable system config.toml names it now.
            base.pop("model_catalog_json")
        return base

    tracing = bool(state.get("codex_otel_tracing"))
    include_provider = not (relay_compatible or desktop_model_service_relay)
    requirements_passthrough: SettingsPassthrough | None = None
    managed_path = codex_managed_config_path()
    if (
        _explicit_configure
        and not managed_settings_skipped()
        and managed_path is not None
        and managed_path.name == CODEX_REQUIREMENTS_FILE
    ):
        from ucode.published_agent_config import codex_windows_requirements_passthrough

        requirements_passthrough = codex_windows_requirements_passthrough(state)

    with managed_write_session():
        if system_catalog is not None:
            # Publish the overridable system catalog before removing any legacy lock reference so a
            # failed or skipped system write never strands an existing legacy deployment.
            catalog_wrote = _reconcile_system_catalog(system_catalog)
            keep_legacy_catalog = not _system_config_names_catalog(system_config)
            managed_wrote = _reconcile_managed_config(
                state,
                compose_managed,
                relayed=relay_compatible or desktop_model_service_relay,
                legacy_catalog=system_catalog if keep_legacy_catalog else None,
                requirements_passthrough=requirements_passthrough,
            )
        else:
            managed_wrote = _reconcile_managed_config(
                state,
                compose_managed,
                relayed=relay_compatible or desktop_model_service_relay,
                requirements_passthrough=requirements_passthrough,
            )
            # A skipped build leaves the machine-wide catalog and every reference as-is.
            catalog_wrote = not skip_catalog_build and _reconcile_system_catalog(None)
        if _explicit_configure:
            from ucode.published_agent_config import reconcile_codex_native_config

            reconcile_codex_native_config(
                state,
                announce=not (managed_wrote or catalog_wrote),
                include_provider=include_provider,
            )
        elif not relayed and not managed_settings_skipped():
            _warn_stale_requirements_provider(overlay)
    if _explicit_configure or published_agent_config_used():
        from ucode.published_agent_config import reconcile_codex_windows_user_config

        reconcile_codex_windows_user_config(state)
    # Persisted so launch() wires the relay proxy and ChatGPT login; cleared on a non-relayed run.
    if relayed:
        state["codex_relayed"] = True
    else:
        state.pop("codex_relayed", None)
    state = mark_tool_managed(state, "codex", MANAGED_KEYS)
    save_state(state)
    # The desktop proxy reads authentication from the saved workspace.
    if machine_wide_only():
        # The Codex app settings in ~/.codex/config.toml are per-user.
        return state
    if _explicit_configure:  # like Claude Desktop, only `ug configure` changes the app
        _sync_desktop_relay(
            state,
            workspace,
            provider if relayed else None,
            parent_schema=parent_schema,
            catalog=desktop_catalog,
            model_service_relay=desktop_model_service_relay,
            skip_catalog_build=skip_catalog_build,
        )
        from ucode.agents.desktop import codex_routing

        try:
            codex_routing.configure()
        except (OSError, RuntimeError, ValueError) as exc:
            metrics.failure(metrics.COMMAND_OPERATION, exc, continued_with_fallback=True)
            print_warning_err(f"Could not configure Codex Desktop routing: {exc}")
    _sync_desktop_tracing(workspace if tracing else None)
    return state


def _is_gpt_family(model: str) -> bool:
    """Return True if this id is in the GPT family (versioned or OSS variants)."""
    tail = model.split("/")[-1]
    if tail.startswith("system.ai."):
        tail = tail[len("system.ai.") :]
    return tail.startswith("gpt-")


def _parse_managed_config(text: str) -> dict:
    try:
        return tomlkit.parse(text)
    except ParseError as exc:
        raise RuntimeError(f"invalid TOML: {exc}") from exc


def managed_user_agent() -> str | None:
    """The User-Agent value in Codex's OS-managed Databricks provider headers, if one is there."""
    path = codex_managed_config_path()
    try:
        text = read_managed_file(path) if path else None
        doc = _parse_managed_config(text) if text else {}
    except (RuntimeError, ValueError):  # ValueError: a file that isn't UTF-8
        return None
    headers = _managed_provider_headers(doc)
    key = _user_agent_key(headers)
    value = headers[key] if headers is not None and key is not None else None
    return value if isinstance(value, str) else None


def _managed_provider_headers(doc: dict) -> dict | None:
    """The Databricks provider's ``http_headers`` table in a Codex config document, if present."""
    providers = doc.get("model_providers")
    provider = (
        providers.get(doc.get("model_provider", CODEX_MODEL_PROVIDER_NAME))
        if isinstance(providers, dict)
        else None
    )
    headers = provider.get("http_headers") if isinstance(provider, dict) else None
    return headers if isinstance(headers, dict) else None


def _user_agent_key(headers: dict | None) -> str | None:
    """The ``User-Agent`` key in ``headers`` under any casing, else None."""
    return next((key for key in headers or {} if str(key).casefold() == "user-agent"), None)


def set_requirements_user_agent(provider: dict, locked: dict) -> None:
    """Give ``provider``, the Databricks entry for requirements.toml, ug's User-Agent without
    versions. Keep the one in ``locked``, the file on disk, when it differs only in versions and the
    rest of the entry is unchanged, so a file an earlier ug wrote with versions stays as it is.

    Codex blocks every open chat once that entry changes, and every ug or Codex upgrade changes
    those versions."""
    headers = provider.get("http_headers")
    if not isinstance(headers, dict):
        return
    key = _user_agent_key(headers)
    if key is None or not isinstance(headers[key], str):
        return
    headers[key] = unversioned_ug_user_agent(headers[key])
    providers = locked.get("model_providers")
    old_provider = providers.get(CODEX_MODEL_PROVIDER_NAME) if isinstance(providers, dict) else None
    old_headers = old_provider.get("http_headers") if isinstance(old_provider, dict) else None
    if not isinstance(old_headers, dict):
        return
    old_key = _user_agent_key(old_headers)
    old = old_headers[old_key] if old_key is not None else None
    if not (isinstance(old, str) and same_ug_user_agent(old, headers[key])):
        return
    if is_semantically_equal(
        {**provider, "http_headers": {**headers, key: str(old)}}, old_provider
    ):
        headers[key] = str(old)


def managed_config_is_current(state: dict) -> bool:
    path = codex_managed_config_path()
    if path is None:
        return True
    if state.get("codex_relayed"):
        required_scope = "relay-compatible"
    else:
        required_scope = "managed" if managed_writes_allowed() else None
    return managed_file_is_verified(state, "codex", path, required_scope=required_scope)


def managed_config_status(state: dict) -> tuple[Path | None, str, str]:
    path = codex_managed_config_path()
    status, backup = managed_file_status(state, "codex", path, parser=_parse_managed_config)
    return path, status, backup


def _managed_lock_will_reference_catalog() -> bool:
    """Whether ``managed_config.toml`` will name ug's machine-wide catalog after ``ug revert``."""
    snapshots = managed_file_snapshots("codex", _parse_managed_config)
    if snapshots.last_applied_by_ug is not None:
        return (
            snapshots.original_before_ug is not None
            and _named_managed_catalog(snapshots.original_before_ug) is not None
        )
    return _file_names_managed_catalog(codex_managed_config_path())


def revert_managed_config() -> str:
    catalog_path = _managed_catalog_path()
    catalog_reference = ("model_catalog_json", catalog_path) if catalog_path is not None else None
    lock_will_reference = _managed_lock_will_reference_catalog()
    revert_lock_first = not lock_will_reference and _file_names_managed_catalog(
        codex_managed_config_path()
    )
    from ucode.published_agent_config import CODEX_NATIVE_CONFIG_TOOL, CODEX_NATIVE_FILE_TOOLS

    # When the lock currently names the catalog and reverting drops that reference, revert the
    # lock first so native-config revert never deletes a catalog the lock still points at.
    # Otherwise revert native config first so a legacy lock restored below finds its original
    # catalog bytes already in place.
    tools = (
        ("codex", *CODEX_NATIVE_FILE_TOOLS)
        if revert_lock_first
        else (*CODEX_NATIVE_FILE_TOOLS, "codex")
    )
    result = "unchanged"
    for tool in tools:
        is_native_config = tool == CODEX_NATIVE_CONFIG_TOOL
        tool_result = revert_managed_file(
            tool,
            display="Codex",
            parser=_parse_managed_config,
            dumper=tomlkit.dumps,
            companion_reference=catalog_reference
            if tool in ("codex", CODEX_NATIVE_CONFIG_TOOL)
            else None,
            companion_referenced_elsewhere=lock_will_reference if is_native_config else False,
        )
        if tool_result == "unchanged":
            continue
        if result == "unchanged" or (
            tool_result == "ucode entries removed; external changes preserved"
        ):
            result = tool_result
    if result == "unchanged":
        _remove_managed_catalog()
    return result


CODEX_OTEL_LISTENER = "codex-otel"
CODEX_RELAY_LISTENER = "codex-relay"
_OTEL_TRACES_PATH = "/codex-otel/v1/traces"
_RELAY_BASE_PATH = "/codex-relay/v1"


def _selected_workspace_id(workspace: str) -> str | None:
    args = workspace_id_args(workspace)
    return args[1] if args else None


def _otel_listener(host: str, workspace_id: str | None) -> background_service.Listener:
    return background_service.Listener(
        CODEX_OTEL_LISTENER,
        "/codex-otel/",
        "ucode.agents.codex:otel_route",
        {"host": host, "workspace_id": workspace_id},
        strip_prefix=True,
        host=host,
        workspace_id=workspace_id,
        display="Codex app tracing",
    )


def _relay_listener(
    host: str, workspace_id: str | None, *, model_service: bool
) -> background_service.Listener:
    return background_service.Listener(
        CODEX_RELAY_LISTENER,
        "/codex-relay/",
        "ucode.agents.codex:relay_route",
        {"host": host, "workspace_id": workspace_id, "model_service": model_service},
        strip_prefix=True,
        host=host,
        workspace_id=workspace_id,
        display="Codex app relay",
    )


def _service_url(path: str) -> str | None:
    return background_service.url(path) if background_service.port() is not None else None


def _saved_service_state(host: str, workspace_id: str | None, *, export_pat: bool = True) -> dict:
    """The saved state a background service helper for ``host`` authenticates with."""
    state = load_full_state().get("workspaces", {}).get(workspace_key(host, workspace_id))
    if workspace_id:
        pin(host, workspace_id)
    if not state:
        raise RuntimeError(f"No saved configuration for {host}. Run `ug configure` first.")
    if export_pat:
        databricks.apply_pat_environment(state)
    return state


def _model_service_relay_routes(host: str) -> Callable[[str, str], bool]:
    return lambda model, token: (
        databricks.codex_model_service_relay_lookup(host, token, model, use_cache=True)
        is RelayLookup.RELAYED
    )


def _route_args(args: dict) -> tuple[str, str | None]:
    host, workspace_id = args.get("host"), args.get("workspace_id")
    if not isinstance(host, str) or not host:
        raise RuntimeError("the Codex app listener's settings are unreadable")
    return host, workspace_id if isinstance(workspace_id, str) and workspace_id else None


def otel_route(args: dict, port: int) -> object:
    """The background service's entry point for the Codex app's trace exporter."""
    from ucode import gateway_proxy

    host, workspace_id = _route_args(args)
    state = _saved_service_state(host, workspace_id, export_pat=False)
    server, _cache, _client = gateway_proxy.start_otel_proxy(
        host,
        background_service.listener_token(state, _otel_token_provider(state, host)),
        port=port,
        bind=False,
    )
    return server


def relay_route(args: dict, port: int) -> object:
    """The background service's entry point for the Codex app's ChatGPT or model service relay."""
    from ucode import gateway_proxy

    host, workspace_id = _route_args(args)
    state = _saved_service_state(host, workspace_id, export_pat=False)
    server, _cache, _client = gateway_proxy.start_relay_proxy(
        host,
        background_service.listener_token(state, _otel_token_provider(state, host)),
        port,
        agent=AGENT_CODEX,
        fallback_on_bind_error=False,
        routes_to_subscription_relay=(
            _model_service_relay_routes(host) if args.get("model_service") else None
        ),
        bind=False,
    )
    return server


def _legacy_service_flags(path: Path) -> dict[str, str]:
    """The ``--flag value`` pairs of the per-feature service earlier ug versions ran the Codex
    app's tracing and relay in."""
    text = path.read_text(encoding="utf-16" if current_os() == OS.WINDOWS else "utf-8")
    flags = {}
    for flag in ("host", "workspace-id", "port", "relay-port", "model-service-relay-port"):
        # The value is the next argument: a quoted unit word, the next <string>, or a bare word.
        match = re.search(rf'--{flag}"?(?:</string>\s*<string>|\s+"?)([^"<\s]+)', text)
        if not match:
            continue
        value = match[1]
        if current_os() in (OS.MACOS, OS.WINDOWS):
            value = unescape(value)
        else:
            value = value.replace("$$", "$").replace("%%", "%")
        flags[flag] = value
    return flags


def _migrate_legacy_service(*, removing: bool = False) -> None:
    """Move the Codex app's tracing and relay from the service earlier ug versions installed for
    them onto ug's background service, once; with ``removing``, only take ug's exporter out."""
    legacy = background_service.LEGACY_SERVICES[0]
    if not background_service.installed(legacy):
        return
    flags = _legacy_service_flags(background_service.service_path(legacy))
    host, workspace_id = flags.get("host"), flags.get("workspace-id")
    relay_port = flags.get("model-service-relay-port") or flags.get("relay-port")
    doc = _read_app_config()
    otel = doc.get("otel")
    traced = bool(
        host
        and "port" in flags
        and isinstance(otel, dict)
        and otel.get("trace_exporter")
        == _desktop_trace_exporter(f"http://{LOOPBACK_HOST}:{flags['port']}/v1/traces")
    )
    providers = doc.get("model_providers")
    block = providers.get(CODEX_APP_RELAY_PROVIDER_NAME) if isinstance(providers, dict) else None
    relayed = bool(
        host
        and relay_port
        and isinstance(block, dict)
        and block.get("base_url") == f"http://{LOOPBACK_HOST}:{relay_port}/v1"
    )
    if host and not removing:
        if relay_port:
            background_service.enable(
                _relay_listener(
                    host, workspace_id, model_service="model-service-relay-port" in flags
                )
            )
        if traced:
            background_service.enable(_otel_listener(host, workspace_id))
    if traced and isinstance(otel, dict):
        if removing:
            del otel["trace_exporter"]
            if not otel:
                del doc["otel"]
        else:
            otel["trace_exporter"] = _desktop_trace_exporter(
                background_service.url(_OTEL_TRACES_PATH)
            )
    if relayed and not removing and isinstance(block, dict):
        block["base_url"] = background_service.url(_RELAY_BASE_PATH)
    if traced or (relayed and not removing):
        write_toml_file(_legacy_config_path(), doc)
        if not removing:
            print_warning_err(
                "Restart the Codex app once: ug moved its tracing and relay to ug's background service."
            )
    background_service.remove(legacy)


def _desktop_trace_exporter(endpoint: str) -> dict:
    return _otel_proxy_overlay(endpoint)["otel"]["trace_exporter"]


def _sync_desktop_tracing(workspace: str | None) -> bool:
    """Point Codex desktop's trace exporter at ug's background service; None removes both.

    It goes in the Codex App settings, which a ``ug codex`` session's own ``-c`` exporter outranks.
    Returns whether that file changed; setup problems only warn.
    """
    if current_os() == OS.OTHER or is_dry_run():
        return False
    try:
        _migrate_legacy_service()
        doc = _read_app_config()
        otel = doc.setdefault("otel", {})
        if not isinstance(otel, dict):
            raise RuntimeError(f"otel in {_legacy_config_path()} is not a table")
        # Only an exporter at the background service's Codex path is ug's.
        endpoint = _service_url(_OTEL_TRACES_PATH)
        ours = endpoint is not None and otel.get("trace_exporter") == _desktop_trace_exporter(
            endpoint
        )
        relay = background_service.listener(CODEX_RELAY_LISTENER)
        if workspace is None:
            background_service.disable(CODEX_OTEL_LISTENER)
            if ours:
                del otel["trace_exporter"]
                if not otel:
                    del doc["otel"]
                write_toml_file(_legacy_config_path(), doc)
            return ours
        workspace_id = _selected_workspace_id(workspace)
        # The app's relay stays on the workspace `ug configure` set it up for; a launch elsewhere
        # must not move the service (and the app's MPS headers) to another workspace.
        if relay and (relay.args.get("host"), relay.args.get("workspace_id")) != (
            workspace,
            workspace_id,
        ):
            return False
        if relay and relay.args.get("model_service"):
            providers = doc.get("model_providers")
            block = (
                providers.get(CODEX_APP_RELAY_PROVIDER_NAME)
                if isinstance(providers, dict)
                else None
            )
            if not isinstance(block, dict) or block.get("base_url") != _service_url(
                _RELAY_BASE_PATH
            ):
                return False
            headers = block.get("http_headers", {})
            if not isinstance(headers, dict) or any(
                headers.get(key) != value for key, value in workspace_headers(workspace).items()
            ):
                return False
        # shortcut: a managed-file exporter still outranks this one, check it if admins set one.
        if "trace_exporter" in otel and not ours:
            print_warning_err(
                f"{_legacy_config_path()} already sets otel.trace_exporter; "
                "skipped desktop tracing."
            )
            return False
        # Before the exporter, so a service that can't start leaves Codex settings untouched.
        background_service.enable(_otel_listener(workspace, workspace_id))
        if ours:
            return False
        otel["trace_exporter"] = _desktop_trace_exporter(background_service.url(_OTEL_TRACES_PATH))
        write_toml_file(_legacy_config_path(), doc)
        print_warning_err("Restart the Codex app server once to start exporting desktop traces.")
        return True
    except (OSError, RuntimeError, ValueError) as exc:
        print_warning_err(f"Could not update Codex desktop tracing: {exc}")
        return False


_explicit_configure = False


def request_explicit_configure(requested: bool = True) -> None:
    """Mark this run as an explicit ``ug configure`` (``False`` clears it), the only run that sets
    up or removes the Codex app's ChatGPT relay; a launch's ``--provider`` never changes the app."""
    global _explicit_configure
    _explicit_configure = requested


def _desktop_relay_catalog_path() -> Path:
    return CODEX_MODEL_CATALOG_PATH.with_name("codex-model-catalog-desktop-relay.json")


def _sync_desktop_relay(
    state: dict,
    workspace: str | None,
    provider: str | None,
    *,
    parent_schema: str | None,
    catalog: dict | None,
    model_service_relay: bool,
    skip_catalog_build: bool = False,
) -> bool:
    """Point the Codex app at ug's background service as a ChatGPT relay for ``provider``; None removes.

    It goes in the Codex App settings (``ug codex`` sessions' own ``-c`` provider outranks it and
    keeps a per-session proxy). Its own provider name is ug's, like Claude Desktop's reserved
    profile, so a managed ``Databricks`` provider never merges into it.
    With ``skip_catalog_build`` a relay that stays keeps its catalog file and reference exactly
    as they are; tearing a relay down still removes them.
    Returns whether that file changed; setup problems only warn.
    """
    if current_os() == OS.OTHER or is_dry_run():
        return False
    try:
        _migrate_legacy_service(removing=workspace is None)
        doc = _read_app_config()
        providers = doc.get("model_providers")
        current = (
            providers.get(CODEX_APP_RELAY_PROVIDER_NAME) if isinstance(providers, dict) else None
        )
        catalog_path = _desktop_relay_catalog_path()
        previous_catalog = doc.get("model_catalog_json")
        if previous_catalog == str(catalog_path) and not skip_catalog_build:
            del doc["model_catalog_json"]
        if (
            workspace
            and (provider or model_service_relay)
            and doc.get("model_provider", CODEX_APP_RELAY_PROVIDER_NAME)
            != CODEX_APP_RELAY_PROVIDER_NAME
        ):
            print_warning_err(
                f"{_legacy_config_path()} already sets a model provider; skipped the Codex app "
                "ChatGPT relay."
            )
            # Codex validates even inactive providers. Retire ug's previous relay on reconfigure.
            match current:
                case {
                    "gateway_oauth": {
                        "credential_export": {"args": ["codex-desktop-relay-token", *_]}
                    }
                }:
                    provider = None
                    model_service_relay = False
                case _:
                    return False
        if workspace is None or (provider is None and not model_service_relay):
            # Config first, so a failed write leaves the app's relay still served.
            if isinstance(current, dict) and isinstance(providers, dict):
                del providers[CODEX_APP_RELAY_PROVIDER_NAME]
                if not providers:
                    del doc["model_providers"]
            selected = doc.get("model_provider") == CODEX_APP_RELAY_PROVIDER_NAME
            if selected:
                del doc["model_provider"]
            if doc.get("model_catalog_json") == str(catalog_path):
                del doc["model_catalog_json"]
            changed = selected or isinstance(current, dict) or previous_catalog == str(catalog_path)
            if changed:
                write_toml_file(_legacy_config_path(), doc)
            background_service.disable(CODEX_RELAY_LISTENER)
            (config_io.APP_DIR / "codex-desktop-relay.json").unlink(missing_ok=True)
            catalog_path.unlink(missing_ok=True)
            return changed
        block = _provider_block(
            workspace,
            state.get("profile"),
            use_pat=bool(state.get("use_pat")),
            custom_oauth=state.get("custom_oauth"),
            provider=provider,
            parent_schema=parent_schema,
            managed_http_headers=state.get("codex_http_headers"),
            relayed=bool(provider or model_service_relay),
        )
        if provider or model_service_relay:
            background_service.enable(
                _relay_listener(
                    workspace, _selected_workspace_id(workspace), model_service=not provider
                )
            )
            block["base_url"] = background_service.url(_RELAY_BASE_PATH)
        catalog_changed = False
        if (
            model_service_relay
            and catalog is not None
            and (
                previous_catalog in (None, str(catalog_path))
                or _is_ucode_catalog_reference(previous_catalog)
            )
        ):
            if read_json_safe(catalog_path) != catalog:
                _write_model_catalog(catalog_path, catalog)
                catalog_changed = True
            doc["model_catalog_json"] = str(catalog_path)
        changed = (
            doc.get("model_provider") != CODEX_APP_RELAY_PROVIDER_NAME
            or current != block
            or previous_catalog != doc.get("model_catalog_json")
        )
        if changed:
            doc["model_provider"] = CODEX_APP_RELAY_PROVIDER_NAME
            doc.setdefault("model_providers", {})[CODEX_APP_RELAY_PROVIDER_NAME] = block
            write_toml_file(_legacy_config_path(), doc)
        if (provider or model_service_relay) and (changed or catalog_changed):
            print_warning_err("Restart the Codex app and sign in with ChatGPT to use the relay.")
        (config_io.APP_DIR / "codex-desktop-relay.json").unlink(missing_ok=True)
        if not skip_catalog_build and doc.get("model_catalog_json") != str(catalog_path):
            catalog_path.unlink(missing_ok=True)
        return changed
    except (OSError, RuntimeError, ValueError) as exc:
        print_warning_err(f"Could not update the Codex app ChatGPT relay: {exc}")
        return False


def _managed_relayed_conflicts(path: Path) -> list[str]:
    """Return managed settings that would override a ChatGPT relay launch's ``-c`` provider."""
    text = read_managed_file(path)
    if text is None:
        return []
    try:
        doc = _parse_managed_config(text)
    except RuntimeError as exc:
        raise RuntimeError(
            f"Cannot safely inspect Codex managed settings at {path}: {exc}. Repair the file or "
            "contact your administrator."
        ) from exc
    conflicts = ["model_provider"] if "model_provider" in doc else []
    provider = (doc.get("model_providers") or {}).get(CODEX_APP_RELAY_PROVIDER_NAME) or {}
    if provider and path.name == CODEX_REQUIREMENTS_FILE:
        # requirements.toml replaces the whole provider entry, dropping the relay's `-c` keys.
        return [*conflicts, f"model_providers.{CODEX_APP_RELAY_PROVIDER_NAME}"]
    return conflicts + [
        f"model_providers.{CODEX_APP_RELAY_PROVIDER_NAME}.{key}"
        for key in ("base_url", "auth")
        if key in provider
    ]


def _prepare_managed_relay(path: Path, state: dict) -> tuple[Path, list[str]] | None:
    """Only explicit configure may relax ug-owned provider selection, retaining gateway auth."""
    from ucode import managed_files as _managed_files

    policies = {path.with_name(CODEX_REQUIREMENTS_FILE): "codex-native-requirements"}
    if current_os() in (OS.LINUX, OS.MACOS):
        policies[_managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH] = "codex-native-requirements"
    policies[path] = "codex"
    migrations = []
    for policy, tool in policies.items():
        if policy.is_symlink():
            raise RuntimeError(
                f"Refusing to use Codex managed settings through symlink {policy}. "
                "Replace it with a regular file or contact your administrator."
            )
        conflicts = _managed_relayed_conflicts(policy)
        if not conflicts:
            continue
        if (
            not _explicit_configure
            or managed_settings_skipped()
            or conflicts != ["model_provider"]
            or not withdraw_ug_managed_paths(
                tool,
                policy,
                [["model_provider"]],
                display="Codex",
                parser=_parse_managed_config,
                dumper=tomlkit.dumps,
                apply=False,
            )
        ):
            return policy, conflicts
        migrations.append((policy, tool))
    if migrations:
        if preserve_sessions():
            for policy, _tool in migrations:
                record_preserve_sessions_skip("codex", str(policy))
            return migrations[0][0], ["model_provider"]
        from ucode.published_agent_config import reconcile_codex_native_config

        # Install native defaults before removing the machine-wide selection lock.
        reconcile_codex_native_config(state, include_provider=False)
        for policy, tool in migrations:
            if _managed_relayed_conflicts(policy) and not withdraw_ug_managed_paths(
                tool,
                policy,
                [["model_provider"]],
                display="Codex",
                parser=_parse_managed_config,
                dumper=tomlkit.dumps,
                apply=True,
            ):
                return policy, ["model_provider"]
    return None


def _reconcile_managed_config(
    state: dict,
    compose: Callable[[dict], dict],
    relayed: bool = False,
    legacy_catalog: dict | None = None,
    requirements_passthrough: SettingsPassthrough | None = None,
    announce: bool = True,
) -> bool:
    """Reconcile Codex's highest-precedence config while preserving unrelated policy.

    Returns True when the managed file was created or updated.
    """
    path = codex_managed_config_path()
    is_requirements_file = path is not None and path.name == CODEX_REQUIREMENTS_FILE
    if is_requirements_file:
        compose = _as_requirements(compose)
    if managed_settings_skipped():
        # Opted out: trust whatever OS-managed file exists and leave it untouched.
        return False
    if path is None and machine_wide_only():
        raise RuntimeError(
            "`ug configure --global` can't configure Codex here: this platform has no "
            "machine-wide Codex settings. Run `ug configure` without --global."
        )
    if path is None:
        print_warning_err(
            "Machine-wide Codex settings aren't supported on this platform; skipped the managed "
            "config."
        )
        return False
    if path.is_symlink():
        raise RuntimeError(
            f"Refusing to use Codex managed settings through symlink {path}. Replace it with a "
            "regular file or contact your administrator."
        )
    snapshots = None
    previous_leaves: list = []
    if requirements_passthrough is not None:
        snapshots = managed_file_snapshots("codex", _parse_managed_config)
        previous_leaves = snapshots.settings_passthrough or []
        if not requirements_passthrough.leaves and not previous_leaves:
            requirements_passthrough = None
    if relayed:
        blocker = _prepare_managed_relay(path, state)
        if blocker:
            policy, conflicts = blocker
            raise RuntimeError(
                "Codex ChatGPT relay cannot start because enterprise managed settings define "
                f"{', '.join(conflicts)} at {policy}. Ask your administrator to remove those "
                "entries or use standard Databricks authentication. If ucode previously created "
                "them, run `ug configure --agents codex` first."
            )
        if not _explicit_configure:
            mark_managed_file_verified(state, "codex", path, scope="relay-compatible")
            return False
    current_text = read_managed_file(path)
    try:
        existing = _parse_managed_config(current_text) if current_text is not None else {}
    except RuntimeError as exc:
        raise RuntimeError(
            f"Cannot safely update Codex managed settings at {path}: {exc}. ucode did not modify "
            "the file. Repair it or contact your administrator."
        ) from exc
    managed_before = copy.deepcopy(existing)
    unlocked = (
        current_text is not None
        and "model_provider" not in existing
        and CODEX_MODEL_PROVIDER_NAME in existing.get("model_providers", {})
    )
    desired_doc = compose(existing)
    if relayed or (unlocked and not _explicit_configure):
        desired_doc.pop("model_provider", None)
    if requirements_passthrough is not None and snapshots is not None:
        desired_doc = apply_settings_passthrough(
            desired_doc,
            requirements_passthrough,
            previous_leaves=previous_leaves,
            snapshots=snapshots,
            is_shared_list=lambda key: key[:1] == ["hooks"],
            restore_baseline=False,
        )
    conflict_paths: list[list[str]] = [*MANAGED_KEYS]
    if requirements_passthrough is not None:
        conflict_paths.extend(requirements_passthrough.paths)
        conflict_paths.extend(
            leaf_path for leaf_path, _ in previous_leaves if isinstance(leaf_path, list)
        )
    conflicts = managed_file_conflicts(managed_before, desired_doc, conflict_paths)
    named = _named_managed_catalog(managed_before)
    desired_named = _named_managed_catalog(desired_doc)
    if named is not None and (
        desired_named is None
        or (
            legacy_catalog is not None
            and catalog_slugs(read_json_safe(named)) != catalog_slugs(legacy_catalog)
        )
    ):
        # A legacy ug named its catalog in this lock file, where it outranks every user's own
        # settings: clearing it (or refreshing a kept lock whose model list changed) must run even
        # headless so provider/UC discovery isn't blocked and users aren't stranded on stale models.
        conflicts.append("model_catalog_json")
    # A CLI launch may use workspace auth while the independently configured Desktop uses a seat.
    if not conflicts and (
        not managed_writes_allowed()
        or (
            not _explicit_configure
            and not machine_wide_only()
            and read_toml_safe(_legacy_config_path()).get("model_provider")
            == CODEX_APP_RELAY_PROVIDER_NAME
        )
    ):
        warn_managed_write_skipped(path, managed_before, desired_doc)
        mark_managed_file_verified(
            state, "codex", path, scope="relay-compatible" if relayed else "local-compatible"
        )
        return False
    owned_paths: list[list[str]] = [*MANAGED_KEYS, ["model_catalog_json"]]
    if requirements_passthrough is not None:
        owned_paths.extend(requirements_passthrough.paths)
    companion: tuple[Path, str | None] | None = None
    if desired_named is not None and legacy_catalog is not None:
        companion = (desired_named, json.dumps(legacy_catalog, indent=2) + "\n")
    elif (
        named is not None
        and desired_named is None
        and not _file_names_managed_catalog(codex_system_config_path())
    ):
        # Dropping a legacy lock without migrating it to system config.toml removes the shared
        # catalog as a companion so `ug revert` restores both in lockstep.
        companion = (named, None)
    if preserve_sessions():
        has_changes = managed_file_has_changes(current_text, managed_before, desired_doc) or (
            companion is not None and privileged_files_have_changes({companion[0]: companion[1]})
        )
        if has_changes:
            record_preserve_sessions_skip("codex", str(path))
            return False
    try:
        with managed_companion_file("codex", path, companion, display="Codex"):
            outcome = reconcile_managed_file(
                path,
                tomlkit.dumps(desired_doc),
                tool="codex",
                display="Codex",
                owned_paths=owned_paths,
                parser=_parse_managed_config,
                dumper=tomlkit.dumps,
                expected_current_text=current_text,
                quiet=not announce,
            )
    except ManagedFileWriteUnavailable:
        # `ug configure` must leave the machine-wide file correct, so it never degrades silently.
        if conflicts or explicit_managed_writes():
            raise
        print_warning_err(
            f"Codex OS-managed settings could not be updated at {path}; continuing with local "
            f"settings at {CODEX_CONFIG_PATH}."
        )
        mark_managed_file_verified(
            state, "codex", path, scope="relay-compatible" if relayed else "local-compatible"
        )
        return False
    if requirements_passthrough is not None:
        record_settings_passthrough("codex", requirements_passthrough.record())
    mark_managed_file_verified(
        state, "codex", path, scope="relay-compatible" if relayed else "managed"
    )
    return outcome in ("created", "written")


def _managed_catalog_path() -> Path | None:
    """ug's root-owned model catalog beside the machine-wide ``config.toml`` that names it; None
    where the platform has no machine-wide config.toml."""
    path = codex_system_config_path()
    return codex_model_catalog_path(path) if path is not None else None


def _named_managed_catalog(doc: dict) -> Path | None:
    """ug's machine-wide catalog, when ``doc`` points Codex at it."""
    ours = _managed_catalog_path()
    return ours if ours is not None and doc.get("model_catalog_json") == str(ours) else None


def _managed_toml_matches(path: Path | None, predicate: Callable[[dict], bool]) -> bool:
    """Whether ``path`` is a readable TOML file whose parsed document satisfies ``predicate``."""
    if path is None or path.is_symlink():
        return False
    try:
        text = read_managed_file(path)
        return text is not None and predicate(_parse_managed_config(text))
    except (RuntimeError, ValueError):
        return False


def _file_names_managed_catalog(path: Path | None) -> bool:
    """Whether ``path`` is a readable TOML file naming ug's machine-wide catalog."""
    return _managed_toml_matches(path, lambda doc: _named_managed_catalog(doc) is not None)


def _system_config_names_catalog(path: Path | None) -> bool:
    """Whether the system ``config.toml`` is readable and sets any ``model_catalog_json``."""
    return _managed_toml_matches(path, lambda doc: bool(doc.get("model_catalog_json")))


def _remove_managed_catalog() -> None:
    """Remove ug's machine-wide catalog unless a config file still names it; a failure only
    warns."""
    catalog_path = _managed_catalog_path()
    if catalog_path is None or is_dry_run():
        return
    for path in (codex_managed_config_path(), codex_system_config_path()):
        try:
            text = read_managed_file(path) if path is not None else None
            if text is not None and _named_managed_catalog(_parse_managed_config(text)):
                return
        except (RuntimeError, ValueError):
            return  # An unreadable or non-UTF-8 config file may still name it.
    try:
        reconcile_privileged_files({catalog_path: None}, display="Codex")
    except (OSError, CalledProcessError, ManagedFileWriteUnavailable) as exc:
        print_warning_err(f"Could not remove the Codex model catalog at {catalog_path}: {exc}")


def _reconcile_system_catalog(catalog: dict | None) -> bool:
    """Name or withdraw ug's machine-wide catalog in Codex's system ``config.toml``.

    The system file is Codex's overridable machine default: a developer's own
    ``~/.codex/config.toml`` or a ``-c model_catalog_json=...`` overrides the catalog, which the
    managed lock file that used to name it never allowed. Returns True when the file was created
    or updated.
    """
    path = codex_system_config_path()
    catalog_path = _managed_catalog_path()
    if managed_settings_skipped() or path is None or catalog_path is None:
        return False

    from ucode.os_compatibility import system_cross_os

    managed_path = codex_managed_config_path()
    windows_unelevated_requirements = (
        current_os() is OS.WINDOWS
        and managed_path is not None
        and managed_path.name == CODEX_REQUIREMENTS_FILE
        and not system_cross_os.is_admin()
        and not machine_wide_only()
    )

    def unusable(detail: str, exc: Exception | None = None) -> None:
        """Report an unusable admin file: raise only when an explicit run has a catalog to write."""
        message = (
            f"Cannot safely update Codex system settings at {path}: {detail}. ucode did not "
            "modify the file. Repair it or contact your administrator."
        )
        if (
            catalog is not None
            and (_explicit_configure or machine_wide_only())
            and not windows_unelevated_requirements
        ):
            raise RuntimeError(message) from exc
        print_warning_err(message)

    if path.is_symlink():
        unusable(f"it is a symlink ({path})")
        return False
    try:
        current_text = read_managed_file(path)
        existing = _parse_managed_config(current_text) if current_text is not None else {}
    except (RuntimeError, ValueError) as exc:
        # ValueError: a file that isn't UTF-8, like the unreadable and malformed cases.
        unusable(str(exc), exc)
        return False
    named = _named_managed_catalog(existing)
    if catalog is None and named is None:
        # Nothing to withdraw; also drop a catalog file left unreferenced by an earlier ug.
        _remove_managed_catalog()
        return False
    if catalog is not None and existing.get("model_catalog_json") not in (None, str(catalog_path)):
        # The administrator already picked this machine's default catalog; an overridable
        # default must not clobber it.
        print_warning_err(
            f"Kept the administrator's model_catalog_json in {path}; `ug codex` still applies "
            f"the workspace's list through {CODEX_CONFIG_PATH}."
        )
        return False
    desired = copy.deepcopy(existing)
    if catalog is None:
        desired.pop("model_catalog_json", None)
    else:
        desired["model_catalog_json"] = str(catalog_path)
    desired_text = tomlkit.dumps(desired)
    # A Codex upgrade changes model details, not the admin's list, and a launch-triggered
    # reconfigure must neither prompt for sudo nor fail: only a changed reference or a changed
    # model list forces the machine-wide write headless.
    material = desired_text != current_text or (
        catalog is not None
        and catalog_slugs(read_json_safe(catalog_path)) != catalog_slugs(catalog)
    )
    if not is_dry_run() and not managed_writes_allowed() and (not material or current_text is None):
        # A headless run can't create the file and doesn't need a metadata-only refresh; the
        # per-user reference still applies the list to `ug codex`.
        warn_managed_write_skipped(path, existing, desired)
        return False
    from ucode.published_agent_config import CODEX_NATIVE_CONFIG_TOOL

    desired_catalog = json.dumps(catalog, indent=2) + "\n" if catalog is not None else None
    lock_names_catalog = catalog is None and _file_names_managed_catalog(managed_path)
    if (
        catalog is None
        and not desired
        and not is_dry_run()
        and managed_writes_allowed()
        and not windows_unelevated_requirements
    ):
        snapshots = managed_file_snapshots(CODEX_NATIVE_CONFIG_TOOL, _parse_managed_config)
        if snapshots.original_before_ug is None and snapshots.last_applied_by_ug is not None:
            revert_managed_file(
                CODEX_NATIVE_CONFIG_TOOL,
                display="Codex",
                parser=_parse_managed_config,
                dumper=tomlkit.dumps,
                companion_reference=("model_catalog_json", catalog_path),
                companion_referenced_elsewhere=lock_names_catalog,
            )
            _remove_managed_catalog()
            return True
    companion = None if lock_names_catalog else (catalog_path, desired_catalog)
    try:
        # The companion writes the catalog before this reference and removes it after a
        # withdrawal, so Codex never sees a reference to a missing file.
        with managed_companion_file(CODEX_NATIVE_CONFIG_TOOL, path, companion, display="Codex"):
            outcome = reconcile_managed_file(
                path,
                desired_text,
                tool=CODEX_NATIVE_CONFIG_TOOL,
                display="Codex",
                owned_paths=[["model_catalog_json"]],
                parser=_parse_managed_config,
                dumper=tomlkit.dumps,
                expected_current_text=current_text,
                quiet=True,
            )
    except ManagedFileWriteUnavailable:
        # Explicit POSIX configure and `--global` must leave the machine default correct;
        # launches and compatible unelevated Windows reruns degrade to the per-user reference.
        if machine_wide_only() or (_explicit_configure and not windows_unelevated_requirements):
            raise
        print_warning_err(
            f"Codex's machine-wide model catalog could not be updated at {path}; `ug codex` still "
            f"applies the list through {CODEX_CONFIG_PATH}."
        )
        return False
    if catalog is None:
        _remove_managed_catalog()
    return outcome in ("created", "written")


def _as_requirements(compose: Callable[[dict], dict]) -> Callable[[dict], dict]:
    """Shape ug's managed config for ``requirements.toml``, which ignores ``model``."""

    def compose_requirements(base: dict) -> dict:
        locked = copy.deepcopy(base)
        doc = compose(base)
        doc.pop("model", None)
        provider = doc["model_providers"][CODEX_MODEL_PROVIDER_NAME]
        provider["env_http_headers"] = dict(_LAUNCH_ROUTING_HEADER_ENV_VARS)
        set_requirements_user_agent(provider, locked)
        return doc

    return compose_requirements


MANAGED_MCP_CONFIG_KEY = "mcp_servers"
_CODEX_MCP_AUTH_ENV_VARS = [
    "DATABRICKS_BEARER",
    "DATABRICKS_BEARER_COMMAND",
    "DATABRICKS_CONFIG_FILE",
]


def managed_mcp_uses_managed_file() -> bool:
    """Whether Codex's managed MCP servers belong in the OS-managed file rather than user scope.

    Codex reads ``/etc/codex/managed_config.toml`` natively and merges its ``[mcp_servers]`` table
    with the developer's own ``~/.codex/config.toml`` servers, so a managed entry never hides a
    personal one. It fits whenever the platform supports the sudo reconcile and the run is
    interactive; otherwise the caller falls back to the user-scope registration."""
    path = codex_managed_config_path()
    # requirements.toml's [mcp_servers] is an allowlist, not server definitions.
    return (
        path is not None
        and path.name != CODEX_REQUIREMENTS_FILE
        and managed_files_supported()
        and managed_writes_allowed()
    )


def managed_mcp_entry(argv: list[str]) -> dict:
    """A ``[mcp_servers.<name>]`` stdio entry from the ``ug mcp-proxy`` argv (same as user scope)."""
    return {
        "command": argv[0],
        "args": list(argv[1:]),
        "env_vars": list(_CODEX_MCP_AUTH_ENV_VARS),
    }


def managed_mcp_http_entry(url: str, client_id: str) -> dict:
    """A native HTTP MCP entry using Codex's published CIMD client."""
    return {"url": url, "oauth_resource": url, "oauth": {"client_id": client_id}}


def user_mcp_config_path() -> Path:
    """The file ``codex mcp add`` writes user-scope MCP servers to: ``$CODEX_HOME/config.toml`` when
    that env var is set (the ``codex`` CLI honors it), else the default ``~/.codex/config.toml``. A
    direct write must resolve the same path the CLI would, or it writes to a file Codex never reads."""
    codex_home = os.environ.get("CODEX_HOME")
    return Path(codex_home) / "config.toml" if codex_home else LEGACY_CODEX_CONFIG_PATH


def _read_user_config_for_rewrite(path: Path) -> tomlkit.TOMLDocument | None:
    """Read ``path`` for a full rewrite: an empty document when absent, the parsed document when
    present and valid, and ``None`` when present but unparseable — so a caller never overwrites a
    config it could not read."""
    if not path.exists():
        return tomlkit.document()
    try:
        return tomlkit.parse(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ParseError):
        return None


def write_user_mcp_servers(add: dict[str, dict], remove: set[str]) -> set[str]:
    """Apply ``add``/``remove`` to Codex's user-scope ``[mcp_servers]`` (``~/.codex/config.toml``,
    or under ``$CODEX_HOME``) in a single read-modify-write, instead of one ``codex mcp`` subprocess
    per server. Other tables and the developer's own servers are preserved. Returns the subset of
    ``remove`` names that were actually present (so callers can report only real removals).

    If the file exists but can't be parsed, defer entries to the per-server ``codex`` CLI."""
    from ucode.mcp import add_codex_mcp_server, remove_codex_mcp_server

    path = user_mcp_config_path()
    doc = _read_user_config_for_rewrite(path)
    if doc is None:
        if shutil.which("codex") is None:
            raise RuntimeError(f"Codex config at {path} is invalid. Fix it or install the CLI.")
        if any("url" in entry for entry in add.values()):
            raise RuntimeError(
                f"Cannot register native OAuth MCP server: Codex config is invalid TOML at {path}."
            )
        removed = {name for name in remove if remove_codex_mcp_server(name)}
        for name, entry in add.items():
            add_codex_mcp_server(name, [entry["command"], *entry.get("args", [])])
        return removed

    table = doc.get(MANAGED_MCP_CONFIG_KEY)
    if not isinstance(table, dict):
        table = tomlkit.table()
        doc[MANAGED_MCP_CONFIG_KEY] = table
    removed = {name for name in remove if name in table}
    for name in remove:
        if name in table:
            del table[name]
    for name, entry in add.items():
        table[name] = entry
    write_toml_file(path, doc)
    return removed


def reconcile_managed_mcp(state: dict, servers: dict[str, dict]) -> bool:
    """Overwrite ug's ``[mcp_servers]`` table in Codex's OS-managed file with ``servers``.

    ``servers`` is the freshly resolved managed set keyed by name; an empty map clears the table.
    The managed file is the source of truth, so this is a wipe-and-rewrite, not a diff. Every other
    managed key is preserved, including the model configuration ug wrote earlier this run. Returns
    True when the managed file is the delivery mechanism, False when it cannot be used (unsupported
    platform, or a run that may not write it), so the caller routes those servers to the user-scope
    registration instead."""
    path = codex_managed_config_path()
    if (
        path is None
        or path.name == CODEX_REQUIREMENTS_FILE
        or managed_settings_skipped()
        or not managed_writes_allowed()
    ):
        return False
    if path.is_symlink():
        raise RuntimeError(
            f"Refusing to use Codex managed settings through symlink {path}. Replace it with a "
            "regular file or contact your administrator."
        )
    current_text = read_managed_file(path)
    try:
        existing = (
            _parse_managed_config(current_text) if current_text is not None else tomlkit.document()
        )
    except RuntimeError as exc:
        raise RuntimeError(
            f"Cannot safely update Codex managed settings at {path}: {exc}. ucode did not modify "
            "the file. Repair it or contact your administrator."
        ) from exc
    user = read_toml_safe(user_mcp_config_path()).get(MANAGED_MCP_CONFIG_KEY)
    if machine_wide_only() and isinstance(user, dict):
        # `ug configure --global` can't remove the user's same-name entry of the other transport,
        # and Codex can't start with both, so leave that server out of the managed file instead.
        kept_out = sorted(_transport_conflicts(user, servers))
        if kept_out:
            print_warning_err(
                f"Skipped Codex managed MCP server(s) {', '.join(kept_out)}: "
                f"{user_mcp_config_path()} defines the same name with another transport, which "
                "`ug configure --global` doesn't change. Remove those entries, or run "
                "`ug configure` without --global."
            )
            servers = {name: entry for name, entry in servers.items() if name not in kept_out}
    # Nothing managed to clear: never create or rewrite the file just to remove an absent key.
    if not servers and MANAGED_MCP_CONFIG_KEY not in existing:
        return True
    before = copy.deepcopy(existing)
    if servers:
        table = tomlkit.table()
        for name, entry in servers.items():
            server = tomlkit.table()
            server.update(entry)
            table[name] = server
        existing[MANAGED_MCP_CONFIG_KEY] = table
    else:
        del existing[MANAGED_MCP_CONFIG_KEY]
    if (
        current_text is None or not is_semantically_equal(before, existing)
    ) and preserve_sessions():
        record_preserve_sessions_skip("codex", str(path))
        return False
    try:
        reconcile_managed_file(
            path,
            tomlkit.dumps(existing),
            tool="codex",
            display="Codex",
            owned_paths=[[MANAGED_MCP_CONFIG_KEY]],
            parser=_parse_managed_config,
            dumper=tomlkit.dumps,
            expected_current_text=current_text,
            quiet=False,
        )
    except ManagedFileWriteUnavailable:
        # Without --global the caller falls back to user scope; `--global` has no fallback, so a
        # denied write must fail the run rather than leave the servers silently undelivered.
        if machine_wide_only():
            raise
        return False
    # Codex merges this file over the user config key by key, so a same-name user entry of the other
    # transport (stdio `command` vs HTTP `url`) would get both and stop Codex from starting.
    if isinstance(user, dict):
        conflicts = _transport_conflicts(user, servers)
        if conflicts:
            write_user_mcp_servers({}, conflicts)
    # Preserve the scope the model reconcile recorded (e.g. relay-compatible); an MCP-only write only
    # refreshes the fingerprint, it does not change how the file relates to the model settings.
    mark_managed_file_verified(state, "codex", path, scope=managed_file_scope(state, "codex"))
    return True


def _transport_conflicts(user: dict, servers: dict[str, dict]) -> set[str]:
    """Names in ``servers`` whose user entry uses the other transport (stdio vs HTTP)."""
    return {
        name
        for name, entry in servers.items()
        if isinstance(user.get(name), dict) and ("command" in user[name]) != ("command" in entry)
    }


def _codex_mcp_machine_paths() -> list[Path]:
    """Machine-wide Codex files that can hold ``[mcp_servers]`` definitions, lowest precedence first."""
    paths: list[Path] = []
    for path in (codex_system_config_path(), codex_managed_config_path()):
        if path is not None and path.name != CODEX_REQUIREMENTS_FILE and path not in paths:
            paths.append(path)
    return paths


def _system_config_ug_mcp_names() -> set[str]:
    """Codex MCP server names recorded by the managed run in its marker file."""
    raw = published_agent_config_agent_state(published_agent_config_marker(), "codex").get(
        "mcp_servers"
    )
    if not isinstance(raw, list):
        return set()
    return {name for name in raw if isinstance(name, str)}


def read_managed_mcp_urls(workspace: str | None = None) -> dict[str, str]:
    """``{name: url}`` for ug's managed MCP servers in Codex's machine-wide files (empty if none).

    Read-only, for ``ug mcp list`` and first-launch reconciliation. Native HTTP entries carry a
    ``url`` field; proxy entries carry the gateway URL in their ``--url`` argument."""
    system_path = codex_system_config_path()
    ug_system_names = _system_config_ug_mcp_names()
    urls: dict[str, str] = {}
    seen: set[str] = set()
    for path in reversed(_codex_mcp_machine_paths()):
        if path == system_path and not ug_system_names:
            continue
        try:
            text = read_managed_file(path)
            doc = _parse_managed_config(text) if text else {}
        except RuntimeError:
            continue
        servers = doc.get(MANAGED_MCP_CONFIG_KEY)
        if not isinstance(servers, dict):
            continue
        for name, entry in servers.items():
            if name in seen:
                continue
            if path == system_path and name not in ug_system_names:
                continue
            # Record before the workspace filter so a managed_config entry for another workspace still shadows config.toml.
            seen.add(name)
            if workspace is not None and (
                not isinstance(entry, dict) or not mcp_entry_matches_workspace(entry, workspace)
            ):
                continue
            if isinstance(entry, dict) and isinstance(entry.get("url"), str):
                urls[name] = entry["url"]
                continue
            args = entry.get("args") if isinstance(entry, dict) else None
            if isinstance(args, list) and "--url" in args:
                index = args.index("--url")
                if index + 1 < len(args):
                    urls[name] = str(args[index + 1])
    return urls


def managed_mcp_entries_present() -> bool:
    """Check machine MCP entries strictly before clearing a known launch conflict."""
    system_path = codex_system_config_path()
    ug_system_names = _system_config_ug_mcp_names()
    present = False
    for path in _codex_mcp_machine_paths():
        if path == system_path and not ug_system_names:
            continue
        text = read_managed_file(path)
        doc = _parse_managed_config(text) if text else {}
        servers = doc.get(MANAGED_MCP_CONFIG_KEY)
        if servers is None:
            continue
        if not isinstance(servers, dict):
            raise RuntimeError(f"Invalid Codex managed MCP settings at {path}")
        if path == system_path:
            if any(name in ug_system_names for name in servers):
                present = True
        elif servers:
            present = True
    return present


# The gateway serves Databricks-hosted Claude through its unified Responses route, not Codex's own.
_CLAUDE_MODEL_PREFIX = "system.ai.claude-"

WEB_SEARCH_MCP_SERVICE = "system.ai.web_search"
WEB_SEARCH_MCP_NAME = WEB_SEARCH_MCP_SERVICE.replace(".", "-")  # same name `ug mcp add` registers
# Bedrock's runtime Responses API rejects Codex's built-in web_search tool and the stream dies before
# response.completed. Bedrock Mantle serves it, so only the runtime provider type is affected.
_BUILTIN_WEB_SEARCH_UNSUPPORTED_PROVIDER_TYPE = "amazon_bedrock"


def _web_search_mcp_configured(state: dict, url: str) -> bool:
    """Whether Codex already has the web_search MCP service under any name, in user or managed config."""
    user = read_toml_safe(user_mcp_config_path()).get(MANAGED_MCP_CONFIG_KEY)
    if isinstance(user, dict):
        for name, entry in user.items():
            args = entry.get("args") if isinstance(entry, dict) else None
            if name == WEB_SEARCH_MCP_NAME or (isinstance(args, list) and url in args):
                return True
            if isinstance(entry, dict) and entry.get("url") == url:
                return True
    managed = [*read_managed_mcp_urls().items()]
    for server in state.get("managed_mcp_servers") or []:
        if isinstance(server, dict) and "codex" in (server.get("clients") or []):
            managed.append((server.get("name"), server.get("url")))
    return any(name == WEB_SEARCH_MCP_NAME or managed_url == url for name, managed_url in managed)


def _bedrock_runtime_web_search_overlay(
    state: dict, workspace: str, token: str, provider: str
) -> dict:
    """Launch-scoped config that swaps Codex's built-in web_search for the web_search MCP service
    when ``provider`` is an Amazon Bedrock runtime Model Provider Service; empty otherwise.

    A failed provider lookup leaves the launch unchanged rather than blocking Codex."""
    service, reason = get_model_provider_service(provider, workspace, token)
    if service is None:
        print_warning_err(f"Could not check the provider type of {provider}: {reason}")
        return {}
    if service.get("provider_type") != _BUILTIN_WEB_SEARCH_UNSUPPORTED_PROVIDER_TYPE:
        return {}
    overlay: dict = {"web_search": "disabled"}
    url = build_mcp_service_url(workspace, WEB_SEARCH_MCP_SERVICE)
    if not _web_search_mcp_configured(state, url):
        argv = build_mcp_proxy_argv(
            url, workspace, state_cli_profile(state), use_pat=bool(state.get("use_pat"))
        )
        overlay[MANAGED_MCP_CONFIG_KEY] = {WEB_SEARCH_MCP_NAME: managed_mcp_entry(argv)}
    return overlay


def _requested_model(tool_args: list[str]) -> str | None:
    """The model named on the command line: ``--model``, then ``-c model=``."""
    if model := explicit_model_arg_value(tool_args):
        return model
    _, value = _codex_config_override(tool_args, "model", stop_at_separator=True)
    return value.strip().strip("\"'") if value else None


def _launch_model(tool_args: list[str], profile_doc: dict) -> str | None:
    """The model this launch starts on: the command line's, ug's profile's, a ``-p`` profile's,
    then Codex's own config's, where choosing a default in ``/model`` saves it."""
    if model := _requested_model(tool_args):
        return model
    config = user_mcp_config_path()
    paths = [config]
    if profile := _selected_profile(tool_args):
        paths.insert(0, config.with_name(f"{profile}.config.toml"))
    models = [profile_doc.get("model"), *(read_toml_safe(path).get("model") for path in paths)]
    return next((model for model in models if isinstance(model, str) and model), None)


def _selected_profile(tool_args: list[str]) -> str | None:
    """The config profile Codex's own ``-p``/``--profile`` selects."""
    profile = None
    args = iter(tool_args)
    for arg in args:
        if arg == "--":
            break
        if arg in ("-p", "--profile"):
            profile = next(args, None)
        elif arg.startswith("--profile="):
            profile = arg.partition("=")[2]
        elif arg.startswith("-p") and not arg.startswith("--"):
            profile = arg[2:].removeprefix("=")
    return profile or None


def _claude_catalog(profile_doc: dict, workspace: str, token: str, model: str) -> dict:
    """A Codex model list holding only Claude models, so ``/model`` can't leave the route.

    A managed static list keeps its own Claude entries; ``model`` is added if it isn't there.
    Otherwise the workspace's listing supplies the models, and says whether ``model`` advertises
    the API this route needs."""
    static_list = profile_doc.get("model_catalog_json")
    models: list[dict] = []
    names = [model]
    if isinstance(static_list, str):
        models = read_json_safe(Path(static_list)).get("models") or []
        models = [m for m in models if str(m.get("slug")).startswith(_CLAUDE_MODEL_PREFIX)]
    else:
        entries, _ = databricks.list_model_service_entries(workspace, token)
        names += [e.id for e in entries if e.id.startswith(_CLAUDE_MODEL_PREFIX)]
        api_types = next((e.api_types for e in entries if e.id == model), ())
        # Advisory: the gateway serves some models on routes they don't list, so don't block.
        if api_types and API_MLFLOW_RESPONSES not in api_types:
            print_warning_err(
                f"This workspace doesn't list {model} for the API Codex needs, so its requests "
                "may fail. If they do, choose another Claude model."
            )
    if not any(m.get("slug") == model for m in models):
        models = [*prepare_codex_catalog(SPEC["binary"], names)["models"], *models]
    # The gateway returns Claude's `apply_patch` calls as plain function calls, which Codex aborts.
    # Without the tool, Claude edits files through the shell.
    return {"models": [{**m, "apply_patch_tool_type": None} for m in models]}


def _use_claude_route(
    profile_doc: dict, workspace: str, token: str, tool_args: list[str], model: str
) -> None:
    """Point this launch at the gateway route that serves Claude. Nothing is saved.

    The route covers the whole session and doesn't resolve Codex's GPT names, so the session's
    model list holds only Claude models."""
    if _requirements_locks_provider():
        message = (
            f"{model} can't be used in Codex on this machine: its managed Codex settings fix the "
            "gateway route. Choose another model with `--model`."
        )
        if _requested_model(tool_args):
            raise RuntimeError(message)
        # A saved default mustn't block every launch; `/model` can still change it.
        print_warning_err(message)
        return
    provider_block = profile_doc["model_providers"][profile_doc["model_provider"]]
    provider_block["base_url"] = build_tool_base_url("codex-claude", workspace)
    profile_doc["web_search"] = "disabled"  # The gateway's Claude translation rejects this tool.
    print_important(
        "Codex's built-in web search is off for this session: it isn't available with Claude models.",
        stderr=True,
    )
    other_models = "Only Claude models work in this session, whatever `/model` lists."
    if _catalog_supplied_below_launch(tool_args):
        print_warning_err(f"Codex uses your own model catalog. {other_models}")
        return
    try:
        catalog = _claude_catalog(profile_doc, workspace, token, model)
        path = _model_catalog_path(workspace, "claude")
        _write_model_catalog(path, catalog)
    except RuntimeError as exc:
        # Without ug's static list, Codex treats Claude as an unknown model, which offers no
        # `apply_patch`.
        profile_doc.pop("model_catalog_json", None)
        print_warning_err(f"Could not build Codex's Claude model list: {exc} {other_models}")
        return
    profile_doc["model_catalog_json"] = str(path)


def default_model(state: dict) -> str | None:
    """Return a managed Codex model, or leave selection to Codex."""
    if isinstance(state.get("codex_default_model"), str):
        return state["codex_default_model"]
    if smart_routing_v2.smart_routing_enabled(None, default=False, agent=AGENT_CODEX):
        return settings_default_model(state)
    return None


def settings_default_model(state: dict) -> str | None:
    """The default model set in Codex's settings: the workspace's published default, else
    the ``model`` key across Codex's config precedence."""
    model = state.get("codex_default_model")
    if isinstance(model, str) and model.strip():
        return model
    return first_config_value(codex_managed_config_path(), CODEX_CONFIG_PATH, "model")


def clear_model_preferences(state: dict) -> bool:
    """Remove ucode profile model preferences so Codex selects its default."""
    if smart_routing_v2.smart_routing_enabled(None, default=False, agent=AGENT_CODEX):
        return False
    if isinstance(state.get("codex_default_model"), str):
        return False
    doc = read_toml_safe(CODEX_CONFIG_PATH)
    changed = False
    for key in ("model", "model_reasoning_effort"):
        if key in doc:
            doc.pop(key)
            changed = True
    if changed:
        # Never snapshot ucode's own generated file here; revert would restore
        # the snapshot instead of deleting the file.
        if not is_tool_managed(state, "codex"):
            backup_existing_file(CODEX_CONFIG_PATH, CODEX_BACKUP_PATH)
        write_toml_file(CODEX_CONFIG_PATH, doc)
    return changed


def _set_provider_header(config: dict, provider: str | None) -> None:
    _set_routing_header(config, MODEL_PROVIDER_SERVICE_HEADER, provider)


def _set_parent_schema_header(config: dict, parent_schema: str | None) -> None:
    _set_routing_header(config, MODEL_SERVICE_PARENT_SCHEMA_HEADER, parent_schema)


def _export_launch_routing_headers(config: dict) -> None:
    """Mirror the routing headers this launch passes with ``-c`` into the variables that Windows
    ``requirements.toml`` reads through ``env_http_headers``."""
    headers = _managed_provider_headers(config) or {}
    for header, name in _LAUNCH_ROUTING_HEADER_ENV_VARS.items():
        value = headers.get(header)
        if isinstance(value, str) and value:
            os.environ[name] = value
        else:
            os.environ.pop(name, None)


def _render_launch_overlay(*args, **kwargs) -> dict:
    overlay = render_overlay(*args, **kwargs)
    _export_launch_routing_headers(overlay)
    _add_launch_headers(overlay)
    return overlay


_warned_published_agent_config_headers = False


def _requirements_locks_provider() -> bool:
    """True when Codex's ``requirements.toml`` locks ``model_provider`` or Databricks."""
    candidates: list[Path] = []
    if current_os() in (OS.LINUX, OS.MACOS):
        from ucode import managed_files as _managed_files

        candidates.append(_managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH)
    elif (managed_path := codex_managed_config_path()) is not None and (
        managed_path.name == CODEX_REQUIREMENTS_FILE
    ):
        candidates.append(managed_path)
    for req_path in candidates:
        text = read_managed_file(req_path)
        if text is None:
            continue
        try:
            doc = _parse_managed_config(text)
        except RuntimeError:
            continue
        providers = doc.get("model_providers")
        if "model_provider" in doc or (
            isinstance(providers, dict) and CODEX_MODEL_PROVIDER_NAME in providers
        ):
            return True
    return False


def launch_request_tags_supported() -> bool:
    """Whether a launch can supply request tags without overriding managed policy."""

    def has_request_tags(doc: dict) -> bool:
        headers = _managed_provider_headers(doc) or {}
        return any(key.casefold() == AI_GATEWAY_REQUEST_TAGS_HEADER.casefold() for key in headers)

    return not (
        published_agent_config_used()
        or _requirements_locks_provider()
        or has_request_tags(read_toml_safe(CODEX_CONFIG_PATH))
        or _managed_toml_matches(codex_managed_config_path(), has_request_tags)
    )


def _warn_stale_requirements_provider(overlay: dict) -> None:
    """Warn when a Linux/macOS ``requirements.toml`` locks Databricks to a different gateway/auth."""
    if current_os() not in (OS.LINUX, OS.MACOS):
        return
    from ucode import managed_files as _managed_files

    req_path = _managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH
    text = read_managed_file(req_path)
    if text is None:
        return
    try:
        doc = _parse_managed_config(text)
    except RuntimeError:
        return
    providers = doc.get("model_providers")
    locked = providers.get(CODEX_MODEL_PROVIDER_NAME) if isinstance(providers, dict) else None
    desired = (overlay.get("model_providers") or {}).get(CODEX_MODEL_PROVIDER_NAME)
    if not isinstance(locked, dict) or not isinstance(desired, dict):
        return
    if locked.get("base_url") != desired.get("base_url") or locked.get("auth") != desired.get(
        "auth"
    ):
        print_warning_err(
            f"Codex requirements at {req_path} lock {CODEX_MODEL_PROVIDER_NAME} to a different "
            "gateway or authentication setup; run `ug configure --agents codex` to update it."
        )


def _add_launch_headers(config: dict) -> None:
    """Add this launch's ``ug --header`` / ``UG_HEADERS`` to the provider's ``-c`` headers.

    A header ug or the admin already sends keeps its value. The headers reach only this launch's
    ``-c`` flags, never a config file. When ``requirements.toml`` locks the provider (from a
    managed run or ordinary configure with native Codex settings), Codex ignores ``-c`` headers;
    the launch says so instead."""
    global _warned_published_agent_config_headers
    headers = ug_headers()
    if headers and (published_agent_config_used() or _requirements_locks_provider()):
        if not _warned_published_agent_config_headers:
            _warned_published_agent_config_headers = True
            print_warning_err(published_agent_config_headers_warning("Codex"))
        return
    present = {name.casefold() for name in _managed_provider_headers(config) or {}}
    for name, value in headers.items():
        if name.casefold() not in present:
            _set_routing_header(config, name, value)


def _set_routing_header(config: dict, header: str, value: str | None) -> None:
    model_providers = config.get("model_providers")
    if not isinstance(model_providers, dict):
        return
    provider_block = model_providers.get(config.get("model_provider", CODEX_MODEL_PROVIDER_NAME))
    if not isinstance(provider_block, dict):
        return
    headers = provider_block.get("http_headers")
    if not isinstance(headers, dict):
        provider_block["http_headers"] = {}
        headers = provider_block["http_headers"]
    if value:
        headers[header] = value
    else:
        headers.pop(header, None)


_CATALOG_SCOPE_DIGEST_LENGTH = 16


def _model_catalog_path(workspace: str, scope: str) -> Path:
    key = f"{workspace.rstrip('/')}\0{scope}".encode()
    digest = hashlib.sha256(key).hexdigest()[:_CATALOG_SCOPE_DIGEST_LENGTH]
    base = CODEX_MODEL_CATALOG_PATH
    return base.with_name(f"{base.stem}-{digest}{base.suffix}")


def _is_scoped_model_catalog_path(path: Path) -> bool:
    base = CODEX_MODEL_CATALOG_PATH.resolve()
    return path.parent == base.parent and bool(
        re.fullmatch(
            rf"{re.escape(base.stem)}-[0-9a-f]{{{_CATALOG_SCOPE_DIGEST_LENGTH}}}{re.escape(base.suffix)}",
            path.name,
        )
    )


def _write_model_catalog(path: Path, catalog: dict) -> None:
    if is_dry_run():
        write_json_file(path, catalog)
        return
    temp_path = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, raw_temp_path = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
        )
        os.close(fd)
        temp_path = Path(raw_temp_path)
        write_json_file(temp_path, catalog)
        os.replace(temp_path, path)
    except OSError as exc:
        raise RuntimeError(f"Could not write Codex model catalog at {path}.") from exc
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _is_ucode_catalog_reference(value: object) -> bool:
    return isinstance(value, str) and Path(value).expanduser() == CODEX_MODEL_CATALOG_PATH


def _is_desktop_relay_catalog_reference(value: object) -> bool:
    """Whether ``model_catalog_json`` names the Desktop relay's catalog, which ug writes into
    the developer's own ``config.toml`` for the app's relay launches."""
    return (
        isinstance(value, str)
        and bool(value)
        and Path(value).expanduser() == _desktop_relay_catalog_path()
    )


def _is_ug_owned_catalog_reference(value: object) -> bool:
    """Whether ``model_catalog_json`` names a catalog ug itself wrote: the per-user static list
    or the Desktop relay's catalog, both in the developer's own ``config.toml``."""
    return _is_ucode_catalog_reference(value) or _is_desktop_relay_catalog_reference(value)


def accepts_config_catalog(
    managed: dict | None, provider: str | None, parent_schema: str | None
) -> bool:
    return managed is None and not (provider or parent_schema)


def _codex_config_override(
    tool_args: list[str], key: str, *, stop_at_separator: bool
) -> tuple[bool, str | None]:
    args = iter(tool_args)
    found = False
    value = None
    for arg in args:
        if arg == "--" and stop_at_separator:
            break
        if arg in ("-c", "--config"):
            entry = next(args, "")
        elif arg.startswith("--config="):
            entry = arg[len("--config=") :]
        elif arg.startswith("-c"):
            entry = arg[2:].removeprefix("=")
        else:
            continue
        override_key, separator, override_value = entry.partition("=")
        if separator and override_key.strip() == key:
            found = True
            value = override_value
    return found, value


def _has_codex_project_model_override(config: Path) -> bool:
    try:
        for directory in (Path.cwd(), *Path.cwd().parents):
            project = directory / ".codex" / "config.toml"
            if project.resolve() != config.resolve():
                project_doc = read_toml_safe(project)
                if "model_catalog_json" in project_doc or "model_provider" in project_doc:
                    return True
    except (OSError, ValueError, RuntimeError):
        return True
    return False


def _external_catalog_is_ug_owned(path: Path) -> bool:
    try:
        machine = _managed_catalog_path()
        return (
            _is_ug_owned_catalog_reference(str(path))
            or path == CODEX_MODEL_CATALOG_PATH.resolve()
            or path == _desktop_relay_catalog_path().resolve()
            or _is_scoped_model_catalog_path(path)
            or (machine is not None and path == machine.resolve())
            or (
                path.name == routing.session_catalog_path("env.json").name
                and path.parent.name.startswith(SESSION_DIRECTORY_PREFIX)
            )
        )
    except (OSError, ValueError, RuntimeError):
        return True


def _external_catalog_models(path: Path) -> list[str] | None:
    catalog = read_json_safe(path)
    rows = catalog.get("models")
    if (
        not isinstance(rows, list)
        or not rows
        or not all(
            isinstance(row, dict) and isinstance(row.get("slug"), str) and row["slug"].strip()
            for row in rows
        )
    ):
        return None
    models = list(
        dict.fromkeys(
            row["slug"].strip()
            for row in rows
            if row.get("visibility", ModelVisibility.LIST) == ModelVisibility.LIST
        )
    )
    return models or None


def configured_external_catalog(tool_args: list[str]) -> CodexConfigCatalog | None:
    args_before_separator = tool_args
    if "--" in tool_args:
        args_before_separator = tool_args[: tool_args.index("--")]
    if any(
        arg in ("-p", "--profile", "-C", "--cd")
        or arg.startswith(("--profile=", "--cd=", "-p", "-C"))
        for arg in args_before_separator
    ):
        return None
    if _codex_config_override(tool_args, "model_catalog_json", stop_at_separator=True)[0]:
        return None
    _, cli_provider_value = _codex_config_override(
        tool_args, "model_provider", stop_at_separator=True
    )
    cli_provider = None
    if cli_provider_value is not None:
        try:
            cli_provider = tomllib.loads(f"value = {cli_provider_value}")["value"]
        except tomllib.TOMLDecodeError:
            cli_provider = cli_provider_value.strip()

    config = user_mcp_config_path()
    if _has_codex_project_model_override(config):
        return None
    managed = codex_managed_config_path()
    managed_doc = read_toml_safe(managed) if managed else {}
    if "model_catalog_json" in managed_doc:
        return None
    profile_doc = read_toml_safe(CODEX_CONFIG_PATH)
    if "model_catalog_json" in profile_doc:
        return None
    doc = read_toml_safe(config)
    provider = (
        managed_doc.get("model_provider")
        or cli_provider
        or profile_doc.get("model_provider")
        or doc.get("model_provider")
    )
    if provider and provider not in (
        CODEX_MODEL_PROVIDER_NAME,
        LEGACY_CODEX_MODEL_PROVIDER_NAME,
    ):
        return None
    value = doc.get("model_catalog_json")
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        path = Path(value).expanduser()
        path = (path if path.is_absolute() else config.parent / path).resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    if _external_catalog_is_ug_owned(path):
        return None
    models = _external_catalog_models(path)
    return CodexConfigCatalog(path, models) if models else None


def _catalog_supplied_below_launch(tool_args: list[str]) -> bool:
    """Whether an explicit caller/user override or ug's matching machine-wide catalog already
    supplies Codex's model catalog so ug's per-launch ``-c`` can step aside."""
    if _codex_config_override(tool_args, "model_catalog_json", stop_at_separator=False)[0]:
        return True
    user_value = read_toml_safe(user_mcp_config_path()).get("model_catalog_json")
    if user_value and not _is_ug_owned_catalog_reference(user_value):
        return True
    if _is_desktop_relay_catalog_reference(user_value):
        # The relay catalog would outrank the system config.toml, so dropping the `-c` would run
        # the CLI on the Desktop relay's list; keep the `-c` and the static list wins.
        return False
    system = codex_system_config_path()
    value = read_toml_safe(system).get("model_catalog_json") if system is not None else None
    if value:
        machine = _managed_catalog_path()
        if machine is None or value != str(machine):
            return False  # A foreign admin default ranks below ug's `-c`; keep the workspace list.
        # ug's own machine catalog: step aside only while it matches the profile's list.
        return catalog_slugs(read_json_safe(machine)) == catalog_slugs(
            read_json_safe(CODEX_MODEL_CATALOG_PATH)
        )
    return False


def _read_app_config() -> tomlkit.TOMLDocument:
    path = _legacy_config_path()
    try:
        return tomlkit.parse(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return tomlkit.document()
    except (OSError, UnicodeError, ParseError) as exc:
        raise RuntimeError(f"Cannot update Codex App settings at {path}: {exc}") from exc


def detach_app_model_catalog() -> bool:
    """Remove only a shared catalog reference owned by ucode.

    ``ug configure --global`` keeps it: the app settings are per-user, and the user's next launch
    validates the catalog again."""
    if is_dry_run() or machine_wide_only():
        return False
    doc = _read_app_config()
    if not _is_ucode_catalog_reference(doc.get("model_catalog_json")):
        return False
    doc.pop("model_catalog_json", None)
    write_toml_file(_legacy_config_path(), doc)
    _print_app_catalog_restart_notice()
    return True


def _detach_app_catalog_after_failure() -> None:
    """Keep the original catalog error when shared settings cannot be edited."""
    try:
        detach_app_model_catalog()
    except RuntimeError as exc:
        print_warning_err(str(exc))


def _print_app_catalog_restart_notice() -> None:
    # A desktop reconnect can reuse a daemon whose model manager still holds
    # the startup catalog. Never restart it here: it may be running tasks.
    print_warning_err(
        "Codex App model catalog changed. Existing app servers keep their startup "
        "model list. After active tasks finish, restart the app server on the connected "
        "host, then reconnect. For a Codex standalone daemon, run "
        "`codex app-server daemon restart`; otherwise restart the process or application "
        "that owns the app server. Reconnecting alone does not reload the catalog."
    )


def sync_app_model_catalog(catalog: dict) -> None:
    """Publish a validated catalog without overwriting unreadable app settings."""
    if is_dry_run():
        return
    doc = _read_app_config()
    catalog_changed = read_json_safe(CODEX_MODEL_CATALOG_PATH) != catalog
    _write_model_catalog(CODEX_MODEL_CATALOG_PATH, catalog)

    existing = doc.get("model_catalog_json")
    if not _explicit_configure and doc.get("model_provider") == CODEX_APP_RELAY_PROVIDER_NAME:
        return
    if existing == str(_desktop_relay_catalog_path()):
        if not _explicit_configure:
            return
    elif existing is not None and not _is_ucode_catalog_reference(existing):
        print_warning_err(
            f"Codex App already uses the custom model catalog {existing}; leaving it unchanged."
        )
        return

    catalog_path = str(CODEX_MODEL_CATALOG_PATH)
    provider = doc.get("model_provider")
    if provider not in (
        None,
        CODEX_MODEL_PROVIDER_NAME,
        LEGACY_CODEX_MODEL_PROVIDER_NAME,
        CODEX_APP_RELAY_PROVIDER_NAME,
    ):
        print_warning_err(
            f"Codex App uses the custom provider {provider}; leaving its model catalog unmanaged."
        )
        catalog_path = None

    reference_changed = existing != catalog_path
    if reference_changed:
        if catalog_path is None:
            doc.pop("model_catalog_json", None)
        else:
            doc["model_catalog_json"] = catalog_path
        write_toml_file(_legacy_config_path(), doc)
    if reference_changed or (catalog_path is not None and catalog_changed):
        _print_app_catalog_restart_notice()


def _launch_token(state: dict, workspace: str, *, force_refresh: bool = False) -> str:
    """The token Codex authenticates with: a custom-OAuth client token when configured,
    else the CLI profile. The single auth-selection point — the OTLP proxy's token
    provider (_otel_token_provider) delegates here so both mint the same principal."""
    return launch_token(state, workspace, force_refresh=force_refresh)


def _tool_args_select_model(tool_args: list[str]) -> bool:
    """Whether the passthrough args already pin a model via ``-m``/``--model``."""
    return any(arg in ("-m", "--model") or arg.startswith(("--model=", "-m=")) for arg in tool_args)


def _reject_managed_model_catalog() -> None:
    path = codex_managed_config_path()
    if path is None:
        return
    text = read_managed_file(path)
    if text is None:
        return
    try:
        managed = _parse_managed_config(text)
    except RuntimeError as exc:
        raise RuntimeError(f"Cannot read Codex managed settings at {path}: {exc}") from exc
    if "model_catalog_json" in managed:
        raise RuntimeError(
            f"Codex managed settings at {path} define model_catalog_json, which overrides "
            "model discovery. Remove it or contact your administrator."
        )


def _otel_proxy_overlay(endpoint: str) -> dict:
    """Codex OTLP trace exporter pointed at the loopback proxy — no auth header, since
    the proxy injects a freshly-minted Databricks token that codex could not refresh."""
    return {
        "otel": {
            "trace_exporter": {
                "otlp-http": {
                    "endpoint": endpoint,
                    "protocol": "binary",
                }
            }
        }
    }


def _otel_token_provider(state: dict, workspace: str) -> Callable[[bool], str]:
    """The proxy's token_provider: mints from the same source Codex uses for inference
    (via _launch_token) so exported traces are attributed to the same principal."""
    return lambda force: _launch_token(state, workspace, force_refresh=force)


def _launch_codex_with_otel_proxy(
    state: dict,
    base_argv: list[str],
    tool_args: list[str],
    workspace: str,
    *,
    otel_tracing: bool,
    relay: tuple | None,
) -> None:
    """Run the loopback proxies for the session (OTLP refresh and/or the started ChatGPT
    ``relay``), with Codex as a child.

    The proxies must outlive the launch, so Codex runs as a child rather than
    exec-replacing this process; mirrors Claude's relayed launch. Each binds an
    OS-assigned port and everything is torn down when Codex exits (or fails to spawn).
    """
    proxies = [relay] if relay else []
    otel_args: list[str] = []
    try:
        if otel_tracing:
            # Only tracing launches need the proxy (and its `httpx` import).
            from ucode import gateway_proxy

            otel = gateway_proxy.start_otel_proxy(workspace, _otel_token_provider(state, workspace))
            proxies.append(otel)
            threading.Thread(target=otel[0].serve_forever, daemon=True).start()
            endpoint = f"http://{LOOPBACK_HOST}:{otel[0].server_address[1]}/v1/traces"
            otel_args = codex_config_args(_otel_proxy_overlay(endpoint))
        metrics.agent_handoff()
        proc = subprocess_cross_os.popen([*base_argv, *otel_args, *tool_args])
        try:
            returncode = proc.wait()
        except KeyboardInterrupt:
            proc.send_signal(signal.SIGINT)
            returncode = proc.wait()
    finally:
        for server, cache, client in proxies:
            cache.stop()
            server.shutdown()
            client.close()
    raise SystemExit(returncode)


def _has_chatgpt_login(binary: str) -> bool:
    """True when Codex holds a ChatGPT login or personal access token for the relay."""
    try:
        result = subprocess_cross_os.run(
            [shutil.which(binary) or binary, "login", "status"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, TimeoutExpired):
        return False
    status = f"{result.stdout}{result.stderr}"
    return result.returncode == 0 and any(mode in status for mode in ("ChatGPT", "access token"))


def relay_model_services(state: dict, models: list[str], *, configuring: bool) -> list[str]:
    """Return selected ChatGPT relay services, reusing fresh results in this workspace."""
    if machine_wide_only():
        return []
    candidates = custom_model_services(models)
    saved = state.get("codex_relay_detection")
    now = time.time()
    entries = {
        name: entry
        for name, entry in (saved.items() if isinstance(saved, dict) else ())
        if isinstance(entry, dict)
        and isinstance(entry.get("relayed"), bool)
        and isinstance(entry.get("expires_at"), (float, int))
        and now < entry["expires_at"] <= now + CODEX_RELAY_LOOKUP_MAX_AGE_S
    }
    pending = [name for name in dict.fromkeys(candidates) if configuring or name not in entries]
    if pending:
        try:
            token = _launch_token(state, state["workspace"])
        except RuntimeError:
            token = None
        unknown = []
        for name in pending:
            entries.pop(name, None)
            if token is None:
                unknown.append(name)
                continue
            result = databricks.codex_model_service_relay_lookup(
                state["workspace"], token, name, use_cache=not configuring
            )
            if result is RelayLookup.UNKNOWN:
                unknown.append(name)
            else:
                entries[name] = {
                    "relayed": result is RelayLookup.RELAYED,
                    "expires_at": now + CODEX_RELAY_LOOKUP_MAX_AGE_S,
                }
        if unknown:
            print_warning(
                f"Couldn't check whether {', '.join(unknown)} need your subscription, so they "
                "use Databricks authentication this time. Run `ug codex` again to retry."
            )
    if entries:
        state["codex_relay_detection"] = entries
    else:
        state.pop("codex_relay_detection", None)
    return [name for name in candidates if entries.get(name, {}).get("relayed")]


def selected_service_overrides_saved_provider(
    state: dict, selected_service: str | None, provider: str | None, explicit_provider: str | None
) -> bool:
    """A verified relay service can displace a saved MPS for this launch."""
    return bool(
        provider
        and not explicit_provider
        and selected_service
        and relay_model_services(state, [selected_service], configuring=False)
    )


@dataclass(frozen=True)
class LaunchAuth:
    relayed: bool
    login_checked: bool
    routing_unavailable: str | None
    managed_hooks: bool = False


def use_model_service_relay(
    state: dict,
    selected_model: str | None,
    *,
    configuring: bool,
    selected_only: bool,
) -> LaunchAuth:
    """Select per-user relay auth for a static list or an explicitly selected model service."""
    models = [] if selected_only else state.get("codex_static_models")
    candidates = list(models) if isinstance(models, list) else []
    selection = selected_model or state.get("codex_default_model")
    if isinstance(selection, str) and selection not in candidates:
        candidates.append(selection)
    candidates = custom_model_services(candidates)
    workspace_auth = LaunchAuth(relayed=False, login_checked=False, routing_unavailable=None)
    if not candidates or machine_wide_only():
        return workspace_auth
    # Only an explicit selection may start browser login; shared defaults apply to every user.
    selected_relay = False
    login_checked = False
    if not configuring and selected_model is not None and selected_model in candidates:
        selected_relay = bool(relay_model_services(state, [selected_model], configuring=False))
        candidates = [name for name in candidates if name != selected_model]
    path = codex_managed_config_path()
    managed_checked = False
    if not selected_relay:
        if not candidates:
            return workspace_auth
        # A launch cannot relax machine-wide provider pins, so skip static-list lookups when blocked.
        if not configuring and not _explicit_configure and path:
            managed_checked = True
            try:
                blocker = _prepare_managed_relay(path, state)
            except RuntimeError as exc:
                databricks._debug("codex relay", f"skipping static-list relay lookup: {exc}")
                return workspace_auth
            if blocker:
                policy, conflicts = blocker
                databricks._debug(
                    "codex relay",
                    f"skipping static-list relay lookup: {policy} defines {', '.join(conflicts)}",
                )
                return workspace_auth
        if not relay_model_services(state, candidates, configuring=configuring):
            return workspace_auth
        login_checked = bool(
            os.environ.get("CODEX_ACCESS_TOKEN") or _has_chatgpt_login(SPEC["binary"])
        )
        if not login_checked:
            print_warning(
                "Run `codex login`, then restart `ug codex` to use models that require your "
                "ChatGPT subscription. Other models remain available through Databricks "
                "authentication."
            )
            return workspace_auth
    if path and not managed_checked:
        try:
            blocker = _prepare_managed_relay(path, state)
        except RuntimeError as exc:
            if selected_relay:
                raise
            print_note(f"Using Databricks authentication for this model list: {exc}")
            return workspace_auth
        if blocker:
            policy, conflicts = blocker
            if selected_relay:
                raise RuntimeError(
                    f"Model service {selection} needs your ChatGPT subscription, but "
                    f"Codex managed settings define {', '.join(conflicts)} at {policy}. "
                    "If ug created these settings, run `ug configure --agents codex` to enable the "
                    "relay. Otherwise ask your administrator to update the authentication policy."
                )
            print_note(
                f"Codex managed authentication at {policy} takes precedence over your ChatGPT seat. "
                "Run `ug configure --agents codex` to enable subscription models."
            )
            return workspace_auth
    return LaunchAuth(relayed=True, login_checked=login_checked, routing_unavailable=None)


def launch_relay_and_routing(
    state: dict,
    selected_model: str | None,
    *,
    provider: str | None,
    parent_schema: str | None,
    relayed: bool,
    routed: bool,
    managed_routing: bool,
    workspace_routing_enabled: bool,
    allow_upgrade: bool = True,
) -> LaunchAuth:
    """Choose the launch credentials and report why smart routing must be disabled."""
    auth = LaunchAuth(relayed=relayed, login_checked=False, routing_unavailable=None)
    check_static_list = not routed and not parent_schema
    if not provider and (selected_model or state.get("codex_default_model") or check_static_list):
        auth = use_model_service_relay(
            state, selected_model, configuring=False, selected_only=not check_static_list
        )
    if auth.relayed and (managed_routing or (routed and not provider)):
        return replace(
            auth,
            routing_unavailable="Smart routing is unavailable with a ChatGPT subscription relay.",
        )
    approved_routed_launch = workspace_routing_enabled and routed and not auth.relayed
    if managed_routing or approved_routed_launch:
        try:
            if managed_routing:
                if allow_upgrade:
                    agents.ensure_minimum_version(
                        AGENT_CODEX, lambda: minimum_version_error(smart_routing_enabled=True)
                    )
                elif version_error := minimum_version_error(smart_routing_enabled=True):
                    raise RuntimeError(version_error)
            if routed:
                from ucode.smart_routing import codex_admin

                managed_hooks = codex_admin.available() and not launch_token_uses_bearer_command(
                    state
                )
                return replace(auth, managed_hooks=managed_hooks)
        except (OSError, RuntimeError, ValueError, SubprocessError) as exc:
            if routed and not provider and not parent_schema:
                # The ordinary launch may use seats from the managed static list.
                auth = use_model_service_relay(
                    state, selected_model, configuring=False, selected_only=False
                )
            return replace(auth, routing_unavailable=str(exc))
    return auth


def _ensure_chatgpt_login(binary: str) -> None:
    """Run Codex's browser sign-in if it has no ChatGPT login. ug never sees the token."""
    # Codex reads an access token from the environment directly, so no interactive login applies;
    # return early so unattended runs can't hang on the browser fallback.
    if os.environ.get("CODEX_ACCESS_TOKEN"):
        return
    if _has_chatgpt_login(binary):
        return
    print_note("Opening browser to sign in with your ChatGPT subscription...")
    try:
        subprocess_cross_os.run([shutil.which(binary) or binary, "login"], check=True, timeout=300)
    except CalledProcessError as exc:
        raise RuntimeError("`codex login` failed.") from exc
    except TimeoutExpired as exc:
        raise RuntimeError("`codex login` timed out.") from exc
    print_success("ChatGPT subscription authenticated")


def _run_codex(
    state: dict,
    base_argv: list[str],
    tool_args: list[str],
    *,
    otel_tracing: bool,
    workspace: str | None,
    relay: tuple | None,
) -> None:
    """Launch Codex — via loopback proxies when OTLP tracing or a relay is on, else exec-replace."""
    if tool_args[:1] == ["update"]:
        # exec replaces ug, so reattach only on a later validated refresh.
        detach_app_model_catalog()
    with smart_routing_v2.managed_codex_launch_env(None):
        if (otel_tracing or relay) and workspace:
            _launch_codex_with_otel_proxy(
                state,
                base_argv,
                tool_args,
                workspace,
                otel_tracing=otel_tracing,
                relay=relay,
            )
        else:
            exec_or_spawn([*base_argv, *tool_args])


def _app_server_needs_newer_codex(tool_args: list[str]) -> bool:
    """Whether an app-server launch runs on a Codex too old to route.

    The app-server's stdin is its client's protocol stream, so it can't answer the upgrade prompt
    a routed launch offers.
    """
    if not is_codex_app_server_launch(tool_args):
        return False
    version = agent_version(SPEC["binary"])
    return _parse_version(version) is not None and not smart_routing_version_supported(version)


def exec_smart_routing_unavailable(tool_args: list[str]) -> str | None:
    """Explain a headless routing fallback without prompting or reading stdin."""
    if not is_codex_exec_launch(tool_args):
        return None
    from ucode.smart_routing.config import CODEX_AUTO_VERSIONS, selected_version

    if selected_version() in CODEX_AUTO_VERSIONS:
        return "Codex exec does not support the native Auto picker."
    if smart_routing_v2.first_prompt_routing_enabled(agent=AGENT_CODEX):
        return "Codex exec does not support first-prompt model switching."
    try:
        return minimum_version_error(smart_routing_enabled=True)
    except RuntimeError as exc:
        return str(exc)


def launch(
    state: dict,
    tool_args: list[str],
    *,
    options: LaunchOptions,
) -> None:
    if options.launch_smart_routing and (reason := exec_smart_routing_unavailable(tool_args)):
        print_warning_err(f"{reason} Running native Codex exec without smart routing.")
        previous = smart_routing_v2.disable_smart_routing()
        try:
            launch(
                state,
                tool_args,
                options=replace(options, launch_smart_routing=False, codex_managed_hooks=False),
            )
        finally:
            smart_routing_v2.restore_smart_routing_env(previous)
        return
    relayed = bool(state.get("codex_relayed"))
    if options.launch_smart_routing and relayed:
        raise RuntimeError(
            "Smart routing can't be used with a ChatGPT subscription relay. Re-run with "
            "`--disable-smart-routing` or pick another provider."
        )
    if options.launch_smart_routing and _app_server_needs_newer_codex(tool_args):
        print_warning_err(
            f"Smart routing requires Codex {MINIMUM_SMART_ROUTING_CODEX_VERSION_TEXT} or newer; "
            f"found {agent_version(SPEC['binary'])}. Running the app-server without smart routing."
        )
        options = replace(options, launch_smart_routing=False)
    if options.launch_smart_routing and not is_codex_exec_launch(tool_args):
        agents.ensure_minimum_version(
            "codex", lambda: minimum_version_error(smart_routing_enabled=True)
        )
    clear_model_preferences(state)
    binary = SPEC["binary"]
    workspace = state.get("workspace")
    launch_parent_schema = state.get("_codex_launch_parent_schema")
    parent_schema = (
        launch_parent_schema.strip()
        if isinstance(launch_parent_schema, str) and launch_parent_schema.strip()
        else None
    )
    launch_provider = state.get("_codex_launch_provider")
    pinned_provider = launch_provider.strip() if isinstance(launch_provider, str) else None
    provider = pinned_provider
    if not (provider or parent_schema or state.get("_codex_launch_model_service")):
        provider = get_provider_service(state, AGENT_CODEX)
    if options.launch_smart_routing and not (provider or parent_schema):
        _launch_smart_routing(
            state,
            tool_args,
            configured_catalog=options.codex_config_catalog,
            managed_hooks=options.codex_managed_hooks,
        )
        return
    if workspace and (provider or parent_schema):
        _reject_managed_model_catalog()
    token = None
    otel_tracing = bool(workspace and state.get("codex_otel_tracing"))
    if workspace:
        token = _launch_token(state, workspace)
        if not relayed:  # Codex authenticates with its ChatGPT login, not this token.
            os.environ["OAUTH_TOKEN"] = token
    if _use_legacy_layout():
        print_warning_err(
            f"Codex {agent_version(binary)} is outdated. Upgrade Codex to "
            f"{LEGACY_LAYOUT_CODEX_VERSION_TEXT} or newer, then run `codex --version` to verify "
            "the active installation."
        )
        # The legacy layout has no profile document to layer, so report the settings
        # default as ordinary config overrides alongside `--profile`.
        legacy_doc: dict = {}
        report_default_model(legacy_doc, settings_default_model(state))
        _run_codex(
            state,
            [binary, *codex_config_args(legacy_doc), "--profile", CODEX_PROFILE_NAME],
            tool_args,
            otel_tracing=otel_tracing,
            workspace=workspace,
            relay=None,
        )
        return
    # Layer ucode's named profile as ordinary config overrides. Unlike
    # `--profile`, `--config` is accepted by runtime, utility, and server
    # commands, so every invocation keeps the same Databricks settings without
    # classifying Codex subcommands or probing and retrying the real command.
    profile_doc = read_toml_safe(CODEX_CONFIG_PATH)
    if not profile_doc:
        raise RuntimeError(
            f"Cannot launch Codex with the ucode profile because {CODEX_CONFIG_PATH} "
            "is missing or empty. Run `ug configure --agents codex` first."
        )
    _set_provider_header(profile_doc, provider)
    _set_parent_schema_header(profile_doc, parent_schema if not provider else None)
    _export_launch_routing_headers(profile_doc)
    _add_launch_headers(profile_doc)
    updating = tool_args[:1] == ["update"]
    launches_session_on_mps = bool(workspace and token and provider) and not (updating or relayed)
    if launches_session_on_mps:
        profile_doc.update(_bedrock_runtime_web_search_overlay(state, workspace, token, provider))
    if _is_ucode_catalog_reference(profile_doc.get("model_catalog_json")) and (
        updating or _catalog_supplied_below_launch(tool_args)
    ):
        # A config layer the user controls already names a catalog, and this `-c` would outrank
        # it, so ug's static-list reference steps aside.
        profile_doc.pop("model_catalog_json")
    source_models = None
    if workspace and token and (provider or parent_schema) and not updating and not relayed:
        try:
            if provider is not None:
                catalog_source = CodexCatalogSource.PROVIDER
                catalog_identifier = provider
                catalog_scope = f"provider:{provider}"
            elif parent_schema is not None:
                catalog_source = CodexCatalogSource.PARENT_SCHEMA
                catalog_identifier = parent_schema
                catalog_scope = f"parent:{parent_schema}"
            else:
                raise RuntimeError("Codex model discovery requires a provider or parent schema.")
            catalog = _fetch_codex_model_catalog(
                workspace,
                token,
                source=catalog_source,
                identifier=catalog_identifier,
            )
            validate_codex_catalog(binary, catalog)
        except CodexMpsModelCatalogUnavailable:
            detach_app_model_catalog()
            if options.launch_smart_routing:
                raise RuntimeError(
                    "Smart routing needs the selected source's Codex model catalog."
                ) from None
        except RuntimeError:
            # A failed discovery/validation must not leave a previous workspace's
            # catalog active in independently launched app servers.
            _detach_app_catalog_after_failure()
            raise
        else:
            catalog_path = _model_catalog_path(workspace, catalog_scope)
            _write_model_catalog(catalog_path, catalog)
            sync_app_model_catalog(catalog)
            profile_doc["model_catalog_json"] = str(catalog_path)
            source_models = catalog_slugs(catalog)
            # Codex otherwise boots on its bundled default model (e.g. gpt-5.6-sol),
            # which an MPS's allowlist doesn't route, so the first request 403s. Pin
            # the MPS's primary (first) target unless the user chose a model or a
            # managed default already applies.
            if not profile_doc.get("model") and not _tool_args_select_model(tool_args):
                slugs = catalog_slugs(catalog)
                if options.launch_smart_routing:
                    slugs = prioritize_gpt_models(slugs)
                if slugs:
                    profile_doc["model"] = slugs[0]
    if options.launch_smart_routing:
        routing_state = {**state, "_codex_launch_provider": provider}
        _launch_smart_routing(
            routing_state,
            tool_args,
            launch_config=profile_doc,
            available_models=source_models,
            managed_hooks=options.codex_managed_hooks,
        )
        return
    # A provider, model location or subscription relay brings its own route and models, and
    # `codex update` starts no session.
    uses_hosted_models = not (provider or parent_schema or relayed or updating)
    launch_model = _launch_model(tool_args, profile_doc) if uses_hosted_models else None
    if workspace and token and launch_model and launch_model.startswith(_CLAUDE_MODEL_PREFIX):
        _use_claude_route(profile_doc, workspace, token, tool_args, launch_model)
    relay = None
    if relayed and workspace and not updating:
        if not state.get("_codex_launch_login_checked"):
            _ensure_chatgpt_login(binary)
        # Only relayed launches need the proxy (and its `httpx` import).
        from ucode import gateway_proxy

        provider_config = profile_doc["model_providers"][profile_doc["model_provider"]]
        token_provider = _otel_token_provider(state, workspace)
        relay = gateway_proxy.start_relay_proxy(
            workspace,
            token_provider,
            0,
            agent=AGENT_CODEX,
            routes_to_subscription_relay=(
                None
                if pinned_provider
                else lambda model, token: (
                    databricks.codex_model_service_relay_lookup(
                        workspace, token, model, use_cache=True
                    )
                    is RelayLookup.RELAYED
                )
            ),
        )
        threading.Thread(target=relay[0].serve_forever, daemon=True).start()
        port = relay[0].server_address[1]
        provider_config["base_url"] = f"http://{LOOPBACK_HOST}:{port}/v1"
    # The default model set in Codex's settings — the same resolution the routed launch
    # reports; a caller's `-m`, `-c model=` or `-p` never feeds it.
    report_default_model(profile_doc, settings_default_model(state))
    _run_codex(
        state,
        [binary, *codex_config_args(profile_doc)],
        tool_args,
        otel_tracing=otel_tracing,
        workspace=workspace,
        relay=relay,
    )


def _launch_smart_routing(
    state: dict,
    tool_args: list[str],
    *,
    launch_config: dict | None = None,
    available_models: list[str] | None = None,
    configured_catalog: CodexConfigCatalog | None = None,
    managed_hooks: bool = False,
) -> None:
    """Launch a Codex session with smart routing."""
    binary = SPEC["binary"]
    settings_model = settings_default_model(state)
    # Prefer the custom catalog if it exists.
    models = available_models
    if configured_catalog:
        models = configured_catalog.models or routing_models(state)
    if models is None:
        models = custom_catalog_models() or routing_models(state)
    configured_model = settings_model
    if launch_config is not None:
        configured_model = (
            configured_model if configured_model in models else launch_config.get("model")
        )
    start_model = (
        configured_model
        or (
            codex_model_id(models[0], bundled_catalog=codex_catalog_is_bundled(state))
            if models
            else None
        )
        or APP_SERVER_SMART_ROUTING_STARTING_MODEL
    )
    smart_routing_v2.launch_codex(
        state,
        tool_args,
        binary=binary,
        start_model=start_model,
        configured_model=settings_model or None,
        render_overlay=_render_launch_overlay,
        launch_config=launch_config,
        available_models=models if launch_config is not None or configured_catalog else None,
        configured_catalog_path=configured_catalog.path if configured_catalog else None,
        managed_hooks=managed_hooks,
    )


def disable_smart_routing(state: dict) -> bool:
    """Disable routing and remove only ucode's Codex routing hooks."""
    state.pop(SMART_ROUTING_STATE_KEY, None)
    if state.get("workspace"):
        save_state(state)
    changed = False
    for path in (CODEX_CONFIG_PATH, LEGACY_CODEX_CONFIG_PATH):
        if not path.exists():
            continue
        doc = read_toml_safe(path)
        if remove_smart_routing_hooks(doc):
            write_toml_file(path, doc)
            changed = True
    from ucode.smart_routing.codex_routing import clear_routing_artifacts

    clear_routing_artifacts()
    return changed


def validate_cmd(binary: str) -> list[str]:
    return [
        binary,
        "--profile",
        CODEX_PROFILE_NAME,
        "exec",
        "--skip-git-repo-check",
        "say hi in 5 words or less",
    ]
