"""Native Cowork plugin agents and hooks for opt-in subagent routing."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sys
import time
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from typing import Any

from ucode import claude_answer_delivery, config_io, metrics
from ucode.agents.desktop import claude_config
from ucode.agents.desktop.claude import active_gateway_profile
from ucode.constants import (
    AGENT_CLAUDE,
    COWORK_HARNESS,
    ENABLE_SUBAGENT_ROUTING_ENV_VAR,
    MODEL_PROVIDER_SERVICE_HEADER,
    MODEL_SERVICE_PARENT_SCHEMA_HEADER,
    SMART_ROUTER_USAGE_BASE_URL_ENV_VAR,
)
from ucode.databricks import ensure_pat_bearer, fetch_endpoint_rates, get_databricks_token
from ucode.managed_config import load_managed_state
from ucode.os_compatibility import subprocess_cross_os
from ucode.smart_routing import (
    claude_routing,
    orchestrator,
    route_validation,
    routing,
    savings,
    session_log,
)
from ucode.smart_routing.attachment_context import routing_payload_within
from ucode.smart_routing.config import (
    known_revision,
    resolve_environment,
    selected_version,
    with_default_version,
)
from ucode.smart_routing.deadline import commit
from ucode.state_file import read_state_file
from ucode.workspace import (
    pin,
    state_workspace_key,
    workspace_headers,
    workspace_id_args,
    workspace_key,
)

ENABLED_STATE_KEY = "cowork_smart_routing_enabled"
ORCHESTRATOR_NOTE = (
    "In Claude Desktop, enabled Cowork Smart Routing is this session's orchestration opt-in "
    "(the CLI's ENABLE_SMART_ROUTER_ORCHESTRATOR=1), and its role agents are `ug:<role>`.\n"
)
ROUTING_CONTEXT = (
    "Unity Gateway Smart Routing is enabled for fresh general-purpose "
    "subagents. The parent model stays unchanged. Delegate normally; the "
    "routing hook selects a child model only for spawns that name no model, "
    "and keeps a model a spawn names. Specialized and resumed agents "
    "keep their original behavior."
)
CONFIG_FILENAME = "cowork-routing.json"
WORKFLOW_SKILL = "orchestrator-workflow"
HOOK_COMMAND = "cowork-router-hook"
PLUGIN_NAME = "ug"
ROUTE_TIMEOUT_SECONDS = routing.SPAWN_ROUTE_BUDGET_S
HOOK_TIMEOUT_SECONDS = 60
MAX_VALIDATION_SESSIONS = 128
USAGE_REFRESH_TIMEOUT_SECONDS = 20


def configure_preference(state: dict, action: str) -> None:
    """Synchronize Cowork routing settings and the user's generated plugin."""
    import typer

    from ucode.agents.desktop import cowork
    from ucode.mcp import managed_mcp_servers
    from ucode.state import save_state
    from ucode.ui import print_err, print_success

    if not state.get("workspace") or not state.get("profile"):
        print_err("Run ug configure --agents claude with an explicit profile first.")
        raise typer.Exit(1)
    state[ENABLED_STATE_KEY] = action == "on"
    if action == "off":
        with session_controls_lock():
            save_state(state)  # Existing sessions stop routing before the plugin refreshes.
            clear_session_cache(state["workspace"], state.get("workspace_id"))
    try:
        servers = [
            *(state.get("mcp_servers") or []),
            *managed_mcp_servers(state, {"claude"}),
        ]
        if not cowork.configure_cowork(state, servers, require_routing=action == "on"):
            raise RuntimeError("Open Claude Desktop Cowork once, then retry this command.")
        if action == "on":
            save_state(state)
    except RuntimeError as exc:
        print_err(str(exc))
        raise typer.Exit(1) from None
    print_success(f"Cowork Smart Routing is {action}. Quit and reopen Claude Desktop.")


def is_enabled(state: dict) -> bool:
    override = state.get(ENABLED_STATE_KEY)
    if isinstance(override, bool):
        return override
    managed = load_managed_state(state_workspace_key(state)) or {}
    agent = (managed.get("enabled_agents") or {}).get("claude") or {}
    return agent.get("smart_routing_enabled") is True


def configuration(
    state: dict, profile: dict | None, *, attachment_opt_out: bool = False
) -> dict | None:
    if not is_enabled(state):
        return None
    if profile is None or state.get("custom_oauth"):
        raise RuntimeError("Configure a supported Unity Gateway Desktop profile before routing.")
    # Desktop hooks have no launch record or session file; resolve the revision here.
    revision = selected_version(with_default_version())
    launch = resolve_environment(agent=AGENT_CLAUDE)
    usage_base_url = launch.get(SMART_ROUTER_USAGE_BASE_URL_ENV_VAR)
    return {
        "version": 1,
        "workspace": state["workspace"],
        "workspace_id": state.get("workspace_id"),
        "profile": state["profile"],
        "use_pat": bool(state.get("use_pat")),
        **_profile_routing_fields(profile),
        "router_name": routing.configured_router_name(),
        # Cowork hooks run under Desktop, not a ug launch, so the policy layer is
        # captured here at configure time like router_name instead of read from
        # the live env. The raw env read would miss a SMART_ROUTER_CONFIG_VERSION
        # preset the configure flow never expanded, so resolve it here; a preset
        # change needs a reconfigure to reach Desktop, as with router_name.
        # Without a selector, the shell's own resolution applies.
        "policy_version": routing.configured_policy_version(launch),
        # Named for its only use: the policy above keeps the shell resolution a CLI launch shipped.
        "attachment_revision": revision,
        # Desktop hooks inherit no shell env; reconfigure to change.
        "attachment_opt_out": attachment_opt_out,
        # Only a configured URL is stored, so existing plugins keep their fingerprint.
        **({"usage_base_url": usage_base_url} if usage_base_url else {}),
    }


def _profile_routing_fields(profile: dict, *, require_models: bool = True) -> dict:
    models = list(
        dict.fromkeys(
            model
            for entry in profile.get("inferenceModels", [])
            if isinstance(entry, dict) and isinstance(model := entry.get("name"), str) and model
        )
    )
    if require_models and not models:
        raise RuntimeError("Cowork routing needs at least one model in the Desktop profile.")
    models = routing.capped_route_models(models)
    headers = profile.get("inferenceCustomHeaders") or {}
    return {
        "models": models,
        "model_display_names": {
            entry["name"]: label
            for entry in profile.get("inferenceModels", [])
            if isinstance(entry, dict)
            and entry.get("name") in models
            and isinstance(label := entry.get("labelOverride"), str)
            and label.strip()
        },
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
    }


def hook_argv(workspace: str) -> list[str]:
    return [
        sys.executable,
        "-P",
        "-m",
        "ucode.cli",
        HOOK_COMMAND,
        "--host",
        workspace,
        *workspace_id_args(workspace),
    ]


def _plugin_workflow() -> str:
    """The workflow skill the plugin ships: out of the slash menu, loaded only when pointed to."""
    _, body = orchestrator.claude_workflow(PLUGIN_NAME)
    return (
        f"---\nname: {WORKFLOW_SKILL}\ndescription: Load only when this session's Unity Gateway "
        "context names this skill.\nuser-invocable: false\n---\n" + body
    )


def _plugin_workflow_path(plugin_root: Path) -> Path:
    return plugin_root / "skills" / WORKFLOW_SKILL / "SKILL.md"


def write_plugin(plugin_root: Path, config: dict, hooks: dict | None) -> None:
    config_io.atomic_write_json(plugin_root / CONFIG_FILENAME, config)
    shutil.copytree(
        orchestrator.skill_directory() / "agents", plugin_root / "agents", dirs_exist_ok=True
    )
    # The Cowork VM reads only the plugin, so the over-cap pointer names this copy; its
    # description answers only that pointer, so routing-off sessions never load it.
    workflow = _plugin_workflow_path(plugin_root)
    workflow.parent.mkdir(parents=True, exist_ok=True)
    workflow.write_text(_plugin_workflow(), encoding="utf-8")
    skill = plugin_root / "skills/smart-router"
    skill.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).with_name("cowork_smart_router.md"), skill / "SKILL.md")
    (plugin_root / "hooks").mkdir(exist_ok=True)
    (plugin_root / "hooks/cowork-display.ts").write_text(
        Path(__file__).with_name("cowork_display.ts").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    shutil.copyfile(
        Path(__file__).parent.parent / "claude_mods/usage.ts", plugin_root / "hooks/usage.ts"
    )
    config_io.atomic_write_json(
        plugin_root / "hooks/cowork-display.json",
        {
            "routeCommand": hook_argv(config["workspace"]),
            "logsCommand": [
                sys.executable,
                "-P",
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


def active_orchestrator_context(
    plugin_root: Path | None = None, missing_marker: Path | None = None
) -> str | None:
    """The orchestrator context the Cowork hook delivers while routing is on."""
    active = orchestrator.active_context("claude", role_plugin=PLUGIN_NAME, note=ORCHESTRATOR_NOTE)
    if active is None:
        return None
    context = f"{claude_answer_delivery.UNAVAILABLE_CONTEXT}\n\n{active}"
    fitted = orchestrator.fit_claude_context(
        context,
        role_plugin=PLUGIN_NAME,
        skill=f"{PLUGIN_NAME}:{WORKFLOW_SKILL}",
    )
    if fitted == context:
        return context
    if plugin_root is not None and not _ensure_plugin_workflow(plugin_root, missing_marker):
        # A pointer to a skill the plugin lacks leaves no workflow; Claude's preview keeps some.
        return context
    orchestrator.log_oversized_context(context, fitted)
    return fitted


def _ensure_plugin_workflow(plugin_root: Path, missing_marker: Path | None) -> bool:
    """Whether this session listed a skill copy, rewriting it once stale. Skills are listed at
    session start, so a missing copy is written for the next session; ``missing_marker`` keeps
    this one on the full context and logs a failure once. Root-owned MDM keeps a stale copy."""
    if missing_marker is not None and missing_marker.exists():
        return False
    path = _plugin_workflow_path(plugin_root)
    listed = path.is_file()
    if listed and not os.access(path.parent, os.W_OK):
        return True
    try:
        workflow = _plugin_workflow()
        if listed and path.read_text(encoding="utf-8") == workflow:
            return True
        if not listed and missing_marker is not None:
            missing_marker.touch()
        path.parent.mkdir(parents=True, exist_ok=True)
        # plugin.json keeps the registered source's version; configure's native update owns it.
        config_io.atomic_write_text(path, workflow)
    except (OSError, UnicodeError, ValueError) as exc:
        logging.getLogger(__name__).error(
            "Could not refresh the Cowork plugin's orchestrator skill at %s: %s", path, exc
        )
    return listed


def _orchestrator_output(
    payload: dict, config: dict, controls_config: dict, plugin_root: Path | None
) -> dict:
    """Honor saved controls and the session verdict without validating again."""
    context = orchestrator.DISABLED_CONTEXT
    path = _validation_path(controls_config, payload)
    verdict = config_io.read_json_safe(path) if path is not None else {}
    inputs = _validation_path(config, payload)
    if (
        config.get("models")
        and inputs is not None
        and path is not None
        and verdict.get("routing_inputs_key") == inputs.stem
        and _enabled(controls_config, payload)
        and verdict.get("routing_disabled") is False
    ):
        active = active_orchestrator_context(plugin_root, path.with_suffix(".workflow.json"))
        if active is None:
            return {}
        context = active
        restored = f"{context}\n\n{ROUTING_CONTEXT}"
        # Compaction drops the startup note. An over-cap context would shrink to Claude's
        # 2,000-character preview, so the workflow, which supersedes the note, wins.
        if (
            payload["hook_event_name"] == "SessionStart"
            and len(restored) <= orchestrator.CLAUDE_ADDITIONAL_CONTEXT_LIMIT
        ):
            context = restored
    return {
        "hookSpecificOutput": {
            "hookEventName": payload["hook_event_name"],
            "additionalContext": context,
        }
    }


def session_controls_lock() -> AbstractContextManager[None]:
    return claude_config.locked(config_io.APP_DIR / "cowork-routing-sessions.lock")


def _token(config: dict) -> str:
    if config["use_pat"]:
        ensure_pat_bearer(config["profile"])
    return get_databricks_token(config["workspace"], config["profile"])


def _control_output(config: dict, payload: dict, controls_config: dict) -> dict:
    path = _controls_path(controls_config, payload)
    if path is None or payload.get("agent_id"):
        return {}
    action = payload.get("action", "status")
    if action not in {"on", "off", "status"}:
        return {}
    if action == "on" and config.get("models"):
        with session_controls_lock():
            validation = _validation_path(controls_config, payload)
            if validation is not None:
                validation.unlink(missing_ok=True)
            config_io.atomic_write_json(path, {ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1"})
        try:
            token = _token(config)
        except Exception:
            with session_controls_lock():
                config_io.atomic_write_json(path, {ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0"})
            raise
        if not _validated(config, payload, token, controls_config):
            with session_controls_lock():
                config_io.atomic_write_json(path, {ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0"})
            return {
                "enabled": False,
                "text": "Smart Router could not validate this session's model list.",
            }
    with session_controls_lock():
        if action == "off" or (action == "on" and not config.get("models")):
            config_io.atomic_write_json(path, {ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0"})
            _prune_cache(path.parent)
        enabled = _enabled(controls_config, payload)
        verdict_path = _validation_path(controls_config, payload)
        verdict = config_io.read_json_safe(verdict_path) if verdict_path else {}
        enabled = (
            enabled and bool(config.get("models")) and verdict.get("routing_disabled") is not True
        )
        if config_io.read_json_safe(path).get(ENABLE_SUBAGENT_ROUTING_ENV_VAR) != (
            "1" if enabled else "0"
        ):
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


def _validate_models(
    config: dict, token: str, *, retry_on_timeout: bool, timeout: float | None = None
) -> dict:
    # Only SessionStart has the 60 s hook budget that covers a second deadline; a retry
    # that also times out still disables the session, and a spawn must not wait for one.
    return route_validation.validate(
        config["workspace"],
        token,
        routing.route_options_for(config["models"], "claude"),
        router_name=config["router_name"],
        provider=_provider(config),
        retry_on_timeout=retry_on_timeout,
        timeout=route_validation.VALIDATION_TIMEOUT_SECONDS if timeout is None else timeout,
    )


def _validated(
    config: dict, payload: dict, token: str, controls_config: dict, timeout: float | None = None
) -> bool | None:
    path = _validation_path(controls_config, payload)
    inputs = _validation_path(config, payload)
    if path is None or inputs is None:
        return False
    verdict = config_io.read_json_safe(path)
    if verdict.get("routing_inputs_key") != inputs.stem:
        retry = payload.get("hook_event_name") == "SessionStart"
        verdict = _validate_models(config, token, retry_on_timeout=retry, timeout=timeout)
        # A spawn timeout must not disable the session, even when its supplied budget
        # equals the full validation deadline.
        if (
            timeout is not None
            and verdict.get("validation_failure_reason")
            == route_validation.TIMED_OUT_FAILURE_REASON
        ):
            return None
        verdict = {**verdict, "routing_inputs_key": inputs.stem}
        config_io.atomic_write_json(path, verdict)
        _prune_cache(path.parent)
        if verdict.get("routing_disabled"):
            session_log.append_route_validation(COWORK_HARNESS, payload["session_id"], verdict)
            controls = _controls_path(controls_config, payload)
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


def usage_path(config: dict, session: str) -> Path:
    workspace = workspace_key(config["workspace"], config.get("workspace_id"))
    return savings.usage_directory(config_io.APP_DIR, workspace, agent=COWORK_HARNESS) / (
        hashlib.sha256(session.encode()).hexdigest() + ".json"
    )


def _checked_usage(snapshot: object, session: str) -> tuple[dict, list, int]:
    entries, pending = savings._snapshot_fields(snapshot)
    if (
        pending is None
        or not isinstance(snapshot, dict)
        or snapshot.get("session_id") != session
        or any(
            not isinstance(entry, dict) or not savings._valid_token_usage(entry.get("usage"))
            for entry in entries
        )
    ):
        raise ValueError("invalid Cowork usage snapshot")
    return snapshot, entries, pending


def _refresh_usage_prices(config: dict, models: list[str], cache: Path) -> None:
    from ucode.smart_routing import pricing, v2

    services = {service for model in models if (service := v2.savings_model_service(model))}
    cached = pricing.read_price_cache_keys(cache)
    missing = sorted(service for service in services if pricing.model_key(service) not in cached)
    if not missing:
        return
    workspace = workspace_key(config["workspace"], config.get("workspace_id"))
    deadline = time.monotonic() + USAGE_REFRESH_TIMEOUT_SECONDS

    def fetch():
        token = _token(config)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        rates, reason = fetch_endpoint_rates(workspace, token, missing, timeout=remaining)
        return rates if reason is None else None

    rates = routing.run_within(deadline, fetch)
    if rates is not None:
        pricing.write_price_cache(
            cache, pricing.prices_from_endpoint_rates(rates), refreshed_models=missing
        )


NO_COMPLETED_REQUESTS = (
    "Smart Routing usage\n\nNo completed requests yet. Run a task to see costs and savings."
)


REQUESTS_HEADING = "**Requests**"


def render_usage_report(report: dict[str, object], *, incomplete: bool = False) -> str:
    """Render the shared usage summary as Cowork Markdown."""
    from ucode.smart_routing.codex_savings import USAGE_UNAVAILABLE, _object, _report_cost

    usage, segment = _object(report.get("usage")), _object(report.get("savings"))
    if not usage or not segment:
        return USAGE_UNAVAILABLE
    text, table = session_log._markdown_text, session_log._markdown_table
    label = "saved" if segment["saved"] else "extra cost"
    estimate = f"Est. {label}: {segment['amount']} ({segment['percent']})"
    now = time.time()
    requests = [
        (
            session_log._age(row["at"], now),
            row["model"],
            row["baseline_model"],
            _report_cost(row["baseline"]),
            _report_cost(row["actual"]),
            _report_cost(row["saved"]),
        )
        for row in usage["requests"]
    ]
    models = [
        (
            row["model"],
            _report_cost(row["cost"]),
            f"{row['tokens']['input']:,}",
            f"{row['tokens']['output']:,}",
            f"{row['tokens']['cache_read']:,}",
            f"{row['tokens']['cache_write_5m'] + row['tokens']['cache_write_1h']:,}",
        )
        for row in usage["models"]
    ]
    sections = [
        "Smart Routing usage",
        f"**{text(estimate)}**",
        f"Actual estimated cost:   {text(_report_cost(usage['actual']))}",
        f"Baseline estimated cost: {text(_report_cost(usage['baseline']))}",
        REQUESTS_HEADING,
        table(("WHEN", "MODEL", "BASELINE", "WOULD COST", "ACTUAL", "SAVED"), requests),
    ]
    if incomplete:
        sections.insert(2, "Some requests may be missing; totals may be undercounted.")
    if not usage["request_history_complete"]:
        sections.append("Older or unavailable requests are omitted; totals include retained usage.")
    sections.extend(
        [
            "**Usage by model**",
            table(("MODEL", "COST", "INPUT", "OUTPUT", "CACHE READ", "CACHE WRITE"), models),
        ]
    )
    return "\n\n".join(sections)


def _usage_output(config: dict, session: str, action: str, snapshot: object = None) -> dict:
    from ucode.smart_routing import pricing

    path = usage_path(config, session)
    if action == "load":
        try:
            snapshot = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"snapshot": None}
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {"snapshot": None, "incomplete": True}
        try:
            _checked_usage(snapshot, session)
        except ValueError:
            if isinstance(snapshot, dict) and snapshot.get("session_id") not in (None, session):
                raise
            return {"snapshot": None, "incomplete": True}
        return {"snapshot": snapshot}
    if action not in {"save", "report"}:
        return {}
    snapshot, entries, pending = _checked_usage(snapshot, session)
    if action == "save":
        savings._write_usage(path, snapshot)
        return {"ok": True}
    try:
        savings._write_usage(path, snapshot)
    except (OSError, RuntimeError):
        pass
    if not entries:
        return {"text": NO_COMPLETED_REQUESTS}

    models: list[str] = []

    def canonical(entry):
        if not isinstance(entry, dict):
            return entry
        entry = entry.copy()
        for key in ("served", "baseline"):
            if isinstance(entry.get(key), str):
                entry[key] = routing.unwrap_anthropic_gateway_model(entry[key], hosted_only=False)
                if entry[key]:
                    models.append(entry[key])
        return entry

    priced = {
        **snapshot,
        "entries": [canonical(entry) for entry in entries],
        "incomplete_usage": False,
        "pending_steps": 0,
    }
    if isinstance(snapshot.get("requests"), list):
        priced["requests"] = [
            {**row, "entry": canonical(row.get("entry"))} if isinstance(row, dict) else row
            for row in snapshot["requests"]
        ]
    workspace = workspace_key(config["workspace"], config.get("workspace_id"))
    cache = pricing.price_cache_path(config_io.APP_DIR / "price-cache", workspace)
    try:
        _refresh_usage_prices(config, models, cache)
    except Exception:  # noqa: BLE001 -- The pricer rejects incomplete cached rates.
        logging.getLogger(__name__).debug("Cowork usage price refresh failed")
    return {
        "text": render_usage_report(
            savings.usage_summary(priced, price_cache=cache),
            incomplete=bool(pending or snapshot.get("incomplete_usage") is True),
        )
    }


def _selection_failure(reason: str | None) -> dict:
    if status := re.match(r"router returned HTTP \d{3}\b", reason or ""):
        detail = "the " + status.group()
    elif re.search(r"timed out|timeout", reason or "", re.IGNORECASE):
        detail = f"spawn routing timed out after {ROUTE_TIMEOUT_SECONDS:g} seconds"
    elif (reason or "").startswith("router request failed:"):
        detail = "the router could not be reached"
    else:
        detail = "the router returned no usable model selection"
    message = f"Cowork Smart Routing skipped: {detail}. Continuing with normal delegation."
    logging.getLogger(__name__).warning(message)
    return {"systemMessage": message}


def hook_output(
    payload: object,
    config: dict,
    controls_config: dict | None = None,
    *,
    plugin_root: Path | None = None,
) -> dict:
    if not isinstance(payload, dict):
        return {}
    controls_config = controls_config if controls_config is not None else config
    event = payload.get("hook_event_name")
    if not config.get("models"):
        controls = _controls_path(controls_config, payload)
        if controls is not None:
            with session_controls_lock():
                config_io.atomic_write_json(controls, {ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0"})
    if event == "NativeControl":
        return _control_output(config, payload, controls_config)
    compacted = event == "SessionStart" and payload.get("source") == "compact"
    # Before the routing check, so a session whose routing was turned off is told to stop.
    if not payload.get("agent_id") and (event == "UserPromptSubmit" or compacted):
        return _orchestrator_output(payload, config, controls_config, plugin_root)
    if not _enabled(controls_config, payload):
        return {}
    if event == "NativeDisplay":
        session_log.append_cowork_display(payload)
        return {}
    if event not in {"SessionStart", "NativeRoute"}:
        return {}
    if event != "SessionStart" and not _eligible_spawn(payload):
        return {}
    if not config.get("models"):
        return {}

    def authorize(deadline: float | None = None) -> tuple[str, bool | None]:
        token = _token(config)
        # Validation takes what authentication left of the spawn's budget, measured after it.
        timeout = None if deadline is None else max(0.001, deadline - time.monotonic())
        return token, _validated(config, payload, token, controls_config, timeout)

    if event == "SessionStart":
        token, validated = authorize()
    else:
        # A spawn's auth and model validation share its routing budget with selection.
        started = time.monotonic()
        deadline = started + ROUTE_TIMEOUT_SECONDS
        # Validation takes only the budget auth left, so it cannot outlive the spawn.
        checked = routing.run_within(deadline, lambda: authorize(deadline))
        # A validation the budget cut short is the spawn's timeout, not a model-list failure.
        if checked is None or checked[1] is None:
            with metrics.subagent_routing():
                routing.report_spawn_timeout(started)
            # The selection path rechecks the same control: routing turned off mid-check
            # is a quiet skip, not a timeout the user is told about.
            if not _enabled(controls_config, payload):
                return {}
            return _selection_failure(routing.SPAWN_ROUTE_TIMED_OUT_REASON)
        token, validated = checked
    if not validated:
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
                "additionalContext": ROUTING_CONTEXT,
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

    def settled(reason: str | None) -> None:
        # The boundary hands over the reason it settled on; a late worker cannot swap its own in.
        nonlocal selection_error
        selection_error = reason

    def select_child_route(task: str) -> tuple[routing.RoutingDecision | None, str | None]:
        policy_version = config.get("policy_version")
        revision = config.get("attachment_revision")
        # The child's task text drives the attachment payload; the child's
        # session id is not known at spawn time, so the payload's session id is
        # the parent the child inherits items from. The resolver's time comes
        # out of what the spawn's deadline has left.
        attachments = None
        request_timeout = ROUTE_TIMEOUT_SECONDS
        # A missing or unknown saved revision fails closed: the legacy flag
        # fallback is for CLI launches, not Cowork's saved-revision boundary.
        if not config.get("attachment_opt_out") and known_revision(revision):
            attachments, request_timeout = routing_payload_within(
                max(0.0, deadline - time.monotonic()),
                task,
                None,
                payload.get("session_id"),
                agent=AGENT_CLAUDE,
                revision=revision,
                desktop=True,
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return routing.BUDGET_SPENT
        decision, reason = routing.select_route(
            config["workspace"],
            token,
            task,
            routing.route_options_for(config["models"], "claude"),
            router_name=config["router_name"],
            provider=_provider(config),
            timeout=min(request_timeout, remaining),
            attribution_headers=attribution,
            # Cowork hook payloads carry the same session transcript_path as Claude Code.
            policy_version=policy_version,
            latest_user_instruction=(
                claude_routing.latest_user_instruction(payload) if policy_version else None
            ),
            attachment_context=attachments,
        )
        return decision, reason

    route = routing.resolve_spawn_route(
        payload,
        is_spawn_agent=claude_routing.is_spawn_agent_tool,
        decision_fn=select_child_route,
        model_id_mapper=lambda model: model,
        deadline=deadline,
        settled=settled,
    )
    if not _enabled(controls_config, payload):
        return {}
    if route is None:
        # The settled outcome decides: an in-time reason is reported, and no in-time reason
        # means the selection missed the deadline.
        return _selection_failure(selection_error or routing.SPAWN_ROUTE_TIMED_OUT_REASON)
    if route.decision.reasoning_effort is not None:
        # Cowork rewrites only the spawn model, never the effort, so the record
        # must not claim one the child never ran with.
        route = replace(route, decision=replace(route.decision, reasoning_effort=None))
    display_model = (
        route.decision.canonical_model
        or (config.get("model_display_names") or {}).get(route.routed_model)
        or routing.unwrap_anthropic_gateway_model(route.routed_model)
    )

    def record(_applied: dict, deadline_s: float | None) -> None:
        session_log.append_decision(
            COWORK_HARNESS,
            payload,
            route.task,
            route.decision,
            route.routed_model,
            routing_ms=round((time.monotonic() - started) * 1000),
            display_model=display_model,
            candidate_display_names=config.get("model_display_names"),
            deadline=deadline_s,
        )
        session_log.append_cowork_display(payload, deadline_s)

    # A late pick is neither applied nor recorded. The record waits no longer than the budget.
    published = commit(
        deadline,
        lambda: {
            "model": route.routed_model,
            "display_model": display_model,
            "rationale": route.decision.rationale,
        },
        record=record,
    )
    if published is None:
        return _selection_failure(routing.SPAWN_ROUTE_TIMED_OUT_REASON)
    return published


def _eligible_spawn(payload: dict) -> bool:
    tool_input = payload.get("tool_input")
    if not claude_routing.is_spawn_agent_tool(payload.get("tool_name")) or not isinstance(
        tool_input, dict
    ):
        return False
    if tool_input.get("resume") or routing.spawn_assignment(tool_input) is None:
        return False
    # A caller-named model is an explicit choice; the shared router keeps it silently.
    if routing.explicit_spawn_model(tool_input.get("model")) is not None:
        return False
    allowed = {
        "general-purpose",
        *(f"{PLUGIN_NAME}:{role}" for role in orchestrator.role_names()),
    }
    agent_type = tool_input.get("subagent_type", "general-purpose")
    return isinstance(agent_type, str) and agent_type in allowed


def run_hook(payload: object, path: Path, workspace: str) -> dict:
    data = payload if isinstance(payload, dict) else {}
    usage = data.get("hook_event_name") == "NativeUsage"
    fallback = {}
    if usage and data.get("action") == "report":
        from ucode.smart_routing.codex_savings import USAGE_UNAVAILABLE

        fallback = {"text": USAGE_UNAVAILABLE}
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(config, dict)
            or config.get("version") != 1
            or config.get("workspace") != workspace
        ):
            return fallback
        # Display-only, so keep it out of the routing fingerprint that names validation and controls files.
        usage_base_url = config.pop("usage_base_url", None)
        selected = config.get("workspace_id")
        if usage:
            pinned = workspace_headers(workspace).get("X-Databricks-Workspace-Id")
            if pinned and selected and pinned != selected:
                return fallback
            selected = pinned or selected
            if selected:
                pin(workspace, selected)
        profile = active_gateway_profile(workspace, selected)
        if profile is None:
            return fallback
        if usage:
            session, action = data.get("session_id"), data.get("action")
            if not isinstance(session, str) or not session or not isinstance(action, str):
                return fallback
            output = _usage_output(
                {**config, "workspace_id": selected}, session, action, data.get("snapshot")
            )
            if action == "report" and isinstance(output.get("text"), str):
                output["text"] = savings.with_usage_link(
                    output["text"], usage_base_url, session, requests_heading=REQUESTS_HEADING
                )
            return output
        if (
            isinstance(payload, dict)
            and payload.get("hook_event_name") == "NativeControl"
            and payload.get("action") == "off"
        ):
            return hook_output(payload, config)
        # Session controls retain the generated identity; validation follows current candidates.
        current = {**config, **_profile_routing_fields(profile, require_models=False)}
        return hook_output(payload, current, controls_config=config, plugin_root=path.parent)
    except Exception as exc:  # noqa: BLE001 -- Routing hooks preserve normal delegation on failure.
        logging.getLogger(__name__).warning(
            "Cowork Smart Routing hook failed (%s). Continuing with normal delegation.",
            type(exc).__name__,
        )
        metrics.failure(metrics.COMMAND_OPERATION, exc, continued_with_fallback=True)
        return fallback
