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


def _feature_on(monkeypatch) -> None:
    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V2)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")


def _priced_root(monkeypatch, agent: str) -> None:
    root = "databricks-claude-opus-5-5" if agent == AGENT_CLAUDE else "system.ai.gpt-6-2-sol"
    monkeypatch.setenv(SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, root)
    _write_launch_price_cache(monkeypatch)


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


# --- Prompt-time route (hook path) ---


def _route_payload(session: str = "route-s1") -> dict:
    return {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session,
        "turn_id": "turn-1",
        "prompt_id": "prompt-1",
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
    for name in (*orchestrator.BRIEF_ATTACHMENT_FLAGS, "ENABLE_SMART_ROUTER_AUTO_MODE"):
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


def test_authenticated_inspection_preserves_the_delegated_turn(monkeypatch):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    payload = _route_payload("inspection-owner")
    orchestrator.prompt_route_output(
        payload, "databricks-glm-5-3-flash", "delegate", agent=AGENT_CLAUDE
    )
    paths = [orchestrator._session_file(payload, kind) for kind in ("task", "pick", "delegated")]
    before = [path.read_bytes() for path in paths]
    inspection = "Inspect these existing agents once."
    monkeypatch.setenv("UCODE_CLAUDE_INSPECTION_TEXT", inspection)
    event = {**payload, "source": "system", "prompt": inspection, "prompt_id": "inspection"}
    assert orchestrator.prompt_route_output(event, None, "", agent=AGENT_CLAUDE) is None
    assert [path.read_bytes() for path in paths] == before
    assert not orchestrator.synthetic_prompt({**event, "source": "user"})
    assert not orchestrator.synthetic_prompt({**event, "prompt": "different inspection"})


def test_codex_session_end_removes_its_task_files_only(monkeypatch):
    _routed_session(monkeypatch, AGENT_CODEX)
    own = _route_payload("codex-end-own")
    other = _route_payload("codex-end-other")
    for payload in (own, other):
        orchestrator.prompt_route_output(
            payload, "databricks-glm-5-3-flash", "delegate", agent=AGENT_CODEX
        )
    own_task = orchestrator._codex_task_file(own)
    other_task = orchestrator._codex_task_file(other)
    assert own_task.is_file() and other_task.is_file()
    orchestrator._write_turn_path(own, agent=AGENT_CODEX, native=True)
    orchestrator._write_turn_path(other, agent=AGENT_CODEX, native=True)
    assert orchestrator.native_turn(own, agent=AGENT_CODEX)
    assert orchestrator.native_turn(other, agent=AGENT_CODEX)
    settings = {}
    orchestrator.sync_hooks(settings, agent=AGENT_CODEX)
    assert settings["hooks"]["SessionEnd"]
    orchestrator.hook_output(
        {"session_id": own["session_id"], "hook_event_name": "SessionEnd"}, agent=AGENT_CODEX
    )
    assert not own_task.exists()
    assert other_task.is_file()
    assert not orchestrator.native_turn(own, agent=AGENT_CODEX)
    assert orchestrator.native_turn(other, agent=AGENT_CODEX)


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

    def no_second_route(*_args, **_kwargs):
        raise AssertionError("the prompt-pinned owner must not be routed again")

    monkeypatch.setattr(codex_routing, "request_routing_decision", no_second_route)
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
    assert output["hookSpecificOutput"]["updatedInput"]["model"] == "databricks-glm-5-3-flash"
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
    new_task = orchestrator._codex_task_file(current)
    written, release = threading.Event(), threading.Event()
    real_replace = orchestrator.replace_file

    def hold_after_task_publication(source, destination):
        real_replace(source, destination)
        if destination == new_task:
            written.set()
            assert release.wait(5)

    monkeypatch.setattr(orchestrator, "replace_file", hold_after_task_publication)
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


def test_resumed_codex_clears_stale_root_while_orchestration_is_off(monkeypatch):
    from ucode.smart_routing import codex_interposer

    _feature_on(monkeypatch)
    payload = {"session_id": "resumed-root-off"}
    launch_root = "system.ai.gpt-6-2-sol"
    monkeypatch.setenv(SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, launch_root)
    assert orchestrator.record_session_root_model(payload, "system.ai.glm-5.3", agent=AGENT_CODEX)
    assert session_env.set_session_environment({"ENABLE_SMART_ROUTER_ORCHESTRATOR": "0"})
    session = codex_interposer._Session(target_model=None, log=lambda _message: None)
    session.on_tui_frame(
        json.dumps(
            {
                "method": "turn/start",
                "params": {"threadId": payload["session_id"], "model": launch_root, "input": ""},
            }
        )
    )
    assert session_env.set_session_environment({"ENABLE_SMART_ROUTER_ORCHESTRATOR": "1"})
    assert orchestrator._session_root_model(payload, AGENT_CODEX) == launch_root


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

    assert orchestrator.settle_route(first) is None
    assert orchestrator.route_lost(first)
    assert orchestrator.native_turn(first, agent=AGENT_CODEX)
    compact = {**first, "hook_event_name": "SessionStart", "source": "compact"}
    assert (
        orchestrator.NATIVE_TURN_INSTRUCTION
        in orchestrator.hook_output(compact, agent=AGENT_CODEX)["hookSpecificOutput"][
            "additionalContext"
        ]
    )
    # The root also hears the native turn on its next tool call: without it the root
    # keeps the standing delegation guidance and spawns against a native marker. The
    # instruction rides for the turn's remaining tool calls; the next prompt's begin
    # clears the lost marker with the turn.
    delivered = orchestrator.deliver_route(first, agent=AGENT_CODEX)
    assert (
        delivered["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    )
    assert (
        orchestrator.deliver_route(first, agent=AGENT_CODEX)["hookSpecificOutput"][
            "additionalContext"
        ]
        == orchestrator.NATIVE_TURN_INSTRUCTION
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


def test_discard_wait_preserves_the_finished_decision_for_settle(monkeypatch):
    _routed_session(monkeypatch, AGENT_CODEX)
    payload = _route_payload("wait-preserves-completed")
    nonce = orchestrator.begin_async_route(payload)
    orchestrator.finish_async_route(
        payload, "databricks-glm-5-3-flash", "delegate", agent=AGENT_CODEX, nonce=nonce
    )
    assert orchestrator.discard_route_after_wait(payload) is True
    assert orchestrator.route_pending(payload)
    decision = orchestrator.settle_route(payload)
    assert decision["done"] is True
    assert decision["context"].startswith(orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CODEX])
    assert not orchestrator.route_pending(payload)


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


def test_await_route_does_not_return_a_newer_turns_decision(monkeypatch):
    _routed_session(monkeypatch, AGENT_CODEX)
    payload = _route_payload("await-newer")
    orchestrator.begin_async_route(payload)

    def next_turn(_delay):
        nonce = orchestrator.begin_async_route(payload)
        orchestrator.finish_async_route(
            payload, "databricks-glm-5-3-flash", "new", agent=AGENT_CODEX, nonce=nonce
        )

    monkeypatch.setattr(orchestrator.time, "sleep", next_turn)
    assert orchestrator.await_route(payload, timeout=1) is None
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


def test_spawn_brief_command_composes_the_current_user_request(monkeypatch, tmp_path, capsys):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    payload = _route_payload("shared-spawn")
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        json.dumps({"type": "user", "message": {"content": payload["prompt"]}}) + "\n"
    )
    payload["transcript_path"] = str(transcript)
    orchestrator.prompt_route_output(
        payload, "databricks-glm-5-3-flash", "delegate", agent=AGENT_CLAUDE
    )
    spawn = _owner_spawn(payload, AGENT_CLAUDE)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(spawn)))
    monkeypatch.setattr(
        sys, "argv", ["orchestrator", "--agent", AGENT_CLAUDE, "--attach-verbatim-brief"]
    )
    orchestrator.main()
    assert (
        json.loads(capsys.readouterr().out)["prompt"] == "fix the parser\n\nParent note: implement"
    )


def test_spawn_brief_command_defers_to_installed_skill(monkeypatch, capsys):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    payload = _route_payload("skill-owner")
    orchestrator.prompt_route_output(
        payload, "databricks-glm-5-3-flash", "delegate", agent=AGENT_CLAUDE
    )
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_owner_spawn(payload, AGENT_CLAUDE))))
    monkeypatch.setattr(
        sys, "argv", ["orchestrator", "--agent", AGENT_CLAUDE, "--attach-verbatim-brief"]
    )
    orchestrator.main()
    assert json.loads(capsys.readouterr().out) == {"skip": True}


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_reviewer_owner_reuses_prompt_pick(monkeypatch, agent):
    _routed_session(monkeypatch, agent)
    payload = _route_payload("review-owner")
    orchestrator.prompt_route_output(payload, "databricks-glm-5-3-flash", "review", agent=agent)
    spawn = _owner_spawn(payload, agent)
    field = "subagent_type" if agent == AGENT_CLAUDE else "agent_type"
    spawn["tool_input"][field] = "ug-smart-router:reviewer" if agent == AGENT_CLAUDE else "reviewer"
    decision = orchestrator.pinned_pick(spawn, agent=agent)
    assert decision is not None
    assert decision.model == "databricks-glm-5-3-flash"


def test_claude_auto_asks_the_root_for_the_full_reviewed_brief(monkeypatch):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_AUTO_MODE", "1")
    output = orchestrator.prompt_route_output(
        _route_payload("auto-full-brief"),
        "databricks-glm-5-3-flash",
        "delegate",
        agent=AGENT_CLAUDE,
    )
    assert output["hookSpecificOutput"]["additionalContext"].startswith(
        orchestrator.PROMPT_FULL_BRIEF_CONTEXT[AGENT_CLAUDE]
    )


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
    assert not orchestrator.native_turn(
        {"hook_event_name": "UserPromptSubmit", "prompt": "fix the parser"}, agent=AGENT_CLAUDE
    )
    assert not orchestrator.native_turn({}, agent=AGENT_CLAUDE)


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
    # The mod reads per-prompt markers beside the session controls.
    _routed_session(monkeypatch, AGENT_CLAUDE)
    payload = _route_payload("claude-marker-s1")
    orchestrator.prompt_route_output(payload, "databricks-claude-opus-5-5", "r", agent=AGENT_CLAUDE)
    marker = orchestrator._turn_marker(payload, AGENT_CLAUDE)
    (path,) = marker.parent.glob(f"{marker.name}-*")
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["session_id"] == payload["session_id"]
    assert isinstance(record["written_at_ms"], (int, float))
    assert orchestrator.native_turn(payload, agent=AGENT_CLAUDE) is True
    orchestrator.hook_output(
        {**payload, "hook_event_name": "SessionStart", "source": "resume"}, agent=AGENT_CLAUDE
    )
    assert not path.exists()


def test_claude_prompt_without_session_does_not_publish_native_marker(monkeypatch):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    payload = {**_route_payload("missing-session"), "session_id": None}
    output = orchestrator.prompt_route_output(
        payload, "databricks-claude-opus-5-5", "native", agent=AGENT_CLAUDE
    )
    assert output["hookSpecificOutput"]["additionalContext"] == orchestrator.NATIVE_TURN_INSTRUCTION
    assert not orchestrator.native_turn(payload, agent=AGENT_CLAUDE)


def test_a_queued_delegate_does_not_remove_the_active_native_marker(monkeypatch):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    first = _route_payload("queued-native")
    second = {**first, "turn_id": "turn-2", "prompt_id": "prompt-2", "prompt": "next request"}
    orchestrator._write_turn_path(first, agent=AGENT_CLAUDE, native=True)
    assert orchestrator.native_turn(first, agent=AGENT_CLAUDE)
    orchestrator._write_turn_path(second, agent=AGENT_CLAUDE, native=False)
    assert orchestrator.native_turn(first, agent=AGENT_CLAUDE)
    assert not orchestrator.native_turn(second, agent=AGENT_CLAUDE)


def test_corrupt_native_marker_does_not_activate(monkeypatch):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    payload = _route_payload("corrupt-native")
    prefix = orchestrator._turn_marker(payload, AGENT_CLAUDE)
    prefix.with_name(f"{prefix.name}-1001").write_text("invalid JSON", encoding="utf-8")
    assert not orchestrator.native_turn(payload, agent=AGENT_CLAUDE)


def test_native_marker_cleanup_preserves_a_queued_turn_and_another_session(monkeypatch):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    first = _route_payload("cleanup-a")
    second = {**first, "turn_id": "turn-2", "prompt_id": "prompt-2"}
    other = _route_payload("cleanup-b")
    monkeypatch.setattr(orchestrator.time, "time_ns", lambda: 1_001_000_000)
    orchestrator._write_turn_path(first, agent=AGENT_CLAUDE, native=True)
    monkeypatch.setattr(orchestrator.time, "time_ns", lambda: 2_001_000_000)
    orchestrator._write_turn_path(second, agent=AGENT_CLAUDE, native=True)
    orchestrator._write_turn_path(other, agent=AGENT_CLAUDE, native=True)
    orchestrator.cleanup_native_markers(first, before_ms=2000)
    assert not orchestrator.native_turn(first, agent=AGENT_CLAUDE)
    assert orchestrator.native_turn(second, agent=AGENT_CLAUDE)
    assert orchestrator.native_turn(other, agent=AGENT_CLAUDE)


def test_new_prompt_claim_clears_the_previous_native_turn_marker(monkeypatch):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    first = _route_payload("claude-new-turn")
    assert orchestrator.prompt_route_claim(first, agent=AGENT_CLAUDE)
    orchestrator.prompt_route_output(first, "databricks-claude-opus-5-5", "r", agent=AGENT_CLAUDE)
    assert orchestrator.native_turn(first, agent=AGENT_CLAUDE)
    assert not orchestrator.prompt_route_claim(first, agent=AGENT_CLAUDE)
    assert orchestrator.native_turn(first, agent=AGENT_CLAUDE)

    second = {**first, "turn_id": "turn-2", "prompt_id": "prompt-2", "prompt": "next request"}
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
    assert not orchestrator.native_turn(payload, agent=AGENT_CLAUDE)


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


def test_compaction_window_writer_keeps_sessions_separate(monkeypatch):
    _feature_on(monkeypatch)

    def record(session):
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps({"session_id": session, "started_at_ms": 1000, "ends_before_ms": None})
            ),
        )
        monkeypatch.setattr(
            sys, "argv", ["orchestrator", "--agent", AGENT_CLAUDE, "--record-native-window"]
        )
        orchestrator.main()

    record("one")
    record("two")
    for session in ("one", "two"):
        payload = {"session_id": session, "prompt_id": "p1"}
        monkeypatch.setattr(orchestrator.time, "time_ns", lambda: 1_001_000_000)
        orchestrator._write_turn_path(payload, agent=AGENT_CLAUDE, native=True)
        assert orchestrator.native_turn(
            {"session_id": session, "source": "compact"}, agent=AGENT_CLAUDE
        )
    orchestrator.hook_output(
        {"session_id": "one", "hook_event_name": "SessionEnd"}, agent=AGENT_CLAUDE
    )
    assert not orchestrator.native_turn(
        {"session_id": "one", "source": "compact"}, agent=AGENT_CLAUDE
    )
    assert orchestrator.native_turn({"session_id": "two", "source": "compact"}, agent=AGENT_CLAUDE)


@pytest.mark.parametrize("owner,removed", [("end-own", True), ("other", False)])
def test_session_end_clears_only_its_own_native_window(monkeypatch, owner, removed):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    owner_payload = {"session_id": owner, "started_at_ms": 1000, "ends_before_ms": None}
    orchestrator.record_native_window(owner_payload)
    window = orchestrator._session_file(owner_payload, "native-window")
    orchestrator.hook_output(
        {"session_id": "end-own", "hook_event_name": "SessionEnd"}, agent=AGENT_CLAUDE
    )
    assert window.exists() is not removed


def test_session_end_removes_claims_and_held_state_only_for_that_session(monkeypatch):
    _routed_session(monkeypatch, AGENT_CLAUDE)
    own = _route_payload("end-own")
    other = _route_payload("end-other")
    for payload in (own, other):
        assert orchestrator.prompt_route_claim(payload, agent=AGENT_CLAUDE)
        orchestrator.record_held_prompt_pick(payload, "databricks-glm-5-3-flash")
        orchestrator.allow_prompt_route_replay(payload)
    directory = orchestrator.session_env_path().parent
    own_suffix = orchestrator._session_digest(own)
    other_suffix = orchestrator._session_digest(other)
    other_files = {path.name for path in directory.glob(f"orchestrator-prompt-*-{other_suffix}")}
    assert other_files
    orchestrator.hook_output({**own, "hook_event_name": "SessionEnd"}, agent=AGENT_CLAUDE)
    assert not list(directory.glob(f"orchestrator-prompt-*-{own_suffix}"))
    assert {
        path.name for path in directory.glob(f"orchestrator-prompt-*-{other_suffix}")
    } == other_files
    assert orchestrator.held_prompt_pick(own) is None
    assert orchestrator.held_prompt_pick(other) == "databricks-glm-5-3-flash"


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


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_compaction_inside_a_native_turn_redelivers_the_turn_instruction(monkeypatch, agent):
    _feature_on(monkeypatch)
    compact = {
        "hook_event_name": "SessionStart",
        "source": "compact",
        "session_id": "compact-s1",
        "prompt_id": "p1",
    }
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


def test_compaction_without_prompt_id_keeps_a_valid_context(monkeypatch):
    _feature_on(monkeypatch)
    active = {"session_id": "compact-no-id", "prompt_id": "p1"}
    orchestrator._write_turn_path(active, agent=AGENT_CLAUDE, native=True)
    marker = orchestrator._turn_marker(active, AGENT_CLAUDE)
    (path,) = marker.parent.glob(f"{marker.name}-*")
    written = json.loads(path.read_text(encoding="utf-8"))["written_at_ms"]
    orchestrator.record_native_window(
        {"session_id": active["session_id"], "started_at_ms": written - 1, "ends_before_ms": None}
    )
    compact = {
        "hook_event_name": "SessionStart",
        "source": "compact",
        "session_id": "compact-no-id",
    }
    output = orchestrator.hook_output(compact, agent=AGENT_CLAUDE)
    assert orchestrator.NATIVE_TURN_INSTRUCTION in output["hookSpecificOutput"]["additionalContext"]
    assert orchestrator.native_turn(active, agent=AGENT_CLAUDE)


def test_compaction_window_excludes_queued_and_other_session_markers(monkeypatch):
    _feature_on(monkeypatch)
    active = {"session_id": "compact-window", "prompt_id": "first"}
    queued = {**active, "prompt_id": "second"}
    other = {"session_id": "compact-other", "prompt_id": "other"}
    monkeypatch.setattr(orchestrator.time, "time_ns", lambda: 1_001_000_000)
    orchestrator._write_turn_path(active, agent=AGENT_CLAUDE, native=True)
    orchestrator._write_turn_path(other, agent=AGENT_CLAUDE, native=True)
    monkeypatch.setattr(orchestrator.time, "time_ns", lambda: 2_001_000_000)
    orchestrator._write_turn_path(queued, agent=AGENT_CLAUDE, native=True)
    orchestrator.record_native_window(
        {"session_id": active["session_id"], "started_at_ms": 1000, "ends_before_ms": 2000}
    )
    compact = {
        "session_id": active["session_id"],
        "hook_event_name": "SessionStart",
        "source": "compact",
    }
    assert orchestrator.native_turn(compact, agent=AGENT_CLAUDE)
    orchestrator._write_turn_path(active, agent=AGENT_CLAUDE, native=False)
    assert not orchestrator.native_turn(compact, agent=AGENT_CLAUDE)
    assert orchestrator.native_turn(queued, agent=AGENT_CLAUDE)
    assert orchestrator.native_turn(other, agent=AGENT_CLAUDE)


def test_compaction_inside_a_native_turn_keeps_the_caller_agents_workflow(monkeypatch):
    # The caller's own agents own this session, so their step-aside context survives a
    # compaction inside a native turn; the compact delegation workflow would re-teach
    # delegation over the caller's protocol. caller_agents_active's transcript scan has
    # its own suite, so the interaction pins only this branch with the signal forced on.
    _feature_on(monkeypatch)
    compact = {
        "hook_event_name": "SessionStart",
        "source": "compact",
        "session_id": "compact-s2",
        "prompt_id": "p2",
    }
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda payload: True)
    orchestrator._write_turn_path(compact, agent=AGENT_CLAUDE, native=True)

    output = orchestrator.hook_output(compact, agent=AGENT_CLAUDE)

    context = output["hookSpecificOutput"]["additionalContext"]
    assert orchestrator.CALLER_AGENTS_CONTEXT in context
    assert orchestrator.NATIVE_TURN_INSTRUCTION not in context
    assert orchestrator.COMPACT_WORKFLOW not in context
