"""Codex hook configuration for smart subagent routing."""

from __future__ import annotations

import copy
import shlex
import subprocess

from ucode.databricks import build_auth_token_argv
from ucode.smart_routing import hooks
from ucode.smart_routing.codex_routing import catalog_is_bundled
from ucode.state import get_model_location

ROUTING_HOOK_COMMAND_MARKER = "codex-router-hook"
SPAWN_TOOL_MATCHER = "Agent|.*spawn_agent$"


def routing_models(state: dict) -> list[str]:
    """Return the configured model services compatible with Codex routing."""
    models: list[str] = []
    for key in ("codex_models", "oss_models"):
        values = state.get(key)
        if isinstance(values, list):
            models.extend(value for value in values if isinstance(value, str) and value)
    return list(dict.fromkeys(models))


def sync_smart_routing_hooks(doc: dict, state: dict, *, enabled: bool) -> None:
    """Synchronize ucode-managed routing hooks in a Codex config document."""
    groups = _routing_hook_groups(state) if enabled else {}
    hooks.sync_managed_hooks(doc, ROUTING_HOOK_COMMAND_MARKER, groups)


def remove_smart_routing_hooks(doc: dict) -> bool:
    """Remove only ucode-managed smart-routing hooks."""
    return hooks.remove_managed_hooks(doc, ROUTING_HOOK_COMMAND_MARKER)


def _routing_hook_groups(state: dict) -> dict[str, list[dict]]:
    session_argv = _routing_hook_argv(state, "session-start")
    return {
        "PreToolUse": [_pre_tool_use_hook_group(state), _wait_hook_group(state)],
        "SessionStart": [
            {
                "matcher": "startup|resume|clear",
                "hooks": [_routing_command_hook(session_argv)],
            }
        ],
        **subagent_audit_hooks(state),
    }


def subagent_audit_hooks(state: dict) -> dict[str, list[dict]]:
    """Pair parent spawn results with child starts in launch-only configuration."""
    subagent_argv = _routing_hook_argv(state, "record-subagent")
    result_argv = _routing_hook_argv(state, "record-subagent-result")
    return {
        "SubagentStart": [
            {
                "hooks": [_routing_command_hook(subagent_argv)],
            }
        ],
        "PostToolUse": [
            {
                "matcher": SPAWN_TOOL_MATCHER,
                "hooks": [_routing_command_hook(result_argv)],
            }
        ],
    }


def merge_pre_tool_use_hooks(
    existing: list[dict], state: dict, *, available_models: list[str]
) -> list[dict]:
    """Add the ucode spawn hook to an existing Codex PreToolUse hook list."""
    doc = {"hooks": {"PreToolUse": copy.deepcopy(existing)}}
    hooks.sync_managed_hooks(
        doc,
        ROUTING_HOOK_COMMAND_MARKER,
        {
            "PreToolUse": [
                _pre_tool_use_hook_group(state, available_models=available_models),
                _wait_hook_group(state),
            ]
        },
    )
    return doc["hooks"]["PreToolUse"]


def _pre_tool_use_hook_group(state: dict, *, available_models: list[str] | None = None) -> dict:
    route_argv = _routing_hook_argv(
        state,
        "route-subagent",
        available_models=available_models,
    )
    return spawn_hook_group(route_argv)


def spawn_hook_group(argv: list[str]) -> dict:
    return {
        "matcher": SPAWN_TOOL_MATCHER,
        "hooks": [_routing_command_hook(argv, status="Routing subagent model")],
    }


def _wait_hook_group(state: dict) -> dict:
    # Anchored to the native tool names so a foreign tool whose name merely
    # ends in wait_agent does not get its timeout_ms rewritten.
    return {
        "matcher": "^(?:multi_agent_v\\d+__)?wait_agent$",
        "hooks": [_routing_command_hook(_routing_hook_argv(state, "wait-agent"))],
    }


def _routing_hook_argv(
    state: dict, event: str, *, available_models: list[str] | None = None
) -> list[str]:
    workspace = str(state.get("workspace") or "")
    argv = [
        build_auth_token_argv(workspace, state.get("profile"), use_pat=bool(state.get("use_pat")))[
            0
        ],
        ROUTING_HOOK_COMMAND_MARKER,
        event,
    ]
    if event != "route-subagent":
        return argv
    models = available_models if available_models is not None else routing_models(state)
    return [*argv, *route_args(state, models)]


def codex_model_location(state: dict) -> str | None:
    """The model location Codex's list comes from; this launch's choice beats the saved one."""
    return state.get("_codex_launch_parent_schema") or get_model_location(state, "codex")


def codex_catalog_is_bundled(state: dict) -> bool:
    """Whether this launch's Codex list is the bundled catalog (see ``catalog_is_bundled``)."""
    return catalog_is_bundled(
        provider=state.get("_codex_launch_provider"), model_location=codex_model_location(state)
    )


def route_args(state: dict, models: list[str]) -> list[str]:
    """The shared options builder, with this agent's launch provider spelling.

    Codex's model-id translation needs the list's source, which the hook process cannot read.
    """
    args = hooks.route_args(
        {**state, "launch_provider": state.get("_codex_launch_provider")}, models
    )
    location = codex_model_location(state)
    return [*args, "--model-location", location] if location else args


def _routing_command_hook(argv: list[str], *, status: str | None = None) -> dict:
    hook = {
        "type": "command",
        "command": shlex.join(argv),
        "command_windows": subprocess.list2cmdline(argv),
        "timeout": 35,
    }
    if status:
        hook["statusMessage"] = status
    return hook
