"""Offline tests for the hook-delivered Codex orchestration owner contract."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest

from tests.conftest import _MEASURED_PRICES, _write_launch_price_cache
from ucode import cli, skills
from ucode.constants import (
    AGENT_CLAUDE,
    AGENT_CODEX,
    SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
    SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR,
    SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR,
    SMART_ROUTING_ENV_KEYS,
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


def test_claude_context_over_the_limit_points_to_the_skill_instead_of_being_cut(
    monkeypatch, tmp_path, caplog
):
    # Claude Code would cut an over-limit context to a 2K preview of the workflow's opening.
    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V1)
    skill = tmp_path / "skills" / "smart-router-orchestrator"
    skill.mkdir(parents=True)
    oversized = "# Orchestration\n\n" + "Delegate the complete outcome to one owner.\n" * 300
    (skill / "SKILL.claude.md").write_text(oversized, encoding="utf-8")
    monkeypatch.setattr(orchestrator, "skill_directory", lambda: skill)

    with caplog.at_level("ERROR", logger=orchestrator.__name__):
        output = orchestrator.hook_output(_prompt_payload(), agent=AGENT_CLAUDE)

    context = output["hookSpecificOutput"]["additionalContext"]
    assert len(context) <= orchestrator.CLAUDE_ADDITIONAL_CONTEXT_LIMIT
    assert context.startswith(orchestrator.CONTEXT_ID_PREFIX)
    assert str(skill / "SKILL.claude.md") in context
    assert orchestrator.CLAUDE_AGENT_DESCRIPTION in context
    assert "Delegate the complete outcome" not in context
    assert [record.levelname for record in caplog.records] == ["ERROR"]

    # Once the pointer is in the transcript, the next prompt gets a reminder and logs nothing.
    transcript = tmp_path / "transcript.jsonl"
    entries = [
        {
            "type": "attachment",
            "attachment": {
                "type": "hook_additional_context",
                "hookEvent": "UserPromptSubmit",
                "content": [context],
            },
        },
        {"type": "assistant", "message": {"content": []}},
    ]
    parent = None
    with transcript.open("w", encoding="utf-8") as file:
        for index, entry in enumerate(entries):
            file.write(json.dumps({"parentUuid": parent, **entry, "uuid": f"e{index}"}) + "\n")
            parent = f"e{index}"
    caplog.clear()
    with caplog.at_level("ERROR", logger=orchestrator.__name__):
        reminded = orchestrator.hook_output(
            {**_prompt_payload(), "transcript_path": str(transcript)}, agent=AGENT_CLAUDE
        )
    assert reminded["hookSpecificOutput"]["additionalContext"].startswith(
        orchestrator.REMINDER_ID_PREFIX
    )
    assert not caplog.records

    # An edit that keeps the workflow's length still changes what the root must read.
    (skill / "SKILL.claude.md").write_text(oversized.replace("Delegate", "Delegatx"), "utf-8")
    edited = orchestrator.hook_output(_prompt_payload(), agent=AGENT_CLAUDE)
    assert edited["hookSpecificOutput"]["additionalContext"] != context


def test_fit_claude_context_swaps_the_workflow_only_over_the_cap(monkeypatch, tmp_path, caplog):
    skill = tmp_path / "skill"
    skill.mkdir()
    workflow = "Delegate the complete outcome to one owner.\n" * 5
    (skill / "SKILL.claude.md").write_text(workflow, encoding="utf-8")
    monkeypatch.setattr(orchestrator, "skill_directory", lambda: skill)
    limit = orchestrator.CLAUDE_ADDITIONAL_CONTEXT_LIMIT
    at_cap = workflow + "x" * (limit - len(workflow))

    assert orchestrator.fit_claude_context(at_cap) == at_cap
    for over in (
        orchestrator.fit_claude_context(at_cap + "x"),
        orchestrator.fit_claude_context(at_cap, reserve=1),
    ):
        assert workflow not in over
        assert str(skill / "SKILL.claude.md") in over
    with caplog.at_level("ERROR", logger=orchestrator.__name__):
        orchestrator.log_oversized_context(
            at_cap + "x", orchestrator.fit_claude_context(at_cap + "x")
        )
    assert str(limit + 1) in caplog.text
    # A workflow edited since the context was built is not in it, so nothing is swapped or logged.
    stale = "y" * (limit + 1)
    assert orchestrator.fit_claude_context(stale) == stale
    (skill / "SKILL.claude.md").write_text("", encoding="utf-8")
    assert orchestrator.fit_claude_context(stale) == stale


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


def test_shipped_codex_skill_closes_running_and_unneeded_returned_children():
    normalized = " ".join(SHIPPED_SKILL.split())
    assert "still running" in normalized
    assert "returned child you will not follow up with" in normalized
    assert "spawn another agent" in normalized
    assert "needs no close call" in normalized


def test_codex_orchestrator_leaves_the_spawn_model_to_routing():
    # A spawn that names a model is not routed, so the guidance must tell the leader to omit it.
    normalized = " ".join(SHIPPED_SKILL.split())
    assert "omit `model` on initial native `spawn_agent` calls" in normalized


def _tool(name: str, **extra) -> dict:
    return {"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": name, **extra}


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
    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V3)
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


def _prompt_routing_on(monkeypatch) -> None:
    """A V2 launch with prompt routing and the orchestrator enabled."""
    _enable_orchestration(monkeypatch, version=config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V1)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")


def _routing_launch(agent: str) -> dict:
    models = ["databricks-claude-haiku-5-5", "databricks-claude-opus-5-5"]
    if agent == AGENT_CODEX:
        models = ["system.ai.glm-5-3-flash", "system.ai.gpt-6-2-sol"]
    return {
        "host": "https://routing-test",
        "profile": None,
        "use_pat": False,
        "provider": None,
        "models": models,
    }


def _assert_standing(output, payload, *, agent):
    """The output is the standing answer: real, equal to main's, not a route verdict.

    A Claude root answers exactly what the hook says with no routing context,
    carrying its delivery id. A Codex root whose route failed keeps the plain
    standing guidance — the unrouted forced-delegation instruction belongs to
    the unrouted paths, whose own tests assert it.
    """
    assert output is not None
    # Both agents answer exactly the standing hook: a wrong Codex fallback
    # fails here, not only on a missing marker.
    assert output == orchestrator.hook_output(payload, agent=agent)
    if agent == AGENT_CLAUDE:
        assert orchestrator.CONTEXT_ID_PREFIX in output["hookSpecificOutput"]["additionalContext"]
    additional = output["hookSpecificOutput"]["additionalContext"]
    assert orchestrator.NATIVE_TURN_INSTRUCTION not in additional
    assert orchestrator.NATIVE_TURN_INSTRUCTION_PROMPT_ROUTE not in additional
    # The standing marker: Claude's delivery id, Codex's condensed root guidance.
    marker = (
        orchestrator.CONTEXT_ID_PREFIX
        if agent == AGENT_CLAUDE
        else orchestrator.THIN_ROOT_GUIDANCE.split(":")[0]
    )
    assert marker in additional


def _routed_pick(agent: str) -> str:
    return "databricks-claude-haiku-5-5" if agent == AGENT_CLAUDE else "system.ai.glm-5-3-flash"


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_prompt_routed_through_the_module_hook(monkeypatch, agent):
    """The registered module hook routes a prompt with the launch's routing options."""
    from ucode.smart_routing import codex_routing, routing, v2
    from ucode.smart_routing import prompt_route as prompt_route_module

    _prompt_routing_on(monkeypatch)
    _priced_root(monkeypatch, agent)
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")
    calls: list[tuple[str, list[str]]] = []

    def route(_workspace, _token, prompt, models, _provider=None, **_kwargs):
        calls.append((prompt, models))
        return routing.RoutingDecision(model=_routed_pick(agent), rationale="cheap"), None

    if agent == AGENT_CLAUDE:
        monkeypatch.setattr(v2, "request_claude_routing_decision", route)
    else:
        monkeypatch.setattr(codex_routing, "request_routing_decision", route)
    launch = _routing_launch(agent)
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
        "permission_mode": "auto",
    }
    output = orchestrator.hook_output(payload, agent=agent, launch=launch)
    assert calls == [("fix the parser", launch["models"])]
    # A duplicate hook for the same prompt event is dropped by the claim, so the
    # turn never pays for a second router call and never republishes the pick.
    pick_text = orchestrator._session_file(payload, "pick").read_text("utf-8")
    assert orchestrator.hook_output(payload, agent=agent, launch=launch) is not None
    assert calls == [("fix the parser", launch["models"])]
    assert orchestrator._session_file(payload, "pick").read_text("utf-8") == pick_text
    additional = output["hookSpecificOutput"]["additionalContext"]
    # Codex keeps native permission review, so its root writes the owner's full brief.
    instruction = (
        orchestrator.PROMPT_DELEGATE_CONTEXT[agent]
        if agent == AGENT_CLAUDE
        else orchestrator.PROMPT_FULL_BRIEF_CONTEXT[agent]
    )
    assert instruction in additional
    # The routed delivery carries only the narrow easy-task escape, never the broad
    # inline guidance that would let the root re-judge the router's pick.
    assert orchestrator.ROUTED_EASY_TASK_ESCAPE in additional
    assert orchestrator.INLINE_TASK_GUIDANCE not in additional
    assert "follows the router's pick" in additional
    # The routed owner return carries the acceptance check, not bare file existence.
    assert "inspect edit diffs and cited evidence" in additional
    assert "confirm any required output file exists" not in additional
    pick = json.loads(orchestrator._session_file(payload, "pick").read_text("utf-8"))
    assert pick["model"] == _routed_pick(agent)
    assert orchestrator._delegation_marker(payload).is_file()
    task = orchestrator._session_file(payload, "task")
    assert task.read_text("utf-8") == "fix the parser"


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_routing_off_makes_no_router_call(monkeypatch, agent):
    """A session without V2 prompt routing never routes its root's prompt."""
    from ucode.smart_routing import codex_routing, v2
    from ucode.smart_routing import prompt_route as prompt_route_module

    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V2)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    # A live token and a working router leave the routing-off gate as the only barrier:
    # if it breaks, the router stub fails the test instead of the missing token.
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")
    monkeypatch.setattr(
        v2, "request_claude_routing_decision", lambda *_a, **_k: pytest.fail("routed")
    )
    monkeypatch.setattr(
        codex_routing, "request_routing_decision", lambda *_a, **_k: pytest.fail("routed")
    )
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    assert output is not None
    assert not orchestrator._session_file(payload, "pick").exists()
    # A prompt that never routes writes no claim, so the standing hook still clears
    # the last turn's delegate state instead of reading the claim as fresh.
    assert not orchestrator._prompt_route_claimed(payload)


def test_subagent_only_codex_prompt_gets_the_delegate_instruction(monkeypatch):
    """A subagent-only session with the orchestrator on still forces delegation.

    The root's prompt is never routed — no router call, no claim, no pinned pick —
    but the prompt still delivers the forced instruction a routed delegate turn
    gets, over the standing workflow the root briefs its owner from.
    """
    from ucode.smart_routing import codex_routing, routing, v2

    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V2)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    calls: list[str] = []

    def route(_workspace, _token, prompt, _models, _provider=None, **_kwargs):
        calls.append(prompt)
        return routing.RoutingDecision(model="system.ai.glm-5-3-flash"), None

    monkeypatch.setattr(codex_routing, "request_routing_decision", route)
    monkeypatch.setattr(
        v2, "request_claude_routing_decision", lambda *_a, **_k: pytest.fail("routed")
    )
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    output = orchestrator.hook_output(
        payload, agent=AGENT_CODEX, launch=_routing_launch(AGENT_CODEX)
    )
    additional = output["hookSpecificOutput"]["additionalContext"]
    assert orchestrator.UNROUTED_DELEGATE_CONTEXT in additional
    # No route ran, so the instruction is the unrouted variant: the owner's model
    # is chosen at spawn time, never "already picked" like the routed one.
    assert orchestrator.PROMPT_FULL_BRIEF_CONTEXT[AGENT_CODEX] not in additional
    assert orchestrator.CODEX_ONE_OWNER_NOTE.strip() in additional
    # With no route verdict, the root may still handle a bounded task inline.
    assert orchestrator.INLINE_TASK_GUIDANCE in additional
    # The instruction rides over the standing workflow, never instead of it.
    assert "Smart Router Orchestrator is on for this session" in additional
    # No route ran for this prompt, so the turn claims and pins nothing.
    assert calls == []
    assert not orchestrator._session_file(payload, "pick").exists()
    assert not orchestrator._prompt_route_claimed(payload)
    assert not orchestrator._delegation_marker(payload).exists()


def test_routing_disabled_with_the_orchestrator_flag_gets_no_instruction(monkeypatch):
    """A session whose routing is off entirely gets no instruction, flag or not.

    The instruction follows the standing context's own gate, so the orchestrator
    flag alone — with first-prompt and subagent routing both disabled — never
    activates the delegation workflow, and the off notice answers the prompt.
    """
    from ucode.smart_routing import v2

    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V2)
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "0")
    monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "0")
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    output = orchestrator.hook_output(
        payload, agent=AGENT_CODEX, launch=_routing_launch(AGENT_CODEX)
    )
    additional = output["hookSpecificOutput"]["additionalContext"]
    assert orchestrator.UNROUTED_DELEGATE_CONTEXT not in additional
    assert orchestrator.PROMPT_FULL_BRIEF_CONTEXT[AGENT_CODEX] not in additional


def test_orchestrator_off_codex_prompt_gets_no_instruction(monkeypatch):
    """With the orchestrator off a Codex prompt carries no delegation instruction."""
    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V2)
    # Drop the selector so the consumed preset cannot expand back over the toggle:
    # a session that turned the orchestrator off keeps its routing policy otherwise.
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    output = orchestrator.hook_output(
        payload, agent=AGENT_CODEX, launch=_routing_launch(AGENT_CODEX)
    )
    additional = output["hookSpecificOutput"]["additionalContext"]
    assert orchestrator.PROMPT_FULL_BRIEF_CONTEXT[AGENT_CODEX] not in additional
    assert orchestrator.NATIVE_TURN_INSTRUCTION not in additional


def test_subagent_only_claude_prompt_gets_no_instruction(monkeypatch):
    """A subagent-only Claude session keeps its standing delivery, no forced instruction."""
    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V2)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    output = orchestrator.hook_output(
        payload, agent=AGENT_CLAUDE, launch=_routing_launch(AGENT_CLAUDE)
    )
    additional = output["hookSpecificOutput"]["additionalContext"]
    for instruction in (
        orchestrator.PROMPT_FULL_BRIEF_CONTEXT[AGENT_CLAUDE],
        orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CLAUDE],
        orchestrator.NATIVE_TURN_INSTRUCTION,
    ):
        assert instruction not in additional
    # The standing Claude delivery, with its context id, answers the prompt.
    assert orchestrator.CONTEXT_ID_PREFIX in additional


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_missing_token_makes_no_router_call_and_does_not_crash(monkeypatch, agent):
    """Without a workspace token the prompt hook fails open to the turn's native outcome."""
    from ucode.smart_routing import codex_routing, v2
    from ucode.smart_routing import prompt_route as prompt_route_module

    _prompt_routing_on(monkeypatch)
    _priced_root(monkeypatch, agent)
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: None)
    monkeypatch.setattr(
        v2, "request_claude_routing_decision", lambda *_a, **_k: pytest.fail("routed")
    )
    monkeypatch.setattr(
        codex_routing, "request_routing_decision", lambda *_a, **_k: pytest.fail("routed")
    )
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    # A missing token is a failed route, not a verdict: the standing delegation
    # context answers, never a crash and never a pinned pick.
    _assert_standing(output, payload, agent=agent)
    assert not orchestrator._session_file(payload, "pick").exists()


def test_inactive_routing_still_clears_the_last_turn(monkeypatch):
    """A subagent-only session (prompt routing inactive) clears the last turn's state.

    The claim must not exist for a prompt that never routes: otherwise
    ``_remember_user_task`` reads it as this turn's fresh publication and keeps the
    previous turn's pinned pick and delegated marker alive.
    """
    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V2)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn2",
        "prompt": "fix the parser again",
    }
    for kind in ("delegated", "pick", "task"):
        path = orchestrator._session_file(payload, kind)
        path.write_text("stale")
    output = orchestrator.hook_output(
        payload, agent=AGENT_CLAUDE, launch=_routing_launch(AGENT_CLAUDE)
    )
    assert output is not None
    for kind in ("delegated", "pick"):
        assert not orchestrator._session_file(payload, kind).exists()
    assert orchestrator._session_file(payload, "task").read_text("utf-8") == "fix the parser again"
    assert not orchestrator._prompt_route_claimed(payload)


def test_refresh_token_child_reports_a_failed_refresh_as_null(monkeypatch, capsys):
    """The child prints null for a refresh that raises, never a broken hook."""
    from ucode.smart_routing import prompt_route

    def raising_refresh(*_args, **_kwargs):
        raise RuntimeError("no custom OAuth client")

    monkeypatch.setattr(prompt_route.custom_oauth, "launch_token", raising_refresh)
    monkeypatch.setattr(prompt_route, "load_full_state", lambda: {"workspaces": {}})
    monkeypatch.setattr(sys, "argv", ["prompt_route", "--refresh-token", "--host", "https://w"])
    prompt_route.main()
    assert json.loads(capsys.readouterr().out) == {"token": None}


def test_router_hook_token_refresh_failure_fails_open(monkeypatch):
    """A refresh child that fails, or prints unusable output, leaves no token."""
    from ucode.smart_routing import prompt_route

    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.delenv("OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(prompt_route, "load_full_state", lambda: {"workspaces": {}})
    monkeypatch.setattr(prompt_route, "TOKEN_REFRESH_SUBPROCESS_S", 0.0)
    for script in (
        "import json; print(json.dumps({'token': None}))",  # the refresh itself failed
        "print('not json')",  # the child's output is unusable
        "import sys; sys.exit(3)",  # the child itself failed
    ):
        monkeypatch.setattr(
            prompt_route,
            "_refresh_token_child_argv",
            lambda _host, _profile, force_refresh, _script=script: [
                sys.executable,
                "-c",
                _script,
            ],
        )
        assert (
            prompt_route.router_hook_token("https://w", None, False, time.monotonic() + 20) is None
        )
    monkeypatch.setattr(
        prompt_route,
        "_refresh_token_child_argv",
        lambda _host, _profile, force_refresh: [
            sys.executable,
            "-c",
            "import json; print(json.dumps({'token': 'minted'}))",
        ],
    )
    assert (
        prompt_route.router_hook_token("https://w", None, False, time.monotonic() + 20) == "minted"
    )


def test_abandoned_refresh_kills_its_process_group(monkeypatch):
    """A refresh abandoned at the deadline leaves no child process behind."""
    from ucode.smart_routing import prompt_route

    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.delenv("OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(prompt_route, "load_full_state", lambda: {"workspaces": {}})
    monkeypatch.setattr(prompt_route, "TOKEN_REFRESH_SUBPROCESS_S", 0.0)
    monkeypatch.setattr(
        prompt_route,
        "_refresh_token_child_argv",
        lambda _host, _profile, force_refresh: [
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
        ],
    )
    spawned: list = []
    real_popen = prompt_route.subprocess.Popen

    def recording_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(prompt_route.subprocess, "Popen", recording_popen)
    start = time.monotonic()
    deadline = time.monotonic() + 0.5
    try:
        assert prompt_route.router_hook_token("https://w", None, False, deadline) is None
        assert time.monotonic() - start < 10
        (child,) = spawned
        # The child is reaped, and its whole process group is empty: no refresh child
        # and no `databricks auth` child it started survives the abandoned refresh.
        assert child.poll() is not None
        if hasattr(os, "killpg"):
            with pytest.raises(ProcessLookupError):
                os.killpg(child.pid, 0)
    finally:
        for proc in spawned:
            with suppress(ProcessLookupError, OSError):
                if hasattr(os, "killpg"):
                    os.killpg(proc.pid, 9)
                else:
                    proc.kill()


def test_codex_first_prompt_handoff_replaces_the_router_call(monkeypatch):
    """The interposer's recorded first decision is the turn's route, not a second call."""
    from ucode.smart_routing import codex_routing, routing
    from ucode.smart_routing import prompt_route as prompt_route_module

    _prompt_routing_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CODEX)
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *_a, **_k: pytest.fail("the handoff must not route again"),
    )
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    orchestrator.record_codex_first_prompt_decision(
        "s1",
        "fix the parser",
        routing.RoutingDecision(model="system.ai.glm-5-3-flash", reasoning_effort="high"),
    )
    output = orchestrator.hook_output(
        payload, agent=AGENT_CODEX, launch=_routing_launch(AGENT_CODEX)
    )
    additional = output["hookSpecificOutput"]["additionalContext"]
    assert orchestrator.PROMPT_FULL_BRIEF_CONTEXT[AGENT_CODEX] in additional
    pick = json.loads(orchestrator._session_file(payload, "pick").read_text("utf-8"))
    assert pick["model"] == "system.ai.glm-5-3-flash"
    assert pick["reasoning_effort"] == "high"
    # The handoff is consumed exactly once, so a second event for the same session
    # starts from a clean slot.
    assert not orchestrator._session_file(payload, "first-prompt-decision").exists()


def test_the_interposer_records_the_first_prompt_decision(monkeypatch):
    from ucode.smart_routing import codex_interposer, routing

    _prompt_routing_on(monkeypatch)
    session = codex_interposer._Session(
        target_model=None,
        log=lambda _message: None,
        route_decision=lambda _prompt, _session_id=None: (
            routing.RoutingDecision(model="system.ai.glm-5-3-flash"),
            None,
        ),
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
    decision = json.loads(
        orchestrator._session_file({"session_id": "s-root"}, "first-prompt-decision").read_text(
            "utf-8"
        )
    )
    assert decision["prompt_sha256"] == hashlib.sha256(b"Fix the failing test.").hexdigest()
    assert decision["model"] == "system.ai.glm-5-3-flash"


def test_codex_session_start_sweeps_stale_claims(monkeypatch):
    """Codex fires no SessionEnd, so its session start clears this session's old claims."""
    from ucode.smart_routing import codex_routing, routing
    from ucode.smart_routing import prompt_route as prompt_route_module

    _prompt_routing_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CODEX)
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")
    routed_prompt = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }

    def route(_workspace, _token, _prompt, _models, _provider=None, **_kwargs):
        return routing.RoutingDecision(model="system.ai.glm-5-3-flash"), None

    monkeypatch.setattr(codex_routing, "request_routing_decision", route)
    # A previous prompt's route claim, created through the hook path itself.
    assert orchestrator.hook_output(
        routed_prompt, agent=AGENT_CODEX, launch=_routing_launch(AGENT_CODEX)
    )
    assert orchestrator._prompt_route_claimed(routed_prompt)
    own = {"session_id": "s1", "hook_event_name": "SessionStart", "source": "startup"}
    other = {"session_id": "other"}
    own_suffix = orchestrator._session_digest(own)
    other_suffix = orchestrator._session_digest(other)
    directory = session_env.session_env_path().parent
    stale_other = directory / f"orchestrator-prompt-routed-feedface-{other_suffix}"
    stale_lock = directory / f"orchestrator-first-prompt-decision-{own_suffix}.lock"
    for path in (stale_other, stale_lock):
        path.write_text("private")
    orchestrator.hook_output(own, agent=AGENT_CODEX)
    assert not list(directory.glob(f"orchestrator-prompt-routed-*-{own_suffix}"))
    assert not stale_lock.exists()
    assert stale_other.exists()


def test_sync_hooks_registers_the_prompt_route_options(monkeypatch):
    """The UserPromptSubmit entry carries the launch's routing options and timeout."""
    from ucode.smart_routing import prompt_route as prompt_route_module

    _enable_orchestration(monkeypatch, version=config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    settings: dict = {}
    orchestrator.sync_hooks(
        settings,
        agent="codex",
        launch={
            "host": "https://routing-test",
            "profile": "pro",
            "use_pat": True,
            "provider": "pr",
            "models": ["system.ai.glm-5-3-flash"],
        },
    )
    entries = settings["hooks"]["UserPromptSubmit"][0]["hooks"]
    (entry,) = entries
    assert entry["timeout"] == int(prompt_route_module.PROMPT_HOOK_TIMEOUT_S)
    command = entry["command"]
    assert "--host https://routing-test" in command
    assert "--profile pro" in command
    assert "--use-pat" in command
    assert "--provider pr" in command
    assert "--model system.ai.glm-5-3-flash" in command
    # The lifecycle registrations keep the plain, short entry.
    assert settings["hooks"]["SessionStart"][0]["hooks"][0]["timeout"] == 5
    assert "--host" not in settings["hooks"]["SessionStart"][0]["hooks"][0]["command"]


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_prompt_route_bounds_the_router_call_for_both_agents(monkeypatch, agent):
    """Either agent's router call gets the shared selection cap, never the whole deadline.

    A slow routes:select blocks the prompt hook only for the cap: the measured turn
    time follows the cap, not the deadline budget the token path left.
    """
    from ucode.smart_routing import codex_routing, v2
    from ucode.smart_routing import prompt_route as prompt_route_module

    _prompt_routing_on(monkeypatch)
    _priced_root(monkeypatch, agent)
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")
    # Scaled-down budgets keep the test fast; without the cap the router would be
    # handed the whole remaining deadline. The launch carries no started_at here, so
    # prompt_route_decision anchors the deadline at its own call time.
    monkeypatch.setattr(prompt_route_module, "PROMPT_HOOK_TIMEOUT_S", 10.0)
    monkeypatch.setattr(prompt_route_module, "ROUTE_SELECTION_TIMEOUT_S", 0.5)
    handed: list[float] = []

    def slow_router(_workspace, _token, _task, _models, _provider=None, timeout=0, **_kwargs):
        handed.append(timeout)
        time.sleep(timeout)
        return None, "router timeout"

    if agent == AGENT_CLAUDE:
        monkeypatch.setattr(v2, "request_claude_routing_decision", slow_router)
    else:
        monkeypatch.setattr(codex_routing, "request_routing_decision", slow_router)
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    start = time.monotonic()
    output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    elapsed = time.monotonic() - start
    assert handed == [prompt_route_module.ROUTE_SELECTION_TIMEOUT_S]
    assert elapsed < 2.0
    # A router that returns no pick is a failure, not a verdict: the standing
    # context answers the turn.
    _assert_standing(output, payload, agent=agent)


def test_managed_codex_prompt_deadline_includes_hook_setup(monkeypatch):
    from unittest.mock import Mock

    from ucode import databricks, tls
    from ucode.smart_routing import codex_admin, prompt_route

    monkeypatch.setattr(os, "environ", os.environ.copy())
    _prompt_routing_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CODEX)
    launch = _routing_launch(AGENT_CODEX)
    monkeypatch.setenv(
        codex_admin.LAUNCH_ENV,
        codex_admin.launch_data(
            {"workspace": launch["host"]}, launch["models"], prompt_route_launch=True
        ),
    )
    monkeypatch.setattr(sys, "argv", ["codex_admin", "orchestrate-prompt", "/opt/ug/databricks"])
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps({**_prompt_payload(), "turn_id": "t1"}))
    )
    monkeypatch.setattr(codex_admin, "_owns_hook", lambda _pid: True)
    monkeypatch.setattr(codex_admin, "_protected_cli", lambda _path: None)
    monkeypatch.setattr(databricks, "_DISCOVERED_DATABRICKS_CLIS_ORDERED", None)
    monkeypatch.setattr(tls, "apply", lambda: None)
    hook_start = 100.0
    now = hook_start

    def slow_cli_probe(_path):
        nonlocal now
        now += 10.0
        return None

    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setattr(databricks, "_read_databricks_cli_version", slow_cli_probe)
    token = Mock(return_value=None)
    monkeypatch.setattr(prompt_route, "router_hook_token", token)

    codex_admin.main()

    token.assert_called_once_with(
        launch["host"], None, False, prompt_route._routing_deadline(hook_start)
    )


def test_prompt_without_turn_identity_clears_the_last_turn(monkeypatch):
    """A prompt with no turn identity always clears the previous turn's markers.

    Without a claim identity the prompt can never carry this turn's own route, so a
    stale pick surviving it could pin a later spawn to the previous turn's model.
    """
    _enable_orchestration(monkeypatch, version=config.SUBAGENT_ORCH_V3)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "prompt": "fix the parser",
    }
    assert orchestrator._prompt_claim_digest(payload) is None
    for kind in ("delegated", "pick"):
        orchestrator._session_file(payload, kind).write_text("stale")
    output = orchestrator.hook_output(
        payload, agent=AGENT_CLAUDE, launch=_routing_launch(AGENT_CLAUDE)
    )
    assert output is not None
    for kind in ("delegated", "pick"):
        assert not orchestrator._session_file(payload, kind).exists()


def test_claim_write_failure_fails_closed(monkeypatch, tmp_path):
    """A prompt whose claim cannot be written never reaches the router."""
    from ucode.smart_routing import codex_routing, v2
    from ucode.smart_routing import prompt_route as prompt_route_module

    _prompt_routing_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CLAUDE)
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")
    monkeypatch.setattr(
        v2, "request_claude_routing_decision", lambda *_a, **_k: pytest.fail("routed")
    )
    monkeypatch.setattr(
        codex_routing, "request_routing_decision", lambda *_a, **_k: pytest.fail("routed")
    )
    real_session_file = orchestrator._session_file
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")

    def unwritable_claim(payload, kind):
        path = real_session_file(payload, kind)
        if path is not None and kind.startswith("prompt-routed-"):
            # A claim path whose parent is a file: the open fails with OSError.
            return blocker / path.name
        return path

    monkeypatch.setattr(orchestrator, "_session_file", unwritable_claim)
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    output = orchestrator.hook_output(
        payload, agent=AGENT_CLAUDE, launch=_routing_launch(AGENT_CLAUDE)
    )
    # The claim could not be written, so the event fails closed: the standing
    # context answers the prompt and no duplicate hook can each pay a router call.
    _assert_standing(output, payload, agent=AGENT_CLAUDE)
    assert not orchestrator._session_file(payload, "pick").exists()


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_raising_router_leaves_a_clean_turn(monkeypatch, agent, capsys):
    """A router that raises after the claim leaves a clean turn and the standing context.

    The claim is already written when the router call fails, so the turn's reset
    must have happened before the call: a stale pick or delegated marker from the
    previous turn must never pin this turn's spawns. The failure must not tell the
    root to do everything itself — the standing delegation context answers, through
    hook_output and through main.
    """
    from ucode.smart_routing import codex_routing, v2
    from ucode.smart_routing import prompt_route as prompt_route_module

    _prompt_routing_on(monkeypatch)
    _priced_root(monkeypatch, agent)
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")

    def down_router(*_args, **_kwargs):
        raise OSError("routes:select unreachable")

    if agent == AGENT_CLAUDE:
        monkeypatch.setattr(v2, "request_claude_routing_decision", down_router)
    else:
        monkeypatch.setattr(codex_routing, "request_routing_decision", down_router)
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    for kind in ("delegated", "pick", "task"):
        orchestrator._session_file(payload, kind).write_text("stale")
    output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    # Read the turn files before `_assert_standing`: its oracle call rewrites them.
    leftovers = [
        kind for kind in ("delegated", "pick") if orchestrator._session_file(payload, kind).exists()
    ]
    task = orchestrator._session_file(payload, "task")
    task_text = task.read_text("utf-8") if task.exists() else None
    # A failed route answers with the standing delegation context, never a native
    # "do not spawn" override off a failure.
    _assert_standing(output, payload, agent=agent)
    assert leftovers == []
    # The seeded task never carries over: Claude's standing flow rewrites it with this
    # prompt, Codex's clears it entirely.
    assert task_text == ("fix the parser" if agent == AGENT_CLAUDE else None)
    # The same failure through main(): the standing context is emitted, never silence.
    later = {**payload, "turn_id": "turn2", "prompt": "fix the parser again"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(later)))
    monkeypatch.setattr(
        sys,
        "argv",
        ["orchestrator", "--agent", agent, "--host", "https://routing-test", "--model", "m"],
    )
    orchestrator.main()
    _assert_standing(json.loads(capsys.readouterr().out), later, agent=agent)


def test_hung_refresh_finishes_inside_the_registered_timeout(monkeypatch):
    """A refresh that ignores termination still dies inside the registered timeout.

    The routing budget is measured from the hook's start with the kill grace
    reserved inside it, so even a child that ignores SIGTERM cannot push the hook
    past its own registration. Scaled budgets keep the test under a second.
    """
    from ucode.smart_routing import prompt_route

    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.delenv("OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(prompt_route, "load_full_state", lambda: {"workspaces": {}})
    monkeypatch.setattr(prompt_route, "TOKEN_REFRESH_SUBPROCESS_S", 0.0)
    # A second of headroom under the bound: the kill path adds about 0.1 s to the
    # deadline, and the whole test still runs in well under two seconds.
    monkeypatch.setattr(prompt_route, "PROMPT_HOOK_TIMEOUT_S", 2.0)
    monkeypatch.setattr(prompt_route, "EMISSION_MARGIN_S", 0.1)
    monkeypatch.setattr(prompt_route, "KILL_RESERVE_S", 0.9)
    monkeypatch.setattr(prompt_route, "REFRESH_KILL_GRACE_S", 0.05)
    monkeypatch.setattr(
        prompt_route,
        "_refresh_token_child_argv",
        lambda _host, _profile, force_refresh: [
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
        ],
    )
    start = time.monotonic()
    token = prompt_route.router_hook_token(
        "https://w", None, False, prompt_route._routing_deadline(start)
    )
    elapsed = time.monotonic() - start
    assert token is None
    # The terminate-wait and kill-wait ran inside the registered budget, not past it.
    assert elapsed < prompt_route.PROMPT_HOOK_TIMEOUT_S


@pytest.mark.parametrize(
    "active", ["installed_skill_active", "caller_agents_active"], ids=["skill", "caller"]
)
def test_skill_and_caller_prompts_make_no_router_call(monkeypatch, active):
    """A turn an installed skill or the caller's agents directs never calls the router."""
    from ucode.smart_routing import codex_routing, routing, v2
    from ucode.smart_routing import prompt_route as prompt_route_module

    _prompt_routing_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CLAUDE)
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")
    monkeypatch.setattr(orchestrator, active, lambda payload: True)
    calls: list[str] = []

    def route(_workspace, _token, prompt, _models, _provider=None, **_kwargs):
        calls.append(prompt)
        return routing.RoutingDecision(model="databricks-claude-haiku-5-5"), None

    monkeypatch.setattr(v2, "request_claude_routing_decision", route)
    monkeypatch.setattr(
        codex_routing, "request_routing_decision", lambda *_a, **_k: pytest.fail("routed")
    )
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    output = orchestrator.hook_output(
        payload, agent=AGENT_CLAUDE, launch=_routing_launch(AGENT_CLAUDE)
    )
    assert calls == []
    assert output is not None
    assert not orchestrator._session_file(payload, "pick").exists()


def test_routing_budget_runs_from_the_hook_start(monkeypatch):
    """The routing deadline is measured from the start the hook passes in."""
    from ucode.smart_routing import codex_routing, routing, v2
    from ucode.smart_routing import prompt_route as prompt_route_module

    _prompt_routing_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CLAUDE)
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")
    calls: list[str] = []

    def route(_workspace, _token, prompt, _models, _provider=None, **_kwargs):
        calls.append(prompt)
        return routing.RoutingDecision(model="databricks-claude-haiku-5-5"), None

    monkeypatch.setattr(v2, "request_claude_routing_decision", route)
    monkeypatch.setattr(
        codex_routing, "request_routing_decision", lambda *_a, **_k: pytest.fail("routed")
    )
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    launch = {**_routing_launch(AGENT_CLAUDE), "started_at": time.monotonic() - 3600}
    output = orchestrator.hook_output(payload, agent=AGENT_CLAUDE, launch=launch)
    # The long-spent start leaves no budget for a router call: the failed route
    # answers with the standing context.
    assert calls == []
    _assert_standing(output, payload, agent=AGENT_CLAUDE)


def test_surrogate_prompt_handoff_does_not_raise(monkeypatch):
    """A lone surrogate in the first prompt neither breaks nor loses the handoff."""
    from ucode.smart_routing import routing

    _prompt_routing_on(monkeypatch)
    orchestrator.record_codex_first_prompt_decision(
        "s1", "\ud800", routing.RoutingDecision(model="system.ai.glm-5-3-flash")
    )
    handoff = orchestrator.take_codex_first_prompt_decision(
        {"prompt": "\ud800", "session_id": "s1"}
    )
    assert handoff is not None
    assert handoff["model"] == "system.ai.glm-5-3-flash"


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_raising_route_step_still_clears_the_last_turn(monkeypatch, agent):
    """Any failure after the routing gate still leaves this turn clean."""
    from ucode.smart_routing import codex_routing, v2
    from ucode.smart_routing import prompt_route as prompt_route_module

    _prompt_routing_on(monkeypatch)
    _priced_root(monkeypatch, agent)
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")
    monkeypatch.setattr(
        v2, "request_claude_routing_decision", lambda *_a, **_k: pytest.fail("routed")
    )
    monkeypatch.setattr(
        codex_routing, "request_routing_decision", lambda *_a, **_k: pytest.fail("routed")
    )

    def broken_claim(payload):
        raise OSError("claim write failed")

    monkeypatch.setattr(orchestrator, "prompt_route_claim", broken_claim)
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    for kind in ("delegated", "pick", "task"):
        orchestrator._session_file(payload, kind).write_text("stale")
    output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    # Read the task before the standing oracle: its own launch-less hook_output call
    # runs Claude's standing flow again and would rewrite the task.
    task = orchestrator._session_file(payload, "task")
    task_text = task.read_text("utf-8") if task.exists() else None
    # A broken step answers with the standing context, not a native override.
    _assert_standing(output, payload, agent=agent)
    for kind in ("delegated", "pick"):
        assert not orchestrator._session_file(payload, kind).exists()
    # The seeded task never carries over: Claude's standing flow rewrites it with
    # this prompt, Codex's clears it entirely.
    if agent == AGENT_CLAUDE:
        assert task_text == "fix the parser"
    else:
        assert task_text is None


def test_refresh_child_keeps_stdout_to_the_json_line(monkeypatch, capsys):
    """Login-path chatter goes to stderr, so the parent's stdout stays one JSON line."""
    from ucode.smart_routing import prompt_route

    def chatty_refresh(_state, _workspace, **_kwargs):
        print("re-authenticating: follow the browser flow")
        print("second banner line")
        return "minted"

    monkeypatch.setattr(prompt_route.custom_oauth, "launch_token", chatty_refresh)
    monkeypatch.setattr(prompt_route, "load_full_state", lambda: {"workspaces": {}})
    monkeypatch.setattr(sys, "argv", ["prompt_route", "--refresh-token", "--host", "https://w"])
    prompt_route.main()
    captured = capsys.readouterr()
    assert captured.out == '{"token": "minted"}\n'
    assert "re-authenticating" in captured.err


def test_parent_parses_the_token_despite_child_stderr_noise(monkeypatch):
    """A refresh child that chatters on stderr still hands its token through."""
    from ucode.smart_routing import prompt_route

    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.delenv("OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(prompt_route, "load_full_state", lambda: {"workspaces": {}})
    monkeypatch.setattr(prompt_route, "TOKEN_REFRESH_SUBPROCESS_S", 0.0)
    monkeypatch.setattr(
        prompt_route,
        "_refresh_token_child_argv",
        lambda _host, _profile, force_refresh: [
            sys.executable,
            "-c",
            "import json, sys; print('login chatter', file=sys.stderr); "
            "print(json.dumps({'token': 'minted'}))",
        ],
    )
    assert (
        prompt_route.router_hook_token("https://w", None, False, time.monotonic() + 20) == "minted"
    )


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize("missing", ["root", "prices"], ids=["no-root", "no-prices"])
def test_missing_pricing_context_makes_no_router_call(monkeypatch, agent, missing):
    """Without the root's identity or its rates the router is not called at all."""
    from ucode.smart_routing import codex_routing, routing, v2
    from ucode.smart_routing import prompt_route as prompt_route_module

    _prompt_routing_on(monkeypatch)
    root = "databricks-claude-opus-5-5" if agent == AGENT_CLAUDE else "system.ai.gpt-6-2-sol"
    if missing == "root":
        _write_launch_price_cache(monkeypatch)
    else:
        monkeypatch.setenv(SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, root)
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")
    calls: list[str] = []

    def route(_workspace, _token, prompt, _models, _provider=None, **_kwargs):
        calls.append(prompt)
        return routing.RoutingDecision(model=_routed_pick(agent)), None

    if agent == AGENT_CLAUDE:
        monkeypatch.setattr(v2, "request_claude_routing_decision", route)
    else:
        monkeypatch.setattr(codex_routing, "request_routing_decision", route)
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    # The pricing context is a precondition of the route, not an afterthought:
    # no context, no router call, and the standing context answers the turn.
    assert calls == []
    _assert_standing(output, payload, agent=agent)
    assert not orchestrator._session_file(payload, "pick").exists()
    if missing == "prices":
        # The root record survives a turn the gate leaves to the standing context.
        assert orchestrator._session_root_model(payload, agent) == root


def test_codex_prompt_model_records_the_root_before_the_gate(monkeypatch):
    """A launch without a root still learns it from the prompt's own model.

    The recording runs before the pricing gate, so a first prompt that carries the
    session's model routes on it — and the record survives a turn the gate leaves to
    the standing context.
    """
    from ucode.smart_routing import codex_routing, routing, v2
    from ucode.smart_routing import prompt_route as prompt_route_module

    _prompt_routing_on(monkeypatch)
    _write_launch_price_cache(monkeypatch)
    monkeypatch.delenv(SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, raising=False)
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")
    calls: list[str] = []

    def route(_workspace, _token, prompt, _models, _provider=None, **_kwargs):
        calls.append(prompt)
        return routing.RoutingDecision(model="system.ai.glm-5-3-flash"), None

    monkeypatch.setattr(codex_routing, "request_routing_decision", route)
    monkeypatch.setattr(
        v2, "request_claude_routing_decision", lambda *_a, **_k: pytest.fail("routed")
    )
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
        "model": "system.ai.gpt-6-2-astra",
    }
    output = orchestrator.hook_output(
        payload, agent=AGENT_CODEX, launch=_routing_launch(AGENT_CODEX)
    )
    assert calls == ["fix the parser"]
    assert orchestrator._session_root_model(payload, AGENT_CODEX) == "system.ai.gpt-6-2-astra"
    assert (
        orchestrator.PROMPT_FULL_BRIEF_CONTEXT[AGENT_CODEX]
        in output["hookSpecificOutput"]["additionalContext"]
    )
    # The record survives a turn the gate leaves to the standing context: drop the
    # price cache and the next prompt — carrying no model of its own, so only the
    # recorded root can answer — answers standing, record intact.
    monkeypatch.delenv(SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR, raising=False)
    later = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn2",
        "prompt": "fix the parser again",
    }
    standing = orchestrator.hook_output(
        later, agent=AGENT_CODEX, launch=_routing_launch(AGENT_CODEX)
    )
    _assert_standing(standing, later, agent=AGENT_CODEX)
    assert orchestrator._session_root_model(later, AGENT_CODEX) == "system.ai.gpt-6-2-astra"


def test_handoff_without_pricing_context_answers_standing(monkeypatch):
    """The handoff turn without rates answers standing, and its record is consumed."""
    from ucode.smart_routing import prompt_route as prompt_route_module
    from ucode.smart_routing import routing

    _prompt_routing_on(monkeypatch)
    monkeypatch.delenv(SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, raising=False)
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")
    monkeypatch.setattr(
        prompt_route_module,
        "prompt_route_decision",
        lambda *_a, **_k: pytest.fail("the handoff must not route again"),
    )
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    orchestrator.record_codex_first_prompt_decision(
        "s1", "fix the parser", routing.RoutingDecision(model="system.ai.glm-5-3-flash")
    )
    output = orchestrator.hook_output(
        payload, agent=AGENT_CODEX, launch=_routing_launch(AGENT_CODEX)
    )
    # A handoff without the pricing context is a failed route: the standing context
    # answers, never the native override — and the handoff is consumed either way.
    _assert_standing(output, payload, agent=AGENT_CODEX)
    assert not orchestrator._session_file(payload, "first-prompt-decision").exists()


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_expensive_pick_runs_the_turn_native(monkeypatch, agent):
    """A pick at or above half the root's rate still gets the native instruction."""
    from ucode.smart_routing import codex_routing, routing, v2
    from ucode.smart_routing import prompt_route as prompt_route_module

    _prompt_routing_on(monkeypatch)
    _priced_root(monkeypatch, agent)
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")
    # The root's own model as the pick: never cheaper than half of itself.
    pick = "databricks-claude-opus-5-5" if agent == AGENT_CLAUDE else "system.ai.gpt-6-2-sol"

    def route(_workspace, _token, _prompt, _models, _provider=None, **_kwargs):
        return routing.RoutingDecision(model=pick), None

    if agent == AGENT_CLAUDE:
        monkeypatch.setattr(v2, "request_claude_routing_decision", route)
    else:
        monkeypatch.setattr(codex_routing, "request_routing_decision", route)
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    assert (
        orchestrator.NATIVE_TURN_INSTRUCTION_PROMPT_ROUTE
        in output["hookSpecificOutput"]["additionalContext"]
    )
    assert not orchestrator._session_file(payload, "pick").exists()
    assert not orchestrator._delegation_marker(payload).exists()


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize(
    ("version", "instruction"),
    [
        (config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0, "plain"),
        (config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V1, "prompt_route"),
    ],
    ids=["first-prompt-hold-only", "prompt-route-revision"],
)
def test_native_instruction_follows_the_prompt_route_revision(
    monkeypatch, agent, version, instruction
):
    """The native verdict's instruction keys on the revision's prompt route.

    A session routed by the first-prompt hold alone — a _v0 preset — keeps
    the no-spawning instruction main ships; only a revision carrying the
    per-prompt route honors an explicit spawn request in its native verdict.
    """
    _enable_orchestration(monkeypatch, version=version)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    _priced_root(monkeypatch, agent)
    # The root's own model as the pick: never cheaper than half of itself.
    pick = "databricks-claude-opus-5-5" if agent == AGENT_CLAUDE else "system.ai.gpt-6-2-sol"
    calls = _stub_router(monkeypatch, agent, pick)
    payload = _prompt_event()
    output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    assert calls == ["fix the parser"]
    additional = output["hookSpecificOutput"]["additionalContext"]
    if instruction == "prompt_route":
        assert orchestrator.NATIVE_TURN_INSTRUCTION_PROMPT_ROUTE in additional
        assert orchestrator.NATIVE_TURN_INSTRUCTION not in additional
    else:
        assert orchestrator.NATIVE_TURN_INSTRUCTION in additional
        assert orchestrator.NATIVE_TURN_INSTRUCTION_PROMPT_ROUTE not in additional
    assert not orchestrator._session_file(payload, "pick").exists()
    assert not orchestrator._delegation_marker(payload).exists()


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_unpriced_pick_answers_standing(monkeypatch, agent):
    """A pick the price cache does not carry is not a verdict: the turn answers standing."""
    from ucode.smart_routing import codex_routing, pricing, routing, v2
    from ucode.smart_routing import prompt_route as prompt_route_module

    _prompt_routing_on(monkeypatch)
    # A priced root, but a cache that lacks the pick entirely — a stale menu.
    root = "databricks-claude-opus-5-5" if agent == AGENT_CLAUDE else "system.ai.gpt-6-2-sol"
    monkeypatch.setenv(SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, root)
    cache = session_env.session_env_path().parent / "stale-model-prices.json"
    priced = {
        key: price
        for key, raw in _MEASURED_PRICES.items()
        if key != ("claude-haiku-5-5" if agent == AGENT_CLAUDE else "glm-5-3-flash")
        and (price := pricing.load_price(raw)) is not None
    }
    pricing.write_price_cache(cache, priced)
    monkeypatch.setenv(SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR, str(cache))
    monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")

    def route(_workspace, _token, _prompt, _models, _provider=None, **_kwargs):
        return routing.RoutingDecision(model=_routed_pick(agent)), None

    if agent == AGENT_CLAUDE:
        monkeypatch.setattr(v2, "request_claude_routing_decision", route)
    else:
        monkeypatch.setattr(codex_routing, "request_routing_decision", route)
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    _assert_standing(output, payload, agent=agent)
    assert not orchestrator._session_file(payload, "pick").exists()


def _prompt_route_revision_on(monkeypatch) -> None:
    """A per-prompt-route revision launch with the orchestrator enabled."""
    _enable_orchestration(
        monkeypatch, version=config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1
    )
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")


def _stub_router(monkeypatch, agent: str, model: str) -> list[str]:
    """Stub the router to return ``model``, recording every call it gets."""
    from ucode.smart_routing import codex_routing, prompt_route, routing, v2

    calls: list[str] = []

    def route(_workspace, _token, prompt, _models, _provider=None, **_kwargs):
        calls.append(prompt)
        return routing.RoutingDecision(model=model), None

    monkeypatch.setattr(prompt_route, "router_hook_token", lambda *args, **_k: "token")
    if agent == AGENT_CLAUDE:
        monkeypatch.setattr(v2, "request_claude_routing_decision", route)
    else:
        monkeypatch.setattr(codex_routing, "request_routing_decision", route)
    return calls


def _prompt_event() -> dict:
    return {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
        "permission_mode": "auto",
    }


@pytest.mark.parametrize(
    ("main_tui", "permission_mode", "attaches"),
    [
        # The revision inherits ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI=0, which the mod never rewrites.
        ("0", "auto", False),
        ("0", "plan", False),
        # A session control turns the main TUI on, as a toggle does for a live session.
        ("1", "auto", True),
        ("1", "plan", True),
        ("1", "default", False),
        ("1", "acceptEdits", False),
        ("1", "dontAsk", False),
        ("1", "bypassPermissions", False),
        ("1", "somethingNew", False),
        ("1", None, False),
    ],
)
def test_claude_attach_promise_follows_the_permission_mode(
    monkeypatch, main_tui, permission_mode, attaches
):
    """The root is told UG attaches the request only where the mod's review gate can.

    Claude Code 2.1.325 answers Agent permission checks with "ask" only in auto and plan
    mode; elsewhere the mod cannot attach, so the root must write the full brief. The mod
    also never rewrites while the main TUI hides subagent models, and an unknown or missing
    mode fails safe to the full brief.
    """
    _prompt_route_revision_on(monkeypatch)
    if main_tui == "1":
        session_env.set_session_environment({"ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI": "1"})
    _priced_root(monkeypatch, AGENT_CLAUDE)
    _stub_router(monkeypatch, AGENT_CLAUDE, "system.ai.gpt-6-luna")
    payload = _prompt_event()
    if permission_mode is None:
        del payload["permission_mode"]
    else:
        payload["permission_mode"] = permission_mode
    output = orchestrator.hook_output(
        payload, agent=AGENT_CLAUDE, launch=_routing_launch(AGENT_CLAUDE)
    )
    additional = output["hookSpecificOutput"]["additionalContext"]
    delegate = orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CLAUDE]
    full_brief = orchestrator.PROMPT_FULL_BRIEF_CONTEXT[AGENT_CLAUDE]
    assert (delegate in additional) is attaches
    assert (full_brief in additional) is not attaches
    assert (
        orchestrator.brief_attachment_available(
            agent=AGENT_CLAUDE,
            permission_mode=permission_mode,
            environment=session_env.effective_environment(agent=AGENT_CLAUDE, strict=True),
        )
        is attaches
    )
    # The owner spawn composes the request only on a turn that promised the attach;
    # elsewhere it runs exactly as the root wrote it, so the mod has nothing to refuse.
    spawn = {
        **payload,
        "hook_event_name": "PreToolUse",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "ug-smart-router:worker", "prompt": "Do the task."},
    }
    monkeypatch.setattr(orchestrator, "_claude_request_matches", lambda *_a, **_k: True)
    brief = orchestrator.with_verbatim_brief(spawn, agent=AGENT_CLAUDE)["tool_input"]["prompt"]
    expected = (
        f"fix the parser\n\n{orchestrator.VERBATIM_BRIEF_NOTE} Do the task."
        if attaches
        else "Do the task."
    )
    assert brief == expected


@pytest.mark.parametrize(
    "note",
    [
        # The shape a refused spawn is told to re-spawn with: the request, then the note.
        "fix the parser\n\nmy note",
        # The request embedded as its own line in the middle of the note.
        "Context first.\nfix the parser\nthen stop.",
    ],
)
def test_spawn_note_already_carrying_the_request_runs_as_written(monkeypatch, note):
    """A re-spawn that writes the request into its prompt is never recomposed.

    Composing it again would hand the mod a brief it must refuse, so the loop ends here: the
    spawn runs exactly as the root wrote it.
    """
    _prompt_route_revision_on(monkeypatch)
    session_env.set_session_environment({"ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI": "1"})
    _priced_root(monkeypatch, AGENT_CLAUDE)
    _stub_router(monkeypatch, AGENT_CLAUDE, "system.ai.gpt-6-luna")
    payload = _prompt_event()
    orchestrator.hook_output(payload, agent=AGENT_CLAUDE, launch=_routing_launch(AGENT_CLAUDE))
    spawn = {
        **payload,
        "hook_event_name": "PreToolUse",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "ug-smart-router:worker", "prompt": note},
    }
    monkeypatch.setattr(orchestrator, "_claude_request_matches", lambda *_a, **_k: True)
    assert (
        orchestrator.with_verbatim_brief(spawn, agent=AGENT_CLAUDE)["tool_input"]["prompt"] == note
    )


def _composing_spawn(monkeypatch, tmp_path, *, task: str, note: str) -> dict:
    """The owner spawn that composes against this turn's task, with its promise recorded."""
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "_claude_request_matches", lambda *_a, **_k: True)
    payload = {"session_id": "s1", "tool_input": {"subagent_type": "worker", "prompt": note}}
    orchestrator._session_file(payload, "task").write_text(task)
    orchestrator.promise_brief_attachment(payload)
    return payload


@pytest.mark.parametrize(
    ("task", "note"),
    [
        ("fix the parser", "fix the parser\n\nmy note"),
        ("fix the parser", "fix the parser\r\n\r\nmy note"),
        ("fix the parser", "  fix   the   parser  \n\nmy note"),
        ("fix the parser\n\nwith details", "fix the parser\n\n\nwith   details\n\nmy note"),
        ("fix the parser", "Context first.\nfix the parser\nthen stop."),
    ],
)
def test_respawn_carrying_the_request_runs_as_written(monkeypatch, tmp_path, task, note):
    """A re-spawn whose note already writes the request in order runs as written.

    Line endings, inner spacing and blank lines do not change what the note carries, so none
    of these spawns is composed again: a composed brief would only be refused once more.
    """
    payload = _composing_spawn(monkeypatch, tmp_path, task=task, note=note)
    assert (
        orchestrator.with_verbatim_brief(payload, agent=AGENT_CLAUDE)["tool_input"]["prompt"]
        == note
    )


def test_codex_keeps_the_exact_request_check(monkeypatch, tmp_path):
    """Codex runs a re-spawn as written only when it is the exact request or request-prefixed."""
    prefixed = "fix the parser\n\nParent note: inspect"
    payload = _composing_spawn(monkeypatch, tmp_path, task="fix the parser", note=prefixed)
    assert (
        orchestrator.with_verbatim_brief(payload, agent=AGENT_CODEX)["tool_input"]["prompt"]
        == prefixed
    )
    crlf = "fix the parser\r\n\r\nmy note"
    payload = _composing_spawn(monkeypatch, tmp_path, task="fix the parser", note=crlf)
    assert orchestrator.with_verbatim_brief(payload, agent=AGENT_CODEX)["tool_input"]["prompt"] == (
        f"fix the parser\n\n{orchestrator.VERBATIM_BRIEF_NOTE} fix the parser\r\n\r\nmy note"
    )


@pytest.mark.parametrize("retry", [True, False])
def test_retry_flag_skips_composition_for_claude(monkeypatch, tmp_path, retry):
    """After a mod refusal the retry routes as written; without the flag the same note composes."""
    note = "Request: fix the parser\n\nmy note"
    payload = _composing_spawn(monkeypatch, tmp_path, task="fix the parser", note=note)
    payload["_brief_retry"] = retry
    prompt = orchestrator.with_verbatim_brief(payload, agent=AGENT_CLAUDE)["tool_input"]["prompt"]
    assert prompt == (
        note if retry else f"fix the parser\n\n{orchestrator.VERBATIM_BRIEF_NOTE} {note}"
    )


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_note_quoting_part_of_the_request_is_still_composed(monkeypatch, tmp_path, agent):
    """A note that only quotes part of the request inside a longer line is composed."""
    note = "Explain how to fix it later"
    payload = _composing_spawn(monkeypatch, tmp_path, task="fix it", note=note)
    composed = orchestrator.with_verbatim_brief(payload, agent=agent)["tool_input"]["prompt"]
    assert composed == f"fix it\n\n{orchestrator.VERBATIM_BRIEF_NOTE} {note}"


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("ENABLE_SMART_ROUTER_AUTO_MODE", "1"),
        ("CLAUDE_CODE_AUTO_MODE_SERVER", "1"),
        ("DISABLE_TELEMETRY", "1"),
        ("DO_NOT_TRACK", "yes"),
        ("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1"),
    ],
)
def test_claude_attach_promise_is_withheld_by_auto_models_and_review_opt_outs(
    monkeypatch, setting, value
):
    """Auto models and the review opt-outs never attach, even in a permission mode that would.

    The mod never rewrites such a spawn, so the root writes the full brief itself. The
    main TUI is on here, so the withholding comes from the setting under test alone.
    """
    _prompt_route_revision_on(monkeypatch)
    if setting == "ENABLE_SMART_ROUTER_AUTO_MODE":
        session_env.set_session_environment(
            {setting: value, "ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI": "1"}
        )
    else:
        session_env.set_session_environment({"ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI": "1"})
        monkeypatch.setenv(setting, value)
    _priced_root(monkeypatch, AGENT_CLAUDE)
    _stub_router(monkeypatch, AGENT_CLAUDE, "system.ai.gpt-6-luna")
    payload = _prompt_event()
    payload["permission_mode"] = "auto"
    output = orchestrator.hook_output(
        payload, agent=AGENT_CLAUDE, launch=_routing_launch(AGENT_CLAUDE)
    )
    additional = output["hookSpecificOutput"]["additionalContext"]
    assert orchestrator.PROMPT_FULL_BRIEF_CONTEXT[AGENT_CLAUDE] in additional
    assert orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CLAUDE] not in additional
    monkeypatch.setattr(orchestrator, "_claude_request_matches", lambda *_a, **_k: True)
    spawn = {
        **payload,
        "hook_event_name": "PreToolUse",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "ug-smart-router:worker", "prompt": "Do the task."},
    }
    assert orchestrator.with_verbatim_brief(spawn, agent=AGENT_CLAUDE)["tool_input"]["prompt"] == (
        "Do the task."
    )


def test_unreadable_controls_close_the_route_gate(monkeypatch):
    """Unreadable controls close the route gate, as they close the orchestrator: no route runs."""
    _prompt_route_revision_on(monkeypatch)
    session_env.set_session_environment({"ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI": "1"})
    Path(os.environ[session_env.SESSION_ENV_VAR]).write_text("{not json", encoding="utf-8")
    payload = {**_prompt_event(), "permission_mode": "auto"}
    assert (
        orchestrator.routed_prompt_output(
            payload, agent=AGENT_CLAUDE, launch=_routing_launch(AGENT_CLAUDE)
        )
        is None
    )


def test_unreadable_controls_give_the_full_brief_not_an_exception(monkeypatch):
    """A controls file that stops parsing mid-session attaches nothing and raises nothing.

    The main TUI is turned on through the controls first, so the first turn really attaches.
    Once the file breaks, the owner spawn of the next turn must run uncomposed, with the
    request left to the root.
    """
    _prompt_route_revision_on(monkeypatch)
    session_env.set_session_environment({"ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI": "1"})
    _priced_root(monkeypatch, AGENT_CLAUDE)
    _stub_router(monkeypatch, AGENT_CLAUDE, "system.ai.gpt-6-luna")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "_claude_request_matches", lambda *_a, **_k: True)
    spawn_input = {"subagent_type": "ug-smart-router:worker", "prompt": "Do the task."}
    payload = {**_prompt_event(), "permission_mode": "auto"}
    intact = orchestrator.hook_output(
        payload, agent=AGENT_CLAUDE, launch=_routing_launch(AGENT_CLAUDE)
    )
    assert (
        orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CLAUDE]
        in intact["hookSpecificOutput"]["additionalContext"]
    )
    spawn = {
        **payload,
        "hook_event_name": "PreToolUse",
        "tool_name": "Agent",
        "tool_input": spawn_input,
    }
    assert orchestrator.with_verbatim_brief(spawn, agent=AGENT_CLAUDE)["tool_input"]["prompt"] == (
        f"fix the parser\n\n{orchestrator.VERBATIM_BRIEF_NOTE} Do the task."
    )

    Path(os.environ[session_env.SESSION_ENV_VAR]).write_text("{not json", encoding="utf-8")
    broken = {**_prompt_event(), "permission_mode": "auto", "turn_id": "turn2"}
    output = orchestrator.hook_output(
        broken, agent=AGENT_CLAUDE, launch=_routing_launch(AGENT_CLAUDE)
    )
    additional = output["hookSpecificOutput"]["additionalContext"]
    assert additional.strip()
    assert orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CLAUDE] not in additional
    broken_spawn = {
        **broken,
        "hook_event_name": "PreToolUse",
        "tool_name": "Agent",
        "tool_input": spawn_input,
    }
    assert (
        orchestrator.with_verbatim_brief(broken_spawn, agent=AGENT_CLAUDE)["tool_input"]
        == spawn_input
    )


def test_failed_promise_write_gives_the_full_brief(monkeypatch):
    """A promise that cannot be recorded never leaves the turn with the delegate instruction."""
    _prompt_route_revision_on(monkeypatch)
    session_env.set_session_environment({"ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI": "1"})
    _priced_root(monkeypatch, AGENT_CLAUDE)
    _stub_router(monkeypatch, AGENT_CLAUDE, "system.ai.gpt-6-luna")
    monkeypatch.setattr(orchestrator, "promise_brief_attachment", lambda _payload: False)
    payload = {**_prompt_event(), "permission_mode": "auto"}
    output = orchestrator.hook_output(
        payload, agent=AGENT_CLAUDE, launch=_routing_launch(AGENT_CLAUDE)
    )
    additional = output["hookSpecificOutput"]["additionalContext"]
    assert orchestrator.PROMPT_FULL_BRIEF_CONTEXT[AGENT_CLAUDE] in additional
    assert orchestrator.PROMPT_DELEGATE_CONTEXT[AGENT_CLAUDE] not in additional


def test_mod_explorer_roles_match_the_python_hook():
    """The Claude mod's explorer roles stay equal to the hook's, so retries never diverge."""
    import re

    mod = (
        Path(__file__).resolve().parents[1] / "src/ucode/agents/claude_mods/subagent-routing.ts"
    ).read_text(encoding="utf-8")
    found = re.search(r"EXPLORER_SPAWN_ROLES: readonly string\[\] = \[([^\]]*)\]", mod)
    assert found, "the mod declares EXPLORER_SPAWN_ROLES"
    roles = tuple(re.findall(r"'([^']+)'", found.group(1)))
    assert roles == orchestrator.EXPLORER_SPAWN_ROLES


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_prompt_route_revision_routes_the_root(monkeypatch, agent):
    """A per-prompt-route revision session routes its root's prompt.

    The router is called once with the prompt, a cheaper pick is pinned for the
    turn's owner spawn, the root gets the routed delegation instruction, and the
    session's own root model is never the routed pick.
    """
    _prompt_route_revision_on(monkeypatch)
    _priced_root(monkeypatch, agent)
    calls = _stub_router(monkeypatch, agent, "system.ai.gpt-6-luna")
    payload = _prompt_event()
    output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    assert calls == ["fix the parser"]
    additional = output["hookSpecificOutput"]["additionalContext"]
    # The revision inherits a main TUI that hides subagent models, so no Claude spawn
    # attaches the request and the root writes the full brief itself.
    assert orchestrator.PROMPT_FULL_BRIEF_CONTEXT[agent] in additional
    assert orchestrator._prompt_route_claimed(payload)
    pick = json.loads(orchestrator._session_file(payload, "pick").read_text("utf-8"))
    assert pick["model"] == "system.ai.gpt-6-luna"
    assert orchestrator._delegation_marker(payload).is_file()
    root = "databricks-claude-opus-5-5" if agent == AGENT_CLAUDE else "system.ai.gpt-6-2-sol"
    assert orchestrator._orchestrator_context(payload, agent)[0] == root
    assert pick["model"] != root


@pytest.mark.parametrize(
    "agent, pick_model",
    [
        (AGENT_CLAUDE, "databricks-claude-opus-5-5"),  # The root itself: 1.670 vs 1.670.
        (AGENT_CLAUDE, "databricks-claude-sonnet-5-5"),  # 0.835, exactly half of 1.670.
        (AGENT_CODEX, "system.ai.gpt-6-1-terra"),  # 0.4175, half of Sol's 0.835.
    ],
)
@pytest.mark.parametrize("legacy", [False, True], ids=["revision", "legacy-opt-in"])
def test_prompt_route_revision_native_at_half_the_root(monkeypatch, agent, pick_model, legacy):
    """A revision pick at or above half the root's blended rate runs native.

    The native instruction keeps an explicit user request for a subagent, a named
    agent or a named model honored, and nothing is pinned for the turn.
    """
    if legacy:
        _enable_orchestration(monkeypatch, version="")
        for name in (
            "ENABLE_SMART_ROUTING_SUBAGENT_ONLY",
            "ENABLE_SMART_ROUTER_ORCHESTRATOR",
            "ENABLE_SMART_ROUTER_PROMPT_ROUTE",
        ):
            monkeypatch.setenv(name, "1")
    else:
        _prompt_route_revision_on(monkeypatch)
    _priced_root(monkeypatch, agent)
    calls = _stub_router(monkeypatch, agent, pick_model)
    payload = _prompt_event()
    with config.version_scope():
        output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    assert calls == ["fix the parser"]
    additional = output["hookSpecificOutput"]["additionalContext"]
    # The native verdict; the unrouted forced instruction never rides along.
    assert orchestrator.NATIVE_TURN_INSTRUCTION_PROMPT_ROUTE in additional
    assert orchestrator.NATIVE_TURN_INSTRUCTION not in additional
    assert orchestrator.UNROUTED_DELEGATE_CONTEXT not in additional
    if agent == AGENT_CLAUDE:
        assert orchestrator.PROMPT_DELEGATE_CONTEXT[agent] not in additional
    assert orchestrator.PROMPT_FULL_BRIEF_CONTEXT[agent] not in additional
    assert not orchestrator._session_file(payload, "pick").exists()
    assert not orchestrator._delegation_marker(payload).exists()
    root = "databricks-claude-opus-5-5" if agent == AGENT_CLAUDE else "system.ai.gpt-6-2-sol"
    assert orchestrator._orchestrator_context(payload, agent)[0] == root


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize(
    "failure", ["router_raises", "unpriced_root"], ids=["router-raises", "unpriced-root"]
)
def test_prompt_route_revision_failed_route_answers_standing(monkeypatch, agent, failure):
    """A revision route that fails answers the prompt with the standing context.

    A router call that raises, or a session without its root's identity or rates,
    never blocks the prompt and never falls back to the forced unrouted
    instruction: no verdict, no pinned pick, and the standing context answers.
    """
    from ucode.smart_routing import codex_routing, v2
    from ucode.smart_routing import prompt_route as prompt_route_module

    _prompt_route_revision_on(monkeypatch)
    if failure == "router_raises":
        calls: list[str] = []

        def raising_router(*args, **_kwargs):
            calls.append(args[2])
            raise RuntimeError("routes:select is down")

        _priced_root(monkeypatch, agent)
        if agent == AGENT_CLAUDE:
            monkeypatch.setattr(v2, "request_claude_routing_decision", raising_router)
        else:
            monkeypatch.setattr(codex_routing, "request_routing_decision", raising_router)
        monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *args, **_k: "token")
    else:
        calls = _stub_router(monkeypatch, agent, "system.ai.gpt-6-luna")
    payload = _prompt_event()
    output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    _assert_standing(output, payload, agent=agent)
    if failure == "router_raises":
        # The route ran and reached the router before it raised.
        assert calls == ["fix the parser"]
    else:
        assert calls == []
    assert not orchestrator._session_file(payload, "pick").exists()
    additional = output["hookSpecificOutput"]["additionalContext"]
    assert orchestrator.UNROUTED_DELEGATE_CONTEXT not in additional
    assert orchestrator.PROMPT_FULL_BRIEF_CONTEXT[agent] not in additional


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize("toggle", ["orchestrator_off", "routing_off"])
def test_prompt_route_revision_off_toggles_make_no_router_calls(monkeypatch, agent, toggle):
    """With the orchestrator or the session's routing off, no prompt routes."""
    from ucode.smart_routing import v2

    _prompt_route_revision_on(monkeypatch)
    if toggle == "orchestrator_off":
        # Drop the selector so the consumed preset cannot expand back over the toggle.
        monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
        monkeypatch.setenv("ENABLE_SUBAGENT_ROUTING", "1")
    else:
        # Drop the selector so the consumed preset cannot expand back over the
        # toggle: the session's routing itself is off, while its prompt-route
        # flag stays on so the routing-off gate is the only barrier left.
        monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
        monkeypatch.setenv("ENABLE_SMART_ROUTER_PROMPT_ROUTE", "1")
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "0")
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "0")
    _priced_root(monkeypatch, agent)
    calls = _stub_router(monkeypatch, agent, "system.ai.gpt-6-luna")
    payload = _prompt_event()
    output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    assert calls == []
    assert not orchestrator._prompt_route_claimed(payload)
    assert not orchestrator._session_file(payload, "pick").exists()
    assert output is not None
    additional = output["hookSpecificOutput"]["additionalContext"]
    # No verdict of any kind is injected: not the routed delegate instruction,
    # not the native one, not the unrouted forced instruction.
    assert orchestrator.PROMPT_FULL_BRIEF_CONTEXT[agent] not in additional
    assert orchestrator.NATIVE_TURN_INSTRUCTION not in additional
    assert orchestrator.NATIVE_TURN_INSTRUCTION_PROMPT_ROUTE not in additional
    assert orchestrator.UNROUTED_DELEGATE_CONTEXT not in additional
    if agent == AGENT_CLAUDE:
        assert orchestrator.PROMPT_DELEGATE_CONTEXT[agent] not in additional


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_v0_first_prompt_preset_keeps_main_prompt_routing(monkeypatch, agent):
    """first_prompt_and_subagent_orch_v0 keeps its origin/main prompt routing.

    V2 routing owns the root's prompt on this _v0 preset, exactly as before
    the revision sets existed: its prompts route with no set entry, and the
    launch hold's shape is preserved.
    """
    _enable_orchestration(monkeypatch, version=config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    _priced_root(monkeypatch, agent)
    calls = _stub_router(monkeypatch, agent, "system.ai.gpt-6-luna")
    payload = _prompt_event()
    orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    assert calls == ["fix the parser"]
    assert orchestrator._prompt_route_claimed(payload)


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_legacy_no_selector_v2_orchestrator_session_routes_prompts(monkeypatch, agent):
    """A no-selector V2+orchestrator session keeps its origin/main prompt routing.

    Raw routing flags with no version selector have no revision record and no
    prompt-route revision; the first-prompt hold's condition still routes the
    prompt, exactly as on main.
    """
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    controls: dict[str, str] = {}
    session_env.start_session(controls)
    for key, value in controls.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "0")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    _priced_root(monkeypatch, agent)
    calls = _stub_router(monkeypatch, agent, "system.ai.gpt-6-luna")
    payload = _prompt_event()
    orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    assert calls == ["fix the parser"]
    assert orchestrator._prompt_route_claimed(payload)


@pytest.mark.parametrize(
    "version",
    [
        config.SUBAGENT_ORCH_V0,
        config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0,
        config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL,
    ],
)
@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_v0_revision_with_a_routing_launch_makes_no_router_call(monkeypatch, agent, version):
    """These pre-revision versions keep their prompts unrouted, exactly as before.

    With a routing launch and the orchestrator on, these revisions still make
    no routes:select — the per-prompt route is revision-scoped, and these
    names predate the revisions that carry it.
    """
    _enable_orchestration(monkeypatch, version=version)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    _priced_root(monkeypatch, agent)
    calls = _stub_router(monkeypatch, agent, "system.ai.gpt-6-luna")
    payload = _prompt_event()
    output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    assert output is not None
    assert calls == []
    assert not orchestrator._prompt_route_claimed(payload)
    assert not orchestrator._session_file(payload, "pick").exists()
    additional = output["hookSpecificOutput"]["additionalContext"]
    assert orchestrator.NATIVE_TURN_INSTRUCTION_PROMPT_ROUTE not in additional
    assert orchestrator.PROMPT_FULL_BRIEF_CONTEXT[agent] not in additional
    if agent == AGENT_CODEX:
        # The Codex root still gets the forced delegation instruction an
        # unrouted prompt delivers, exactly as before the revisions: the
        # owner's model is chosen at spawn time, the unrouted text keeps the
        # standing workflow's broad inline guidance (the narrow easy-task
        # escape is the routed texts' alone), and the instruction rides over
        # the standing workflow.
        assert orchestrator.UNROUTED_DELEGATE_CONTEXT in additional
        assert orchestrator.CODEX_ONE_OWNER_NOTE.strip() in additional
        assert orchestrator.INLINE_TASK_GUIDANCE in additional
        assert "Smart Router Orchestrator is on for this session" in additional
    else:
        # And the Claude root keeps its standing delivery context, with none of
        # the Codex forced-delegation text leaking across agents.
        assert orchestrator.UNROUTED_DELEGATE_CONTEXT not in additional
        assert orchestrator.CONTEXT_ID_PREFIX in additional
        assert orchestrator.PROMPT_DELEGATE_CONTEXT[agent] not in additional
        assert orchestrator.NATIVE_TURN_INSTRUCTION not in additional


def test_claude_launch_without_route_options_routes_no_prompt_and_pins_nothing(monkeypatch):
    """A Claude launch without route options routes no prompt and pins no pick.

    The root keeps its standing delivery and gets no instruction of any kind.
    """
    _prompt_route_revision_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CLAUDE)
    calls = _stub_router(monkeypatch, AGENT_CLAUDE, "system.ai.gpt-6-luna")
    payload = _prompt_event()
    output = orchestrator.hook_output(payload, agent=AGENT_CLAUDE, launch=None)
    assert calls == []
    assert not orchestrator._prompt_route_claimed(payload)
    assert not orchestrator._session_file(payload, "pick").exists()
    assert output is not None
    additional = output["hookSpecificOutput"]["additionalContext"]
    for instruction in (
        orchestrator.PROMPT_FULL_BRIEF_CONTEXT[AGENT_CLAUDE],
        orchestrator.NATIVE_TURN_INSTRUCTION_PROMPT_ROUTE,
        *orchestrator.PROMPT_DELEGATE_CONTEXT.values(),
    ):
        assert instruction not in additional
    assert orchestrator.CONTEXT_ID_PREFIX in additional


def test_routing_off_codex_prompt_gets_no_unrouted_instruction(monkeypatch):
    """A session whose routing is off entirely never activates the instruction.

    The instruction follows the standing context's own gate, so routing off
    entirely — flag or not — never activates the delegation workflow, and the
    standing answer covers the prompt.
    """
    _prompt_route_revision_on(monkeypatch)
    # Drop the selector so the preset cannot expand back over the routing-off flags.
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "0")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "0")
    _priced_root(monkeypatch, AGENT_CODEX)
    calls = _stub_router(monkeypatch, AGENT_CODEX, "system.ai.gpt-6-luna")
    payload = _prompt_event()
    output = orchestrator.hook_output(
        payload, agent=AGENT_CODEX, launch=_routing_launch(AGENT_CODEX)
    )
    assert calls == []
    additional = output["hookSpecificOutput"]["additionalContext"]
    assert orchestrator.UNROUTED_DELEGATE_CONTEXT not in additional


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_a_session_prompt_route_off_beats_a_capable_revision(monkeypatch, agent):
    """A session override applies after the version: an explicit 0 turns the route off.

    The launch gate still requires the flag on, so the hook must agree: a
    capable revision with the session's prompt-route override off makes no
    router call, claims nothing and pins no pick.
    """
    _prompt_route_revision_on(monkeypatch)
    # The session's own controls carry the explicit off, applied after the
    # version resolution like every other routing override.
    with open(os.environ["UCODE_SESSION_ENV_FILE"]) as handle:
        controls = json.load(handle)
    controls["ENABLE_SMART_ROUTER_PROMPT_ROUTE"] = "0"
    with open(os.environ["UCODE_SESSION_ENV_FILE"], "w") as handle:
        json.dump(controls, handle)
    _priced_root(monkeypatch, agent)
    calls = _stub_router(monkeypatch, agent, "system.ai.gpt-6-luna")
    payload = _prompt_event()
    output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    assert calls == []
    assert not orchestrator._prompt_route_claimed(payload)
    assert not orchestrator._session_file(payload, "pick").exists()
    additional = output["hookSpecificOutput"]["additionalContext"]
    if agent == AGENT_CODEX:
        # The session still orchestrates, so the root keeps the forced
        # delegation instruction an unrouted Codex prompt gets.
        assert orchestrator.UNROUTED_DELEGATE_CONTEXT in additional
    else:
        assert orchestrator.CONTEXT_ID_PREFIX in additional


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_an_unknown_selector_keeps_the_legacy_prompt_route_flag(monkeypatch, agent):
    """An unknown selector is a no-op, so the inherited prompt-route flag still routes.

    A subagent-only session with the flag on would silently lose its prompt
    route if the unknown selector were read as a revision: like a launch
    without one, the legacy flag decides.
    """
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    controls: dict[str, str] = {}
    session_env.start_session(controls)
    for key, value in controls.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_PROMPT_ROUTE", "1")
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "unknown_v99")
    _priced_root(monkeypatch, agent)
    calls = _stub_router(monkeypatch, agent, "system.ai.gpt-6-luna")
    payload = _prompt_event()
    orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    assert calls == ["fix the parser"]
    assert orchestrator._prompt_route_claimed(payload)


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_prompt_route_revision_off_controls_make_no_router_calls(monkeypatch, agent):
    """A revision session whose controls were turned off routes no prompt.

    Unlike the raw-flag routing-off case, the version selector stays set and
    the off state arrives through the session controls file — exactly main's
    wholesale key clear — so the gate closes through the controls read, not the
    inherited environment: no router call, no claim, no pick.
    """
    _prompt_route_revision_on(monkeypatch)
    _priced_root(monkeypatch, agent)
    # Main's routing-off controls: exactly the session-visible keys, zeroed.
    controls = {}
    session_env.start_session(controls)
    with open(os.environ["UCODE_SESSION_ENV_FILE"], "w") as handle:
        json.dump(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"), handle)
    calls = _stub_router(monkeypatch, agent, "system.ai.gpt-6-luna")
    payload = _prompt_event()
    output = orchestrator.hook_output(payload, agent=agent, launch=_routing_launch(agent))
    assert calls == []
    assert not orchestrator._prompt_route_claimed(payload)
    assert not orchestrator._session_file(payload, "pick").exists()
    assert output is not None
    additional = output["hookSpecificOutput"]["additionalContext"]
    for verdict in (
        orchestrator.NATIVE_TURN_INSTRUCTION,
        orchestrator.NATIVE_TURN_INSTRUCTION_PROMPT_ROUTE,
        orchestrator.UNROUTED_DELEGATE_CONTEXT,
        *orchestrator.PROMPT_DELEGATE_CONTEXT.values(),
    ):
        assert verdict not in additional


def test_first_prompt_explanation_reaches_codex_owner(monkeypatch, tmp_path):
    from ucode.smart_routing import codex_routing, routing, session_log

    _prompt_routing_on(monkeypatch)
    _priced_root(monkeypatch, AGENT_CODEX)
    explanation = {"summary": "Chosen by a refinement rule."}
    prompt = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "turn_id": "turn1",
        "prompt": "fix the parser",
    }
    orchestrator.record_codex_first_prompt_decision(
        "s1",
        prompt["prompt"],
        routing.RoutingDecision(model="system.ai.glm-5-3-flash", explanation=explanation),
    )
    assert (
        orchestrator.hook_output(prompt, agent=AGENT_CODEX, launch=_routing_launch(AGENT_CODEX))
        is not None
    )
    spawn = {"session_id": "s1", "tool_input": {"agent_type": "worker", "message": "fix it"}}
    assert orchestrator.pinned_pick(spawn, agent=AGENT_CODEX).explanation == explanation
    monkeypatch.setattr(codex_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "sessions")
    output = codex_routing.route_pre_tool_use(
        {**spawn, "tool_name": "spawn_agent", "tool_use_id": "t1"},
        workspace="https://example.com",
        token="token",
        available_models=["system.ai.glm-5-3-flash"],
        audit_decision=True,
    )
    (record,) = session_log.read_decisions("codex", "s1")
    assert record["explanation"] == explanation
    assert explanation["summary"] in output["hookSpecificOutput"]["additionalContext"]
    assert record["decision_id"] in output["hookSpecificOutput"]["additionalContext"]


def test_codex_wait_guidance_caps_time_and_reports_timeout():
    assert str(cli.CODEX_MAX_WAIT_MS) in SHIPPED_SKILL
    assert "status line" in SHIPPED_SKILL
    assert "elapsed" in SHIPPED_SKILL
    assert "Use the maximum documented wait duration" not in SHIPPED_SKILL
