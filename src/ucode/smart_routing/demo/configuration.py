"""Detect incompatible installed sources before any demo probes or agent launches."""

from __future__ import annotations

import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ucode.smart_routing import routing


@dataclass(frozen=True)
class SourceConfiguration:
    harness: str
    description: str
    databricks_hosted: bool
    configure_argv: list[str]
    models: tuple[str, ...] = ()

    @property
    def command(self) -> str:
        return shlex.join(self.configure_argv)


def is_gateway_model_service_id(model: str) -> bool:
    # A UC namespace is not a provider type. Billing/destination metadata is checked later.
    name = routing.unwrap_anthropic_gateway_model(model, hosted_only=False).removesuffix("[1m]")
    return (len(name.split(".")) == 3 and all(name.split("."))) or name.startswith(
        ("databricks-claude-", "databricks-gpt-")
    )


def effective_claude_settings(cwd: Path | None = None) -> dict:
    from ucode.agents import claude
    from ucode.config_io import read_json_safe

    settings, _ = claude._compose_v2_settings([])
    managed = claude._managed_settings_path()
    paths = claude.native_settings_paths() if cwd is None else claude.native_settings_paths(cwd=cwd)

    def is_managed(path):
        return managed is not None and (
            path == managed or path.parent == managed.with_name("managed-settings.d")
        )

    lower = {}
    for path in reversed(paths):
        if not is_managed(path):
            lower = claude._merge_claude_settings(lower, read_json_safe(path))
    settings = claude._merge_claude_settings(lower, settings)
    for path in reversed(paths):
        if is_managed(path):
            settings = claude._merge_claude_settings(settings, read_json_safe(path))
    return settings


def source_configuration(
    state: dict, harness: str, model: str | None = None, *, cwd: Path | None = None
) -> SourceConfiguration:
    from ucode.agents import claude, codex
    from ucode.config_io import read_toml_safe
    from ucode.constants import MODEL_PROVIDER_SERVICE_HEADER, MODEL_SERVICE_PARENT_SCHEMA_HEADER
    from ucode.custom_oauth import state_cli_profile
    from ucode.databricks import build_tool_base_url, workspace_origin
    from ucode.state import get_model_location, get_provider_service
    from ucode.workspace import state_workspace_key

    workspace = state_workspace_key(state)
    command = ["ug", "configure", "--agent", harness, "--model-location", "system.ai"]
    if workspace:
        command += ["--workspace", workspace]
    profile = state_cli_profile(state)
    if profile:
        command += ["--profile", profile]
    if state.get("use_pat"):
        command += ["--use-pat"]
    provider = get_provider_service(state, harness)
    location = get_model_location(state, harness)
    reasons = []
    if provider:
        reasons.append(f"provider {provider}")
    if state.get(f"{harness}_relayed"):
        reasons.append("subscription relay")
    models = []
    headers: dict[str, str] = {}
    if harness == "claude":
        settings = effective_claude_settings(cwd)
        env = settings.get("env")
        env = env if isinstance(env, dict) else {}
        main = (
            model
            or (
                claude.settings_default_model(state)
                if cwd is None
                else claude.settings_default_model(state, cwd=cwd)
            )
            or env.get("ANTHROPIC_MODEL")
            or settings.get("model")
        )
        if isinstance(main, str):
            models.append(claude.resolve_picker_model_id(main, env))
        for key in claude.CLAUDE_DEFAULT_MODEL_ENV_KEYS.values():
            value = env.get(key)
            if isinstance(value, str) and value:
                models.append(claude.resolve_picker_model_id(value, env))
        base_url = env.get("ANTHROPIC_BASE_URL")
        raw = env.get("ANTHROPIC_CUSTOM_HEADERS")
        if isinstance(raw, str):
            for line in raw.splitlines():
                name, separator, value = line.partition(":")
                if separator:
                    headers[name.strip().lower()] = value.strip()
    else:
        from ucode.codex_config import codex_config_precedence_paths, codex_managed_config_path
        from ucode.config_io import deep_merge_dict

        settings = {}
        for path in reversed(
            codex_config_precedence_paths(codex_managed_config_path(), codex.CODEX_CONFIG_PATH)
        ):
            deep_merge_dict(settings, read_toml_safe(path))
        main = model or codex.settings_default_model(state)
        if isinstance(main, str):
            models.append(main)
        provider_name = settings.get("model_provider")
        provider_name = (
            provider_name if isinstance(provider_name, str) else codex.CODEX_MODEL_PROVIDER_NAME
        )
        providers = settings.get("model_providers")
        entry = providers.get(provider_name) if isinstance(providers, dict) else None
        entry = entry if isinstance(entry, dict) else {}
        base_url = entry.get("base_url")
        raw_headers = entry.get("http_headers")
        if isinstance(raw_headers, dict):
            headers = {str(key).lower(): str(value) for key, value in raw_headers.items()}
        if entry.get("requires_openai_auth"):
            reasons.append("subscription-authenticated provider")
    if not workspace:
        reasons.append("no configured workspace")
    elif not isinstance(base_url, str) or base_url.rstrip("/") != build_tool_base_url(
        harness, workspace_origin(workspace)
    ).rstrip("/"):
        reasons.append("non-gateway or unconfigured provider")
    if headers.get(MODEL_PROVIDER_SERVICE_HEADER.lower()):
        reasons.append(f"provider {headers[MODEL_PROVIDER_SERVICE_HEADER.lower()]}")
    header_location = headers.get(MODEL_SERVICE_PARENT_SCHEMA_HEADER.lower())
    other_models = sorted({value for value in models if not is_gateway_model_service_id(value)})
    if other_models:
        reasons.append("non-gateway model ids: " + ", ".join(other_models))
    return SourceConfiguration(
        harness,
        "; ".join(dict.fromkeys(reasons))
        or (
            f"Databricks gateway UC models ({location or header_location})"
            if location or header_location
            else "Databricks gateway model services"
        ),
        not reasons,
        command,
        tuple(models),
    )


class ConfigurableGateway(Protocol):
    def source(self, harness: str, model: str | None = None) -> SourceConfiguration: ...


def ensure_hosted_sources(
    client: ConfigurableGateway,
    harnesses: tuple[str, ...],
    *,
    model: str | None,
    interactive: bool,
    confirm: Callable[[str], bool],
    reconfigure: Callable[[str], None],
) -> list[str]:
    changes = []
    for harness in harnesses:
        source = client.source(harness, model)
        if source.databricks_hosted:
            continue
        question = (
            f"The demo needs Databricks-hosted gateway models. Your ug {harness} currently uses {source.description}. "
            f"Reconfigure ug {harness} to use system.ai models now? "
            f"This changes your default for future `ug {harness}` sessions."
        )
        if not interactive or not confirm(question):
            raise ValueError(
                f"The demo supports Databricks-hosted gateway model services only. No configuration was changed. Run: {source.command}"
            )
        reconfigure(harness)
        current = client.source(harness, model)
        if not current.databricks_hosted:
            raise ValueError(
                f"The configured source is still {current.description}; a workspace policy may require an administrator. Run: {current.command}"
            )
        changes.append(
            f"Reconfigured ug {harness} to system.ai with separate explicit consent; future sessions use that source."
        )
    return changes


def on_routing_readiness(cwd: Path | None = None) -> tuple[bool, str]:
    """Resolve the ON launch preset, then the native settings env that can override it."""
    from ucode.agents import claude
    from ucode.constants import (
        ENABLE_SMART_ROUTING_ENV_VAR,
        ENABLE_SUBAGENT_ROUTING_ENV_VAR,
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
        TRUE_ENV_VALUES,
    )
    from ucode.smart_routing.config import DEFAULT_ENABLED_VERSION, resolve_environment

    settings = effective_claude_settings(cwd)
    lockdown = [key for key in claude.CLAUDE_HOOK_LOCKDOWN_KEYS if settings.get(key) is True]
    if lockdown:
        return False, "ON routing hooks are blocked by effective settings: " + ", ".join(lockdown)
    # Demo children strip inherited router/session env and select the customer's enabled preset.
    environment = resolve_environment(
        {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: DEFAULT_ENABLED_VERSION}, agent="claude"
    )
    overrides = settings.get("env")
    if isinstance(overrides, dict):
        environment.update(overrides)
    active = any(
        str(environment.get(key, "")).strip().lower() in TRUE_ENV_VALUES
        for key in (ENABLE_SMART_ROUTING_ENV_VAR, ENABLE_SUBAGENT_ROUTING_ENV_VAR)
    )
    if not active:
        return (
            False,
            "ON routing is disabled by effective settings env (both routing activation flags are off).",
        )
    return (
        True,
        "Effective ON routing flags and hook policy permit routing; runtime hook execution must still be proven.",
    )
