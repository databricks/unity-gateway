"""Codex hook configuration for smart subagent routing."""

from __future__ import annotations

import copy
import shlex
import subprocess

from ucode.databricks import build_auth_token_argv
from ucode.smart_routing import hooks
from ucode.workspace import workspace_id_args

ROUTING_HOOK_COMMAND_MARKER = "codex-router-hook"
ROUTING_HOOK_TIMEOUT_SECONDS = 35
# One routing decision per user prompt, before the root's first call.
ROUTE_ORCH_PROMPT_EVENT = "route-orch-prompt"
# Hands a late prompt-time decision to the root on its next tool call.
ROUTE_DELIVER_EVENT = "deliver-route"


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


def prompt_route_hook_groups(
    state: dict, *, available_models: list[str] | None = None
) -> dict[str, list[dict]]:
    """The prompt-time route hook and its guarded deliver group, for an orchestrated launch.

    The launch sets the orchestrator's root model and prices only when the feature is
    on, so without it the prompt hook could never route and would only cost a `ug`
    start per prompt; the deliver group also needs a platform that can fork a worker.
    """
    from ucode.constants import AGENT_CODEX
    from ucode.smart_routing import orchestrator
    from ucode.smart_routing.config import first_prompt_routing_enabled

    # Subagent-only presets satisfy the orchestration gate but never route the root's
    # prompt, so their launches stay free of the blocking prompt hook (and its deliver
    # group); the standing context hook covers their prompts instead. The launch builds
    # its hooks before the new session's controls exist, so the gate reads the launch's
    # own flags — an enclosing session's controls must not mask a launch that
    # explicitly routes its prompts.
    if not (
        orchestrator.feature_enabled(agent=AGENT_CODEX)
        and first_prompt_routing_enabled(agent=AGENT_CODEX)
    ):
        return {}
    prompt_argv = _routing_hook_argv(
        state, ROUTE_ORCH_PROMPT_EVENT, available_models=available_models
    )
    groups = {"UserPromptSubmit": [{"hooks": [_routing_command_hook(prompt_argv)]}]}
    if orchestrator.async_route_enabled(AGENT_CODEX):
        groups["PreToolUse"] = [_route_deliver_hook_group(state)]
    return groups


def _routing_hook_groups(
    state: dict, *, available_models: list[str] | None = None
) -> dict[str, list[dict]]:
    session_argv = _routing_hook_argv(state, "session-start")
    subagent_argv = _routing_hook_argv(state, "record-subagent")
    groups = {
        "PreToolUse": [_pre_tool_use_hook_group(state)],
        "SessionStart": [
            {
                "matcher": "startup|resume|clear",
                "hooks": [_routing_command_hook(session_argv)],
            }
        ],
        "SubagentStart": [
            {
                "hooks": [_routing_command_hook(subagent_argv)],
            }
        ],
    }
    for event, extra in prompt_route_hook_groups(state, available_models=available_models).items():
        groups.setdefault(event, []).extend(extra)
    return groups


def _route_deliver_hook_group(state: dict) -> dict:
    """A POSIX shell guard so tool calls with no pending decision cost no process start."""
    from ucode.smart_routing.orchestrator import ROUTE_PENDING_FILE, ROUTE_WAIT_SECONDS
    from ucode.smart_routing.session_env import SESSION_ENV_VAR

    argv = _routing_hook_argv(state, ROUTE_DELIVER_EVENT)
    guard = f'[ -e "${{{SESSION_ENV_VAR}%/*}}/{ROUTE_PENDING_FILE}" ] || exit 0; exec '
    # 10 s above the wait, so the hook never cuts off a decision the worker can still record.
    return {
        "matcher": ".*",
        "hooks": [
            {
                "type": "command",
                "command": guard + shlex.join(argv),
                "timeout": int(ROUTE_WAIT_SECONDS) + 10,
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
        {"PreToolUse": [_pre_tool_use_hook_group(state, available_models=available_models)]},
    )
    return doc["hooks"]["PreToolUse"]


def _pre_tool_use_hook_group(state: dict, *, available_models: list[str] | None = None) -> dict:
    route_argv = _routing_hook_argv(
        state,
        "route-subagent",
        available_models=available_models,
    )
    return {
        "matcher": "Agent|.*spawn_agent$",
        "hooks": [_routing_command_hook(route_argv, status="Routing subagent model")],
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
    if event not in ("route-subagent", ROUTE_ORCH_PROMPT_EVENT):
        return argv
    models = available_models if available_models is not None else routing_models(state)
    return [*argv, *route_args(state, models)]


def route_args(state: dict, models: list[str]) -> list[str]:
    """The workspace, auth and model options of a command that routes a Codex prompt."""
    workspace = str(state.get("workspace") or "")
    args = ["--host", workspace, *workspace_id_args(workspace)]
    profile = state.get("profile")
    if isinstance(profile, str) and profile:
        args += ["--profile", profile]
    if state.get("use_pat"):
        args.append("--use-pat")
    provider = state.get("_launch_provider") or state.get("_codex_launch_provider")
    if isinstance(provider, str) and provider:
        args += ["--provider", provider]
    for model in models:
        if isinstance(model, str) and model:
            args += ["--model", model]
    return args


def _routing_command_hook(argv: list[str], *, status: str | None = None) -> dict:
    hook = {
        "type": "command",
        "command": shlex.join(argv),
        "command_windows": subprocess.list2cmdline(argv),
        "timeout": ROUTING_HOOK_TIMEOUT_SECONDS,
    }
    if status:
        hook["statusMessage"] = status
    return hook
