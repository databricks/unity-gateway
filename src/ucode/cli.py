#!/usr/bin/env python3
"""CLI entry point for ``ug``."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext, redirect_stdout
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from importlib import metadata
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.cells import cell_len
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from typer import _click
from typer.core import HAS_RICH, TyperCommand, TyperGroup, TyperOption

from ucode import custom_oauth, managed_files, metrics, tls
from ucode.agents import (
    GEMINI_API_TOOLS,
    MODEL_LOCATION_TOOLS,
    PROVIDER_MODELS_TOOLS,
    TOOL_ALIASES,
    TOOL_SPECS,
    LaunchOptions,
    _availability_failure_detail,
    check_gateway_endpoint,
    configure_selected_tools,
    configure_single_tool,
    configure_tool,
    ensure_bootstrap_dependencies,
    ensure_provider_state,
    explicit_model_arg_value,
    install_databricks_ai_tools_for_agents,
    install_tool_binary,
    normalize_tool,
    note_user_scope_over_managed_config,
    opencode_family,
    prepare_config_reverts,
    refuse_user_scope_over_managed_files,
    request_skip_agent_installs,
    request_vscode_code,
    request_vscode_with_copilot,
    resolve_gemini_provider_model,
    resolve_launch_model,
    resolve_provider_models,
    resolve_provider_models_by_api,
    skip_agent_installs,
)
from ucode.agents import antigravity as antigravity_agent
from ucode.agents import claude as claude_agent
from ucode.agents import codex as codex_agent
from ucode.agents import copilot as copilot_agent
from ucode.agents import (
    launch as launch_agent,
)
from ucode.agents.args import has_explicit_model_arg
from ucode.agents.codex import revert_legacy_shared_config
from ucode.agents.pi import PI_SETTINGS_BACKUP_PATH, PI_SETTINGS_PATH
from ucode.agents.provider_models import provider_model_ids
from ucode.cloud import app as cloud_app
from ucode.cloud_probe import probe_json as cloud_probe_json
from ucode.codex_config import (
    is_codex_app_server_launch,
    is_codex_exec_launch,
    is_codex_interactive_launch,
)
from ucode.config_io import is_dry_run, restore_file, set_dry_run
from ucode.constants import (
    AGENT_CLAUDE,
    AGENT_CODEX,
    AGENT_COPILOT,
    AGENT_GENIE,
    CLAUDE_SERVER_SIDE_WEB_SEARCH_STATE_KEY,
    COWORK_HARNESS,
    ISAAC_LAUNCH_MODE_ENV_VAR,
    ISAAC_OMNI_LAUNCH_MODE,
    MANAGED_MODEL_SOURCE_EXPANSIONS_STATE_KEY,
    SMART_ROUTING_ENV_KEYS,
    UG_HEADERS_ENV_VAR,
)
from ucode.custom_oauth import (
    CUSTOM_OAUTH_CLI_ENV_VAR,
    custom_oauth_cli_enabled,
    ensure_custom_oauth_cli_token,
    state_cli_profile,
)
from ucode.databricks import (
    SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION,
    AnthropicModelCatalog,
    DatabricksLoginRequiredError,
    apply_pat_environment,
    build_shared_base_urls,
    cached_model_service_entries,
    databricks_cli_installed,
    discover_claude_models,
    discover_codex_models,
    discover_gemini_models,
    discover_model_services,
    ensure_databricks_auth,
    ensure_pat_bearer,
    external_bearer_configured,
    fetch_databricks_token_untimed,
    find_profile_name_for_host,
    find_profile_name_for_workspace,
    get_databricks_token,
    install_databricks_cli,
    is_agent_model,
    is_model_provider_feature_unavailable,
    list_anthropic_model_catalog,
    list_profile_entries,
    looks_like_definitive_auth_failure,
    map_claude_family_models,
    normalize_workspace_url,
    probe_unity_gateway_capabilities,
    profile_choices,
    resolve_pat_token,
    resolve_provider_launch_model,
    resolve_provider_service,
    run_databricks_login,
    tool_provider_service_choices,
    ug_binary,
)
from ucode.env import env_bool
from ucode.managed_budget import (
    budget_usage_percent,
    recommendation_line,
    render_budget_panel,
)
from ucode.managed_config import (
    AGENT_ENUM_TO_TOOL,
    ManagedConfigResult,
    ManagedPolicyInstallDenied,
    ManagedPolicySpecIncompatible,
    export_force_agent_config,
    export_mdm_os,
    get_managed_config,
    get_model_recommendation,
    is_unsupported_spec_reason,
    load_managed_state,
    managed_config_absence_confirmed,
    managed_launch_workspace,
    managed_state_workspace,
    mdm_os_requested,
    normalize_managed_config,
    policy_receipt,
    receipt_revision,
    refresh_managed_config,
    request_managed_config_target,
    request_mdm_os,
    requested_managed_config_target,
    revert_machine_policy,
    save_requested_mdm_os,
    stale_saved_workspace,
    stale_selection_note,
)
from ucode.managed_files import (
    MANAGED_FILES_SUPPORTED_OSES,
    OS,
    SKIP_OS_SETTINGS_ENV,
    ManagedFileWriteUnavailable,
    _running_as_root,
    config_scope,
    current_os,
    explicit_managed_writes,
    machine_wide_only,
    managed_settings_skipped,
    managed_write_session,
    per_user_paths,
    preserve_sessions_skips,
    published_agent_config_used,
    request_explicit_managed_writes,
    set_config_scope,
    set_machine_wide_only,
    set_preserve_sessions,
)
from ucode.managed_resolve import (
    OTEL_TRACING_TOOLS,
    PROVIDER_BUCKET_TOOLS,
    expand_managed_model_sources,
    managed_claude_family_models,
    managed_default_model,
    managed_enabled_tools,
    managed_launch_model,
    managed_provider_family_models,
    managed_provider_service,
    managed_static_models,
    managed_supplies_models,
    managed_unity_catalog_location,
    managed_unservable_models,
    native_config_section,
    recommended_agent,
    resolve_state,
)
from ucode.managed_resolve import (
    reject_disabled_agent as _reject_disabled_agent,
)
from ucode.mcp import (
    CONFIG_WRITABLE_MCP_CLIENTS,
    MCP_CLIENTS,
    ManagedMcpNativeConflict,
    McpServiceListingRateLimited,
    add_mcp_command,
    add_skills_command,
    available_mcp_clients,
    clear_previous_workspace_user_mcp_servers,
    configure_bare_skills_mcp_command,
    configure_mcp_command,
    configure_skills_mcp_picker_command,
    configured_mcp_clients,
    configured_mcp_servers_by_name,
    list_mcp_command,
    purge_cross_workspace_mcp_residue,
    reconcile_managed_mcp_servers,
    remove_mcp_command,
    remove_skills_command,
    remove_skills_locations_command,
    restore_workspace_mcp_servers,
    revert_mcp_configs,
)
from ucode.mcp import managed_mcp_servers as load_managed_mcp_servers
from ucode.os_compatibility import subprocess_cross_os, system_cross_os
from ucode.os_compatibility.browser_cross_os import open_in_browser
from ucode.os_compatibility.file_io_cross_os import open_text_read_shared
from ucode.skills_download import (
    configure_location_skills_download_command,
    configure_selected_skills_download_command,
    configure_skills_download_picker_command,
    reconcile_managed_skills,
    refresh_downloaded_skills_on_launch,
    remove_downloaded_skills_command,
)
from ucode.skills_list import configured_skill_counts_by_agent, list_configured_skills_command
from ucode.skills_state import records_for_scope
from ucode.smart_routing import codex_first_prompt_util
from ucode.smart_routing import config as smart_routing_config
from ucode.smart_routing import routing as smart_routing_routing
from ucode.smart_routing import v2 as smart_routing_v2
from ucode.smart_routing.claude_hooks import (
    FIRST_PROMPT_SOCKET_ENV,
    MOD_EVENTS,
    ROUTE_FIRST_PROMPT_EVENT,
    ROUTE_SUBAGENT_MOD_EVENT,
    ROUTE_VALIDATION_MOD_EVENT,
)
from ucode.smart_routing.session_env import (
    adopt_hook_session,
    effective_environment,
    session_env_path,
    set_session_environment,
)
from ucode.state import (
    MANAGED_OVERLAY_KEY,
    SELF_MANAGED_AGENTS_KEY,
    add_self_managed_agent,
    aliased_workspace_key,
    clear_state,
    current_workspace_key,
    get_claude_auto_revert_targets,
    get_managed_model_source_expansions,
    get_model_location,
    get_provider_service,
    is_self_managed,
    load_config_scope,
    load_full_state,
    load_state,
    load_user_mcp_delivery,
    remove_self_managed_agent,
    save_config_scope,
    save_state,
    seed_user_mcp_delivery,
    set_claude_auto_revert_targets,
    set_current_workspace,
    set_managed_model_source_expansions,
    set_model_location,
    set_provider_service,
    set_user_mcp_reconcile_pending,
    user_mcp_delivery_pending,
    user_mcp_reconcile_pending,
    workspace_self_managed_agents,
)
from ucode.string_utils import is_valid_catalog_schema, is_valid_catalog_schema_name
from ucode.telemetry import ug_version
from ucode.ug_headers import CODING_AGENT_HEADER, parse_header_line, without_header
from ucode.ui import (
    console,
    heading,
    is_quiet_startup,
    print_err,
    print_heading,
    print_important,
    print_kv,
    print_note,
    print_section,
    print_success,
    print_warning,
    prompt_for_selection,
    prompt_for_text,
    prompt_for_tools,
    prompt_for_workspace,
    prompt_yes_no,
    prompt_yes_no_default,
    redirect_output_to_stderr,
    set_verbosity,
    spinner,
    status_badge,
)
from ucode.usage import usage as usage_report
from ucode.workspace import (
    activate,
    pin,
    resolve_workspace,
    selector_headers,
    split_workspace_key,
    split_workspace_url,
    state_workspace_key,
    workspace_id_args,
    workspace_key,
)

CustomOAuthConfig = custom_oauth.CustomOAuthConfig

_DISCOVERY_CONSUMERS: dict[str, tuple[str, ...]] = {
    "claude": ("claude", "opencode", "kilo", "copilot", "pi"),
    "codex": ("codex", "opencode", "kilo", "copilot", "pi"),
    "gemini": ("gemini", "opencode", "kilo", "pi", "antigravity"),
    "oss": ("opencode", "kilo", "pi"),
}


def _policy_summary_lines(managed: dict) -> list[str]:
    """Rich-markup lines describing the admin's tiered spend policy, or empty when it sets none."""
    policy = managed.get("budget_policy")
    if not isinstance(policy, dict):
        return []
    name = str(policy.get("display_name") or "coding-agents-default")
    lines = [f"[bold]Policy:[/bold] [cyan]{name}[/cyan]"]
    tiers = policy.get("tiers")
    for tier in tiers if isinstance(tiers, list) else []:
        if not isinstance(tier, dict):
            continue
        pct_raw = tier.get("spending_percentage")
        pct = (
            f"{float(pct_raw) * 100:g}%"
            if isinstance(pct_raw, int | float) and not isinstance(pct_raw, bool)
            else "?"
        )
        # A tier whose agent enum this build doesn't know is dropped during normalization, so it
        # arrives unset rather than as a tool name TOOL_SPECS could resolve.
        agent = tier.get("default_agent")
        agent_display = TOOL_SPECS[agent]["display"] if agent in TOOL_SPECS else "?"
        model = str(tier.get("default_model") or "?")
        lines.append(
            f"  [dim]·[/dim] [bold]at {pct}[/bold] → {agent_display} · [magenta]{model}[/magenta]"
        )
    return lines


def _configured_summary(names: list[str], *, limit: int = 5) -> str:
    """Format a resolved MCP/skill set for the Configuration panel as ``N (name, ..., name)``.

    Empty renders "none configured": the admin set none, or a fetch failed and warned above. At most
    ``limit`` names are shown, with the rest collapsed to an ellipsis so a large set stays scannable.
    """
    unique = sorted({name for name in names if name})
    if not unique:
        return "[dim]none configured[/dim]"
    shown = unique[:limit]
    if len(unique) > limit:
        shown.append("...")
    return f"{len(unique)} ({', '.join(shown)})"


def _print_managed_summary(
    managed: dict,
    state: dict,
    tool: str | None,
    *,
    abridged: bool = False,
    configured_tools: list[str] | None = None,
    registered_mcps: list[str] | None = None,
) -> None:
    """Show which of the admin's settings are in force.

    With ``tool`` set (launch path) the per-agent Agent/Provider/Model lines are included;
    with ``tool=None`` (e.g. ``ug configure`` under a managed config) they are skipped
    since no single agent has been chosen yet.

    ``abridged`` prints only what changes launch-to-launch — the agent and model this run will use,
    and the policy in force — with a pointer to ``ug status`` for the rest. Bare ``ucode`` runs
    every session, so re-enumerating the workspace's full MCP/skills/tier list each time is noise;
    the full box stays for ``status`` and ``configure``, where the reader asked to see it.
    """
    if abridged:
        _print_managed_summary_abridged(managed, state, tool)
        return
    lines = [f"[bold]Workspace:[/bold] [cyan]{state.get('workspace', '?')}[/cyan]"]
    if tool is not None:
        lines.append(f"[bold]Agent:[/bold] [green]{_agent_label(tool)}[/green]")
    enabled = [t for t in (managed.get("enabled_agents") or {}) if t in TOOL_SPECS]
    failed: list[str] = []
    if configured_tools is not None:
        failed = [t for t in enabled if t not in configured_tools]
        enabled = [t for t in enabled if t in configured_tools]
    if enabled:
        lines.append(f"[bold]Coding Agents:[/bold] {', '.join(_agent_label(t) for t in enabled)}")
    if failed:
        lines.append(
            f"[bold]Failed to configure:[/bold] "
            f"[yellow]{', '.join(_agent_label(t) for t in failed)}[/yellow]"
        )
    if tool is not None:
        provider = managed_provider_service(managed, tool)
        if provider:
            lines.append(f"[bold]Provider:[/bold] [magenta]{provider}[/magenta]")
        model = managed_default_model(managed, tool)
        if model:
            lines.append(f"[bold]Model:[/bold] [magenta]{model}[/magenta]")
    # Count what ug actually registered/downloaded, not the admin's raw selector (a UC location is
    # just a pointer with no count): the MCP servers reconcile registered this run, and the managed
    # skills on disk. State can't stand in for the MCPs — #717 writes them to OS-managed files.
    lines.append(f"[bold]MCPs:[/bold] {_configured_summary(registered_mcps or [])}")
    skill_names = [
        str(record.get("bundle_name"))
        for record in records_for_scope("managed")
        if record.get("bundle_name")
    ]
    lines.append(f"[bold]Skills:[/bold] {_configured_summary(skill_names)}")
    lines.extend(_policy_summary_lines(managed))
    console.print(Panel("\n".join(lines), title="Configuration", style="green", expand=False))


def _print_managed_summary_abridged(managed: dict, state: dict, tool: str | None) -> None:
    """One-line launch banner: which agent (and model) this managed run is launching.

    Bare ``ucode`` runs every session, so the full box's MCP/skills/policy enumeration is noise
    each time; ``ug status`` still shows all of it. See ``_print_managed_summary``'s ``abridged``
    note. ``tool`` is always set on the launch path, but is guarded for callers that pass None."""
    if tool is None:
        print_note("Using managed config.")
        return
    agent = TOOL_SPECS[tool]["display"]
    model = managed_default_model(managed, tool)
    model_suffix = f" with [magenta]{model}[/magenta]" if model else ""
    # "as the default agent" only when this really is the config's default: a budget tier can
    # override the default and launch a different agent, and the tier note in `_launch_tool` already
    # explains that case — so claiming "default" here would contradict it.
    role = " as the default agent" if tool == managed.get("default_agent") else ""
    console.print(
        f"[dim]•[/dim] Using managed config — launching [green]{agent}[/green]{role}{model_suffix}"
    )


def _summarize_managed_config(
    managed: dict, configured_tools: list[str], registered_mcps: list[str]
) -> None:
    """Show the resulting managed setup, listing only the agents that configured cleanly."""
    _print_managed_summary(
        managed,
        load_state(),
        tool=None,
        configured_tools=configured_tools,
        registered_mcps=registered_mcps,
    )
    print_success("Configuration complete — launch with [bold cyan]ug[/bold cyan].")


def _print_discovery_diagnostics(state: dict) -> None:
    """Surface per-source reasons after a failed discovery so the user knows
    which API call returned what — instead of the generic 'no agents' line."""
    reasons = state.get("_discovery_reasons") or {}
    if not reasons:
        return
    labels = {
        "claude": "Claude models",
        "codex": "Codex models",
        "gemini": "Gemini models",
        "oss": "OSS models",
    }
    for source, reason in reasons.items():
        consumers = ", ".join(_DISCOVERY_CONSUMERS.get(source, ()))
        label = labels.get(source, source)
        if reason:
            print_note(f"{label} (needed for: {consumers}): {reason}")
        else:
            print_note(f"{label} (needed for: {consumers}): no models returned")
    print_note("Re-run with `UCODE_DEBUG=1` to log raw discovery responses to ~/.ucode/debug.log.")


def _prompt_for_configuration(tool: str | None = None) -> tuple[str, str | None]:
    if tool is None:
        desc = "Configure your Databricks workspace"
    else:
        desc = f"Configure {TOOL_SPECS[tool]['display']} to use your Databricks endpoint."
    with spinner("Loading Databricks workspaces and profiles..."):
        entries = list_profile_entries()
    url, profile = prompt_for_workspace(desc, profile_choices(entries))
    workspace_id = None
    if profile:
        entry = next((p for p in entries if p.get("name") == profile), {})
        workspace_id = str(entry.get("workspace_id") or "").strip() or None
    return resolve_workspace(url, workspace_id, explicit_id=False), profile


def _custom_oauth_config(
    client_id: str | None,
    redirect_url: str | None,
    scopes: str | None,
) -> CustomOAuthConfig | None:
    if client_id is None and redirect_url is None and scopes is None:
        return None
    if client_id is None:
        raise RuntimeError("--redirect-url and --scopes require --client-id.")
    if scopes is None:
        if not custom_oauth_cli_enabled(client_id):
            raise RuntimeError("--scopes is required with --client-id.")
        scopes = ",".join(custom_oauth.DEFAULT_CLI_SCOPES)

    return custom_oauth.create_custom_oauth_config(
        client_id,
        scopes.split(","),
        redirect_url or custom_oauth.DEFAULT_REDIRECT_URL,
    )


def _parse_agents_option(agents: str) -> list[str]:
    tools: list[str] = []
    for raw_tool in agents.split(","):
        raw_tool = raw_tool.strip()
        if not raw_tool:
            continue
        tool = normalize_tool(raw_tool)
        if tool not in tools:
            tools.append(tool)
    if not tools:
        raise RuntimeError(
            "No agents provided for --agents. Use a comma-separated list like `--agents claude,codex`."
        )
    return tools


def _parse_skill_locations(location: str | None) -> list[str]:
    """Parse a comma-separated `--location` into `<catalog>.<schema>` refs,
    dropping duplicates while preserving order. `None`/empty yields `[]` (the
    schema-less, utility-tools-only connection)."""
    locations: list[str] = []
    for raw in (location or "").split(","):
        raw = raw.strip()
        if not raw:
            continue
        parts = raw.split(".")
        if len(parts) != 2 or not all(part.strip() for part in parts):
            raise RuntimeError(f"--location entries must be `<catalog>.<schema>`, got `{raw}`.")
        if raw not in locations:
            locations.append(raw)
    return locations


def _is_qualified_skill_name(name: str) -> bool:
    """True if `name` is a 3-part `<catalog>.<schema>.<name>` FQN with non-blank parts."""
    parts = name.split(".")
    return len(parts) == 3 and all(part and part == part.strip() for part in parts)


def _parse_workspace_option(workspace: str) -> list[tuple[str, str | None]]:
    """Parse `--workspace` into a single-element [(url, None)] entry.

    `--workspace` supplies one bare URL; the matching profile (if any) is
    resolved later via `find_profile_name_for_host`. The single entry is wrapped
    in a list so it flows through the same plumbing as `--profile`.
    """
    if "," in workspace:
        raise RuntimeError(
            "--workspace takes a single workspace URL, e.g. "
            "`--workspace https://workspace.databricks.com`."
        )
    return [(resolve_workspace(workspace), None)]


def _parse_profile_option(
    profile: str, *, workspace: str | None = None, use_pat: bool = False
) -> list[tuple[str, str | None]]:
    """Parse `--profile` into a single-element [(url, profile_name)] entry.

    An explicit workspace supplies the target URL and the profile selects auth.
    Otherwise the name must be an existing Databricks CLI profile whose host
    supplies the workspace URL. OAuth login is forced unless `--use-pat` is
    also passed.
    """
    name = profile.strip()
    if not name or "," in name:
        raise RuntimeError(
            "--profile takes a single Databricks CLI profile, e.g. `--profile DEFAULT`."
        )
    target = _parse_workspace_option(workspace)[0][0] if workspace is not None else None
    entries = list_profile_entries(strict=True) if target is not None else list_profile_entries()
    available = {str(p.get("name")): p for p in entries if p.get("name")}
    entry = available.get(name)
    if target is not None:
        if entry is not None:
            host = str(entry.get("host") or "").strip()
            if not host:
                raise RuntimeError(f"Databricks CLI profile '{name}' has no host configured.")
            if split_workspace_url(host).host.lower() != split_workspace_url(target).host.lower():
                raise RuntimeError(
                    f"Databricks CLI profile '{name}' belongs to a different host ({host}). "
                    "Use a profile for the selected workspace host or a new profile name."
                )
            if use_pat and entry.get("auth_type") == "pat":
                target_id = split_workspace_key(target)[1]
                profile_id = (
                    str(entry.get("workspace_id") or "").strip()
                    or split_workspace_url(host).workspace_id
                )
                if target_id and profile_id and target_id != profile_id:
                    raise RuntimeError(
                        f"PAT profile '{name}' belongs to a different workspace ({profile_id}). "
                        "Use a PAT profile for the selected workspace or omit --use-pat for OAuth."
                    )
        return [(target, name)]
    if entry is None:
        known = ", ".join(sorted(available)) or "none"
        raise RuntimeError(
            f"Databricks CLI profile '{name}' was not found (available: {known}). "
            "Check `databricks auth profiles` or add the profile to ~/.databrickscfg."
        )
    host = str(entry.get("host") or "").strip()
    if not host:
        raise RuntimeError(
            f"Databricks CLI profile '{name}' has no host configured in ~/.databrickscfg."
        )
    workspace_id = str(entry.get("workspace_id") or "").strip() or None
    return [(resolve_workspace(host, workspace_id, explicit_id=False), name)]


def _find_profile_name(workspace: str, workspace_id: str | None) -> str | None:
    if workspace_id:
        return find_profile_name_for_workspace(workspace, workspace_id)
    return find_profile_name_for_host(workspace)


def _start_in_background[T](fn: Callable[..., T], *args: object) -> Future[T]:
    """Run ``fn(*args)`` on a daemon thread; the returned future carries its result or exception.

    Not a ``ThreadPoolExecutor`` worker, which interpreter exit joins: a caller that raises before
    reading the result must exit without waiting out the abandoned call's network retries.
    """
    future: Future[T] = Future()

    def run() -> None:
        try:
            future.set_result(fn(*args))
        except BaseException as exc:
            future.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    return future


# Warm launches trust a successful gateway probe for a week.
GATEWAY_VERIFICATION_STATE_KEY = "gateway_verified"
GATEWAY_VERIFICATION_TTL_SECONDS = 7 * 24 * 60 * 60


def _select_web_search_model(models: list[str], workspace: str, token: str) -> str | None:
    if not models:
        models, _ = discover_codex_models(workspace, token)
    return claude_agent.select_web_search_model(models)


def _fetch_and_save_web_search_model(state: dict) -> None:
    with spinner("Fetching available models..."):
        workspace = state["workspace"]
        token = get_databricks_token(workspace, state_cli_profile(state))
        _, models, _, _, _ = discover_model_services(workspace, token)
        web_search_model = _select_web_search_model(models, workspace, token)
    if not web_search_model:
        return
    state["web_search_model"] = web_search_model
    save_state(state)


def _listed_agent_models(workspace: str, token: str) -> list[str]:
    """The ids from this credential's cached model listing that a coding agent can use."""
    entries = cached_model_service_entries(workspace, token) or []
    return [entry.id for entry in entries if is_agent_model(entry.id)]


def configure_shared_state(
    workspace: str,
    profile: str | None = None,
    tools: list[str] | None = None,
    force_login: bool = False,
    use_pat: bool | None = None,
    skip_model_discovery: bool = False,
    skip_preflight: bool = False,
    databricks_ai_tools_enabled: bool | None = None,
    custom_oauth: CustomOAuthConfig | None = None,
    clear_custom_oauth: bool = False,
    claude_server_side_web_search: bool | None = None,
    allow_cached_gateway_verification: bool = False,
    require_web_search_model: bool = True,
) -> dict:
    """Log into Databricks, verify Unity Gateway, fetch model lists, persist state.

    If tools is provided, only fetch models for those tools. Otherwise fetch all.
    If force_login is True, always run databricks auth login (used by explicit configure).
    If use_pat is True (explicit `configure --profile <name> --use-pat`), the
    profile's personal access token from ~/.databrickscfg is used instead of
    OAuth and no interactive login ever runs. ``None`` means "inherit": a
    launch re-run keeps the mode the workspace was configured with.
    ``profile`` is the Databricks CLI profile name to address — passed via
    ``--profile`` to every CLI invocation so ambiguous `~/.databrickscfg`
    entries (e.g. DEFAULT and a named profile both pointing at the same host)
    don't error out. If ``None``, we resolve it from the host after login.
    If skip_preflight is True, skip the entire preflight block below — auth
    validation, the Unity Gateway probe, and model discovery — trusting a prior
    ``ug configure``. The PAT/bearer is already exported (``apply_pat_environment``
    in ``_launch_tool``) and the gateway was verified by that earlier configure.
    Only the local profile resolution and the shared state assembly still run;
    the saved model lists are preserved.
    If allow_cached_gateway_verification is True (warm launches that skip model discovery),
    a successful Unity Gateway probe recorded within ``GATEWAY_VERIFICATION_TTL_SECONDS`` by
    the same ug version for the same workspace, profile and auth configuration skips the probe
    and the web-search model lookup when one is already saved or this launch skips that lookup.
    Auth validation still runs. When a web-search lookup is needed, a missing saved model still
    forces the live probe.
    Only CLI and custom OAuth launches use the cache: PAT and external-bearer launches always
    probe live, because their auth validation never calls the workspace.
    """
    workspace = normalize_workspace_url(workspace)
    if not split_workspace_key(workspace)[1]:
        workspace = resolve_workspace(workspace)
    workspace, workspace_id = split_workspace_key(workspace)
    prior_state = load_state()
    previous_workspace = prior_state.get("workspace")
    # The bare host of a multi-workspace host keeps its saved workspace, from any current one.
    if workspace_id is None:
        if previous_workspace == workspace:
            workspace_id = prior_state.get("workspace_id")
        else:
            workspace_id = split_workspace_key(aliased_workspace_key(workspace) or workspace)[1]
    key = workspace_key(workspace, workspace_id)
    previous_key = state_workspace_key(prior_state)
    if use_pat is None:
        use_pat = bool(prior_state.get("use_pat")) and previous_key == key
    if databricks_ai_tools_enabled is None:
        # Opt-in: a True from an opt-out-era configure is a stale default, not a
        # standing opt-in, so it is not carried forward.
        databricks_ai_tools_enabled = False
    fetch_all = tools is None

    # Assemble the shared workspace state that doesn't depend on model discovery:
    # workspace, profile, auth mode, base URLs. `profile` may still be None here;
    # each path below resolves it once, where a host->profile lookup is reliable
    # (the skip branch trusts the prior configure; the preflight resolves after
    # login). --skip-preflight persists exactly this and returns, trusting a prior
    # `ug configure` — it already validated auth + the Unity Gateway and saved the
    # model lists (carried over by load_state, left untouched).
    state = load_state()
    state["workspace"] = workspace
    if workspace_id:
        state["workspace_id"] = workspace_id
    else:
        state.pop("workspace_id", None)
    # After `load_state`, which selected the previous workspace.
    if previous_key and normalize_workspace_url(previous_key) != normalize_workspace_url(key):
        seed_user_mcp_delivery(previous_key, state.get("managed_mcp_servers") or [])
    activate(workspace, workspace_id)
    if previous_key != key:
        # Model discovery below refreshes the selected workspace. MCP selections are different:
        # they are user choices, so carry the destination's saved registry across a switch.
        destination = load_full_state().get("workspaces", {}).get(key, {})
        # managed_mcp_servers records what the source workspace delivered to user scope.
        # Keep it until reconciliation removes registrations the destination no longer wants.
        # Routing, web search and managed source expansions are likewise per workspace.
        from ucode.agents.desktop.codex_routing import ENABLED_STATE_KEY

        for field in (
            GATEWAY_VERIFICATION_STATE_KEY,
            "mcp_servers",
            "mcp_clients",
            "cowork_smart_routing_enabled",
            ENABLED_STATE_KEY,
            CLAUDE_SERVER_SIDE_WEB_SEARCH_STATE_KEY,
            MANAGED_MODEL_SOURCE_EXPANSIONS_STATE_KEY,
        ):
            if field in destination:
                state[field] = destination[field]
            else:
                state.pop(field, None)
    # `state` starts from the current workspace's block, so its self-managed list belongs to the
    # source workspace. The opt-in is per workspace: replace it with the destination's own list.
    dest_self_managed = workspace_self_managed_agents(key)
    if dest_self_managed:
        state[SELF_MANAGED_AGENTS_KEY] = dest_self_managed
    else:
        state.pop(SELF_MANAGED_AGENTS_KEY, None)
    if previous_key != key:
        dest_block = load_full_state().get("workspaces", {}).get(key, {})
        for catalog_key in (
            copilot_agent.CATALOG_STATE_KEY,
            antigravity_agent.LISTED_MODELS_STATE_KEY,
        ):
            if dest_catalog := dest_block.get(catalog_key):
                state[catalog_key] = dest_catalog
            else:
                state.pop(catalog_key, None)
    if profile:
        state["profile"] = profile
    else:
        state.pop("profile", None)
    # UC discovery is now always-on; drop any flag persisted by older versions.
    state.pop("uc_enabled", None)
    # Persist the auth mode so launches rebuild the same (PAT-based) agent
    # auth command; an explicit re-configure without --use-pat clears it.
    if use_pat:
        state["use_pat"] = True
    else:
        state.pop("use_pat", None)
    # Fable follows model discovery; discard the legacy opt-in.
    state.pop("fable_enabled", None)
    state["databricks_ai_tools_enabled"] = databricks_ai_tools_enabled
    # Omitting the flag keeps the saved value (load_state carried it over).
    if claude_server_side_web_search is not None:
        state[CLAUDE_SERVER_SIDE_WEB_SEARCH_STATE_KEY] = claude_server_side_web_search
    if clear_custom_oauth:
        state.pop("custom_oauth", None)
    elif custom_oauth is not None:
        state["custom_oauth"] = dict(custom_oauth)
    elif previous_key != key:
        state.pop("custom_oauth", None)
    state["base_urls"] = build_shared_base_urls(workspace)

    cli_custom_oauth = state.get("custom_oauth") if custom_oauth_cli_enabled(custom_oauth) else None
    if cli_custom_oauth:
        token = ensure_custom_oauth_cli_token(workspace, cli_custom_oauth, workspace_id)

    if skip_preflight:
        # A prior `ug configure` created the profile; resolve it locally (no
        # login needed) and persist it so launches disambiguate.
        if profile is None:
            profile = _find_profile_name(workspace, workspace_id)
            if profile:
                state["profile"] = profile
        save_state(state)
        # Scrub MCP entries ucode wrote for a previous workspace.
        _purge_after_workspace_switch(state, workspace, previous_key, key)
        # Diagnostic reasons are transient (attached after save_state so they
        # don't land on disk). No discovery ran, so there is nothing to report.
        state["_discovery_reasons"] = {"claude": None, "gemini": None, "codex": None, "oss": None}
        return state

    login_kwargs = {"workspace_id": workspace_id} if workspace_id else {}
    # ── Preflight (bypassed above under --skip-preflight): validate Databricks
    #    auth + the Unity Gateway, then discover the available models. ──
    if cli_custom_oauth:
        pass  # The dedicated profile was authenticated above.
    elif use_pat:
        if not profile:
            raise RuntimeError(
                "--use-pat requires a Databricks CLI profile. Pass one via `--profile <name>`."
            )
        pat = resolve_pat_token(profile)
        if not pat:
            raise RuntimeError(
                f"--use-pat: profile '{profile}' has no personal access token in "
                "~/.databrickscfg (its auth_type must be `pat`). Add a `token = <PAT>` "
                f"entry under [{profile}], or re-run without --use-pat to use OAuth."
            )
        # Export the PAT for this process and launched agent subprocesses so
        # every token fetch takes the static-bearer path. ensure_pat_bearer
        # keeps a non-empty pre-set bearer (CI escape hatch) but treats an
        # empty one as absent, so it never shadows the PAT. Pass the validated
        # token to avoid re-reading ~/.databrickscfg.
        ensure_pat_bearer(profile, pat)
        ensure_databricks_auth(workspace, profile, **login_kwargs)
    elif force_login and not external_bearer_configured():
        run_databricks_login(workspace, profile, **login_kwargs)
    else:
        ensure_databricks_auth(workspace, profile, **login_kwargs)
    # After login the profile exists in ~/.databrickscfg, so a host->profile
    # lookup is reliable even when it returned nothing above.
    if profile is None:
        profile = _find_profile_name(workspace, workspace_id)
        if profile:
            state["profile"] = profile
    if use_pat and not cli_custom_oauth:
        auth_mode = "pat"
    elif external_bearer_configured():
        auth_mode = "external_bearer"
    elif cli_custom_oauth:
        auth_mode = "custom_oauth"
    else:
        auth_mode = "cli"
    oauth_verification = (
        {
            "client_id": cli_custom_oauth["client_id"],
            "scopes": sorted(cli_custom_oauth["scopes"]),
            "redirect_url": cli_custom_oauth["redirect_url"],
            "profile": cli_custom_oauth.get("profile"),
        }
        if cli_custom_oauth
        else None
    )
    want_claude = (
        fetch_all
        or "claude" in tools
        or "opencode" in tools
        or "kilo" in tools
        or "copilot" in tools
        or "pi" in tools
    )
    search_model_required = want_claude and (not skip_model_discovery or require_web_search_model)
    cacheable_auth = auth_mode in ("cli", "custom_oauth")
    verification = state.get(GATEWAY_VERIFICATION_STATE_KEY)
    if not isinstance(verification, dict):
        verification = {}
    verified_at = verification.get("at")
    gateway_verified = (
        allow_cached_gateway_verification
        and cacheable_auth
        and skip_model_discovery
        and previous_key == key
        and isinstance(verified_at, int | float)
        and 0 <= time.time() - verified_at < GATEWAY_VERIFICATION_TTL_SECONDS
        and (verification.get("profile"), verification.get("auth"), verification.get("version"))
        == (profile, auth_mode, ug_version())
        and verification.get("custom_oauth") == oauth_verification
        and not (search_model_required and not state.get("web_search_model"))
    )

    def clear_saved_gateway_verification() -> None:
        state.pop(GATEWAY_VERIFICATION_STATE_KEY, None)
        if previous_key == key and GATEWAY_VERIFICATION_STATE_KEY in prior_state:
            prior_state.pop(GATEWAY_VERIFICATION_STATE_KEY)
            save_state(prior_state)

    with (
        nullcontext()
        if gateway_verified and cli_custom_oauth
        else spinner("Authenticating..." if gateway_verified else "Verifying Unity Gateway...")
    ):
        if not cli_custom_oauth:
            token = get_databricks_token(workspace, profile)
        # The listing is independent of the probe, so overlap the two round trips. The probe still
        # gates the launch; its failure abandons the listing rather than waiting for it.
        needs_web_search_model = search_model_required and not gateway_verified
        needs_model_listing = not skip_model_discovery or needs_web_search_model
        model_services_discovery = (
            _start_in_background(discover_model_services, workspace, token)
            if needs_model_listing
            else None
        )
        model_service_probe = None
        if not gateway_verified:
            try:
                model_service_probe = probe_unity_gateway_capabilities(workspace, token)
            except Exception:
                clear_saved_gateway_verification()
                raise
    if model_service_probe is not None:
        if model_service_probe.resource_available:
            print_success("Unity Gateway connected")
            if cacheable_auth:
                state[GATEWAY_VERIFICATION_STATE_KEY] = {
                    "at": time.time(),
                    "profile": profile,
                    "auth": auth_mode,
                    "custom_oauth": oauth_verification,
                    "version": ug_version(),
                }
        else:
            clear_saved_gateway_verification()
            print_warning(f"Model service: {model_service_probe.detail}")

    want_gemini = (
        fetch_all
        or "gemini" in tools
        or "opencode" in tools
        or "kilo" in tools
        or "pi" in tools
        or "antigravity" in tools
    )
    # Claude's web-search server also needs a Responses-capable model, and OpenCode and Kilo
    # list the GPT models.
    want_codex = (
        fetch_all
        or "codex" in tools
        or "claude" in tools
        or "copilot" in tools
        or "pi" in tools
        or "opencode" in tools
        or "kilo" in tools
    )
    # Codex smart routing can select OSS models such as GLM, so a Codex-only
    # configure must persist that discovered family too.
    want_oss = (
        fetch_all or "opencode" in tools or "kilo" in tools or "codex" in tools or "pi" in tools
    )
    want_copilot = fetch_all or "copilot" in tools
    want_antigravity = fetch_all or "antigravity" in tools

    claude_reason: str | None = None
    gemini_reason: str | None = None
    codex_reason: str | None = None
    oss_reason: str | None = None
    copilot_reason: str | None = None
    copilot_models: list[copilot_agent.CopilotModel] | None = None
    claude_models = {}
    gemini_models = []
    codex_models = []
    oss_models = []
    opencode_models: dict[str, list[str]] = {}
    web_search_model: str | None = None
    if skip_model_discovery:
        # The agent uses its provider, but web search needs a hosted model. Prefer UC IDs
        # so gateway-only models do not inherit legacy serving-endpoint names.
        if needs_web_search_model:
            with spinner("Fetching available models..."):
                assert model_services_discovery is not None
                _, ws_models, _, _, _ = model_services_discovery.result()
            web_search_model = _select_web_search_model(ws_models, workspace, token)
    else:
        # UC-first, best-effort: one UC model-services call yields all families
        # as `system.ai.<model-name>` ids, bucketed by name. If a family comes
        # back empty (workspace without UC model-services, or the listing
        # failed), fall back to the per-family Unity Gateway listing for that
        # family only.
        assert model_services_discovery is not None
        with spinner("Fetching available models..."):
            ms_claude, ms_codex, ms_gemini, ms_oss, ms_reason = model_services_discovery.result()
            if want_claude:
                claude_models, claude_reason = ms_claude, ms_reason
                if not claude_models:
                    claude_models, claude_reason = discover_claude_models(workspace, token)
            if want_gemini:
                gemini_models, gemini_reason = ms_gemini, ms_reason
                if not gemini_models:
                    gemini_models, gemini_reason = discover_gemini_models(workspace, token)
            if want_codex:
                codex_models, codex_reason = ms_codex, ms_reason
                if not codex_models:
                    codex_models, codex_reason = discover_codex_models(workspace, token)
            if want_oss:
                oss_models, oss_reason = ms_oss, ms_reason
            if want_copilot:
                copilot_models = copilot_agent.catalog_from_listings(
                    cached_model_service_entries(workspace, token),
                    [*claude_models.values(), *codex_models],
                    list_anthropic_model_catalog(workspace, token),
                )
                copilot_reason = ms_reason or claude_reason or codex_reason
        listed_models = _listed_agent_models(workspace, token)
        opencode_models = opencode_family.discovered_models(
            claude_models, codex_models, gemini_models, oss_models, listed_models
        )

    if skip_model_discovery:
        # Don't clobber any previously-discovered Databricks model lists; provider
        # mode just doesn't refresh or use them. Persist the web-search model so
        # claude's web_search MCP keeps working through the normal gateway.
        if web_search_model:
            state["web_search_model"] = web_search_model
    else:
        if want_claude:
            state["claude_models"] = claude_models
        if want_gemini:
            state["gemini_models"] = gemini_models
        if want_codex:
            state["codex_models"] = codex_models
        if want_claude:
            web_search_model = claude_agent.select_web_search_model(codex_models)
            if web_search_model:
                state["web_search_model"] = web_search_model
        if want_oss:
            state["oss_models"] = oss_models
        listed = cached_model_service_entries(workspace, token) if want_antigravity else None
        if listed is not None:
            state[antigravity_agent.LISTED_MODELS_STATE_KEY] = (
                antigravity_agent.listed_models_state(listed)
            )
        elif want_antigravity and state.get(antigravity_agent.LISTED_MODELS_STATE_KEY):
            print_warning(
                f"Antigravity model discovery failed ({escape(str(ms_reason))}); "
                "using the non-Gemini models found last time."
            )
        if want_copilot and copilot_models is not None:
            state[copilot_agent.CATALOG_STATE_KEY] = copilot_agent.catalog_state(copilot_models)
        elif want_copilot and state.get(copilot_agent.CATALOG_STATE_KEY):
            print_warning(
                f"Copilot model discovery failed ({escape(str(copilot_reason))}); "
                "using the models found last time."
            )
        if fetch_all or "opencode" in tools or "kilo" in tools:
            # Kilo is an OpenCode fork and consumes the same discovered view.
            state["opencode_models"] = opencode_models
    save_state(state)
    # Scrub MCP entries that ucode wrote for the previous workspace so the new
    # workspace's agent configs aren't stale.
    _purge_after_workspace_switch(state, workspace, previous_key, key)
    # Diagnostic reasons are transient — attach after save_state so they don't
    # land on disk but are available to the caller for this run.
    state["_discovery_reasons"] = {
        "claude": claude_reason,
        "gemini": gemini_reason,
        "codex": codex_reason,
        "oss": oss_reason,
        "copilot": copilot_reason,
    }
    return state


def _configure_shared_workspace_states(
    workspaces: list[tuple[str, str | None]],
    tools: list[str] | None,
    *,
    force_login: bool,
    use_pat: bool = False,
    databricks_ai_tools_enabled: bool | None = None,
    custom_oauth: CustomOAuthConfig | None = None,
    clear_custom_oauth: bool = False,
    claude_server_side_web_search: bool | None = None,
) -> list[dict]:
    if len(workspaces) != 1:
        raise RuntimeError(f"Expected exactly one workspace, got {len(workspaces)}.")
    states: list[dict] = []
    for workspace, profile in workspaces:
        custom_oauth_kwargs = {"custom_oauth": custom_oauth} if custom_oauth is not None else {}
        if clear_custom_oauth:
            custom_oauth_kwargs["clear_custom_oauth"] = True
        optional_kwargs = (
            {"claude_server_side_web_search": claude_server_side_web_search}
            if claude_server_side_web_search is not None
            else {}
        )
        states.append(
            configure_shared_state(
                workspace,
                profile=profile,
                tools=tools,
                force_login=force_login,
                use_pat=use_pat,
                databricks_ai_tools_enabled=databricks_ai_tools_enabled,
                **custom_oauth_kwargs,
                **optional_kwargs,
            )
        )
    return states


_PROVIDER_TOOLS = ("claude", "codex", "gemini", AGENT_COPILOT, *PROVIDER_MODELS_TOOLS)


def _reject_unsupported_model_source(
    tools: list[str], *, model_location: str | None, provider: str | None
) -> None:
    """Reject ``--model-location`` / ``--provider`` for agents that can't use that source.

    Checked before any install or login, so a bad combination fails fast.
    """
    if model_location is None and provider is None:
        return
    flag = "--model-location" if model_location is not None else "--provider"
    supported = MODEL_LOCATION_TOOLS if model_location is not None else _PROVIDER_TOOLS
    unsupported = [tool for tool in tools if tool not in supported]
    if unsupported or not tools:
        names = ", ".join(
            TOOL_SPECS[tool]["display"] if tool in TOOL_SPECS else tool.title()
            for tool in unsupported
        )
        allowed = ", ".join(TOOL_SPECS[tool]["display"] for tool in supported)
        raise RuntimeError(
            f"`{flag}` isn't supported for {names or 'the selected agents'}. Supported: {allowed}."
        )


def _check_copilot_model_source(
    state: dict, *, model_location: str | None, provider: str | None
) -> None:
    """Resolve the Copilot source the way `ug copilot` will, before anything is written or saved.

    A bad source fails here instead of leaving Copilot configured and the source unsaved. A seat
    relay registers no models, so only its service is checked.
    """
    if provider is not None:
        if not copilot_agent.uses_seat_relay(state, provider):
            copilot_agent.provider_service_catalog(state, provider, None)
    elif model_location is not None:
        copilot_agent.location_catalog(state, model_location)


def _reject_managed_model_source(
    managed: dict | None, *, model_location: str | None, provider: str | None
) -> None:
    """Reject source flags when the managed config enables agents, so it controls the source.

    A managed config that enables no agents leaves the developer's own setup in charge, on both
    the ``--agent`` and ``--agents`` paths.
    """
    _reject_managed_launch_source_options(
        managed if managed_enabled_tools(managed or {}) else None,
        provider=provider,
        parent_schema=model_location,
    )


def _save_headless_model_source(
    state: dict, tools: list[str], *, model_location: str | None, provider: str | None
) -> dict:
    """Persist ``--model-location`` / ``--provider`` for agents that just configured with it.

    Saved only after a successful configure, so a source that fails to resolve never replaces
    one that works. Each choice clears the other source, as the interactive picker does.
    """
    if (model_location is None and provider is None) or not tools:
        return state
    for tool in tools:
        state = set_provider_service(state, tool, provider)
        state = set_model_location(state, tool, model_location)
    save_state(state)
    return state


def _mdm_spec_upgrade_guidance(reason: str) -> str:
    base = reason.removesuffix("`ug upgrade`.").rstrip(" ;.")
    return (
        f"{base}. Update the provisioning script's `UG_REF` (macOS/Linux) or `-UgRef` "
        "(Windows) to a release that supports this spec_version, then redeploy."
    )


def _restore_selection_after_incompatible_spec(
    state: dict, previous_workspace: str | None
) -> str | None:
    """Return the selection to the installed policy, or the previous workspace if none exists."""
    if installed := _keep_installed_workspace_selected(state):
        return installed
    selected = state_workspace_key(state) or state["workspace"]
    if previous_workspace and previous_workspace != selected:
        set_current_workspace(previous_workspace)
        return previous_workspace
    return None


def _refresh_configured_policy(
    state: dict, previous_workspace: str | None = None
) -> ManagedConfigResult:
    """Read and install the workspace policy for an explicit configure.

    Configure saves the selected workspace before the policy step. When that step cannot switch the
    machine (no administrator access), the machine stays managed for its installed workspace, so put
    the saved selection back on it: launches keep working there, and the error explains the switch.
    """
    try:
        return refresh_managed_config(state, force_refresh=True, fail_on_incompatible_spec=True)
    except ManagedPolicySpecIncompatible as exc:
        reason = _mdm_spec_upgrade_guidance(str(exc)) if mdm_os_requested() else str(exc)
        if installed := _restore_selection_after_incompatible_spec(state, previous_workspace):
            raise ManagedPolicySpecIncompatible(
                f"{reason} Your selection stays on {installed}."
            ) from exc
        raise ManagedPolicySpecIncompatible(reason) from exc
    except ManagedPolicyInstallDenied:
        _keep_installed_workspace_selected(state)
        raise


def _keep_installed_workspace_selected(state: dict) -> str | None:
    """Put the saved selection back on the machine's installed workspace when it differs.

    Returns that installed workspace, or None when the selection already matches or none exists.
    """
    installed = managed_state_workspace()
    selected = state_workspace_key(state) or state["workspace"]
    if not installed or normalize_workspace_url(installed) == normalize_workspace_url(selected):
        return None
    set_current_workspace(normalize_workspace_url(installed))
    return installed


def _read_policy_for_other_agent(
    state: dict, previous_workspace: str | None = None
) -> ManagedConfigResult:
    """Read the policy for an agent other than Claude and Codex, which never installs it.

    Such a configure cannot switch the machine's workspace, so on a machine managed for another
    workspace it keeps the saved selection there and fails before writing the agent's config.
    """
    installed = _keep_installed_workspace_selected(state)
    if installed:
        raise RuntimeError(
            f"This machine is managed for {installed}, so it cannot be configured for "
            f"{state['workspace']}. Your selection stays on {installed}. Run "
            f"`ug configure --workspace {state['workspace']}` from a terminal where you can use sudo "
            "to switch the machine, or ask your IT team or an administrator."
        )
    # --user applies the latest policy. --global applies the installed cache after a live
    # compatibility check, so agent settings stay aligned with the machine policy. Explicit
    # configure must not report success with stale policy when the server's spec advances;
    # launches can still fall back to the installed cache until ug is upgraded.
    try:
        return refresh_managed_config(
            state,
            force_refresh=config_scope() == "user",
            fail_on_incompatible_spec=True,
        )
    except ManagedPolicySpecIncompatible as exc:
        if restored := _restore_selection_after_incompatible_spec(state, previous_workspace):
            raise ManagedPolicySpecIncompatible(
                f"{exc} Your selection stays on {restored}."
            ) from exc
        raise


def _launch_workspace_state(workspace: str | None) -> dict:
    """Load launch state on the machine's installed workspace, refusing another `--workspace`.

    Adopts the installed workspace when none is saved, so a fresh user launches it directly. A
    saved selection of another workspace is stale (the machine was switched since this user last
    configured), so it is replaced and the agent set up again, as if nothing were saved.
    """
    state = load_state()
    saved = state_workspace_key(state)
    prior_key = saved
    requested = resolve_workspace(workspace) if workspace else None
    if requested and requested == state.get("workspace"):
        # The bare host of a multi-workspace host keeps its saved workspace.
        requested = saved
    switched = stale_saved_workspace(requested, saved)
    stale = switched is not None
    if switched and saved:
        print_note(stale_selection_note(switched, saved))
    if stale:
        saved = None
    # The flag wins over the saved selection; it is refused if it isn't the installed one.
    target = managed_launch_workspace(requested or saved)
    # An explicit --workspace always saves the selection, as on main.
    if target and (requested or not saved or normalize_workspace_url(saved) != target):
        if prior_key and normalize_workspace_url(prior_key) != target:
            seed_user_mcp_delivery(prior_key, state.get("managed_mcp_servers") or [])
        set_current_workspace(target)
        state = load_state()
        if state_workspace_key(state) != target:
            # A dry run saves nothing, so carry the workspace for this run.
            host, workspace_id = split_workspace_key(target)
            state = {**state, "workspace": host}
            state.pop(MANAGED_MODEL_SOURCE_EXPANSIONS_STATE_KEY, None)
            if workspace_id:
                state["workspace_id"] = workspace_id
            else:
                state.pop("workspace_id", None)
    if stale:
        # Rewrite this user's agent settings for the new workspace, as a first launch does.
        state.pop("available_tools", None)
    return state


def _expand_managed_model_sources(
    managed: dict,
    state: dict,
    tool: str,
    *,
    fallbacks: dict[str, list[str]] | None = None,
) -> tuple[dict, dict[str, list[str]]]:
    return expand_managed_model_sources(
        managed,
        tool,
        state["workspace"],
        lambda: get_databricks_token(state["workspace"], state_cli_profile(state)),
        fallbacks=fallbacks,
    )


# The agents whose `ug configure --agent` reads and installs the policy and applies its MCP and skills.
_FRESH_POLICY_AGENTS = ("claude", "codex", "copilot")


def _preserve_sessions_summary_line() -> str | None:
    skips = preserve_sessions_skips()
    if not skips:
        return None
    targets = ", ".join(target for _, target in skips)
    return (
        f"[bold]Deferred (--preserve-sessions):[/bold] [yellow]{escape(targets)} "
        "(re-run `ug configure` without --preserve-sessions to apply)[/yellow]"
    )


def _setup_single_agent(
    workspace_entries: list[tuple[str, str | None]],
    tool: str,
    *,
    apply_managed: bool,
    use_pat: bool = False,
    databricks_ai_tools_enabled: bool | None = None,
    custom_oauth: CustomOAuthConfig | None = None,
    model_location: str | None = None,
    provider: str | None = None,
    claude_server_side_web_search: bool | None = None,
) -> dict:
    """Log in, discover the agent's models, and write its config, then print the summary.

    With ``apply_managed`` the workspace's managed config governs claude/codex/copilot (the
    ``ug configure --agent`` path: admin-enabled applies the admin config, a disabled agent is
    rejected). ``ug agents add`` passes ``apply_managed=False`` to set up a self-managed agent
    standalone, independent of the managed config.

    ``model_location`` (``<catalog>.<schema>``) and ``provider`` (``<catalog>.<schema>.<name>``)
    are the headless equivalents of the interactive model-source picker. When set, the choice is
    persisted to state for later launches once the agent configures; a managed config that enables
    agents rejects them (see :func:`_reject_managed_model_source`).
    """
    previous_workspace = state_workspace_key(load_state())
    states = _configure_shared_workspace_states(
        workspace_entries,
        [tool],
        force_login=True,
        use_pat=use_pat,
        databricks_ai_tools_enabled=databricks_ai_tools_enabled,
        custom_oauth=custom_oauth,
        clear_custom_oauth=custom_oauth is None,
        claude_server_side_web_search=claude_server_side_web_search,
    )
    state = states[0]
    parent_schema = None
    managed = None
    live_expansions: dict[str, list[str]] | None = None
    if apply_managed and tool in _FRESH_POLICY_AGENTS:
        # Explicit configure always reads the workspace policy fresh, so it can install it.
        managed, _ = _refresh_configured_policy(state, previous_workspace)
    elif apply_managed:
        # Other agents only read the policy; they never install it.
        managed, _ = _read_policy_for_other_agent(state, previous_workspace)
    if apply_managed and tool in MODEL_LOCATION_TOOLS:
        _reject_disabled_agent(managed, tool)
        if managed is not None:
            managed, live_expansions = _expand_managed_model_sources(managed, state, tool)
            state = resolve_state(managed, state, tool)
            if not managed_provider_service(managed, tool):
                parent_schema = managed_unity_catalog_location(managed, tool)
    elif (
        apply_managed
        and managed is not None
        and (
            tool in PROVIDER_BUCKET_TOOLS
            or (tool in PROVIDER_MODELS_TOOLS and managed_provider_service(managed, tool))
        )
    ):
        # Kilo and OpenCode's machine-wide allow-lists and provider buckets come from the resolved
        # managed state. Skipping this would hand the writer no list, and the write would withdraw
        # the allow-list an earlier bare configure installed. Pi takes the admin's provider service
        # from it.
        managed, live_expansions = _expand_managed_model_sources(managed, state, tool)
        state = resolve_state(managed, state, tool)
    _reject_managed_model_source(managed, model_location=model_location, provider=provider)
    if model_location is not None or provider is not None:
        # The flag names this agent's source outright.
        parent_schema = model_location
    if tool == AGENT_COPILOT:
        _check_copilot_model_source(state, model_location=model_location, provider=provider)
    if apply_managed and tool in _FRESH_POLICY_AGENTS:
        # Under `--user` the MCP sync below reaches only this agent's managed file, so only this
        # agent's managed file can refuse here.
        refuse_user_scope_over_managed_files(
            [tool] if tool in managed_enabled_tools(managed or {}) else []
        )
        # After every check above that can still refuse the run: the note says it is applying.
        note_user_scope_over_managed_config(state.get("workspace"), managed, tools=[tool])
    state = configure_single_tool(
        tool, state, parent_schema=parent_schema, provider=provider, with_vscode=True
    )
    if live_expansions is not None:
        set_managed_model_source_expansions(state, tool, live_expansions)
        persisted = dict(state)
        persisted.pop("last_configured_tools", None)
        save_state(persisted)
    state = _save_headless_model_source(
        state, [tool], model_location=model_location, provider=provider
    )
    if apply_managed and not managed_enabled_tools(managed or {}):
        state = _record_unmanaged_configured_agents(state, [tool])
    if apply_managed and tool == "claude":
        from ucode.agents.desktop.setup import configure_claude_desktop

        configure_claude_desktop(state, parent_schema=parent_schema)
    if apply_managed and tool in _FRESH_POLICY_AGENTS and not is_dry_run():
        synced = _user_scope_sync_agents(managed, [tool])
        resolved_mcps = _configure_managed_mcp_servers(
            managed, **({"selected_agents": synced} if synced is not None else {})
        )
        skills_configured = _configure_managed_skills(managed)
        _restore_mcp_after_workspace_switch(previous_workspace, state)
        if tool == "claude" and resolved_mcps is not None:
            _sync_claude_cowork_plugin(
                state, managed_mcp_servers=resolved_mcps, sync_cowork=skills_configured
            )
    else:
        _restore_mcp_after_workspace_switch(previous_workspace, state)
    managed_refreshed = apply_managed and tool in _FRESH_POLICY_AGENTS
    install_databricks_ai_tools_for_agents([tool], state, force_refresh=not managed_refreshed)
    provider_summary = "Databricks" if parent_schema else _provider_summary(tool, state)
    panel_lines = [
        f"[bold]Workspace:[/bold] [cyan]{state['workspace']}[/cyan]",
        f"[bold]{_summary_label(tool)}:[/bold] [green]configured[/green] "
        f"[dim](Provider: {provider_summary})[/dim]",
    ]
    if deferred_line := _preserve_sessions_summary_line():
        panel_lines.append(deferred_line)
    console.print(
        Panel(
            "\n".join(panel_lines),
            title="Configuration Complete",
            style="green",
            expand=False,
        )
    )
    return state


def _purge_after_workspace_switch(
    state: dict, workspace: str, previous_key: str | None, key: str
) -> None:
    """Remove per-user MCP entries ucode wrote for another workspace after a workspace switch.

    ``ug configure --global`` leaves per-user entries alone, so it records the switch instead, and
    the next run without --global purges and restores them even though it sees no switch.
    """
    switched = bool(previous_key and previous_key != key)
    if machine_wide_only():
        if switched:
            set_user_mcp_reconcile_pending(True)
        return
    if switched or user_mcp_reconcile_pending():
        purge_cross_workspace_mcp_residue(state, workspace)


def _restore_mcp_after_workspace_switch(previous_workspace: str | None, state: dict) -> None:
    """Put the selected workspace's saved MCP entries back in global agent configs.

    Also runs when an earlier ``ug configure --global`` switched workspace without doing so.
    """
    if machine_wide_only():
        # Those entries live in per-user agent settings; `_purge_after_workspace_switch` defers them.
        return
    if is_dry_run():
        return
    if previous_workspace != state_workspace_key(state) or user_mcp_reconcile_pending():
        # Managed reconciliation updates the persisted state, not the configure snapshot.
        # Its freshly delivered names must take precedence over saved user selections.
        restore_workspace_mcp_servers(load_state(), set(MCP_CLIENTS))
        set_user_mcp_reconcile_pending(False)


def _record_unmanaged_configured_agents(state: dict, tools: list[str]) -> dict:
    """With no managed agent list, every agent the developer configures is theirs to manage, so
    record it as self-managed (shown by ``ug agents list``, kept if an admin later omits it)."""
    added = [tool for tool in tools if not is_self_managed(state, tool)]
    if not added or is_dry_run():
        return state
    for tool in added:
        add_self_managed_agent(state, tool)
    save_state(state)
    return state


def _provider_summary(tool: str, state: dict) -> str:
    """Short label for the Configuration Complete box: 'Databricks' when no
    Model Provider Service is configured, otherwise the external provider type
    backing this tool (claude routes to Anthropic, codex to OpenAI)."""
    return _source_summary(tool, get_provider_service(state, tool), get_model_location(state, tool))


def _source_summary(tool: str, provider: str | None, location: str | None) -> str:
    if not provider:
        return f"Databricks, {location}" if location else "Databricks"
    return {"claude": "Anthropic", "codex": "OpenAI"}.get(tool, "Model Provider Service")


def _maybe_select_provider_service(tool: str, state: dict) -> dict:
    """Interactively let the user pick where an agent gets its models — Databricks hosted
    (``system.ai``), a Model Provider Service, or a custom Unity Catalog model location — and
    persist (or clear) the choice.

    No-op for tools that support neither. Only ``MODEL_LOCATION_TOOLS`` have a custom location. Falls
    back to Databricks when no matching provider services are found or the listing fails and no
    custom location is offered.
    """
    if tool not in (*_PROVIDER_TOOLS, "antigravity"):
        return state
    display = TOOL_SPECS[tool]["display"]

    def _use_databricks() -> dict:
        new_state = set_provider_service(state, tool, None)
        set_model_location(new_state, tool, None)
        save_state(new_state)
        return new_state

    # Probe first so we only offer the picker when it's actually usable. The
    # interactive path always reaches here, so explain any fallback rather than
    # silently dropping back to Databricks.
    token = get_databricks_token(state["workspace"], state_cli_profile(state))
    with spinner("Checking for model provider services..."):
        choices, reason = tool_provider_service_choices(tool, state["workspace"], token)
    offers_location = tool in MODEL_LOCATION_TOOLS
    if reason is not None:
        # Most workspaces don't have the feature enabled — that's the common case,
        # so skip the provider choice silently. Only surface unexpected failures.
        if not is_model_provider_feature_unavailable(reason):
            print_warning(f"Could not list model provider services: {reason}")
            if not offers_location:
                print_note("Falling back to Databricks models.")
        choices = []
    elif not choices and not offers_location:
        # Feature is on but no service matches this tool's provider type.
        print_note(f"Using Databricks models for {display}.")
    if not choices and not offers_location:
        return _use_databricks()

    options = [("databricks", "Databricks Hosted")]
    if choices:
        options.append(("mps", "External Models"))
    if offers_location:
        options.append(("location", "Custom Model Location"))
    choice = prompt_for_selection(f"How should {display} get its models?", options)
    if choice is None:
        raise KeyboardInterrupt
    if choice == "databricks":
        return _use_databricks()

    if choice == "location":
        location = _prompt_for_model_location()
        state = set_provider_service(state, tool, None)
        state = set_model_location(state, tool, location)
        save_state(state)
        print_success(f"{display} will discover models in {location}")
        return state

    selected = prompt_for_selection("Select a model provider service:", choices)
    if selected is None:
        raise KeyboardInterrupt
    state = set_model_location(state, tool, None)
    state = set_provider_service(state, tool, selected)
    save_state(state)
    if tool == "antigravity":
        state = _prompt_allow_all_provider_model(tool, state, selected, token)
    print_success(f"{display} will route through {selected}")
    return state


def _prompt_allow_all_provider_model(tool: str, state: dict, provider: str, token: str) -> dict:
    """Ask which model to start on when ``provider`` serves any model but declares none.

    Antigravity names a concrete model in every request, and `ug configure` has no `--model`, so
    an allow-all service without declared targets would otherwise leave nothing to pin."""
    service, error = resolve_provider_service(tool, provider, state["workspace"], token)
    if error or service is None or not service.get("allow_all_targets") or service.get("targets"):
        return state
    model = prompt_for_text(
        f"Model for {TOOL_SPECS[tool]['display']} to start on (any model {provider} serves)",
        required=True,
    )
    if model is None:
        raise KeyboardInterrupt
    state[antigravity_agent.PROVIDER_MODEL_STATE_KEY] = model.strip()
    save_state(state)
    return state


def _prompt_for_model_location() -> str:
    """Ask for a ``<catalog>.<schema>`` until a valid one is entered."""
    while True:
        location = prompt_for_text(
            "Model location (<catalog>.<schema>, e.g. main.default)", required=True
        )
        if location is None:
            raise KeyboardInterrupt
        if is_valid_catalog_schema(location):
            return location
        print_err("Model location must be `<catalog>.<schema>`.")


PUBLISHED_AGENT_CONFIG_NOTE = (
    "This machine's machine-wide settings come from your workspace's published agent configuration."
)


def _partition_selected_tools(
    selected_tools: list[str], available_tools: list[str]
) -> tuple[list[str], list[str]]:
    available = set(available_tools)
    return (
        [tool for tool in selected_tools if tool in available],
        [tool for tool in selected_tools if tool not in available],
    )


def configure_workspace_command(
    tool: str | None = None,
    selected_tools: list[str] | None = None,
    workspaces: list[tuple[str, str | None]] | None = None,
    *,
    use_pat: bool = False,
    databricks_ai_tools_enabled: bool | None = None,
    custom_oauth: CustomOAuthConfig | None = None,
    offer_optional_setup: bool = False,
    model_location: str | None = None,
    provider: str | None = None,
    claude_server_side_web_search: bool | None = None,
    genie_client: bool = False,
    cursor_client: bool = False,
) -> int:
    """Configure a workspace while sharing one lazy privileged settings session.

    Agent setup and managed MCP reconciliation can update the same machine-wide Claude/Codex
    files at different points in the flow. Keeping one command-scoped worker means every changed
    file is handled under the same sudo authentication; a no-op configure never starts it.
    """
    with managed_write_session():
        return _configure_workspace_command(
            tool,
            selected_tools,
            workspaces,
            use_pat=use_pat,
            databricks_ai_tools_enabled=databricks_ai_tools_enabled,
            custom_oauth=custom_oauth,
            offer_optional_setup=offer_optional_setup,
            model_location=model_location,
            provider=provider,
            claude_server_side_web_search=claude_server_side_web_search,
            **({"genie_client": True} if genie_client else {}),
            **({"cursor_client": True} if cursor_client else {}),
        )


def _configure_workspace_command(
    tool: str | None = None,
    selected_tools: list[str] | None = None,
    workspaces: list[tuple[str, str | None]] | None = None,
    *,
    use_pat: bool = False,
    databricks_ai_tools_enabled: bool | None = None,
    custom_oauth: CustomOAuthConfig | None = None,
    offer_optional_setup: bool = False,
    model_location: str | None = None,
    provider: str | None = None,
    claude_server_side_web_search: bool | None = None,
    genie_client: bool = False,
    cursor_client: bool = False,
) -> int:
    if tool is not None and selected_tools is not None:
        raise RuntimeError("Use either --agent or --agents, not both.")
    if published_agent_config_used():
        print_note(PUBLISHED_AGENT_CONFIG_NOTE)
    refuse_user_scope_over_managed_files([tool] if tool else selected_tools or [])

    # The Databricks-vs-Model-Provider-Service picker is shown only on the fully
    # interactive path (`ug configure` with no --agent/--agents). Naming agents
    # explicitly signals the non-interactive flow, which stays on Databricks.
    offer_provider = tool is None and selected_tools is None

    workspace_entries = workspaces or [_prompt_for_configuration(tool)]
    previous_workspace = state_workspace_key(load_state())

    if tool is not None:
        _setup_single_agent(
            workspace_entries,
            tool,
            apply_managed=True,
            use_pat=use_pat,
            databricks_ai_tools_enabled=databricks_ai_tools_enabled,
            custom_oauth=custom_oauth,
            model_location=model_location,
            provider=provider,
            claude_server_side_web_search=claude_server_side_web_search,
        )
        return 0

    states = _configure_shared_workspace_states(
        workspace_entries,
        selected_tools,
        force_login=True,
        use_pat=use_pat,
        databricks_ai_tools_enabled=databricks_ai_tools_enabled,
        custom_oauth=custom_oauth,
        clear_custom_oauth=custom_oauth is None,
        claude_server_side_web_search=claude_server_side_web_search,
    )
    state = states[0]
    save_state(state)

    # A published managed config means the admin dictates the available agents: configure every
    # enabled agent when `--agents` is omitted, or only the requested subset when `--agents` is set.
    # Configure always reads fresh so it never applies a config the admin has since changed.
    managed, _ = _refresh_configured_policy(state, previous_workspace)
    managed_tools = managed_enabled_tools(managed) if managed is not None else []
    # The MCP sync below reaches the managed file of every agent it is given, so under `--user`
    # only the requested subset's files can refuse. Before the Genie registration, so nothing is
    # written when one of them refuses.
    synced = _user_scope_sync_agents(managed, selected_tools)
    refuse_user_scope_over_managed_files(
        [enabled for enabled in managed_tools if synced is None or enabled in synced]
    )
    extra_mcp_agents = ({AGENT_GENIE} if genie_client else set()) | (
        {"cursor"} if cursor_client else set()
    )
    if genie_client:
        from ucode.agents import genie

        genie.register_setup()
    if extra_mcp_agents:
        state["mcp_clients"] = sorted(set(state.get("mcp_clients") or []) | extra_mcp_agents)
        save_state(state)
    if "kilo" not in managed_tools:
        _withdraw_kilo_native_config()
    if "opencode" not in managed_tools:
        _withdraw_opencode_native_config()
    if managed is not None and managed_tools:
        _reject_managed_model_source(managed, model_location=model_location, provider=provider)
        if selected_tools is not None:
            managed_tools, unavailable_tools = _partition_selected_tools(
                selected_tools, managed_tools
            )
            if unavailable_tools:
                displays = ", ".join(TOOL_SPECS[tool]["display"] for tool in unavailable_tools)
                print_warning(
                    f"Skipping agent(s) not enabled by the workspace's published configuration: "
                    f"{displays}."
                )
            if not managed_tools:
                if not is_dry_run():
                    _configure_managed_mcp_servers(
                        managed,
                        **({"extra_agents": extra_mcp_agents} if extra_mcp_agents else {}),
                        **({"selected_agents": synced} if synced is not None else {}),
                    )
                    _configure_managed_skills(managed)
                    _restore_mcp_after_workspace_switch(previous_workspace, state)
                # The syncs just applied the config's MCP servers and skills to this user, so the
                # note runs here too; no agent was configured, so no native settings are named.
                note_user_scope_over_managed_config(state.get("workspace"), managed, tools=[])
                print_note("No coding agents selected — nothing to configure.")
                return 0
        # After every refusal that can still stop the run: the note says "applying", so it must
        # not print and then fail. `managed_tools` is the partitioned set this run configures.
        note_user_scope_over_managed_config(state.get("workspace"), managed, tools=managed_tools)
        native_failed: list[str] = []
        if machine_wide_only():
            # Kilo and OpenCode's only machine-wide files are the admin's native config and model
            # allow-list; their per-user configs stay untouched under --global.
            if "kilo" in managed_tools:
                managed_tools = [tool for tool in managed_tools if tool != "kilo"]
                if not _apply_kilo_native_config_machine_wide(managed, state):
                    native_failed.append("kilo")
            if "opencode" in managed_tools:
                managed_tools = [tool for tool in managed_tools if tool != "opencode"]
                if not _apply_opencode_native_config_machine_wide(managed, state):
                    native_failed.append("opencode")
        managed_tools = _machine_wide_tools(managed_tools)
        if not managed_tools:
            # Only agents with per-user settings remain: nothing more to write.
            _fail_machine_wide_run(native_failed)
            return 0
        enabled_agents = managed.get("enabled_agents")
        summary_managed = (
            {
                **managed,
                "enabled_agents": {tool: enabled_agents[tool] for tool in managed_tools},
            }
            if isinstance(enabled_agents, dict)
            and all(tool in enabled_agents for tool in managed_tools)
            else managed
        )
        configured_tools: list[str] = []
        failed_tools: list[str] = []
        failure_reasons: dict[str, str] = {}
        latest_configured: dict | None = None
        for tool_name in managed_tools:
            try:
                expanded_managed, live_expansions = _expand_managed_model_sources(
                    managed, state, tool_name
                )
            except RuntimeError as exc:
                # One agent's failed wildcard expansion must not stop the others; the run still
                # fails at the end (`_fail_machine_wide_run`), matching other per-tool failures.
                print_warning(str(exc))
                failed_tools.append(tool_name)
                failure_reasons[tool_name] = str(exc)
                continue
            resolved = resolve_state(expanded_managed, state, tool_name)
            parent_schema = (
                managed_unity_catalog_location(managed, tool_name)
                if tool_name in MODEL_LOCATION_TOOLS
                and not managed_provider_service(managed, tool_name)
                else None
            )
            if (
                get_provider_service(resolved, tool_name)
                or parent_schema
                or check_gateway_endpoint(resolved, tool_name)
            ):
                if not install_tool_binary(tool_name, strict=False) and not skip_agent_installs():
                    # Under --skip-installs a missing binary already warned; the settings
                    # files are still written so they're in place when the agent is installed.
                    failure_reasons[tool_name] = "agent installation failed"
                    continue
                configured = configure_selected_tools(
                    resolved,
                    [tool_name],
                    install_ai_tools=not is_dry_run(),
                    parent_schemas={tool_name: parent_schema} if parent_schema else None,
                )
                latest_configured = configured
                # Each iteration resolves from `state` and persists a copy, so carry the
                # accumulated available_tools forward — otherwise the last agent's save drops
                # the earlier ones, and the MCP reconcile below only sees that final agent.
                state["available_tools"] = configured.get("available_tools") or state.get(
                    "available_tools"
                )
                # available_tools is cumulative across runs, so an agent that failed
                # this run may still be in it from a prior success. Trust the per-run
                # signal when present; fall back to "configured" only when it's absent.
                last = configured.get("last_configured_tools")
                if last is None or tool_name in last:
                    configured_tools.append(tool_name)
                    set_managed_model_source_expansions(state, tool_name, live_expansions)
                    if tool_name == "claude":
                        from ucode.agents.desktop.setup import configure_claude_desktop

                        configure_claude_desktop(configured, parent_schema=parent_schema)
                else:
                    failed_tools.append(tool_name)
                    failure_reasons[tool_name] = "agent configuration failed"
            else:
                failure_reasons[tool_name] = "gateway endpoint unavailable"
        if not configured_tools:
            details = "; ".join(
                f"{TOOL_SPECS[name]['display']}: {reason}"
                for name, reason in failure_reasons.items()
            )
            raise RuntimeError(
                "None of the coding agents enabled by your workspace configuration "
                f"are available on this workspace. {details} "
                "Check agent installation and workspace access, then retry."
            )
        # The latest configured copy also contains agent-written state absent from `state`.
        # Save it once with the successful tools' accumulated expansions.
        assert latest_configured is not None
        persisted = dict(latest_configured)
        persisted.pop("last_configured_tools", None)
        if MANAGED_MODEL_SOURCE_EXPANSIONS_STATE_KEY in state:
            persisted[MANAGED_MODEL_SOURCE_EXPANSIONS_STATE_KEY] = state[
                MANAGED_MODEL_SOURCE_EXPANSIONS_STATE_KEY
            ]
        else:
            persisted.pop(MANAGED_MODEL_SOURCE_EXPANSIONS_STATE_KEY, None)
        save_state(persisted)
        registered_mcps: list[str] = []
        if not is_dry_run():
            resolved_mcps = _configure_managed_mcp_servers(
                managed,
                **({"extra_agents": extra_mcp_agents} if extra_mcp_agents else {}),
                **({"selected_agents": synced} if synced is not None else {}),
            )
            skills_configured = _configure_managed_skills(managed)
            _restore_mcp_after_workspace_switch(previous_workspace, state)
            registered_mcps = [
                str(server["name"]) for server in (resolved_mcps or []) if server.get("name")
            ]
            if "claude" in configured_tools and resolved_mcps is not None:
                _sync_claude_cowork_plugin(
                    state, managed_mcp_servers=resolved_mcps, sync_cowork=skills_configured
                )
        _summarize_managed_config(summary_managed, configured_tools, registered_mcps)
        _fail_machine_wide_run([*failed_tools, *native_failed])
        return 0

    available_on_workspace: list[str] = []
    tools_to_check = selected_tools or (
        list(MACHINE_WIDE_TOOLS) if machine_wide_only() else list(TOOL_SPECS)
    )
    # A model location or provider routes through the same gateway without system.ai models, so
    # `configure_single_tool`'s availability check doesn't apply to it; skip it here as well.
    source_flag_set = model_location is not None or provider is not None
    for tool_name in tools_to_check:
        if source_flag_set:
            available_on_workspace.append(tool_name)
            continue
        with spinner(f"Checking {TOOL_SPECS[tool_name]['display']} availability..."):
            if check_gateway_endpoint(state, tool_name):
                available_on_workspace.append(tool_name)

    if not available_on_workspace:
        _print_discovery_diagnostics(state)
        raise RuntimeError("No coding agents are available on this workspace.")

    if selected_tools is None:
        picked = prompt_for_tools([(t, _agent_label(t)) for t in available_on_workspace])
    else:
        picked, unavailable_tools = _partition_selected_tools(
            selected_tools, available_on_workspace
        )
        if unavailable_tools:
            _print_discovery_diagnostics(state)
            displays = ", ".join(
                TOOL_SPECS[tool_name]["display"] for tool_name in unavailable_tools
            )
            print_warning(f"Skipping agent(s) not available on this workspace: {displays}.")

    if not picked:
        print_note("No coding agents selected — nothing to configure.")
        return 0
    refuse_user_scope_over_managed_files(picked)

    for tool_name in picked:
        install_tool_binary(
            tool_name,
            strict=False,
        )

    # Offer the provider picker for the chosen claude/codex tools only on the
    # interactive path (no --agents); otherwise stay on the Databricks path.
    if offer_provider:
        for tool_name in picked:
            state = _maybe_select_provider_service(tool_name, state)
    if AGENT_COPILOT in picked:
        _check_copilot_model_source(state, model_location=model_location, provider=provider)

    source_kwargs: dict = {}
    if model_location is not None:
        source_kwargs["parent_schemas"] = dict.fromkeys(picked, model_location)
    elif provider is not None:
        source_kwargs["providers"] = dict.fromkeys(picked, provider)
    if offer_optional_setup:
        state = configure_selected_tools(state, picked, install_ai_tools=False, **source_kwargs)
    else:
        state = configure_selected_tools(state, picked, **source_kwargs)
    # Only agents that configured this run keep the new source (see the summary below for why
    # available_tools is only the fallback).
    configured_now = state.get("last_configured_tools")
    if configured_now is None:
        configured_now = state.get("available_tools") or []
    state = _save_headless_model_source(
        state,
        [tool_name for tool_name in picked if tool_name in configured_now],
        model_location=model_location,
        provider=provider,
    )

    # Without a published policy, clear the previous workspace's managed content. A policy may
    # still provide Genie/Cursor MCPs and skills even when it has no managed model agents.
    if not is_dry_run():
        _configure_managed_mcp_servers(
            managed if extra_mcp_agents else None,
            **({"extra_agents": extra_mcp_agents} if extra_mcp_agents else {}),
        )
        _configure_managed_skills(managed if genie_client else None)
        _restore_mcp_after_workspace_switch(previous_workspace, state)

    # Prefer this run's outcome; available_tools is cumulative and can still list a
    # tool that failed this run from an earlier success. Fall back to it only when the
    # per-run signal is absent (e.g. a stubbed configure_selected_tools).
    last_configured = state.get("last_configured_tools")
    configured_set = set(
        last_configured if last_configured is not None else state.get("available_tools") or []
    )
    state = _record_unmanaged_configured_agents(
        state, [tool_name for tool_name in picked if tool_name in configured_set]
    )
    if "claude" in configured_set and "claude" in picked:
        from ucode.agents.desktop.setup import configure_claude_desktop

        configure_claude_desktop(state, parent_schema=model_location)
        if not is_dry_run():
            _sync_claude_cowork_plugin(state)
    summary_lines = [f"[bold]Workspace:[/bold] [cyan]{state['workspace']}[/cyan]"]
    for tool_name in picked:
        label = _summary_label(tool_name)
        if tool_name in configured_set:
            summary_lines.append(
                f"[bold]{label}:[/bold] [green]configured[/green] "
                f"[dim](Provider: {_provider_summary(tool_name, state)})[/dim]"
            )
        else:
            summary_lines.append(
                f"[bold]{label}:[/bold] [yellow]not configured (see warnings above)[/yellow]"
            )
    if deferred_line := _preserve_sessions_summary_line():
        summary_lines.append(deferred_line)
    console.print(
        Panel(
            "\n".join(summary_lines),
            title="Configuration Complete",
            style="green",
            expand=False,
        )
    )
    if offer_optional_setup and not is_dry_run():
        _configure_optional_setup(state, picked)
    _fail_machine_wide_run([tool_name for tool_name in picked if tool_name not in configured_set])
    return 0


def _apply_kilo_native_config_machine_wide(managed: dict, state: dict) -> bool:
    """Write the admin's Kilo keys into Kilo's machine-wide ``kilo.json`` for ``--global``.

    Returns False when the write failed, after warning, so the run can fail once everything ran.
    """
    from ucode.published_agent_config import reconcile_kilo_native_config

    try:
        # The model allow-list written here must name the expanded wildcards, as the per-user write does.
        expanded, _ = _expand_managed_model_sources(managed, state, "kilo")
        reconcile_kilo_native_config(resolve_state(expanded, state, "kilo"))
    except RuntimeError as exc:
        print_warning(f"Could not write managed Kilo Code settings: {exc}")
        return False
    return True


def _apply_opencode_native_config_machine_wide(managed: dict, state: dict) -> bool:
    """Write the admin's OpenCode keys into OpenCode's machine-wide ``opencode.json`` for ``--global``.

    Returns False when the write failed, after warning, so the run can fail once everything ran.
    """
    from ucode.published_agent_config import reconcile_opencode_native_config

    try:
        expanded, _ = _expand_managed_model_sources(managed, state, "opencode")
        reconcile_opencode_native_config(resolve_state(expanded, state, "opencode"))
    except RuntimeError as exc:
        print_warning(f"Could not write managed OpenCode settings: {exc}")
        return False
    return True


def _fail_machine_wide_run(failed_tools: list[str]) -> None:
    """Fail ``ug configure --global`` once every agent and the MCP/skills setup have run.

    The default run keeps warning and continuing. Machine provisioning runs ``--global`` from
    scripts, which need a nonzero exit when an agent was not configured.
    """
    if not failed_tools or not machine_wide_only():
        return
    # Kilo's machine-wide file covers every Kilo Code client, not just the `kilo` CLI.
    names = ", ".join(
        "Kilo Code" if tool == "kilo" else TOOL_SPECS[tool]["display"] for tool in failed_tools
    )
    raise RuntimeError(
        f"`ug configure --global` could not configure {names}; see the warnings above."
    )


def _agent_label(tool: str) -> str:
    """An agent's name where developers choose and review agents: the picker, status, list."""
    if tool == AGENT_COPILOT:
        # Configuring copilot also sets up Copilot Chat in VS Code and the desktop app.
        return "GitHub Copilot (CLI, VS Code and app)"
    return str(TOOL_SPECS[tool]["display"])


def _summary_label(tool: str) -> str:
    """An agent's name in ``ug configure``'s Configuration Complete box, which also covers VS Code
    for copilot."""
    if tool == AGENT_COPILOT:
        return "GitHub Copilot"
    return str(TOOL_SPECS[tool]["display"])


def _print_status_panel(title: str, rows: list[tuple[str, str]]) -> None:
    """Render a compact two-column status card with values that wrap safely."""
    table = Table.grid(padding=(0, 2))
    table.add_column(no_wrap=True)
    table.add_column()
    for key, value in rows:
        table.add_row(Text(f"{key}:", style="bold"), Text(value, style="cyan"))
    console.print(
        Panel(
            table,
            title=title,
            border_style="blue",
            width=min(console.width, 120),
        )
    )


def _model_values(value: object) -> list[str]:
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str) and item]
    if isinstance(value, dict):
        return [model for models in value.values() for model in _model_values(models)]
    return []


def _warn_unservable_managed_models(tool: str, unservable: list[str]) -> None:
    """Say what the admin's list does when none of its models is servable by ``tool``."""
    listed = ", ".join(unservable)
    if tool not in PROVIDER_BUCKET_TOOLS:
        print_warning(
            f"Your workspace's managed config lists no {TOOL_SPECS[tool]['display']}-servable "
            f"models ({listed}); using your discovered models instead."
        )
        return
    from ucode.published_agent_config import _AGENT_DISPLAY, opencode_family_allow_list_installed

    display = _AGENT_DISPLAY[tool]
    if opencode_family_allow_list_installed(tool):
        print_warning(
            f"Your workspace's managed config lists no {display}-servable models "
            f"({listed}); {display} offers no Databricks models until your admin changes the list."
        )
    else:
        print_warning(
            f"Your workspace's managed config lists no {display}-servable models "
            f"({listed}); {display}'s machine-wide allow-list isn't installed on this machine, so "
            "your discovered models stay available, except Grok."
        )


def _status_models(tool: str, state: dict) -> list[str]:
    """Return the effective model allow-list for one configured agent."""
    static_models = _model_values(state.get(f"{tool}_static_models"))
    provider_service = get_provider_service(state, tool)
    if tool == "copilot":
        models = [model.id for model in copilot_agent.copilot_catalog(state)]
    elif tool in PROVIDER_MODELS_TOOLS and provider_service:
        # `*` stands for the whole service, whose models are known only at launch, so the status
        # says the service defines them.
        ids = provider_model_ids(static_models, provider_service)
        models = [] if "*" in ids else ids
    elif tool in PROVIDER_BUCKET_TOOLS:
        # OpenCode and Kilo offer the provider buckets, which drop what no provider serves. The raw
        # static list can hold unexpanded wildcards and those models, so it is not what they show.
        models = _model_values(state.get("opencode_models"))
    elif static_models:
        models = static_models
    elif tool in ("claude", "codex", "gemini"):
        models = _model_values(state.get(f"{tool}_models"))
    elif tool == "antigravity":
        # `--provider` launches offer only the service's Gemini models.
        chat = [] if get_provider_service(state, tool) else antigravity_agent.chat_models(state)
        models = [*antigravity_agent.model_catalog(state).values(), *chat]
    elif tool == "pi":
        models = _model_values(state.get("pi_models")) or (
            _model_values(state.get("claude_models"))
            + _model_values(state.get("codex_models"))
            + _model_values(state.get("gemini_models"))
            + _model_values(state.get("oss_models"))
        )
    else:
        models = []
    return list(dict.fromkeys(models))


def _status_default_model(tool: str, state: dict, models: list[str]) -> str | None:
    if tool == "copilot":
        return copilot_agent.default_model(state)
    explicit = state.get(f"{tool}_default_model")
    if isinstance(explicit, str) and explicit:
        return explicit
    if tool == "antigravity":
        # A launch starts on Gemini; the list also holds the models `--model` can pick.
        if get_provider_service(state, tool):
            return antigravity_agent.persisted_provider_model(state)
        return antigravity_agent.default_model(state)
    # Claude and Codex deliberately leave the starting model to the agent unless a managed
    # config pins one. The other clients write the first resolved model into their ug config.
    return models[0] if models and tool in ("gemini", "opencode", "kilo", "pi") else None


def _live_status_model_state(state: dict, tools: set[str]) -> tuple[dict, str]:
    """Return a fresh, read-only model inventory and its freshness label."""
    workspace = state.get("workspace")
    if not workspace or not tools:
        return state, "cached"
    profile = state.get("profile")
    if not profile and not external_bearer_configured():
        print_warning("Live model discovery needs the CLI profile saved by ug configure.")
        return state, "cached"

    try:
        if state.get("use_pat"):
            apply_pat_environment(state)
        with spinner("Refreshing live workspace models..."):
            token = get_databricks_token(workspace, profile)
            claude_models, codex_models, gemini_models, oss_models, shared_reason = (
                discover_model_services(workspace, token)
            )
            reasons: dict[str, str | None] = {}
            if not claude_models:
                claude_models, reasons["claude"] = discover_claude_models(workspace, token)
            if not codex_models:
                codex_models, reasons["codex"] = discover_codex_models(workspace, token)
            if not gemini_models:
                gemini_models, reasons["gemini"] = discover_gemini_models(workspace, token)
            gateway_listing = (
                list_anthropic_model_catalog(workspace, token) if "copilot" in tools else None
            )
    except RuntimeError as exc:
        print_warning(f"Live model discovery failed ({exc}); showing cached models.")
        return state, "cached"

    live = dict(state)
    live["claude_models"] = claude_models
    live["codex_models"] = codex_models
    live["gemini_models"] = gemini_models
    live["oss_models"] = oss_models
    live["opencode_models"] = opencode_family.discovered_models(
        claude_models,
        codex_models,
        gemini_models,
        oss_models,
        _listed_agent_models(workspace, token),
    )
    if "copilot" in tools:
        copilot_models = copilot_agent.catalog_from_listings(
            cached_model_service_entries(workspace, token),
            [*claude_models.values(), *codex_models],
            gateway_listing,
        )
        if copilot_models is not None:
            live[copilot_agent.CATALOG_STATE_KEY] = copilot_agent.catalog_state(copilot_models)
    if "antigravity" in tools:
        listed = cached_model_service_entries(workspace, token)
        if listed is not None:
            live[antigravity_agent.LISTED_MODELS_STATE_KEY] = antigravity_agent.listed_models_state(
                listed
            )
    live["_status_model_reasons"] = {
        family: reason or shared_reason for family, reason in reasons.items()
    }
    return live, "live"


def _live_status_managed_state(state: dict, cached: dict | None) -> tuple[dict | None, str]:
    """Return the current managed policy without updating the on-disk cache."""
    workspace = state.get("workspace")
    if not workspace:
        return cached, "cached"
    profile = state.get("profile")
    if not profile and not external_bearer_configured():
        print_warning("Live managed configuration needs the CLI profile saved by ug configure.")
        return cached, "cached"

    try:
        if state.get("use_pat"):
            apply_pat_environment(state)
        with spinner("Refreshing live managed configuration..."):
            token = get_databricks_token(workspace, profile)
            raw, reason = get_managed_config(workspace, token)
    except RuntimeError as exc:
        print_warning(
            f"Live managed configuration failed ({escape(str(exc))}); showing cached configuration."
        )
        return cached, "cached"

    if reason is not None:
        if "feature_disabled" in reason.lower():
            return None, "live"
        print_warning(
            f"Live managed configuration failed ({escape(reason)}); showing cached configuration."
        )
        return cached, "cached"
    return (normalize_managed_config(raw) if raw is not None else None), "live"


def status() -> int:
    state = load_state()
    workspace = state.get("workspace")
    managed_configs = state.get("managed_configs") or {}
    # The one enumerator `ug mcp list` uses, keyed by name with each server's agents — so the
    # per-agent counts below can't drift from what `ug mcp list` reports.
    configured_mcp = configured_mcp_servers_by_name(state)
    cached_managed = load_managed_state(state_workspace_key(state)) if workspace else None
    managed, managed_freshness = _live_status_managed_state(state, cached_managed)
    configured_tools = (
        set(state.get("available_tools") or [])
        | set(managed_configs)
        | set((managed or {}).get("enabled_agents") or {})
    )

    console.print(heading("ug status"))
    console.print(
        f"  {status_badge('Configured', 'ok') if workspace else status_badge('Not Configured', 'warn')}"
    )

    provider_rows = [("Workspace URL", workspace or "not configured")]
    profile = state.get("profile")
    if profile:
        provider_rows.append(("CLI profile", profile))
    provider_rows.append(
        (
            "Configuration",
            f"Workspace-managed ({managed_freshness})" if managed else "Self-configured",
        )
    )
    if published_agent_config_used():
        provider_rows.append(("Machine-wide settings", "From the published agent configuration"))
    policy = (managed or {}).get("budget_policy")
    if isinstance(policy, dict):
        provider_rows.append(("Policy", str(policy.get("display_name") or "coding-agents-default")))
    _print_status_panel("Provider", provider_rows)

    model_state, model_freshness = _live_status_model_state(state, configured_tools)
    print_heading("Coding Agents")
    skill_counts_by_agent = configured_skill_counts_by_agent(state, TOOL_SPECS)
    for tool in TOOL_SPECS:
        if tool not in configured_tools:
            continue
        effective_state = resolve_state(managed, model_state, tool) if managed else model_state
        agent_managed = tool in ((managed or {}).get("enabled_agents") or {})
        provider_service = get_provider_service(effective_state, tool)
        rows = [
            (
                "Configuration",
                f"Workspace-managed ({managed_freshness})" if agent_managed else "Self-configured",
            ),
            (
                "Model provider",
                provider_service
                or (
                    f"Databricks Unity Gateway ({location})"
                    if (location := get_model_location(effective_state, tool))
                    else "Databricks Unity Gateway"
                ),
            ),
        ]
        models = (
            []
            if provider_service and not effective_state.get(f"{tool}_static_models")
            else _status_models(tool, effective_state)
        )
        if tool in PROVIDER_BUCKET_TOOLS and managed and managed_unservable_models(managed, tool):
            from ucode.published_agent_config import opencode_family_allow_list_installed

            if opencode_family_allow_list_installed(tool):
                # The machine-wide allow-list denies every Databricks model, the developer's too.
                models = []
        model_source = "managed" if agent_managed and models else model_freshness
        if models:
            rows.append((f"Models ({len(models)}, {model_source})", ", ".join(models)))
        elif provider_service:
            rows.append(("Models", "Defined by provider service"))
        else:
            rows.append((f"Models ({model_source})", "none available"))
        default_model = _status_default_model(tool, effective_state, models)
        if default_model:
            rows.append(("Default model", default_model))
        if tool in OTEL_TRACING_TOOLS:
            rows.append(
                (
                    "Tracing",
                    "enabled" if effective_state.get(f"{tool}_otel_tracing") else "disabled",
                )
            )
        if tool == AGENT_COPILOT and effective_state.get("copilot_vscode_integration") is False:
            rows.append(("VS Code", "off (workspace-managed)"))
        if tool == AGENT_COPILOT:
            from ucode.agents.desktop.setup import copilot_app_status

            app_status = copilot_app_status(
                effective_state,
                provider=provider_service,
                location=get_model_location(effective_state, tool),
            )
            if app_status:
                rows.append(("GitHub Copilot app", app_status.row))
                for warning in app_status.warnings:
                    print_warning(warning)
                for note in app_status.notes:
                    print_note(note)
        if tool in MCP_CLIENTS:
            # High-level overview: just a count per agent. `ug mcp list` (see the note below) shows
            # the per-server detail and live connection status, so status stays scannable. The shared
            # enumerator already dedupes by name and folds in servers delivered through an agent's
            # OS-managed file (Claude/Codex), so this count matches `ug mcp list` by construction.
            mcp_count = sum(1 for entry in configured_mcp.values() if tool in entry["clients"])
            rows.append(("MCP servers", str(mcp_count)))
            rows.append(("Skills", str(skill_counts_by_agent.get(tool, 0))))
        base_url = state.get("base_urls", {}).get(tool)
        if isinstance(base_url, dict):
            base_url = ", ".join(str(url) for url in base_url.values())
        rows.append(("Endpoint", str(base_url or "not configured")))
        _print_status_panel(_agent_label(tool), rows)

    if AGENT_COPILOT not in configured_tools:
        from ucode.agents.desktop.setup import copilot_app_unconfigured_status

        if pending := copilot_app_unconfigured_status():
            _print_status_panel("GitHub Copilot app", [("Status", pending)])
    from ucode import background_service

    if service_rows := background_service.describe():
        _print_status_panel("Background service", service_rows)
    if not configured_tools:
        print_note("No coding agents are configured.")
    return 0


def _print_managed_revert_result(display: str, result: str, path: Path | None) -> None:
    print_kv(f"{display} OS-managed settings", result)
    if result != "unchanged" or path is None:
        return
    try:
        if not path.exists():
            return
    except OSError as exc:
        print_warning(
            f"Could not inspect {display} managed settings at {path}: {exc}. "
            "Check this file manually or ask your administrator."
        )
        return
    print_warning(
        f"{display} managed settings at {path} were left unchanged because no UG backup record "
        "was found. If no longer needed, remove the file manually or ask your administrator."
    )


def _revert_published_agent_config() -> str | None:
    """Remove a managed run's machine-wide files when this revert runs as root (Linux/macOS) or
    Administrator/SYSTEM (Windows), for example from an MDM policy. Returns the outcome to print,
    or None when no published agent configuration was used."""
    if not published_agent_config_used():
        return None
    from ucode import published_agent_config

    # Only root (Linux/macOS) or an elevated Administrator/SYSTEM process (Windows) removes them.
    # `sudo -n` also succeeds for a developer with passwordless or recently used sudo, whose own
    # revert must leave the organization's files.
    elevated = system_cross_os.is_admin() if current_os() is OS.WINDOWS else _running_as_root()
    if not elevated:
        how = (
            "`ug revert` from an elevated terminal (Run as administrator)"
            if current_os() is OS.WINDOWS
            else "`sudo ug revert`"
        )
        print_note(
            "This machine's machine-wide settings come from a published agent configuration, so "
            "`ug revert` leaves them. It still reverts your own settings. An administrator can "
            f"remove them with {how}."
        )
        return "managed, left as is"
    try:
        removed = published_agent_config.revert_machine()
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        print_warning(f"Could not remove the published agent configuration's settings: {exc}")
        return "failed"
    return f"removed ({', '.join(removed)})" if removed else "unchanged"


def revert() -> int:
    from ucode.agents import genie
    from ucode.agents.desktop.setup import revert_desktop

    state = load_state()
    auto_targets = {
        **get_claude_auto_revert_targets(),
        **claude_agent.auto_model_targets(),
    }
    if auto_targets:
        set_claude_auto_revert_targets(auto_targets)
    desktop_result = revert_desktop()
    managed_configs = state.get("managed_configs") or {}
    mcp_results = revert_mcp_configs(state)
    try:
        genie.revert_setup()
        genie_revert_failed = False
    except (OSError, RuntimeError) as exc:
        print_warning(f"Could not clean up Genie configuration: {exc}")
        genie_revert_failed = True
    # Before restoring backups: one written by an earlier ug may hold a token.
    copilot_agent.scrub_stored_credentials()
    unprepared = prepare_config_reverts()
    try:
        copilot_agent.sweep_session_registries()
    except OSError as exc:
        print_warning(f"Could not remove leftover Copilot session files: {exc}")
    # Read before reverting: a root revert deletes the marker file along with the files.
    used_published_agent_config = published_agent_config_used()
    published_agent_config_result = _revert_published_agent_config()
    if used_published_agent_config and published_agent_config_result in (
        "managed, left as is",
        "failed",
    ):
        # The managed run's files come and go together, so the ordinary restores must not run
        # while they remain.
        claude_managed_result = codex_managed_result = kilo_managed_result = (
            opencode_managed_result
        ) = workspace_policy_result = (
            "managed, left as is"
            if published_agent_config_result == "managed, left as is"
            else "see published agent configuration"
        )
    else:
        # After a root revert removed the managed run's files, these remove what an earlier
        # ordinary `ug configure --global` left, such as the header mod and its backups.
        claude_managed_result = claude_agent.revert_managed_settings()
        codex_managed_result = codex_agent.revert_managed_config()
        from ucode.published_agent_config import (
            revert_kilo_native_config,
            revert_opencode_native_config,
        )

        kilo_managed_result = revert_kilo_native_config()
        opencode_managed_result = revert_opencode_native_config()
        workspace_policy_result = revert_machine_policy()
    from ucode.agents import vscode

    try:
        vscode_result = vscode.revert(state)
    except Exception as exc:  # noqa: BLE001 -- Preserve other revert operations on failure
        # VS Code's revert looks at the installed extension, not ug state, so a later run still finds it.
        print_warning(f"Could not revert VS Code: {exc}. Fix it, then run ug revert again.")
        vscode_result = "failed"
    from ucode.agents.desktop.setup import revert_copilot_app

    try:
        copilot_app_result = revert_copilot_app()
    except OSError as exc:
        print_warning(f"Could not revert the GitHub Copilot app: {exc}. Run ug revert again.")
        copilot_app_result = "failed"

    results: dict[str, bool] = {
        # Antigravity's skills.json is shared with its app and IDE extensions, so revert
        # removes only ug's entry rather than restoring a snapshot.
        tool: antigravity_agent.revert_skills_config()
        if tool == "antigravity"
        else tool not in unprepared
        and restore_file(spec["config_path"], spec["backup_path"], bool(managed_configs.get(tool)))
        for tool, spec in TOOL_SPECS.items()
    }
    claude_agent.cleanup_auto_configuration(alias_targets=auto_targets)
    pi_settings_restored = "pi" not in unprepared and restore_file(
        PI_SETTINGS_PATH, PI_SETTINGS_BACKUP_PATH, bool(managed_configs.get("pi"))
    )
    # Older Codex (< 0.134.0) had ucode edit the shared ~/.codex/config.toml in
    # place; restoring the per-profile file above does not undo that.
    legacy_codex_stripped = revert_legacy_shared_config()
    print_heading("Revert")
    print_kv("Workspace", state.get("workspace") or "none")
    for tool, spec in TOOL_SPECS.items():
        print_kv(f"{spec['display']} config", "restored" if results[tool] else "unchanged")
    if legacy_codex_stripped:
        print_kv("Codex shared config", "ucode entries removed")
    _print_managed_revert_result(
        "Claude Code", claude_managed_result, claude_agent.managed_settings_path()
    )
    print_kv("Claude Desktop profile", desktop_result)
    _print_managed_revert_result(
        "Codex", codex_managed_result, codex_agent.codex_managed_config_path()
    )
    # No path: Kilo and OpenCode's managed files are often the administrator's own files, not ug's.
    _print_managed_revert_result("Kilo Code", kilo_managed_result, None)
    _print_managed_revert_result("OpenCode", opencode_managed_result, None)
    print_kv("Unity Gateway workspace policy", workspace_policy_result)
    if published_agent_config_result is not None:
        print_kv("Published agent configuration settings", published_agent_config_result)
    print_kv("Pi settings", "restored" if pi_settings_restored else "unchanged")
    print_kv("VS Code extension", vscode_result)
    print_kv("GitHub Copilot app", copilot_app_result)
    for client, spec in MCP_CLIENTS.items():
        print_kv(
            f"{spec['display']} MCP config",
            "restored" if mcp_results.removed.get(client) else "unchanged",
        )
    if desktop_result == "failed":
        print_warning("ug state retained. Fix the Claude Desktop error and run ug revert again.")
        return 1
    if genie_revert_failed:
        print_warning("ug state retained. Fix the Genie configuration and run `ug revert` again.")
        return 1
    if unprepared:
        print_warning("ug state retained. Fix the configuration error and run `ug revert` again.")
        return 1
    if mcp_results.cleanup_failed:
        print_warning("ug state retained. Fix the MCP config error and run `ug revert` again.")
        return 1
    clear_state()
    print_success("ug state cleared")
    return 0


# ---------------------------------------------------------------------------
# typer app
# ---------------------------------------------------------------------------


_HELP_COMMAND_ORDER = (
    "claude",
    "codex",
    "copilot",
    "cursor",
    AGENT_GENIE,
    "gemini",
    "opencode",
    "kilo",
    "pi",
    "antigravity",
    "configure",
    "mcp",
    "skills",
    "export",
    "revert",
    "status",
    "upgrade",
    "doctor",
    "usage",
)


class _SmartRouterGroup(TyperGroup):
    """Keep the root help entry cheap even when Typer builds the CLI for a hook."""

    def _load_commands(self) -> None:
        if not self.commands:
            from typer.main import get_group

            from ucode.smart_routing.demo.cli import app as smart_router_app

            self.commands.update(get_group(smart_router_app).commands)

    def list_commands(self, ctx: _click.Context) -> list[str]:
        self._load_commands()
        return super().list_commands(ctx)

    def get_command(self, ctx: _click.Context, cmd_name: str) -> _click.Command | None:
        self._load_commands()
        return super().get_command(ctx, cmd_name)


class _HelpOrderedGroup(TyperGroup):
    """Keep top-level help organized across commands and nested Typer apps."""

    def list_commands(self, ctx: _click.Context) -> list[str]:
        commands = super().list_commands(ctx)
        order = {name: index for index, name in enumerate(_HELP_COMMAND_ORDER)}
        return sorted(commands, key=lambda name: order.get(name, len(order)))

    def format_options(self, ctx: _click.Context, formatter: _click.HelpFormatter) -> None:
        self.format_commands(ctx, formatter)
        options = []
        for param in self.get_params(ctx):
            record = param.get_help_record(ctx)
            if record is not None and param.param_type_name == "option":
                options.append(record)
        if options:
            with formatter.section("Global Options"):
                formatter.write_dl(options)

    def format_help(self, ctx: _click.Context, formatter: _click.HelpFormatter) -> None:
        if not HAS_RICH or self.rich_markup_mode is None:
            return super().format_help(ctx, formatter)

        from typer import rich_utils

        options = [
            param
            for param in self.get_params(ctx)
            if isinstance(param, TyperOption) and not param.hidden
        ]
        for option in options:
            option.hidden = True
        try:
            rich_utils.rich_format_help(obj=self, ctx=ctx, markup_mode=self.rich_markup_mode)
        finally:
            for option in options:
                option.hidden = False
        option_rows: list[_click.Command] = []
        for option in options:
            signature = ", ".join(option.opts)
            if option.secondary_opts:
                signature += f" / {', '.join(option.secondary_opts)}"
            display_type = getattr(option, "display_type_rich", None)
            metavar = (
                display_type(ctx=ctx) if display_type is not None else option.make_metavar(ctx=ctx)
            )
            if metavar and "boolean" not in metavar.lower():
                signature += f" {metavar}"
            help_record = option.get_help_record(ctx)
            option_rows.append(
                TyperCommand(
                    name=signature,
                    help=help_record[1] if help_record is not None else "",
                )
            )
        rich_utils._print_commands_panel(
            name="Global Options",
            commands=option_rows,
            markup_mode=self.rich_markup_mode,
            console=rich_utils._get_rich_console(),
            cmd_len=max(len(row.name or "") for row in option_rows),
        )


app = typer.Typer(
    add_completion=False,
    no_args_is_help=False,
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    cls=_HelpOrderedGroup,
)
app.add_typer(
    cloud_app,
    name="cloud",
    rich_help_panel="Launch",
    help="Cloud Agents: run coding agents in a Databricks Sandbox (preview).",
)


@app.command("cloud-probe", hidden=True)
def cloud_probe_command(host: str = typer.Argument(..., help="Workspace host.")) -> None:
    """Print this ug's cloud startup status as JSON. Used by ug cloud on a Sandbox."""
    typer.echo(cloud_probe_json(host))


@app.command("cloud-bookmark", hidden=True)
def cloud_bookmark_command(
    key: str,
    terminal: str,
    agent: str,
    directory: str,
    session: str,
    phase: str,
    attempt: str,
    parent: int,
    parent_start: str,
) -> None:
    """Save a terminal bookmark without exposing details on failure."""
    try:
        from ucode import cloud_saved, tls

        tls.apply()
        if saved := cloud_saved.save(
            key, terminal, agent, directory, session, phase, attempt, parent, parent_start
        ):
            typer.echo(saved)
    except Exception:
        typer.echo("ug could not save this cloud session for another computer.", err=True)


configure_app = typer.Typer(add_completion=False, no_args_is_help=False)
app.add_typer(
    configure_app,
    name="configure",
    help="Configure workspace and tool settings.",
    rich_help_panel="Setup",
)
mcp_app = typer.Typer(add_completion=False, no_args_is_help=True)
app.add_typer(
    mcp_app,
    name="mcp",
    help="Inspect and manage the Databricks MCP servers ug configures for your coding agents.",
    rich_help_panel="Tools and Skills",
)
skill_app = typer.Typer(add_completion=False, no_args_is_help=False)
app.add_typer(
    skill_app,
    name="skills",
    help="Databricks Skills for your coding tools.",
    rich_help_panel="Tools and Skills",
)
agents_app = typer.Typer(add_completion=False, no_args_is_help=True)
app.add_typer(
    agents_app,
    name="agents",
    help="Manage self-managed agents not covered by your workspace's managed config.",
    rich_help_panel="Tools and Skills",
)

app.add_typer(
    typer.Typer(cls=_SmartRouterGroup, add_completion=False, no_args_is_help=True),
    name="smart-router",
    help="Smart Router demos and read-only model diagnostics.",
    rich_help_panel="Tools and Skills",
)

# Tool keys that a managed config can govern — sourced from the same enum map managed_config uses —
# plus Antigravity, which the managed config can't name yet and so only runs self-managed.
_MANAGEABLE_AGENTS: frozenset[str] = frozenset(AGENT_ENUM_TO_TOOL.values()) | {"antigravity"}


def _valid_agent_or_raise(agent: str) -> str:
    """Normalise ``agent`` to a tool key, raising RuntimeError for unknown names."""
    normalized = agent.strip().lower()
    if normalized not in _MANAGEABLE_AGENTS:
        valid = ", ".join(sorted(_MANAGEABLE_AGENTS))
        raise RuntimeError(f"Unknown agent '{agent}'. Valid agents: {valid}.")
    return normalized


@agents_app.command("add")
def agents_add(
    agent: Annotated[str, typer.Argument(help="Agent to self-manage (e.g. opencode).")],
) -> None:
    """Set up an agent your workspace's managed config doesn't enable, and self-manage it.

    Runs the normal agent setup — logging in, discovering its models, and writing its config — so
    you can launch it with ``ug <agent>`` even when the managed config doesn't enable it. There is
    no reconfigure flow yet; re-running is a no-op once the agent is self-managed. Admin-enabled
    agents are set up by ``ug configure`` and left untouched.
    """
    try:
        tool = _valid_agent_or_raise(agent)
        state = load_state()
        workspace = state.get("workspace")
        if not workspace:
            raise RuntimeError("No workspace configured. Run `ug configure` first.")
        managed, _ = _fetch_managed_config(state, allow_reauth=True)
        management = _agent_management(managed, state, tool)
        if management is AgentManagement.ADMIN:
            print_note(
                f"{TOOL_SPECS[tool]['display']} is already managed by your workspace admin "
                "— no action needed."
            )
            return
        if management is AgentManagement.SELF:
            print_note(f"{TOOL_SPECS[tool]['display']} is already in your self-managed list.")
            return
        with managed_write_session():
            _setup_single_agent([(workspace, state.get("profile"))], tool, apply_managed=False)
        # Record the opt-in only after setup succeeds, on top of the state setup just persisted.
        state = load_state()
        add_self_managed_agent(state, tool)
        save_state(state)
        print_success(
            f"Added {TOOL_SPECS[tool]['display']} as self-managed. Run `ug {tool}` to use it."
        )
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None


@agents_app.command("remove")
def agents_remove(
    agent: Annotated[str, typer.Argument(help="Agent to remove from your self-managed list.")],
) -> None:
    """Remove an agent from your self-managed list for the current workspace."""
    try:
        tool = _valid_agent_or_raise(agent)
        state = load_state()
        if not state.get("workspace"):
            raise RuntimeError("No workspace configured. Run `ug configure` first.")
        managed, _ = _fetch_managed_config(state, allow_reauth=True)
        management = _agent_management(managed, state, tool)
        if management is AgentManagement.ADMIN:
            raise RuntimeError(
                f"{TOOL_SPECS[tool]['display']} is managed by your workspace admin and cannot "
                "be removed from the self-managed list."
            )
        if management is AgentManagement.UNMANAGED:
            print_note(f"{TOOL_SPECS[tool]['display']} is not in your self-managed list.")
            return
        remove_self_managed_agent(state, tool)
        save_state(state)
        print_success(f"Removed {TOOL_SPECS[tool]['display']} from your self-managed list.")
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None


@agents_app.command("list")
def agents_list_cmd() -> None:
    """List the agents you can launch in the current workspace.

    Shows admin-managed agents (enabled by your workspace admin) and self-managed agents (set up by
    you via ``ug agents add``, or by ``ug configure`` when there's no managed config). Any other
    agent is omitted until you add it.
    """
    try:
        state = load_state()
        if not state.get("workspace"):
            raise RuntimeError("No workspace configured. Run `ug configure` first.")
        managed, _ = _fetch_managed_config(state, allow_reauth=True)

        print_section("Agents")
        print_kv("Workspace", state["workspace"])

        if managed is None:
            print_note("No managed config is published for this workspace.")

        table = Table(box=None, pad_edge=False, header_style="bold")
        table.add_column("AGENT", no_wrap=True)
        table.add_column("STATUS")
        for tool in sorted(_MANAGEABLE_AGENTS):
            if TOOL_SPECS.get(tool) is None:
                continue
            management = _agent_management(managed, state, tool)
            if management is AgentManagement.UNMANAGED:
                continue
            tone = "ok" if management is AgentManagement.ADMIN else "info"
            table.add_row(_agent_label(tool), status_badge(management.value, tone))
        if table.row_count:
            console.print(table)
        else:
            print_note("No agents set up for this workspace yet.")
        print_note("Add another agent to run it self-managed with `ug agents add <agent>`.")
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None


class SkillsVia(StrEnum):
    """How `ug skills add`/`remove` act on skills: download them to disk (the
    default) or scope them on the skills MCP connection."""

    download = "download"
    mcp = "mcp"


def _version_callback(value: bool) -> None:
    if value:
        print(ug_version())
        raise typer.Exit()


def _configure_agents_for_mcp(
    requested: list[str],
    workspace_entries: list[tuple[str, str | None]] | None = None,
) -> set[str]:
    """Select MCP clients for one workspace without changing agent model settings."""
    scope = {
        "cursor"
        if a == "cursor-ide"
        else (a if a in {"cursor", AGENT_GENIE} else normalize_tool(a))
        for a in requested
    }
    installed = available_mcp_clients()
    # A named client whose user MCP config UG writes directly needs no CLI on PATH.
    not_installed = sorted(scope - set(installed) - CONFIG_WRITABLE_MCP_CLIENTS.keys())
    if not_installed:
        raise RuntimeError(_not_installed_message(not_installed))
    previous_workspace = current_workspace_key(load_full_state())
    try:
        if workspace_entries:
            workspace, profile = workspace_entries[0]
            set_current_workspace(workspace)
        else:
            state = load_state()
            workspace = state_workspace_key(state)
            if not workspace:
                workspace, profile = _prompt_for_configuration(None)
                set_current_workspace(workspace)
            else:
                profile = None
        state = load_state()
        host, workspace_id = split_workspace_key(workspace)
        state["workspace"] = host
        if workspace_id:
            state["workspace_id"] = workspace_id
        else:
            state.pop("workspace_id", None)
        state["mcp_clients"] = sorted(set(state.get("mcp_clients") or []) | scope)
        if profile and state.get("profile") != profile:
            state["profile"] = profile
            state.pop("use_pat", None)
        save_state(state)
    except BaseException:
        set_current_workspace(previous_workspace)
        raise
    return scope


def _not_installed_message(agents: list[str]) -> str:
    names = ", ".join(
        f"{MCP_CLIENTS[a]['display']} (`{MCP_CLIENTS[a]['binary']}`)" if a in MCP_CLIENTS else a
        for a in agents
    )
    return f"Not installed or not set up: {names}. Install the CLI on PATH, then rerun."


def _sync_claude_cowork_plugin(
    state: dict | None = None,
    *,
    managed_mcp_servers: list[dict] | None = None,
    sync_cowork: bool = True,
) -> None:
    """Keep Claude Code and Cowork plugins aligned with workspace MCPs and skills."""
    current_state = state if state is not None else load_state()
    configured_tools = set(current_state.get("available_tools") or []) | set(
        current_state.get("last_configured_tools") or []
    )
    if "claude" not in configured_tools | set(current_state.get("mcp_clients") or []):
        return

    user_mcp_servers = [
        server
        for server in (current_state.get("mcp_servers") or [])
        if isinstance(server, dict) and "claude" in (server.get("clients") or [])
    ]
    if managed_mcp_servers is None:
        managed_mcp_servers = load_managed_mcp_servers(current_state, {"claude"})
    else:
        managed_mcp_servers = [
            server
            for server in managed_mcp_servers
            if isinstance(server, dict) and "claude" in (server.get("clients") or [])
        ]
    from ucode.agents.desktop.setup import configure_claude_code_plugin, configure_claude_cowork

    mcp_servers = [*user_mcp_servers, *managed_mcp_servers]
    configure_claude_code_plugin(mcp_servers)
    if "claude" in configured_tools:
        configure_claude_cowork(current_state, mcp_servers, sync_plugin=sync_cowork)


def _configure_optional_setup(state: dict, tools: list[str]) -> None:
    enabled = prompt_yes_no("Configure MCP servers, skills, and plugins?")
    state["databricks_ai_tools_enabled"] = enabled
    save_state(state)
    if not enabled:
        return

    install_databricks_ai_tools_for_agents(tools, state)
    configure_mcp_command()
    if "claude" in tools:
        _sync_claude_cowork_plugin()


@mcp_app.command("add")
def mcp_add(
    ctx: typer.Context,
    location: Annotated[
        str | None,
        typer.Option(
            "--location",
            help="Non-interactive: register the MCP services in the given Unity Catalog "
            "`<catalog>.<schema>` (e.g. `system.ai`) and exit without showing the picker. "
            "Servers already configured outside this location are kept.",
        ),
    ] = None,
    names: Annotated[
        str | None,
        typer.Option(
            "--names",
            help="Register this comma-separated subset of MCP services (additively). Full names "
            "like `system.ai.github` work on their own; bare short names like `github` need "
            "--location to locate them. Omit --names to register the whole --location schema; "
            'an empty `--names ""` adds nothing (no-op). V2 Unity Gateway servers (not in the '
            "interactive picker) are added by naming them here: `vector-search:<catalog>.<schema>`, "
            "`uc-functions:<catalog>.<schema>`, `external:<connection>`, `genie-space:<id>`, or "
            "`app:<name>` (workspace access required).",
        ),
    ] = None,
    agents: Annotated[
        str | None,
        typer.Option(
            "--agents",
            help="Comma-separated coding agents to register the server(s) for (e.g. "
            "claude,codex,cursor). Claude/Codex user config can be written even without a CLI on "
            "PATH. MCP registration is independent of model setup. Without --agents, "
            "the server is registered for every already-configured agent.",
        ),
    ] = None,
    workspace: Annotated[
        str | None,
        typer.Option(
            "--workspace",
            help="Workspace URL to register MCP servers against, without changing the launch "
            "workspace or model settings. Defaults to the UG_WORKSPACE "
            "environment variable when set.",
        ),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="Existing Databricks CLI profile to register MCP servers against, like "
            "--workspace. The profile's host supplies the workspace URL, and the profile is "
            "saved as that workspace's profile.",
        ),
    ] = None,
) -> None:
    """Add Databricks MCP servers to supported coding tools.

    Purely additive: it never removes MCP servers that are already configured, only registers new
    ones (use `ug mcp remove` to remove). Pass --agents to target specific clients. Explicit MCP
    setup never configures agent models or machine-wide settings.
    """
    selected = None if names is None else {s.strip() for s in names.split(",") if s.strip()}
    requested_agents = (
        None
        if agents is None
        else ({a.strip().lower() for a in agents.split(",") if a.strip()} or None)
    )
    previous_workspace = current_workspace_key(load_full_state())
    workspace_entries = None
    added = False
    try:
        # `ug --workspace <url> mcp add ...` is parsed by the root command, which
        # returns early for subcommands, so forward its value here.
        root_workspace = ctx.find_root().params.get("workspace")
        if root_workspace is not None:
            if workspace is not None and _parse_workspace_option(
                workspace
            ) != _parse_workspace_option(root_workspace):
                raise RuntimeError(
                    "Got two different --workspace values. Pass --workspace once, after `mcp add`."
                )
            workspace = root_workspace
        if workspace is not None and profile is not None:
            raise RuntimeError("Use either --workspace or --profile, not both.")
        if workspace is None and profile is None:
            workspace = os.environ.get("UG_WORKSPACE") or None
        workspace_entries = None
        if profile is not None:
            workspace_entries = _parse_profile_option(profile)
        elif workspace is not None:
            workspace_entries = _parse_workspace_option(workspace)
        if (
            workspace_entries
            and previous_workspace
            and workspace_entries[0][0] != previous_workspace
        ):
            raise RuntimeError(
                f"MCP clients are configured for {previous_workspace}. "
                f"Run `ug configure --workspace {workspace_entries[0][0]}` to switch "
                "the active workspace before adding MCP servers there."
            )
        existing_scope = None
        if workspace_entries and not requested_agents:
            target = workspace_entries[0][0]
            bucket = (load_full_state().get("workspaces") or {}).get(target)
            recorded = set((bucket or {}).get("available_tools") or []) | set(
                (bucket or {}).get("mcp_clients") or []
            )
            existing_scope = (
                set(configured_mcp_clients(bucket or {}, available_mcp_clients())) & recorded
            )
            if not existing_scope:
                raise RuntimeError(
                    f"No MCP clients are configured for {target}. "
                    "Pass --agents to select the clients for this workspace."
                )
            _configure_agents_for_mcp([], workspace_entries)
        scope = (
            _configure_agents_for_mcp(sorted(requested_agents), workspace_entries)
            if requested_agents
            else existing_scope
        )
        # Inferred scope (no --agents) still warns about configured-but-missing clients.
        extra_kwargs = {"warn_missing_clients": True} if existing_scope is not None else {}
        add_mcp_command(location=location, services=selected, agents=scope, **extra_kwargs)
        added = True
        if scope is None or "claude" in scope:
            _sync_claude_cowork_plugin()
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        print_err("Interrupted.")
        raise typer.Exit(130) from None
    finally:
        if workspace_entries and (previous_workspace is not None or not added):
            set_current_workspace(previous_workspace)


@mcp_app.command("remove")
def mcp_remove(
    agents: Annotated[
        str | None,
        typer.Option(
            "--agents",
            help="Comma-separated coding agents to remove the server(s) from (e.g. "
            "claude,codex). A server registered on several agents is unregistered only "
            "from the named ones and kept on the rest. Without --agents, a selected server "
            "is removed from every agent it's on.",
        ),
    ] = None,
) -> None:
    """Remove configured Databricks MCP servers from your coding tools.

    Interactive: shows the servers you currently have configured and unregisters the
    ones you select. Needs no Databricks login.
    """
    requested_agents = (
        None
        if agents is None
        else ({a.strip().lower() for a in agents.split(",") if a.strip()} or None)
    )
    try:
        remove_mcp_command(agents=requested_agents)
        if requested_agents is None or "claude" in requested_agents:
            _sync_claude_cowork_plugin()
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        print_err("Interrupted.")
        raise typer.Exit(130) from None


@mcp_app.command("list")
def mcp_list(
    agents: Annotated[
        str | None,
        typer.Option(
            "--agents",
            help="Comma-separated coding agents to report on (e.g. claude,codex). Without "
            "--agents, every installed MCP-capable agent is included.",
        ),
    ] = None,
) -> None:
    """List the Databricks MCP servers ug has configured and their live connection status.

    Reads ug's saved state and each installed agent's own `mcp list` to show, per agent, whether
    each server is connected. Read-only; needs no Databricks login. Use the `add`/`remove`
    subcommands to change what's configured.
    """
    requested_agents = (
        None
        if agents is None
        else ({a.strip().lower() for a in agents.split(",") if a.strip()} or None)
    )
    try:
        list_mcp_command(agents=requested_agents)
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        print_err("Interrupted.")
        raise typer.Exit(130) from None


@mcp_app.command("web-search")
def mcp_web_search_cmd(
    managed_by_ucode: Annotated[
        bool, typer.Option("--managed-by-ucode", help="Identify a ug-generated registration.")
    ] = False,
    external_provider_override: Annotated[
        bool, typer.Option("--external-provider-override", hidden=True)
    ] = False,
    show_capabilities: Annotated[
        bool, typer.Option("--capabilities", help="Print the launcher contract as JSON and exit.")
    ] = False,
) -> None:
    """Run the web_search MCP server over stdio. Invoked as a subprocess by Claude Code."""
    import json

    from ucode.mcp_web_search import capabilities, serve

    if show_capabilities:
        print(json.dumps(capabilities()))
        return
    serve(
        managed_by_ucode=managed_by_ucode,
        external_provider_override=external_provider_override,
    )


def _stdin_is_interactive() -> bool:
    import sys

    return sys.stdin.isatty()


@skill_app.callback(invoke_without_command=True)
def skills(ctx: typer.Context) -> None:
    """Databricks Skills for your coding tools.

    With no subcommand, prints this help, then registers the skills MCP connection
    (utility tools only) for your configured agents, keeping any existing scope.
    """
    if ctx.invoked_subcommand is not None:
        return
    console.print(ctx.get_help())
    try:
        install_databricks_cli(minimum=SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION)
        first_time = configure_bare_skills_mcp_command()
    except (RuntimeError, ValueError) as exc:
        print_err(str(exc))
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        print_err("Interrupted.")
        raise typer.Exit(130) from None
    if first_time:
        print_note(
            "To create a skill, ask your agent to create one with the Databricks skills "
            "registry MCP, which registers it in Unity Catalog."
        )


@skill_app.command("list")
def skills_list() -> None:
    """List the skills configured for your coding tools and how each was configured."""
    try:
        install_databricks_cli(minimum=SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION)
        list_configured_skills_command()
    except (RuntimeError, ValueError) as exc:
        print_err(str(exc))
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        print_err("Interrupted.")
        raise typer.Exit(130) from None


@skill_app.command("add")
def skills_add(
    location: Annotated[
        str | None,
        typer.Option(
            "--location", help="Comma-separated `<catalog>.<schema>` skill scopes to add."
        ),
    ] = None,
    via: Annotated[
        SkillsVia,
        typer.Option(
            "--via",
            help="`download` skills to disk (default) or add the schemas to the skills MCP "
            "connection's scope (`mcp`).",
        ),
    ] = SkillsVia.download,
    path: Annotated[
        str | None,
        typer.Option(
            "--path",
            help="(download) Existing absolute project directory to download into; defaults "
            "to user-level skill directories.",
        ),
    ] = None,
    names: Annotated[
        str | None,
        typer.Option(
            "--names",
            help="(download) Download exactly these comma-separated fully-qualified "
            "`<catalog>.<schema>.<name>` skills, spanning any number of schemas. Not valid "
            "with --via mcp or --location.",
        ),
    ] = None,
    agents: Annotated[
        str | None,
        typer.Option(
            "--agents",
            help="(--via mcp only) Comma-separated coding agents whose skills MCP scope should "
            "be updated. Any that aren't configured yet are set up first. Without --agents, "
            "every configured agent is updated.",
        ),
    ] = None,
) -> None:
    """Add Databricks Skills to your coding tools, keeping any already configured.

    With ``--via mcp``, adds the given schemas to the skills MCP connection's scope.
    By default (``--via download``) downloads skills to project-level skill directories
    under ``--path``, or to user-level skill directories when omitted, keeping
    already-downloaded skills. ``--location`` downloads whole ``<catalog>.<schema>``
    schemas; ``--names`` downloads a named set of fully-qualified skills that may span
    schemas (and takes no ``--location``). With no ``--location``/``--names`` on an
    interactive terminal, opens a picker of the workspace's schemas to scope
    (``--via mcp``) or skills to download.
    """
    try:
        install_databricks_cli(minimum=SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION)
        mcp = via is SkillsVia.mcp
        requested_skills = (
            None if names is None else {s.strip() for s in names.split(",") if s.strip()}
        )
        requested_agents = (
            None
            if agents is None
            else ({agent.strip().lower() for agent in agents.split(",") if agent.strip()} or None)
        )
        if mcp and path is not None:
            raise RuntimeError("--path is not supported with --via mcp")
        if mcp and requested_skills is not None:
            raise RuntimeError("--names is not supported with --via mcp")
        if requested_skills is not None and location is not None:
            raise RuntimeError("--names takes fully-qualified names; drop --location.")
        # Downloaded skills use shared directory families, so only MCP scopes can be agent-scoped.
        if not mcp and agents is not None:
            raise RuntimeError("--agents is only supported with --via mcp")
        if requested_skills is not None:
            invalid = sorted(s for s in requested_skills if not _is_qualified_skill_name(s))
            if invalid:
                raise RuntimeError(
                    "--names entries must be fully-qualified `<catalog>.<schema>.<name>` names "
                    f"(invalid: {', '.join(invalid)})."
                )
            configure_selected_skills_download_command(sorted(requested_skills), path)
        else:
            locations = _parse_skill_locations(location)
            if not locations and not _stdin_is_interactive():
                raise RuntimeError("--location is required for `ug skills add`.")
            if mcp:
                configured_agents = (
                    _configure_agents_for_mcp(sorted(requested_agents))
                    if requested_agents
                    else None
                )
                if locations:
                    add_skills_command(locations, agents=configured_agents)
                else:
                    configure_skills_mcp_picker_command(agents=configured_agents)
                return
            if locations:
                configure_location_skills_download_command(locations, path=path)
            else:
                configure_skills_download_picker_command(path=path)
        _sync_claude_cowork_plugin()
    except (RuntimeError, ValueError) as exc:
        print_err(str(exc))
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        print_err("Interrupted.")
        raise typer.Exit(130) from None


@skill_app.command("remove")
def skills_remove(
    location: Annotated[
        str | None,
        typer.Option(
            "--location",
            help="Comma-separated `<catalog>.<schema>` schemas to remove (from the skills MCP "
            "scope with --via mcp, else their downloaded skills).",
        ),
    ] = None,
    via: Annotated[
        SkillsVia,
        typer.Option(
            "--via",
            help="Remove `download`ed skill files (default) or drop the schemas from the skills "
            "MCP connection (`mcp`).",
        ),
    ] = SkillsVia.download,
    path: Annotated[
        str | None,
        typer.Option(
            "--path",
            help="(download) Limit removal to skills downloaded under this base directory; "
            "without it, every base is in scope.",
        ),
    ] = None,
    names: Annotated[
        str | None,
        typer.Option(
            "--names",
            help="(download) Remove exactly these comma-separated fully-qualified "
            "`<catalog>.<schema>.<name>` skills, spanning any number of schemas. Not valid "
            "with --via mcp or --location.",
        ),
    ] = None,
    agents: Annotated[
        str | None,
        typer.Option(
            "--agents",
            help="(--via mcp only) Comma-separated coding agents to remove the schemas from "
            "(e.g. claude,codex). A schema scoped to several agents is removed only from the "
            "named ones and kept on the rest. Without --agents, it is removed from every agent.",
        ),
    ] = None,
) -> None:
    """Remove Skills previously added to your coding tools.

    With ``--via mcp``, drops skill schemas from the skills MCP connection: ``--location`` removes
    the named ``<catalog>.<schema>`` schemas, and with none on an interactive terminal a picker
    lists the scoped schemas. By default (``--via download``) removes downloaded skill directories:
    ``--location`` removes every skill downloaded from a ``<catalog>.<schema>``, ``--names`` removes
    named fully-qualified skills that may span schemas, and with none of them a picker lists every
    downloaded skill. ``--path`` limits either to one download base. Only skills ucode downloaded
    are removed; a same-named skill you authored is left alone.
    """
    try:
        install_databricks_cli(minimum=SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION)
        mcp = via is SkillsVia.mcp
        requested_skills = (
            None if names is None else {s.strip() for s in names.split(",") if s.strip()}
        )
        if mcp:
            if path is not None or requested_skills is not None:
                raise RuntimeError("--path and --names are not supported with --via mcp.")
            requested_agents = (
                None
                if agents is None
                else ({a.strip().lower() for a in agents.split(",") if a.strip()} or None)
            )
            locations = _parse_skill_locations(location)
            if locations:
                remove_skills_locations_command(locations, agents=requested_agents)
            elif _stdin_is_interactive():
                remove_skills_command(agents=requested_agents)
            else:
                raise RuntimeError("--location is required for `ug skills remove --via mcp`.")
            return
        if agents is not None:
            raise RuntimeError("--agents is only supported with --via mcp.")
        if requested_skills is not None and location is not None:
            raise RuntimeError("--names takes fully-qualified names; drop --location.")
        if requested_skills is not None:
            invalid = sorted(s for s in requested_skills if not _is_qualified_skill_name(s))
            if invalid:
                raise RuntimeError(
                    "--names entries must be fully-qualified `<catalog>.<schema>.<name>` names "
                    f"(invalid: {', '.join(invalid)})."
                )
            remove_downloaded_skills_command([], sorted(requested_skills), path=path)
            _sync_claude_cowork_plugin()
            return
        locations = _parse_skill_locations(location)
        if path is not None and not locations:
            raise RuntimeError("--path is only supported with --location or --names.")
        if not locations and not _stdin_is_interactive():
            raise RuntimeError("--location or --names is required for `ug skills remove`.")
        remove_downloaded_skills_command(locations, path=path)
        _sync_claude_cowork_plugin()
    except (RuntimeError, ValueError) as exc:
        print_err(str(exc))
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        print_err("Interrupted.")
        raise typer.Exit(130) from None


@app.command("mcp-proxy", hidden=True)
def mcp_proxy_cmd(
    url: Annotated[
        str,
        typer.Option("--url", help="Databricks streamable-HTTP MCP endpoint to forward to."),
    ],
    host: Annotated[
        str | None,
        typer.Option(
            "--host", help="Workspace URL for token minting. Defaults to the saved workspace."
        ),
    ] = None,
    profile: Annotated[
        str | None, typer.Option("--profile", help="Databricks CLI profile.")
    ] = None,
    use_pat: Annotated[
        bool,
        typer.Option(
            "--use-pat",
            help="Authenticate with the profile's static personal access token (from "
            "~/.databrickscfg) instead of OAuth. Set automatically for workspaces configured "
            "with `ug configure --profile <name> --use-pat`.",
        ),
    ] = False,
    workspace_id: Annotated[str | None, typer.Option("--workspace-id", hidden=True)] = None,
) -> None:
    """Bridge a coding agent's stdio MCP transport to a Databricks MCP endpoint."""
    from ucode.mcp_proxy_runtime import run_proxy

    run_proxy(url, host, profile, use_pat, workspace_id)


@app.command(
    "copilot-seat-runtime",
    hidden=True,
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def copilot_seat_runtime_cmd(
    ctx: typer.Context,
    runtime: Annotated[str, typer.Option("--runtime", help="VS Code's bundled Copilot runtime.")],
    provider: Annotated[
        str, typer.Option("--provider", help="The GitHub Copilot seat relay service.")
    ],
    host: Annotated[str, typer.Option("--host", help="The workspace configure set up.")],
    profile: Annotated[
        str | None, typer.Option("--profile", help="The Databricks CLI profile configure used.")
    ] = None,
    workspace_id: Annotated[str | None, typer.Option("--workspace-id", hidden=True)] = None,
    code: Annotated[
        str | None,
        typer.Option("--code", help="VS Code's `code` command, to find its current runtime."),
    ] = None,
) -> None:
    """Run VS Code's Copilot runtime with its Copilot API calls through the seat relay, only while
    ug is still configured for the workspace and profile VS Code was set up with."""
    import sys
    from contextlib import redirect_stdout

    from ucode.agents import vscode as vscode_agent

    # The runtime talks to VS Code over this process's stdio.
    with redirect_stdout(sys.stderr):
        state = load_state()
        workspace = state.get("workspace")
        if not workspace:
            print("No workspace configured. Run `ug configure` first.", file=sys.stderr)
            raise typer.Exit(1)
        # Another workspace's state would send this one's prompts and GitHub token through it.
        current_profile = state.get("profile")
        if workspace.rstrip("/") != host.rstrip("/") or current_profile != profile:

            def label(url: str, name: str | None) -> str:
                return f"{url} (profile `{name}`)" if name else url

            print(
                f"VS Code's Copilot was set up for {label(host, profile)}, but ug is now "
                f"configured for {label(workspace, current_profile)}. Run `ug configure --agents "
                "copilot`, then restart VS Code.",
                file=sys.stderr,
            )
            raise typer.Exit(1)
        saved_workspace_id = next(iter(workspace_id_args(workspace)[1:]), None)
        if workspace_id and saved_workspace_id not in (None, workspace_id):
            print(
                f"ug's saved configuration for {workspace} doesn't match the workspace ID VS Code's "
                "Copilot was set up with. Run `ug configure --agents copilot`, then restart VS Code.",
                file=sys.stderr,
            )
            raise typer.Exit(1)
        if workspace_id:
            pin(workspace, workspace_id)
        if managed := load_managed_state(state_workspace_key(state)):
            state = resolve_state(managed, state, "copilot")
        apply_pat_environment(state)
        returncode = copilot_agent.run_seat_runtime(
            state, provider, vscode_agent.resolve_runtime(runtime, code), list(ctx.args)
        )
    raise typer.Exit(returncode)


@app.command("chatgpt-desktop-smart-routing")
def chatgpt_desktop_smart_routing_cmd(
    ctx: typer.Context,
    action: Annotated[
        str | None, typer.Argument(help="on, off, or status for the configured workspace.")
    ] = None,
) -> None:
    """Enable or disable Smart Routing for Codex Desktop in the configured workspace."""
    from ucode.agents.desktop import codex_routing
    from ucode.managed_resolve import managed_smart_routing_enabled

    if action is None:
        typer.echo(ctx.get_help())
        return
    if action not in {"on", "off", "status"}:
        print_err("Use on, off, or status.")
        raise typer.Exit(2)
    state = codex_routing._desktop_state()
    policy = load_managed_state(state_workspace_key(state)) if state.get("workspace") else None
    policy = policy or {}
    if action == "status":
        if managed_smart_routing_enabled(policy, "codex"):
            status = "on by workspace policy"
        elif state.get(codex_routing.ENABLED_STATE_KEY) is True:
            status = "on for this workspace"
        else:
            status = "off for this workspace"
        print_note(f"Codex Desktop Smart Routing is {status}.")
        return
    if not state.get("workspace"):
        print_err("Run ug configure --agents codex first.")
        raise typer.Exit(1)
    if action == "off" and managed_smart_routing_enabled(policy, "codex"):
        print_err("Codex Desktop Smart Routing is enabled by workspace policy.")
        raise typer.Exit(1)
    if ctx.find_root().params.get("dry_run") or is_dry_run() or machine_wide_only():
        print_note("Codex Desktop routing unchanged.")
        return
    try:
        if action == "on":
            codex_routing.configure(opt_in=True)
        else:
            save_state({**state, codex_routing.ENABLED_STATE_KEY: False})
            codex_routing.configure()
    except (OSError, RuntimeError, ValueError) as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None
    print_success(f"Codex Desktop Smart Routing is {action}. Restart Desktop and start a new chat.")


@app.command("cowork-smart-routing")
def cowork_smart_routing_cmd(
    ctx: typer.Context,
    action: Annotated[
        str | None, typer.Argument(help="on, off, or status for the configured workspace.")
    ] = None,
) -> None:
    """Enable or disable subagent Smart Routing in Claude Desktop Cowork.

    \b
    Examples:
      ug cowork-smart-routing on
      ug cowork-smart-routing off
      ug cowork-smart-routing status
    """
    if action is None:
        typer.echo(ctx.get_help())
        return
    from ucode.agents.desktop import cowork, cowork_routing

    if action not in {"on", "off", "status"}:
        print_err("Use on, off, or status.")
        raise typer.Exit(2)
    state = load_state()
    if action == "status":
        enabled = cowork_routing.is_enabled(state)
        detail = ", with Smart Router Orchestrator on" if enabled else ""
        print_note(f"Cowork Smart Routing is {'on' if enabled else 'off'}{detail}.")
        if cowork.attachment_opt_out_saved():
            print_note(
                "Attachment context is opted out; `ug revert`, or reconfiguring with "
                f"{smart_routing_config.ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR} set to a true value, clears it."
            )
        return
    if not state.get("workspace") or not state.get("profile"):
        print_err("Run ug configure --agents claude with an explicit profile first.")
        raise typer.Exit(1)
    state[cowork_routing.ENABLED_STATE_KEY] = action == "on"
    if action == "off":
        with cowork_routing.session_controls_lock():
            save_state(state)  # Existing sessions stop routing before the plugin refreshes.
            cowork_routing.clear_session_cache(state["workspace"], state.get("workspace_id"))
    try:
        servers = [
            *(state.get("mcp_servers") or []),
            *load_managed_mcp_servers(state, {"claude"}),
        ]
        if not cowork.configure_cowork(state, servers, require_routing=action == "on"):
            raise RuntimeError("Open Claude Desktop Cowork once, then retry this command.")
        if action == "on":
            save_state(state)
    except RuntimeError as exc:
        print_err(str(exc))
        raise typer.Exit(1) from None
    print_success(f"Cowork Smart Routing is {action}. Quit and reopen Claude Desktop.")


@app.command("cowork-router-hook", hidden=True)
def cowork_router_hook_cmd(
    config: Annotated[Path, typer.Option("--config")],
    host: Annotated[str, typer.Option("--host")],
    workspace_id: Annotated[str | None, typer.Option("--workspace-id", hidden=True)] = None,
) -> None:
    """Run a native Cowork routing hook, preserving delegation if routing fails."""
    import json
    import sys

    from ucode.agents.desktop.cowork_routing import run_hook

    if workspace_id:
        pin(host, workspace_id)
    try:
        payload = json.loads(sys.stdin.buffer.read() or b"{}")
    except ValueError:
        return
    with redirect_stdout(sys.stderr):
        output = run_hook(payload, config, host)
    sys.stdout.write(json.dumps(output))


@app.command("cowork-hook", hidden=True)
def cowork_hook_cmd(
    host: Annotated[str, typer.Option("--host", help="Configured workspace URL.")],
    server: Annotated[list[str], typer.Option("--server", help="Connector as `<name>=<MCP URL>`.")],
    profile: Annotated[
        str | None, typer.Option("--profile", help="Databricks CLI profile.")
    ] = None,
    use_pat: Annotated[bool, typer.Option("--use-pat")] = False,
    workspace_id: Annotated[str | None, typer.Option("--workspace-id", hidden=True)] = None,
) -> None:
    """Run the Cowork plugin's SessionStart and UserPromptSubmit hooks."""
    import json
    import sys

    from ucode.agents.desktop.cowork_hooks import hook_output

    try:
        payload = json.loads(sys.stdin.buffer.read() or b"{}")
    except ValueError:
        return
    servers = dict(entry.split("=", 1) for entry in server if "=" in entry)
    if workspace_id:
        pin(host, workspace_id)
    with redirect_stdout(sys.stderr):  # stdout is reserved for the hook's JSON
        output = hook_output(payload, servers, host, profile, use_pat=use_pat)
    if output:
        sys.stdout.write(json.dumps(output))


@app.command("claude-desktop-auth", hidden=True)
def claude_desktop_auth_cmd(
    host: Annotated[str, typer.Option("--host", help="Configured workspace URL.")],
    profile: Annotated[str, typer.Option("--profile", help="Configured Databricks CLI profile.")],
    relay: Annotated[
        bool, typer.Option("--relay", help="Return subscription relay credentials.")
    ] = False,
    claude_binary: Annotated[
        str | None, typer.Option("--claude-binary", help="Absolute Claude Code executable path.")
    ] = None,
    use_pat: Annotated[
        bool, typer.Option("--use-pat", help="Read the profile's static PAT instead of OAuth.")
    ] = False,
) -> None:
    """Print a Desktop credential, allowing browser login only for interactive requests."""
    import sys

    from ucode.desktop_auth import (
        get_claude_desktop_databricks_token,
        get_claude_desktop_relay_credential,
    )

    try:
        with redirect_stdout(sys.stderr):
            if use_pat and not ensure_pat_bearer(profile):
                raise RuntimeError(
                    f"Databricks profile `{profile}` has no personal access token. "
                    "Add one, then start a new Cowork task."
                )
            if relay:
                if not claude_binary or not os.path.isabs(claude_binary):
                    raise RuntimeError("An absolute Claude Code executable path is required.")
                credential = get_claude_desktop_relay_credential(host, profile, claude_binary)
            else:
                credential = get_claude_desktop_databricks_token(host, profile)
    except (RuntimeError, ValueError) as exc:
        print_err(str(exc))
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        print_err("Databricks sign-in cancelled. Start a new Cowork task to try again.")
        raise typer.Exit(130) from None
    if isinstance(credential, str):
        sys.stdout.write(credential + "\n")
    else:
        sys.stdout.write(json.dumps(credential, separators=(",", ":")) + "\n")


@app.command("auth-token", hidden=True)
def auth_token_cmd(
    host: Annotated[
        str | None, typer.Option("--host", help="Workspace URL. Defaults to the saved workspace.")
    ] = None,
    profile: Annotated[
        str | None, typer.Option("--profile", help="Databricks CLI profile.")
    ] = None,
    use_pat: Annotated[
        bool, typer.Option("--use-pat", help="Read the profile's static PAT instead of OAuth.")
    ] = False,
    force_refresh: Annotated[
        bool,
        typer.Option("--force-refresh", help="Force the Databricks CLI to mint a new token."),
    ] = False,
    browser_login: Annotated[bool, typer.Option("--browser-login", hidden=True)] = False,
    client_id: Annotated[
        str | None,
        typer.Option(
            "--client-id", hidden=True, help="Experimental: custom public OAuth client ID."
        ),
    ] = None,
    redirect_url: Annotated[
        str | None,
        typer.Option(
            "--redirect-url",
            hidden=True,
            help="Registered OAuth callback URL. Defaults to http://localhost:8020.",
        ),
    ] = None,
    scopes: Annotated[
        str | None,
        typer.Option(
            "--scopes",
            hidden=True,
            help="Comma-separated OAuth scopes for the custom client.",
        ),
    ] = None,
) -> None:
    """Print a Databricks bearer token to stdout, then exit.

    This is the cross-platform helper invoked by Claude Code's `apiKeyHelper`
    and Codex's auth command on every token refresh. It is not meant for
    interactive use. All token logic (DATABRICKS_BEARER short-circuit, PAT
    profiles, OAuth refresh) lives in `get_databricks_token`, so the same
    binary works on macOS, Linux, and Windows without any POSIX shell."""
    import sys

    if client_id is not None and use_pat:
        print_err("--client-id cannot be combined with --use-pat.")
        raise typer.Exit(1)
    if redirect_url is not None and client_id is None:
        print_err("--redirect-url requires --client-id.")
        raise typer.Exit(1)
    if scopes is not None and client_id is None:
        print_err("--scopes requires --client-id.")
        raise typer.Exit(1)
    if client_id is not None and scopes is None:
        print_err("--scopes is required with --client-id.")
        raise typer.Exit(1)
    state = load_state()
    explicit_host = bool(host and host.strip())
    workspace = host or state.get("workspace")
    if not workspace:
        print_err("No workspace configured. Run `ug configure` first.")
        raise typer.Exit(1)
    saved_workspace = state.get("workspace")
    # A machine-wide helper (a managed run's `ug auth-token --host <ws>`) runs as each developer and
    # carries no per-user choices, so a host matching the saved workspace uses the saved ones. Only
    # on a machine with a managed run: a per-user helper already names its choices.
    uses_saved_choices = not explicit_host or (
        published_agent_config_used()
        and isinstance(saved_workspace, str)
        and bool(saved_workspace.strip())
        and normalize_workspace_url(saved_workspace) == normalize_workspace_url(workspace)
    )
    saved_oauth = state.get("custom_oauth")
    saved_cli_profile = None
    if (
        uses_saved_choices
        and explicit_host
        and profile is None
        and client_id is None
        and not use_pat
        and isinstance(saved_oauth, dict)
        and isinstance(saved_oauth.get("client_id"), str)
        and isinstance(saved_oauth.get("scopes"), list)
    ):
        client_id = saved_oauth["client_id"]
        redirect_url = saved_oauth.get("redirect_url") or None
        scopes = ",".join(saved_oauth["scopes"])
        profile = saved_cli_profile = saved_oauth.get("profile") or None
    if profile is None and uses_saved_choices:
        profile = state.get("profile")
    if client_id is None and (use_pat or (uses_saved_choices and state.get("use_pat"))):
        # --use-pat explicitly means "serve the profile's static PAT". Fail
        # closed if it can't be read rather than falling through to OAuth —
        # `auth token` cannot serve a PAT-only profile, so that path would
        # surface a misleading stale-login error instead of the real cause.
        if not ensure_pat_bearer(profile):
            print_err(
                f"--use-pat: no personal access token available for profile "
                f"'{profile or '<none>'}'. Add a `token = <PAT>` entry under "
                f"[{profile or 'your-profile'}] in ~/.databrickscfg, or re-run "
                "`ug configure` without --use-pat to use OAuth."
            )
            raise typer.Exit(1)
    try:
        if client_id is not None:
            assert scopes is not None
            token = custom_oauth.get_custom_client_token(
                workspace,
                client_id=client_id,
                redirect_url=(
                    redirect_url if redirect_url is not None else custom_oauth.DEFAULT_REDIRECT_URL
                ),
                scopes=scopes.split(","),
                profile=profile,
                # A saved custom-OAuth login lives in its CLI profile, as for a launch's token.
                use_saved_cli_profile=saved_cli_profile is not None,
                workspace_id=state.get("workspace_id") if uses_saved_choices else None,
                force_refresh=force_refresh,
            )
        else:
            token = get_databricks_token(
                workspace, profile, force_refresh=force_refresh, browser_login=browser_login
            )
    except RuntimeError as exc:
        if isinstance(exc, DatabricksLoginRequiredError) and client_id is None:
            exc = custom_oauth.saved_custom_login_error(exc, workspace, profile, state)
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        sys.stderr.write(f"ERROR {exc}\n")
        raise typer.Exit(1) from None
    # Write the bare token (with trailing newline) to stdout — nothing else may
    # land on stdout or the consuming agent will treat it as part of the token.
    sys.stdout.write(token + "\n")


@app.command("otel-proxy", hidden=True)
def otel_proxy_cmd(
    host: Annotated[str, typer.Option("--host")],
    port: Annotated[int, typer.Option("--port", min=1, max=65535)],
    workspace_id: Annotated[str | None, typer.Option("--workspace-id", hidden=True)] = None,
    relay_port: Annotated[int | None, typer.Option("--relay-port", min=1, max=65535)] = None,
    model_service_relay_port: Annotated[
        int | None, typer.Option("--model-service-relay-port", min=1, max=65535)
    ] = None,
) -> None:
    """Run the Codex Desktop trace exporter and optional ChatGPT relay for a service an earlier
    ug installed; the next configure or launch moves them to ug's background service."""
    from ucode import gateway_proxy

    try:
        if relay_port and model_service_relay_port:
            raise RuntimeError("Select one Codex Desktop relay mode.")
        state = codex_agent._saved_service_state(host, workspace_id)
        token_provider = codex_agent._otel_token_provider(state, host)
        server, _cache, _client = gateway_proxy.start_otel_proxy(host, token_provider, port=port)
        selected_relay_port = relay_port or model_service_relay_port
        if selected_relay_port:
            relay, _cache, _client = gateway_proxy.start_relay_proxy(
                host,
                token_provider,
                selected_relay_port,
                agent=AGENT_CODEX,
                fallback_on_bind_error=False,
                routes_to_subscription_relay=(
                    None if relay_port else codex_agent._model_service_relay_routes(host)
                ),
            )
            threading.Thread(target=relay.serve_forever, daemon=True).start()
        # systemd stops this with SIGTERM, which exits without cleanup, and nothing needs it.
        server.serve_forever()
    except (OSError, RuntimeError) as exc:
        print_err(str(exc))
        raise typer.Exit(1) from None


# `login-service` is what a service installed by an earlier ug runs until it is moved.
@app.command("login-service", hidden=True)
@app.command("background-service", hidden=True)
def background_service_cmd() -> None:
    """Run ug's always-on loopback listeners. The OS starts this at login; `ug configure` sets up
    what it runs."""
    from ucode import background_service

    try:
        background_service.serve()
    except (OSError, RuntimeError) as exc:
        print_err(str(exc))
        raise typer.Exit(1) from None


@app.command("copilot-app-restart", hidden=True)
def copilot_app_restart_cmd(
    target: Annotated[str, typer.Argument(help="The app to restart, as JSON from ug's plugin.")],
) -> None:
    """Restart the GitHub Copilot app once no chat in it is running a turn. ug's plugin for the
    app starts this, detached, after it changed the app's Databricks models."""
    from ucode.agents.desktop import copilot_app_restart

    copilot_app_restart.main(target)


@app.command("otel-headers", hidden=True)
def otel_headers_cmd(
    host: Annotated[
        str | None, typer.Option("--host", help="Workspace URL. Defaults to the saved workspace.")
    ] = None,
    profile: Annotated[
        str | None, typer.Option("--profile", help="Databricks CLI profile.")
    ] = None,
    use_pat: Annotated[
        bool, typer.Option("--use-pat", help="Read the profile's static PAT instead of OAuth.")
    ] = False,
    force_refresh: Annotated[
        bool,
        typer.Option("--force-refresh", help="Force the Databricks CLI to mint a new token."),
    ] = False,
    workspace_id: Annotated[str | None, typer.Option("--workspace-id", hidden=True)] = None,
) -> None:
    """Print fresh OTLP export headers as JSON to stdout, then exit."""
    import json
    import sys

    state = load_state()
    workspace = host or state.get("workspace")
    if not workspace:
        print_err("No workspace configured. Run `ug configure` first.")
        raise typer.Exit(1)
    profile = profile or state.get("profile")
    if use_pat or state.get("use_pat"):
        if not ensure_pat_bearer(profile):
            print_err(
                f"--use-pat: no personal access token available for profile "
                f"'{profile or '<none>'}'. Add a `token = <PAT>` entry under "
                f"[{profile or 'your-profile'}] in ~/.databrickscfg, or re-run "
                "`ug configure` without --use-pat to use OAuth."
            )
            raise typer.Exit(1)
    try:
        with redirect_stdout(sys.stderr):
            token = get_databricks_token(workspace, profile, force_refresh=force_refresh)
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None
    sys.stdout.write(
        json.dumps({"Authorization": f"Bearer {token}", **selector_headers(workspace_id)}) + "\n"
    )


def _router_hook_token(
    host: str, profile: str | None, use_pat: bool, deadline: float | None = None
) -> str | None:
    from ucode.smart_routing import prompt_route

    return prompt_route.router_hook_token_with_deadline(host, profile, use_pat, deadline)


# The longest delegated wait_agent timeout the wait hook leaves in place. The shipped
# skill text pins the same number, and test_codex_owner_contract asserts they match.
CODEX_MAX_WAIT_MS = 600000


@app.command("codex-router-hook", hidden=True)
def codex_router_hook_cmd(
    event: str,
    host: Annotated[str | None, typer.Option("--host")] = None,
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    use_pat: Annotated[bool, typer.Option("--use-pat")] = False,
    model: Annotated[list[str] | None, typer.Option("--model")] = None,
    provider: Annotated[str | None, typer.Option("--provider", hidden=True)] = None,
    model_location: Annotated[str | None, typer.Option("--model-location", hidden=True)] = None,
    workspace_id: Annotated[str | None, typer.Option("--workspace-id", hidden=True)] = None,
    desktop_routing_v1: Annotated[bool, typer.Option("--desktop-routing-v1", hidden=True)] = False,
    desktop_binding: Annotated[str | None, typer.Option("--desktop-binding", hidden=True)] = None,
) -> None:
    """Run a Codex smart-routing lifecycle hook."""
    if desktop_routing_v1:
        return
    if host and workspace_id:
        pin(host, workspace_id)
    import json
    import sys

    try:
        payload = json.loads(sys.stdin.buffer.read() or b"{}")
    except ValueError:
        return
    if not isinstance(payload, dict):
        return
    if event == "wait-agent":
        tool_input = payload.get("tool_input")
        if isinstance(tool_input, dict):
            timeout_ms = tool_input.get("timeout_ms")
            if isinstance(timeout_ms, int) and timeout_ms > CODEX_MAX_WAIT_MS:
                sys.stdout.write(
                    json.dumps(
                        {
                            "hookSpecificOutput": {
                                "hookEventName": "PreToolUse",
                                "permissionDecision": "allow",
                                "updatedInput": {**tool_input, "timeout_ms": CODEX_MAX_WAIT_MS},
                            }
                        }
                    )
                )
        return
    # The wait clamp runs before this lookup on purpose: a missing or corrupt
    # controls file fails it, and such a session still must not wait an hour.
    try:
        environment = effective_environment(agent=AGENT_CODEX, strict=True)
    except (OSError, UnicodeError, ValueError):
        return
    enabled = smart_routing_v2.smart_routing_enabled(environment, default=False, agent=AGENT_CODEX)
    show_subagent_model = smart_routing_config.subagent_model_visible(environment)

    from ucode.smart_routing.codex_routing import (
        catalog_is_bundled,
        is_spawn_agent_tool,
        record_session_start,
        record_subagent_start,
        route_pre_tool_use,
    )

    if not enabled and event != "route-subagent":
        return
    if event == "session-start":
        record_session_start(payload)
        return
    if event == "record-subagent":
        record = record_subagent_start(payload)
        matched = record.get("matches_router_decision")
        if matched is True and show_subagent_model:
            sys.stdout.write(
                json.dumps(
                    {
                        "systemMessage": "Smart Routing verified. "
                        f"Subagent is using {record.get('model')}."
                    }
                )
            )
        elif matched is False:
            logging.getLogger(__name__).debug(
                "Smart Routing mismatch: router requested %s, but Codex started %s",
                record.get("requested_model"),
                record.get("model"),
            )
        # When matched is None the harness didn't report the subagent model —
        # the PreToolUse hook already injected the routed model, so emit nothing.
        return
    if event != "route-subagent":
        return
    from ucode.smart_routing.codex_metadata import stamp_spawn
    from ucode.smart_routing.codex_savings import record_spawn

    if not is_spawn_agent_tool(payload.get("tool_name")):
        return
    output = None
    if enabled:
        if not host:
            return
        deadline = time.monotonic() + smart_routing_routing.SPAWN_ROUTE_BUDGET_S
        token = smart_routing_routing.run_within(
            deadline, lambda: _router_hook_token(host, profile, use_pat, deadline)
        )
        if token:
            output = route_pre_tool_use(
                payload,
                workspace=host,
                token=token,
                available_models=model or [],
                audit_decision=True,
                show_notice=show_subagent_model,
                bundled_catalog=catalog_is_bundled(
                    provider=provider, model_location=model_location
                ),
                deadline=deadline,
                **({"provider": provider} if provider else {}),
            )
    record_spawn(payload, output, environment)
    output = stamp_spawn(payload, enabled=enabled, output=output)
    if output is not None:
        sys.stdout.write(json.dumps(output))


@app.command("smart-router-describe", hidden=True)
def smart_router_describe_cmd() -> None:
    """Print, as JSON, which agents this environment's smart-routing settings route.

    For launchers that decide whether to offer a routing control. Offline: a workspace's managed
    config and launch flags are not reflected.
    """
    sys.stdout.write(json.dumps(asdict(smart_routing_v2.describe_routing())) + "\n")


@app.command(codex_first_prompt_util.ROUTE_COMMAND, hidden=True)
def smart_router_first_prompt_route_cmd(
    host: Annotated[str, typer.Option("--host")],
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    use_pat: Annotated[bool, typer.Option("--use-pat")] = False,
    model: Annotated[list[str] | None, typer.Option("--model")] = None,
    provider: Annotated[str | None, typer.Option("--provider")] = None,
    model_location: Annotated[str | None, typer.Option("--model-location")] = None,
    workspace_id: Annotated[str | None, typer.Option("--workspace-id", hidden=True)] = None,
) -> None:
    """Print the Codex model for the first prompt on stdin, or nothing to keep the current model.

    A Codex app-server launch writes this command for its client; see `codex_first_prompt_util`.
    """
    from ucode.smart_routing.codex_routing import catalog_is_bundled

    if workspace_id:
        pin(host, workspace_id)
    routed = codex_first_prompt_util.route(
        sys.stdin.buffer.read().decode("utf-8", errors="replace"),
        workspace=host,
        token=lambda: _router_hook_token(host, profile, use_pat),
        available_models=model or [],
        provider=provider,
        bundled_catalog=catalog_is_bundled(provider=provider, model_location=model_location),
    )
    if routed:
        sys.stdout.write(routed + "\n")


@app.command("smart-router-logs", hidden=True)
def smart_router_logs_cmd(
    session: Annotated[str, typer.Option("--session")],
    decision: Annotated[str | None, typer.Option("--decision")] = None,
    harness: Annotated[str, typer.Option("--harness")] = AGENT_CLAUDE,
    output_format: Annotated[str, typer.Option("--format")] = "json",
    record_route_validation: Annotated[
        Path | None, typer.Option("--record-route-validation")
    ] = None,
) -> None:
    """Print recorded routing decisions as JSON, a terminal table, or Markdown."""
    from ucode.smart_routing import session_log

    as_markdown = output_format == "markdown"
    as_text = output_format in ("table", "markdown")

    def write_output(text: str) -> None:
        if harness == COWORK_HARNESS and as_markdown:
            sys.stdout.buffer.write((text + "\n").encode("utf-8", errors="replace"))
        else:
            sys.stdout.write(text + "\n")

    def fail(message: str) -> typer.Exit:
        if as_text:
            write_output(f"error: {message}")
        else:
            sys.stdout.write(json.dumps({"v": 1, "error": message}) + "\n")
        return typer.Exit(1)

    if harness not in (AGENT_CLAUDE, AGENT_CODEX, COWORK_HARNESS):
        raise fail(
            f"unknown harness {harness!r}; expected {AGENT_CLAUDE}, {AGENT_CODEX}, or {COWORK_HARNESS}"
        )
    if output_format not in ("json", "table", "markdown"):
        raise fail(f"unknown format {output_format!r}; expected json, table, or markdown")
    if record_route_validation is not None:
        try:
            if str(record_route_validation) == "-":
                result = json.load(sys.stdin)
            else:
                with open_text_read_shared(record_route_validation) as handle:
                    result = json.load(handle)
            if not isinstance(result, dict):
                raise ValueError("expected a JSON object")
            session_log.append_route_validation(harness, session, result)
        except (OSError, ValueError) as exc:
            raise fail(f"cannot record route validation: {exc}") from exc
        sys.stdout.write(json.dumps({"v": 1}) + "\n")
        return
    try:
        records = session_log.read_history(harness, session)
    except OSError as exc:
        raise fail(
            f"cannot read session log at "
            f"{session_log.session_log_path(harness, session)}: {exc.strerror or exc}"
        ) from exc
    if as_text and decision is not None:
        try:
            record = session_log.find_decision(records, decision)
            render = (
                session_log.render_validation_detail
                if record.get("type") == session_log.ROUTE_VALIDATION_TYPE
                else session_log.render_detail
            )
            output = render(record, markdown=as_markdown)
        except (LookupError, ValueError) as exc:
            raise fail(str(exc)) from exc
        write_output(output)
        return
    if as_text:
        write_output(session_log.render_table(records, markdown=as_markdown))
        return
    if decision is None:
        sys.stdout.write(
            json.dumps(
                {
                    "v": 1,
                    "decisions": [
                        session_log.overview(r)
                        for r in records
                        if r.get("type") == session_log.DECISION_TYPE
                    ],
                    "route_validations": [
                        session_log.with_display_names(
                            {
                                key: value
                                for key, value in r.items()
                                if key != "validation_diagnostics"
                            }
                        )
                        for r in records
                        if r.get("type") == session_log.ROUTE_VALIDATION_TYPE
                    ],
                }
            )
            + "\n"
        )
        return
    record = next((r for r in records if r.get("decision_id") == decision), None)
    if record is None:
        raise fail("decision not found")
    sys.stdout.write(
        json.dumps({"v": 1, "decision": session_log.with_display_names(record)}) + "\n"
    )


@app.command("claude-router-hook", hidden=True)
def claude_router_hook_cmd(
    event: str,
    host: Annotated[str | None, typer.Option("--host")] = None,
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    use_pat: Annotated[bool, typer.Option("--use-pat")] = False,
    model: Annotated[list[str] | None, typer.Option("--model")] = None,
    provider: Annotated[str | None, typer.Option("--provider", hidden=True)] = None,
    socket_path: Annotated[str | None, typer.Option("--socket")] = None,
    workspace_id: Annotated[str | None, typer.Option("--workspace-id", hidden=True)] = None,
) -> None:
    """Run a Claude Code smart-routing lifecycle hook."""
    if host and workspace_id:
        pin(host, workspace_id)
    import json
    import sys

    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return
    if not isinstance(payload, dict):
        return
    # The payload names the session whose controls decide whether this hook routes.
    adopt_hook_session(payload)
    environment = effective_environment(agent=AGENT_CLAUDE)
    # The toggle validates while the session controls still keep routing off.
    if event != ROUTE_VALIDATION_MOD_EVENT and not smart_routing_v2.smart_routing_enabled(
        environment, default=False, agent=AGENT_CLAUDE
    ):
        return

    from ucode.smart_routing.claude_routing import (
        record_session_start,
        record_subagent_start,
    )

    if event == ROUTE_FIRST_PROMPT_EVENT:
        if not socket_path:
            socket_path = os.environ.get(FIRST_PROMPT_SOCKET_ENV)
        if not socket_path:
            return
        from pathlib import Path

        from ucode.smart_routing.claude_pty import (
            first_prompt_hook_output,
            request_first_prompt_route,
        )

        response = request_first_prompt_route(
            Path(socket_path),
            payload,
            timeout=smart_routing_v2.CLAUDE_ROUTE_SELECTION_TIMEOUT_S + 5.0,
        )
        output = first_prompt_hook_output(response)
        if output is not None:
            sys.stdout.write(json.dumps(output))
        # An unanswered hold emits nothing; the orchestrator's own hook covers this event.
        return
    if event == "session-start":
        record_session_start(payload)
        return
    if event == "record-subagent":
        record = record_subagent_start(payload)
        matched = record.get("matches_router_decision")
        if matched is True and smart_routing_config.subagent_model_visible(environment):
            sys.stdout.write(
                json.dumps(
                    {
                        "systemMessage": "Smart Routing verified. "
                        f"Subagent is using {record.get('model')}."
                    }
                )
            )
        elif matched is False:
            logging.getLogger(__name__).debug(
                "Smart Routing mismatch: router requested %s, but Claude Code started %s",
                record.get("requested_model"),
                record.get("model"),
            )
        # When matched is None the harness didn't report the subagent model —
        # routing already injected the selected model, so emit nothing.
        return
    if (event != "route-subagent" and event not in MOD_EVENTS) or not host:
        return
    if event == "route-subagent":
        from ucode.smart_routing import orchestrator

        # A matching native mod attempt already owns this call; skip the token wait too.
        if orchestrator.consume_mod_route(payload):
            return
    # A refusal needs no router token, so it holds even when the token cannot be fetched.
    refusal = smart_routing_v2.installed_skill_refusal(
        payload, hook_output=event == "route-subagent"
    )
    if refusal is not None:
        sys.stdout.write(json.dumps(refusal))
        return
    deadline: float | None = None
    if event == ROUTE_VALIDATION_MOD_EVENT:
        token = _router_hook_token(host, profile, use_pat)
    else:
        from ucode.smart_routing import prompt_route

        deadline = time.monotonic() + prompt_route.hook_budget_s(
            payload, smart_routing_routing.SPAWN_ROUTE_BUDGET_S
        )
        token = smart_routing_routing.run_within(
            deadline, lambda: _router_hook_token(host, profile, use_pat, deadline)
        )
    if not token:
        if event == ROUTE_SUBAGENT_MOD_EVENT:
            # The mod's attempt owns this call even without a token, so a retained legacy
            # hook does not start a second routing wait for it.
            smart_routing_v2.note_mod_attempt(payload)
        return
    if event == ROUTE_VALIDATION_MOD_EVENT:
        result = smart_routing_v2.validate_claude_model_list(
            workspace=host,
            token=token,
            available_models=model or [],
            provider=provider,
        )
        sys.stdout.write(json.dumps(result))
        return
    output = smart_routing_v2.route_claude_subagent(
        payload,
        workspace=host,
        token=token,
        available_models=model or [],
        **({"provider": provider} if provider else {}),
        audit_decision=True,
        # Hooks persisted by earlier UG versions still call route-subagent and expect a
        # PreToolUse response; the mod's route-subagent-mod event takes the plain details.
        hook_output=event == "route-subagent",
        deadline=deadline,
    )
    if output is not None:
        sys.stdout.write(json.dumps(output))


def _first_run_workspace(
    tool: str, custom_oauth: CustomOAuthConfig | None, *, skip_model_discovery: bool = False
) -> dict:
    existing = load_state()
    workspace = existing.get("workspace")
    profile = existing.get("profile")
    if published_agent_config_used():
        print_note(PUBLISHED_AGENT_CONFIG_NOTE)
        # The managed run chose the machine's workspace, so the first launch needs no prompt.
        workspace = workspace or managed_state_workspace()
    if not workspace:
        workspace, profile = _prompt_for_configuration(tool)
    configure_kwargs = {"custom_oauth": custom_oauth} if custom_oauth is not None else {}
    return configure_shared_state(
        workspace,
        profile=profile,
        tools=[tool],
        **({"skip_model_discovery": True} if skip_model_discovery else {}),
        **configure_kwargs,
    )


def _auto_configure_tool(
    tool: str,
    custom_oauth: CustomOAuthConfig | None = None,
    provider: str | None = None,
    requested_model: str | None = None,
) -> None:
    """Configure a tool for launch without sending a separate validation prompt.

    The real agent session follows immediately; explicit configure retains the
    test-prompt validation. ``requested_model`` is the launch's ``--model``, which a provider
    service that can't list its models needs.
    """
    state = _first_run_workspace(tool, custom_oauth)
    managed = None
    if provider is not None or tool in PROVIDER_MODELS_TOOLS:
        managed, _ = _fetch_managed_config(state)
    if managed is not None:
        # A managed config rejects --provider later in the launch; resolving it here would replace
        # that error with a lookup failure.
        provider = None
        if tool in PROVIDER_MODELS_TOOLS and managed_provider_service(managed, tool):
            # The launch uses the admin's provider service, which a workspace without Databricks
            # models for the agent must also be configured with.
            managed, _ = _expand_managed_model_sources(managed, state, tool)
            state = resolve_state(managed, state, tool)

    model_kwargs = {"requested_model": requested_model} if requested_model else {}
    state = configure_single_tool(tool, state, provider=provider, **model_kwargs)
    _print_first_run_summary(tool, state, _provider_summary(tool, state))


def _print_first_run_summary(tool: str, state: dict, source: str) -> None:
    spec = TOOL_SPECS[tool]
    console.print(
        Panel(
            f"[bold]Workspace:[/bold] [cyan]{state['workspace']}[/cyan]\n"
            f"[bold]{spec['display']}:[/bold] [green]configured[/green] "
            f"[dim](Provider: {source})[/dim]",
            title="Configuration Complete",
            style="green",
            expand=False,
        )
    )


MANAGED_MCP_RECONCILE_KEY = "managed_mcp_reconcile_key"
MANAGED_MCP_RETRY_KEY = "managed_mcp_retry"
MANAGED_MCP_RETRY_SECONDS = 60
MANAGED_MCP_MAX_RETRY_SECONDS = 3600
# First count whose exponential delay reaches or exceeds the maximum.
MANAGED_MCP_MAX_RETRY_FAILURES = (
    (MANAGED_MCP_MAX_RETRY_SECONDS - 1) // MANAGED_MCP_RETRY_SECONDS
).bit_length() + 1


def _next_mcp_retry(retry: object, key: str, *, partial_conflict: bool = False) -> dict:
    previous_failures = (
        retry.get("failures", 0)
        if isinstance(retry, dict)
        and retry.get("key") == key
        and (not partial_conflict or retry.get("partial_conflict"))
        else 0
    )
    if type(previous_failures) is not int or previous_failures < 0:
        previous_failures = 0
    failures = min(previous_failures + 1, MANAGED_MCP_MAX_RETRY_FAILURES)
    delay = min(MANAGED_MCP_RETRY_SECONDS * 2 ** (failures - 1), MANAGED_MCP_MAX_RETRY_SECONDS)
    result = {"key": key, "after": time.time() + delay, "failures": failures}
    if partial_conflict:
        result["partial_conflict"] = True
    return result


def _save_mcp_retry(state: dict, retry: dict) -> None:
    state[MANAGED_MCP_RETRY_KEY] = retry
    try:
        persisted = load_state()
        persisted[MANAGED_MCP_RETRY_KEY] = retry
        save_state(persisted)
    except (RuntimeError, OSError, ValueError):
        pass  # A failed bookkeeping write must not mask reconciliation's result.


def _clear_mcp_retry(state: dict) -> None:
    persisted = load_state()
    persisted.pop(MANAGED_MCP_RETRY_KEY, None)
    save_state(persisted)
    state.pop(MANAGED_MCP_RETRY_KEY, None)


def _reconcile_managed_mcp_on_launch(state: dict, managed: dict | None, tool: str) -> None:
    """Keep user MCP entries current without touching machine files.

    Only a confirmed policy removal may clear previous entries. Failed attempts back off, or
    retry immediately when the policy, workspace, or agent set changes. A known Codex machine
    conflict blocks Codex until reconciliation verifies it is safe to launch.
    """
    if tool not in MCP_CLIENTS:
        return
    retry = state.get(MANAGED_MCP_RETRY_KEY)
    known_conflict = isinstance(retry, dict) and bool(retry.get("partial_conflict"))
    workspace_key = state_workspace_key(state) or state["workspace"]
    delivery_workspace, shared_previous = load_user_mcp_delivery()
    previous = (
        shared_previous
        if delivery_workspace is not None
        else state.get("managed_mcp_servers") or []
    )
    missing_policy = managed is None or not managed.get("mcp_servers")
    if tool == AGENT_CODEX and known_conflict and missing_policy:
        confirmed_absence = managed is not None or managed_config_absence_confirmed(workspace_key)
        try:
            machine_entries_present = (
                codex_agent.managed_mcp_entries_present() if confirmed_absence else True
            )
        except (RuntimeError, OSError, ValueError) as exc:
            raise ManagedMcpNativeConflict(
                f"Cannot verify Codex's machine MCP settings: {exc}"
            ) from exc
        if machine_entries_present:
            raise ManagedMcpNativeConflict(
                "Cannot verify that Codex's machine MCP conflict is resolved. "
                "Retry after the managed policy is available or its machine MCP entries are removed."
            )
        if not previous:
            try:
                _clear_mcp_retry(state)
            except (RuntimeError, OSError, ValueError) as exc:
                raise ManagedMcpNativeConflict(
                    f"Cannot clear the resolved Codex machine MCP conflict: {exc}"
                ) from exc
            known_conflict = False
    if managed is None and not previous:
        return
    if managed is None and not managed_config_absence_confirmed(workspace_key):
        return
    selector = (managed or {}).get("mcp_servers")
    if not selector and not previous:
        return
    agents = {a for a in managed_enabled_tools(managed or {}) if a in MCP_CLIENTS}
    # Match the clients that can receive the registration now. A newly installed client changes
    # this key and gets its MCP servers on its next launch.
    ready_agents = agents & set(configured_mcp_clients(state, available_mcp_clients()))
    reconcile_key = json.dumps(
        {
            "workspace": workspace_key,
            "selector": selector,
            "update_time": (managed or {}).get("update_time"),
            "agents": sorted(ready_agents),
        },
        sort_keys=True,
    )
    if (
        not user_mcp_delivery_pending()
        and delivery_workspace == workspace_key
        and state.get(MANAGED_MCP_RECONCILE_KEY) == reconcile_key
        and shared_previous == (state.get("managed_mcp_servers") or [])
        and not (tool == AGENT_CODEX and known_conflict)
    ):
        return
    if isinstance(retry, dict) and retry.get("key") == reconcile_key:
        retry_after = retry.get("after")
        if (
            isinstance(retry_after, (int, float))
            and time.time() < retry_after
            and not (tool == AGENT_CODEX and retry.get("partial_conflict"))
        ):
            return
    try:
        with metrics.measure(
            metrics.MANAGED_MCP_RECONCILE_DURATION_MS,
            workspace=workspace_key,
        ):
            with spinner("Registering workspace MCP servers..."):
                reconcile_managed_mcp_servers(
                    managed or {}, ready_agents, user_only=True, launch_agent=tool
                )
    except ManagedMcpNativeConflict as exc:
        _save_mcp_retry(state, _next_mcp_retry(retry, reconcile_key, partial_conflict=True))
        metrics.failure(
            metrics.MANAGED_MCP_RECONCILE_OPERATION,
            exc,
            workspace=workspace_key,
            continued_with_fallback=False,
        )
        raise
    except (
        RuntimeError,
        OSError,
        ValueError,
        subprocess.TimeoutExpired,
    ) as exc:
        block_codex = tool == AGENT_CODEX and known_conflict
        metrics.failure(
            metrics.MANAGED_MCP_RECONCILE_OPERATION,
            exc,
            workspace=workspace_key,
            continued_with_fallback=not block_codex,
        )
        _save_mcp_retry(
            state,
            _next_mcp_retry(retry, reconcile_key, partial_conflict=known_conflict),
        )
        if block_codex:
            raise ManagedMcpNativeConflict(
                "Cannot verify that Codex's machine MCP conflict is resolved: "
                f"{exc}. Retry when MCP discovery is available."
            ) from exc
        print_warning(f"Could not register your workspace's MCP servers: {exc}")
        return

    try:
        persisted = load_state()
        persisted[MANAGED_MCP_RECONCILE_KEY] = reconcile_key
        # Another agent may have completed while Codex's machine entry still conflicts. Avoid
        # repeating discovery on every launch, but always recheck before launching Codex.
        pending_conflict = user_mcp_delivery_pending()
        if pending_conflict:
            persisted[MANAGED_MCP_RETRY_KEY] = _next_mcp_retry(
                retry, reconcile_key, partial_conflict=True
            )
        else:
            persisted.pop(MANAGED_MCP_RETRY_KEY, None)
        save_state(persisted)
    except (RuntimeError, OSError, ValueError) as exc:
        print_warning(f"Registered workspace MCP servers, but could not save launch state: {exc}")
        return  # Reconciliation is idempotent, so the next launch can retry the state write.
    state["managed_mcp_servers"] = persisted.get("managed_mcp_servers", [])
    state[MANAGED_MCP_RECONCILE_KEY] = reconcile_key
    if pending_conflict:
        state[MANAGED_MCP_RETRY_KEY] = persisted[MANAGED_MCP_RETRY_KEY]
    else:
        state.pop(MANAGED_MCP_RETRY_KEY, None)


CAN_USE_CACHED_CONFIG_AGENTS = frozenset({"claude", "codex"})


@contextmanager
def _smart_routing_v2_flag(enabled: bool | None, *, agent: str) -> Iterator[bool]:
    """Apply an explicit routing choice without leaking into an embedding process.

    Yields whether the flag or a known version already chose this launch's routing.
    """
    with smart_routing_config.version_scope():
        routing_chosen = enabled is not None or smart_routing_config.known_version()
        previous = (
            smart_routing_v2.apply_config(agent=agent)
            if enabled is None
            else smart_routing_v2.override_smart_routing(enabled, agent=agent)
        )
        try:
            yield routing_chosen
        finally:
            smart_routing_v2.restore_smart_routing_env(previous)


# Omnigent matches these replies exactly; update Omnigent if either changes.
_SMART_ROUTER_STATE_REPLY = "Smart Router is {state} for this session"
_SMART_ROUTER_UNCHANGED_REPLY = "Smart Router is already {state} for this session"


def _toggle_current_smart_routing_session(
    enabled: bool | None,
    reason: str | None = None,
    *,
    agent: str,
    feedback_collected: bool = False,
) -> bool:
    if enabled is None:
        return False
    try:
        controls = session_env_path()
    except RuntimeError:
        return False
    from ucode.smart_routing.feedback import smart_router_feedback_required
    from ucode.smart_routing.session_env import (
        CLAUDE_SESSION_ID_ENV_VAR,
        readable_controls,
        session_routing_enabled,
    )

    state = "on" if enabled else "off"
    # Claude names its session in the environment of everything it runs; an agent-view launch
    # keeps the on/off switch per session.
    try:
        unchanged = (
            session_routing_enabled(
                readable_controls(controls, os.environ.get(CLAUDE_SESSION_ID_ENV_VAR))
            )
            == enabled
        )
    except (OSError, UnicodeError, ValueError):
        unchanged = False
    if unchanged:
        print_success(_SMART_ROUTER_UNCHANGED_REPLY.format(state=state))
        return True
    # Claude's mod checks this marker itself before it runs a plain off.
    if (
        agent == AGENT_CODEX
        and not enabled
        and not feedback_collected
        and os.environ.get(ISAAC_LAUNCH_MODE_ENV_VAR) == ISAAC_OMNI_LAUNCH_MODE
    ):
        print_err(
            "Smart Router is still on. To turn it off, open Omnigent's model menu in this "
            "session's message composer and switch off Smart Routing."
        )
        raise typer.Exit(2)
    feedback_required = not enabled and smart_router_feedback_required()
    if feedback_required and len((reason or "").strip()) < 16:
        print_err(
            "Turning Smart Router off requires a reason of at least 16 characters, excluding "
            "surrounding whitespace. Use the Smart Router skill to collect and submit feedback, "
            "or pass a reason with --smart-router-feedback to toggle routing directly. "
            "The direct CLI command does not submit feedback."
        )
        raise typer.Exit(2)
    try:
        set_session_environment(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0") if not enabled else {})
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None
    print_success(_SMART_ROUTER_STATE_REPLY.format(state=state))
    return True


@contextmanager
def _disable_smart_routing_for_subcommand(tool: str, ctx: Any) -> Iterator[None]:
    """Keep unsupported native agent subcommands out of every smart-routing path.

    The environment flag is also consulted during bootstrap/version checks,
    before the final launch options are built. Unsupported positional subcommands
    must therefore suppress the flag for the whole ucode launch flow. An
    explicit prompt after `--` remains eligible for routing.
    """
    if _smart_routing_launch_shape(
        tool, ctx.args, _has_explicit_prompt(ctx), before_bootstrap=True
    ) or (tool == AGENT_CODEX and not smart_routing_v2.can_route_codex_tui(ctx.args)):
        yield
        return
    previous = smart_routing_v2.disable_smart_routing()
    try:
        yield
    finally:
        smart_routing_v2.restore_smart_routing_env(previous)


def _migrate_legacy_smart_routing(state: dict) -> dict:
    """Remove the former persisted opt-in and its permanent routing hooks."""
    if smart_routing_v2.LEGACY_STATE_KEY not in state:
        return state
    # The legacy key was shared by both agents. Clean both sets of files and
    # artifacts before the first helper removes the marker from state.
    codex_agent.disable_smart_routing(state)
    claude_agent.disable_smart_routing(state)
    return state


class AgentManagement(StrEnum):
    """Who governs an agent's setup in the current workspace."""

    ADMIN = "admin-managed"
    SELF = "self-managed"
    UNMANAGED = "unmanaged"


def _agent_management(managed: dict | None, state: dict, tool: str) -> AgentManagement:
    """Admin enablement always wins over the developer's ``ug agents add`` opt-in."""
    if tool in managed_enabled_tools(managed or {}):
        return AgentManagement.ADMIN
    if is_self_managed(state, tool):
        return AgentManagement.SELF
    return AgentManagement.UNMANAGED


def _launches_self_managed(managed: dict | None, state: dict, tool: str) -> bool:
    """True when ``tool`` runs outside a published managed config because the developer added it
    via ``ug agents add`` and the admin hasn't enabled it."""
    return managed is not None and _agent_management(managed, state, tool) is AgentManagement.SELF


def _reject_managed_launch_source_options(
    managed: dict | None,
    *,
    provider: str | None,
    parent_schema: str | None,
) -> None:
    if managed is not None and (provider is not None or parent_schema is not None):
        raise RuntimeError(
            "`--provider` or `--model-location` is not allowed when a managed config exists "
            "for the workspace; the managed config controls the model source."
        )


def _fetch_managed_config(state: dict, *, allow_reauth: bool = False) -> ManagedConfigResult:
    """The workspace's managed config for this launch, plus whether the feature is disabled.

    ``ManagedConfigResult(None, True)`` when the workspace has the feature disabled server-side;
    ``ManagedConfigResult(None, False)`` when the feature is on but no config is published.
    Commands that decide what the workspace governs (``ug agents``) pass ``allow_reauth=True`` so
    an expired session recovers instead of looking like a workspace without a policy.
    """
    with spinner("Loading..."):
        return refresh_managed_config(state, allow_reauth=allow_reauth)


def _note_recommended_agent(recommendation: dict | None, tool: str) -> None:
    """Say when the budget tier points at a different agent than the one being launched.

    Launching any enabled agent is allowed, so this informs rather than blocks — and explains why
    the session is not on the tier's model.
    """
    # The tier's own agent, not `recommended_agent`'s default_agent fallback: there is nothing to
    # say when the config's baseline simply differs from what the developer asked for.
    agent = (recommendation or {}).get("agent")
    if agent == tool or agent not in TOOL_SPECS:
        return
    model = (recommendation or {}).get("model")
    suffix = f" with {model}" if isinstance(model, str) and model else ""
    print_note(
        f"Your budget tier recommends {TOOL_SPECS[agent]['display']}{suffix}; "
        f"launching {TOOL_SPECS[tool]['display']} as requested."
    )


def _fetch_budget_recommendation(state: dict, managed: dict | None) -> dict | None:
    """The agent and model the caller's budget tier allows, or None when no tier is configured.

    Enforcement is server-side, so a failed read only costs the recommendation: the config's own
    ``default_model`` still applies and the launch proceeds.
    """
    smart_defaults = (managed or {}).get("smart_defaults")
    tiers = smart_defaults.get("tiers") if isinstance(smart_defaults, dict) else None
    if not tiers or is_dry_run():
        return None
    reason: str | None = None
    recommendation = None
    with spinner("Checking your budget..."):
        try:
            recommendation, reason = get_model_recommendation(
                state["workspace"],
                get_databricks_token(state["workspace"], state_cli_profile(state)),
            )
        except (RuntimeError, OSError) as exc:
            # A token that lapsed since the config refresh — or a Databricks CLI that isn't
            # installed or reachable — must not block the launch; the config's default_model stands.
            reason = str(exc)
    if reason is not None and not reason.startswith("HTTP 404"):
        print_warning(
            f"Could not check your budget ({escape(reason)}); "
            "using the default model from your workspace's config."
        )
    return recommendation


def _launch_title(tool: str) -> str:
    return f"Launching {TOOL_SPECS[tool]['display']} with Unity Gateway"


def _print_budget_panel(recommendation: dict, tool: str, managed: dict | None = None) -> None:
    """Show the workspace budget this launch spends against, when one is configured."""
    agent = recommendation.get("agent")
    display_agent = TOOL_SPECS[agent]["display"] if agent in TOOL_SPECS else None
    percent = budget_usage_percent(
        float(recommendation.get("current_spend") or 0.0),
        float(recommendation.get("effective_threshold") or 0.0),
    )
    line = recommendation_line(display_agent, recommendation.get("model"), percent)
    panel = render_budget_panel(
        recommendation,
        title=_launch_title(tool),
        extra_lines=[line] if line else None,
        managed=managed,
    )
    if panel is None:
        return
    if not is_quiet_startup():
        console.print(panel)
    elif line:
        # Quiet startup still explains why the launch picked a model other than the usual one.
        console.print(line)


def _user_scope_sync_agents(
    managed: dict | None, selected_tools: list[str] | None
) -> set[str] | None:
    """The enabled agents a `--user --agents` run configures; None means every enabled agent.

    Under `--user` the MCP sync writes only the managed files of the agents it is given, so a
    subset run neither writes nor is refused over another enabled agent's OS-managed file. Plain
    and `--global` runs, and runs with no managed config, keep every enabled agent.
    """
    if managed is None or selected_tools is None or config_scope() != "user":
        return None
    return {tool for tool in managed_enabled_tools(managed) if tool in selected_tools}


def _configure_managed_mcp_servers(
    managed: dict | None,
    *,
    extra_agents: set[str] | None = None,
    selected_agents: set[str] | None = None,
    only_agents: set[str] | None = None,
) -> list[dict] | None:
    """Register the managed config's MCP servers for every enabled MCP-client agent.

    Runs during ``ug configure`` after the enabled agents are configured, so a workspace-published
    server reaches each agent's `/mcp` list without the developer re-adding it. ``managed`` is None
    when the (now-current) workspace has no managed config: the reconcile then unregisters any
    servers a prior managed workspace registered, so switching workspaces resets the MCP registry.
    ``selected_agents`` limits the sync (and its OS-managed file writes) to the agents a
    ``--user --agents`` run configures; None keeps every enabled agent.
    Best-effort: a failure warns and leaves the rest of configure intact. Returns the resolved
    servers, or ``None`` when reconciliation failed. The full entries also feed Claude Cowork's
    generated plugin; state alone can't, since #717 writes some servers to OS-managed files.
    """
    managed = managed or {}
    if only_agents is not None:
        agents = set(only_agents)
    else:
        agents = {tool for tool in managed_enabled_tools(managed) if tool in MCP_CLIENTS}
        if selected_agents is not None:
            agents &= selected_agents
        elif "cursor" in (load_state().get("mcp_clients") or []) or (
            not machine_wide_only() and "cursor" in available_mcp_clients()
        ):
            # Cursor has no CodingAgentConfig entry yet, so auto-include an installed Cursor CLI/IDE
            # for user-scope managed MCP sync without requiring a prior `ug mcp add --agents cursor`.
            agents.add("cursor")
        agents.update(extra_agents or ())
    try:
        registered = reconcile_managed_mcp_servers(
            managed,
            agents,
            **({"managed_file_agents": selected_agents} if selected_agents is not None else {}),
        )
    except McpServiceListingRateLimited:
        # A transient 429 while discovering the workspace's MCP services: skip MCP setup for this
        # run (existing servers are left untouched) with an info note instead of a hard failure, so
        # `ug configure` still completes. The next configure retries.
        print_note(
            "Skipped workspace MCP setup this run — MCP service discovery was rate-limited "
            "(HTTP 429). Existing MCP servers are unchanged; run `ug configure` again to retry."
        )
        return None
    except RuntimeError as exc:
        # A denied machine-wide write fails `ug configure`, like the agents' own settings.
        if isinstance(exc, ManagedFileWriteUnavailable) and explicit_managed_writes():
            raise
        print_warning(f"Could not register your workspace's MCP servers: {exc}")
        return None
    names = [str(server["name"]) for server in registered if server.get("name")]
    if names:
        print_note(f"Registered workspace MCP server(s): {', '.join(names)}")
    return registered


def _configure_managed_skills(managed: dict | None) -> bool:
    """Download and reconcile the managed config's skills for every agent's ``/skills`` picker.

    Mirrors :func:`_configure_managed_mcp_servers`: runs during ``ug configure`` after the enabled
    agents are configured, so a workspace-published skill reaches ``.claude/skills`` and
    ``.agents/skills`` (both agents) without the developer downloading it. ``managed`` is None when
    the current workspace has no config: the reconcile then removes any managed skills a prior
    workspace left behind. Best-effort: a failure warns and leaves the rest of configure intact.
    Returns whether the skills were synced; ``ug configure --global`` skips them.
    """
    if machine_wide_only():
        # Skills are written to per-user folders such as ~/.claude/skills.
        if (managed or {}).get("skills"):
            print_note(
                "Skipped your workspace's skills: `ug configure --global` writes only machine-wide "
                "settings, and skills are per-user."
            )
        return False
    try:
        written, removed = reconcile_managed_skills(managed or {})
    except (RuntimeError, OSError) as exc:
        print_warning(f"Could not sync your workspace's skills: {exc}")
        return False
    if written:
        print_note(f"Downloaded workspace skill(s): {', '.join(written)}")
    if removed:
        print_note(f"Removed workspace skill(s) no longer configured: {', '.join(removed)}")
    return True


def _child_owns_stdout(tool: str, tool_args: list[str]) -> bool:
    """Reserve stdout when forwarded arguments contain a headless-mode token.

    Only scan before ``--``. Matching option values also move ug diagnostics to
    stderr; argument forwarding and the agent's stdout descriptor stay untouched.
    """
    if "--" in tool_args:
        tool_args = tool_args[: tool_args.index("--")]
    if tool == "claude":
        return any(arg in {"-p", "--print"} for arg in tool_args)
    if tool == "copilot":
        return any(arg in {"-p", "--prompt"} or arg.startswith("--prompt=") for arg in tool_args)
    return tool == "codex" and any(arg in {"exec", "e", "app-server"} for arg in tool_args)


def _should_launch_smart_routing(
    tool: str,
    tool_args: list[str],
    *,
    explicit_prompt: bool,
    model: str | None,
) -> bool:
    if tool == AGENT_CODEX:
        # Clients choose their own thread models, regardless of app-server defaults.
        if is_codex_app_server_launch(tool_args):
            return True
        pinned = model is not None or smart_routing_v2.codex_model_pinned_by_args(tool_args)
    else:
        pinned = model is not None or has_explicit_model_arg(tool_args)
    # Subagent-only routing keeps a pinned root model; first-prompt routing would replace it.
    if pinned and smart_routing_v2.first_prompt_routing_enabled(agent=tool):
        return False
    return _smart_routing_launch_shape(tool, tool_args, explicit_prompt)


def _smart_routing_launch_shape(
    tool: str, tool_args: list[str], explicit_prompt: bool, *, before_bootstrap: bool = False
) -> bool:
    """Whether forwarded arguments represent a supported agent session."""
    if not tool_args:
        return True
    if tool == AGENT_CODEX:
        from ucode.codex_prompt import codex_initial_prompt

        return (
            is_codex_interactive_launch(tool_args)
            or is_codex_app_server_launch(tool_args)
            or is_codex_exec_launch(tool_args)
            or codex_initial_prompt(tool_args, before_bootstrap=before_bootstrap) is not None
        )
    if explicit_prompt:
        return True
    return tool == "claude" and (
        tool_args[0].startswith("-") or smart_routing_v2.claude_agent_view(tool_args)
    )


def _smart_routing_supported(tool: str, provider: str | None) -> bool:
    """Whether smart routing supports this agent and provider combination."""
    return not provider or tool in {AGENT_CLAUDE, AGENT_CODEX}


def _routes_launch(
    tool: str,
    tool_args: list[str],
    *,
    smart_routing_enabled: bool,
    explicit_prompt: bool,
    model: str | None,
    provider: str | None,
) -> bool:
    """Whether this launch is smart-routed."""
    return (
        # Smart routing is enabled globally.
        smart_routing_enabled
        # Only Claude Code and Codex currently support smart routing.
        and tool in CAN_USE_CACHED_CONFIG_AGENTS
        and _smart_routing_supported(tool, provider)
        # Route a supported interactive launch shape.
        and _should_launch_smart_routing(
            tool, tool_args, explicit_prompt=explicit_prompt, model=model
        )
    )


def _launch_options(
    tool: str,
    tool_args: list[str],
    *,
    smart_routing_enabled: bool,
    explicit_prompt: bool,
    user_pinned_model: str | None,
    provider: str | None,
    launch_model: str | None = None,
) -> LaunchOptions:
    return LaunchOptions(
        launch_model=launch_model,
        # Pinned models for providers are resolved above through the provider-specific launch path.
        user_pinned_model=user_pinned_model if provider is None else None,
        launch_smart_routing=_routes_launch(
            tool,
            tool_args,
            smart_routing_enabled=smart_routing_enabled,
            explicit_prompt=explicit_prompt,
            model=user_pinned_model,
            provider=provider,
        ),
    )


def _managed_smart_routing_enabled(managed: dict | None, tool: str) -> bool:
    """Whether the workspace enabled smart routing for this specific agent."""
    from ucode.managed_resolve import managed_smart_routing_enabled

    return managed_smart_routing_enabled(managed, tool)


def _skip_model_discovery(
    managed: dict | None,
    tool: str,
    *,
    provider: str | None,
    managed_parent_schema: str | None,
    family_defaults: dict[str, str] | None,
) -> bool:
    """Whether a launch can skip Databricks model discovery.

    Discovery exists to find the workspace's models, so it is wasted work once something else has
    named them: a Model Provider Service or managed Unity Catalog location (which list their own),
    a managed config's model list, or another writer's OS-managed ``modelPicker``
    (``family_defaults``). In the last case it is also harmful: discovered family defaults would
    overwrite that writer's on every launch, and each rewrite of the managed file costs a sudo prompt.
    """
    if tool == "copilot":
        # Copilot registers its discovered catalog, so a managed default alone still needs it.
        return bool(
            provider or managed_parent_schema or (managed and managed_static_models(managed, tool))
        )
    return (
        bool(provider)
        or bool(managed_parent_schema)
        or managed_supplies_models(managed, tool)
        or family_defaults is not None
    )


@dataclass
class _SpeculativePickerCatalog:
    """The picker catalog fetch started before `configure_shared_state`, with the launch
    identity it was fetched for: `result` drops it when configure resolved a different
    workspace, workspace id, or catalog profile."""

    future: Future[AnthropicModelCatalog]
    workspace: str
    workspace_id: str | None
    profile: str | None
    catalog_kwargs: dict[str, str | None]

    @classmethod
    def start(
        cls, state: dict, profile: str | None, **catalog_kwargs: str | None
    ) -> _SpeculativePickerCatalog:
        workspace = state["workspace"]

        def fetch() -> AnthropicModelCatalog:
            # The undecorated fetch: a failure here is reported by the join's fallback
            # handler, not double-counted as a hard token-fetch failure, and a success adds
            # no second databricks_token_fetch duration observation. Only the plain
            # ``databricks auth token`` call runs — no ``auth login``, no browser, nothing
            # that can prompt — so the main thread never waits on it and a failure never
            # doubles configure's own fetch. Its exception rides the future; the join site
            # falls back to the serial fetch on the live token.
            token = fetch_databricks_token_untimed(workspace, profile)
            return list_anthropic_model_catalog(workspace, token, **catalog_kwargs)

        return cls(
            _start_in_background(fetch),
            workspace,
            state.get("workspace_id"),
            profile,
            catalog_kwargs,
        )

    def result(
        self, state: dict, catalog_profile: str | None, **catalog_kwargs: str | None
    ) -> AnthropicModelCatalog | None:
        """The speculative catalog result when its identity and catalog scope still match
        and it succeeded; None sends the caller to the serial fetch with the live token."""
        if (self.workspace, self.workspace_id, self.profile, self.catalog_kwargs) != (
            state["workspace"],
            state.get("workspace_id"),
            catalog_profile,
            catalog_kwargs,
        ):
            return None
        try:
            speculative = self.future.result()
        except DatabricksLoginRequiredError:
            # An expected no-reauth miss: the CLI has no usable cached credentials, and
            # configure's auth step performs the login, so the serial fetch rides the
            # repaired token without reporting this as a launch failure.
            return None
        except Exception as exc:
            # The speculation is best effort: a failed background token or catalog fetch
            # falls back to the serial fetch on the live token, never fails the launch.
            # The raised exception can only come from the non-interactive token fetch (the
            # catalog call reports failures via error_msg instead).
            metrics.failure(
                metrics.DATABRICKS_TOKEN_FETCH_OPERATION, exc, continued_with_fallback=True
            )
            return None
        error = speculative.error_msg
        if error and looks_like_definitive_auth_failure(error):
            # The token the speculation rode is definitively rejected (a 401, an
            # invalid-token 400, an invalid-access-token 403) and configure's auth step may
            # have repaired it; refetch with the live token.
            metrics.failure(metrics.MODELS_LIST_OPERATION, error, continued_with_fallback=True)
            return None
        # Any other error (a plain 403, a transient error) would fail a live-token fetch the
        # same way, so use the speculative result instead of doubling the request.
        return speculative


def _picker_catalog(
    speculation: _SpeculativePickerCatalog | None,
    state: dict,
    profile: str | None,
    scope: dict[str, str | None],
) -> AnthropicModelCatalog:
    """The speculative picker catalog when its identity and scope still match, else the
    serial fetch on the live token — one join-then-fallback for every reader."""
    picker_catalog = speculation.result(state, profile, **scope) if speculation else None
    if picker_catalog is None:
        token = get_databricks_token(state["workspace"], profile)
        picker_catalog = list_anthropic_model_catalog(
            state["workspace"],
            token,
            **scope,
        )
    return picker_catalog


@smart_routing_config.version_scope()
def _launch_tool(
    tool_name: str,
    ctx: typer.Context,
    provider: str | None = None,
    refresh: bool = False,
    skip_preflight: bool = False,
    workspace_url: str | None = None,
    managed: dict | None = None,
    recommendation: dict | None = None,
    model: str | None = None,
    parent_schema: str | None = None,
    custom_oauth: CustomOAuthConfig | None = None,
    routing_already_chosen: bool = False,
    routing_unsupported: bool = False,
    recommendation_fetched: bool = False,
) -> None:
    previous = {}
    try:
        tool = normalize_tool(tool_name)
        metrics.start_agent(tool, preflight_skipped=skip_preflight)
        routing_chosen = routing_already_chosen or smart_routing_config.known_version()
        previous = smart_routing_v2.apply_config(agent=tool)
        if not custom_oauth_cli_enabled(custom_oauth):
            os.environ.pop(CUSTOM_OAUTH_CLI_ENV_VAR, None)
        # Before any status print: a stdio-protocol subcommand owns stdout, so
        # every ug line from here on must go to stderr instead.
        if _child_owns_stdout(tool, ctx.args):
            redirect_output_to_stderr()
        explicit_prompt = _has_explicit_prompt(ctx)
        # Launchers such as isaac put their harness arguments after `--`, so the harness's own
        # `--model` lands in ctx.args instead of a ucode option. It still determines the effective
        # launch model and should therefore win in the launch summary.
        forwarded_model = (
            explicit_model_arg_value(ctx.args) if tool in {"claude", "codex"} else None
        )
        # Pi takes `--model` itself, so it is always in ctx.args. A forwarded `--model` wins, as it
        # does when the agent starts.
        requested_provider_model = (
            (explicit_model_arg_value(ctx.args) or model) if tool in PROVIDER_MODELS_TOOLS else None
        )
        # `--model` is exposed by the claude and gemini launch commands. Under a provider it selects
        # which of the service's targets/tiers to launch on, rather than being rejected — see the
        # provider branch below.
        # An explicit --workspace targets that workspace for this launch (and
        # auto-configures it if unseen), so `ug claude --provider ... --workspace ...`
        # works without a prior `ug configure`.
        existing = _launch_workspace_state(workspace_url)
        # Remove the previous workspace's user tools before configuration can restore a
        # same-named server owned by this workspace. Also runs when preflight is skipped.
        if tool in MCP_CLIENTS:
            try:
                clear_previous_workspace_user_mcp_servers(existing)
            except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
                raise RuntimeError(
                    f"Could not remove MCP servers from the previous workspace ({exc}); "
                    "refusing to launch with another workspace's tools. Fix the error and retry, "
                    "or run `ug configure`."
                ) from exc
        # Workspaces configured with --use-pat export the profile's PAT as
        # DATABRICKS_BEARER up front so every auth check below (and the
        # launched agent itself) uses the static token instead of OAuth.
        if not custom_oauth_cli_enabled(custom_oauth):
            apply_pat_environment(existing)
        needs_auto_configure = not existing.get("workspace") or tool not in (
            existing.get("available_tools") or []
        )
        metrics.start_agent(
            tool, preflight_skipped=skip_preflight, first_time_setup=needs_auto_configure
        )
        # Refuse an agent the managed config doesn't enable before installing or configuring it, so
        # a blocked launch never downloads the agent first. Reading the config needs a known
        # workspace and credentials; a first run without them is gated after setup instead.
        early_managed: ManagedConfigResult | None = None
        if (
            managed is None
            and existing.get("workspace")
            and (databricks_cli_installed() or external_bearer_configured())
        ):
            early_managed = _fetch_managed_config(existing)
        gate_managed = managed
        if gate_managed is None and early_managed is not None:
            gate_managed, _ = early_managed
        if not _launches_self_managed(gate_managed, existing, tool):
            _reject_disabled_agent(gate_managed, tool)
        ensure_bootstrap_dependencies(
            tool,
            skip_cli_version_check=skip_preflight,
        )
        # A single word may name a command introduced by the just-installed Codex.
        if (
            tool == AGENT_CODEX
            and not _smart_routing_launch_shape(tool, ctx.args, explicit_prompt)
            and smart_routing_v2.can_route_codex_tui(ctx.args)
        ):
            previous = {**smart_routing_v2.disable_smart_routing(), **previous}
        first_codex_launch = needs_auto_configure and tool == AGENT_CODEX
        config_catalog = (
            codex_agent.configured_external_catalog(ctx.args)
            if tool == AGENT_CODEX
            and codex_agent.accepts_config_catalog(
                gate_managed,
                provider or get_provider_service(existing, tool),
                parent_schema or get_model_location(existing, tool),
            )
            else None
        )
        deferred_first_codex_discovery = bool(first_codex_launch and config_catalog)
        configure_kwargs = {"custom_oauth": custom_oauth} if custom_oauth is not None else {}
        if first_codex_launch:
            # Resolve the launch source and its authentication before writing Codex settings.
            state = _first_run_workspace(
                tool, custom_oauth, skip_model_discovery=bool(config_catalog)
            )
        else:
            if needs_auto_configure:
                # Kept out of `configure_kwargs`, which configure_shared_state also takes. A provider
                # saved by `ug configure` needs the model too, not only one given with --provider.
                model_kwargs = (
                    {"requested_model": requested_provider_model}
                    if requested_provider_model
                    else {}
                )
                _auto_configure_tool(tool, provider=provider, **model_kwargs, **configure_kwargs)
            state = ensure_provider_state(tool)
        # Remembered before the fallback below collapses the two cases: a managed config may not
        # silently override a provider the user typed on the command line (it errors instead).
        explicit_provider = provider
        # An explicit --provider overrides the persisted choice; otherwise fall
        # back to whatever `ug configure` saved for this tool.
        # A persisted model location is the same source as an explicit --model-location, so it
        # follows the same rules below; an explicit --provider (or --model-location) displaces it.
        explicit_parent_schema = parent_schema
        persisted_provider = get_provider_service(state, tool)
        if (
            parent_schema is None
            and explicit_provider is None
            and not persisted_provider
            and tool in MODEL_LOCATION_TOOLS
        ):
            parent_schema = get_model_location(state, tool)
        # An explicit --model-location displaces a persisted provider, as --provider displaces a
        # persisted location.
        provider = provider or (None if parent_schema is not None else persisted_provider)
        state = _migrate_legacy_smart_routing(state)
        # Fetched before `configure_shared_state` because it decides whether this agent may launch
        # at all and whether the model discovery below can be skipped.
        # Bare `ucode` already fetched one to choose the agent; refetching would double the
        # control-plane round trip and any fallback warning it printed.
        coding_agent_config_feature_disabled = False
        self_managed_launch = False
        if managed is None:
            # Reuse the pre-install read unless auto-configure just logged in, which may have
            # replaced the credentials that read used.
            if early_managed is not None and not needs_auto_configure:
                managed, coding_agent_config_feature_disabled = early_managed
            else:
                managed, coding_agent_config_feature_disabled = _fetch_managed_config(state)
        # Must precede both managed-config rejections, which would otherwise block the launch.
        if _launches_self_managed(managed, state, tool):
            managed = None
            self_managed_launch = True
        _reject_managed_launch_source_options(
            managed,
            provider=explicit_provider,
            parent_schema=explicit_parent_schema,
        )
        if managed is not None:
            # The managed config alone chooses the source; a developer's saved location never
            # applies (and was never typed on this command line).
            parent_schema = None
        if explicit_provider is not None and parent_schema is not None:
            raise RuntimeError("--provider and --model-location cannot be used together.")
        if parent_schema is not None and not is_valid_catalog_schema(parent_schema):
            raise RuntimeError("--model-location must be `<catalog>.<schema>`.")
        # Checked before discovery, which can take tens of seconds, so a blocked launch fails fast.
        _reject_disabled_agent(managed, tool)
        # Taken before expansion, which adds per-run model lists that the Sandbox never sees.
        # Without a workspace there is nothing to name in a receipt, and reading the key the
        # fallback used would raise instead.
        workspace_key_ = state_workspace_key(state)
        applied_receipt = policy_receipt(workspace_key_, managed) if workspace_key_ else None
        if managed is not None:
            managed, _ = _expand_managed_model_sources(
                managed, state, tool, fallbacks=get_managed_model_source_expansions(state, tool)
            )
        managed_provider = managed_provider_service(managed or {}, tool)
        managed_parent_schema = (
            managed_unity_catalog_location(managed or {}, tool)
            if tool in MODEL_LOCATION_TOOLS and not managed_provider
            else None
        )
        selected_service = model or forwarded_model
        overriding_relay_service = None
        if managed_provider:
            provider = managed_provider
            parent_schema = None
        elif managed_parent_schema:
            # Managed UC discovery supersedes a developer's persisted provider without
            # rewriting it; the admin's location exists only for this launch.
            provider = None
            parent_schema = managed_parent_schema
        elif tool == AGENT_CODEX and codex_agent.selected_service_overrides_saved_provider(
            state, selected_service, provider, explicit_provider
        ):
            overriding_relay_service = selected_service
            provider = None
        can_reuse_config_catalog = codex_agent.accepts_config_catalog(
            managed, provider, parent_schema
        )
        deferred_catalog_discovery = (
            deferred_first_codex_discovery
            and not can_reuse_config_catalog
            and not state.get("codex_models")
        )
        if not can_reuse_config_catalog:
            config_catalog = None
        # Managed smart routing overrides individual routing env vars, but not the flag or a known
        # version. Its version is applied right before launch, after the launch options below.
        workspace_routing_enabled = _managed_smart_routing_enabled(managed, tool)
        managed_smart_routing_applies = (
            workspace_routing_enabled
            and not routing_chosen
            and (
                tool != AGENT_CODEX
                or _smart_routing_launch_shape(tool, ctx.args, explicit_prompt)
                or not smart_routing_v2.can_route_codex_tui(ctx.args)
            )
        )
        # Checked before the managed version is applied, which consumes the selector. A version
        # that leaves this agent unrouted makes the launch a plain one: no skills, hooks, or note.
        # The flag sets routing_chosen, so at most one of these holds.
        managed_routing_unsupported = (
            managed_smart_routing_applies
            and not smart_routing_config.enabled_version_routes(agent=tool)
        )
        routing_skipped = routing_unsupported or managed_routing_unsupported
        smart_routing_enabled = not routing_skipped and (
            managed_smart_routing_applies
            or smart_routing_v2.smart_routing_enabled(None, default=False, agent=tool)
        )
        if (
            tool == AGENT_CODEX
            and smart_routing_enabled
            and not smart_routing_v2.can_route_codex_tui(ctx.args)
        ):
            print_warning(
                "Smart routing cannot preserve native --worktree preparation. "
                "Running Codex with its original arguments and without smart routing."
            )
            smart_routing_enabled = False
            managed_smart_routing_applies = False
            previous = {**smart_routing_v2.disable_smart_routing(), **previous}
        if routing_skipped and _smart_routing_launch_shape(tool, ctx.args, explicit_prompt):
            display = TOOL_SPECS[tool]["display"]
            print_warning(
                f"Smart routing is enabled for {display} in this workspace, but it is currently "
                "only supported for Claude Code. Running without smart routing."
                if managed_routing_unsupported
                else f"Smart routing on {display} is currently not supported. "
                "Running without smart routing."
            )
        # Re-fetch model lists on every launch so newly-added Databricks
        # endpoints show up without a manual `ug configure` (and so that
        # tools like pi which read multiple model bundles never run on
        # stale state from before a tool added a new bundle). Under a provider
        # this heavy discovery is skipped (only a web-search model is fetched).
        family_defaults = (
            claude_agent.get_family_defaults(
                state,
                managed_config=managed is not None,
                provider=provider,
                parent_schema=parent_schema,
            )
            if tool == "claude"
            else None
        )
        # Unmanaged Claude launches discover gateway models automatically unless another writer's
        # managed picker already supplies the launch's models. A managed MPS or Unity Catalog
        # location opts into discovery for its own source.
        if (
            tool == "claude"
            and family_defaults is None
            and (managed is None or managed_provider or managed_parent_schema)
        ):
            os.environ[claude_agent.GATEWAY_MODEL_DISCOVERY_ENV_VAR] = "1"
        # The Anthropic picker catalog depends only on inputs settled above, so start it
        # speculatively here and overlap it with the probe and discovery that
        # `configure_shared_state` runs. A launch shape whose routing wouldn't read the catalog
        # abandons the request on its daemon thread.
        picker_catalog_speculation: _SpeculativePickerCatalog | None = None
        launch_catalog: AnthropicModelCatalog | None = None
        launch_only_auto_picker = (
            tool == AGENT_CLAUDE
            and smart_routing_config.auto_mode_enabled()
            and not smart_routing_v2.claude_print_mode(ctx.args)
            and not smart_routing_v2.claude_agent_view(ctx.args)
            and _routes_launch(
                tool,
                ctx.args,
                smart_routing_enabled=smart_routing_enabled,
                explicit_prompt=explicit_prompt,
                model=model or forwarded_model,
                provider=provider,
            )
        )
        unmanaged_picker_catalog = (
            tool == "claude"
            and managed is None
            and not provider
            and not parent_schema
            and family_defaults is None
            and not launch_only_auto_picker
        )
        # A claude launch whose source is a Unity Catalog location — managed or
        # developer-selected — always reads the picker catalog: this gate speculates it and
        # `should_fetch_claude_picker_catalog` below joins it, so derive both from this one
        # rule. Provider launches resolve their service first: a relayed one skips this
        # catalog (`relayed` below), and that's only known after a lookup, so only a source
        # that never relays — a Unity Catalog location — starts the catalog here.
        claude_uc_picker_catalog = tool == "claude" and bool(
            managed_parent_schema or (managed is None and bool(parent_schema))
        )
        scoped_picker_catalog = claude_uc_picker_catalog and not provider
        # The catalog scope of the launch's source — empty for an unmanaged launch — is one
        # dict for the speculation's start and join checks and the serial fallbacks, so the
        # check is meaningful and the fetches cannot drift.
        picker_catalog_scope: dict[str, str | None]
        if provider:
            picker_catalog_scope = {"provider": provider}
        elif parent_schema:
            picker_catalog_scope = {"parent_schema": parent_schema}
        else:
            picker_catalog_scope = {}
        if unmanaged_picker_catalog or scoped_picker_catalog:
            picker_catalog_speculation = _SpeculativePickerCatalog.start(
                state, state_cli_profile(state), **picker_catalog_scope
            )

        skip_model_discovery = not deferred_catalog_discovery and (
            bool(config_catalog)
            or _skip_model_discovery(
                managed,
                tool,
                provider=provider,
                managed_parent_schema=managed_parent_schema,
                family_defaults=family_defaults,
            )
        )
        server_side_search = tool == AGENT_CLAUDE and claude_agent.use_server_side_web_search(
            state, warn=False
        )
        state = configure_shared_state(
            state["workspace"],
            profile=state.get("profile"),
            tools=[tool],
            skip_model_discovery=skip_model_discovery,
            skip_preflight=skip_preflight,
            allow_cached_gateway_verification=not needs_auto_configure,
            require_web_search_model=not server_side_search,
            **configure_kwargs,
        )
        # An admin-published managed config wins over the developer's own settings. Layered on after
        # `configure_shared_state`, whose returned state it overrides, and before the provider and
        # model are settled below — the two state files are never merged on disk.
        # A bare launch already checked the budget to select its agent. An empty or failed
        # read is a completed check too: retrying here adds another timeout and warning.
        if recommendation is None and not recommendation_fetched:
            recommendation = _fetch_budget_recommendation(state, managed)
        _note_recommended_agent(recommendation, tool)
        if managed is not None:
            state = resolve_state(managed, state, tool)
            unservable = managed_unservable_models(managed, tool, state=state)
            if unservable:
                _warn_unservable_managed_models(tool, unservable)
        elif self_managed_launch:
            print_important(
                f"{TOOL_SPECS[tool]['display']} is self-managed on this machine; "
                "your workspace's managed config isn't applied to it."
            )
        elif not coding_agent_config_feature_disabled:
            print_important("No managed coding agent config found; using your own settings")
        if applied_receipt is not None:
            # A Sandbox launcher reads the receipt from the probe and prints its own match line,
            # so quiet startup hides this one.
            print_note(
                f"Coding agent config: {applied_receipt['workspace']} "
                f"{receipt_revision(applied_receipt)}"
            )
        if family_defaults is not None:
            # Launch on the picker owner's models; the overlay keeps the cached ones in state.json.
            state.setdefault(MANAGED_OVERLAY_KEY, {}).setdefault(
                "claude_models", state.get("claude_models")
            )
            state["claude_models"] = {
                family: model.removesuffix("[1m]") for family, model in family_defaults.items()
            }
        if provider and parent_schema is not None:
            raise RuntimeError("--provider and --model-location cannot be used together.")
        # Checked after the managed config settles `provider`: an admin-set provider must trip this
        # guard too, or routing would be persisted as on while a provider is active.
        if (
            tool in CAN_USE_CACHED_CONFIG_AGENTS
            and smart_routing_enabled
            and not _smart_routing_supported(tool, provider)
        ):
            raise RuntimeError(
                f"{TOOL_SPECS[tool]['display']} smart routing cannot be enabled with "
                "--provider. Launch without a Model Provider Service and try again."
            )
        # Validate the provider service before launching — it must exist, be a
        # provider type this tool can route to (e.g. claude can't use an OpenAI
        # service), and expose compatible targets for multi-vendor providers.
        # Gemini is exempt: it validates the service and resolves its target in a single
        # lookup via resolve_gemini_provider_model (below), and uses no family model map.
        provider_models = None
        models_by_api = None
        picker_catalog = None
        catalog_profile = state_cli_profile(state)
        relayed = False
        coding_agent_config_defaults = (
            managed_claude_family_models(managed) or {}
            if tool == "claude" and managed is not None
            else {}
        )
        if provider and tool not in GEMINI_API_TOOLS:
            if tool in PROVIDER_MODELS_TOOLS:
                try:
                    models_by_api = resolve_provider_models_by_api(
                        tool,
                        state,
                        provider,
                        requested_provider_model,
                        managed_default=(
                            managed_launch_model(managed or {}, recommendation, tool)
                            if managed_provider
                            else None
                        ),
                    )
                    error = None
                except RuntimeError as exc:
                    error = str(exc)
            else:
                provider_models, error, relayed = resolve_provider_models(tool, state, provider)
            if error:
                if managed is not None and provider == managed_provider_service(managed, tool):
                    # Clear error if the admin has Unity Catalog grants the developer doesn't.
                    raise RuntimeError(
                        f"Your admin's managed config specifies provider {provider} for "
                        f"{TOOL_SPECS[tool]['display']}, which can't be used: {error}"
                    )
                raise RuntimeError(error)
            # A managed config launch uses exactly what the admin authored: pin Claude's family
            # models from the manifest's slots rather than the versions resolve_provider_models
            # re-derived from the service's live targets. The developer-configured path keeps that
            # re-derivation (see resolve_provider_models). Only when the manifest actually selected
            # this provider for claude, and authored something to pin.
            if (
                tool == "claude"
                and managed is not None
                and provider == managed_provider_service(managed, tool)
            ):
                authored = managed_provider_family_models(managed)
                if authored:
                    provider_models = authored
                    coding_agent_config_defaults = authored
        routing_unavailable = None
        codex_auth = None
        if tool == AGENT_CODEX:
            with _smart_routing_v2_flag(
                True if managed_smart_routing_applies else None, agent=tool
            ):
                exec_routing_unavailable = (
                    codex_agent.exec_smart_routing_unavailable(ctx.args)
                    if smart_routing_enabled
                    else None
                )
            codex_auth = codex_agent.launch_relay_and_routing(
                state,
                selected_service,
                provider=provider,
                parent_schema=parent_schema,
                relayed=relayed,
                routed=not exec_routing_unavailable
                and _routes_launch(
                    tool,
                    ctx.args,
                    smart_routing_enabled=smart_routing_enabled,
                    explicit_prompt=explicit_prompt,
                    model=selected_service,
                    provider=provider,
                ),
                managed_routing=managed_smart_routing_applies and not exec_routing_unavailable,
                workspace_routing_enabled=workspace_routing_enabled,
                allow_upgrade=not is_codex_exec_launch(ctx.args),
            )
            relayed = codex_auth.relayed
            routing_unavailable = exec_routing_unavailable or codex_auth.routing_unavailable
        if routing_unavailable:
            print_warning(f"{routing_unavailable} Running without smart routing.")
            smart_routing_enabled = False
            managed_smart_routing_applies = False
            previous = {**smart_routing_v2.disable_smart_routing(), **previous}
        if tool == AGENT_CLAUDE and not provider and not parent_schema:
            # A static model list (no provider) can still name a model service that routes to a
            # subscription relay; that launch must swap credentials like a relayed provider.
            relayed = claude_agent.static_models_need_subscription_relay(state)
        if (
            tool == AGENT_CLAUDE
            and relayed
            and server_side_search
            and skip_model_discovery
            and not skip_preflight
            and not state.get("web_search_model")
        ):
            _fetch_and_save_web_search_model(state)
        # Managed defaults choose models without limiting the selected source's catalog.
        should_fetch_claude_picker_catalog = (
            tool == "claude"
            and not relayed
            and (
                claude_uc_picker_catalog
                or bool(managed_provider)
                or (managed is None and bool(explicit_provider))
                or (
                    bool(provider)
                    and _routes_launch(
                        tool,
                        ctx.args,
                        smart_routing_enabled=smart_routing_enabled,
                        explicit_prompt=explicit_prompt,
                        model=model or forwarded_model,
                        provider=provider,
                    )
                )
            )
        )
        if should_fetch_claude_picker_catalog:
            picker_catalog = _picker_catalog(
                picker_catalog_speculation,
                state,
                catalog_profile,
                picker_catalog_scope,
            )
            launch_catalog = picker_catalog
            error = picker_catalog.error_msg
            if error:
                if provider:
                    source = f"Model Provider Service {provider}"
                elif parent_schema:
                    source = f"Unity Catalog location {parent_schema}"
                else:
                    source = ""
                raise RuntimeError(f"Could not discover Claude models for {source}: {error}")
        # The router's per-launch pick for the root session. Codex pins it as the
        # resolved model; claude pins it via ANTHROPIC_MODEL (route_root_model).
        route_root_model = None
        claude_inputs_from_configure = (
            False  # claude's model inputs are the ones `ug configure` derives
        )
        session_model = None  # launch-only model for Claude Code's `--model` flag
        managed_model = None
        relayed_forward_model = None  # forwarded to Claude Code's --model for a relayed provider
        # picker_catalog stands in for Claude's provider or location. Copilot picks its start model
        # from its location catalog, and resolving one below would demand a Databricks model.
        if (
            provider
            or managed_parent_schema
            or picker_catalog
            or (tool == AGENT_COPILOT and parent_schema)
        ):
            # Routing through a Model Provider Service pins no Databricks model;
            # scoped UC discovery likewise lets the agent select from the parent schema. Skip model
            # resolution, which would otherwise fail when global discovery found no models.
            resolved_model = None
            managed_source_model = (
                managed_launch_model(managed or {}, recommendation, tool)
                if tool in (AGENT_CLAUDE, AGENT_COPILOT)
                and (managed_provider or managed_parent_schema)
                else None
            )
            if tool == AGENT_COPILOT:
                managed_model = managed_source_model
            if tool == "claude" and managed_parent_schema:
                # Native discovery supplies the catalog, but the managed policy still controls
                # which model Claude starts on.
                route_root_model = managed_source_model
            provider_launch_model = model
            if tool == "claude" and managed_provider:
                # A CLI model still wins, followed by the budget recommendation and the managed
                # default. Unmanaged providers retain their existing target-selection behavior.
                provider_launch_model = provider_launch_model or managed_source_model
            if provider and tool == "claude" and (provider_launch_model or provider_models):
                if relayed:
                    # Resolve against a curated allowlist so the forwarded id is one the gateway
                    # allows; an allow_all relay declares none, so forward as-is.
                    relayed_forward_model = (
                        resolve_provider_launch_model(provider_launch_model, provider_models)
                        if provider_models
                        else provider_launch_model
                    )
                else:
                    route_root_model = resolve_provider_launch_model(
                        provider_launch_model, provider_models or {}
                    )
            if provider and tool in GEMINI_API_TOOLS:
                # Gemini is the exception: the request still names a concrete model
                # in the URL, so pin one of the service's targets (--model or default).
                resolved_model, gemini_error = resolve_gemini_provider_model(
                    state, provider, model, tool=tool
                )
                if gemini_error:
                    raise RuntimeError(gemini_error)
        else:
            # A managed default_model is the model the admin wants sessions to start on, so it goes
            # in as the explicit model rather than being applied afterwards: for codex the proto has
            # no model list at all, so passing it here is the only way a launch succeeds when the
            # workspace's own discovery turned up nothing.
            managed_model = (
                managed_launch_model(managed, recommendation, tool) if managed is not None else None
            )
            state, resolved_model = resolve_launch_model(tool, state, managed_model)
            # The admin's model outranks a smart-routing pick too. Other agents take
            # `resolved_model`, which already holds it from resolve_launch_model above.
            if managed_model and tool != "claude":
                resolved_model = managed_model
            if tool == "claude":
                # Claude's managed files hold only what `ug configure` writes (the admin's default
                # and family models), so a launch never rewrites them. A different per-launch
                # model (budget recommendation) goes through Claude Code's `--model` flag, which
                # outranks a managed ANTHROPIC_MODEL.
                managed_inputs = claude_agent.managed_model_inputs(state, managed)
                coding_agent_config_defaults = managed_inputs.coding_agent_config_defaults
                route_root_model = managed_inputs.route_root_model
                picker_catalog = managed_inputs.picker_catalog
                claude_inputs_from_configure = True
                if managed_model and managed_model != managed_inputs.route_root_model:
                    session_model = claude_agent.picker_row_model(
                        managed_inputs.picker_catalog, managed_model
                    )
            # An explicit `--model` is the user's own choice and outranks everything above (managed
            # default, smart-routing pick). Non-claude agents take it as the resolved model, which
            # Codex keeps an explicit --model in ctx.args and passes it to its CLI verbatim.
            if model and tool != "claude":
                resolved_model = model
        if model and tool == "claude" and not provider and not claude_inputs_from_configure:
            route_root_model = None
        # List the gateway's models in ug's own /model picker so GPT rows get the `[1m]` hint.
        # Claude Code's own discovery lists them without it, so they would run at 200K.
        # launch_only_auto_picker was settled above, where the speculative catalog started.
        if unmanaged_picker_catalog:
            discovered = _picker_catalog(
                picker_catalog_speculation,
                state,
                catalog_profile,
                picker_catalog_scope,
            )
            launch_catalog = discovered
            if discovered.model_ids:
                picker_catalog = claude_agent.default_model_picker_catalog(
                    state.get("claude_models") or {},
                    launch_model=model or forwarded_model,
                    discovered_catalog=discovered,
                )
        if (
            coding_agent_config_defaults
            and not claude_inputs_from_configure
            and not state.get("claude_static_models")
            and not relayed
        ):
            picker_catalog = claude_agent.default_model_picker_catalog(
                coding_agent_config_defaults,
                provider=provider,
                launch_model=model or forwarded_model or route_root_model,
                discovered_catalog=picker_catalog,
            )
        if first_codex_launch and not (provider or parent_schema or relayed or config_catalog):
            with spinner("Checking Codex availability..."):
                ok = check_gateway_endpoint(state, tool)
            if not ok:
                detail = _availability_failure_detail(tool, state)
                raise RuntimeError(f"Codex is not available on this workspace.{detail}")
        with (
            managed_files.managed_write_batch([TOOL_SPECS[tool]["display"]])
            if first_codex_launch
            else nullcontext()
        ):
            state = configure_tool(
                tool,
                state,
                resolved_model,
                provider=provider,
                provider_models=provider_models,
                picker_catalog=picker_catalog,
                relayed=relayed,
                route_root_model=route_root_model,
                custom_model=None,
                coding_agent_config_defaults=coding_agent_config_defaults,
                parent_schema=parent_schema,
                models_by_api=models_by_api,
            )
        if first_codex_launch:
            state["available_tools"] = list(set((state.get("available_tools") or []) + [tool]))
            save_state(state)
            source = _source_summary(tool, provider, parent_schema)
            if relayed:
                source += " (ChatGPT subscription)"
            _print_first_run_summary(tool, state, source)
        # A plain launch keeps Claude Code's own starting model, as its own picker did.
        if (
            picker_catalog
            and picker_catalog.model_ids
            and (managed is not None or provider or parent_schema)
        ):
            # Claude re-adds an out-of-catalog saved model to /model even when built-ins are
            # replaced. Keep the catalog launch-scoped and leave the user's settings alone.
            state["_claude_launch_picker_models"] = picker_catalog.model_ids
            if managed is None and (provider or parent_schema) and not model:
                # The permanent Default row should also resolve within the selected catalog.
                state["_claude_launch_default_model"] = (
                    claude_agent.default_model(
                        {"claude_models": map_claude_family_models(picker_catalog.model_ids)}
                    )
                    or picker_catalog.model_ids[0]
                )
        if not skip_preflight:
            refresh_downloaded_skills_on_launch(state)
        # Relayed = a Claude subscription: forward the model to Claude Code's own flag, like `-- --model X`.
        should_forward_relayed_model = (
            tool == "claude"
            and provider
            and relayed
            and relayed_forward_model
            and not forwarded_model
        )
        if should_forward_relayed_model:
            ctx.args = ["--model", relayed_forward_model, *ctx.args]
            forwarded_model = relayed_forward_model
        print_section(_launch_title(tool))
        if provider:
            print_kv("Provider", provider)
        if (
            tool in CAN_USE_CACHED_CONFIG_AGENTS
            and smart_routing_enabled
            and _smart_routing_supported(tool, provider)
        ):
            print_note(
                f"{TOOL_SPECS[tool]['display']} may require one-time hook review. Open "
                "`/hooks` and trust the ug routing hooks if prompted."
            )
        if tool in ("gemini", "opencode", "kilo", "pi"):
            print_note(
                f"{TOOL_SPECS[tool]['display']} token refresh is managed automatically "
                f"every 30 minutes while the session is running."
            )
        if recommendation is not None:
            _print_budget_panel(recommendation, tool, managed)
        # MDM can install native HTTP MCP entries, but Claude's proxy entries need the developer's
        # user config. Reconcile after sign-in when the workspace policy or agent set changes;
        # a failed attempt is retried on the next launch. Never rewrite MDM-owned files.
        if not self_managed_launch and not skip_preflight:
            _reconcile_managed_mcp_on_launch(state, managed, tool)
        if tool == AGENT_CLAUDE:
            if provider:
                state["_claude_launch_provider"] = provider
        elif codex_auth is not None:
            state = state.copy()
            if parent_schema:
                state["_codex_launch_parent_schema"] = parent_schema
            elif overriding_relay_service:
                state["_codex_launch_model_service"] = overriding_relay_service
            elif explicit_provider or managed_provider:
                state["_codex_launch_provider"] = explicit_provider or managed_provider
            if codex_auth.login_checked:
                state["_codex_launch_login_checked"] = True
        elif tool == AGENT_COPILOT:
            if provider:
                state[copilot_agent.LAUNCH_PROVIDER_SERVICE_KEY] = provider
            elif parent_schema:
                state[copilot_agent.LAUNCH_MODEL_LOCATION_KEY] = parent_schema
        launch_options = _launch_options(
            tool,
            ctx.args,
            smart_routing_enabled=smart_routing_enabled,
            explicit_prompt=explicit_prompt,
            # A developer's explicit model allows only subagent-only routing. A managed default is
            # the initial/fallback model and still participates in a routed session.
            user_pinned_model=model or forwarded_model,
            provider=provider,
            # Copilot picks its start model from its own catalog; the admin's or budget pick leads.
            # session_model is set for claude only.
            launch_model=managed_model if tool == "copilot" else session_model,
        )
        if tool == AGENT_CLAUDE:
            launch_options = replace(launch_options, claude_gateway_catalog=launch_catalog)
        elif codex_auth is not None:
            launch_options = replace(
                launch_options,
                codex_config_catalog=config_catalog,
                codex_managed_hooks=codex_auth.managed_hooks,
            )
        elif models_by_api is not None:
            launch_options = replace(
                launch_options,
                user_pinned_model=requested_provider_model,
                provider_models=models_by_api,
            )
        print_success(f"Starting {TOOL_SPECS[tool]['display']}")
        with _smart_routing_v2_flag(True if managed_smart_routing_applies else None, agent=tool):
            launch_agent(tool, state, ctx.args, options=launch_options)
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        print_err("Interrupted.")
        raise typer.Exit(130) from None
    finally:
        smart_routing_v2.restore_smart_routing_env(previous)


# Launch-only escape hatch for managed/headless launchers (e.g. omnigent) that
# have already run `ug configure`: skip the ~5-10s per-launch auth + AI
# Gateway re-validation, plus the Databricks CLI minimum-version check (whose
# `databricks aitools` floor otherwise false-positives on a usable public-preview
# build). Distinct from the configure-only `--skip-validate`, which skips the
# model smoke test.
SkipPreflightOption = Annotated[
    bool,
    typer.Option(
        "--skip-preflight",
        help="Skip the per-launch Databricks auth + Unity Gateway re-validation (and the "
        "Databricks CLI minimum-version check), trusting a prior `ug configure`.",
    ),
]

REFRESH_HELP = (
    "Refresh Databricks auth, gateway, models, managed config, and agent configuration before "
    "launching."
)

# Target this launch at a specific workspace, auto-configuring (and logging in)
# if it hasn't been set up yet — so a launch needs no prior `ug configure`.
WorkspaceOption = Annotated[
    str | None,
    typer.Option(
        "--workspace",
        help="Databricks workspace URL to launch against; sets up and authenticates it "
        "if not already configured.",
    ),
]

ForceAgentConfigOption = Annotated[
    bool,
    typer.Option(
        "--force-agent-config",
        hidden=True,
        help="Pull and apply workspace coding agent configs marked opt-in only.",
    ),
]


def _enable_force_agent_config(ctx: typer.Context, enabled: bool) -> None:
    if enabled:
        ctx.call_on_close(export_force_agent_config())


_PROMPT_SUFFIX_KEY = "ucode_explicit_prompt_suffix"

# Subcommands that launch an agent; a bare `ug` launches one too.
_AGENT_LAUNCH_COMMANDS = frozenset({*TOOL_ALIASES, "cursor", "cursor-ide", AGENT_GENIE})


class _PromptAwareCommand(TyperCommand):
    """Record an agent's ``--`` prompt separator before Click removes it."""

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        try:
            separator = args.index("--")
        except ValueError:
            pass
        else:
            ctx.meta[_PROMPT_SUFFIX_KEY] = tuple(args[separator + 1 :])
        return super().parse_args(ctx, args)


def _has_explicit_prompt(ctx: typer.Context) -> bool:
    suffix = ctx.meta.get(_PROMPT_SUFFIX_KEY)
    if not isinstance(suffix, tuple):
        return False
    suffix_args = list(suffix)
    return (
        ctx.args == suffix_args
        and len(suffix_args) <= 1
        and (not suffix_args or not suffix_args[0].startswith("-"))
    )


@app.callback(invoke_without_command=True)
def default(
    ctx: typer.Context,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            help="Show the ug version and exit.",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Print config files without writing them. Uses the last saved managed "
            "config instead of fetching a fresh one.",
        ),
    ] = False,
    skip_preflight: SkipPreflightOption = False,
    workspace: WorkspaceOption = None,
    force_agent_config: ForceAgentConfigOption = False,
    header: Annotated[
        list[str] | None,
        typer.Option(
            "--header",
            help="Extra `Name: value` header for this launch's Claude Code, Codex, and ug "
            "Databricks requests (repeatable). A header already sent keeps its value. An agent "
            "launch drops a Databricks-Custom-Coding-Agent inherited through UG_HEADERS; pass "
            "it here to set one.",
        ),
    ] = None,
) -> None:
    """Configure and launch coding agents through Databricks Unity Gateway."""
    command = ctx.invoked_subcommand or "launch"
    metrics.set_command(command)
    if ctx.invoked_subcommand is None:
        metrics.start_agent("unknown")
    elif command in TOOL_ALIASES:
        metrics.start_agent(TOOL_ALIASES[command])
    elif command in {"cursor", "cursor-ide", AGENT_GENIE}:
        metrics.start_agent(command)
    for number, line in enumerate(header or [], 1):
        if parse_header_line(line) is None:
            # Name only the flag's position: the value may be a token.
            print_err(f"--header #{number}: expected `Name: value` with a valid name and value.")
            raise typer.Exit(1)
    inherited = os.environ.get(UG_HEADERS_ENV_VAR, "")
    existing = inherited
    if ctx.invoked_subcommand is None or ctx.invoked_subcommand in _AGENT_LAUNCH_COMMANDS:
        # An inherited coding agent names whatever launched ug, such as an Isaac Claude Code
        # session, not the agent this launch starts; without it the gateway reads ug's User-Agent.
        existing = without_header(inherited, CODING_AGENT_HEADER)
    if header or existing != inherited:
        merged = "\n".join(filter(None, [existing, *(header or [])]))
        if merged:
            os.environ[UG_HEADERS_ENV_VAR] = merged
        else:
            os.environ.pop(UG_HEADERS_ENV_VAR, None)
    if ctx.invoked_subcommand != "revert":
        set_config_scope(load_config_scope())
    ctx.call_on_close(export_mdm_os())
    _enable_force_agent_config(ctx, force_agent_config)
    if ctx.invoked_subcommand is not None:
        return
    set_dry_run(dry_run)
    try:
        _launch_managed_default(
            ctx, dry_run=dry_run, skip_preflight=skip_preflight, workspace=workspace
        )
    except typer.Exit:
        # `typer.Exit` subclasses RuntimeError, so it has to be re-raised ahead of the handler
        # below. Otherwise a launch that already reported its own error is followed by
        # `print_err(str(exc))` printing the exit code — a bare, meaningless "ERROR 1".
        raise
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None


def _launch_managed_default(
    ctx: typer.Context,
    *,
    dry_run: bool,
    skip_preflight: bool,
    workspace: str | None,
) -> None:
    """Route bare ``ucode`` by whether the workspace publishes a managed config."""
    state = _launch_workspace_state(workspace)
    current = state.get("workspace")
    if not current:
        console.print(ctx.get_help())
        return
    install_databricks_cli(skip_version_check=skip_preflight)
    apply_pat_environment(state)
    coding_agent_config_feature_disabled = False
    if dry_run:
        managed = load_managed_state(state_workspace_key(state))
    else:
        with spinner("Loading..."):
            managed, coding_agent_config_feature_disabled = refresh_managed_config(
                state, allow_reauth=True
            )
    if coding_agent_config_feature_disabled:
        print_note(
            "Run `ug configure` to set up your coding agents, then launch one with "
            "`ug <agent>` (for example `ug claude`)."
        )
        return
    if not managed:
        _print_no_managed_config_guidance()
        return
    # The budget tier can move the org to a cheaper agent, so it outranks the config's
    # default_agent. Fetched here and handed to _launch_tool so it is read once per launch.
    recommendation = _fetch_budget_recommendation(state, managed)
    tool = recommended_agent(recommendation, managed) or next(
        iter(managed.get("enabled_agents") or {}), None
    )
    if not isinstance(tool, str) or not tool:
        raise RuntimeError(
            "Your workspace's managed config names no agent to launch. Ask an admin to set a "
            "default agent, or run `ug <agent>` directly."
        )
    _print_managed_summary(managed, state, tool, abridged=True)
    _launch_tool(
        tool,
        ctx,
        skip_preflight=skip_preflight,
        workspace_url=workspace,
        managed=managed,
        recommendation=recommendation,
        recommendation_fetched=True,
    )


def _print_no_managed_config_guidance() -> None:
    """Point the developer at per-user configure when no managed config is published."""
    print_note(
        "No managed coding agent config is published for this workspace. Run `ug configure` to "
        "set up your coding agents, then launch one with `ug <agent>` (for example `ug claude`)."
    )


@app.command(
    "codex",
    cls=_PromptAwareCommand,
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    rich_help_panel="Launch",
)
def codex_cmd(
    ctx: typer.Context,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="Route through a Unity Catalog Model Provider Service "
            "(<catalog>.<schema>.<name>). Skips Databricks model pinning; pass "
            "before any `--` separator.",
        ),
    ] = None,
    model_location: Annotated[
        str | None,
        typer.Option(
            "--model-location",
            help="Discover model services in `<catalog>.<schema>`. Example: main.default",
        ),
    ] = None,
    refresh: Annotated[
        bool,
        typer.Option(
            "--refresh",
            help=REFRESH_HELP,
        ),
    ] = False,
    skip_preflight: SkipPreflightOption = False,
    workspace: WorkspaceOption = None,
    force_agent_config: ForceAgentConfigOption = False,
    client_id: Annotated[
        str | None,
        typer.Option("--client-id", hidden=True, help="Custom OAuth client ID for Codex auth."),
    ] = None,
    redirect_url: Annotated[
        str | None,
        typer.Option(
            "--redirect-url", hidden=True, help="Custom OAuth callback URL for Codex auth."
        ),
    ] = None,
    scopes: Annotated[
        str | None,
        typer.Option("--scopes", hidden=True, help="Comma-separated custom OAuth scopes."),
    ] = None,
    enable_smart_routing: Annotated[
        bool,
        typer.Option("--enable-smart-routing", help="Enable smart routing for this session."),
    ] = False,
    disable_smart_routing: Annotated[
        bool,
        typer.Option("--disable-smart-routing", help="Disable smart routing for this session."),
    ] = False,
    smart_router_feedback: Annotated[
        str | None,
        typer.Option("--smart-router-feedback", hidden=True),
    ] = None,
    feedback_collected: Annotated[
        bool,
        typer.Option("--feedback-collected", hidden=True),
    ] = False,
) -> None:
    """Launch Codex via Databricks."""
    _enable_force_agent_config(ctx, force_agent_config)
    # Both flags cancel out: the launch behaves as if neither was passed.
    enable_smart_routing_flag = (
        None if enable_smart_routing == disable_smart_routing else enable_smart_routing
    )
    if _toggle_current_smart_routing_session(
        enable_smart_routing_flag,
        smart_router_feedback,
        agent=AGENT_CODEX,
        feedback_collected=feedback_collected,
    ):
        return
    try:
        custom_oauth = _custom_oauth_config(client_id, redirect_url, scopes)
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from exc
    # Read before the flag applies the version, which consumes the selector.
    routing_unsupported = (
        enable_smart_routing_flag is True
        and not smart_routing_config.enabled_version_routes(agent=AGENT_CODEX)
    )
    with _smart_routing_v2_flag(
        enable_smart_routing_flag, agent=AGENT_CODEX
    ) as routing_already_chosen:
        with _disable_smart_routing_for_subcommand("codex", ctx):
            _launch_tool(
                "codex",
                ctx,
                routing_already_chosen=routing_already_chosen,
                routing_unsupported=routing_unsupported,
                provider=provider,
                refresh=refresh,
                skip_preflight=skip_preflight,
                workspace_url=workspace,
                parent_schema=model_location,
                custom_oauth=custom_oauth,
            )


@app.command(
    "claude",
    cls=_PromptAwareCommand,
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    rich_help_panel="Launch",
)
def claude_cmd(
    ctx: typer.Context,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="Route through a Unity Catalog Model Provider Service "
            "(<catalog>.<schema>.<name>). Skips Databricks model pinning; pass "
            "before any `--` separator.",
        ),
    ] = None,
    model_location: Annotated[
        str | None,
        typer.Option(
            "--model-location",
            help="Discover model services in `<catalog>.<schema>`. Example: main.default",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            help="Launch on a specific Databricks model id (e.g. a UC "
            "`<catalog>.<schema>.<name>`). Passed to Claude Code's native `--model` option "
            "for this launch only. "
            "With --provider, pass a family (opus/sonnet/haiku) or a target the service allows to "
            "start on that tier instead of Claude Code's opus default. Pass before any `--` separator.",
        ),
    ] = None,
    refresh: Annotated[
        bool,
        typer.Option(
            "--refresh",
            help=REFRESH_HELP,
        ),
    ] = False,
    skip_preflight: SkipPreflightOption = False,
    workspace: WorkspaceOption = None,
    force_agent_config: ForceAgentConfigOption = False,
    client_id: Annotated[
        str | None,
        typer.Option("--client-id", hidden=True, help="Custom OAuth client ID for apiKeyHelper."),
    ] = None,
    redirect_url: Annotated[
        str | None,
        typer.Option(
            "--redirect-url", hidden=True, help="Custom OAuth callback URL for apiKeyHelper."
        ),
    ] = None,
    scopes: Annotated[
        str | None,
        typer.Option("--scopes", hidden=True, help="Comma-separated custom OAuth scopes."),
    ] = None,
    enable_smart_routing_flag: Annotated[
        bool | None,
        typer.Option(
            "--enable-smart-routing/--disable-smart-routing",
            help="Enable or disable Unity Gateway subagent model routing and Smart Router "
            "Orchestrator for this Claude Code launch or session.",
        ),
    ] = None,
    smart_router_feedback: Annotated[
        str | None,
        typer.Option("--smart-router-feedback", hidden=True),
    ] = None,
) -> None:
    """Launch Claude Code via Databricks."""
    _enable_force_agent_config(ctx, force_agent_config)
    if _toggle_current_smart_routing_session(
        enable_smart_routing_flag, smart_router_feedback, agent=AGENT_CLAUDE
    ):
        return
    try:
        custom_oauth = _custom_oauth_config(client_id, redirect_url, scopes)
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from exc
    with _smart_routing_v2_flag(
        enable_smart_routing_flag, agent=AGENT_CLAUDE
    ) as routing_already_chosen:
        with _disable_smart_routing_for_subcommand("claude", ctx):
            _launch_tool(
                "claude",
                ctx,
                routing_already_chosen=routing_already_chosen,
                provider=provider,
                model=model,
                refresh=refresh,
                skip_preflight=skip_preflight,
                workspace_url=workspace,
                parent_schema=model_location,
                custom_oauth=custom_oauth,
            )


@app.command(
    "gemini",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    rich_help_panel="Launch",
)
def gemini_cmd(
    ctx: typer.Context,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="Route through a Unity Catalog Model Provider Service "
            "(<catalog>.<schema>.<name>) that serves a Gemini model. Pass before any "
            "`--` separator.",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            help="Model to launch on. Under --provider, selects which of the service's "
            "target models to use. Pass before any `--` separator.",
        ),
    ] = None,
    skip_preflight: SkipPreflightOption = False,
    force_agent_config: ForceAgentConfigOption = False,
) -> None:
    """Launch Gemini CLI via Databricks."""
    _enable_force_agent_config(ctx, force_agent_config)
    _launch_tool("gemini", ctx, provider=provider, model=model, skip_preflight=skip_preflight)


@app.command(
    "opencode",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    rich_help_panel="Launch",
)
def opencode_cmd(
    ctx: typer.Context,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="Route through a Unity Catalog Model Provider Service "
            "(<catalog>.<schema>.<name>), offering only that service's models. "
            "Pass before any `--` separator.",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            "-m",
            help="Configured model ID or OpenCode provider/model for this launch. "
            "Pass before any `--` separator.",
        ),
    ] = None,
    skip_preflight: SkipPreflightOption = False,
    force_agent_config: ForceAgentConfigOption = False,
) -> None:
    """Launch OpenCode via Databricks."""
    _enable_force_agent_config(ctx, force_agent_config)
    _launch_tool("opencode", ctx, provider=provider, model=model, skip_preflight=skip_preflight)


@app.command(
    "kilo",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    rich_help_panel="Launch",
)
def kilo_cmd(
    ctx: typer.Context,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="Route through a Unity Catalog Model Provider Service "
            "(<catalog>.<schema>.<name>), offering only that service's models. "
            "Pass before any `--` separator.",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            "-m",
            help="Configured model ID or Kilo provider/model for this launch. "
            "Pass before any `--` separator.",
        ),
    ] = None,
    skip_preflight: SkipPreflightOption = False,
    force_agent_config: ForceAgentConfigOption = False,
) -> None:
    """Launch Kilo via Databricks."""
    _enable_force_agent_config(ctx, force_agent_config)
    _launch_tool("kilo", ctx, provider=provider, model=model, skip_preflight=skip_preflight)


@app.command(
    "copilot",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    rich_help_panel="Launch",
)
def copilot_cmd(
    ctx: typer.Context,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="Route through a Unity Catalog Model Provider Service "
            "(<catalog>.<schema>.<name>); `/model` then lists that service's models.",
        ),
    ] = None,
    model_location: Annotated[
        str | None,
        typer.Option(
            "--model-location",
            help="Discover model services in `<catalog>.<schema>`. Example: main.default",
        ),
    ] = None,
    skip_preflight: SkipPreflightOption = False,
    workspace: WorkspaceOption = None,
    force_agent_config: ForceAgentConfigOption = False,
) -> None:
    """Launch GitHub Copilot CLI via Databricks."""
    _enable_force_agent_config(ctx, force_agent_config)
    _launch_tool(
        "copilot",
        ctx,
        provider=provider,
        skip_preflight=skip_preflight,
        workspace_url=workspace,
        parent_schema=model_location,
    )


@app.command(
    "pi",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    rich_help_panel="Launch",
)
def pi_cmd(
    ctx: typer.Context,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="Route through a Unity Catalog Model Provider Service "
            "(<catalog>.<schema>.<name>), offering only that service's models. Any other "
            "value, such as databricks-openai, is Pi's own option and goes to Pi. "
            "Pass before any `--` separator.",
        ),
    ] = None,
    skip_preflight: SkipPreflightOption = False,
    force_agent_config: ForceAgentConfigOption = False,
) -> None:
    """Launch Pi coding agent via Databricks."""
    _enable_force_agent_config(ctx, force_agent_config)
    if provider is not None and not is_valid_catalog_schema_name(provider):
        # Pi has a `--provider` of its own, as in `databricks-openai`; such values still reach it.
        ctx.args[:0] = ["--provider", provider]
        provider = None
    _launch_tool("pi", ctx, provider=provider, skip_preflight=skip_preflight)


@app.command(
    "antigravity",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    rich_help_panel="Launch",
)
def antigravity_cmd(
    ctx: typer.Context,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="Route through a Unity Catalog Model Provider Service "
            "(<catalog>.<schema>.<name>) that serves a Gemini model. Pass before any "
            "`--` separator.",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            help="Model to launch on: a Databricks model ID (system.ai.gemini-3-8-flash, "
            "system.ai.claude-opus-5-5) or a Gemini model's Antigravity name "
            "(gemini-3.8-flash). Models other than Gemini "
            "start a session without Gemini models. Under --provider, selects which of the "
            "service's target models to use. Pass before any `--` separator.",
        ),
    ] = None,
    skip_preflight: SkipPreflightOption = False,
    force_agent_config: ForceAgentConfigOption = False,
) -> None:
    """Launch Google Antigravity CLI (agy) via Databricks."""
    _enable_force_agent_config(ctx, force_agent_config)
    _launch_tool("antigravity", ctx, provider=provider, model=model, skip_preflight=skip_preflight)


# `ug agy` matches the agent's own binary name; it is the same command, kept out of help.
app.command(
    "agy",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    hidden=True,
)(antigravity_cmd)


@app.command(
    AGENT_GENIE,
    context_settings={
        "allow_extra_args": True,
        "ignore_unknown_options": True,
        "allow_interspersed_args": False,
    },
    rich_help_panel="Launch",
)
def genie_cmd(ctx: typer.Context) -> None:
    """Launch Genie Code CLI using its own Databricks authentication."""
    from ucode.agents import genie
    from ucode.launcher import exec_or_spawn

    try:
        if ctx.parent is not None and ctx.parent.params.get("workspace"):
            raise RuntimeError(
                "`ug genie` selects its workspace in Genie Code CLI. "
                "Select the workspace in Genie and run `ug genie` without `--workspace`."
            )
        binary = genie.resolve_binary()
        if not binary:
            if not prompt_yes_no_default(
                "Genie Code CLI is not installed. Install it using the official installer "
                "(which may update your PATH)?",
                default=False,
            ):
                raise RuntimeError(
                    "Install Genie Code CLI from https://docs.databricks.com/aws/en/"
                    "genie-code/genie-code-cli, then re-run `ug genie`."
                )
            with metrics.measure(
                metrics.DEPENDENCY_INSTALL_DURATION_MS,
                operation=metrics.DEPENDENCY_INSTALL_OPERATION,
                dependency=AGENT_GENIE,
                action="install",
            ):
                genie.install_binary()
            binary = genie.resolve_binary()
            if not binary:
                raise RuntimeError("Genie installation completed, but `genie` could not be found.")
        state = load_state()
        if state.get("workspace") and AGENT_GENIE in (state.get("mcp_clients") or []):
            print_note(
                "Genie selects its own workspace. Choose the workspace configured in ug "
                "when using the MCP servers ug registered."
            )
        previous_launcher = os.environ.get("GENIE_LAUNCHER")
        os.environ["GENIE_LAUNCHER"] = "ug"
        try:
            exec_or_spawn([binary, *ctx.args])
        finally:
            if previous_launcher is None:
                os.environ.pop("GENIE_LAUNCHER", None)
            else:
                os.environ["GENIE_LAUNCHER"] = previous_launcher
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None
    except OSError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(f"Could not start Genie Code CLI: {exc}")
        raise typer.Exit(1) from None
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err("Genie installation failed. Check the installer output and try again.")
        raise typer.Exit(1) from None


_CURSOR_EXPERIMENTAL_WARNING = (
    "`--experimental` Cursor LLM Gateway support is temporary and may change or be removed "
    "before general availability."
)


@app.command(
    "cursor",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    rich_help_panel="Launch",
)
def cursor_cmd(
    ctx: typer.Context,
    experimental: Annotated[
        bool,
        typer.Option(
            "--experimental",
            hidden=True,
            help="Experimental: configure Cursor's LLM Gateway key helper "
            "(requires Cursor CLI 2026.12.14+).",
        ),
    ] = False,
) -> None:
    """Launch Cursor Agent.

    Cursor is MCP-only by default: `cursor-agent` runs models on your own Cursor
    account, and Databricks MCP servers (in `~/.cursor/mcp.json`) authenticate
    through `ug mcp-proxy`.
    """
    from ucode.agents import cursor

    try:
        cursor_bin = shutil.which(cursor.CURSOR_BINARY)
        if not cursor_bin:
            raise RuntimeError(
                f"`{cursor.CURSOR_BINARY}` was not found on PATH. Install Cursor Agent "
                "(https://cursor.com/cli), then re-run `ug cursor`."
            )
        print_section("Unity Gateway with Cursor")
        if experimental:
            print_warning(_CURSOR_EXPERIMENTAL_WARNING)
            print_note(
                f"Experimental LLM Gateway mode: requires Cursor CLI "
                f"{cursor.MINIMUM_GATEWAY_CLI_VERSION_STR}+ with LLM Gateway "
                "(Client Token Local) enabled in Cursor Team Settings; MCP servers use ~/.cursor/mcp.json."
            )
        else:
            print_note(
                "Cursor runs models on your Cursor account; its Databricks MCP servers "
                "authenticate through `ug mcp-proxy`."
            )
        print_success("Starting Cursor Agent")
        cursor.launch(load_state(), ctx.args, binary=cursor_bin, experimental=experimental)
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        print_err("Interrupted.")
        raise typer.Exit(130) from None


@app.command(
    "cursor-ide",
    hidden=True,
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    rich_help_panel="Launch",
)
def cursor_ide_cmd(
    ctx: typer.Context,
    experimental: Annotated[
        bool,
        typer.Option(
            "--experimental",
            hidden=True,
            help="Required: opt in to experimental Cursor IDE LLM Gateway support "
            "(requires Cursor IDE 3.34+).",
        ),
    ] = False,
) -> None:
    """Launch Cursor IDE with the Unity Gateway LLM Gateway key helper (experimental)."""
    from ucode.agents.desktop import cursor_ide

    try:
        if not experimental:
            raise RuntimeError(
                "`ug cursor-ide` is experimental and requires `--experimental` "
                f"(Cursor IDE {cursor_ide.MINIMUM_GATEWAY_IDE_VERSION_STR}+ with LLM Gateway "
                "enabled in Cursor Team Settings). Run `ug cursor-ide --experimental`."
            )
        print_section("Unity Gateway with Cursor IDE")
        print_warning(_CURSOR_EXPERIMENTAL_WARNING)
        print_note(
            f"Experimental LLM Gateway mode: requires Cursor IDE "
            f"{cursor_ide.MINIMUM_GATEWAY_IDE_VERSION_STR}+ with LLM Gateway "
            "(Client Token Local) enabled in Cursor Team Settings; MCP servers use ~/.cursor/mcp.json."
        )
        cursor_ide.launch(load_state(), ctx.args)
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        print_err("Interrupted.")
        raise typer.Exit(130) from None


@configure_app.callback(invoke_without_command=True)
def configure(
    ctx: typer.Context,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print config files without writing them.")
    ] = False,
    agent: Annotated[
        str | None,
        typer.Option(
            "--agent",
            help="Configure only the named agent (e.g. claude, codex, gemini, opencode, kilo, "
            "copilot, pi, antigravity).",
        ),
    ] = None,
    agents: Annotated[
        str | None,
        typer.Option(
            "--agents",
            help="Configure a comma-separated list of agents without prompting (e.g. claude,codex,copilot).",
        ),
    ] = None,
    workspace: Annotated[
        str | None,
        typer.Option(
            "--workspace",
            help="Configure a single workspace without prompting. "
            "Defaults to the UG_WORKSPACE environment variable when set.",
        ),
    ] = None,
    workspaces: Annotated[
        str | None,
        typer.Option(
            "--workspaces",
            hidden=True,
            help="Deprecated alias of --workspace, kept for backward compatibility. "
            "Takes a single workspace URL.",
        ),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="Use a Databricks CLI profile for authentication. Without --workspace, "
            "the existing profile's host from ~/.databrickscfg supplies the "
            "workspace URL. Auth behaves like --workspace: OAuth login is forced "
            "unless --use-pat is also passed.",
        ),
    ] = None,
    profiles: Annotated[
        str | None,
        typer.Option(
            "--profiles",
            hidden=True,
            help="Deprecated alias of --profile, kept for backward compatibility. "
            "Takes a single Databricks CLI profile.",
        ),
    ] = None,
    use_pat: Annotated[
        bool,
        typer.Option(
            "--use-pat",
            help="Authenticate with the personal access token stored in "
            "~/.databrickscfg for the selected profile instead of OAuth. "
            "Requires --profile; no interactive login is run. Intended for "
            "CI / headless environments.",
        ),
    ] = False,
    client_id: Annotated[
        str | None,
        typer.Option("--client-id", hidden=True, help="Custom OAuth client ID for apiKeyHelper."),
    ] = None,
    redirect_url: Annotated[
        str | None,
        typer.Option(
            "--redirect-url",
            hidden=True,
            help="Custom OAuth callback URL for apiKeyHelper.",
        ),
    ] = None,
    scopes: Annotated[
        str | None,
        typer.Option(
            "--scopes",
            hidden=True,
            help="Comma-separated custom OAuth scopes for apiKeyHelper.",
        ),
    ] = None,
    skip_validate: Annotated[
        bool,
        typer.Option(
            "--skip-validate",
            hidden=True,
            help="Deprecated and ignored: agent validation has been removed. "
            "Accepted for backward compatibility so existing scripts keep working.",
        ),
    ] = False,
    skip_unavailable: Annotated[
        bool,
        typer.Option(
            "--skip-unavailable",
            hidden=True,
            help="Deprecated and ignored: configure already skips unavailable agents. "
            "Accepted for backward compatibility.",
        ),
    ] = False,
    enable_databricks_ai_tools: Annotated[
        bool | None,
        typer.Option(
            "--enable-databricks-ai-tools/--disable-databricks-ai-tools",
            help="Install Databricks AI Tools (skills + plugins that teach agents to use "
            "Databricks) for the configured agents. Installation is configure-only and off "
            "by default; pass --enable-databricks-ai-tools to opt in. Skipped when your "
            "workspace has an admin-managed config.",
        ),
    ] = None,
    enable_server_side_web_search: Annotated[
        bool | None,
        typer.Option(
            "--enable-server-side-web-search/--disable-server-side-web-search",
            help="Claude Code: use the Unity Gateway's server-side web search instead of ug's "
            "`web_search` MCP, saved for later `ug claude` launches. Omit to keep the saved "
            "choice (off by default).",
        ),
    ] = None,
    tls_trust_store: Annotated[
        str | None,
        typer.Option(
            "--tls-trust-store",
            help="Certificates ug's own HTTPS requests trust: 'os' (the operating system's "
            "trust store, the default, which includes a TLS-inspection proxy's root) or "
            "'python' (Python's certificate chain). Saved for later `ug` commands; "
            "UG_TLS_TRUST_STORE overrides it. Omit to keep the saved choice.",
        ),
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="Route through a Unity Catalog Model Provider Service "
            "(`<catalog>.<schema>.<name>`) instead of Databricks-hosted models. Applies with "
            "--agent or --agents for claude, codex, gemini, or copilot (Copilot CLI and VS "
            "Code). Cannot be combined with --model-location.",
        ),
    ] = None,
    model_location: Annotated[
        str | None,
        typer.Option(
            "--model-location",
            help="Discover models from a Unity Catalog schema (`<catalog>.<schema>`, e.g. "
            "main.default) instead of system.ai. Applies with --agent or --agents for claude, "
            "codex, or copilot (Copilot CLI, VS Code and app). Cannot be combined with --provider.",
        ),
    ] = None,
    no_vscode: Annotated[
        bool,
        typer.Option(
            "--no-vscode",
            help="Set up only the Copilot CLI. By default, configuring copilot also sets up "
            "Copilot Chat in VS Code.",
        ),
    ] = False,
    vscode_code: Annotated[
        str | None,
        typer.Option(
            "--vscode-code",
            hidden=True,
            help="The desktop VS Code's `code` command to set up, when the one ug finds is "
            "another product's. `UG_VSCODE_CODE` does the same for every run.",
        ),
    ] = None,
    mcp: Annotated[
        str | None,
        typer.Option(
            "--mcp",
            help="Also register the given Databricks MCP service(s) for the configured "
            "coding agents, in one command. Pass a comma-separated list of fully-qualified "
            "names like `system.ai.slack`. Combine with --agents to set up an agent and its "
            "MCP servers together (e.g. `--agents claude --mcp system.ai.slack`); use without "
            "--agents for MCP-only clients such as Cursor.",
        ),
    ] = None,
    skip_upgrade: Annotated[
        bool,
        typer.Option(
            "--skip-upgrade",
            hidden=True,
            help="Deprecated and ignored: agents are updated only when required for "
            "compatibility. Accepted for backward compatibility.",
        ),
    ] = False,
    global_scope: Annotated[
        bool,
        typer.Option(
            "--global",
            help="Write only machine-wide Claude Code/Codex settings and Kilo Code/OpenCode admin "
            "keys and, on macOS, provision Claude "
            "Desktop through MDM, requesting sudo when needed. Leave per-user agent settings alone. "
            "When the workspace publishes an agent configuration, rebuild the machine-wide files "
            "from it (see docs/admin-managed-settings-reference.md). "
            "Desktop MDM requires a shared runtime; without --global, Desktop writes only user-level files.",
        ),
    ] = False,
    user_scope: Annotated[
        bool,
        typer.Option(
            "--user",
            help="Use user settings and Claude Desktop marketplace sources, without machine-wide writes. "
            "The choice is saved for later commands.",
        ),
    ] = False,
    mdm: Annotated[
        bool,
        typer.Option(
            "--mdm",
            help="Mark this machine as provisioned through MDM in the machine-wide Unity Gateway "
            "managed settings; `ug` then adds `mdm` to its User-Agent and sets MDM_OS. Configure "
            "without it clears the mark. Ignored with --user.",
        ),
    ] = False,
    skip_installs: Annotated[
        bool,
        typer.Option(
            "--skip-installs",
            help="Never install, update, or downgrade a coding agent, so a provisioning script "
            "can write the settings files before the agents are installed. Configure still "
            "writes every config it can and warns, per agent, about anything it couldn't set up "
            "because the agent isn't installed.",
        ),
    ] = False,
    verbose: Annotated[
        str,
        typer.Option(
            "--verbose",
            help="Output verbosity: 'normal' (default) renders decorative panels; "
            "'low' prints terse single-line status instead.",
        ),
    ] = "normal",
    principal: Annotated[
        str | None,
        typer.Option(
            "--principal",
            help="With --global: resolve CodingAgentConfig overrides for this user email or "
            "username (groups resolved server-side).",
        ),
    ] = None,
    group: Annotated[
        str | None,
        typer.Option(
            "--group",
            help="With --global: resolve CodingAgentConfig overrides for a comma-separated list "
            "of group names (cannot be combined with --principal).",
        ),
    ] = None,
    from_file: Annotated[
        str | None,
        typer.Option(
            "--from-file",
            help="With --global --dry-run: preview the machine-wide files a draft agent "
            "configuration (the JSON `ug export` writes) produces, instead of the published one.",
        ),
    ] = None,
    preserve_sessions: Annotated[
        bool,
        typer.Option(
            "--preserve-sessions",
            help="Skip writing files (and binary updates) that break or disrupt running agent "
            "sessions, warning only when pending changes were not written.",
        ),
    ] = False,
    force_agent_config: ForceAgentConfigOption = False,
) -> None:
    """Configure workspace URL and Unity Gateway."""
    _enable_force_agent_config(ctx, force_agent_config)
    if ctx.invoked_subcommand is not None:
        return
    requested_agents = [agent] if agent is not None else (agents or "").split(",")
    if use_pat and any(value.strip().lower() == AGENT_GENIE for value in requested_agents):
        print_err("Genie Code CLI requires an OAuth user profile. Remove `--use-pat`.")
        raise typer.Exit(1)
    if verbose not in ("normal", "low"):
        print_err("--verbose must be one of: normal, low.")
        raise typer.Exit(2)
    set_dry_run(dry_run)
    set_verbosity(verbose)
    if tls_trust_store is not None:
        _configure_tls_trust_store(tls_trust_store)
    if from_file is not None and not (global_scope and dry_run):
        print_err("--from-file previews a draft, so it requires --global --dry-run.")
        raise typer.Exit(2)
    principal, groups = _validate_override_target(principal, group, from_file)
    if (principal is not None or groups) and not (global_scope and not user_scope):
        if user_scope:
            print_err(
                "--principal and --group require --global, so they cannot be combined with --user."
            )
        else:
            print_err(
                "--principal and --group require --global: they resolve the machine-wide policy "
                "for another principal, never your own per-user settings."
            )
        raise typer.Exit(2)
    set_preserve_sessions(preserve_sessions)
    request_managed_config_target(principal, groups)
    request_skip_agent_installs(skip_installs)
    if global_scope and not user_scope:
        # Raises typer.Exit when the workspace publishes an agent configuration; otherwise the
        # merge below runs as before.
        try:
            _configure_global_from_agent_config(
                from_file=from_file,
                dry_run=dry_run,
                workspace=workspace if workspace is not None else workspaces,
                profile=profile if profile is not None else profiles,
                agent=agent,
                agents=agents,
                mdm=mdm,
                conflicting={
                    "--use-pat": use_pat,
                    "--client-id": client_id is not None,
                    "--mcp": mcp is not None,
                    "--provider": provider is not None,
                    "--model-location": model_location is not None,
                    "--enable-databricks-ai-tools": bool(enable_databricks_ai_tools),
                    "--enable-server-side-web-search": enable_server_side_web_search is not None,
                },
            )
        except BaseException:
            set_preserve_sessions(False)
            request_managed_config_target()
            request_skip_agent_installs(False)
            raise
    try:
        if global_scope and user_scope:
            raise RuntimeError("Use either --global or --user, not both.")
        scope = "user" if user_scope else "global"
        set_config_scope(scope)
        request_mdm_os(mdm)
        if global_scope:
            _check_machine_wide_only_request(
                mcp=mcp, enable_databricks_ai_tools=enable_databricks_ai_tools
            )
            set_machine_wide_only(True)
            if agent is None or agents is None:
                agent, agents = _drop_per_user_agents(agent, agents)
                if agent is None and agents == "":
                    # Every requested agent has only per-user settings: nothing to write.
                    save_requested_mdm_os()
                    return
        claude_agent.request_explicit_configure()
        request_explicit_managed_writes()
        if not claude_agent.auto_configuration_enabled():
            claude_agent.cleanup_auto_configuration()
        codex_agent.request_explicit_configure()
        request_vscode_with_copilot(not no_vscode)
        request_vscode_code(vscode_code)
        custom_oauth = _custom_oauth_config(client_id, redirect_url, scopes)
        if custom_oauth is not None and use_pat:
            raise RuntimeError("--client-id cannot be combined with --use-pat.")
        if model_location is not None and provider is not None:
            raise RuntimeError("--model-location and --provider cannot be combined.")
        if model_location is not None and not is_valid_catalog_schema(model_location):
            raise RuntimeError("--model-location must be <catalog>.<schema>, e.g. main.default.")
        if provider is not None and not is_valid_catalog_schema_name(provider):
            raise RuntimeError(
                "--provider must be <catalog>.<schema>.<name>, e.g. main.default.anthropic."
            )
        if model_location is not None and agent is None and agents is None:
            raise RuntimeError("--model-location requires --agent or --agents.")
        if provider is not None and agent is None and agents is None:
            raise RuntimeError("--provider requires --agent or --agents.")
        if model_location is not None or provider is not None:
            # Cursor is MCP-only: it may share the run, but it has no models to take a source.
            requested = (
                [normalize_tool(agent)]
                if agent is not None
                else [
                    normalize_tool(name)
                    for name in (raw.strip().lower() for raw in (agents or "").split(","))
                    if name and name not in {"cursor", "cursor-ide", AGENT_GENIE}
                ]
            )
            _reject_unsupported_model_source(
                requested, model_location=model_location, provider=provider
            )
        install_databricks_cli()
        if agent is not None and agents is not None:
            raise RuntimeError("Use either --agent or --agents, not both.")
        if agent is not None and agent.strip().lower() in {AGENT_GENIE, "cursor", "cursor-ide"}:
            agents, agent = agent.strip().lower(), None
        # --workspaces / --profiles are deprecated aliases of the singular flags.
        if workspace is not None and workspaces is not None:
            raise RuntimeError("Use either --workspace or --workspaces, not both.")
        if profile is not None and profiles is not None:
            raise RuntimeError("Use either --profile or --profiles, not both.")
        workspace = workspace if workspace is not None else workspaces
        profile = profile if profile is not None else profiles
        if workspace is None and profile is None:
            workspace = os.environ.get("UG_WORKSPACE") or None
        if use_pat and profile is None:
            raise RuntimeError(
                "--use-pat requires --profile. Pass the PAT-backed Databricks CLI "
                "profile explicitly, e.g. `ug configure --profile DEFAULT --use-pat`."
            )
        if profile is not None:
            workspace_entries = _parse_profile_option(profile, workspace=workspace, use_pat=use_pat)
        else:
            workspace_entries = (
                _parse_workspace_option(workspace) if workspace is not None else None
            )
        flag_driven_workspace = workspace_entries is not None
        # Only forward the opt-in flags when set so existing call expectations
        # (and defaults) stay unchanged for the common interactive path.
        skip_kwargs: dict = {}
        if use_pat:
            skip_kwargs["use_pat"] = True
        if enable_databricks_ai_tools is not None:
            skip_kwargs["databricks_ai_tools_enabled"] = enable_databricks_ai_tools
        if custom_oauth is not None:
            skip_kwargs["custom_oauth"] = custom_oauth
        if model_location is not None:
            skip_kwargs["model_location"] = model_location
        if provider is not None:
            skip_kwargs["provider"] = provider
        if enable_server_side_web_search is not None:
            skip_kwargs["claude_server_side_web_search"] = enable_server_side_web_search
        # Set True only in the fully-interactive branch below; gates the optional
        # MCP setup prompt so flag-driven / scripted runs are never interrupted.
        fully_interactive = False
        combined_optional_setup = False
        previous_workspace = state_workspace_key(load_state())
        if agent is not None:
            tool = normalize_tool(agent)
            install_tool_binary(
                tool,
                strict=True,
            )
            if workspace_entries is None:
                configure_workspace_command(tool, **skip_kwargs)
            else:
                configure_workspace_command(
                    tool,
                    workspaces=workspace_entries,
                    **skip_kwargs,
                )
        elif agents is not None:
            # Cursor is MCP-only (no model routing), so it can't go through the
            # model-agent configure path. Split it out: model agents configure
            # normally; cursor only needs workspace state established here, and
            # its MCP servers are added separately via `ug mcp add`
            # (which picks cursor up through MCP_ONLY_CLIENTS). If cursor is the
            # only agent, do a workspace-only configure so that a later `ug mcp
            # add` run has a current workspace to target.
            requested = [a.strip().lower() for a in agents.split(",") if a.strip()]
            wants_cursor = "cursor" in requested or "cursor-ide" in requested
            wants_genie = AGENT_GENIE in requested
            model_agent_names = ",".join(
                a for a in requested if a not in {"cursor", "cursor-ide", AGENT_GENIE}
            )
            mcp_states = None
            if model_agent_names:
                selected_tools = _parse_agents_option(model_agent_names)
                client_kwargs: dict[str, bool] = {}
                if wants_genie:
                    client_kwargs["genie_client"] = True
                if wants_cursor:
                    client_kwargs["cursor_client"] = True
                if workspace_entries is None:
                    configure_workspace_command(
                        selected_tools=selected_tools,
                        **skip_kwargs,
                        **client_kwargs,
                    )
                else:
                    configure_workspace_command(
                        selected_tools=selected_tools,
                        workspaces=workspace_entries,
                        **skip_kwargs,
                        **client_kwargs,
                    )
            elif wants_cursor or wants_genie:
                # Cursor / Genie only: establish workspace state without the model picker.
                mcp_states = _configure_shared_workspace_states(
                    workspace_entries or [_prompt_for_configuration(None)],
                    tools=[],
                    force_login=not use_pat and not wants_genie,
                    use_pat=use_pat,
                    custom_oauth=custom_oauth,
                    claude_server_side_web_search=enable_server_side_web_search,
                )
            else:
                # Neither model agents nor cursor -> empty/invalid --agents list.
                _parse_agents_option(agents)
            if mcp_states is not None:
                _restore_mcp_after_workspace_switch(previous_workspace, mcp_states[0])
            if (wants_genie or wants_cursor) and not model_agent_names:
                state = load_state()
                extra_agents: set[str] = set()
                if wants_genie:
                    extra_agents.add(AGENT_GENIE)
                if wants_cursor:
                    extra_agents.add("cursor")
                if state.get("workspace"):
                    managed, _ = _refresh_configured_policy(state, previous_workspace)
                    # No model agent is named, so under `--user` the MCP sync below reaches no
                    # enabled agent's managed file and nothing here can refuse.
                    note_user_scope_over_managed_config(
                        state.get("workspace"), managed, tools=sorted(extra_agents)
                    )
                    if wants_genie:
                        from ucode.agents import genie

                        genie.register_setup()
                    state["mcp_clients"] = sorted(
                        set(state.get("mcp_clients") or []) | extra_agents
                    )
                    save_state(state)
                    if not is_dry_run():
                        if wants_genie:
                            # Under `--user` this syncs no enabled agent, so no managed file is written.
                            synced = _user_scope_sync_agents(managed, [])
                            _configure_managed_mcp_servers(
                                managed,
                                extra_agents=extra_agents,
                                **({"selected_agents": synced} if synced is not None else {}),
                            )
                            _configure_managed_skills(managed)
                        else:
                            # Cursor-only configure touches only ~/.cursor/mcp.json, never
                            # Claude/Codex OS-managed settings.
                            _configure_managed_mcp_servers(managed, only_agents={"cursor"})
            if wants_genie and not is_dry_run():
                from ucode.skills_download import sync_genie_downloaded_skills

                try:
                    sync_genie_downloaded_skills(load_state())
                except (OSError, RuntimeError) as exc:
                    print_warning(f"Could not copy downloaded skills to Genie: {exc}")
        elif mcp is not None:
            # MCP-only: `--mcp` without --agent(s) (e.g. Cursor, which isn't a
            # model agent, or adding MCP servers to an already-configured setup).
            # Configure just the workspace — no interactive agent picker — so the
            # `--mcp` registration below has a current workspace to target.
            if workspace_entries is None:
                workspace_entries = [_prompt_for_configuration(None)]
            mcp_states = _configure_shared_workspace_states(
                workspace_entries,
                tools=[],
                force_login=not use_pat,
                use_pat=use_pat,
                custom_oauth=custom_oauth,
                claude_server_side_web_search=enable_server_side_web_search,
            )
            _restore_mcp_after_workspace_switch(previous_workspace, mcp_states[0])
        else:
            # Tool binaries are installed after the user picks which agents
            # they want, in configure_workspace_command.
            # MCP servers, skills, and plugins are per-user, so `--global` doesn't offer them.
            combined_optional_setup = (
                not flag_driven_workspace
                and enable_databricks_ai_tools is None
                and not machine_wide_only()
            )
            if combined_optional_setup:
                skip_kwargs["offer_optional_setup"] = True
            if workspace_entries is None:
                configure_workspace_command(**skip_kwargs)
            else:
                configure_workspace_command(
                    workspaces=workspace_entries,
                    **skip_kwargs,
                )
            # Only the no-agent, no-workspace path is truly interactive (the user
            # picked agents/workspace via prompts); that's where we offer the MCP
            # step below. Flag-driven runs stay scriptable.
            fully_interactive = not flag_driven_workspace and not machine_wide_only()
        if mcp is not None:
            # The workspace + agents were just configured above, so the current
            # workspace state now lists the agents whose MCP configs we should
            # write. `--mcp` takes fully-qualified service names, which
            # `configure_mcp_command` locates and registers without a picker
            # (bare short names would need --location, which we don't accept here).
            services = {name.strip() for name in mcp.split(",") if name.strip()}
            if not services:
                raise RuntimeError(
                    "--mcp needs at least one fully-qualified MCP service name, e.g. "
                    "`--mcp system.ai.slack`."
                )
            bare = sorted(name for name in services if name.count(".") < 2)
            if bare:
                raise RuntimeError(
                    "--mcp names must be fully qualified `<catalog>.<schema>.<name>` "
                    f"(got: {', '.join(bare)}). Use `ug mcp add` for the "
                    "interactive picker."
                )
            configure_mcp_command(services=services)
            _sync_claude_cowork_plugin()
        if (
            fully_interactive
            and not combined_optional_setup
            and not dry_run
            and prompt_yes_no("Configure MCP servers now?")
        ):
            configure_mcp_command()
            _sync_claude_cowork_plugin()
        save_requested_mdm_os()
        save_config_scope(scope)
    except typer.Exit:
        # `typer.Exit` subclasses RuntimeError, so it has to be re-raised ahead of the handler
        # below. Otherwise a clean exit (e.g. `_reject_configure_under_managed_config` under a
        # managed config) is followed by `print_err(str(exc))` printing the exit code — a bare,
        # meaningless "ERROR 0".
        raise
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        print_err("Interrupted.")
        raise typer.Exit(130) from None
    finally:
        set_preserve_sessions(False)
        set_machine_wide_only(False)
        request_mdm_os(None)
        request_managed_config_target()
        request_skip_agent_installs(False)


def _validate_override_target(
    principal: str | None, group: str | None, from_file: str | None
) -> tuple[str | None, list[str]]:
    """Normalize ``--principal`` / ``--group``, exiting 2 on an invalid combination."""
    groups: list[str] = []
    if principal is not None:
        principal = principal.strip()
        if not principal:
            print_err("--principal must be a non-empty user email or username.")
            raise typer.Exit(2)
    if group is not None:
        names = [name.strip() for name in group.split(",")]
        if not all(names):
            print_err("--group must be a comma-separated list of non-empty group names.")
            raise typer.Exit(2)
        groups = list(dict.fromkeys(names))
    if principal is not None and groups:
        print_err(
            "--principal and --group cannot be combined; when --principal is provided, groups "
            "are resolved server-side."
        )
        raise typer.Exit(2)
    if from_file is not None and (principal is not None or groups):
        print_err("--principal and --group cannot be combined with --from-file.")
        raise typer.Exit(2)
    return principal, groups


def _global_workspace(workspace: str | None, profile: str | None) -> str | None:
    """The workspace a ``ug configure --global`` run targets without prompting, if one is known."""
    if workspace is None and profile is None:
        workspace = os.environ.get("UG_WORKSPACE") or None
    if workspace is None and profile is not None:
        workspace = _parse_profile_option(profile)[0][0]
    if workspace is None and (marker := managed_files.published_agent_config_marker()) is not None:
        saved = marker.get("workspace")
        workspace = saved if isinstance(saved, str) and saved else None
    return workspace


def _configure_global_from_agent_config(
    *,
    from_file: str | None,
    dry_run: bool,
    workspace: str | None,
    profile: str | None,
    agent: str | None,
    agents: str | None,
    mdm: bool,
    conflicting: dict[str, bool],
) -> None:
    """A managed run: ``ug configure --global`` on a workspace that publishes an agent configuration.

    Rebuilds each supported agent's machine-wide files from the configuration and the ownership
    tables (see :mod:`ucode.published_agent_config`), provisions Claude Desktop on macOS and
    Windows, and exits with the documented code. When no published agent configuration was used on
    this machine yet, it returns without doing anything if the workspace publishes no configuration
    or isn't known, so the caller's merge runs as before.
    """
    from ucode import published_agent_config
    from ucode.agents.desktop.setup import configure_claude_desktop, revert_claude_desktop_mdm

    try:
        if current_os() not in MANAGED_FILES_SUPPORTED_OSES:
            if from_file is not None:
                raise published_agent_config.ManagedRunError(
                    published_agent_config.EXIT_USAGE,
                    "--from-file previews Linux, macOS, and Windows files only.",
                )
            return
        try:
            if profile is not None:
                profile = profile.strip()
            target = _global_workspace(workspace, profile)
        except RuntimeError as exc:
            raise published_agent_config.ManagedRunError(
                published_agent_config.EXIT_USAGE, str(exc)
            ) from exc
        if target is None:
            if from_file is not None:
                raise published_agent_config.ManagedRunError(
                    published_agent_config.EXIT_USAGE, "--from-file requires --workspace <url>."
                )
            return
        if env_bool(SKIP_OS_SETTINGS_ENV):
            if from_file is None:
                return  # The merge rejects --global under the opt-out with its own message.
            raise published_agent_config.ManagedRunError(
                published_agent_config.EXIT_USAGE,
                f"`ug configure --global` writes machine-wide settings, which "
                f"{SKIP_OS_SETTINGS_ENV} turns off. Unset {SKIP_OS_SETTINGS_ENV}.",
            )
        key, host = published_agent_config.resolve_host(target)
        # An explicit --global overrides a saved user scope, and marks the run that may write past
        # the marker file.
        set_config_scope("global")
        set_machine_wide_only(True)
        # MDM_OS marks this run's requests for telemetry and MDM error guidance even on
        # `--dry-run`. The mark is persisted only by save_requested_mdm_os(), which the dry-run
        # guards below already skip.
        request_mdm_os(mdm)
        token: str | None = None
        if from_file is not None:
            raw: dict | None = published_agent_config.load_draft(from_file)
        else:
            try:
                install_databricks_cli()
                if profile is not None:
                    _parse_profile_option(
                        profile, workspace=key, use_pat=conflicting.get("--use-pat", False)
                    )
            except RuntimeError as exc:
                raise published_agent_config.ManagedRunError(
                    published_agent_config.EXIT_USAGE, str(exc)
                ) from exc
            try:
                token = published_agent_config.sign_in(host, profile, require_existing=dry_run)
            except published_agent_config.SignInUnavailable:
                if dry_run or published_agent_config_used():
                    raise
                # Sign in as the merge would, so the published configuration decides the run.
                try:
                    ensure_databricks_auth(
                        host, profile, quiet=True, workspace_id=split_workspace_key(key)[1]
                    )
                except RuntimeError as exc:
                    raise published_agent_config.ManagedRunError(
                        published_agent_config.EXIT_FETCH, f"Could not sign in to {host}: {exc}"
                    ) from exc
                token = published_agent_config.sign_in(host, profile)
            try:
                raw = published_agent_config.fetch_published(host, token)
            except published_agent_config.ManagedRunError as exc:
                if requested_managed_config_target() is not None:
                    raise
                if is_unsupported_spec_reason(str(exc)):
                    raise published_agent_config.ManagedRunError(
                        published_agent_config.EXIT_FETCH,
                        _mdm_spec_upgrade_guidance(str(exc)) if mdm_os_requested() else str(exc),
                    ) from exc
                if published_agent_config_used():
                    raise
                # Before the first managed run, keep the merge working through a failed read; the
                # next successful run rebuilds the files.
                print_warning(
                    f"{str(exc).rstrip('.')}. Merging into the machine-wide files instead."
                )
                return
        if raw is None:
            if published_agent_config_used() or requested_managed_config_target() is not None:
                raise published_agent_config.no_config_error(host)
            return
        used = [flag for flag, present in conflicting.items() if present]
        if used:
            raise published_agent_config.ManagedRunError(
                published_agent_config.EXIT_USAGE,
                f"{host} publishes an agent configuration, which decides the machine-wide "
                f"settings, so `ug configure --global` can't be combined with {', '.join(used)}.",
            )
        if agent is not None and agents is not None:
            raise published_agent_config.ManagedRunError(
                published_agent_config.EXIT_USAGE, "Use either --agent or --agents, not both."
            )
        agent, agents = _drop_per_user_agents(agent, agents)
        if agent is None and agents == "":
            # Every requested agent has only per-user settings: nothing to write but the mark.
            if not dry_run:
                save_requested_mdm_os()
            raise typer.Exit(published_agent_config.EXIT_OK)
        selected = published_agent_config.parse_agents(agents if agents is not None else agent)
        enabled = normalize_managed_config(raw).get("enabled_agents") or {}
        native_requirements = (
            native_config_section(enabled.get("codex") or {}, "codex", "requirements") or {}
        )
        if (
            "codex" in selected
            and (
                _managed_smart_routing_enabled({"enabled_agents": enabled}, "codex")
                or native_requirements.get("hooks")
            )
            and not system_cross_os.is_admin()
            and not dry_run
        ):
            raise published_agent_config.ManagedRunError(
                published_agent_config.EXIT_PRIVILEGES,
                "Managed Codex hooks require `ug configure --global` to run as administrator.",
            )
        if not dry_run:
            published_agent_config.check_privileges()
        try:
            _require_shared_installation()
        except RuntimeError as exc:
            if not dry_run:
                raise published_agent_config.ManagedRunError(
                    published_agent_config.EXIT_USAGE, str(exc)
                ) from exc
            # The preview still shows the files, with this installation's paths in them.
            print_warning(f"A real run would stop here: {exc}")
        if not claude_agent.auto_configuration_enabled():
            try:
                claude_agent.cleanup_auto_configuration()
            except RuntimeError as exc:
                raise published_agent_config.ManagedRunError(
                    published_agent_config.EXIT_WRITE, str(exc)
                ) from exc
        if not dry_run and from_file is None:
            # Install missing enabled agents as the merge does, before the build checks versions.
            for tool_name in selected:
                if tool_name in enabled:
                    try:
                        install_tool_binary(tool_name, strict=False)
                    except RuntimeError as exc:
                        print_warning(str(exc))
        published_agent_config.run(
            key=key,
            raw=raw,
            agents=selected,
            dry_run=dry_run,
            source=from_file,
            profile=profile,
            token=token,
        )
        if not dry_run:
            save_requested_mdm_os()
        if from_file is None and "claude" in selected:
            if "claude" in enabled:
                # Best effort, as before: a Desktop failure warns without failing the run. A dry
                # run only previews it.
                configure_claude_desktop({"workspace": key, "profile": profile})
            elif not dry_run and revert_claude_desktop_mdm() == "removed":
                # Claude's managed file is gone, so Desktop must stop pointing at the gateway too.
                print_note(
                    "Removed Claude Desktop's MDM policy, because the agent configuration no "
                    "longer enables Claude."
                )
    except published_agent_config.ManagedRunError as exc:
        print_err(str(exc))
        raise typer.Exit(exc.code) from None
    except KeyboardInterrupt:
        print_err("Interrupted.")
        raise typer.Exit(130) from None
    finally:
        set_machine_wide_only(False)
        request_mdm_os(None)
    raise typer.Exit(published_agent_config.EXIT_OK)


# Only these agents have machine-wide settings; every other agent is configured per user.
MACHINE_WIDE_TOOLS = ("claude", "codex")
# The agents a `ug configure --global` managed run writes files for: Kilo and OpenCode's only
# machine-wide files are the admin's native config and model allow-list, so they aren't in
# MACHINE_WIDE_TOOLS. Matches `published_agent_config.MANAGED_AGENTS`, which can't be imported at
# module load here.
GLOBAL_RUN_TOOLS = (*MACHINE_WIDE_TOOLS, "kilo", "opencode")


def _check_machine_wide_only_request(
    *,
    mcp: str | None,
    enable_databricks_ai_tools: bool | None,
) -> None:
    """Reject a ``ug configure --global`` request that would need per-user settings."""
    if managed_settings_skipped():
        raise RuntimeError(
            f"`ug configure --global` writes machine-wide settings, which {SKIP_OS_SETTINGS_ENV} "
            f"turns off. Unset {SKIP_OS_SETTINGS_ENV}, or use `ug configure --user`."
        )
    if current_os() not in MANAGED_FILES_SUPPORTED_OSES:
        raise RuntimeError(
            "`ug configure --global` isn't supported on this platform: it has no machine-wide "
            "Claude Code or Codex settings. Run `ug configure` without --global."
        )
    _require_shared_installation()
    if mcp is not None:
        raise RuntimeError(
            "--mcp registers MCP servers in per-user settings, so it can't be combined with "
            "--global. Run `ug mcp add` separately."
        )
    if enable_databricks_ai_tools:
        raise RuntimeError(
            "Databricks AI Tools install into per-user settings, so "
            "--enable-databricks-ai-tools can't be combined with --global."
        )


def _require_shared_installation() -> None:
    """Reject ``ug configure --global`` when other users couldn't run this ug installation.

    The machine-wide settings run ``ug`` (and some helpers, its Python) for every user, so an
    installation in one user's home folder would leave everyone else's agents unable to authenticate.
    """
    ug = ug_binary()
    if not os.path.isabs(ug):
        raise RuntimeError(
            "`ug configure --global` needs `ug` on PATH, since machine-wide settings run it by its "
            "full path. Install ug where every user can run it, then rerun."
        )
    found = per_user_paths([ug, sys.executable])
    if not found:
        return
    example = (
        ""
        if sys.platform == "win32"
        else " For example, as root: `UV_TOOL_DIR=/usr/local/unity-gateway/tools "
        "UV_TOOL_BIN_DIR=/usr/local/bin UV_PYTHON_INSTALL_DIR=/usr/local/unity-gateway/python "
        "uv tool install unity-gateway` (see scripts/mdm)."
    )
    raise RuntimeError(
        "`ug configure --global` writes settings every user's agents run, but this ug "
        f"installation is in a user's home folder: {', '.join(found)}. Reinstall ug in a shared "
        f"location every user can run, then rerun from that installation.{example}"
    )


# Agents ug configures only through per-user settings, by any name `--agent`/`--agents` accept.
_PER_USER_AGENT_NAMES = {
    *(name for name, tool in TOOL_ALIASES.items() if tool not in GLOBAL_RUN_TOOLS),
    "cursor",
    "cursor-ide",
    AGENT_GENIE,
    "vscode",
}


def _drop_per_user_agents(agent: str | None, agents: str | None) -> tuple[str | None, str | None]:
    """Drop the agents that have only per-user settings from a ``ug configure --global`` request.

    ``--global`` has nothing to write for them, so they are skipped with a note rather than failing
    the run. Returns the remaining ``(agent, agents)``; ``(None, "")`` means none remain. Unknown
    names are kept so the usual validation reports them.
    """
    if agent is not None:
        requested = [agent]
    elif agents is not None:
        requested = agents.split(",")
    else:
        return None, None
    names = [name.strip() for name in requested if name.strip()]
    skipped = [name for name in names if name.lower() in _PER_USER_AGENT_NAMES]
    if not skipped:
        return agent, agents
    print_note(
        f"Skipped {', '.join(skipped)}: `ug configure --global` writes only machine-wide "
        "settings, and only Claude Code, Codex, Kilo Code and OpenCode have them."
    )
    kept = [name for name in names if name not in skipped]
    if agent is not None:
        return (agent, None) if kept else (None, "")
    return None, ",".join(kept)


def _withdraw_kilo_native_config() -> None:
    """Remove the admin keys an earlier configure merged into Kilo's machine-wide ``kilo.json``.

    Kilo's writer applies and refreshes them, but it doesn't run once the workspace stops enabling
    Kilo, so configure withdraws them itself. A no-op when ug never wrote any.
    """
    if is_dry_run() or published_agent_config_used():
        return
    from ucode.published_agent_config import reconcile_kilo_native_config

    try:
        reconcile_kilo_native_config({}, announce=False)
    except RuntimeError as exc:
        print_warning(f"Could not remove managed Kilo Code settings: {exc}")


def _withdraw_opencode_native_config() -> None:
    """Remove the admin keys an earlier configure merged into OpenCode's machine-wide ``opencode.json``.

    OpenCode's writer applies and refreshes them, but it doesn't run once the workspace stops
    enabling OpenCode, so configure withdraws them itself. A no-op when ug never wrote any.
    """
    if is_dry_run() or published_agent_config_used():
        return
    from ucode.published_agent_config import reconcile_opencode_native_config

    try:
        reconcile_opencode_native_config({}, announce=False)
    except RuntimeError as exc:
        print_warning(f"Could not remove managed OpenCode settings: {exc}")


def _machine_wide_tools(tools: list[str]) -> list[str]:
    """``tools`` without the per-user-only agents during ``ug configure --global``."""
    if not machine_wide_only():
        return tools
    skipped = [tool for tool in tools if tool not in MACHINE_WIDE_TOOLS]
    if skipped:
        names = ", ".join(TOOL_SPECS[tool]["display"] for tool in skipped)
        print_note(f"Skipped {names}: `ug configure --global` writes only machine-wide settings.")
    return [tool for tool in tools if tool in MACHINE_WIDE_TOOLS]


@app.command("export", rich_help_panel="Manage")
def export_cmd(
    file_path: Annotated[
        str | None,
        typer.Option(
            "--file",
            "-f",
            help="Write the exported config JSON to this file (atomically) instead of stdout. "
            "The parent directory must already exist.",
        ),
    ] = None,
) -> None:
    """Export this workspace's managed coding-agent config as portable JSON.

    Serializes the local managed config to the external `CodingAgentConfig` proto-JSON format,
    with credentials and server-owned fields (resource name, workspace id, timestamps, user ids)
    excluded. Any user can run it; it makes no network calls and mutates no workspace or local
    state. Without --file the JSON is printed to stdout; diagnostics and errors go to stderr.
    """
    from ucode.managed_export import export_command

    try:
        export_command(file_path=file_path)
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None


@app.command("status", rich_help_panel="Manage")
def status_cmd(
    force_agent_config: ForceAgentConfigOption = False,
) -> None:
    """Show current workspace, tool configs, and live model availability."""
    restore = export_force_agent_config() if force_agent_config else None
    try:
        status()
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None
    finally:
        if restore is not None:
            restore()


@app.command("revert", rich_help_panel="Manage")
def revert_cmd() -> None:
    """Clear ug state and restore backed-up agent config files."""
    request_explicit_managed_writes("ug revert")
    try:
        result = revert()
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None
    raise typer.Exit(result)


@app.command("doctor", rich_help_panel="Manage")
def doctor_cmd() -> None:
    """Diagnose the local ug setup and offer to fix any problems found."""
    from ucode.doctor import doctor

    try:
        doctor()
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None


@app.command("usage", rich_help_panel="Usage")
@metrics.timed(metrics.UG_USAGE_DURATION_MS, label_args={"show_all": "show_all"})
def usage_cmd(
    show_all: Annotated[
        bool, typer.Option("--all", help="Show all applicable budget limits.")
    ] = False,
) -> None:
    """Show Unity Gateway dollars spent and total budget."""
    try:
        install_databricks_cli()
        usage_report(show_all=show_all)
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None


@app.command("web", rich_help_panel="Usage")
def web_cmd() -> None:
    """Open the Unity Gateway page for the configured workspace in your browser."""
    workspace = load_state().get("workspace")
    if not workspace:
        print_err("Workspace is not configured. Run `ug configure` first.")
        raise typer.Exit(1)
    url = f"{normalize_workspace_url(workspace)}/ml/ai-gateway"
    print_kv("Unity Gateway", url)
    if not open_in_browser(url):
        print_important("Could not open a browser. Open the URL above manually.")


def _prefetch_tool(requirement: str) -> subprocess.CompletedProcess[str]:
    """Resolve, fetch and cache a requirement without touching the installed tools.

    ``uv tool run`` fetches and builds the requirement into uv's cache through the
    same index and certificate settings as the install, so a network, proxy, TLS or
    missing-release failure is caught before the legacy tool is removed.
    """
    return subprocess_cross_os.run(
        ["uv", "tool", "run", "--from", requirement, "ug", "--version"],
        env=tls.uv_environment(),
        check=False,
        capture_output=True,
        text=True,
    )


def _install_tool(requirement: str, *, force: bool) -> subprocess.CompletedProcess[str]:
    """Install a tool distribution, re-resolving even when it is already installed.

    ``--reinstall`` guarantees re-provisioning moves to the latest (or pinned)
    release; ``--force`` takes over the entry-point shims when the tool that owns
    them is being replaced.
    """
    command = ["uv", "tool", "install", *(["--force"] if force else []), "--reinstall", requirement]
    return subprocess_cross_os.run(
        command,
        env=tls.uv_environment(),
        check=False,
        capture_output=True,
        text=True,
    )


def _uninstall_tool(distribution: str) -> subprocess.CompletedProcess[str]:
    return subprocess_cross_os.run(
        ["uv", "tool", "uninstall", distribution],
        check=False,
        capture_output=True,
        text=True,
    )


def _migrate_legacy_tool(legacy_distribution: str, requirement: str) -> bool:
    """Replace a legacy-named install with the current distribution.

    The requirement is fetched into uv's cache first (without touching the installed
    tools), so a network, proxy, TLS or missing-release failure aborts before
    anything changes. The legacy tool owns the ``ug``/``ucode`` shims, so it is then
    uninstalled before the new install takes them over; the install runs with
    ``--force --reinstall`` for the same reason. Returns True when the legacy tool
    was removed -- a clean migration. False means the uninstall failed, in which
    case the guidance is printed immediately (before the install and verification,
    so it shows even when a later step fails) and the caller must not suggest
    ``uv tool uninstall`` for the legacy name: that would remove the shims the new
    install owns. Re-running the same ``--force --reinstall`` install is always safe.
    """
    prefetch = _prefetch_tool(requirement)
    if prefetch.returncode != 0:
        detail = _upgrade_failure_detail(prefetch)
        print_err(
            f"Upgrade failed: could not fetch {requirement}{f': {detail}' if detail else '.'}"
        )
        print_note("The existing installation was left unchanged.")
        raise typer.Exit(1)
    removal = _uninstall_tool(legacy_distribution)
    removed = removal.returncode == 0
    if not removed:
        detail = _upgrade_failure_detail(removal)
        # Printed before the install and verification so the guidance shows even
        # when a later step fails; each line short (print_note crops to width).
        print_note(
            f"Removing the legacy `{legacy_distribution}` tool failed"
            f"{f': {detail}' if detail else '.'}"
        )
        print_note("The legacy tool record remains installed alongside the new release.")
        print_note(f"Do not run `uv tool uninstall {legacy_distribution}` now: that would remove")
        print_note("the shims the new install owns. Re-running")
        print_note(f"`uv tool install --force --reinstall {requirement}` is always safe.")
    # --force takes over the shims even when the uninstall failed; the notes above
    # tell the caller the legacy entry is still installed.
    result = _install_tool(requirement, force=True)
    if result.returncode != 0:
        detail = _upgrade_failure_detail(result)
        print_err(
            f"Upgrade failed (exit code {result.returncode}){f': {detail}' if detail else '.'}"
        )
        if removed:
            print_err(f"The legacy `{legacy_distribution}` tool was removed.")
            print_note(f"Recover by running `uv tool install --force --reinstall {requirement}`.")
        else:
            print_note("The existing installation was left unchanged.")
        raise typer.Exit(1)
    return removed


@app.command("upgrade", rich_help_panel="Manage")
def upgrade_cmd(
    from_git: bool = typer.Option(
        False,
        "--from-git",
        help="Upgrade to the latest build on GitHub main instead of the latest PyPI release.",
    ),
) -> None:
    """Upgrade ug to the latest release from PyPI."""
    legacy_distribution = "ucode"
    current_distribution = "unity-gateway"
    git_url = "git+https://github.com/databricks/unity-gateway"
    installed_distribution = _installed_cli_distribution()
    # Installing the PyPI distribution replaces an existing install from any source
    # (uv keys tools by package name), so a git-based install migrates in place;
    # `uv tool upgrade` would re-resolve from the install's original git source.
    source = f"{current_distribution} @ {git_url}" if from_git else current_distribution
    legacy = installed_distribution == legacy_distribution
    # Verification runs only when the migration replaced the tool that owns the
    # ug/ucode shims; a plain upgrade of an already-current install can't break them.
    legacy_removed = False

    # rich imports its character-width table on first non-ASCII output; load it now, because
    # the install below replaces rich on disk and the table module may not exist afterwards.
    cell_len("✔")
    print_section("Upgrade")
    print_kv("Source", git_url if from_git else "PyPI (latest release)")
    print_kv("Installed distribution", installed_distribution)
    try:
        if legacy:
            # Shared by both sources: the legacy tool owns the shims, so it is
            # uninstalled first and the new install runs with --force --reinstall.
            legacy_removed = _migrate_legacy_tool(legacy_distribution, source)
            # The shims were replaced whether or not the uninstall succeeded; only
            # claim success once ug and ucode are verified on PATH.
            _verify_upgraded_commands()
        else:
            result = _install_tool(source, force=False)
            if result.returncode != 0:
                detail = _upgrade_failure_detail(result)
                print_err(
                    f"Upgrade failed (exit code {result.returncode})"
                    f"{f': {detail}' if detail else '.'}"
                )
                print_note("The existing installation was left unchanged.")
                raise typer.Exit(1)
    except typer.Exit:
        raise
    except FileNotFoundError:
        print_err("`uv` was not found on PATH. Install uv to upgrade ug.")
        raise typer.Exit(1) from None
    except RuntimeError as exc:
        metrics.failure(metrics.COMMAND_OPERATION, exc)
        print_err(str(exc))
        raise typer.Exit(1) from None

    if legacy and legacy_removed:
        print_success("Migrated to `unity-gateway`; both `ug` and `ucode` are working")
    else:
        print_success(
            f"{current_distribution if legacy else installed_distribution} upgraded; "
            "both `ug` and `ucode` are working"
        )


def _installed_cli_distribution() -> str:
    """Return the uv tool identity, preferring the post-cutover distribution."""
    for distribution_name in ("unity-gateway", "ucode"):
        try:
            metadata.version(distribution_name)
        except metadata.PackageNotFoundError:
            continue
        return distribution_name
    # Source checkouts and unusual installers may expose neither distribution.
    # Use the current distribution name and let uv report an actionable error.
    return "unity-gateway"


def _upgrade_failure_detail(result: subprocess.CompletedProcess[str]) -> str:
    return (result.stderr or result.stdout or "").strip()


def _verify_upgraded_commands() -> None:
    """Ensure both compatibility entry points were installed and can start.

    Uses ``--help`` because the entry point answers a bare ``--version`` without importing the CLI.
    """
    for command in ("ug", "ucode"):
        executable = shutil.which(command)
        if executable is None:
            raise RuntimeError(
                f"Upgrade completed, but `{command}` is not available on PATH. "
                "Reinstall Unity Gateway and ensure the uv tool bin directory is on PATH."
            )
        result = subprocess_cross_os.run(
            [executable, "--help"],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            detail = _upgrade_failure_detail(result)
            raise RuntimeError(
                f"Upgrade completed, but `{command} --help` failed"
                f"{f': {detail}' if detail else '.'}"
            )


def _configure_tls_trust_store(requested: str) -> None:
    """Save ``--tls-trust-store`` and switch this run to it before its first request."""
    trust_store = requested.strip().lower()
    if trust_store not in tls.TRUST_STORES:
        print_err(f"--tls-trust-store must be one of: {', '.join(tls.TRUST_STORES)}.")
        raise typer.Exit(2)
    tls.save_trust_store(trust_store)
    override = os.environ.get(tls.TRUST_STORE_ENV_VAR, "").strip().lower()
    if override in tls.TRUST_STORES and override != trust_store:
        print_warning(
            f"{tls.TRUST_STORE_ENV_VAR}={override} overrides the saved TLS trust store "
            f"'{trust_store}' while it is set."
        )
        return
    tls.apply(trust_store)


def main() -> None:
    # `python -m ucode.cli` wrappers (Desktop MDM, the smart-router skill) skip the entry point.
    tls.apply()
    app()


if __name__ == "__main__":
    main()
