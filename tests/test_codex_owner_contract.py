"""Offline tests for the hook-delivered Codex orchestration owner contract."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from tests.owners import TestOwner
from ucode import skills
from ucode.constants import (
    AGENT_CLAUDE,
    AGENT_CODEX,
    SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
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


@pytest.mark.owner(test_owner=TestOwner.ARNAVSINGHVI11)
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


@pytest.mark.owner(test_owner=TestOwner.ARNAVSINGHVI11)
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


@pytest.mark.owner(test_owner=TestOwner.ARNAVSINGHVI11)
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


@pytest.mark.owner(test_owner=TestOwner.ARNAVSINGHVI11)
def test_claude_context_carries_the_workflow_without_the_codex_appendix(monkeypatch):
    context = _context(monkeypatch, agent=AGENT_CLAUDE, version=config.SUBAGENT_ORCH_V1)

    assert "Smart Router Orchestrator is on for this session" in context
    assert orchestrator.CLAUDE_AGENT_DESCRIPTION in context
    # Claude children receive their contract in the Task prompt, not this appendix.
    assert FORWARDING_INSTRUCTION not in context


@pytest.mark.owner(test_owner=TestOwner.ARNAVSINGHVI11)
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


@pytest.mark.owner(test_owner=TestOwner.ARNAVSINGHVI11)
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


@pytest.mark.owner(test_owner=TestOwner.ARNAVSINGHVI11)
def test_bound_owner_contract_skips_skills_without_contract_markers():
    assert (
        bound_owner_contract({"body": NO_MARKER_SKILL, "sha256": _digest(NO_MARKER_SKILL)}) is None
    )


@pytest.mark.owner(test_owner=TestOwner.ARNAVSINGHVI11)
def test_shipped_skill_carries_at_most_one_intact_owner_contract():
    if CONTRACT_MARKER in SHIPPED_SKILL:
        assert (
            bound_owner_contract({"body": SHIPPED_SKILL, "sha256": _digest(SHIPPED_SKILL)})
            is not None
        )
    else:
        assert "<!-- DELEGATED_OWNER_CONTRACT_END -->" not in SHIPPED_SKILL
