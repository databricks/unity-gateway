"""Offline tests for the hook-delivered Codex orchestration owner contract."""

from __future__ import annotations

import hashlib
import io
import json
import re
import sys
from pathlib import Path

import pytest

from ucode import skills
from ucode.constants import (
    AGENT_CLAUDE,
    AGENT_CODEX,
    SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
    SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR,
    SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR,
)
from ucode.smart_routing import config, orchestrator, session_env
from ucode.smart_routing.orchestrator import bound_owner_contract

SHIPPED_SKILL = (
    Path(__file__).parents[1] / "skills/smart-router-orchestrator/SKILL.codex.md"
).read_text(encoding="utf-8")
CONTRACT_MARKER = "<!-- DELEGATED_OWNER_CONTRACT_BEGIN -->"
FORWARDING_INSTRUCTION = "This harness does not deliver the owner contract to children directly."

MARKER_SKILL = (
    "# Orchestration\n\n"
    "<!-- DELEGATED_OWNER_CONTRACT_BEGIN -->\n"
    "Every delegated owner executes its task through verified completion.\n"
    "<!-- DELEGATED_OWNER_CONTRACT_END -->\n"
)
NO_MARKER_SKILL = "# Orchestration without a contract block.\n"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _enable_orchestration(monkeypatch, *, version: str) -> None:
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, version)
    controls: dict[str, str] = {}
    session_env.start_session(controls)
    for key, value in controls.items():
        monkeypatch.setenv(key, value)


def _prompt_payload() -> dict:
    return {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "fix the parser"}


def _context(monkeypatch, *, agent: str, version: str, payload=None) -> str | None:
    _enable_orchestration(monkeypatch, version=version)
    output = orchestrator.hook_output(payload or _prompt_payload(), agent=agent)
    if output is None:
        return None
    return output["hookSpecificOutput"]["additionalContext"]


def _delivered_skill() -> str:
    """The skill text the hook actually reads.

    The venv's site-packages carries its own skills snapshot, which may lag the
    checkout (CI restores a cached venv keyed by uv.lock and pyproject only), so
    expectations must follow this source rather than the repository file.
    """
    entrypoint = skills.skill_entrypoint(orchestrator.skill_directory(), AGENT_CODEX)
    return entrypoint.read_text(encoding="utf-8")


def test_codex_context_carries_the_full_workflow_and_forwarding_instruction(monkeypatch):
    context = _context(monkeypatch, agent=AGENT_CODEX, version=config.SUBAGENT_ORCH_V2)
    workflow = _delivered_skill()

    assert "Smart Router Orchestrator is on for this session" in context
    assert "If the workflow is truncated and not already in context" in context
    directory = orchestrator.skill_directory()
    assert f"Skill directory: {directory}" in context
    # The delivered workflow is the complete skill file, not a truncated copy.
    assert workflow in context
    # The appendix follows the skill the hook actually read: one forwarding
    # instruction when it carries a contract, none when it does not.
    contract = bound_owner_contract(
        {"body": workflow, "sha256": hashlib.sha256(workflow.encode()).hexdigest()}
    )
    if contract is None:
        assert FORWARDING_INSTRUCTION not in context
    else:
        assert context.count(FORWARDING_INSTRUCTION) == 1
        assert workflow.count(CONTRACT_MARKER) == context.count(CONTRACT_MARKER)
        assert "<delegated_owner_contract sha256=" not in context


def test_compact_hook_delivers_the_same_owner_contract_context(monkeypatch):
    compact = {"hook_event_name": "SessionStart", "source": "compact", "session_id": "s1"}
    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V1)

    output = orchestrator.hook_output(compact, agent=AGENT_CODEX)

    context = output["hookSpecificOutput"]["additionalContext"]
    workflow = _delivered_skill()
    assert workflow in context
    contract = bound_owner_contract(
        {"body": workflow, "sha256": hashlib.sha256(workflow.encode()).hexdigest()}
    )
    if contract is not None:
        assert context.count(FORWARDING_INSTRUCTION) == 1


def test_unreadable_or_corrupt_skill_never_activates(monkeypatch, tmp_path):
    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V1)
    monkeypatch.setattr(
        skills, "skill_entrypoint", lambda directory, agent: Path("/nonexistent/SKILL.codex.md")
    )
    assert orchestrator.hook_output(_prompt_payload(), agent=AGENT_CODEX) is None

    corrupt = tmp_path / "SKILL.codex.md"
    corrupt.write_text(
        SHIPPED_SKILL.replace("DELEGATED_OWNER_CONTRACT_END", "DELEGATED_OWNER_CONTRACT_CLOSE"),
        encoding="utf-8",
    )
    monkeypatch.setattr(skills, "skill_entrypoint", lambda directory, agent: corrupt)
    assert orchestrator.hook_output(_prompt_payload(), agent=AGENT_CODEX) is None


def test_claude_context_carries_the_workflow_without_the_codex_appendix(monkeypatch):
    context = _context(monkeypatch, agent=AGENT_CLAUDE, version=config.SUBAGENT_ORCH_V1)

    assert "Smart Router Orchestrator is on for this session" in context
    assert orchestrator.CLAUDE_AGENT_DESCRIPTION in context
    # Claude children receive their contract in the Task prompt, not this appendix.
    assert FORWARDING_INSTRUCTION not in context


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_active_context_names_its_source_and_defers_to_caller_instructions(agent):
    context = orchestrator.active_context(agent)
    assert context is not None

    # The notice names its source, its precedence rule, and its own agent's instruction
    # surfaces — never the other agent's.
    notice = context.split("Skill directory:", 1)[0]
    assert "Unity Gateway" in notice
    assert "take precedence" in notice
    documents = "CLAUDE.md" if agent == AGENT_CLAUDE else "AGENTS.md"
    other = "AGENTS.md" if agent == AGENT_CLAUDE else "CLAUDE.md"
    assert documents in notice
    assert other not in notice


@pytest.mark.parametrize("answer_delivery", [False, True])
@pytest.mark.parametrize("event", ["prompt", "compact", "resume"])
def test_claude_context_fits_claude_codes_additional_context_limit(
    monkeypatch, tmp_path, answer_delivery, event, record_property
):
    # Over the limit, Claude Code shows the model only a file pointer and a 2K preview.
    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V1)
    marker = (
        orchestrator.session_env_path().parent / orchestrator.claude_answer_delivery.CAPABILITY_FILE
    )
    if answer_delivery:
        marker.touch()
    # Measure the complete delivered output, including its id, at a long install path.
    deep = tmp_path / ("d" * 120) / "skills" / "smart-router-orchestrator"
    # CI may restore a venv containing main's old bundled skill; measure this checkout.
    shipped = Path(__file__).parents[1] / "skills" / skills.SMART_ROUTER_ORCHESTRATOR_SKILL
    deep.mkdir(parents=True)
    (deep / "SKILL.claude.md").write_text(
        (shipped / "SKILL.claude.md").read_text(encoding="utf-8"), encoding="utf-8"
    )
    monkeypatch.setattr(orchestrator, "skill_directory", lambda: deep)
    payload = (
        _prompt_payload()
        if event == "prompt"
        else {"hook_event_name": "SessionStart", "source": event, "session_id": "s1"}
    )
    output = orchestrator.hook_output(payload, agent=AGENT_CLAUDE)
    if event == "resume":
        assert output is None
        output = orchestrator.hook_output(_prompt_payload(), agent=AGENT_CLAUDE)

    context = output["hookSpecificOutput"]["additionalContext"]
    record_property("context_characters", len(context))
    record_property("skill_directory_characters", len(str(deep)))
    assert context.startswith(orchestrator.CONTEXT_ID_PREFIX)
    assert "## Integrate and verify" in context
    assert len(context) <= orchestrator.CLAUDE_ADDITIONAL_CONTEXT_LIMIT
    assert orchestrator.CLAUDE_ADDITIONAL_CONTEXT_LIMIT - len(context) >= 200


def test_claude_context_omits_the_skill_frontmatter(monkeypatch):
    context = _context(monkeypatch, agent=AGENT_CLAUDE, version=config.SUBAGENT_ORCH_V1)

    assert "argument-hint:" not in context
    assert "# Smart Router Orchestrator" in context


def test_bound_owner_contract_extracts_the_hash_bound_marked_form():
    contract = bound_owner_contract({"body": MARKER_SKILL, "sha256": _digest(MARKER_SKILL)})

    assert contract is not None
    inner = (
        MARKER_SKILL.split(CONTRACT_MARKER, 1)[1]
        .split("<!-- DELEGATED_OWNER_CONTRACT_END -->", 1)[0]
        .strip()
    )
    digest = hashlib.sha256(inner.encode()).hexdigest()
    assert contract == (
        f'<delegated_owner_contract sha256="{digest}">\n{inner}\n</delegated_owner_contract>'
    )


def test_bound_owner_contract_requires_the_complete_hash_bound_skill():
    with pytest.raises(ValueError, match="hash-bound"):
        bound_owner_contract({"body": MARKER_SKILL, "sha256": "wrong"})
    broken = MARKER_SKILL.replace("DELEGATED_OWNER_CONTRACT_END", "DELEGATED_OWNER_CONTRACT_CLOSE")
    with pytest.raises(ValueError, match="ordered pair"):
        bound_owner_contract({"body": broken, "sha256": _digest(broken)})
    empty = MARKER_SKILL.replace(
        "Every delegated owner executes its task through verified completion.", ""
    )
    with pytest.raises(ValueError, match="empty"):
        bound_owner_contract({"body": empty, "sha256": _digest(empty)})


def test_bound_owner_contract_skips_skills_without_contract_markers():
    assert (
        bound_owner_contract({"body": NO_MARKER_SKILL, "sha256": _digest(NO_MARKER_SKILL)}) is None
    )


def test_shipped_skill_carries_at_most_one_intact_owner_contract():
    if CONTRACT_MARKER in SHIPPED_SKILL:
        assert (
            bound_owner_contract({"body": SHIPPED_SKILL, "sha256": _digest(SHIPPED_SKILL)})
            is not None
        )
    else:
        assert "<!-- DELEGATED_OWNER_CONTRACT_END -->" not in SHIPPED_SKILL


def test_shipped_codex_skill_closes_only_running_children():
    normalized = " ".join(SHIPPED_SKILL.split())
    assert "Close only a child that is still running and must be stopped" in normalized
    assert "a child whose result has returned needs no close call" in normalized


def _tool(name: str, **extra) -> dict:
    return {"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": name, **extra}


# The measured per-token rates the price rules were tuned on, written to a launch-shaped
# cache file so the orchestrator reads them the way it reads UG's live rate cache.
_MEASURED_PRICES = {
    "claude-haiku-5-5": {
        "cache_read": "0.01",
        "cache_write_5m": "0.125",
        "input": "0.1",
        "output": "0.5",
    },
    "claude-opus-5-5": {
        "cache_read": "0.2",
        "cache_write_5m": "5.0",
        "input": "4.0",
        "output": "20.0",
    },
    "claude-sonnet-5-5": {
        "cache_read": "0.1",
        "cache_write_5m": "2.5",
        "input": "2.0",
        "output": "10.0",
    },
    "glm-5-3": {"cache_read": "0.26", "cache_write_5m": "1.4", "input": "1.4", "output": "4.4"},
    "glm-5-3-flash": {
        "cache_read": "0.03",
        "cache_write_5m": "0.15",
        "input": "0.15",
        "output": "0.5",
    },
    "gpt-6-1-sol": {
        "cache_read": "0.1",
        "cache_write_5m": "2.5",
        "input": "2.0",
        "output": "10.0",
    },
    "gpt-6-1-terra": {
        "cache_read": "0.05",
        "cache_write_5m": "1.25",
        "input": "1.0",
        "output": "5.0",
    },
    "gpt-6-2-astra": {
        "cache_read": "0.4",
        "cache_write_5m": "10.0",
        "input": "8.0",
        "output": "40.0",
    },
    "gpt-6-2-sol": {
        "cache_read": "0.1",
        "cache_write_5m": "2.5",
        "input": "2.0",
        "output": "10.0",
    },
    "gpt-6-astra": {
        "cache_read": "1.0",
        "cache_write_5m": "12.5",
        "input": "10.0",
        "output": "50.0",
    },
    "gpt-6-luna": {
        "cache_read": "0.01",
        "cache_write_5m": "0.125",
        "input": "0.1",
        "output": "0.5",
    },
    "kimi-k3-1-pro": {
        "cache_read": "0.05",
        "cache_write_5m": "1.25",
        "input": "1.0",
        "output": "5.0",
    },
}


def _write_launch_price_cache(monkeypatch) -> Path:
    """Write the measured rates as a live price cache and point the launch env at it."""
    from ucode.smart_routing import pricing

    prices = {
        key: price
        for key, raw in _MEASURED_PRICES.items()
        if (price := pricing.load_price(raw)) is not None
    }
    cache = session_env.session_env_path().parent / "model-prices-launch-test.json"
    pricing.write_price_cache(cache, prices)
    monkeypatch.setenv(SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR, str(cache))
    return cache


def test_codex_orchestrator_leaves_the_spawn_model_to_routing():
    # A spawn that names a model is not routed, so the guidance must tell the leader to omit it.
    normalized = " ".join(SHIPPED_SKILL.split())
    assert "omit `model` on initial native `spawn_agent` calls" in normalized


def _feature_on(monkeypatch) -> None:
    _enable_orchestration(monkeypatch, version=config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")


def _priced_root(monkeypatch, agent: str) -> None:
    from ucode.smart_routing import pricing

    root = "databricks-claude-opus-5-5" if agent == AGENT_CLAUDE else "system.ai.gpt-6-2-sol"
    monkeypatch.setenv(SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, root)
    raw = {
        "claude-haiku-5-5": {
            "cache_read": "0.01",
            "cache_write_5m": "0.125",
            "input": "0.1",
            "output": "0.5",
        },
        "claude-opus-5-5": {
            "cache_read": "0.2",
            "cache_write_5m": "5.0",
            "input": "4.0",
            "output": "20.0",
        },
        "glm-5-3-flash": {
            "cache_read": "0.03",
            "cache_write_5m": "0.15",
            "input": "0.15",
            "output": "0.5",
        },
        "gpt-6-2-astra": {
            "cache_read": "0.4",
            "cache_write_5m": "10.0",
            "input": "8.0",
            "output": "40.0",
        },
        "gpt-6-2-sol": {
            "cache_read": "0.1",
            "cache_write_5m": "2.5",
            "input": "2.0",
            "output": "10.0",
        },
        "gpt-6-1-sol": {
            "cache_read": "0.1",
            "cache_write_5m": "2.5",
            "input": "2.0",
            "output": "10.0",
        },
        "gpt-6-1-terra": {
            "cache_read": "0.05",
            "cache_write_5m": "1.25",
            "input": "1.0",
            "output": "5.0",
        },
        "gpt-6-luna": {
            "cache_read": "0.01",
            "cache_write_5m": "0.125",
            "input": "0.1",
            "output": "0.5",
        },
    }
    prices = {
        key: price for key, value in raw.items() if (price := pricing.load_price(value)) is not None
    }
    cache = session_env.session_env_path().parent / "model-prices-launch-test.json"
    pricing.write_price_cache(cache, prices)
    monkeypatch.setenv(SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR, str(cache))


# --- Prompt-time route (hook path) ---


def _route_payload(session: str = "route-s1") -> dict:
    return {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session,
        "turn_id": "turn-1",
        "prompt": "fix the parser",
    }


def _owner_spawn(payload: dict, agent: str) -> dict:
    tool_input = (
        {"subagent_type": "worker", "prompt": "implement"}
        if agent == AGENT_CLAUDE
        else {"agent_type": "worker", "message": "implement"}
    )
    return {**payload, "tool_input": tool_input}


def _routed_session(monkeypatch, agent: str) -> None:
    _feature_on(monkeypatch)
    _priced_root(monkeypatch, agent)
    # The delegate instruction's verbatim-brief promise needs the attach path on.
    for name in orchestrator.BRIEF_ATTACHMENT_FLAGS:
        monkeypatch.delenv(name, raising=False)


def _turn_brief(payload: dict, note: str) -> str | None:
    """The composed Codex spawn brief for the payload's turn, or None with no saved task."""
    spawn = {
        "session_id": payload["session_id"],
        "turn_id": payload["turn_id"],
        "tool_name": "spawn_agent",
        "tool_input": {"agent_type": "worker", "message": note},
    }
    composed = orchestrator.with_verbatim_brief(spawn, agent=AGENT_CODEX)
    if composed is spawn:
        return None
    return composed["tool_input"]["message"]


def test_codex_task_is_saved_only_for_delegation_and_cleared_at_turn_end(monkeypatch):
    _routed_session(monkeypatch, AGENT_CODEX)
    payload = {**_route_payload("codex-private"), "turn_id": "turn-1"}

    # A prompt event without a routed turn never composes a spawn brief.
    orchestrator.hook_output(payload, agent=AGENT_CODEX)
    assert _turn_brief(payload, "Inspect the parser") is None

    native = orchestrator.prompt_route_output(
        payload, "system.ai.gpt-6-2-sol", "native", agent=AGENT_CODEX
    )
    assert native["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert _turn_brief(payload, "Inspect the parser") is None

    delegated = orchestrator.prompt_route_output(
        payload, "databricks-glm-5-3-flash", "delegate", agent=AGENT_CODEX
    )
    assert delegated["hookSpecificOutput"]["additionalContext"].startswith(
        orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CODEX]
    )
    assert _turn_brief(payload, "Inspect the parser") == (
        f"{payload['prompt']}\n\n{orchestrator.VERBATIM_BRIEF_NOTE} Inspect the parser"
    )
    # The task stays published for the whole turn: a follow-up owner the one-owner
    # note allows after a failed first owner receives the same verbatim request.
    assert _turn_brief(payload, "Retry the failure") == (
        f"{payload['prompt']}\n\n{orchestrator.VERBATIM_BRIEF_NOTE} Retry the failure"
    )
    # A spawn from another turn never reads this turn's task.
    assert _turn_brief({**payload, "turn_id": "turn-other"}, "Inspect the parser") is None

    second = {**payload, "turn_id": "turn-2", "prompt": "another request"}
    orchestrator.prompt_route_output(
        second, "databricks-glm-5-3-flash", "delegate", agent=AGENT_CODEX
    )
    # The previous turn's task is cleared; only the current turn's is attachable.
    assert _turn_brief(payload, "Inspect the parser") is None
    assert _turn_brief(second, "Mention another request in passing") == (
        f"{second['prompt']}\n\n{orchestrator.VERBATIM_BRIEF_NOTE} Mention another request in passing"
    )

    third = {**payload, "turn_id": "turn-3", "prompt": "third request"}
    orchestrator.prompt_route_output(
        third, "databricks-glm-5-3-flash", "delegate", agent=AGENT_CODEX
    )
    assert _turn_brief(third, "Inspect the parser") == (
        f"{third['prompt']}\n\n{orchestrator.VERBATIM_BRIEF_NOTE} Inspect the parser"
    )
    next_prompt = {**payload, "turn_id": "turn-4", "prompt": "next request"}
    orchestrator.hook_output(next_prompt, agent=AGENT_CODEX)
    # The next prompt clears the saved task: the turn's spawns no longer attach it.
    assert _turn_brief(third, "Inspect the parser") is None


def test_a_previous_turns_spawn_never_attaches_after_a_new_prompt_begins(monkeypatch):
    _routed_session(monkeypatch, AGENT_CODEX)
    previous = _route_payload("stale-spawn")
    orchestrator.prompt_route_output(previous, "databricks-glm-5-3-flash", "old", agent=AGENT_CODEX)
    assert _turn_brief(previous, "Inspect the parser") is not None
    current = {**previous, "turn_id": "turn-2", "prompt": "new request"}
    nonce = orchestrator.begin_async_route(current)
    assert nonce is not None
    orchestrator.finish_async_route(
        current, "databricks-glm-5-3-flash", "new", agent=AGENT_CODEX, nonce=nonce
    )
    # The new turn's delegate state is live, yet a stale spawn from the earlier turn
    # composes unchanged: the new prompt's begin cleared the earlier turn's task.
    assert _turn_brief(previous, "Inspect the parser") is None
    assert _turn_brief(current, "Inspect the parser") is not None


def test_codex_spawn_hook_attaches_the_verbatim_task_on_a_delegating_turn(monkeypatch):
    from ucode.smart_routing import codex_routing

    _routed_session(monkeypatch, AGENT_CODEX)
    payload = _route_payload("codex-attach")
    delegated = orchestrator.prompt_route_output(
        payload, "databricks-glm-5-3-flash", "delegate", agent=AGENT_CODEX
    )
    assert delegated["hookSpecificOutput"]["additionalContext"].startswith(
        orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CODEX]
    )
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *_args, **_kwargs: (
            codex_routing.RoutingDecision(model="databricks-gpt-5-5", rationale="r"),
            None,
        ),
    )
    spawn = {
        "session_id": payload["session_id"],
        "turn_id": payload["turn_id"],
        "tool_name": "spawn_agent",
        "tool_input": {"agent_type": "worker", "message": "Do the task."},
    }
    output = codex_routing.route_pre_tool_use(
        spawn,
        workspace="https://example.com",
        token="token",
        available_models=["databricks-gpt-5-5"],
    )
    # The delegate instruction tells the Codex root to send only the short note, so
    # the spawn hook itself must attach the user's request to the owner's brief.
    assert output["hookSpecificOutput"]["updatedInput"]["message"] == (
        f"{payload['prompt']}\n\n{orchestrator.VERBATIM_BRIEF_NOTE} Do the task."
    )


def test_an_unrouted_codex_spawn_defers_to_the_native_flow(monkeypatch):
    from ucode.smart_routing import codex_routing

    _routed_session(monkeypatch, AGENT_CODEX)
    payload = _route_payload("codex-attach-unrouted")
    delegated = orchestrator.prompt_route_output(
        payload, "databricks-glm-5-3-flash", "delegate", agent=AGENT_CODEX
    )
    assert delegated["hookSpecificOutput"]["additionalContext"].startswith(
        orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CODEX]
    )
    spawn = {
        "session_id": payload["session_id"],
        "turn_id": payload["turn_id"],
        "tool_name": "spawn_agent",
        # The caller named a model, so routing declines to rewrite it.
        "tool_input": {"agent_type": "worker", "model": "gpt-5-5", "message": "Do the task."},
    }
    output = codex_routing.route_pre_tool_use(
        spawn,
        workspace="https://example.com",
        token="token",
        available_models=["databricks-gpt-5-5"],
    )
    # A spawn the router skips keeps the native permission flow: the hook voices no
    # decision for it, so no attach path may override what that flow allows.
    assert output is None


def test_the_standing_hook_keeps_a_routed_prompt_state(monkeypatch):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    payload = _route_payload("standing-after-route")
    assert orchestrator.prompt_route_claim(payload, agent=AGENT_CLAUDE)
    delegated = orchestrator.prompt_route_output(
        payload, "databricks-glm-5-3-flash", "delegate", agent=AGENT_CLAUDE
    )
    assert delegated["hookSpecificOutput"]["additionalContext"].startswith(
        orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CLAUDE]
    )
    # The standing context hook firing after the route hook (either registration
    # order across the two registrations) must not wipe the routed turn's pinned
    # pick and delegate marker as if they were the previous turn's leftovers.
    orchestrator.hook_output(payload, agent=AGENT_CLAUDE)
    assert (
        orchestrator.pinned_pick(_owner_spawn(payload, AGENT_CLAUDE), agent=AGENT_CLAUDE).model
        == "databricks-glm-5-3-flash"
    )


def test_discard_route_drops_only_its_own_conversation(monkeypatch):
    _routed_session(monkeypatch, AGENT_CODEX)
    first, second = _route_payload("discard-a"), _route_payload("discard-b")
    assert orchestrator.begin_async_route(first)
    assert orchestrator.begin_async_route(second)
    orchestrator.discard_route(first)
    assert not orchestrator.route_pending(first)
    assert orchestrator.route_pending(second)


def test_a_prompt_hook_during_publication_keeps_the_current_turns_task(monkeypatch):
    import os
    import stat
    import threading
    from concurrent.futures import ThreadPoolExecutor

    _routed_session(monkeypatch, AGENT_CODEX)
    previous = {**_route_payload("codex-concurrent"), "turn_id": "turn-old"}
    current = {**previous, "turn_id": "turn-new", "prompt": "new request"}
    orchestrator.prompt_route_output(previous, "databricks-glm-5-3-flash", "old", agent=AGENT_CODEX)
    assert _turn_brief(previous, "Inspect the parser") is not None
    new_tasks = []
    written, release = threading.Event(), threading.Event()
    real_write = orchestrator._write_private_text

    def hold_after_task_write(path, text):
        real_write(path, text)
        if text == current["prompt"]:
            new_tasks.append(path)
            written.set()
            assert release.wait(5)

    monkeypatch.setattr(orchestrator, "_write_private_text", hold_after_task_write)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            orchestrator.prompt_route_output,
            current,
            "databricks-glm-5-3-flash",
            "new",
            agent=AGENT_CODEX,
        )
        try:
            assert written.wait(5)
            (new_task,) = new_tasks
            # A prompt hook running while the publication holds mid-write must
            # clear only earlier turns' tasks: the publishing turn's task survives
            # the concurrent clear with its content and permissions intact.
            orchestrator.hook_output(current, agent=AGENT_CODEX)
            assert new_task.read_text(encoding="utf-8") == current["prompt"]
            if os.name != "nt":
                assert stat.S_IMODE(new_task.stat().st_mode) == 0o600
        finally:
            release.set()
        assert future.result()["hookSpecificOutput"]["additionalContext"].startswith(
            orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CODEX]
        )
    if os.name != "nt":
        new_task.chmod(0o666)
        orchestrator.prompt_route_output(
            current, "databricks-glm-5-3-flash", "new", agent=AGENT_CODEX
        )
        assert stat.S_IMODE(new_task.stat().st_mode) == 0o600
    spawn = {
        "session_id": current["session_id"],
        "turn_id": current["turn_id"],
        "tool_name": "spawn_agent",
        "tool_input": {"agent_type": "worker", "message": "Inspect the parser"},
    }
    assert orchestrator.with_verbatim_brief(spawn, agent=AGENT_CODEX)["tool_input"]["message"] == (
        f"{current['prompt']}\n\n{orchestrator.VERBATIM_BRIEF_NOTE} Inspect the parser"
    )


def test_codex_owner_spawn_uses_the_pinned_pick_without_routing(monkeypatch):
    from ucode.smart_routing import codex_routing

    _routed_session(monkeypatch, AGENT_CODEX)
    prompt = _route_payload("s1")
    orchestrator.hook_output(prompt, agent=AGENT_CODEX)
    orchestrator.prompt_route_output(prompt, "system.ai.gpt-6-luna", "easy", agent=AGENT_CODEX)

    def no_router(*_args, **_kwargs):
        raise AssertionError("the pinned owner must not route again")

    monkeypatch.setattr(codex_routing, "request_routing_decision", no_router)
    payload = {
        "session_id": "s1",
        "turn_id": prompt["turn_id"],
        "tool_use_id": "t1",
        "tool_name": "spawn_agent",
        "tool_input": {"agent_type": "worker", "message": "Do the task."},
    }
    output = codex_routing.route_pre_tool_use(
        payload, workspace="https://w", token="t", available_models=["system.ai.gpt-6-luna"]
    )
    updated = output["hookSpecificOutput"]["updatedInput"]
    assert updated["model"] == codex_routing.codex_model_id("system.ai.gpt-6-luna")
    assert updated["message"].startswith("fix the parser")
    # The remembered task outlives the spawn now: a retry spawn re-attaches the same
    # brief, and only the next prompt's route discards it.
    assert orchestrator._codex_task_file(prompt).exists()


@pytest.mark.parametrize("audit", [False, True])
def test_codex_reviewer_at_root_rate_is_declined_and_audited(monkeypatch, audit):
    from ucode.smart_routing import codex_routing, routing

    _routed_session(monkeypatch, AGENT_CODEX)
    prompt = _route_payload("review")
    orchestrator.prompt_route_output(prompt, "system.ai.gpt-6-luna", "easy", agent=AGENT_CODEX)
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *_args, **_kwargs: (
            routing.RoutingDecision(model="system.ai.gpt-6-2-sol", rationale="root cost"),
            None,
        ),
    )
    records = []
    monkeypatch.setattr(
        routing, "write_decision_record", lambda *args, **_kwargs: records.append(args)
    )
    session_records = []
    monkeypatch.setattr(
        codex_routing.session_log,
        "append_decision",
        lambda *args, **_kw: session_records.append(args),
    )
    payload = {
        "session_id": "review",
        "turn_id": prompt["turn_id"],
        "tool_name": "spawn_agent",
        "tool_input": {"agent_type": "reviewer", "message": "Review this change"},
    }
    output = codex_routing.route_pre_tool_use(
        payload,
        workspace="https://w",
        token="t",
        available_models=["system.ai.gpt-6-2-sol"],
        audit_decision=audit,
    )
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert (
        output["hookSpecificOutput"]["permissionDecisionReason"]
        == orchestrator.SELECTIVE_DECLINE_REASON
    )
    assert not records
    assert len(session_records) == int(audit)
    if audit:
        logged = next(arg for arg in session_records[0] if isinstance(arg, routing.RoutingDecision))
        assert logged.rationale == "(declined) root cost"


def test_codex_reviewer_with_no_route_keeps_the_original_model(monkeypatch):
    from ucode.smart_routing import codex_routing

    _routed_session(monkeypatch, AGENT_CODEX)
    prompt = _route_payload("review-failed")
    orchestrator.prompt_route_output(prompt, "system.ai.gpt-6-luna", "easy", agent=AGENT_CODEX)
    monkeypatch.setattr(
        codex_routing, "request_routing_decision", lambda *_a, **_kw: (None, "failed")
    )
    payload = {
        "session_id": "review-failed",
        "tool_name": "spawn_agent",
        "tool_input": {"agent_type": "reviewer", "message": "Review this change"},
    }
    output = codex_routing.route_pre_tool_use(
        payload,
        workspace="https://w",
        token="t",
        available_models=["system.ai.gpt-6-2-sol"],
    )
    # A failed router call has no pick to price-check, so the spawn keeps its
    # original model — the fallback Claude's spawn path uses.
    assert output is None


def test_codex_reviewer_with_an_unpriced_pick_is_allowed(monkeypatch):
    from ucode.smart_routing import codex_routing, routing

    _routed_session(monkeypatch, AGENT_CODEX)
    prompt = _route_payload("review-unpriced")
    orchestrator.prompt_route_output(prompt, "system.ai.gpt-6-luna", "easy", agent=AGENT_CODEX)
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *_a, **_kw: (
            routing.RoutingDecision(model="system.ai.gpt-7-max", rationale="unpriced pick"),
            None,
        ),
    )
    payload = {
        "session_id": "review-unpriced",
        "turn_id": prompt["turn_id"],
        "tool_name": "spawn_agent",
        "tool_input": {"agent_type": "reviewer", "message": "Review this change"},
    }
    output = codex_routing.route_pre_tool_use(
        payload,
        workspace="https://w",
        token="t",
        available_models=["system.ai.gpt-7-max"],
    )
    # A missing child price does not establish that the reviewer costs more than the root.
    assert output["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert output["hookSpecificOutput"]["updatedInput"]["model"] == codex_routing.codex_model_id(
        "system.ai.gpt-7-max"
    )


def test_declined_codex_reviewer_does_not_leave_pending_decision(monkeypatch, tmp_path):
    from ucode.smart_routing import codex_routing, routing

    _routed_session(monkeypatch, AGENT_CODEX)
    prompt = _route_payload("review-pending")
    orchestrator.prompt_route_output(prompt, "system.ai.gpt-6-luna", "easy", agent=AGENT_CODEX)
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *_a, **_kw: (routing.RoutingDecision(model="system.ai.gpt-6-2-sol"), None),
    )
    decisions, audit = tmp_path / "decisions.jsonl", tmp_path / "audit.jsonl"
    monkeypatch.setattr(codex_routing, "DECISIONS_PATH", decisions)
    monkeypatch.setattr(codex_routing.session_log, "append_decision", lambda *_a, **_kw: None)
    payload = {
        "session_id": "review-pending",
        "tool_name": "spawn_agent",
        "tool_input": {"agent_type": "reviewer", "message": "Review this change"},
    }
    output = codex_routing.route_pre_tool_use(
        payload,
        workspace="https://w",
        token="t",
        available_models=["system.ai.gpt-6-2-sol"],
        audit_decision=True,
    )
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
    started = routing.record_subagent_start(
        decisions, audit, {"session_id": "review-pending", "model": "another-model"}
    )
    assert "decision_id" not in started


def test_the_interposer_records_the_routed_root_model(monkeypatch):
    from ucode.smart_routing import codex_interposer, routing

    _feature_on(monkeypatch)
    session = codex_interposer._Session(
        target_model=None,
        log=lambda _message: None,
        route_decision=lambda _prompt: (routing.RoutingDecision(model="system.ai.glm-5.3"), None),
    )
    session.on_tui_frame(
        json.dumps(
            {
                "method": "turn/start",
                "params": {
                    "threadId": "s-root",
                    "model": "databricks-claude-opus-5-5",
                    "input": "Fix the failing test.",
                },
            }
        )
    )
    assert (
        orchestrator._session_root_model({"session_id": "s-root"}, AGENT_CODEX)
        == "system.ai.glm-5.3"
    )


@pytest.mark.parametrize("prompt", ["Fix the failing test.", ""])
def test_resumed_codex_fallback_does_not_reuse_the_previous_routed_root(monkeypatch, prompt):
    from ucode.smart_routing import codex_interposer

    _feature_on(monkeypatch)
    payload = {"session_id": "resumed-root"}
    launch_root = "system.ai.gpt-6-2-sol"
    monkeypatch.setenv(SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, launch_root)
    assert orchestrator.record_session_root_model(payload, "system.ai.glm-5.3", agent=AGENT_CODEX)
    assert orchestrator._session_root_model(payload, AGENT_CODEX) == "system.ai.glm-5.3"
    session = codex_interposer._Session(
        target_model=None,
        log=lambda _message: None,
        route_decision=lambda _prompt: (None, "selection failed"),
    )
    session.on_tui_frame(
        json.dumps(
            {
                "method": "turn/start",
                "params": {
                    "threadId": payload["session_id"],
                    "model": launch_root,
                    "input": prompt,
                },
            }
        )
    )
    assert orchestrator._session_root_model(payload, AGENT_CODEX) == launch_root


def test_codex_prompt_model_drives_root_price_for_its_conversation(monkeypatch):
    _routed_session(monkeypatch, AGENT_CODEX)
    first = {**_route_payload("a"), "model": "system.ai.gpt-6-luna"}
    second = {**_route_payload("b"), "model": "system.ai.gpt-6-2-astra"}
    output = orchestrator.prompt_route_output(
        first, "system.ai.gpt-6-luna", "same model", agent=AGENT_CODEX
    )
    assert output["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    orchestrator.hook_output(second, agent=AGENT_CODEX)
    first_root, first_prices = orchestrator._orchestrator_context(first, AGENT_CODEX)
    second_root, second_prices = orchestrator._orchestrator_context(second, AGENT_CODEX)
    assert first_root == "system.ai.gpt-6-luna"
    assert second_root == "system.ai.gpt-6-2-astra"
    assert str(first_prices["gpt-6-luna"].input) == "0.100000"
    assert str(second_prices["gpt-6-2-astra"].input) == "8.000000"
    child = {**first, "agent_id": "child", "model": "system.ai.glm-5-3"}
    orchestrator.hook_output(child, agent=AGENT_CODEX)
    assert orchestrator._orchestrator_context(first, AGENT_CODEX)[0] == first["model"]


def test_interposer_model_switch_updates_only_its_conversation_root(monkeypatch):
    from ucode.smart_routing import codex_interposer

    _routed_session(monkeypatch, AGENT_CODEX)
    session = codex_interposer._Session(target_model=None, log=lambda _message: None)
    for thread, model in (("a", "system.ai.gpt-6-luna"), ("b", "system.ai.glm-5-3")):
        session.on_engine_frame(
            json.dumps(
                {
                    "method": "thread/settings/updated",
                    "params": {"threadId": thread, "threadSettings": {"model": model}},
                }
            )
        )
    assert (
        orchestrator._session_root_model({"session_id": "a"}, AGENT_CODEX) == "system.ai.gpt-6-luna"
    )
    assert orchestrator._session_root_model({"session_id": "b"}, AGENT_CODEX) == "system.ai.glm-5-3"


@pytest.mark.parametrize("synthetic", [session_env.AUTO_MODEL, "ug-auto-1a2b3c4d5e6f-gpt-6-luna"])
def test_interposer_auto_model_never_becomes_the_recorded_root(monkeypatch, synthetic):
    from ucode.smart_routing import codex_interposer

    _routed_session(monkeypatch, AGENT_CODEX)
    session = codex_interposer._Session(target_model=None, log=lambda _message: None)
    session.on_engine_frame(
        json.dumps(
            {
                "method": "thread/settings/updated",
                "params": {
                    "threadId": "a",
                    "threadSettings": {"model": "system.ai.gpt-6-luna"},
                },
            }
        )
    )
    # The Auto picker rewrites settings frames to its synthetic id for the TUI
    # chip before the interposer sees them, so that id must not displace the root.
    session.on_engine_frame(
        json.dumps(
            {
                "method": "thread/settings/updated",
                "params": {"threadId": "a", "threadSettings": {"model": synthetic}},
            }
        )
    )
    assert (
        orchestrator._session_root_model({"session_id": "a"}, AGENT_CODEX) == "system.ai.gpt-6-luna"
    )


def test_async_routes_and_native_markers_are_isolated_by_conversation(monkeypatch):
    _routed_session(monkeypatch, AGENT_CODEX)
    first = _route_payload("conversation-a")
    second = _route_payload("conversation-b")
    nonce_a = orchestrator.begin_async_route(first)
    nonce_b = orchestrator.begin_async_route(second)

    orchestrator.finish_async_route(
        first, "databricks-glm-5-3-flash", "first", agent=AGENT_CODEX, nonce=nonce_a
    )
    orchestrator.finish_async_route(
        second, "system.ai.claude-haiku-5-5", "second", agent=AGENT_CODEX, nonce=nonce_b
    )
    assert (
        orchestrator.pinned_pick(_owner_spawn(first, AGENT_CODEX), agent=AGENT_CODEX).model
        == "databricks-glm-5-3-flash"
    )
    assert (
        orchestrator.pinned_pick(_owner_spawn(second, AGENT_CODEX), agent=AGENT_CODEX).model
        == "system.ai.claude-haiku-5-5"
    )
    assert orchestrator.deliver_route({"session_id": "unknown"}, agent=AGENT_CODEX) is None
    assert orchestrator.deliver_route(first, agent=AGENT_CODEX) is not None
    assert orchestrator.deliver_route(first, agent=AGENT_CODEX) is None
    assert orchestrator.route_pending(second)
    assert orchestrator.deliver_route(second, agent=AGENT_CODEX) is not None
    assert not orchestrator.route_pending(second)

    orchestrator._write_turn_path(first, agent=AGENT_CODEX, native=True)
    orchestrator._write_turn_path(second, agent=AGENT_CODEX, native=False)
    assert orchestrator.native_turn(first, agent=AGENT_CODEX)
    assert not orchestrator.native_turn(second, agent=AGENT_CODEX)
    compact_a = {**first, "hook_event_name": "SessionStart", "source": "compact"}
    compact_b = {**second, "hook_event_name": "SessionStart", "source": "compact"}
    assert (
        orchestrator.NATIVE_TURN_INSTRUCTION
        in orchestrator.hook_output(compact_a, agent=AGENT_CODEX)["hookSpecificOutput"][
            "additionalContext"
        ]
    )
    assert (
        orchestrator.NATIVE_TURN_INSTRUCTION
        not in orchestrator.hook_output(compact_b, agent=AGENT_CODEX)["hookSpecificOutput"][
            "additionalContext"
        ]
    )


def test_a_lost_route_does_not_consume_another_conversation(monkeypatch):
    _routed_session(monkeypatch, AGENT_CODEX)
    monkeypatch.setattr(orchestrator, "ROUTE_WAIT_SECONDS", 0.0)
    first = _route_payload("lost-a")
    second = _route_payload("pending-b")
    orchestrator.begin_async_route(first)
    nonce_b = orchestrator.begin_async_route(second)

    # The lost conversation's waiter declares the loss and carries its instruction.
    settled = orchestrator.settle_route(first)
    assert settled["lost"] is True
    assert (
        settled["instruction"]["hookSpecificOutput"]["additionalContext"]
        == orchestrator.NATIVE_TURN_INSTRUCTION
    )
    assert orchestrator.route_lost(first)
    assert orchestrator.native_turn(first, agent=AGENT_CODEX)
    compact = {**first, "hook_event_name": "SessionStart", "source": "compact"}
    assert (
        orchestrator.NATIVE_TURN_INSTRUCTION
        in orchestrator.hook_output(compact, agent=AGENT_CODEX)["hookSpecificOutput"][
            "additionalContext"
        ]
    )
    assert not orchestrator.discard_route_after_wait(first)
    assert orchestrator.route_pending(second)
    assert not orchestrator.native_turn(second, agent=AGENT_CODEX)
    assert not orchestrator.route_lost(second)
    orchestrator.finish_async_route(
        second, "databricks-glm-5-3-flash", "second", agent=AGENT_CODEX, nonce=nonce_b
    )
    assert orchestrator.deliver_route(second, agent=AGENT_CODEX) is not None
    orchestrator.begin_async_route(first)
    assert not orchestrator.route_lost(first)


def test_a_lost_route_cannot_be_revived_when_pending_removal_fails(monkeypatch):
    _routed_session(monkeypatch, AGENT_CODEX)
    monkeypatch.setattr(orchestrator, "ROUTE_WAIT_SECONDS", 0.0)
    payload = _route_payload("failed-removal")
    nonce = orchestrator.begin_async_route(payload)
    unlink = Path.unlink

    def fail_pending_removal(self, missing_ok=False):
        # The pending marker's removal fails at the filesystem level: the shared file
        # survives, so the dropped nonce could be revived if nothing fenced it.
        if self.name == orchestrator.ROUTE_PENDING_FILE:
            raise PermissionError("read-only pending marker")
        return unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_pending_removal)
    assert orchestrator.settle_route(payload) is None
    assert orchestrator.route_lost(payload)
    assert not orchestrator.discard_route_after_wait(payload)
    orchestrator.finish_async_route(
        payload, "databricks-glm-5-3-flash", "late", agent=AGENT_CODEX, nonce=nonce
    )
    assert orchestrator.pinned_pick(_owner_spawn(payload, AGENT_CODEX), agent=AGENT_CODEX) is None


def test_pending_read_error_preserves_other_conversations(monkeypatch):
    _routed_session(monkeypatch, AGENT_CODEX)
    first, second = _route_payload("first"), _route_payload("second")
    assert orchestrator.begin_async_route(first)
    pending = session_env.session_env_path().parent / orchestrator.ROUTE_PENDING_FILE
    original = pending.read_bytes()
    read_text = Path.read_text

    def fail_pending_read(self, *args, **kwargs):
        if self == pending:
            raise PermissionError("transient read failure")
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_pending_read)
    assert orchestrator.begin_async_route(second) is None
    assert orchestrator.route_pending(first)
    assert orchestrator.await_route(first, timeout=0) is None
    assert pending.read_bytes() == original
    monkeypatch.setattr(Path, "read_text", read_text)
    assert orchestrator.route_pending(first)


@pytest.mark.parametrize("wait", ["settle", "discard"])
def test_route_wait_returns_immediately_when_lock_fails(monkeypatch, wait):
    from contextlib import contextmanager

    _routed_session(monkeypatch, AGENT_CODEX)
    payload = _route_payload("lock-failure")
    assert orchestrator.begin_async_route(payload)

    @contextmanager
    def fail_lock(_path):
        raise PermissionError("read-only controls")
        yield

    monkeypatch.setattr(orchestrator, "_route_lock", fail_lock)
    monkeypatch.setattr(
        orchestrator.time, "sleep", lambda _seconds: pytest.fail("waited on failed lock")
    )
    if wait == "settle":
        assert orchestrator.settle_route(payload) is None
    else:
        assert not orchestrator.discard_route_after_wait(payload)


def test_a_corrupt_pending_marker_does_not_block_the_next_route(monkeypatch):
    _routed_session(monkeypatch, AGENT_CODEX)
    pending = session_env.session_env_path().parent / orchestrator.ROUTE_PENDING_FILE
    pending.write_text("{broken", encoding="utf-8")
    payload = _route_payload("after-corruption")

    # An unreadable shared marker is set aside, never blocking a new conversation's
    # route: the next begin publishes its own pending decision regardless.
    assert orchestrator.begin_async_route(payload) is not None
    assert orchestrator.route_pending(payload)


@pytest.mark.parametrize("wait", ["settle", "discard"])
def test_a_waiter_never_consumes_a_newer_turns_marker(monkeypatch, wait):
    _routed_session(monkeypatch, AGENT_CODEX)
    payload = _route_payload("same-conversation")
    orchestrator.begin_async_route(payload)

    def next_turn(_delay):
        nonce = orchestrator.begin_async_route(payload)
        orchestrator.finish_async_route(
            payload, "databricks-glm-5-3-flash", "new", agent=AGENT_CODEX, nonce=nonce
        )

    monkeypatch.setattr(orchestrator.time, "sleep", next_turn)
    if wait == "settle":
        assert orchestrator.settle_route(payload) is None
    else:
        assert not orchestrator.discard_route_after_wait(payload)
    assert orchestrator.await_route(payload, timeout=0)["done"] is True


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_a_cheap_pick_pins_the_owner_and_instructs_the_root_to_delegate(monkeypatch, agent):
    _routed_session(monkeypatch, agent)
    output = orchestrator.prompt_route_output(
        _route_payload(), "databricks-glm-5-3-flash", "r", agent=agent
    )

    context = output["hookSpecificOutput"]["additionalContext"]
    assert context.startswith("Smart Router: delegate this whole task now")
    assert "attaches the task verbatim" in context
    pick = orchestrator.pinned_pick(_owner_spawn(_route_payload(), agent), agent=agent)
    assert pick is not None and pick.model == "databricks-glm-5-3-flash"
    assert orchestrator._delegating_turn(_route_payload(), agent)
    assert not orchestrator.native_turn(_route_payload(), agent=agent)


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_an_expensive_or_unpriced_pick_runs_the_turn_native(monkeypatch, agent):
    _routed_session(monkeypatch, agent)
    root = "databricks-claude-opus-5-5" if agent == AGENT_CLAUDE else "system.ai.gpt-6-2-sol"
    output = orchestrator.prompt_route_output(_route_payload("native-s1"), root, "r", agent=agent)
    assert output["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert orchestrator.native_turn(_route_payload("native-s1"), agent=agent)
    assert (
        orchestrator.pinned_pick(_owner_spawn(_route_payload("native-s1"), agent), agent=agent)
        is None
    )
    assert not orchestrator._delegating_turn(_route_payload("native-s1"), agent)

    # A failed price lookup is a native verdict too: no pick is ever compared against nothing.
    monkeypatch.delenv(SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR)
    output = orchestrator.prompt_route_output(
        _route_payload("native-s2"), "databricks-glm-5-3-flash", "r", agent=agent
    )
    assert output["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert orchestrator.native_turn(_route_payload("native-s2"), agent=agent)


def test_a_sessionless_prompt_cannot_pin_and_runs_native(monkeypatch):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    output = orchestrator.prompt_route_output(
        {"hook_event_name": "UserPromptSubmit", "prompt": "fix the parser"},
        "databricks-glm-5-3-flash",
        "r",
        agent=AGENT_CLAUDE,
    )
    # With no session identity there is no pick to pin, so the turn is native, not a
    # standing-delegation turn with no pin.
    assert output["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert orchestrator.native_turn(
        {"hook_event_name": "UserPromptSubmit", "prompt": "fix the parser"}, agent=AGENT_CLAUDE
    )
    assert orchestrator.native_turn({}, agent=AGENT_CLAUDE)


def test_a_native_turn_verdict_stays_scoped_to_its_conversation(monkeypatch):
    # One launch directory serves several Codex conversations, so the marker is keyed
    # by session like every other turn file: a native verdict from one conversation
    # never reads as another's.
    _routed_session(monkeypatch, AGENT_CODEX)
    own, other = _route_payload("scoped-s1"), _route_payload("scoped-s2")
    output = orchestrator.prompt_route_output(own, "system.ai.gpt-6-2-sol", "r", agent=AGENT_CODEX)
    assert output["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert orchestrator.native_turn(own, agent=AGENT_CODEX) is True
    assert orchestrator.native_turn(other, agent=AGENT_CODEX) is False


def test_the_claude_native_turn_marker_keeps_its_mod_visible_name(monkeypatch):
    # The native mod reads the marker by its fixed name beside the session controls,
    # so Claude's marker stays unkeyed while Codex's is scoped to its conversation.
    _routed_session(monkeypatch, AGENT_CLAUDE)
    payload = _route_payload("claude-marker-s1")
    orchestrator.prompt_route_output(payload, "databricks-claude-opus-5-5", "r", agent=AGENT_CLAUDE)
    marker = orchestrator.session_env_path().parent / orchestrator.TURN_NATIVE_MARKER
    assert marker.read_text(encoding="utf-8").strip() == "1"
    assert orchestrator.native_turn(payload, agent=AGENT_CLAUDE) is True
    orchestrator.hook_output(
        {**payload, "hook_event_name": "SessionStart", "source": "resume"}, agent=AGENT_CLAUDE
    )
    assert not marker.exists()


def test_new_prompt_claim_clears_the_previous_native_turn_marker(monkeypatch):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    first = _route_payload("claude-new-turn")
    assert orchestrator.prompt_route_claim(first, agent=AGENT_CLAUDE)
    orchestrator.prompt_route_output(first, "databricks-claude-opus-5-5", "r", agent=AGENT_CLAUDE)
    assert orchestrator.native_turn(first, agent=AGENT_CLAUDE)
    assert not orchestrator.prompt_route_claim(first, agent=AGENT_CLAUDE)
    assert orchestrator.native_turn(first, agent=AGENT_CLAUDE)

    second = {**first, "turn_id": "turn-2", "prompt": "next request"}
    assert orchestrator.prompt_route_claim(second, agent=AGENT_CLAUDE)
    assert not orchestrator.native_turn(second, agent=AGENT_CLAUDE)


def test_a_session_disabled_orchestrator_routes_no_prompt(monkeypatch):
    _feature_on(monkeypatch)
    orchestrator._write_turn_path(_route_payload("off-s1"), agent=AGENT_CLAUDE, native=True)
    session_env.set_session_environment({"ENABLE_SMART_ROUTER_ORCHESTRATOR": "0"})
    output = orchestrator.prompt_route_output(
        _route_payload("off-s1"), "databricks-glm-5-3-flash", "r", agent=AGENT_CLAUDE
    )
    assert output is None
    # A user-disabled session clears the stale turn state and pins nothing.
    assert not orchestrator.native_turn(_route_payload("off-s1"), agent=AGENT_CLAUDE)
    assert (
        orchestrator.pinned_pick(
            _owner_spawn(_route_payload("off-s1"), AGENT_CLAUDE), agent=AGENT_CLAUDE
        )
        is None
    )


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize("failure", ["pick", "marker"])
def test_a_failed_delegate_publication_marks_the_turn_native(monkeypatch, agent, failure):
    _routed_session(monkeypatch, agent)
    payload = _route_payload("fail-s1")
    # The failing publication is obstructed at the filesystem: the pick's (or the
    # delegate marker's) destination path is a directory, so the write itself fails
    # without patching any writer or matching any file content.
    if failure == "pick":
        orchestrator._session_file(payload, "pick").mkdir()
    else:
        orchestrator._delegation_marker(payload).mkdir()

    output = orchestrator.prompt_route_output(payload, "databricks-glm-5-3-flash", "r", agent=agent)

    # The pick is the delegate turn's keystone: without it the turn is native, not
    # half-routed, and the instruction supersedes the standing delegation guidance.
    assert output["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert orchestrator.native_turn(payload, agent=agent)
    assert not orchestrator._delegating_turn(payload, agent)
    # The failed publication leaves no attachable task behind: the turn's spawns
    # compose unchanged.
    spawn = _owner_spawn(payload, agent)
    assert orchestrator.with_verbatim_brief(spawn, agent=agent) is spawn


@pytest.mark.parametrize(
    ("signal", "active", "named"),
    [("spawned", True, False), ("named", False, True)],
)
@pytest.mark.parametrize(
    "model",
    ["databricks-glm-5-3-flash", "databricks-claude-opus-5-5"],
)
def test_a_caller_owned_session_prompts_step_aside_from_the_route(
    monkeypatch, signal, active, named, model
):
    # The caller's own agents own this session's spawns, so neither a delegate verdict
    # nor a native one may override the caller's delegation protocol; the prompt route
    # steps aside exactly like the standing context does. Both ownership signals and
    # both verdicts must step aside.
    _routed_session(monkeypatch, AGENT_CLAUDE)
    payload = _route_payload(f"caller-{signal}")
    # The transcript scan has its own suite; the interaction pins the route's gate with
    # each ownership signal forced on.
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda payload: active)
    monkeypatch.setattr(orchestrator, "_prompt_targets_caller_agent", lambda payload: named)

    output = orchestrator.prompt_route_output(payload, model, "r", agent=AGENT_CLAUDE)

    assert output is None
    assert not orchestrator._delegating_turn(payload, AGENT_CLAUDE)
    assert orchestrator.pinned_pick(_owner_spawn(payload, AGENT_CLAUDE), agent=AGENT_CLAUDE) is None
    # The turn is marked native (no delegate instruction, no pin) so the tool gate's
    # guard never pays a process start for a turn without a pinned owner.
    assert orchestrator.native_turn(payload, agent=AGENT_CLAUDE)


def test_a_failed_task_write_runs_the_turn_native(monkeypatch):
    # The delegate instruction promises an attach of this turn's remembered task; a
    # task write that reports failure leaves nothing to attach, so the turn runs
    # native with no leftover delegate state.
    _routed_session(monkeypatch, AGENT_CLAUDE)
    payload = _route_payload("taskfail-s1")
    monkeypatch.setattr(orchestrator, "_remember_user_task", lambda *args, **kwargs: False)

    output = orchestrator.prompt_route_output(
        payload, "databricks-glm-5-3-flash", "r", agent=AGENT_CLAUDE
    )

    assert output["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert orchestrator.native_turn(payload, agent=AGENT_CLAUDE)
    assert not orchestrator._delegating_turn(payload, AGENT_CLAUDE)
    assert orchestrator.pinned_pick(_owner_spawn(payload, AGENT_CLAUDE), agent=AGENT_CLAUDE) is None


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_an_unloadable_workflow_after_a_delegate_turn_instructs_the_native_turn(
    monkeypatch, tmp_path, agent
):
    # The turn after a delegated one still carries the standing delegation guidance, so
    # a workflow the route cannot load must supersede it with the native instruction,
    # not return nothing and leave the root delegating without a pin or attach.
    _routed_session(monkeypatch, agent)
    session = f"unloadable-{agent}"
    output = orchestrator.prompt_route_output(
        _route_payload(session), "databricks-glm-5-3-flash", "r", agent=agent
    )
    assert output is not None
    assert output["hookSpecificOutput"]["additionalContext"] != (
        orchestrator.NATIVE_TURN_INSTRUCTION
    )

    empty = tmp_path / "skills" / "smart-router-orchestrator"
    empty.mkdir(parents=True)
    monkeypatch.setattr(orchestrator, "skill_directory", lambda: empty)
    payload = _route_payload(session)

    output = orchestrator.prompt_route_output(payload, "databricks-glm-5-3-flash", "r", agent=agent)

    assert output["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert orchestrator.native_turn(payload, agent=agent)
    assert orchestrator.pinned_pick(_owner_spawn(payload, agent), agent=agent) is None


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize(
    "opt_out",
    [
        {"CLAUDE_CODE_AUTO_MODE_SERVER": "1"},
        {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"},
        {"DISABLE_TELEMETRY": "1"},
        {"DO_NOT_TRACK": " yes "},
    ],
)
def test_the_delegate_instruction_promises_only_an_attachable_brief(monkeypatch, agent, opt_out):
    _routed_session(monkeypatch, agent)
    for name, value in opt_out.items():
        monkeypatch.setenv(name, value)
    output = orchestrator.prompt_route_output(
        _route_payload("brief-s1"), "databricks-glm-5-3-flash", "r", agent=agent
    )

    context = output["hookSpecificOutput"]["additionalContext"]
    if agent == AGENT_CLAUDE:
        assert "attaches the task verbatim" not in context
        assert "preserved in your own prompt" in context
    else:
        # The review and telemetry flags gate only the Claude mod's brief rewrite; a
        # Codex spawn composes its brief unconditionally.
        assert "attaches the task verbatim" in context


@pytest.mark.parametrize(
    ("flag", "value", "available"),
    [
        ("CLAUDE_CODE_AUTO_MODE_SERVER", "1", False),
        ("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "0", False),
        ("DISABLE_TELEMETRY", "", True),
        ("DO_NOT_TRACK", "0", True),
        ("DO_NOT_TRACK", " yes ", False),
    ],
)
def test_the_brief_attachment_gate_parses_opt_outs_like_the_mod(
    monkeypatch, flag, value, available
):
    # The mod's canReviewRewrittenSpawn (routing-state.ts) counts any nonempty value
    # for the traffic flags and only 1/true/yes/on for DO_NOT_TRACK; this pins the same
    # parsing so the two cannot drift.
    for name in orchestrator.BRIEF_ATTACHMENT_FLAGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(flag, value)
    assert orchestrator.brief_attachment_available(agent=AGENT_CLAUDE) is available
    assert orchestrator.brief_attachment_available(agent=AGENT_CODEX) is True


def test_the_brief_attachment_gate_reads_exactly_the_flags_the_mod_gates():
    # The mod's spawn-rewrite gate reads these environment flags and the hook's mirror
    # reads the same set and no others, so a flag added or dropped on either side trips
    # here instead of drifting silently.
    root = Path(__file__).parents[1] / "src" / "ucode" / "agents" / "claude_mods"
    source = "\n".join(path.read_text(encoding="utf-8") for path in sorted(root.glob("*.ts")))
    blocks = re.findall(r"canReviewRewrittenSpawn\(\{(.*?)\}\)", source, re.DOTALL)
    assert blocks, "the mod sources no longer gate a spawn through canReviewRewrittenSpawn"
    for block in blocks:
        mod_flags = set(re.findall(r"\$\.env\.get\('(\w+)'", block))
        assert mod_flags == set(orchestrator.BRIEF_ATTACHMENT_FLAGS)


def test_a_claude_delegate_turn_fits_the_additional_context_limit(monkeypatch, tmp_path):
    # The standing context alone already fills the cap, so the delegate turn carries the
    # compact workflow; the instruction plus the delivery note must never push past it.
    _routed_session(monkeypatch, AGENT_CLAUDE)
    marker = (
        orchestrator.session_env_path().parent / orchestrator.claude_answer_delivery.CAPABILITY_FILE
    )
    marker.touch()
    deep = tmp_path / ("d" * 120) / "skills" / "smart-router-orchestrator"
    shipped = Path(__file__).parents[1] / "skills" / skills.SMART_ROUTER_ORCHESTRATOR_SKILL
    deep.mkdir(parents=True)
    (deep / "SKILL.claude.md").write_text(
        (shipped / "SKILL.claude.md").read_text(encoding="utf-8"), encoding="utf-8"
    )
    monkeypatch.setattr(orchestrator, "skill_directory", lambda: deep)

    output = orchestrator.prompt_route_output(
        _route_payload("cap-s1"), "databricks-glm-5-3-flash", "r", agent=AGENT_CLAUDE
    )

    context = output["hookSpecificOutput"]["additionalContext"]
    assert orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CLAUDE] in context
    assert len(context) <= orchestrator.CLAUDE_ADDITIONAL_CONTEXT_LIMIT


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_compaction_inside_a_native_turn_redelivers_the_turn_instruction(monkeypatch, agent):
    _feature_on(monkeypatch)
    compact = {"hook_event_name": "SessionStart", "source": "compact", "session_id": "compact-s1"}
    orchestrator._write_turn_path(compact, agent=agent, native=True)

    output = orchestrator.hook_output(compact, agent=agent)

    context = output["hookSpecificOutput"]["additionalContext"]
    assert orchestrator.NATIVE_TURN_INSTRUCTION in context
    if agent == AGENT_CLAUDE:
        # The replacement stays inside the cap Claude enforces on hook context.
        assert orchestrator.COMPACT_WORKFLOW in context
        assert len(context) <= orchestrator.CLAUDE_ADDITIONAL_CONTEXT_LIMIT
    else:
        # Codex keeps the standing context; the instruction only supersedes delegation.
        assert _delivered_skill() in context


def test_compaction_inside_a_native_turn_keeps_the_caller_agents_workflow(monkeypatch):
    # The caller's own agents own this session, so their step-aside context survives a
    # compaction inside a native turn; the compact delegation workflow would re-teach
    # delegation over the caller's protocol. caller_agents_active's transcript scan has
    # its own suite, so the interaction pins only this branch with the signal forced on.
    _feature_on(monkeypatch)
    compact = {"hook_event_name": "SessionStart", "source": "compact", "session_id": "compact-s2"}
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda payload: True)
    orchestrator._write_turn_path(compact, agent=AGENT_CLAUDE, native=True)

    output = orchestrator.hook_output(compact, agent=AGENT_CLAUDE)

    context = output["hookSpecificOutput"]["additionalContext"]
    assert orchestrator.CALLER_AGENTS_CONTEXT in context
    assert orchestrator.NATIVE_TURN_INSTRUCTION not in context
    assert orchestrator.COMPACT_WORKFLOW not in context


def _notice_prompt(tool_use_id: str) -> str:
    return (
        " <task-notification>\n"
        f"<task-id>t1</task-id>\n"
        f"<tool-use-id>{tool_use_id}</tool-use-id>\n"
        "result\n"
        "</task-notification>\n "
    )


def test_a_spawn_completion_notice_is_recognised_and_keeps_the_turn(monkeypatch):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "notice-s1",
        "prompt": _notice_prompt("toolu_1"),
    }
    for tool_use_id in ("toolu_0", "toolu_1"):
        orchestrator.note_spawn({**payload, "tool_use_id": tool_use_id}, agent=AGENT_CLAUDE)

    assert orchestrator.synthetic_prompt(payload) is True
    # A notice for a spawn this session never routed, or plain user text, is a new prompt.
    unknown = {**payload, "prompt": _notice_prompt("toolu_9")}
    assert orchestrator.synthetic_prompt(unknown) is False
    assert orchestrator.synthetic_prompt({**payload, "prompt": "fix the parser"}) is False
    # The recognised notice makes no new route and keeps the current turn's pick.
    orchestrator.prompt_route_output(
        {"hook_event_name": "UserPromptSubmit", "session_id": "notice-s1", "prompt": "fix it"},
        "databricks-glm-5-3-flash",
        "r",
        agent=AGENT_CLAUDE,
    )
    assert (
        orchestrator.pinned_pick(_owner_spawn(payload, AGENT_CLAUDE), agent=AGENT_CLAUDE)
        is not None
    )
    output = orchestrator.prompt_route_output(
        payload, "databricks-glm-5-3-flash", "r", agent=AGENT_CLAUDE
    )
    assert output is None
    assert (
        orchestrator.pinned_pick(_owner_spawn(payload, AGENT_CLAUDE), agent=AGENT_CLAUDE)
        is not None
    )


def test_duplicate_prompt_hooks_claim_once_and_a_held_replay_reclaims(monkeypatch):
    _feature_on(monkeypatch)
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "claim-s1",
        "prompt": "fix the parser",
        "turn_id": "turn-1",
    }
    assert orchestrator.prompt_route_claim(payload, agent=AGENT_CLAUDE) is True
    assert orchestrator.prompt_route_claim(payload, agent=AGENT_CLAUDE) is False
    orchestrator.allow_prompt_route_replay(payload)
    assert orchestrator.prompt_route_claim(payload, agent=AGENT_CLAUDE) is True
    assert orchestrator.prompt_route_claim(payload, agent=AGENT_CLAUDE) is False
    # Without event identity there is nothing to deduplicate on.
    loose = {"hook_event_name": "UserPromptSubmit", "session_id": "claim-s1"}
    assert orchestrator.prompt_route_claim(loose, agent=AGENT_CLAUDE) is True
    assert orchestrator.prompt_route_claim(loose, agent=AGENT_CLAUDE) is True


def test_reset_turn_clears_stale_claims_and_held_prompt_state(monkeypatch):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    previous = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "reset-s1",
        "prompt": "first request",
        "turn_id": "turn-1",
    }
    current = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "reset-s1",
        "prompt": "second request",
        "turn_id": "turn-2",
    }
    # The earlier prompt is held and then runs as a real delegate turn: that
    # publication is the state the next prompt's reset must clear.
    assert orchestrator.prompt_route_claim(previous, agent=AGENT_CLAUDE) is True
    orchestrator.record_held_prompt_pick(previous, "databricks-glm-5-3-flash")
    orchestrator.allow_prompt_route_replay(previous)
    assert orchestrator.prompt_route_output(
        previous, "databricks-glm-5-3-flash", "held", agent=AGENT_CLAUDE
    )["hookSpecificOutput"]["additionalContext"].startswith(
        orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CLAUDE]
    )
    # The next prompt is held while the earlier turn is still live.
    assert orchestrator.prompt_route_claim(current, agent=AGENT_CLAUDE) is True
    orchestrator.record_held_prompt_pick(current, "databricks-glm-5-3-flash")
    orchestrator.allow_prompt_route_replay(current)

    orchestrator.reset_turn(current)

    # The previous prompt's delegate publication and held state are gone: its recorded
    # pick is unreadable, its pinned owner is unpinned, and a fresh hook for it claims
    # again instead of being deduplicated.
    assert orchestrator.held_prompt_pick(previous) is None
    assert orchestrator.prompt_route_claim(previous, agent=AGENT_CLAUDE) is True
    assert (
        orchestrator.pinned_pick(_owner_spawn(previous, AGENT_CLAUDE), agent=AGENT_CLAUDE) is None
    )
    # The current prompt's claim and held state survive its own reset: a duplicate hook
    # is still deduplicated after one held replay reclaims, and the replay reuses the
    # recorded pick instead of paying for a second router call.
    assert orchestrator.held_prompt_pick(current) == "databricks-glm-5-3-flash"
    assert orchestrator.prompt_route_claim(current, agent=AGENT_CLAUDE) is True
    assert orchestrator.prompt_route_claim(current, agent=AGENT_CLAUDE) is False


CODEX_ROOT_PROMPT_PAYLOAD = {
    "cwd": "/w",
    "hook_event_name": "UserPromptSubmit",
    "model": "system.ai.gpt-6-2-sol",
    "permission_mode": "bypassPermissions",
    "session_id": "s1",
    "transcript_path": "/h/sessions/rollout-s1.jsonl",
    "turn_id": "turn-root",
}


CODEX_CHILD_PROMPT_PAYLOAD = {
    **CODEX_ROOT_PROMPT_PAYLOAD,
    "agent_id": "child-1",
    "agent_type": "default",
    "transcript_path": "/h/sessions/rollout-child-1.jsonl",
    "turn_id": "turn-child",
}


CLAUDE_ROOT_PROMPT_PAYLOAD = {
    "session_id": "s1",
    "transcript_path": "/tmp/transcript.jsonl",
    "cwd": "/tmp",
    "prompt_id": "prompt-1",
    "permission_mode": "default",
    "hook_event_name": "UserPromptSubmit",
    "prompt": "Fix the failing test.",
}


def _delegate_context(agent: str) -> str:
    """The delegate instruction a routed turn delivers; Codex adds the one-owner note."""
    return orchestrator.PROMPT_DELEGATE_CONTEXT[agent] + (
        orchestrator.CODEX_ONE_OWNER_NOTE if agent == AGENT_CODEX else ""
    )


def _assert_delegate_context(context: str, agent: str) -> None:
    """The instruction leads and the workflow with its owner contract follows it."""
    assert context.startswith(_delegate_context(agent))
    if agent == AGENT_CLAUDE:
        assert orchestrator.COMPACT_WORKFLOW in context
        assert "Full workflow file:" in context
    else:
        assert _delivered_skill() in context
        assert orchestrator.THIN_ROOT_GUIDANCE in context
        assert FORWARDING_INSTRUCTION in context


def _async_session(monkeypatch) -> None:
    """A Codex session with the async prompt-time route enabled."""
    _feature_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CODEX)
    monkeypatch.setattr(orchestrator, "async_route_enabled", lambda agent: agent == AGENT_CODEX)


@pytest.mark.parametrize("succeeds", [True, False])
def test_codex_first_prompt_hook_reuses_interposer_decision(monkeypatch, capsys, succeeds):
    from ucode import cli
    from ucode.smart_routing import codex_interposer, routing

    _routed_session(monkeypatch, AGENT_CODEX)
    calls = []
    session = codex_interposer._Session(
        target_model=None,
        log=lambda _message: None,
        route_decision=lambda prompt: (
            calls.append(prompt)
            or (routing.RoutingDecision(model="system.ai.gpt-6-luna") if succeeds else None),
            None,
        ),
    )
    session.on_tui_frame(
        json.dumps(
            {
                "method": "turn/start",
                "params": {
                    "threadId": "first-owner",
                    "model": "system.ai.gpt-6-2-sol",
                    "input": "Fix it",
                },
            }
        )
    )
    monkeypatch.setattr(orchestrator, "async_route_enabled", lambda _agent: False)
    monkeypatch.setattr(
        cli, "_prompt_route_decision", lambda *_a: pytest.fail("the first prompt was routed twice")
    )
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "first-owner",
        "turn_id": "turn-1",
        "prompt": "Fix it",
        "model": "gpt-6-luna",
    }
    cli._orchestrator_prompt_route(
        payload,
        agent=AGENT_CODEX,
        host="https://w",
        profile=None,
        use_pat=False,
        models=["system.ai.gpt-6-luna"],
        provider=None,
    )
    assert calls == ["Fix it"]
    output = json.loads(capsys.readouterr().out)
    assert output["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_subagent_only_overrides_full_routing_for_prompt_hook(monkeypatch, agent):
    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V1)
    assert not orchestrator.prompt_route_active(agent)


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_registered_prompt_hooks_do_not_overwrite_native_turn(monkeypatch, agent):
    _enable_orchestration(monkeypatch, version=config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    _priced_root(monkeypatch, agent)
    payload = _route_payload("combined-native")
    root = orchestrator._session_root_model(payload, agent)
    routed = orchestrator.prompt_route_output(payload, root, "native", agent=agent)
    assert routed["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    standing = orchestrator.hook_output(payload, agent=agent)
    assert (
        standing is None
        or orchestrator.NATIVE_TURN_INSTRUCTION
        in standing["hookSpecificOutput"]["additionalContext"]
    )


def test_codex_first_prompt_handoff_is_scoped_and_single_use(monkeypatch):
    from ucode.smart_routing import routing

    _routed_session(monkeypatch, AGENT_CODEX)
    decision = routing.RoutingDecision(model="system.ai.gpt-6-luna", rationale="cheap")
    orchestrator.record_codex_first_prompt_decision("a", "first task", decision)
    assert (
        orchestrator.take_codex_first_prompt_decision({"session_id": "b", "prompt": "first task"})
        is None
    )
    assert (
        orchestrator.take_codex_first_prompt_decision({"session_id": "a", "prompt": "another task"})
        is None
    )
    orchestrator.record_codex_first_prompt_decision("a", "first task", decision)
    payload = {"session_id": "a", "prompt": "first task"}
    assert orchestrator.take_codex_first_prompt_decision(payload)["model"] == decision.model
    assert orchestrator.take_codex_first_prompt_decision(payload) is None


def test_prompt_route_forwards_the_policy_and_the_prompt(monkeypatch):
    from ucode import cli
    from ucode.smart_routing import codex_routing, routing

    seen = {}
    monkeypatch.setattr(cli, "_router_hook_token", lambda *a: "t")
    monkeypatch.setattr(routing, "configured_policy_version", lambda: "policies_v1")
    monkeypatch.setattr(
        codex_routing, "request_routing_decision", lambda *a, **k: (seen.update(k), (None, None))[1]
    )
    cli._prompt_route_decision(
        {"prompt": "fix it"}, AGENT_CODEX, "https://w", None, False, ["m"], None
    )
    assert seen["policy_version"] == "policies_v1"
    assert seen["latest_user_instruction"] == "fix it"


def test_registers_the_prompt_route_hook_with_credentials(monkeypatch):
    from ucode.smart_routing import claude_hooks, codex_hooks

    state = {
        "workspace": "https://w.example.com",
        "claude_models": {"a": "m1"},
        "codex_models": ["m2"],
    }
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    assert "UserPromptSubmit" not in claude_hooks._routing_hook_groups(state)
    assert "UserPromptSubmit" not in codex_hooks._routing_hook_groups(state)
    # A launch whose prompts route carries both flags, not only the orchestrator.
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    monkeypatch.delenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    claude = claude_hooks._routing_hook_groups(state)["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert "route-orch-prompt" in claude and "--host" in claude and "m1" in claude
    codex = codex_hooks._routing_hook_groups(state)["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert "route-orch-prompt" in codex and "--host" in codex and "m2" in codex


def test_cli_prompt_route_prints_the_delegate_context(monkeypatch, capsys):
    from ucode import cli
    from ucode.smart_routing import routing, v2

    _feature_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CLAUDE)
    monkeypatch.setattr(cli, "_router_hook_token", lambda *args: "t")
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *args, **kwargs: (routing.RoutingDecision(model="system.ai.gpt-6-luna"), None),
    )
    cli._orchestrator_prompt_route(
        _prompt_payload(),
        agent=AGENT_CLAUDE,
        host="https://w",
        profile=None,
        use_pat=False,
        models=["system.ai.gpt-6-luna"],
        provider=None,
    )
    import json

    output = json.loads(capsys.readouterr().out)
    assert output["hookSpecificOutput"]["additionalContext"].startswith(
        orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CLAUDE]
    )


def test_dedupes_duplicate_hooks_for_one_prompt_event_only(monkeypatch, capsys, tmp_path):
    from ucode import cli
    from ucode.smart_routing import routing, v2

    _feature_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CLAUDE)
    calls = []
    monkeypatch.setattr(cli, "_router_hook_token", lambda *args: "t")

    def decide(*args, **kwargs):
        calls.append(args)
        return routing.RoutingDecision(model="system.ai.gpt-6-luna"), None

    monkeypatch.setattr(v2, "request_claude_routing_decision", decide)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    event = {**_prompt_payload(), "transcript_path": str(transcript)}

    def route() -> None:
        cli._orchestrator_prompt_route(
            event,
            agent=AGENT_CLAUDE,
            host="https://w",
            profile=None,
            use_pat=False,
            models=["system.ai.gpt-6-luna"],
            provider=None,
        )

    for _ in range(3):  # duplicate hook registrations for one prompt event
        route()
    assert len(calls) == 1
    assert capsys.readouterr().out.count("additionalContext") == 1
    # The same text submitted again is a new turn: it routes again.
    transcript.write_text("{}\n{}\n", encoding="utf-8")
    route()
    assert len(calls) == 2


def test_routes_every_prompt_and_briefs_the_current_one(monkeypatch, capsys):
    from ucode import cli
    from ucode.smart_routing import routing, v2

    _feature_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CLAUDE)
    monkeypatch.setattr(cli, "_router_hook_token", lambda *args: "t")
    picks = iter(["system.ai.gpt-6-luna", "databricks-claude-opus-5-5", "system.ai.gpt-6-luna"])
    calls = []

    def decide(host, token, prompt, *rest, **policy):
        calls.append(prompt)
        return routing.RoutingDecision(model=next(picks)), None

    monkeypatch.setattr(v2, "request_claude_routing_decision", decide)

    def turn(prompt: str) -> None:
        cli._orchestrator_prompt_route(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": prompt},
            agent=AGENT_CLAUDE,
            host="https://w",
            profile=None,
            use_pat=False,
            models=["system.ai.gpt-6-luna"],
            provider=None,
        )

    owner = {
        "session_id": "s1",
        "tool_input": {"subagent_type": "worker", "prompt": "Do the task."},
    }
    turn("fix the parser")  # turn 1 delegates
    assert orchestrator.pinned_pick(owner, agent=AGENT_CLAUDE).model == "system.ai.gpt-6-luna"
    brief = orchestrator.with_verbatim_brief(owner, agent=AGENT_CLAUDE)["tool_input"]["prompt"]
    assert brief.startswith("fix the parser")

    turn("now explain the design")  # turn 2 gets its own route: native, so nothing carries over
    assert calls == ["fix the parser", "now explain the design"]
    assert orchestrator.pinned_pick(owner, agent=AGENT_CLAUDE) is None
    for tool in ("Read", "Agent"):
        assert (
            orchestrator.hook_output({**_tool(tool), "session_id": "s1"}, agent=AGENT_CLAUDE)
            is None
        )
    assert orchestrator.native_turn(_prompt_payload(), agent=AGENT_CLAUDE)
    env = session_env.effective_environment(agent=AGENT_CLAUDE)
    assert env["ENABLE_SMART_ROUTER_ORCHESTRATOR"] == "1"

    turn("add a test for it")  # turn 3 routes again and resumes the native turn's pause
    assert len(calls) == 3
    assert not orchestrator.native_turn(_prompt_payload(), agent=AGENT_CLAUDE)
    env = session_env.effective_environment(agent=AGENT_CLAUDE)
    assert env["ENABLE_SMART_ROUTER_ORCHESTRATOR"] == "1"
    brief = orchestrator.with_verbatim_brief(owner, agent=AGENT_CLAUDE)["tool_input"]["prompt"]
    assert brief.startswith("add a test for it") and "fix the parser" not in brief
    outputs = capsys.readouterr().out
    assert outputs.count("additionalContext") == 3
    assert orchestrator.NATIVE_TURN_INSTRUCTION in outputs


@pytest.mark.parametrize("agent", [AGENT_CODEX, AGENT_CLAUDE])
def test_cli_prompt_route_makes_no_router_call_without_v2_prompt_routing(
    monkeypatch, capsys, agent
):
    """Subagent-only and orchestrator-off sessions never fetch a token or call the router."""
    from ucode import cli
    from ucode.smart_routing import codex_routing, routing, v2

    tokens, calls = [], []

    def decide(*args, **kwargs):
        calls.append(args)
        return routing.RoutingDecision(model="system.ai.gpt-6-luna"), None

    monkeypatch.setattr(cli, "_router_hook_token", lambda *args: tokens.append(args))
    monkeypatch.setattr(v2, "request_claude_routing_decision", decide)
    monkeypatch.setattr(codex_routing, "request_routing_decision", decide)
    args = {
        "host": "https://w",
        "profile": None,
        "use_pat": False,
        "models": ["system.ai.gpt-6-luna"],
        "provider": None,
    }
    payload = (
        {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the failing test."}
        if agent == AGENT_CODEX
        else {**CLAUDE_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the failing test."}
    )
    # The orchestrator off at launch.
    cli._orchestrator_prompt_route(payload, agent=agent, **args)
    # A subagent-only orchestrated session: spawns route, the root's prompt never does.
    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V0)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    cli._orchestrator_prompt_route(payload, agent=agent, **args)
    assert tokens == [] and calls == []
    assert "additionalContext" not in capsys.readouterr().out


@pytest.mark.parametrize("agent", [AGENT_CODEX, AGENT_CLAUDE])
def test_cli_prompt_route_skips_a_child_prompt_and_routes_root_prompts(monkeypatch, capsys, agent):
    """The cli hook makes no router call for a Codex child's brief; Claude prompts route as before."""
    import os

    from ucode import cli
    from ucode.smart_routing import codex_routing, routing, v2

    if agent == AGENT_CODEX:
        monkeypatch.setattr(os, "fork", lambda: 1, raising=False)
    _feature_on(monkeypatch)
    _priced_root(monkeypatch, agent)
    calls = []
    monkeypatch.setattr(cli, "_router_hook_token", lambda *args: "t")

    def decide(*args, **kwargs):
        calls.append(args)
        return routing.RoutingDecision(model="system.ai.gpt-6-luna"), None

    monkeypatch.setattr(v2, "request_claude_routing_decision", decide)
    monkeypatch.setattr(codex_routing, "request_routing_decision", decide)
    child = {**CODEX_CHILD_PROMPT_PAYLOAD, "prompt": "Do the task."}
    cli._orchestrator_prompt_route(
        child,
        agent=agent,
        host="https://w",
        profile=None,
        use_pat=False,
        models=["system.ai.gpt-6-luna"],
        provider=None,
    )
    # A child's own prompt event never routes, on either harness.
    assert orchestrator.codex_child_prompt(child) is True
    assert calls == []
    assert "additionalContext" not in capsys.readouterr().out
    # A real root prompt (captured shapes: Codex 0.171 and Claude Code 2.1.325 carry no agent_id) routes.
    root = CODEX_ROOT_PROMPT_PAYLOAD if agent == AGENT_CODEX else CLAUDE_ROOT_PROMPT_PAYLOAD
    assert orchestrator.codex_child_prompt(root) is False
    args = {
        "host": "https://w",
        "profile": None,
        "use_pat": False,
        "models": ["system.ai.gpt-6-luna"],
        "provider": None,
    }
    if agent == AGENT_CODEX:
        # The async route returns before any router call; the detached worker makes it.
        monkeypatch.setattr(os, "fork", lambda: 1)
        cli._orchestrator_prompt_route(
            {**root, "prompt": "Fix the failing test."}, agent=agent, **args
        )
        assert calls == [] and orchestrator.route_pending(root)
        nonce = orchestrator._session_pending(orchestrator._route_pending_path(), root)["nonce"]
        cli._async_prompt_route_body(
            {**root, "prompt": "Fix the failing test."}, AGENT_CODEX, nonce=nonce, **args
        )
    else:
        cli._orchestrator_prompt_route(
            {**root, "prompt": "Fix the failing test."}, agent=agent, **args
        )
    assert len(calls) == 1


def test_without_a_fork_the_codex_prompt_route_delivers_synchronously(monkeypatch, capsys):
    """A platform with no fork runs the Codex route inline and still delivers the instruction."""
    import json
    import os

    from ucode import cli
    from ucode.smart_routing import codex_routing, routing

    monkeypatch.delattr(os, "fork", raising=False)
    assert not orchestrator.async_route_enabled(AGENT_CODEX)
    _feature_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CODEX)
    calls = []
    monkeypatch.setattr(cli, "_router_hook_token", lambda *args: "t")
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *a, **k: (
            calls.append(a) or (routing.RoutingDecision(model="system.ai.gpt-6-luna"), None)
        ),
    )
    cli._orchestrator_prompt_route(
        {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the failing test."},
        agent=AGENT_CODEX,
        host="https://w",
        profile=None,
        use_pat=False,
        models=["system.ai.gpt-6-luna"],
        provider=None,
    )
    assert len(calls) == 1
    out = json.loads(capsys.readouterr().out)
    _assert_delegate_context(out["hookSpecificOutput"]["additionalContext"], AGENT_CODEX)


def test_cli_prompt_hook_returns_before_routing_and_the_worker_records_it(monkeypatch, capsys):
    import os

    from ucode import cli
    from ucode.smart_routing import routing

    _async_session(monkeypatch)
    calls = []
    monkeypatch.setattr(cli, "_router_hook_token", lambda *args: "t")
    monkeypatch.setattr(os, "fork", lambda: 1, raising=False)  # the hook process is the parent

    def decide(*args, **kwargs):
        calls.append(args)
        return routing.RoutingDecision(model="system.ai.gpt-6-luna"), None

    from ucode.smart_routing import codex_routing

    monkeypatch.setattr(codex_routing, "request_routing_decision", decide)
    payload = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the failing test."}
    args = {
        "host": "https://w",
        "profile": None,
        "use_pat": False,
        "models": ["system.ai.gpt-6-luna"],
        "provider": None,
    }
    cli._orchestrator_prompt_route(payload, agent=AGENT_CODEX, **args)
    assert calls == [] and capsys.readouterr().out == ""
    state = orchestrator.await_route(payload, timeout=0)
    assert state is None  # pending: the hook returned before any router call
    nonce = orchestrator._session_pending(orchestrator._route_pending_path(), payload)["nonce"]
    cli._async_prompt_route_body(payload, AGENT_CODEX, nonce=nonce, **args)
    assert len(calls) == 1
    _assert_delegate_context(orchestrator.await_route(payload, timeout=0)["context"], AGENT_CODEX)


def test_async_route_registers_a_shell_guarded_deliver_hook(monkeypatch):
    from ucode.smart_routing import codex_hooks

    monkeypatch.setattr(orchestrator, "async_route_enabled", lambda _agent: True)
    state = {"workspace": "https://w", "codex_models": ["system.ai.gpt-6-luna"]}
    _async_session(monkeypatch)
    pre = codex_hooks._routing_hook_groups(state)["PreToolUse"]
    guard = [g for g in pre if g["matcher"] == ".*"]
    assert len(guard) == 1
    command = guard[0]["hooks"][0]["command"]
    assert command.startswith(
        '[ -e "${UCODE_SESSION_ENV_FILE%/*}/orchestrator-route-pending" ] || exit 0; exec '
    )
    assert codex_hooks.ROUTE_DELIVER_EVENT in command


def test_async_route_wait_leaves_headroom_under_the_hook_timeout(monkeypatch):
    from ucode.smart_routing import codex_hooks

    monkeypatch.setattr(orchestrator, "async_route_enabled", lambda _agent: True)
    _async_session(monkeypatch)
    state = {"workspace": "https://w", "codex_models": ["system.ai.gpt-6-luna"]}
    group = next(
        g for g in codex_hooks._routing_hook_groups(state)["PreToolUse"] if g["matcher"] == ".*"
    )
    assert group["hooks"][0]["timeout"] - orchestrator.ROUTE_WAIT_SECONDS >= 10


def _invoke_spawn_hook(monkeypatch, spawn: dict, *, token="t"):
    """Run the real Codex spawn hook; returns the token and router mocks."""
    from unittest.mock import Mock

    from typer.testing import CliRunner

    from ucode import cli

    token_mock = Mock(return_value=token)
    route = Mock(return_value=None)
    monkeypatch.setattr(cli, "_router_hook_token", token_mock)
    monkeypatch.setattr("ucode.smart_routing.codex_routing.route_pre_tool_use", route)
    result = CliRunner().invoke(
        cli.app,
        ["codex-router-hook", "route-subagent", "--host", "https://w"],
        input=json.dumps(spawn),
    )
    assert result.exit_code == 0, result.output
    return token_mock, route


_ROOT_SPAWN = {
    "tool_name": "collaboration.spawn_agent",
    "session_id": CODEX_ROOT_PROMPT_PAYLOAD["session_id"],
    "tool_use_id": "spawn-1",
    "tool_input": {"task_name": "worker", "message": "work"},
}


def test_a_spawn_does_not_wait_on_another_conversation(monkeypatch):
    _async_session(monkeypatch)
    pending = {**CODEX_ROOT_PROMPT_PAYLOAD, "session_id": "conversation-a", "prompt": "first"}
    orchestrator.begin_async_route(pending)
    other = {**_ROOT_SPAWN, "session_id": "conversation-b"}
    token, route = _invoke_spawn_hook(monkeypatch, other)
    assert token.call_count == 1 and route.call_count == 1
    assert orchestrator.route_pending(pending)
    assert not orchestrator.route_pending(other)


def test_a_child_spawn_routes_without_waiting_on_the_root_decision(monkeypatch):
    import time

    _async_session(monkeypatch)
    monkeypatch.setattr(orchestrator, "ROUTE_WAIT_SECONDS", 3.0)
    orchestrator.begin_async_route({**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "New task."})
    started = time.monotonic()
    _, route = _invoke_spawn_hook(monkeypatch, {**_ROOT_SPAWN, "agent_id": "child"})
    assert time.monotonic() - started < 2.0
    assert route.call_count == 1  # the child's own routing
    assert orchestrator.route_pending(_ROOT_SPAWN)  # the root's decision is left for the root


def test_a_decision_the_deliver_hook_lost_keeps_root_spawns_native(monkeypatch):
    _async_session(monkeypatch)
    monkeypatch.setattr(orchestrator, "ROUTE_WAIT_SECONDS", 0.2)
    orchestrator.begin_async_route({**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the test."})
    tool = {"session_id": CODEX_ROOT_PROMPT_PAYLOAD["session_id"], "tool_name": "exec_command"}
    lost = orchestrator.deliver_route(tool, agent=AGENT_CODEX)  # lost after its wait
    assert lost["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert not orchestrator.route_pending(_ROOT_SPAWN)
    for _ in range(2):
        token, route = _invoke_spawn_hook(monkeypatch, _ROOT_SPAWN)
        assert token.call_count == 0 and route.call_count == 0
    # The next prompt starts a fresh turn that routes again.
    orchestrator.begin_async_route({**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Next."})
    assert not orchestrator.route_lost(_ROOT_SPAWN)


def test_a_decision_delivered_before_the_spawn_wait_ends_keeps_its_pin(monkeypatch):
    _async_session(monkeypatch)
    payload = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the test."}
    nonce = orchestrator.begin_async_route(payload)
    orchestrator.finish_async_route(payload, None, "", agent=AGENT_CODEX, nonce=nonce)
    assert orchestrator.settle_route(payload) is not None  # delivered and consumed
    assert orchestrator.discard_route_after_wait(payload) is True


def test_spawn_route_uses_the_registered_hook_timeout(monkeypatch):
    from ucode.smart_routing import codex_hooks

    _async_session(monkeypatch)
    monkeypatch.setattr(codex_hooks, "ROUTING_HOOK_TIMEOUT_SECONDS", 30, raising=False)
    monkeypatch.setattr(orchestrator.time, "monotonic", lambda: 1000.0)
    _, route = _invoke_spawn_hook(monkeypatch, _ROOT_SPAWN)
    assert route.call_args.kwargs["timeout"] == 28.0


@pytest.mark.parametrize(("spent", "routes"), [(34.0, False), (30.0, True)])
def test_the_spawn_route_gets_only_the_hook_budget_left(monkeypatch, spent, routes):
    import time

    from ucode import cli

    _async_session(monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def slow_token(*args, **kwargs):
        clock[0] += spent
        return "t"

    monkeypatch.setattr(cli, "_router_hook_token", slow_token)
    from unittest.mock import Mock

    from typer.testing import CliRunner

    route = Mock(return_value=None)
    monkeypatch.setattr("ucode.smart_routing.codex_routing.route_pre_tool_use", route)
    result = CliRunner().invoke(
        cli.app,
        ["codex-router-hook", "route-subagent", "--host", "https://w"],
        input=json.dumps(_ROOT_SPAWN),
    )
    assert result.exit_code == 0, result.output
    assert route.called is routes
    if routes:
        assert route.call_args.kwargs["timeout"] == pytest.approx(35.0 - 2.0 - spent)


# --- Reviewer follow-ups: caller-agent prompts, lost async decisions, failed holds,
# --- the spawn hook's auth budget, the routing-file helper's handoff, and registration gates.


def _record_factory_plugin(tmp_path: Path, monkeypatch) -> None:
    """A plugin the launch loaded through --plugin-dir, defining one caller agent."""
    root = tmp_path / "plugins" / "factory"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "factory"}), encoding="utf-8"
    )
    (root / "agents").mkdir()
    (root / "agents" / "lens.md").write_text("---\nname: lens\n---\n# lens\n", encoding="utf-8")
    _routed_session(monkeypatch, AGENT_CLAUDE)
    orchestrator.record_caller_plugin_roots(
        session_env.session_env_path(), ["--plugin-dir", str(root), "--print"]
    )


def test_a_prompt_naming_a_caller_agent_keeps_the_turn_unpinned(monkeypatch, tmp_path):
    """The combined prompt hooks step aside for a caller agent; its spawn keeps its routing."""
    _record_factory_plugin(tmp_path, monkeypatch)
    payload = {
        **CLAUDE_ROOT_PROMPT_PAYLOAD,
        "session_id": "caller-yield",
        "prompt": "Run the factory: factory:lens for each failing case.",
        "turn_id": "turn-caller",
    }
    standing = orchestrator.hook_output(payload, agent=AGENT_CLAUDE)
    assert (
        orchestrator.CALLER_AGENT_MENTION_CONTEXT
        in standing["hookSpecificOutput"]["additionalContext"]
    )
    # A cheap pick must not pin the turn's spawns to a whole-task model.
    routed = orchestrator.prompt_route_output(
        payload, "system.ai.gpt-6-luna", "cheap", agent=AGENT_CLAUDE
    )
    assert routed is None
    assert orchestrator.native_turn(payload, agent=AGENT_CLAUDE)
    spawn = {
        "session_id": "caller-yield",
        "tool_name": "Task",
        "tool_use_id": "spawn-lens",
        "tool_input": {"subagent_type": "factory:lens", "prompt": "run the case"},
    }
    assert orchestrator.pinned_pick(spawn, agent=AGENT_CLAUDE) is None
    assert orchestrator.with_verbatim_brief(spawn, agent=AGENT_CLAUDE) is spawn


def test_a_lost_async_decision_delivers_the_native_instruction_once(monkeypatch):
    """After a delegated turn, a decision the waiter declares lost still instructs the root."""
    _async_session(monkeypatch)
    monkeypatch.setattr(orchestrator, "ROUTE_WAIT_SECONDS", 0.2)
    delegated = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "First task."}
    nonce = orchestrator.begin_async_route(delegated)
    orchestrator.finish_async_route(
        delegated, "system.ai.gpt-6-luna", "cheap", agent=AGENT_CODEX, nonce=nonce
    )
    delivered = orchestrator.deliver_route(
        {"session_id": delegated["session_id"], "tool_name": "exec_command"}, agent=AGENT_CODEX
    )
    assert delivered is not None  # the delegated turn keeps its instruction

    lost = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Second task."}
    orchestrator.begin_async_route(lost)  # the worker never publishes a decision
    tool = {"session_id": lost["session_id"], "tool_name": "exec_command"}
    fallback = orchestrator.deliver_route(tool, agent=AGENT_CODEX)
    assert fallback is not None
    assert (
        fallback["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    )
    assert orchestrator.route_lost(tool)  # the lost marker stays: no rerouting this turn
    assert orchestrator.deliver_route(tool, agent=AGENT_CODEX) is None  # delivered once
    token, route = _invoke_spawn_hook(monkeypatch, _ROOT_SPAWN)
    assert token.call_count == 0 and route.call_count == 0  # no second wait, native spawn


def test_the_spawn_hook_carries_the_native_instruction_when_it_declares_the_loss(monkeypatch):
    """Whichever waiter declares the loss delivers the instruction, spawn hook included."""
    from unittest.mock import Mock

    from typer.testing import CliRunner

    from ucode import cli
    from ucode.smart_routing import codex_routing

    _async_session(monkeypatch)
    monkeypatch.setattr(orchestrator, "ROUTE_WAIT_SECONDS", 0.2)
    token = Mock(return_value="t")
    route = Mock(return_value=None)
    monkeypatch.setattr(cli, "_router_hook_token", token)
    monkeypatch.setattr(codex_routing, "route_pre_tool_use", route)
    orchestrator.begin_async_route({**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the failing test."})
    result = CliRunner().invoke(
        cli.app,
        ["codex-router-hook", "route-subagent", "--host", "https://w"],
        input=json.dumps(_ROOT_SPAWN),
    )
    assert result.exit_code == 0, result.output
    assert token.call_count == 0 and route.call_count == 0
    output = json.loads(result.output)
    hook = output["hookSpecificOutput"]
    assert hook["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert hook["updatedInput"]["task_name"].endswith("__sr_on")  # the spawn still stamps


def _start_failing_hold(tmp_path, monkeypatch):
    """A live hold whose routed model cannot be typed, so it never claims a prompt."""
    import threading

    from ucode.smart_routing import claude_pty

    socket_path = tmp_path / "first.sock"
    monkeypatch.setenv("UCODE_CLAUDE_V2_SOCKET", str(socket_path))
    stop, ready = threading.Event(), threading.Event()
    thread = claude_pty.serve_first_prompt_socket(
        socket_path,
        # A routed model the wrapper cannot type fails the claim: the prompt is allowed.
        lambda _p: claude_pty.FirstPromptRoute(
            model="not a valid name!", display_model="x", rationale=""
        ),
        lambda *_args: None,
        stop,
        log=lambda message: ready.set() if message.startswith("[READY]") else None,
    )
    return thread, stop, ready


@pytest.mark.skipif(sys.platform == "win32", reason="the Claude PTY hold is POSIX-only")
def test_a_failed_claude_hold_releases_the_prompt_to_its_own_route(monkeypatch, tmp_path):
    """A hold that cannot claim the prompt allows it and owns it no more."""
    from typer.testing import CliRunner

    from ucode import cli

    _routed_session(monkeypatch, AGENT_CLAUDE)
    thread, stop, ready = _start_failing_hold(tmp_path, monkeypatch)
    payload = {**CLAUDE_ROOT_PROMPT_PAYLOAD, "session_id": "hold-fail", "turn_id": "turn-1"}
    assert ready.wait(5)
    first = CliRunner().invoke(
        cli.app, ["claude-router-hook", "route-first-prompt"], input=json.dumps(payload)
    )
    assert first.exit_code == 0 and first.output.strip() == ""
    # The failed claim left no ownership and no native verdict of its own: the turn
    # runs as a plain prompt instead of a hold-decided one.
    assert not orchestrator.native_turn(payload, agent=AGENT_CLAUDE)
    # The released prompt is the prompt hook's own to decide, exactly once.
    decisions = []
    monkeypatch.setattr(cli, "_prompt_route_decision", lambda *args: decisions.append(args) or None)
    try:
        second = CliRunner().invoke(
            cli.app,
            ["claude-router-hook", "route-orch-prompt", "--host", "https://w"],
            input=json.dumps(payload),
        )
        assert second.exit_code == 0
        assert len(decisions) == 1
    finally:
        stop.set()
        thread.join()
        thread.join()


def _stale_oauth_token() -> str:
    import base64

    raw = base64.urlsafe_b64encode(json.dumps({"exp": 1000}).encode()).decode().rstrip("=")
    return f"header.{raw}.signature"


def test_the_spawn_hook_never_starts_a_refresh_the_deadline_cannot_cover(monkeypatch):
    """A token refresh that cannot fit the hook's remaining budget is skipped, not started."""
    import time
    from unittest.mock import Mock

    from typer.testing import CliRunner

    from ucode import cli
    from ucode.smart_routing import codex_routing

    _async_session(monkeypatch)
    clock = [1000.0]

    def spending_monotonic() -> float:
        clock[0] += 20.0
        return clock[0]

    monkeypatch.setattr(time, "monotonic", spending_monotonic)
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.setenv("OAUTH_TOKEN", _stale_oauth_token())
    monkeypatch.setattr(cli, "load_full_state", lambda: {"workspaces": {}})
    refresh = Mock(return_value="refreshed")
    monkeypatch.setattr(cli.custom_oauth, "launch_token", refresh)
    route = Mock(return_value=None)
    monkeypatch.setattr(codex_routing, "route_pre_tool_use", route)

    result = CliRunner().invoke(
        cli.app,
        ["codex-router-hook", "route-subagent", "--host", "https://w"],
        input=json.dumps(_ROOT_SPAWN),
    )
    assert result.exit_code == 0, result.output
    assert refresh.call_count == 0  # the deadline branch skipped the refresh entirely
    assert route.call_count == 0  # and the hook still terminated on a native spawn


def test_a_pinned_spawn_fetches_no_credentials(monkeypatch):
    """A spawn the turn already pinned reuses its pick without a router request or token."""
    _async_session(monkeypatch)
    payload = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the test."}
    nonce = orchestrator.begin_async_route(payload)
    orchestrator.finish_async_route(
        payload, "system.ai.gpt-6-luna", "cheap", agent=AGENT_CODEX, nonce=nonce
    )
    token, route = _invoke_spawn_hook(monkeypatch, _ROOT_SPAWN)
    assert token.call_count == 0
    assert route.call_count == 1
    assert route.call_args.kwargs["token"] == ""


@pytest.mark.parametrize("succeeds", [True, False])
def test_the_routing_file_helper_hands_its_decision_to_the_prompt_hook(
    monkeypatch, capsys, succeeds
):
    """The app-server client's helper selection is the turn's handoff, failure included."""
    from ucode import cli
    from ucode.smart_routing import codex_first_prompt_util, codex_routing, routing

    _routed_session(monkeypatch, AGENT_CODEX)
    decision = routing.RoutingDecision(model="system.ai.glm-5-3-flash") if succeeds else None
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *a, **k: (decision, None),
    )
    monkeypatch.setenv(codex_first_prompt_util.CONVERSATION_ENV_VAR, "external-helper")
    routed = codex_first_prompt_util.route(
        "Fix it",
        workspace="https://w",
        token=lambda: "t",
        available_models=["m"],
        conversation="external-helper",
    )
    assert (routed is not None) is succeeds
    monkeypatch.setattr(orchestrator, "async_route_enabled", lambda _agent: False)
    monkeypatch.setattr(
        cli, "_prompt_route_decision", lambda *_a: pytest.fail("the first prompt was routed twice")
    )
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "external-helper",
        "turn_id": "turn-1",
        "prompt": "Fix it",
        "model": "system.ai.gpt-6-2-sol",
    }
    cli._orchestrator_prompt_route(
        payload,
        agent=AGENT_CODEX,
        host="https://w",
        profile=None,
        use_pat=False,
        models=[],
        provider=None,
    )
    output = json.loads(capsys.readouterr().out)
    if succeeds:
        _assert_delegate_context(output["hookSpecificOutput"]["additionalContext"], AGENT_CODEX)
        owner = {"session_id": "external-helper", "tool_input": {"prompt": "Do the task."}}
        pick = orchestrator.pinned_pick(owner, agent=AGENT_CODEX)
        assert pick is not None and pick.model == "system.ai.glm-5-3-flash"
    else:
        assert (
            output["hookSpecificOutput"]["additionalContext"]
            == orchestrator.NATIVE_TURN_INSTRUCTION
        )


@pytest.mark.parametrize("version", [config.SUBAGENT_ORCH_V0, config.SUBAGENT_ORCH_V1])
def test_subagent_only_presets_register_no_prompt_route_hook(monkeypatch, version):
    """Subagent-only orchestration presets keep every prompt free of the blocking route hook."""
    from ucode.smart_routing import claude_hooks, codex_hooks

    _enable_orchestration(monkeypatch, version=version)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    state = {
        "workspace": "https://w.example.com",
        "claude_models": {"a": "m1"},
        "codex_models": ["m2"],
    }
    assert "UserPromptSubmit" not in claude_hooks._routing_hook_groups(state)
    assert "UserPromptSubmit" not in codex_hooks._routing_hook_groups(state)


def test_a_prompt_routing_launch_registers_the_prompt_route_hook(monkeypatch):
    """A launch whose prompts route registers the hook for both agents."""
    from ucode.smart_routing import claude_hooks, codex_hooks

    _enable_orchestration(monkeypatch, version=config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    state = {
        "workspace": "https://w.example.com",
        "claude_models": {"a": "m1"},
        "codex_models": ["m2"],
    }
    claude = claude_hooks._routing_hook_groups(state)["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert "route-orch-prompt" in claude
    codex = codex_hooks._routing_hook_groups(state)["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert "route-orch-prompt" in codex


# --- Reviewer follow-ups (round 2): failed-hold completion, the complete auth
# --- deadline, conversation-scoped handoffs, launch-time registration, serialized
# --- loss delivery, and the explorer's filtered fallback.


@pytest.mark.skipif(sys.platform == "win32", reason="the Claude PTY hold is POSIX-only")
def test_a_failed_hold_releases_the_prompt_whichever_hook_runs_first(monkeypatch, tmp_path):
    """The hold's failure releases the prompt whichever hook runs first."""
    from typer.testing import CliRunner

    from ucode import cli

    _routed_session(monkeypatch, AGENT_CLAUDE)
    thread, stop, ready = _start_failing_hold(tmp_path, monkeypatch)
    payload = {**CLAUDE_ROOT_PROMPT_PAYLOAD, "session_id": "hold-order", "turn_id": "turn-1"}
    try:
        assert ready.wait(5)
        # The prompt hook runs first: the hold owns the pending prompt, so it emits nothing.
        before = CliRunner().invoke(
            cli.app,
            ["claude-router-hook", "route-orch-prompt", "--host", "https://w"],
            input=json.dumps(payload),
        )
        assert before.exit_code == 0 and before.output.strip() == ""
        # The hold then fails its claim: it allows the prompt and owns it no more,
        # so its handler completes no outcome and the turn runs as a plain prompt.
        after = CliRunner().invoke(
            cli.app, ["claude-router-hook", "route-first-prompt"], input=json.dumps(payload)
        )
        assert after.exit_code == 0 and after.output.strip() == ""
        assert not orchestrator.native_turn(payload, agent=AGENT_CLAUDE)
    finally:
        stop.set()
        thread.join()


@pytest.mark.skipif(sys.platform == "win32", reason="the Claude PTY hold is POSIX-only")
def test_an_unreachable_hold_still_completes_the_native_outcome(monkeypatch, tmp_path):
    """A hold that closes without answering leaves the prompt an explicit outcome."""
    import socket
    import threading

    from typer.testing import CliRunner

    from ucode import cli

    _routed_session(monkeypatch, AGENT_CLAUDE)
    socket_path = tmp_path / "first.sock"
    monkeypatch.setenv("UCODE_CLAUDE_V2_SOCKET", str(socket_path))
    served = threading.Event()

    def accept_and_close_without_answer() -> None:
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(socket_path))
        server.listen(1)
        served.set()
        conn, _ = server.accept()
        conn.recv(4096)
        conn.close()
        # The listener stays open: the hold is alive but never answers, so the prompt
        # it swallowed still reads as owned by it.
        server.accept()

    listener = threading.Thread(target=accept_and_close_without_answer, daemon=True)
    listener.start()
    assert served.wait(5)
    payload = {**CLAUDE_ROOT_PROMPT_PAYLOAD, "session_id": "hold-transport", "turn_id": "turn-1"}
    result = CliRunner().invoke(
        cli.app, ["claude-router-hook", "route-first-prompt"], input=json.dumps(payload)
    )
    assert result.exit_code == 0, result.output
    output = json.loads(result.output)
    assert output["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert orchestrator.native_turn(payload, agent=AGENT_CLAUDE)


@pytest.mark.parametrize(("remaining", "refreshes"), [(14.9, 0), (15.0, 1)])
def test_a_refresh_starts_only_when_its_first_subprocess_fits_the_deadline(
    monkeypatch, remaining, refreshes
):
    """A deadline that cannot cover even the first token subprocess never starts one."""
    import time
    from unittest.mock import Mock

    from ucode import cli

    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.setenv("OAUTH_TOKEN", _stale_oauth_token())
    monkeypatch.setattr(cli, "load_full_state", lambda: {"workspaces": {}})
    refresh = Mock(return_value="refreshed")
    monkeypatch.setattr(cli.custom_oauth, "launch_token", refresh)
    token = cli._router_hook_token("https://w", None, False, clock[0] + remaining)
    assert refresh.call_count == refreshes
    assert (token == "refreshed") is (refreshes == 1)


def test_an_admitted_refresh_that_outlives_the_deadline_is_abandoned(monkeypatch):
    """A refresh admitted with budget left, but still running past the deadline, is dropped.

    Its whole path runs against the absolute deadline — the token subprocess, the
    re-auth capability probe, and a re-authentication included — so the hook fails
    open to native instead of blowing its own timeout mid-auth.
    """
    import time

    from ucode import cli

    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.setenv("OAUTH_TOKEN", _stale_oauth_token())
    monkeypatch.setattr(cli, "load_full_state", lambda: {"workspaces": {}})

    def slow_reauthentication(state, host, force_refresh=False):
        clock[0] += 40.0  # the probe, the re-auth, and the re-fetch run past the deadline
        return "late-token"

    monkeypatch.setattr(cli.custom_oauth, "launch_token", slow_reauthentication)
    token = cli._router_hook_token("https://w", None, False, clock[0] + 20.0)
    assert token is None  # admitted, but its result arrives past the deadline


def test_an_admitted_refresh_that_fails_stays_native(monkeypatch):
    """A refresh that fails outright leaves the hook its native fallback, in budget."""
    import time

    from ucode import cli

    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.setenv("OAUTH_TOKEN", _stale_oauth_token())
    monkeypatch.setattr(cli, "load_full_state", lambda: {"workspaces": {}})

    def failing_refresh(state, host, force_refresh=False):
        raise RuntimeError("no credentials")

    monkeypatch.setattr(cli.custom_oauth, "launch_token", failing_refresh)
    assert cli._router_hook_token("https://w", None, False, clock[0] + 20.0) is None


def test_a_spawn_wait_admits_a_refresh_but_never_runs_past_its_deadline(monkeypatch):
    """The wait's leftover budget may start a refresh, never past the hook's deadline."""
    import time
    from unittest.mock import Mock

    from typer.testing import CliRunner

    from ucode import cli
    from ucode.smart_routing import codex_routing

    _async_session(monkeypatch)
    clock = [1000.0]

    def spending_monotonic() -> float:
        clock[0] += 6.5
        return clock[0]

    monkeypatch.setattr(time, "monotonic", spending_monotonic)
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.setenv("OAUTH_TOKEN", _stale_oauth_token())
    monkeypatch.setattr(cli, "load_full_state", lambda: {"workspaces": {}})

    def reauthenticating_refresh(state, host, force_refresh=False):
        clock[0] += 40.0  # runs past the hook's own deadline
        return "late-token"

    monkeypatch.setattr(cli.custom_oauth, "launch_token", reauthenticating_refresh)
    route = Mock(return_value=None)
    monkeypatch.setattr(codex_routing, "route_pre_tool_use", route)
    result = CliRunner().invoke(
        cli.app,
        ["codex-router-hook", "route-subagent", "--host", "https://w"],
        input=json.dumps(_ROOT_SPAWN),
    )
    assert result.exit_code == 0, result.output
    assert route.call_count == 0  # the late token is dropped; the spawn stays native


def test_the_prompt_decision_bounds_its_token_refresh_by_the_hook_deadline(monkeypatch):
    """The synchronous prompt route supplies its own hook deadline to the token fetch."""
    import time

    from ucode import cli

    deadlines = []

    def token_fetch(*args, **kwargs):
        deadlines.append(args[3] if len(args) > 3 else kwargs.get("refresh_before"))
        return None

    monkeypatch.setattr(cli, "_router_hook_token", token_fetch)
    cli._prompt_route_decision(
        {"prompt": "fix it"}, AGENT_CODEX, "https://w", None, False, ["m"], None
    )
    assert deadlines and deadlines[0] == pytest.approx(time.monotonic() + 33.0, abs=2.0)


def test_external_handoffs_are_scoped_to_their_conversation(monkeypatch):
    """One conversation's helper decision is never consumed or discarded by another."""
    from ucode.smart_routing import routing

    _routed_session(monkeypatch, AGENT_CODEX)
    decision = routing.RoutingDecision(model="system.ai.glm-5-3-flash", rationale="cheap")
    orchestrator.record_external_first_prompt_decision("Fix it", decision, conversation="thread-a")
    # Identical prompt text in another conversation finds nothing to consume...
    other = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "thread-b",
        "turn_id": "t1",
        "prompt": "Fix it",
    }
    assert orchestrator.take_codex_first_prompt_decision(other) is None
    # ...and leaves the first conversation's handoff in place for its own hook.
    own = {**other, "session_id": "thread-a"}
    handoff = orchestrator.take_codex_first_prompt_decision(own)
    assert handoff is not None and handoff["model"] == "system.ai.glm-5-3-flash"
    # A mismatched prompt never discards the record written for its own prompt.
    orchestrator.record_external_first_prompt_decision(
        "Second task", decision, conversation="thread-a"
    )
    mismatched = orchestrator.take_codex_first_prompt_decision({**own, "prompt": "Second taskx"})
    assert mismatched is None
    matched = orchestrator.take_codex_first_prompt_decision({**own, "prompt": "Second task"})
    assert matched is not None and matched["model"] == "system.ai.glm-5-3-flash"
    # A helper without a conversation identity keeps one routing owner: the legacy
    # single handoff, which a matching prompt consumes wherever it runs.
    orchestrator.record_external_first_prompt_decision("Fix it", decision, conversation=None)
    legacy = orchestrator.take_codex_first_prompt_decision(
        {**own, "session_id": "thread-c", "prompt": "Fix it"}
    )
    assert legacy is not None and legacy["model"] == "system.ai.glm-5-3-flash"


def test_an_enabled_codex_launch_registers_prompt_hooks_despite_disabled_inherited_controls(
    monkeypatch, tmp_path
):
    """The new launch's own flags decide registration, not the session it started in."""
    from ucode.smart_routing import codex_hooks, session_env

    _enable_orchestration(monkeypatch, version=config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0)
    inherited = tmp_path / "inherited-env.json"
    inherited.write_text(json.dumps({"ENABLE_SMART_ROUTING_V2": "0"}), encoding="utf-8")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(inherited))
    # The inherited controls mask the launch's routing at runtime resolution...
    assert orchestrator.prompt_route_active(AGENT_CODEX) is False
    # ...but the launch's own capability registers its prompt hooks. The deliver
    # group rides the async worker, which needs a forking platform; Windows keeps
    # the prompt hook without it.
    groups = codex_hooks.prompt_route_hook_groups(
        {"workspace": "https://w.example.com"}, available_models=["m"]
    )
    assert "UserPromptSubmit" in groups
    assert ("PreToolUse" in groups) == orchestrator.async_route_enabled(AGENT_CODEX)


def test_loss_publication_and_delivery_share_the_turn_reset_lock(monkeypatch):
    """Declaring a loss delivers its instruction under the pending marker's own lock."""
    _async_session(monkeypatch)
    monkeypatch.setattr(orchestrator, "ROUTE_WAIT_SECONDS", 0.0)
    payload = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "First task."}
    orchestrator.begin_async_route(payload)
    tool = {"session_id": payload["session_id"], "tool_name": "exec_command"}
    lost = orchestrator.deliver_route(tool, agent=AGENT_CODEX)
    assert lost is not None
    assert lost["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    # The lost marker never takes a lock of its own: the turn's reset could otherwise
    # remove it mid-claim and have the claim resurrect it over a newer turn.
    directory = orchestrator.session_env_path().parent
    assert not list(directory.glob("orchestrator-route-lost*.lock"))


def test_a_waiter_from_a_reset_turn_never_drops_or_blocks_the_new_turn(monkeypatch):
    """A waiter whose nonce was reset mid-wait declares nothing and resurrects nothing."""
    _async_session(monkeypatch)
    monkeypatch.setattr(orchestrator, "ROUTE_WAIT_SECONDS", 0.3)
    first = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "First task."}
    orchestrator.begin_async_route(first)
    second = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Second task."}
    nonce: list = []
    real_sleep = orchestrator.time.sleep

    def reset_during_the_wait(seconds: float) -> None:
        if not nonce:
            nonce.append(orchestrator.begin_async_route(second))
        real_sleep(seconds)

    monkeypatch.setattr(orchestrator.time, "sleep", reset_during_the_wait)
    tool = {"session_id": first["session_id"], "tool_name": "exec_command"}
    # The old waiter's nonce is gone: it drops no marker and delivers no fallback.
    assert orchestrator.deliver_route(tool, agent=AGENT_CODEX) is None
    assert not orchestrator.route_lost(second)
    monkeypatch.setattr(orchestrator.time, "sleep", real_sleep)
    # The new turn's worker publishes and delivers normally.
    orchestrator.finish_async_route(
        second, "system.ai.gpt-6-luna", "cheap", agent=AGENT_CODEX, nonce=nonce[0]
    )
    delivered = orchestrator.deliver_route(tool, agent=AGENT_CODEX)
    assert delivered is not None
    assert (
        delivered["hookSpecificOutput"]["additionalContext"] != orchestrator.NATIVE_TURN_INSTRUCTION
    )


def test_the_explorer_root_fallback_needs_no_credentials(monkeypatch):
    """The filtered empty menu resolves through the root-model fallback without a token."""
    import time
    from unittest.mock import Mock

    from typer.testing import CliRunner

    from ucode import cli
    from ucode.smart_routing import codex_routing

    _async_session(monkeypatch)
    delegated = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the failing test."}
    nonce = orchestrator.begin_async_route(delegated)
    orchestrator.finish_async_route(
        delegated, "system.ai.gpt-6-luna", "cheap", agent=AGENT_CODEX, nonce=nonce
    )
    spawn = {
        "session_id": CODEX_ROOT_PROMPT_PAYLOAD["session_id"],
        "tool_name": "collaboration.spawn_agent",
        "tool_use_id": "spawn-explorer",
        "tool_input": {
            "subagent_type": "ug-smart-router:explorer",
            "message": "collect the hunks",
        },
    }
    clock = [1000.0]

    def spending_monotonic() -> float:
        clock[0] += 6.5
        return clock[0]

    monkeypatch.setattr(time, "monotonic", spending_monotonic)
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.setenv("OAUTH_TOKEN", _stale_oauth_token())
    monkeypatch.setattr(cli, "load_full_state", lambda: {"workspaces": {}})
    refresh = Mock(return_value="refreshed")
    monkeypatch.setattr(cli.custom_oauth, "launch_token", refresh)
    route = Mock(return_value=None)
    monkeypatch.setattr(codex_routing, "route_pre_tool_use", route)
    # Every offered model costs more than the explorer's cap, so the filtered menu is
    # empty and the spawn must resolve through the session's root-model fallback.
    result = CliRunner().invoke(
        cli.app,
        [
            "codex-router-hook",
            "route-subagent",
            "--host",
            "https://w",
            "--model",
            "system.ai.gpt-6-2-astra",
        ],
        input=json.dumps(spawn),
    )
    assert result.exit_code == 0, result.output
    assert refresh.call_count == 0
    assert route.call_count == 1
    assert route.call_args.kwargs["token"] == ""


# --- Reviewer follow-ups (round 3): one shared prompt deadline, routed effort in
# --- the pin, and compatibility with identity-less routing-file clients.


def test_slow_authentication_leaves_the_request_only_the_leftover_budget(monkeypatch):
    """Authentication and routing share one absolute deadline."""
    import time

    from ucode import cli
    from ucode.smart_routing import codex_routing

    _routed_session(monkeypatch, AGENT_CODEX)
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def slow_successful_auth(*args, **kwargs):
        clock[0] += 32.5  # succeeds just inside the hook deadline
        return "t"

    monkeypatch.setattr(cli, "_router_hook_token", slow_successful_auth)
    seen = {}

    def slow_routing(workspace, token, task, models, **kwargs):
        seen.update(kwargs)
        clock[0] += 16.0  # the request would run past the hook's own timeout
        return None, None

    monkeypatch.setattr(codex_routing, "request_routing_decision", slow_routing)
    decision = cli._prompt_route_decision(
        {"prompt": "fix it"}, AGENT_CODEX, "https://w", None, False, ["m"], None
    )
    assert decision is None
    assert seen["timeout"] == pytest.approx(0.5)  # only the leftover budget


def test_an_exhausted_deadline_emits_no_routing_request(monkeypatch):
    """A deadline the authentication consumed leaves the turn its native outcome."""
    import time

    from ucode import cli
    from ucode.smart_routing import codex_routing

    _routed_session(monkeypatch, AGENT_CODEX)
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def exhaustive_auth(*args, **kwargs):
        clock[0] += 33.5  # the refresh used the whole deadline
        return "t"

    monkeypatch.setattr(cli, "_router_hook_token", exhaustive_auth)

    def no_request(*args, **kwargs):
        raise AssertionError("the deadline was already exhausted")

    monkeypatch.setattr(codex_routing, "request_routing_decision", no_request)
    assert (
        cli._prompt_route_decision(
            {"prompt": "fix it"}, AGENT_CODEX, "https://w", None, False, ["m"], None
        )
        is None
    )


def test_a_prompt_decision_effort_reaches_the_pinned_owner_spawn(monkeypatch):
    """The routed effort rides the pin, and an explicit spawn effort still wins."""
    from ucode.smart_routing import codex_routing

    _async_session(monkeypatch)
    prompt = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the failing test."}
    delegated = orchestrator.prompt_route_output(
        prompt, "system.ai.glm-5-3-flash", "cheap", agent=AGENT_CODEX, reasoning_effort="high"
    )
    assert delegated is not None
    owner = {
        "session_id": CODEX_ROOT_PROMPT_PAYLOAD["session_id"],
        "tool_name": "collaboration.spawn_agent",
        "tool_use_id": "spawn-owner",
        "tool_input": {"task_name": "worker", "message": "Do the task."},
    }
    routed = codex_routing.route_pre_tool_use(
        owner, workspace="https://w", token="", available_models=["system.ai.glm-5-3-flash"]
    )
    assert routed["hookSpecificOutput"]["updatedInput"]["reasoning_effort"] == "high"
    # A spawn that already carries an explicit effort keeps it.
    explicit = {**owner, "tool_input": {**owner["tool_input"], "reasoning_effort": "low"}}
    explicit_routed = codex_routing.route_pre_tool_use(
        explicit, workspace="https://w", token="", available_models=["system.ai.glm-5-3-flash"]
    )
    assert explicit_routed["hookSpecificOutput"]["updatedInput"]["reasoning_effort"] == "low"


def test_prices_come_from_the_live_cache(monkeypatch):
    """The orchestrator reads the launch's rate cache, and only it, for every price rule."""
    from ucode.smart_routing import pricing

    _delegating_turn(monkeypatch, AGENT_CLAUDE)
    cache = _write_launch_price_cache(monkeypatch)
    monkeypatch.setenv(SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, "databricks-claude-opus-5-5")
    root, prices = orchestrator._orchestrator_context(_prompt_payload(), AGENT_CLAUDE)
    assert root == "databricks-claude-opus-5-5"
    expected_root = orchestrator.blended_child_rate(
        pricing.read_price_cache(cache)["claude-opus-5-5"]
    )
    assert orchestrator._blended(prices, root) == expected_root
    # An unpriced model costs nothing knowable, so it never passes a gate.
    assert orchestrator._blended(prices, "system.ai.unpriced-model") is None


def test_without_prices_every_pick_stays_on_the_main_model(monkeypatch):
    """No rate cache: the prompt-time route marks the turn native and spawns keep the menu."""
    _delegating_turn(monkeypatch, AGENT_CLAUDE)
    monkeypatch.setenv(SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, "databricks-claude-opus-5-5")
    monkeypatch.delenv(SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR, raising=False)
    root, prices = orchestrator._orchestrator_context(_prompt_payload(), AGENT_CLAUDE)
    assert root == "databricks-claude-opus-5-5" and not prices
    explorer = {"session_id": "s1", "tool_input": {"agent_type": "explorer", "message": "find X"}}
    assert (
        orchestrator.explorer_route_models(explorer, _CLAUDE_MENU, agent=AGENT_CLAUDE)
        == _CLAUDE_MENU
    )


_CLAUDE_MENU = [
    "databricks-claude-opus-5-5",
    "databricks-claude-sonnet-5-5",
    "system.ai.gpt-6-luna",
    "system.ai.glm-5-3-flash",
]


def test_a_session_whose_prompts_never_route_promises_no_attachment(monkeypatch):
    """Subagent-only orchestration composes briefs from the note alone, so the
    standing context must not promise the verbatim attachment."""
    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V0)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    context = orchestrator.active_context(AGENT_CLAUDE)
    assert orchestrator.VERBATIM_BRIEF_GUIDANCE not in context
    assert orchestrator.TERSE_ROOT_GUIDANCE not in context
    assert orchestrator.CLAUDE_AGENT_DESCRIPTION in context
    codex_context = _context(monkeypatch, agent=AGENT_CODEX, version=config.SUBAGENT_ORCH_V0)
    assert orchestrator.VERBATIM_BRIEF_GUIDANCE not in codex_context
    assert orchestrator.TERSE_ROOT_GUIDANCE not in codex_context
    assert orchestrator.THIN_ROOT_GUIDANCE in codex_context


@pytest.mark.parametrize(("agent", "field"), [(AGENT_CLAUDE, "prompt"), (AGENT_CODEX, "message")])
def test_the_user_task_is_attached_verbatim_to_owner_briefs(monkeypatch, agent, field):
    _delegating_turn(monkeypatch, agent)
    context = orchestrator.active_context(agent)
    if agent == AGENT_CODEX:
        assert orchestrator.VERBATIM_BRIEF_GUIDANCE in context
    else:
        assert "attaches the task verbatim" in orchestrator.PROMPT_DELEGATE_CONTEXT[agent]
    spawn = {"session_id": "s1", "tool_input": {field: "Own the parser fix."}}
    composed = orchestrator.with_verbatim_brief(spawn, agent=agent)
    assert composed["tool_input"][field] == (
        f"fix the parser\n\n{orchestrator.VERBATIM_BRIEF_NOTE} Own the parser fix."
    )
    assert spawn["tool_input"][field] == "Own the parser fix."
    # A later prompt is the task its own turn's briefs carry.
    orchestrator.hook_output({**_prompt_payload(), "prompt": "add a test"}, agent=agent)
    assert orchestrator.with_verbatim_brief(spawn, agent=agent)["tool_input"][field] == (
        f"add a test\n\n{orchestrator.VERBATIM_BRIEF_NOTE} Own the parser fix."
    )
    explorer = {"session_id": "s1", "tool_input": {"agent_type": "explorer", field: "find X"}}
    assert orchestrator.with_verbatim_brief(explorer, agent=agent) is explorer
    restated = {"session_id": "s1", "tool_input": {field: "add a test now"}}
    assert orchestrator.with_verbatim_brief(restated, agent=agent) is restated
    encrypted = {"session_id": "s1", "tool_input": {field: "gAAAAABkZXJuZXQtdG9rZW4="}}
    assert orchestrator.with_verbatim_brief(encrypted, agent=agent) is encrypted


@pytest.mark.parametrize(
    ("agent", "high", "low"),
    [
        (AGENT_CLAUDE, "databricks-claude-opus-5-5", "system.ai.gpt-6-luna"),
        (AGENT_CODEX, "system.ai.gpt-6-1-sol", "system.ai.gpt-6-luna"),
    ],
)
def test_native_branch_injects_nothing_and_delegate_branch_pins_the_pick(
    monkeypatch, agent, high, low
):
    # The delegate instruction's attach path needs the host opt-outs cleared.
    _routed_session(monkeypatch, agent)
    prompt = {**_prompt_payload(), "session_id": "native"}
    native = orchestrator.prompt_route_output(prompt, high, "hard", agent=agent)
    assert native["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert orchestrator.hook_output(prompt, agent=agent) is None
    assert session_env.effective_environment(agent=agent)["ENABLE_SMART_ROUTER_ORCHESTRATOR"] == "1"
    assert orchestrator.native_turn(prompt, agent=agent)
    compact = {"hook_event_name": "SessionStart", "source": "compact", "session_id": "native"}
    assert orchestrator.hook_output(compact, agent=agent) is not None
    for tool in ("Read", "exec_command", "Agent", "spawn_agent"):
        assert (
            orchestrator.hook_output({**_tool(tool), "session_id": "native"}, agent=agent) is None
        )
    missing = orchestrator.prompt_route_output(prompt, None, "", agent=agent)
    assert (
        missing["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    )

    _feature_on(monkeypatch)  # the delegating session has its own session controls
    _priced_root(monkeypatch, agent)
    delegate = {**_prompt_payload(), "session_id": "delegate"}
    output = orchestrator.prompt_route_output(delegate, low, "easy", agent=agent)
    context = output["hookSpecificOutput"]["additionalContext"]
    _assert_delegate_context(context, agent)
    owner = {"session_id": "delegate", "tool_input": {"prompt": "Do the task."}}
    pick = orchestrator.pinned_pick(owner, agent=agent)
    assert pick is not None and pick.model == low and pick.rationale == "easy"
    explorer = {"session_id": "delegate", "tool_input": {"agent_type": "explorer", "message": "x"}}
    assert orchestrator.pinned_pick(explorer, agent=agent) is None


def test_l22_never_refuses_spawns_in_either_routing_path(monkeypatch):
    """Child-initiated and repeated owner spawns are routed, never refused, on every turn kind."""
    from ucode.smart_routing import codex_routing, routing, v2

    _feature_on(monkeypatch)
    assert not hasattr(orchestrator, "owner_spawn_limit")
    assert not hasattr(orchestrator, "OWNER_LIMIT_REASON")
    # Stub only the remote decision; both spawn-routing paths remain real.
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="system.ai.gpt-6-luna"), None),
    )
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="system.ai.gpt-6-luna"), None),
    )
    nested = {
        "session_id": "s1",
        "agent_id": "child-1",
        "tool_use_id": "t",
        "tool_name": "spawn_agent",
        "tool_input": {"agent_type": "worker", "message": "x"},
    }
    for _ in range(2):
        out = (
            codex_routing.route_pre_tool_use(
                nested, workspace="https://w", token="t", available_models=[]
            )
            or {}
        )
        assert (out.get("hookSpecificOutput") or {}).get("permissionDecision") != "deny"
        claude = {
            **nested,
            "tool_name": "Agent",
            "tool_input": {"subagent_type": "worker", "prompt": "x"},
        }
        res = v2.route_claude_subagent(
            claude, workspace="https://w", token="t", available_models=[]
        )
        assert res is not None and "deny" not in res
        assert res["model"] == v2.maybe_add_gpt_1m_suffix("system.ai.gpt-6-luna")


def test_prompt_route_claim_is_shared_by_one_session_controls_dir(monkeypatch, tmp_path):
    _feature_on(monkeypatch)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    event = {**_prompt_payload(), "transcript_path": str(transcript)}
    assert orchestrator.prompt_route_claim(event, agent=AGENT_CLAUDE) is True
    # A duplicate hook process for the same prompt event shares the session's claim.
    assert orchestrator.prompt_route_claim(event, agent=AGENT_CLAUDE) is False
    # Another session's controls own their own claim, so this event routes there.
    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V2)
    assert orchestrator.prompt_route_claim(event, agent=AGENT_CLAUDE) is True


def test_yields_to_an_installed_skill_the_user_is_running(monkeypatch):
    _feature_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CLAUDE)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda payload: True)
    assert (
        orchestrator.prompt_route_output(
            _prompt_payload(), "system.ai.gpt-6-luna", "", agent=AGENT_CLAUDE
        )
        is None
    )
    owner = {"session_id": "s1", "tool_input": {"prompt": "Do the task."}}
    assert orchestrator.pinned_pick(owner, agent=AGENT_CLAUDE) is None
    assert orchestrator.hook_output(_tool("Read"), agent=AGENT_CLAUDE) is None


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_a_skill_invoked_mid_turn_stops_the_owner_transforms(monkeypatch, agent):
    """The turn delegated first; a skill the user invokes afterwards owns its spawns."""
    _feature_on(monkeypatch)
    _priced_root(monkeypatch, agent)
    delegated = orchestrator.prompt_route_output(
        _prompt_payload(), "system.ai.gpt-6-luna", "", agent=agent
    )
    assert delegated is not None
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda payload: True)
    owner = {"session_id": "s1", "tool_input": {"prompt": "Do the task."}}
    assert orchestrator.pinned_pick(owner, agent=agent) is None
    assert orchestrator.with_verbatim_brief(owner, agent=agent) is owner


def test_removes_no_tools_for_claude_or_codex(monkeypatch, tmp_path):
    from ucode.smart_routing import v2

    _feature_on(monkeypatch)
    # The orchestrated branch: the launch's own options carry the instructions.
    options = v2._claude_mod_launch_options()
    assert options["orchestratorInstructions"]
    args = v2._claude_mod_launch_args(options)
    assert not {"--disallowedTools", "--tools", "--allowedTools"} & set(args)
    v2._write_routed_claude_plugin(tmp_path, ["databricks-gpt-6-luna"])
    for role in (tmp_path / "agents").glob("*.md"):
        assert "\ntools:" not in role.read_text(encoding="utf-8").split("\n---\n", 1)[0]
    doc: dict = {"features": {"multi_agent_v2": True}}
    orchestrator.sync_hooks(doc, agent=AGENT_CODEX)
    assert doc["features"] == {"multi_agent_v2": True} and "web_search" not in doc


def test_a_user_disable_after_a_native_turn_keeps_orchestration_off(monkeypatch):
    _feature_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CLAUDE)
    native = {"hook_event_name": "UserPromptSubmit", "session_id": "s2", "prompt": "explain X"}
    opus = "databricks-claude-opus-5-5"
    output = orchestrator.prompt_route_output(native, opus, "", agent=AGENT_CLAUDE)
    assert output["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert orchestrator.native_turn(native, agent=AGENT_CLAUDE)
    # The user turns the orchestrator off mid-session, after the native turn.
    current = session_env._read_with_retry(session_env.session_env_path())
    session_env.set_session_environment({**current, "ENABLE_SMART_ROUTER_ORCHESTRATOR": "0"})
    # The next prompt's router pick would delegate; orchestration stays off.
    later = {**native, "prompt": "now fix Y"}
    luna = "system.ai.gpt-6-luna"
    assert orchestrator.prompt_route_output(later, luna, "", agent=AGENT_CLAUDE) is None
    env = session_env.effective_environment(agent=AGENT_CLAUDE)
    assert env["ENABLE_SMART_ROUTER_ORCHESTRATOR"] == "0"
    owner = {
        "session_id": "s2",
        "tool_input": {"subagent_type": "worker", "prompt": "Do the task."},
    }
    assert orchestrator.pinned_pick(owner, agent=AGENT_CLAUDE) is None
    for tool in ("Read", "Agent"):
        assert (
            orchestrator.hook_output({**_tool(tool), "session_id": "s2"}, agent=AGENT_CLAUDE)
            is None
        )
    assert not orchestrator.native_turn(later, agent=AGENT_CLAUDE)


def _delegating_turn(monkeypatch, agent: str) -> None:
    """An orchestrated session whose current prompt the router sent to a cheap owner."""
    _feature_on(monkeypatch)
    _priced_root(monkeypatch, agent)
    orchestrator.prompt_route_output(_prompt_payload(), "system.ai.gpt-6-luna", "", agent=agent)


@pytest.mark.parametrize(
    ("agent", "spawn", "field"),
    [(AGENT_CLAUDE, "Agent", "prompt"), (AGENT_CODEX, "spawn_agent", "message")],
)
def test_never_refuses_a_brief_and_relays_losslessly(monkeypatch, agent, spawn, field):
    _delegating_turn(monkeypatch, agent)
    long = {"agent_type": "worker", "subagent_type": "worker", field: "x" * 2000}
    assert orchestrator.hook_output(_tool(spawn, tool_input=long), agent=agent) is None
    context = orchestrator.active_context(agent)
    if agent == AGENT_CODEX:
        assert orchestrator.TERSE_ROOT_GUIDANCE in context
    else:
        assert "relay the owner's result" in orchestrator.PROMPT_DELEGATE_CONTEXT[agent]
    for text in (context, orchestrator.PROMPT_DELEGATE_CONTEXT[agent]):
        assert "two sentences" not in text and "five lines" not in text
        assert "rather than a file" not in text
    assert "in full" in orchestrator.PROMPT_DELEGATE_CONTEXT[agent]


@pytest.mark.parametrize(
    ("agent", "kept"),
    [
        (AGENT_CLAUDE, ["system.ai.gpt-6-luna", "system.ai.glm-5-3-flash"]),
        (AGENT_CODEX, ["system.ai.gpt-6-luna", "system.ai.glm-5-3-flash"]),
    ],
)
def test_explorers_are_offered_only_cheap_models(monkeypatch, agent, kept):
    _delegating_turn(monkeypatch, agent)
    explorer = {"session_id": "s1", "tool_input": {"agent_type": "explorer", "message": "find X"}}
    assert orchestrator.explorer_route_models(explorer, _CLAUDE_MENU, agent=agent) == kept
    # Owners and reviewers keep the router's full menu.
    for role in ("worker", "reviewer"):
        spawn = {"session_id": "s1", "tool_input": {"agent_type": role, "message": "x"}}
        assert orchestrator.explorer_route_models(spawn, _CLAUDE_MENU, agent=agent) == _CLAUDE_MENU


def test_routes_untyped_codex_spawns_and_reviews_at_the_root_rate_natively(monkeypatch):
    from ucode.smart_routing import codex_routing, routing

    _delegating_turn(monkeypatch, AGENT_CODEX)
    context = orchestrator.active_context(AGENT_CODEX)
    assert 'agent_type "reviewer"' in context
    # An untyped spawn is never refused; it routes like a worker.
    untyped = _tool("spawn_agent", tool_input={"message": "review the PR"})
    assert orchestrator.hook_output(untyped, agent=AGENT_CODEX) is None
    reviewer = {"agent_type": "reviewer", "message": "review the PR"}
    payload = {"session_id": "s1", "tool_input": reviewer}
    assert (
        orchestrator.selective_decline(payload, "system.ai.gpt-6-1-sol", agent=AGENT_CODEX)
        == orchestrator.SELECTIVE_DECLINE_REASON
    )
    # The decline leaves the turn untouched: the root's work and any later spawn run ungated.
    assert orchestrator.hook_output(_tool("exec_command"), agent=AGENT_CODEX) is None
    for later in (reviewer, {"agent_type": "worker", "message": "separate user request"}):
        spawn = _tool("spawn_agent", tool_input=later)
        assert orchestrator.hook_output(spawn, agent=AGENT_CODEX) is None
    cheap = {"session_id": "s1", "tool_input": reviewer}
    assert orchestrator.selective_decline(cheap, "system.ai.gpt-6-luna", agent=AGENT_CODEX) is None
    worker = {"session_id": "s1", "tool_input": {"agent_type": "worker", "message": "fix"}}
    assert (
        orchestrator.selective_decline(worker, "system.ai.gpt-6-1-sol", agent=AGENT_CODEX) is None
    )
    # Codex routing refuses the spawn the same way.
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="system.ai.gpt-6-1-sol"), None),
    )
    spawn = {"session_id": "s1", "tool_name": "spawn_agent", "tool_input": reviewer}
    output = codex_routing.route_pre_tool_use(
        spawn, workspace="https://w", token="t", available_models=["gpt-6-1-sol"]
    )
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(("agent", "field"), [(AGENT_CLAUDE, "prompt"), (AGENT_CODEX, "message")])
def test_orchestrator_off_disables_every_behavior_and_resets_the_turn(monkeypatch, agent, field):
    import json

    _delegating_turn(monkeypatch, agent)
    marker = orchestrator._delegation_marker({"session_id": "s1"})
    assert json.loads(marker.read_text())["delegate"] is True
    # The user turns the orchestrator off mid-turn: every orchestrated path stands down at once.
    current = session_env._read_with_retry(session_env.session_env_path())
    session_env.set_session_environment({**current, "ENABLE_SMART_ROUTER_ORCHESTRATOR": "0"})
    reviewer = {"session_id": "s1", "tool_input": {"agent_type": "reviewer", field: "review it"}}
    expensive = "databricks-claude-opus-5-5" if agent == AGENT_CLAUDE else "system.ai.gpt-6-1-sol"
    assert orchestrator.selective_decline(reviewer, expensive, agent=agent) is None
    owner = {"session_id": "s1", "tool_input": {"subagent_type": "worker", field: "Own it."}}
    assert orchestrator.with_verbatim_brief(owner, agent=agent) is owner
    assert orchestrator.pinned_pick(owner, agent=agent) is None
    for tool in ("Read", "exec_command", "Agent", "spawn_agent"):
        assert orchestrator.hook_output({**_tool(tool), "session_id": "s1"}, agent=agent) is None
    # The next prompt resets the turn even though routing is off, so nothing stale survives.
    assert (
        orchestrator.prompt_route_output(_prompt_payload(), "system.ai.gpt-6-luna", "", agent=agent)
        is None
    )
    assert not marker.exists()
    assert not orchestrator._session_file({"session_id": "s1"}, "task").exists()
    assert not orchestrator._session_file({"session_id": "s1"}, "pick").exists()


def test_native_turn_leaves_spawns_untouched(monkeypatch):
    _feature_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CLAUDE)
    opus = "databricks-claude-opus-5-5"
    orchestrator.prompt_route_output(_prompt_payload(), opus, "", agent=AGENT_CLAUDE)
    reviewer = {"session_id": "s1", "tool_input": {"subagent_type": "reviewer", "prompt": "review"}}
    assert orchestrator.selective_decline(reviewer, opus, agent=AGENT_CLAUDE) is None
    assert orchestrator.with_verbatim_brief(reviewer, agent=AGENT_CLAUDE) is reviewer
    explorer = {"session_id": "s1", "tool_input": {"agent_type": "explorer", "prompt": "find X"}}
    assert (
        orchestrator.explorer_route_models(explorer, _CLAUDE_MENU, agent=AGENT_CLAUDE)
        == _CLAUDE_MENU
    )


def test_task_notification_continues_the_turn_without_rerouting(monkeypatch):
    import json

    _delegating_turn(monkeypatch, AGENT_CLAUDE)
    marker = orchestrator._delegation_marker({"session_id": "s1"})
    before = marker.read_text()
    orchestrator.note_spawn({"session_id": "s1", "tool_use_id": "toolu_owner1"}, agent=AGENT_CLAUDE)
    envelope = (
        "<task-notification>\n<task-id>a1</task-id>\n<tool-use-id>{}</tool-use-id>\n"
        "<output-file>/tmp/x.output</output-file>\n<status>completed</status>\n</task-notification>"
    )
    notice = {**_prompt_payload(), "prompt": envelope.format("toolu_owner1")}
    assert orchestrator.synthetic_prompt(notice)
    # A user cannot trigger the skip: unknown spawn ids, partial or embedded envelopes are requests.
    assert not orchestrator.synthetic_prompt(
        {**notice, "prompt": envelope.format("toolu_typed_by_user")}
    )
    assert not orchestrator.synthetic_prompt({**notice, "prompt": "<task-notification> explain"})
    assert not orchestrator.synthetic_prompt(
        {**notice, "prompt": "see " + envelope.format("toolu_owner1")}
    )
    assert (
        orchestrator.prompt_route_output(notice, "system.ai.gpt-6-luna", "", agent=AGENT_CLAUDE)
        is None
    )
    # The delegating turn's state is untouched, so the hand-off in flight keeps its pin and count.
    assert marker.read_text() == before
    assert json.loads(before)["delegate"] is True


def test_task_notification_never_replaces_the_users_request(monkeypatch):
    _delegating_turn(monkeypatch, AGENT_CLAUDE)
    orchestrator.note_spawn({"session_id": "s1", "tool_use_id": "toolu_owner2"}, agent=AGENT_CLAUDE)
    request = {**_prompt_payload(), "hook_event_name": "UserPromptSubmit"}
    orchestrator.hook_output(request, agent=AGENT_CLAUDE)
    notice = {
        **request,
        "prompt": "<task-notification><task-id>a2</task-id><tool-use-id>toolu_owner2</tool-use-id>"
        "<status>completed</status></task-notification>",
    }
    orchestrator.hook_output(notice, agent=AGENT_CLAUDE)
    owner = {"session_id": "s1", "tool_input": {"subagent_type": "worker", "prompt": "Do it."}}
    briefed = orchestrator.with_verbatim_brief(owner, agent=AGENT_CLAUDE)
    brief = briefed["tool_input"]["prompt"]
    assert "<task-notification>" not in brief
    assert request["prompt"] in brief


def test_codex_child_brief_prompt_continues_the_turn_without_a_second_route(monkeypatch):
    """A spawned child's brief (Codex UserPromptSubmit with agent_id) must not re-route the turn."""
    import json

    from ucode.smart_routing import codex_routing, routing

    _delegating_turn(monkeypatch, AGENT_CODEX)
    marker = orchestrator._delegation_marker({"session_id": "s1"})
    before = marker.read_text()
    calls = []
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *a, **k: calls.append(a) or (None, "unexpected"),
    )
    monkeypatch.setattr(routing, "write_decision_record", lambda *a, **k: None)
    spawn = {
        "session_id": "s1",
        "tool_use_id": "call_owner1",
        "tool_name": "spawn_agent",
        "tool_input": {"agent_type": "worker", "message": "Do the task."},
    }
    out = codex_routing.route_pre_tool_use(
        spawn, workspace="https://w", token="t", available_models=["system.ai.gpt-6-luna"]
    )
    brief = out["hookSpecificOutput"]["updatedInput"]["message"]
    assert calls == []  # the pinned owner spawn routes without a router call
    child = {**CODEX_CHILD_PROMPT_PAYLOAD, "prompt": brief}
    assert (
        orchestrator.prompt_route_output(child, "system.ai.gpt-6-1-sol", "", agent=AGENT_CODEX)
        is None
    )
    assert marker.read_text() == before and json.loads(before)["delegate"] is True
    # The user typing the same text later is a new root turn: it routes and resets the turn.
    repeated = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": brief, "turn_id": "turn-root-2"}
    orchestrator.prompt_route_output(repeated, "system.ai.gpt-6-1-sol", "", agent=AGENT_CODEX)
    assert not marker.exists() or json.loads(marker.read_text()).get("delegate") is not True


def test_late_delegate_decision_reaches_the_root_once(monkeypatch):
    import json

    _async_session(monkeypatch)
    assert orchestrator.async_route_enabled(AGENT_CODEX)
    payload = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the failing test."}
    nonce = orchestrator.begin_async_route(payload)
    # The root's tools see no decision until the worker records it, then exactly one instruction.
    orchestrator.finish_async_route(
        payload, "system.ai.gpt-6-luna", "", agent=AGENT_CODEX, nonce=nonce
    )
    tool = {"session_id": payload["session_id"], "tool_name": "exec_command"}
    out = orchestrator.deliver_route(tool, agent=AGENT_CODEX)
    assert out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    _assert_delegate_context(out["hookSpecificOutput"]["additionalContext"], AGENT_CODEX)
    assert orchestrator.deliver_route(tool, agent=AGENT_CODEX) is None
    # The pin and delegation marker are the synchronous route's, so the owner spawn uses the pick.
    assert (
        orchestrator.pinned_pick(
            {"session_id": payload["session_id"], "tool_input": {"agent_type": "worker"}},
            agent=AGENT_CODEX,
        ).model
        == "system.ai.gpt-6-luna"
    )
    marker = orchestrator._delegation_marker({"session_id": payload["session_id"]})
    assert json.loads(marker.read_text())["delegate"] is True


def test_native_pick_delivers_native_instruction_but_child_gets_none(monkeypatch):
    _async_session(monkeypatch)
    payload = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Review this diff."}
    nonce = orchestrator.begin_async_route({"session_id": "s1", "prompt": "Fix the failing test."})
    orchestrator.finish_async_route(
        payload, "system.ai.gpt-6-1-sol", "", agent=AGENT_CODEX, nonce=nonce
    )
    tool = {"session_id": payload["session_id"], "tool_name": "exec_command"}
    native = orchestrator.deliver_route(tool, agent=AGENT_CODEX)
    assert native["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert orchestrator.native_turn(payload, agent=AGENT_CODEX)
    nonce = orchestrator.begin_async_route({"session_id": "s1", "prompt": "Fix the failing test."})
    orchestrator.finish_async_route(
        payload, "system.ai.gpt-6-luna", "", agent=AGENT_CODEX, nonce=nonce
    )
    child = {**tool, "agent_id": "child-1"}
    assert orchestrator.deliver_route(child, agent=AGENT_CODEX) is None


def test_a_late_worker_waits_on_the_turn_lock_and_never_touches_the_next_turn(monkeypatch):
    import threading

    from ucode.os_compatibility.file_lock_cross_os import (
        acquire_exclusive_file_lock,
        release_file_lock,
    )

    _async_session(monkeypatch)
    payload = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "First request."}
    first = orchestrator.begin_async_route(payload)
    path = orchestrator._route_pending_path()
    lock = path.with_name(path.name + ".lock").open("a", encoding="utf-8")
    acquire_exclusive_file_lock(lock)
    worker = threading.Thread(
        target=orchestrator.finish_async_route,
        args=(payload, "system.ai.gpt-6-luna", ""),
        kwargs={"agent": AGENT_CODEX, "nonce": first},
    )
    try:
        worker.start()
        worker.join(0.3)
        assert worker.is_alive()
        orchestrator._write_session_pending(path, payload, {"nonce": "turn-b", "done": False})
    finally:
        release_file_lock(lock)
        lock.close()
    worker.join(5)
    assert not worker.is_alive()
    assert orchestrator._session_pending(path, payload) == {"nonce": "turn-b", "done": False}
    assert not orchestrator._session_file(payload, "pick").exists()


def test_a_late_worker_never_writes_into_the_next_turn(monkeypatch):
    _async_session(monkeypatch)
    payload = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "First request."}
    first = orchestrator.begin_async_route({"session_id": "s1", "prompt": "Fix the failing test."})
    second = orchestrator.begin_async_route({"session_id": "s1", "prompt": "Fix the failing test."})
    orchestrator.finish_async_route(
        payload, "system.ai.gpt-6-luna", "", agent=AGENT_CODEX, nonce=first
    )
    assert orchestrator.await_route(payload, timeout=0) is None  # the current turn is still pending
    orchestrator.finish_async_route(
        payload, "system.ai.gpt-6-luna", "", agent=AGENT_CODEX, nonce=second
    )
    assert orchestrator.await_route(payload, timeout=0)["done"] is True


def test_a_pending_decision_is_awaited_not_lost(monkeypatch):
    import threading

    _async_session(monkeypatch)
    payload = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the failing test."}
    nonce = orchestrator.begin_async_route({"session_id": "s1", "prompt": "Fix the failing test."})
    timer = threading.Timer(
        0.3,
        orchestrator.finish_async_route,
        args=(payload, "system.ai.gpt-6-luna", ""),
        kwargs={"agent": AGENT_CODEX, "nonce": nonce},
    )
    timer.start()
    tool = {"session_id": payload["session_id"], "tool_name": "exec_command"}
    out = orchestrator.deliver_route(tool, agent=AGENT_CODEX)
    timer.join()
    _assert_delegate_context(out["hookSpecificOutput"]["additionalContext"], AGENT_CODEX)


def test_the_async_route_is_codex_only_and_off_delivers_nothing(monkeypatch):
    _async_session(monkeypatch)
    payload = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the failing test."}
    nonce = orchestrator.begin_async_route({"session_id": "s1", "prompt": "Fix the failing test."})
    orchestrator.finish_async_route(
        payload, "system.ai.gpt-6-luna", "", agent=AGENT_CODEX, nonce=nonce
    )
    current = session_env._read_with_retry(session_env.session_env_path())
    session_env.set_session_environment({**current, "ENABLE_SMART_ROUTER_ORCHESTRATOR": "0"})
    tool = {"session_id": payload["session_id"], "tool_name": "exec_command"}
    assert orchestrator.deliver_route(tool, agent=AGENT_CODEX) is None
    # The detached prompt-time route stays a Codex-only behavior; Claude routes synchronously.
    assert orchestrator.async_route_enabled(AGENT_CODEX)
    assert not orchestrator.async_route_enabled(AGENT_CLAUDE)


def test_begin_async_route_resets_the_previous_turn_under_the_lock(monkeypatch):
    """Blocker: a stale pick from a lost turn must not repin the next one.

    `begin_async_route` owns the reset: the pick file a lost turn left behind is gone
    after the new prompt's marker replaces it.
    """
    import json

    _async_session(monkeypatch)
    payload = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the failing test."}
    pick = orchestrator._session_file(payload, "pick")
    pick.write_text(
        json.dumps({"model": "system.ai.gpt-6-1-sol", "rationale": "old"}), encoding="utf-8"
    )
    nonce = orchestrator.begin_async_route(payload)
    assert nonce and not pick.exists()


def test_a_lost_decision_keeps_the_spawn_native_without_a_router_call(monkeypatch):
    """Blocker: after a lost decision the spawn stays native instead of waiting again
    into a fresh router call that would exceed the spawn hook's own timeout."""

    _async_session(monkeypatch)
    monkeypatch.setattr(orchestrator, "ROUTE_WAIT_SECONDS", 0.1)
    payload = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the failing test."}
    orchestrator.begin_async_route(payload)
    # The wait expires with no recorded decision: the spawn hook must not route.
    lost = orchestrator.discard_route_after_wait(payload)
    assert lost["lost"] is True
    assert lost["instruction"]["hookSpecificOutput"] == {
        "hookEventName": "PreToolUse",
        "additionalContext": orchestrator.NATIVE_TURN_INSTRUCTION,
    }
    assert orchestrator.discard_route_after_wait(payload) is False
    assert orchestrator.route_pending(payload) is False


def test_a_fresh_delegation_delivers_the_owner_contract(monkeypatch):
    """A fresh V2 delegation carries the full workflow and owner-contract instruction."""

    _delegating_turn(monkeypatch, AGENT_CODEX)
    delegated = orchestrator.prompt_route_output(
        {**_prompt_payload(), "session_id": "s2"}, "system.ai.gpt-6-luna", "", agent=AGENT_CODEX
    )
    context = delegated["hookSpecificOutput"]["additionalContext"]
    assert context.startswith(_delegate_context(AGENT_CODEX))
    assert _delivered_skill() in context
    assert FORWARDING_INSTRUCTION in context


def test_a_lost_decision_costs_one_wait_then_the_turn_runs_native(monkeypatch):
    _async_session(monkeypatch)
    monkeypatch.setattr(orchestrator, "ROUTE_WAIT_SECONDS", 0.2)
    orchestrator.begin_async_route({"session_id": "s1", "prompt": "Fix the failing test."})
    tool = {"session_id": CODEX_ROOT_PROMPT_PAYLOAD["session_id"], "tool_name": "exec_command"}
    lost = orchestrator.deliver_route(tool, agent=AGENT_CODEX)  # the one wait
    assert lost["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert not orchestrator.route_pending(tool)  # dropped after the one wait
    # Later calls never poll again: no sleep, no second wait, nothing more delivered.
    polls = []
    monkeypatch.setattr(orchestrator.time, "sleep", lambda seconds: polls.append(seconds))
    assert orchestrator.deliver_route(tool, agent=AGENT_CODEX) is None
    assert polls == []


def test_the_spawn_hook_drops_a_lost_decision_and_keeps_a_done_one(monkeypatch):
    _async_session(monkeypatch)
    monkeypatch.setattr(orchestrator, "ROUTE_WAIT_SECONDS", 0.1)
    payload = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the failing test."}
    orchestrator.begin_async_route(payload)
    if orchestrator.await_route(payload) is None:
        orchestrator.discard_route(payload)
    assert not orchestrator.route_pending(payload)
    nonce = orchestrator.begin_async_route({"session_id": "s1", "prompt": "Fix the failing test."})
    orchestrator.finish_async_route(
        payload, "system.ai.gpt-6-luna", "", agent=AGENT_CODEX, nonce=nonce
    )
    assert orchestrator.await_route(payload) is not None
    assert orchestrator.route_pending(payload)  # the root's deliver hook still gets the instruction


def test_an_off_orchestrator_never_waits(monkeypatch):
    _async_session(monkeypatch)
    monkeypatch.setattr(orchestrator, "ROUTE_WAIT_SECONDS", 5.0)
    orchestrator.begin_async_route({"session_id": "s1", "prompt": "Fix the failing test."})
    current = session_env._read_with_retry(session_env.session_env_path())
    session_env.set_session_environment({**current, "ENABLE_SMART_ROUTER_ORCHESTRATOR": "0"})
    tool = {"session_id": CODEX_ROOT_PROMPT_PAYLOAD["session_id"], "tool_name": "exec_command"}
    polls = []
    monkeypatch.setattr(orchestrator.time, "sleep", lambda seconds: polls.append(seconds))
    assert orchestrator.deliver_route(tool, agent=AGENT_CODEX) is None
    assert polls == []


def test_the_one_owner_note_is_per_turn_codex_guidance_and_never_refuses(monkeypatch):
    """The one-owner note is added to a delegating Codex turn only; a second owner spawn still runs."""
    _delegating_turn(monkeypatch, AGENT_CODEX)
    delegated = orchestrator.prompt_route_output(
        {**_prompt_payload(), "session_id": "s2"}, "system.ai.gpt-6-luna", "", agent=AGENT_CODEX
    )
    note = delegated["hookSpecificOutput"]["additionalContext"]
    assert note.startswith(_delegate_context(AGENT_CODEX))
    assert "fails or leaves the task incomplete" in note and "user asks for parallel" in note
    # The orchestrator skill's exception stays: independent checks and non-overlapping outputs.
    assert "independent check or non-overlapping output" in note
    # Guidance only: the standing session context never carries it.
    assert orchestrator.CODEX_ONE_OWNER_NOTE not in (orchestrator.active_context(AGENT_CODEX) or "")
    # A second owner spawn on the same turn is never refused.
    owner = {"agent_type": "worker", "message": "Do the task."}
    for _ in range(2):
        assert (
            orchestrator.hook_output(_tool("spawn_agent", tool_input=owner), agent=AGENT_CODEX)
            is None
        )
    # Native turns receive the native instruction, not the owner note.
    native = orchestrator.prompt_route_output(
        {**_prompt_payload(), "session_id": "s3"}, "system.ai.gpt-6-1-sol", "", agent=AGENT_CODEX
    )
    assert native["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    # Claude Code never gets the note: it is Codex-only per-turn guidance.
    _delegating_turn(monkeypatch, AGENT_CLAUDE)
    claude = orchestrator.prompt_route_output(
        {**_prompt_payload(), "session_id": "s4"}, "system.ai.gpt-6-luna", "", agent=AGENT_CLAUDE
    )
    assert (
        orchestrator.CODEX_ONE_OWNER_NOTE not in claude["hookSpecificOutput"]["additionalContext"]
    )


def test_an_off_orchestrator_gives_no_note(monkeypatch):
    from ucode.smart_routing import session_env

    _delegating_turn(monkeypatch, AGENT_CODEX)
    current = session_env._read_with_retry(session_env.session_env_path())
    session_env.set_session_environment({**current, "ENABLE_SMART_ROUTER_ORCHESTRATOR": "0"})
    assert (
        orchestrator.prompt_route_output(
            {**_prompt_payload(), "session_id": "s5"}, "system.ai.gpt-6-luna", "", agent=AGENT_CODEX
        )
        is None
    )


def test_the_one_owner_note_rides_on_both_the_sync_and_the_async_delegate_context(monkeypatch):
    """With the async route and the one-owner note, the note reaches a delegating Codex root once on either path."""
    _async_session(monkeypatch)
    payload = {**CODEX_ROOT_PROMPT_PAYLOAD, "prompt": "Fix the failing test."}
    # Synchronous path: the prompt-time delegate context carries the note once.
    sync = orchestrator.prompt_route_output(
        {**payload, "session_id": "sync"}, "system.ai.gpt-6-luna", "", agent=AGENT_CODEX
    )
    assert (
        sync["hookSpecificOutput"]["additionalContext"].count(orchestrator.CODEX_ONE_OWNER_NOTE)
        == 1
    )
    # Async path: the worker records the same context and the root's next tool call gets it once.
    nonce = orchestrator.begin_async_route({"session_id": "s1", "prompt": "Fix the failing test."})
    orchestrator.finish_async_route(
        payload, "system.ai.gpt-6-luna", "", agent=AGENT_CODEX, nonce=nonce
    )
    tool = {"session_id": payload["session_id"], "tool_name": "exec_command"}
    out = orchestrator.deliver_route(tool, agent=AGENT_CODEX)
    context = out["hookSpecificOutput"]["additionalContext"]
    assert context.startswith(orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CODEX])
    assert context.count(orchestrator.CODEX_ONE_OWNER_NOTE) == 1
    assert orchestrator.deliver_route(tool, agent=AGENT_CODEX) is None
    # A native pick delivers the native instruction without the owner note.
    nonce = orchestrator.begin_async_route({"session_id": "s1", "prompt": "Fix the failing test."})
    orchestrator.finish_async_route(
        payload, "system.ai.gpt-6-1-sol", "", agent=AGENT_CODEX, nonce=nonce
    )
    native = orchestrator.deliver_route(tool, agent=AGENT_CODEX)
    assert native["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_an_explorer_with_no_cheap_model_is_pinned_to_the_root(monkeypatch, agent):
    from ucode.smart_routing import codex_routing, v2

    _delegating_turn(monkeypatch, agent)
    root = orchestrator._session_root_model({"session_id": "s1"}, agent)
    over_cap = ["databricks-claude-opus-5-5", "databricks-claude-sonnet-5-5"]
    explorer = {
        "session_id": "s1",
        "tool_name": "Agent" if agent == AGENT_CLAUDE else "spawn_agent",
        "tool_input": {
            "subagent_type" if agent == AGENT_CLAUDE else "agent_type": "explorer",
            "prompt" if agent == AGENT_CLAUDE else "message": "find X",
            "model": "opus",
        },
    }
    assert orchestrator.explorer_route_models(explorer, over_cap, agent=agent) == []
    pick = orchestrator.explorer_root_pick(explorer, [], agent=agent)
    assert pick.model == root
    assert orchestrator.explorer_root_pick(explorer, over_cap, agent=agent) is None
    router = lambda *_a, **_k: pytest.fail("an empty explorer menu makes no router call")  # noqa: E731
    if agent == AGENT_CLAUDE:
        monkeypatch.setattr(v2, "request_claude_routing_decision", router)
        output = v2.route_claude_subagent(
            explorer, workspace="https://x", token="t", available_models=over_cap
        )
        assert output["model"] == root
    else:
        monkeypatch.setattr(codex_routing, "request_routing_decision", router)
        output = codex_routing.route_pre_tool_use(
            explorer, workspace="https://x", token="t", available_models=over_cap
        )
        updated = output["hookSpecificOutput"]["updatedInput"]
        assert updated["model"] == codex_routing.codex_model_id(root)


def test_a_declined_claude_reviewer_is_still_audited(monkeypatch, tmp_path):
    from ucode.smart_routing import claude_routing, routing, session_log, v2

    _delegating_turn(monkeypatch, AGENT_CLAUDE)
    decisions = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(claude_routing, "DECISIONS_PATH", decisions)
    logged = []
    monkeypatch.setattr(session_log, "append_decision", lambda *a, **k: logged.append(a))
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_a, **_k: (routing.RoutingDecision(model="databricks-claude-opus-5-5"), None),
    )
    reviewer = {
        "session_id": "s1",
        "agent_id": "child-1",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "reviewer", "prompt": "review the PR"},
    }
    output = v2.route_claude_subagent(
        reviewer,
        workspace="https://x",
        token="t",
        available_models=["databricks-claude-opus-5-5"],
        audit_decision=True,
    )
    assert output == {"deny": orchestrator.SELECTIVE_DECLINE_REASON}
    record = json.loads(decisions.read_text().splitlines()[-1])
    assert "(declined)" in json.dumps(record)
    assert logged and logged[0][3].rationale.startswith("(declined)")


def test_standing_codex_guidance_promises_the_attachment_only_on_delegated_turns(monkeypatch):
    """A native turn's spawn carries only the root's note, so the standing context
    must not tell the root never to restate the request."""
    _enable_orchestration(monkeypatch, version=config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0)
    context = orchestrator.active_context(AGENT_CODEX)
    assert orchestrator.VERBATIM_BRIEF_GUIDANCE in context
    assert "On any other turn, write the full brief yourself." in context
    spawn = {"session_id": "s1", "tool_input": {"agent_type": "worker", "message": "Own it."}}
    assert orchestrator.with_verbatim_brief(spawn, agent=AGENT_CODEX) is spawn


@pytest.mark.parametrize("event,source", [("SessionStart", "startup"), ("SessionEnd", None)])
def test_codex_lifecycle_removes_only_its_session_state(monkeypatch, tmp_path, event, source):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    own = {"session_id": "old", "hook_event_name": event, "source": source}
    other = {"session_id": "other"}
    own_task = orchestrator._session_file(own, "task-turn")
    other_task = orchestrator._session_file(other, "task-turn")
    own_marker = orchestrator._session_file(own, "turn-native")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    settings = {}
    orchestrator.sync_hooks(settings, agent="codex")
    assert "startup" in settings["hooks"]["SessionStart"][0]["matcher"].split("|")
    for path in (own_task, other_task, own_marker):
        path.write_text("private")
    orchestrator.hook_output(own, agent="codex")
    assert not own_task.exists()
    assert not own_marker.exists()
    assert other_task.exists()



@pytest.mark.parametrize("event", ["prompt", "compact", "resume"])
def test_claude_context_fits_claude_codes_additional_context_limit(
    monkeypatch, tmp_path, answer_delivery, event, record_property
):
    # Over the limit, Claude Code shows the model only a file pointer and a 2K preview.
    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V1)
    marker = (
        orchestrator.session_env_path().parent / orchestrator.claude_answer_delivery.CAPABILITY_FILE
    )
    if answer_delivery:
        marker.touch()
    # Measure the complete delivered output, including its id, at a long install path.
    deep = tmp_path / ("d" * 120) / "skills" / "smart-router-orchestrator"
    # CI may restore a venv containing main's old bundled skill; measure this checkout.
    shipped = Path(__file__).parents[1] / "skills" / skills.SMART_ROUTER_ORCHESTRATOR_SKILL
    deep.mkdir(parents=True)
    (deep / "SKILL.claude.md").write_text(
        (shipped / "SKILL.claude.md").read_text(encoding="utf-8"), encoding="utf-8"
    )
    monkeypatch.setattr(orchestrator, "skill_directory", lambda: deep)
    payload = (
        _prompt_payload()
        if event == "prompt"
        else {"hook_event_name": "SessionStart", "source": event, "session_id": "s1"}
    )
    output = orchestrator.hook_output(payload, agent=AGENT_CLAUDE)
    if event == "resume":
        assert output is None
        output = orchestrator.hook_output(_prompt_payload(), agent=AGENT_CLAUDE)

    context = output["hookSpecificOutput"]["additionalContext"]
    record_property("context_characters", len(context))
    record_property("skill_directory_characters", len(str(deep)))
    assert context.startswith(orchestrator.CONTEXT_ID_PREFIX)
    assert "## Integrate and verify" in context
    assert len(context) <= orchestrator.CLAUDE_ADDITIONAL_CONTEXT_LIMIT
    assert orchestrator.CLAUDE_ADDITIONAL_CONTEXT_LIMIT - len(context) >= 200


def test_claude_context_omits_the_skill_frontmatter(monkeypatch):
    context = _context(monkeypatch, agent=AGENT_CLAUDE, version=config.SUBAGENT_ORCH_V1)

    assert "argument-hint:" not in context
    assert "# Smart Router Orchestrator" in context


def test_bound_owner_contract_extracts_the_hash_bound_marked_form():
    contract = bound_owner_contract({"body": MARKER_SKILL, "sha256": _digest(MARKER_SKILL)})

    assert contract is not None
    inner = (
        MARKER_SKILL.split(CONTRACT_MARKER, 1)[1]
        .split("<!-- DELEGATED_OWNER_CONTRACT_END -->", 1)[0]
        .strip()
    )
    digest = hashlib.sha256(inner.encode()).hexdigest()
    assert contract == (
        f'<delegated_owner_contract sha256="{digest}">\n{inner}\n</delegated_owner_contract>'
    )


def test_bound_owner_contract_requires_the_complete_hash_bound_skill():
    with pytest.raises(ValueError, match="hash-bound"):
        bound_owner_contract({"body": MARKER_SKILL, "sha256": "wrong"})
    broken = MARKER_SKILL.replace("DELEGATED_OWNER_CONTRACT_END", "DELEGATED_OWNER_CONTRACT_CLOSE")
    with pytest.raises(ValueError, match="ordered pair"):
        bound_owner_contract({"body": broken, "sha256": _digest(broken)})
    empty = MARKER_SKILL.replace(
        "Every delegated owner executes its task through verified completion.", ""
    )
    with pytest.raises(ValueError, match="empty"):
        bound_owner_contract({"body": empty, "sha256": _digest(empty)})


def test_bound_owner_contract_skips_skills_without_contract_markers():
    assert (
        bound_owner_contract({"body": NO_MARKER_SKILL, "sha256": _digest(NO_MARKER_SKILL)}) is None
    )


def test_shipped_skill_carries_at_most_one_intact_owner_contract():
    if CONTRACT_MARKER in SHIPPED_SKILL:
        assert (
            bound_owner_contract({"body": SHIPPED_SKILL, "sha256": _digest(SHIPPED_SKILL)})
            is not None
        )
    else:
        assert "<!-- DELEGATED_OWNER_CONTRACT_END -->" not in SHIPPED_SKILL


def test_shipped_codex_skill_closes_only_running_children():
    normalized = " ".join(SHIPPED_SKILL.split())
    assert "Close only a child that is still running and must be stopped" in normalized
    assert "a child whose result has returned needs no close call" in normalized


def test_codex_orchestrator_leaves_the_spawn_model_to_routing():
    # A spawn that names a model is not routed, so the guidance must tell the leader to omit it.
    normalized = " ".join(SHIPPED_SKILL.split())
    assert "omit `model` on initial native `spawn_agent` calls" in normalized


def _tool(name: str, **extra) -> dict:
    return {"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": name, **extra}


# The measured per-token rates the price rules were tuned on, written to a launch-shaped
# cache file so the orchestrator reads them the way it reads UG's live rate cache.
_MEASURED_PRICES = {
    "claude-haiku-5-5": {
        "cache_read": "0.01",
        "cache_write_5m": "0.125",
        "input": "0.1",
        "output": "0.5",
    },
    "claude-opus-5-5": {
        "cache_read": "0.2",
        "cache_write_5m": "5.0",
        "input": "4.0",
        "output": "20.0",
    },
    "claude-sonnet-5-5": {
        "cache_read": "0.1",
        "cache_write_5m": "2.5",
        "input": "2.0",
        "output": "10.0",
    },
    "glm-5-3": {"cache_read": "0.26", "cache_write_5m": "1.4", "input": "1.4", "output": "4.4"},
    "glm-5-3-flash": {
        "cache_read": "0.03",
        "cache_write_5m": "0.15",
        "input": "0.15",
        "output": "0.5",
    },
    "gpt-6-1-sol": {
        "cache_read": "0.1",
        "cache_write_5m": "2.5",
        "input": "2.0",
        "output": "10.0",
    },
    "gpt-6-1-terra": {
        "cache_read": "0.05",
        "cache_write_5m": "1.25",
        "input": "1.0",
        "output": "5.0",
    },
    "gpt-6-2-astra": {
        "cache_read": "0.4",
        "cache_write_5m": "10.0",
        "input": "8.0",
        "output": "40.0",
    },
    "gpt-6-2-sol": {
        "cache_read": "0.1",
        "cache_write_5m": "2.5",
        "input": "2.0",
        "output": "10.0",
    },
    "gpt-6-astra": {
        "cache_read": "1.0",
        "cache_write_5m": "12.5",
        "input": "10.0",
        "output": "50.0",
    },
    "gpt-6-luna": {
        "cache_read": "0.01",
        "cache_write_5m": "0.125",
        "input": "0.1",
        "output": "0.5",
    },
    "kimi-k3-1-pro": {
        "cache_read": "0.05",
        "cache_write_5m": "1.25",
        "input": "1.0",
        "output": "5.0",
    },
}


def _write_launch_price_cache(monkeypatch) -> Path:
    """Write the measured rates as a live price cache and point the launch env at it."""
    from ucode.smart_routing import pricing

    prices = {
        key: price
        for key, raw in _MEASURED_PRICES.items()
        if (price := pricing.load_price(raw)) is not None
    }
    cache = session_env.session_env_path().parent / "model-prices-launch-test.json"
    pricing.write_price_cache(cache, prices)
    monkeypatch.setenv(SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR, str(cache))
    return cache


def test_hook_main_fails_open_on_a_malformed_payload(monkeypatch, capsys):
    _feature_on(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["orchestrator", "--agent", "claude"])
    for raw in (
        '{"hook_event_name": "PreToolUse", "tool_name": 7, "tool_input": {"a": [1, 2]}}',
        "[1]",
        "{",
    ):
        monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
        orchestrator.main()
        assert capsys.readouterr().out == ""
    monkeypatch.setattr(orchestrator, "hook_output", lambda *a, **k: 1 / 0)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"hook_event_name": "PreToolUse"}'))
    orchestrator.main()
    assert capsys.readouterr().out == ""



@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_model_switch_record_updates_only_its_session_root(monkeypatch, agent):
    _feature_on(monkeypatch)
    _priced_root(monkeypatch, agent)
    payload = {"session_id": "switched"}
    other = {"session_id": "other"}
    old_root, _prices = orchestrator._orchestrator_context(other, agent)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(
        sys, "argv", ["orchestrator", "--agent", agent, "--record-root-model", "new-root"]
    )

    orchestrator.main()

    assert orchestrator._orchestrator_context(payload, agent)[0] == "new-root"
    assert orchestrator._orchestrator_context(other, agent)[0] == old_root
def test_registers_exactly_the_shipped_roles(monkeypatch, tmp_path):
    from ucode.smart_routing import v2

    _feature_on(monkeypatch)
    v2._write_routed_claude_plugin(tmp_path)
    agents = sorted((tmp_path / "agents").glob("*.md"))
    assert agents
    assert [path.stem for path in agents] == sorted(
        path.stem for path in (orchestrator.skill_directory() / "agents").glob("*.md")
    )
    for path in agents:
        assert (
            path.read_bytes()
            == (orchestrator.skill_directory() / "agents" / path.name).read_bytes()
        )
