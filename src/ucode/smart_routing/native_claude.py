"""Persistent, user-scoped Smart Router hooks for direct Claude Code sessions."""

from __future__ import annotations

import os
import time

from ucode.agents import claude
from ucode.constants import (
    MODEL_PROVIDER_SERVICE_HEADER,
    MODEL_SERVICE_PARENT_SCHEMA_HEADER,
    SMART_ROUTING_ENV_KEYS,
)
from ucode.custom_oauth import state_cli_profile
from ucode.databricks import build_auth_token_argv, build_tool_base_url
from ucode.managed_config import load_managed_state
from ucode.managed_resolve import resolve_state
from ucode.os_compatibility import subprocess_cross_os
from ucode.smart_routing import hooks
from ucode.state import get_model_location, get_provider_service, load_state, save_state
from ucode.workspace import pin, selector_headers, state_workspace_key

ENABLED_KEY = "claude_native_smart_routing_enabled"
HOOK_COMMAND = "claude-native-router-hook"


def _effective_state(state: dict) -> dict:
    managed = load_managed_state(state_workspace_key(state))
    return resolve_state(managed, state, "claude") if managed else state


def _models(state: dict) -> list[str]:
    state = _effective_state(state)
    static = state.get("claude_static_models")
    if isinstance(static, list):
        return list(dict.fromkeys(model for model in static if isinstance(model, str) and model))
    families = state.get("claude_models")
    if isinstance(families, dict):
        return list(
            dict.fromkeys(model for model in families.values() if isinstance(model, str) and model)
        )
    return []


def _allowed_models(models: list[str]) -> list[str]:
    from ucode.agents.claude_auto import model_available

    # Every scope can restrict the agent; an unreadable policy must not widen it.
    policies = [claude.read_native_settings(path) for path in claude.native_settings_paths()]
    return [model for model in models if all(model_available(model, policy) for policy in policies)]


def cleanup() -> None:
    """Remove our user hook after a revert, preserving other Claude settings."""
    path = claude.claude_user_settings_path()
    if not path.exists():
        return

    def remove_hook(doc: dict) -> bool:
        return hooks.remove_managed_hooks(doc, HOOK_COMMAND)

    if not claude._update_claude_config(path, remove_hook):
        raise RuntimeError(f"Claude settings are invalid; cannot remove Smart Router hook: {path}")


def set_enabled(enabled: bool) -> None:
    state = load_state()
    workspace = state.get("workspace")
    if not isinstance(workspace, str):
        workspace = ""
    if enabled and (not workspace or not state_cli_profile(state)):
        raise RuntimeError("Run ug configure --agents claude with an explicit profile first.")
    models = _models(state) if enabled else []
    if enabled and not models:
        raise RuntimeError(
            "No configured Claude models are available. Run ug configure --agents claude."
        )
    if enabled:
        for path in claude.native_settings_paths():
            settings = claude.read_native_settings(path)
            if (
                settings.get("disableAllHooks") is True
                or settings.get("allowManagedHooksOnly") is True
            ):
                raise RuntimeError(
                    f"Claude settings at {path} prevent user hooks. Ask your administrator to enable them."
                )
    settings_path = claude.claude_user_settings_path()

    def update(doc: dict) -> bool:
        groups = {}
        if enabled:
            executable = build_auth_token_argv(workspace, state_cli_profile(state))[0]
            command = subprocess_cross_os.shell_command([executable, HOOK_COMMAND])
            groups = {
                "PreToolUse": [
                    {
                        "matcher": "Agent|Task",
                        "hooks": [
                            {
                                "type": "command",
                                "command": command,
                                "timeout": 35,
                            }
                        ],
                    }
                ]
            }
        hooks.sync_managed_hooks(doc, HOOK_COMMAND, groups)
        return True

    if not claude._update_claude_config(settings_path, update):
        raise RuntimeError(f"Claude settings are invalid: {settings_path}")
    state[ENABLED_KEY] = enabled
    save_state(state)


def _workspace_matches(state: dict, environment: dict[str, str]) -> bool:
    workspace = state.get("workspace")
    if not isinstance(workspace, str) or not workspace:
        return False
    actual = environment.get("ANTHROPIC_BASE_URL", "").rstrip("/")
    if actual != build_tool_base_url("claude", workspace).rstrip("/"):
        return False
    headers = {}
    for line in environment.get("ANTHROPIC_CUSTOM_HEADERS", "").splitlines():
        key, separator, value = line.partition(":")
        if separator:
            name = key.strip().casefold()
            if name in headers:
                return False
            headers[name] = value.strip()
    expected = {k.casefold(): v for k, v in selector_headers(state.get("workspace_id")).items()}
    effective = _effective_state(state)
    provider = get_provider_service(effective, "claude")
    location = get_model_location(effective, "claude")
    if provider:
        expected[MODEL_PROVIDER_SERVICE_HEADER.casefold()] = provider
    elif location:
        expected[MODEL_SERVICE_PARENT_SCHEMA_HEADER.casefold()] = location
    selector_names = {
        "x-databricks-org-id",
        "x-databricks-workspace-id",
        MODEL_PROVIDER_SERVICE_HEADER.casefold(),
        MODEL_SERVICE_PARENT_SCHEMA_HEADER.casefold(),
    }
    return {name: headers[name] for name in selector_names if name in headers} == expected


def route(payload: object, environment: dict[str, str] | None = None) -> dict | None:
    """Route only generic fresh spawns in a matching direct Claude session."""
    env = dict(os.environ if environment is None else environment)
    if (
        env.get("UCODE_SESSION_ENV_FILE")
        or all(env.get(key) == "0" for key in SMART_ROUTING_ENV_KEYS)
        or not isinstance(payload, dict)
    ):
        return None
    if payload.get("tool_name") not in {"Agent", "Task"}:
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict) or tool_input.get("resume") or tool_input.get("model"):
        return None
    if tool_input.get("subagent_type") not in (None, "general-purpose"):
        return None
    state = load_state()
    if state.get(ENABLED_KEY) is not True or not _workspace_matches(state, env):
        return None
    from ucode.smart_routing.v2 import _canonical_claude_model_id

    configured = {_canonical_claude_model_id(model) for model in _allowed_models(_models(state))}
    families = {
        family: model
        for family in ("opus", "sonnet", "haiku")
        if (model := env.get(f"ANTHROPIC_DEFAULT_{family.upper()}_MODEL"))
        and _canonical_claude_model_id(model) in configured
    }
    models = list(dict.fromkeys(families.values()))
    if not models:
        return None
    from ucode.cli import _router_hook_token
    from ucode.smart_routing import route_validation, routing, v2
    from ucode.smart_routing.prompt_route import hook_budget_s

    workspace = state["workspace"]
    if state.get("workspace_id"):
        pin(workspace, state["workspace_id"])
    deadline = time.monotonic() + hook_budget_s(payload, routing.SPAWN_ROUTE_BUDGET_S)
    token = routing.run_within(
        deadline,
        lambda: _router_hook_token(
            workspace, state_cli_profile(state), bool(state.get("use_pat")), deadline
        ),
    )
    if not token:
        return None
    provider = get_provider_service(_effective_state(state), "claude")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    verdict = routing.run_within(
        deadline,
        lambda: route_validation.validate(
            workspace,
            token,
            v2.claude_route_options(models),
            router_name=routing.configured_router_name(),
            provider=provider,
            timeout=remaining,
        ),
    )
    if not isinstance(verdict, dict) or verdict.get("routing_disabled") is not False:
        return None
    result = v2.route_claude_subagent(
        payload,
        workspace=workspace,
        token=token,
        available_models=models,
        hook_output=True,
        provider=provider,
        deadline=deadline,
    )
    latest = load_state()
    if latest.get(ENABLED_KEY) is not True or not _workspace_matches(latest, env):
        return None
    if (
        state_workspace_key(latest) != state_workspace_key(state)
        or state_cli_profile(latest) != state_cli_profile(state)
        or bool(latest.get("use_pat")) != bool(state.get("use_pat"))
        or _allowed_models(_models(latest)) != _allowed_models(_models(state))
    ):
        return None
    detail = result.get("hookSpecificOutput") if isinstance(result, dict) else None
    updated = detail.get("updatedInput") if isinstance(detail, dict) else None
    selected = updated.get("subagent_type") if isinstance(updated, dict) else None
    if not isinstance(selected, str) or not selected.startswith("ug-smart-router:"):
        return None
    from ucode.smart_routing.v2 import _routed_claude_agent_name

    family = next(
        (name for name, model in families.items() if _routed_claude_agent_name(model) == selected),
        None,
    )
    if family is None:
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": {**tool_input, "model": family},
        }
    }
