"""Native Cowork plugin agents and hooks for opt-in subagent routing."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import sys
import time
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from ucode import claude_answer_delivery, config_io, metrics
from ucode.agents.desktop import claude_config
from ucode.agents.desktop.claude import active_gateway_profile
from ucode.constants import (
    COWORK_HARNESS,
    ENABLE_SUBAGENT_ROUTING_ENV_VAR,
    MODEL_PROVIDER_SERVICE_HEADER,
    MODEL_SERVICE_PARENT_SCHEMA_HEADER,
)
from ucode.databricks import ensure_pat_bearer, get_databricks_token
from ucode.gateway_endpoint import active_endpoint, scoped_endpoint
from ucode.managed_config import load_managed_state
from ucode.os_compatibility import subprocess_cross_os
from ucode.smart_routing import (
    claude_routing,
    orchestrator,
    route_validation,
    routing,
    session_log,
)
from ucode.state_file import read_state_file
from ucode.workspace import state_workspace_key, workspace_id_args, workspace_key

ENABLED_STATE_KEY = "cowork_smart_routing_enabled"
ORCHESTRATOR_NOTE = (
    "In Claude Desktop, enabled Cowork Smart Routing is this session's orchestration opt-in "
    "(the CLI's ENABLE_SMART_ROUTER_ORCHESTRATOR=1), and its role agents are `ug:<role>`.\n"
)
CONFIG_FILENAME = "cowork-routing.json"
HOOK_COMMAND = "cowork-router-hook"
PLUGIN_NAME = "ug"
ROUTE_TIMEOUT_SECONDS = routing.REQUEST_TIMEOUT_S
HOOK_TIMEOUT_SECONDS = 60
MAX_VALIDATION_SESSIONS = 128


def is_enabled(state: dict) -> bool:
    override = state.get(ENABLED_STATE_KEY)
    if isinstance(override, bool):
        return override
    managed = load_managed_state(state_workspace_key(state)) or {}
    agent = (managed.get("enabled_agents") or {}).get("claude") or {}
    return agent.get("smart_routing_enabled") is True


def configuration(state: dict, profile: dict | None) -> dict | None:
    if not is_enabled(state):
        return None
    if profile is None or state.get("custom_oauth"):
        raise RuntimeError("Configure a supported Unity Gateway Desktop profile before routing.")
    models = list(
        dict.fromkeys(
            model
            for entry in profile.get("inferenceModels", [])
            if isinstance(entry, dict) and isinstance(model := entry.get("name"), str) and model
        )
    )
    if not models:
        raise RuntimeError("Cowork routing needs at least one model in the Desktop profile.")
    models = routing.capped_route_models(models)
    headers = profile.get("inferenceCustomHeaders") or {}
    return {
        "version": 1,
        "workspace": state["workspace"],
        "workspace_id": state.get("workspace_id"),
        "profile": state["profile"],
        "use_pat": bool(state.get("use_pat")),
        "models": models,
        "model_display_names": {
            entry["name"]: label
            for entry in profile.get("inferenceModels", [])
            if isinstance(entry, dict)
            and entry.get("name") in models
            and isinstance(label := entry.get("labelOverride"), str)
            and label.strip()
        },
        "router_name": routing.configured_router_name(),
        "headers": {
            name: value
            for name, value in headers.items()
            if name.casefold()
            in {
                MODEL_PROVIDER_SERVICE_HEADER.casefold(),
                MODEL_SERVICE_PARENT_SCHEMA_HEADER.casefold(),
            }
            and isinstance(value, str)
        },
        **({"gateway_endpoint": endpoint} if (endpoint := active_endpoint()) is not None else {}),
    }


def hook_argv(workspace: str) -> list[str]:
    return [
        sys.executable,
        "-m",
        "ucode.cli",
        HOOK_COMMAND,
        "--host",
        workspace,
        *workspace_id_args(workspace),
    ]


def write_plugin(plugin_root: Path, config: dict, hooks: dict | None) -> None:
    config_io.atomic_write_json(plugin_root / CONFIG_FILENAME, config)
    shutil.copytree(
        orchestrator.skill_directory() / "agents", plugin_root / "agents", dirs_exist_ok=True
    )
    skill = plugin_root / "skills/smart-router"
    skill.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).with_name("cowork_smart_router.md"), skill / "SKILL.md")
    (plugin_root / "hooks").mkdir(exist_ok=True)
    (plugin_root / "hooks/cowork-display.ts").write_text(
        Path(__file__).with_name("cowork_display.ts").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    config_io.atomic_write_json(
        plugin_root / "hooks/cowork-display.json",
        {
            "routeCommand": hook_argv(config["workspace"]),
            "logsCommand": [
                sys.executable,
                "-m",
                "ucode.cli",
                "smart-router-logs",
                "--harness",
                COWORK_HARNESS,
            ],
        },
    )
    command = subprocess_cross_os.bash_command(hook_argv(config["workspace"]))
    command += f' --config "${{CLAUDE_PLUGIN_ROOT}}/{CONFIG_FILENAME}"'
    groups = (hooks or {}).setdefault("hooks", {})
    for event in ("SessionStart", "UserPromptSubmit"):
        group: dict[str, Any] = {
            "hooks": [{"type": "command", "command": command, "timeout": HOOK_TIMEOUT_SECONDS}]
        }
        groups.setdefault(event, []).append(group)
    config_io.atomic_write_json(
        plugin_root / "hooks" / "hooks.json", {"hooks": groups, "modules": ["./cowork-display.ts"]}
    )


def _controls_path(config: dict, payload: dict) -> Path | None:
    validation = _validation_path(config, payload)
    return validation.with_suffix(".cowork.json") if validation is not None else None


def _enabled(config: dict, payload: dict) -> bool:
    path = _controls_path(config, payload)
    if path is not None and path.exists():
        return config_io.read_json_safe(path).get(ENABLE_SUBAGENT_ROUTING_ENV_VAR) == "1"
    full = read_state_file(config_io.APP_DIR / "state.json")
    key = workspace_key(config["workspace"], config.get("workspace_id"))
    saved = full.get("workspaces", {}).get(key, {})
    return is_enabled(
        {**saved, "workspace": config["workspace"], "workspace_id": config.get("workspace_id")}
    )


def _orchestrator_output(payload: dict, config: dict) -> dict:
    """Honor saved controls and the session verdict without validating again."""
    context = orchestrator.DISABLED_CONTEXT
    path = _validation_path(config, payload)
    verdict = config_io.read_json_safe(path) if path is not None else {}
    if _enabled(config, payload) and verdict.get("routing_disabled") is False:
        active = orchestrator.active_context(
            "claude", role_plugin=PLUGIN_NAME, note=ORCHESTRATOR_NOTE
        )
        if active is None:
            return {}
        context = f"{claude_answer_delivery.UNAVAILABLE_CONTEXT}\n\n{active}"
    return {
        "hookSpecificOutput": {
            "hookEventName": payload["hook_event_name"],
            "additionalContext": context,
        }
    }


def session_controls_lock() -> AbstractContextManager[None]:
    return claude_config.locked(config_io.APP_DIR / "cowork-routing-sessions.lock")


def _control_output(config: dict, payload: dict) -> dict:
    path = _controls_path(config, payload)
    if path is None or payload.get("agent_id"):
        return {}
    action = payload.get("action", "status")
    if action not in {"on", "off", "status"}:
        return {}
    if action == "on":
        if config["use_pat"]:
            ensure_pat_bearer(config["profile"])
        token = get_databricks_token(config["workspace"], config["profile"])
        validation = _validation_path(config, payload)
        if validation is not None:
            validation.unlink(missing_ok=True)
        if not _validated(config, payload, token):
            with session_controls_lock():
                config_io.atomic_write_json(path, {ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0"})
            return {
                "enabled": False,
                "text": "Smart Router could not validate this session's model list.",
            }
    with session_controls_lock():
        if action != "status":
            config_io.atomic_write_json(
                path, {ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1" if action == "on" else "0"}
            )
            _prune_cache(path.parent)
        enabled = _enabled(config, payload)
        verdict_path = _validation_path(config, payload)
        verdict = config_io.read_json_safe(verdict_path) if verdict_path else {}
        enabled = enabled and verdict.get("routing_disabled") is not True
        if not path.exists() or verdict.get("routing_disabled") is True:
            config_io.atomic_write_json(
                path, {ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1" if enabled else "0"}
            )
        return {
            "enabled": enabled,
            "controls_path": str(path),
            "router_name": config["router_name"],
            "text": f"Smart Router is {'on' if enabled else 'off'}",
        }


def _provider(config: dict) -> str | None:
    return next(
        (
            value
            for name, value in config["headers"].items()
            if name.casefold() == MODEL_PROVIDER_SERVICE_HEADER.casefold()
        ),
        None,
    )


def _validation_path(config: dict, payload: dict) -> Path | None:
    session = payload.get("session_id")
    if not isinstance(session, str) or not session:
        return None
    fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    key = hashlib.sha256(f"{fingerprint}:{session}".encode()).hexdigest()
    directory = _cache_directory(config["workspace"], config.get("workspace_id"))
    return directory / f"{key}.json"


def _validated(config: dict, payload: dict, token: str) -> bool:
    path = _validation_path(config, payload)
    if path is None:
        return False
    verdict = config_io.read_json_safe(path)
    if not verdict:
        verdict = route_validation.validate(
            config["workspace"],
            token,
            routing.route_options_for(config["models"], "claude"),
            router_name=config["router_name"],
            provider=_provider(config),
        )
        config_io.atomic_write_json(path, verdict)
        _prune_cache(path.parent)
        if verdict.get("routing_disabled"):
            session_log.append_route_validation(COWORK_HARNESS, payload["session_id"], verdict)
            controls = _controls_path(config, payload)
            if controls is not None:
                config_io.atomic_write_json(controls, {ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0"})
    return verdict.get("routing_disabled") is False


def _cache_directory(workspace: str, workspace_id: str | None) -> Path:
    key = hashlib.sha256(workspace_key(workspace, workspace_id).encode()).hexdigest()
    return config_io.APP_DIR / "cowork-routing-sessions" / key


def _prune_cache(directory: Path) -> None:
    files = []
    for path in directory.glob("*.json"):
        if path.name.endswith(".cowork.json"):
            continue
        try:
            files.append((path.stat().st_mtime, path))
        except FileNotFoundError:
            continue
    cutoff = time.time() - session_log.RETENTION_SECONDS
    for index, (modified, path) in enumerate(sorted(files, reverse=True)):
        if index >= MAX_VALIDATION_SESSIONS or modified < cutoff:
            path.unlink(missing_ok=True)


def clear_session_cache(workspace: str | None = None, workspace_id: str | None = None) -> None:
    directory = (
        _cache_directory(workspace, workspace_id)
        if workspace is not None
        else config_io.APP_DIR / "cowork-routing-sessions"
    )
    if directory.exists():
        shutil.rmtree(directory)


def _selection_failure(reason: str | None) -> dict:
    if status := re.match(r"router returned HTTP \d{3}\b", reason or ""):
        detail = "the " + status.group()
    elif re.search(r"timed out|timeout", reason or "", re.IGNORECASE):
        detail = f"the router request timed out after {ROUTE_TIMEOUT_SECONDS:g} seconds"
    elif (reason or "").startswith("router request failed:"):
        detail = "the router could not be reached"
    else:
        detail = "the router returned no usable model selection"
    message = f"Cowork Smart Routing skipped: {detail}. Continuing with normal delegation."
    logging.getLogger(__name__).warning(message)
    return {"systemMessage": message}


def hook_output(payload: object, config: dict) -> dict:
    if not isinstance(payload, dict):
        return {}
    event = payload.get("hook_event_name")
    if event == "NativeControl":
        return _control_output(config, payload)
    compacted = event == "SessionStart" and payload.get("source") == "compact"
    # Before the routing check, so a session whose routing was turned off is told to stop.
    if not payload.get("agent_id") and (event == "UserPromptSubmit" or compacted):
        return _orchestrator_output(payload, config)
    if not _enabled(config, payload):
        return {}
    if event == "NativeDisplay":
        session_log.append_cowork_display(payload)
        return {}
    if event not in {"SessionStart", "NativeRoute"}:
        return {}
    if event != "SessionStart" and not _eligible_spawn(payload):
        return {}
    if config["use_pat"]:
        ensure_pat_bearer(config["profile"])
    token = get_databricks_token(config["workspace"], config["profile"])
    if not _validated(config, payload, token):
        return (
            {
                "systemMessage": "Cowork Smart Routing could not validate this model list. Continuing with normal delegation."
            }
            if event == "SessionStart"
            else {}
        )
    if event == "SessionStart":
        return {
            "hookSpecificOutput": {
                "hookEventName": event,
                "additionalContext": (
                    "Unity Gateway Smart Routing is enabled for fresh general-purpose "
                    "subagents. The parent model stays unchanged. Delegate normally; the "
                    "routing hook selects a child model. Specialized and resumed agents "
                    "keep their original behavior."
                ),
            }
        }
    started = time.monotonic()
    attribution = routing.attribution_headers(
        "claude",
        session_id=payload.get("session_id"),
        agent_id=payload.get("agent_id"),
        harness_headers=config["headers"],
    )
    selection_error: str | None = None

    def select_child_route(task: str) -> tuple[routing.RoutingDecision | None, str | None]:
        nonlocal selection_error
        decision, selection_error = routing.select_route(
            config["workspace"],
            token,
            task,
            routing.route_options_for(config["models"], "claude"),
            router_name=config["router_name"],
            provider=_provider(config),
            timeout=ROUTE_TIMEOUT_SECONDS,
            attribution_headers=attribution,
        )
        return decision, selection_error

    route = routing.resolve_spawn_route(
        payload,
        is_spawn_agent=claude_routing.is_spawn_agent_tool,
        decision_fn=select_child_route,
        model_id_mapper=lambda model: model,
    )
    if not _enabled(config, payload):
        return {}
    if route is None:
        return _selection_failure(selection_error)
    display_model = (config.get("model_display_names") or {}).get(route.routed_model)
    display_model = display_model or routing.unwrap_anthropic_gateway_model(route.routed_model)
    session_log.append_decision(
        COWORK_HARNESS,
        payload,
        route.task,
        route.decision,
        route.routed_model,
        routing_ms=round((time.monotonic() - started) * 1000),
        display_model=display_model,
    )
    session_log.append_cowork_display(payload)
    return {
        "model": route.routed_model,
        "display_model": display_model,
        "rationale": route.decision.rationale,
    }


def _eligible_spawn(payload: dict) -> bool:
    tool_input = payload.get("tool_input")
    if not claude_routing.is_spawn_agent_tool(payload.get("tool_name")) or not isinstance(
        tool_input, dict
    ):
        return False
    if tool_input.get("resume") or routing.spawn_assignment(tool_input) is None:
        return False
    allowed = {
        "general-purpose",
        *(f"{PLUGIN_NAME}:{role}" for role in orchestrator.role_names()),
    }
    agent_type = tool_input.get("subagent_type", "general-purpose")
    return isinstance(agent_type, str) and agent_type in allowed


def run_hook(payload: object, path: Path, workspace: str) -> dict:
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        if config.get("version") != 1 or config.get("workspace") != workspace:
            return {}
        with scoped_endpoint(config.get("gateway_endpoint")):
            if active_gateway_profile(workspace, config.get("workspace_id")) is None:
                return {}
            return hook_output(payload, config)
    except Exception as exc:  # noqa: BLE001 -- Routing hooks preserve normal delegation on failure.
        logging.getLogger(__name__).warning(
            "Cowork Smart Routing hook failed (%s). Continuing with normal delegation.",
            type(exc).__name__,
        )
        metrics.failure(metrics.COMMAND_OPERATION, exc, continued_with_fallback=True)
        return {}
