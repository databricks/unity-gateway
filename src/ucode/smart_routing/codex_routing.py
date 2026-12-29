"""Databricks Unity Gateway routing helpers for Codex sessions and subagents.

Codex-specific configuration on top of the shared :mod:`ucode.smart_routing.routing`
core: the workspace-backed route options, the ``spawn_agent`` tool
detector, the Codex model-id translation, and the artifact paths.
"""

from __future__ import annotations

import json
import re
import threading
import time

# Re-exported so tests can patch the shared ``urlopen`` seam via
# ``codex_routing.urllib.request`` — the actual call lives in ``routing``, but
# Python modules are singletons so patching this name patches the one call site.
import urllib.request  # noqa: F401
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

from ucode.codex_config import provider_http_headers
from ucode.config_io import APP_DIR
from ucode.constants import AGENT_CODEX
from ucode.smart_routing import (
    orchestrator,
    route_validation,
    routing,
    session_env,
    session_log,
)
from ucode.smart_routing.attachment_context import routing_payload_within
from ucode.smart_routing.config import routed_effort_accepted
from ucode.smart_routing.deadline import commit
from ucode.smart_routing.routing import RoutingDecision
from ucode.smart_routing.session_env import session_revision

# How long a spawn whose pick settled in budget waits for the price gate's late check.
LATE_DECLINE_GRACE_S = 1.0

ROUTER_NAME = routing.ROUTER_NAME
ROUTING_PATH = routing.ROUTING_PATH
REQUEST_TIMEOUT_S = routing.REQUEST_TIMEOUT_S
SPAWN_AGENT_TOOL_SUFFIX = "spawn_agent"
CANARY_PATH = APP_DIR / "codex-smart-routing-canary.json"
AUDIT_PATH = APP_DIR / "codex-smart-routing-audit.jsonl"
DECISIONS_PATH = APP_DIR / "codex-smart-routing-decisions.jsonl"
MAX_AUDIT_RATIONALE_CHARS = 1000
SUBAGENT_NOTICE_CONFIG = routing.SubagentNoticeConfig(
    name_field="task_name",
    prompt_field="message",
    leading_newline=True,
)

_GPT_RE = re.compile(r"gpt-(\d+)(?:[.-](\d+))?(?:[.-](\d+))?(-.+|[a-z].*)?")


def prioritize_gpt_models(models: list[str]) -> list[str]:
    """Prefer numbered GPT targets while preserving provider IDs and relative order."""
    return list(dict.fromkeys([*(model for model in models if _GPT_RE.search(model)), *models]))


def codex_route_options(available_models: list[str]) -> list[tuple[str, str]]:
    models = list(dict.fromkeys(available_models))
    if len(models) > routing.MAX_ROUTE_OPTIONS:
        models = prioritize_gpt_models(models)[: routing.MAX_ROUTE_OPTIONS]
    return routing.route_options_for(models, "codex")


def validate_codex_model_list(
    workspace: str,
    token: str,
    available_models: list[str],
    *,
    provider: str | None = None,
) -> dict[str, Any]:
    """Return the shared route validation verdict for the Codex model list."""
    return route_validation.validate(
        workspace,
        token,
        codex_route_options(available_models),
        router_name=routing.configured_router_name(),
        provider=provider,
        available_harness=AGENT_CODEX,
    )


def request_routing_decision(
    workspace: str,
    token: str,
    task: str,
    available_models: list[str],
    *,
    timeout: float = REQUEST_TIMEOUT_S,
    log: Callable[[str], None] | None = None,
    attribution_headers: Mapping[str, str] | None = None,
    provider: str | None = None,
    policy_version: str | None = None,
    latest_user_instruction: str | None = None,
    attachment_context: dict | None = None,
) -> tuple[RoutingDecision | None, str | None]:
    """Ask the router for a servable Codex model."""
    route_options = codex_route_options(available_models)
    if not route_options:
        return None, "no cached model services are available"
    if attribution_headers is None:
        attribution_headers = routing.attribution_headers(
            "codex", harness_headers=provider_http_headers()
        )
    router_name = routing.configured_router_name()
    if log is not None:
        # latest_user_instruction is user content, so it stays out of the logged body.
        # attachment_context is user content too and stays out of the logged body.
        payload = {
            "route_options": [
                {"model": model, "harness": harness} for model, harness in route_options
            ],
            "task": {"prompt": task},
            "route_selector": routing.route_selector(router_name, policy_version=policy_version),
        }
        url = workspace.rstrip("/") + ROUTING_PATH
        log(f"[ROUTE] request POST {url}: {json.dumps(payload, separators=(',', ':'))}")
    # Routed effort is revision-scoped: a codex select accepts an effort level
    # only on a revision that enables it (a routed session only), and a
    # session's explicit effort off beats the revision.
    revision = session_revision()
    accept_effort = routed_effort_accepted(
        revision, session_env.effective_environment(agent=AGENT_CODEX)
    )
    return routing.select_route(
        workspace,
        token,
        task,
        route_options,
        router_name=router_name,
        timeout=timeout,
        attribution_headers=attribution_headers,
        attachment_context=attachment_context,
        **({"accept_reasoning_effort": True} if accept_effort else {}),
        **({"provider": provider} if provider else {}),
        **(
            {
                "policy_version": policy_version,
                "latest_user_instruction": latest_user_instruction,
            }
            if policy_version
            else {}
        ),
    )


def _latest_user_instruction() -> str | None:
    """The human's latest turn, shared by the interposer through the session controls."""
    try:
        return session_env.read_latest_user_instruction(session_env.session_env_path())
    except (OSError, RuntimeError):
        return None


def route_pre_tool_use(
    payload: dict[str, Any],
    *,
    workspace: str,
    token: str,
    available_models: list[str],
    timeout: float = REQUEST_TIMEOUT_S,
    audit_decision: bool = False,
    provider: str | None = None,
    show_notice: bool = True,
    bundled_catalog: bool = True,
    allowed_models: frozenset[str] | None = None,
    deadline: float | None = None,
) -> dict[str, Any] | None:
    """Route one Codex ``spawn_agent`` call and rewrite its model."""
    if deadline is None:
        deadline = time.monotonic() + min(timeout, routing.SPAWN_ROUTE_BUDGET_S)
    record = None
    decision_id = None
    explanation = None
    decline: str | None = None
    pick_in_budget = threading.Event()
    decided = threading.Event()
    settled: tuple[str, RoutingDecision] | None = None
    attribution = routing.attribution_headers(
        "codex",
        session_id=payload.get("session_id"),
        # Codex's root thread ID is its session ID, which its own inference sends as thread-id.
        agent_id=payload.get("agent_id") or payload.get("session_id"),
        harness_headers=provider_http_headers(),
    )
    if audit_decision:
        started = time.monotonic()

        def record(payload, task, decision, requested, deadline_s):
            nonlocal decision_id, explanation
            routing_ms = round((time.monotonic() - started) * 1000)
            logged = (
                replace(decision, rationale="(declined) " + decision.rationale)
                if decline is not None
                else decision
            )
            # Bound diagnostic text without changing the router input or native hook output.
            audit = replace(
                logged,
                rationale=logged.rationale[:MAX_AUDIT_RATIONALE_CHARS],
                raw_rationale=logged.raw_rationale[:MAX_AUDIT_RATIONALE_CHARS]
                if logged.raw_rationale is not None
                else None,
            )
            # The decisions file is the pending store subagent starts reconcile
            # against, and a declined agent never starts: writing its pick
            # would leave a decision pending that a later spawn in the session
            # gets attributed to. The declined pick and the router call it cost
            # stay visible in the session log, marked "(declined)".
            if decline is None:
                routing.write_decision_record(
                    DECISIONS_PATH, payload, task, audit, requested, include_task_text=False
                )
            explanation = logged.explanation
            decision_id = session_log.append_decision(
                AGENT_CODEX,
                payload,
                task,
                logged,
                requested,
                routing_ms=routing_ms,
                deadline=deadline_s,
            )

    orchestrator.note_spawn(payload, agent=AGENT_CODEX)
    payload = orchestrator.with_verbatim_brief(payload, agent=AGENT_CODEX)
    available_models = orchestrator.explorer_route_models(
        payload, available_models, agent=AGENT_CODEX
    )
    name_suffix = " [orchestrator on]" if orchestrator.enabled(agent=AGENT_CODEX) else ""
    # The interposer records the human's latest turn beside the session controls;
    # hook subprocesses read it there. The shared state is only read when the
    # policy layer is opted into; missing state just leaves the field out.
    policy_version = routing.configured_policy_version()
    user_instruction = _latest_user_instruction() if policy_version else None

    def decide(task: str) -> tuple[RoutingDecision | None, str | None]:
        nonlocal decline, settled
        try:
            pinned = orchestrator.pinned_pick(payload, agent=AGENT_CODEX)
            explorer_root_fallback = False
            if pinned is None:
                pinned = orchestrator.explorer_root_pick(
                    payload, available_models, agent=AGENT_CODEX
                )
                explorer_root_fallback = pinned is not None
            if pinned is not None:
                decision, reason = pinned, None
            else:
                # The spawn's own task text drives the attachment payload; the
                # child's Codex session is not born yet, so the routing hook's
                # session id is the parent the child inherits items from.
                attachments, request_timeout = routing_payload_within(
                    max(0.0, deadline - time.monotonic()),
                    task,
                    None,
                    payload.get("session_id"),
                    agent=AGENT_CODEX,
                )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return routing.BUDGET_SPENT
                decision, reason = request_routing_decision(
                    workspace,
                    token,
                    task,
                    available_models,
                    timeout=min(request_timeout, remaining),
                    attribution_headers=attribution,
                    policy_version=policy_version,
                    latest_user_instruction=user_instruction,
                    attachment_context=attachments,
                    **({"provider": provider} if provider else {}),
                )
            if (
                decision is not None
                and allowed_models is not None
                and decision.model not in allowed_models
            ):
                return None, "router selected a model it was not offered"
            # An in-budget pick is an answer, so its refusal is enforced even if the gate lands late.
            if commit(deadline, lambda: True):
                settled = (task, decision) if decision is not None else None
                pick_in_budget.set()
            # An unknown price does not establish that the pick costs at least the root;
            # a failed router call likewise leaves the original delegation unchanged.
            decline = (
                orchestrator.selective_decline(payload, decision.model, agent=AGENT_CODEX)
                if decision is not None and not explorer_root_fallback
                else None
            )
            return decision, reason
        finally:
            decided.set()

    output = routing.route_spawn_tool(
        payload,
        is_spawn_agent=is_spawn_agent_tool,
        decision_fn=decide,
        model_id_mapper=lambda model: codex_model_id(model, bundled_catalog=bundled_catalog),
        notice_config=replace(
            SUBAGENT_NOTICE_CONFIG, name_suffix=name_suffix, show_message=show_notice
        ),
        record_decision=record,
        deadline=deadline,
    )
    # A late gate check is waited out only for an in-budget pick, and only for a short grace.
    gate_landed = True
    if output is None and pick_in_budget.is_set() and not decided.is_set():
        gate_landed = decided.wait(LATE_DECLINE_GRACE_S)
    if decline and pick_in_budget.is_set() and gate_landed:
        if output is None and record is not None and settled is not None:
            # The boundary recorded nothing for the timed-out spawn; log the late denial.
            task, decision = settled
            # The spawn's deadline is already spent, so append_decision's lock wait would be
            # zero and a briefly held log would drop the record; allow the grace instead.
            record(
                payload,
                task,
                decision,
                codex_model_id(decision.model, bundled_catalog=bundled_catalog),
                time.monotonic() + LATE_DECLINE_GRACE_S,
            )
        return orchestrator.deny_output(decline)
    if output is not None:
        fields = session_log.receipt_fields(explanation, decision_id)
        if fields:
            # Like the Claude receipt, this names the model the rewrite
            # launched, so "report only that model" stays unambiguous when the
            # launched and requested models differ.
            receipt = {
                "launched_model": output["hookSpecificOutput"]["updatedInput"].get("model"),
                **fields,
            }
            output["hookSpecificOutput"]["additionalContext"] = (
                f"Smart Router decision: {json.dumps(receipt)}. Report only the launched model in "
                "ordinary updates and answers; do not compare it with the requested model unless "
                "the user asks about the difference."
            )
    return output


def is_spawn_agent_tool(tool_name: Any) -> bool:
    """Return whether a hook payload names Codex's subagent spawn tool."""
    if not isinstance(tool_name, str):
        return False
    normalized = tool_name.strip().lower()
    return normalized == "agent" or normalized.endswith(SPAWN_AGENT_TOOL_SUFFIX)


def record_session_start(payload: dict[str, Any]) -> None:
    """Write a canary proving Codex trusted and ran the routing hooks."""
    routing.record_session_start(CANARY_PATH, payload)


def record_subagent_start(payload: dict[str, Any], *, claim_notice: bool = True) -> dict[str, Any]:
    """Append the model Codex actually selected for a routed subagent."""
    return routing.record_subagent_start(
        DECISIONS_PATH, AUDIT_PATH, payload, claim_notice=claim_notice
    )


def record_subagent_result(payload: dict[str, Any]) -> dict[str, Any] | None:
    if not is_spawn_agent_tool(payload.get("tool_name")):
        return None
    return routing.record_subagent_result(DECISIONS_PATH, AUDIT_PATH, payload)


def record_subagent_hook_output(
    event: str, payload: dict[str, Any], environment: Mapping[str, str]
) -> dict[str, str] | None:
    from ucode.smart_routing.config import subagent_model_visible

    record = (
        record_subagent_start(payload)
        if event == "record-subagent"
        else record_subagent_result(payload)
    )
    return routing.subagent_hook_output(
        record, agent_name="Codex", show_model=subagent_model_visible(environment)
    )


def clear_routing_artifacts() -> None:
    """Remove ucode-owned routing canary, audit, lock, and decision files."""
    routing.clear_artifacts(
        (CANARY_PATH, AUDIT_PATH, routing.audit_lock_path(AUDIT_PATH), DECISIONS_PATH)
    )


def catalog_is_bundled(*, provider: str | None, model_location: str | None) -> bool:
    """Whether Codex's model list is the bundled catalog, not a model location's or provider's."""
    return not (provider or model_location)


def codex_model_id(model: str, *, bundled_catalog: bool = True) -> str:
    """Map a UC GPT service ID to Codex's bundled catalog slug.

    Codex's bundled GPT catalog owns the model metadata for these aliases,
    while the Unity Gateway resolves them back to the matching ``system.ai`` service.
    Leave non-GPT models unchanged because their metadata comes from the gateway catalog.

    A model location or provider replaces the list Codex offers, and the slug alias is
    only a hidden entry there, which spawns and model switches reject. Those ids pass through.
    """
    if not bundled_catalog:
        return model
    tail = model.rsplit("/", 1)[-1]
    if tail in {"databricks-gpt-5-2-codex", "databricks-gpt-5-4-nano"}:
        return tail
    if model.startswith("system.ai."):
        bare = model.removeprefix("system.ai.")
    elif tail.startswith("databricks-"):
        bare = tail.removeprefix("databricks-")
    else:
        return model
    match = _GPT_RE.fullmatch(bare)
    if not match:
        return model
    major, minor, patch, suffix = match.groups()
    version = major
    if minor is not None:
        version += f".{minor}"
    if patch is not None:
        version += f".{patch}"
    return f"gpt-{version}{suffix or ''}"
