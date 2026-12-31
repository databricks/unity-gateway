"""The opt-in Codex workflow fits the native hook budget without losing routing rules."""

import io
import json
import os
import shlex
import subprocess
import sys
from decimal import Decimal

import pytest

from ucode.constants import AGENT_CLAUDE, AGENT_CODEX, SMART_ROUTER_CONFIG_VERSION_ENV_VAR
from ucode.smart_routing import config, orchestrator, session_env

REVISION = config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_CODEX_V0
BUDGET = orchestrator.CODEX_HOOK_OUTPUT_BUDGET_BYTES
DELEGATE_FACTS = ("delegate this whole task now",)
WORKFLOW_FACTS = (
    'agent_type "reviewer"',
    "one owner",
    "do not split",
    "do not read files first",
    "owner contract",
    "do not poll",
    "wait_agent",
    "model",
    "reasoning_effort",
    "acceptance criteria",
    "user",
    "routing controls",
    "providers, credentials, permissions, sandbox",
    "routing is off",
    "implementation owner owns discovery",
    "read-only investigation",
    "explorer",
    "researcher",
    "tester",
    "does not delegate",
    "evidence obligations",
    "execution contract",
    "same execution contract when working directly",
    "Luna",
    "schema without overrides",
    "sources, a deadline or request budget",
    "explicit model choices",
    "exact model",
    "Permission, authentication or capacity errors",
    "never replace it",
    "Only a spawn rejected",
    "600000 ms",
    "Resume a yielded wait cell",
    "required artifacts, edit diffs and tests",
    "citations, qualifications and limitations",
    "do not infer model routing",
)


def _run_hook(monkeypatch, tmp_path, revision, *, delegate):
    env = dict(os.environ)
    env[SMART_ROUTER_CONFIG_VERSION_ENV_VAR] = revision
    session_env.start_session(env, directory=tmp_path)
    session_env.record_session_revision(revision, env=env)
    config.apply_config(env, agent=AGENT_CODEX)
    # Disable prompt-time selection to exercise the real non-network delegate path.
    session_env.set_session_environment({"ENABLE_SMART_ROUTER_PROMPT_ROUTE": "0"}, env=env)
    hooks = {}
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, revision)
    orchestrator.sync_hooks(
        hooks, agent=AGENT_CODEX, launch={"host": "https://example.com"} if delegate else None
    )
    command = shlex.split(hooks["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"])
    result = subprocess.run(
        command,
        input=json.dumps(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "fix parser"}
        ),
        env=env,
        text=True,
        capture_output=True,
        check=True,
        timeout=20,
    )
    return result.stdout, json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]


def test_compact_codex_revision_preserves_v3_capabilities():
    assert config.known_revision(REVISION)
    for agent in (AGENT_CLAUDE, AGENT_CODEX):
        assert config.resolve_environment(
            {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: REVISION}, agent=agent
        ) == (
            config.resolve_environment(
                {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3},
                agent=agent,
            )
        )
    assert config.routed_effort_accepted(REVISION, {})
    assert config.attachment_context_accepted(REVISION, {})
    assert orchestrator.claude_agent_description(REVISION) == orchestrator.claude_agent_description(
        config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3
    )
    assert orchestrator.active_context(AGENT_CLAUDE, revision=REVISION) == (
        orchestrator.active_context(
            AGENT_CLAUDE, revision=config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3
        )
    )


@pytest.mark.parametrize("delegate", [True, False])
def test_compact_codex_hook_fits_and_keeps_routing_contract(monkeypatch, tmp_path, delegate):
    stdout, context = _run_hook(monkeypatch, tmp_path, REVISION, delegate=delegate)
    assert len(stdout.encode()) <= BUDGET
    assert len(context.encode()) <= BUDGET
    assert "Warning: truncated output" not in context
    assert context.splitlines()[-1].startswith("Full workflow: ")
    for fact in (*DELEGATE_FACTS, *WORKFLOW_FACTS) if delegate else WORKFLOW_FACTS:
        assert fact in context
    skill = orchestrator.skills.skill_entrypoint(orchestrator.skill_directory(), AGENT_CODEX)
    assert context.splitlines()[-1] == f"Full workflow: {skill}"
    workflow = skill.read_text(encoding="utf-8")
    contract = (
        workflow.split("<!-- DELEGATED_OWNER_CONTRACT_BEGIN -->", 1)[1]
        .split("<!-- DELEGATED_OWNER_CONTRACT_END -->", 1)[0]
        .strip()
    )
    assert contract in context


@pytest.mark.parametrize(
    ("path_bytes", "component", "contract_extra", "windows_path", "retain_contract"),
    [
        (0, "x", 0, "", True),
        (1450, "x", 0, "", True),
        (2300, "x", 0, "", True),
        (1000, "é", 0, "", True),
        (2300, "x", 1600, "", True),
        (2300, "x", 1600, "separators", True),
        (2300, "x", 1600, "dense", False),
        (1450, "x", BUDGET, "", False),
    ],
)
def test_routed_codex_hook_keeps_compact_context(
    monkeypatch,
    tmp_path,
    capsys,
    path_bytes,
    component,
    contract_extra,
    windows_path,
    retain_contract,
):
    if path_bytes:
        skill = orchestrator.skills.skill_entrypoint(orchestrator.skill_directory(), AGENT_CODEX)
        directory = tmp_path
        while len(str(directory).encode()) < path_bytes:
            directory /= component * (120 if component == "x" else 60)
        directory.mkdir(parents=True)
        workflow = skill.read_text(encoding="utf-8")
        workflow = workflow.replace(
            "<!-- DELEGATED_OWNER_CONTRACT_END -->",
            "x" * contract_extra + "\n<!-- DELEGATED_OWNER_CONTRACT_END -->",
        )
        entrypoint = directory / "SKILL.codex.md"
        entrypoint.write_text(workflow, encoding="utf-8")
        monkeypatch.setattr(orchestrator, "skill_directory", lambda: directory)
        if windows_path:
            display_path = (
                "C:\\Users\\runneradmin\\AppData\\Local\\Temp\\"
                + str(entrypoint).lstrip("/").replace("/", "\\")
                if windows_path == "separators"
                else "C:\\" + "a\\" * 1150 + "SKILL.codex.md"
            )

            class WindowsEntrypoint:
                name = "SKILL.codex.md"

                def __str__(self):
                    return display_path

                def read_text(self, *, encoding):
                    return entrypoint.read_text(encoding=encoding)

            monkeypatch.setattr(
                orchestrator.skills, "skill_entrypoint", lambda *_: WindowsEntrypoint()
            )
    env = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: REVISION}
    session_env.start_session(env, directory=tmp_path)
    session_env.record_session_revision(REVISION, env=env)
    config.apply_config(env, agent=AGENT_CODEX)
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(orchestrator, "_orchestrator_context", lambda *_: ("root", {"rates": 1}))
    monkeypatch.setattr(
        orchestrator, "_blended", lambda _prices, model: Decimal(10 if model == "root" else 1)
    )
    monkeypatch.setattr(
        orchestrator,
        "take_codex_first_prompt_decision",
        lambda _: {"model": "child", "rationale": "", "route_options": []},
    )
    monkeypatch.setattr(
        sys, "argv", ["orchestrator", "--agent", "codex", "--host", "https://example.com"]
    )
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "fix parser"}
            )
        ),
    )
    orchestrator.main()
    stdout = capsys.readouterr().out
    context = json.loads(stdout)["hookSpecificOutput"]["additionalContext"]
    assert context.startswith(orchestrator.PROMPT_FULL_BRIEF_CONTEXT[AGENT_CODEX])
    assert context.splitlines()[-1] == (
        f"Full workflow: {orchestrator.skills.skill_entrypoint(orchestrator.skill_directory(), AGENT_CODEX)}"
    )
    assert "UCODE_SMART_ROUTER_PYTHON" not in context
    assert len(context.encode()) <= BUDGET
    assert len(stdout.encode()) <= BUDGET
    if contract_extra and retain_contract:
        assert "x" * contract_extra in context
    elif contract_extra:
        assert "x" * contract_extra not in context
        assert "read the owner contract before delegating" in context
        assert "don't use subagents" in context
    for fact in (*DELEGATE_FACTS, *WORKFLOW_FACTS):
        assert fact in context, fact
    if not retain_contract:
        noted = orchestrator.active_context(AGENT_CODEX, revision=REVISION, note="Session note.\n")
        assert "Session note." in noted
        assert "don't use subagents" in noted
        assert noted.splitlines()[-1] == context.splitlines()[-1]
        if windows_path == "dense":
            assert "x" * contract_extra in noted
        else:
            assert "read the owner contract before delegating" in noted


@pytest.mark.parametrize("event", ["UserPromptSubmit", "SessionStart"])
def test_compact_hook_supersedes_stale_context_when_unavailable(monkeypatch, tmp_path, event):
    env = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: REVISION}
    session_env.start_session(env, directory=tmp_path)
    session_env.record_session_revision(REVISION, env=env)
    config.apply_config(env, agent=AGENT_CODEX)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    skill = orchestrator.skills.skill_entrypoint(orchestrator.skill_directory(), AGENT_CODEX)
    directory = tmp_path
    while len(json.dumps(str(directory / "SKILL.codex.md")).encode()) <= BUDGET:
        directory /= "é" * 60
    directory.mkdir(parents=True)
    (directory / "SKILL.codex.md").write_bytes(skill.read_bytes())
    assert len(json.dumps(str(directory / "SKILL.codex.md")).encode()) > BUDGET
    monkeypatch.setattr(orchestrator, "skill_directory", lambda: directory)
    assert orchestrator.active_context(AGENT_CODEX, revision=REVISION) is None
    output = orchestrator.hook_output(
        {"hook_event_name": event, "source": "compact", "session_id": "s1", "prompt": "fix"},
        agent=AGENT_CODEX,
    )
    assert output["hookSpecificOutput"]["hookEventName"] == event
    context = output["hookSpecificOutput"]["additionalContext"]
    assert "supersedes earlier" in context
    assert "directly" in context


def test_other_codex_revisions_keep_full_context():
    revisions = config.known_revisions()
    assert REVISION in revisions, "compact Codex revision is missing from the public revision list"
    expected = orchestrator.active_context(AGENT_CODEX)
    for revision in revisions:
        if revision != REVISION:
            assert orchestrator.active_context(AGENT_CODEX, revision=revision) == expected, revision


def test_default_codex_hook_is_unchanged(monkeypatch, tmp_path):
    stdout, context = _run_hook(
        monkeypatch, tmp_path, config.DEFAULT_ENABLED_VERSION, delegate=True
    )
    assert context == (
        orchestrator.UNROUTED_DELEGATE_CONTEXT
        + orchestrator.CODEX_ONE_OWNER_NOTE
        + "\n\n"
        + orchestrator.active_context(AGENT_CODEX)
    )
    assert json.loads(stdout)["hookSpecificOutput"]["additionalContext"] == context


def test_default_codex_context_states_the_spawn_rule_before_the_role_table():
    # Codex cuts the middle of an oversized hook output; a root that kept only the role table's
    # "Codex default" column pinned that model and skipped routing.
    context = orchestrator.active_context(AGENT_CODEX)
    role_table = context.index("| explorer |")
    rule = context.index(orchestrator.CODEX_SPAWN_MODEL_RULE)
    assert rule < role_table
    assert "Omit `model` and `reasoning_effort`" in context[rule:role_table]
    assert "only when the user, AGENTS.md or a skill names one" in context[rule:role_table]
    assert orchestrator.CODEX_SPAWN_MODEL_RULE not in orchestrator.active_context(AGENT_CLAUDE)
