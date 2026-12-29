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

REVISION = "subagent_orch_v0_router_policies_v3_compact_codex_v0"
FACTS = (
    "delegate this whole task now",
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
    "do not poll",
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
                {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.DEFAULT_ENABLED_VERSION}, agent=agent
            )
        )
    assert config.routed_effort_accepted(REVISION, {})
    assert config.attachment_context_accepted(REVISION, {})
    assert orchestrator.claude_agent_description(REVISION) == orchestrator.claude_agent_description(
        config.DEFAULT_ENABLED_VERSION
    )
    assert orchestrator.active_context(AGENT_CLAUDE, revision=REVISION) == (
        orchestrator.active_context(AGENT_CLAUDE, revision=config.DEFAULT_ENABLED_VERSION)
    )


@pytest.mark.parametrize("delegate", [True, False])
def test_compact_codex_hook_fits_and_keeps_routing_contract(monkeypatch, tmp_path, delegate):
    stdout, context = _run_hook(monkeypatch, tmp_path, REVISION, delegate=delegate)
    assert len(stdout.encode()) <= 9000
    assert len(context.encode()) <= 9000
    # Codex 0.171.0 counts ceil(UTF-8 bytes / 4) and spills above 2,500 per context.
    assert (len(context.encode()) + 3) // 4 <= 2500
    assert "Warning: truncated output" not in context
    assert context.splitlines()[-1].startswith("Full workflow: ")
    for fact in FACTS if delegate else FACTS[5:]:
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
    ("path_bytes", "component", "full_path"),
    [(0, "x", True), (1450, "x", True), (2300, "x", False), (1000, "é", False)],
)
def test_routed_codex_hook_keeps_compact_context(
    monkeypatch, tmp_path, capsys, path_bytes, component, full_path
):
    if path_bytes:
        skill = orchestrator.skills.skill_entrypoint(orchestrator.skill_directory(), AGENT_CODEX)
        directory = tmp_path
        while len(str(directory).encode()) < path_bytes:
            directory /= component * (120 if component == "x" else 60)
        directory.mkdir(parents=True)
        (directory / "SKILL.codex.md").write_bytes(skill.read_bytes())
        monkeypatch.setattr(orchestrator, "skill_directory", lambda: directory)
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
    if full_path:
        assert context.splitlines()[-1] == (
            f"Full workflow: {orchestrator.skills.skill_entrypoint(orchestrator.skill_directory(), AGENT_CODEX)}"
        )
    else:
        pointer = context.splitlines()[-1]
        assert pointer.startswith("Full workflow: resolve the installed path with ")
        script = pointer.split(' and -c "', 1)[1].removesuffix('"')
        resolved = subprocess.run(
            [env[session_env.SESSION_PYTHON_ENV_VAR], "-c", script],
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
        assert resolved.stdout.strip() == str(skill)
    assert len(context.encode()) <= 9000
    assert len(stdout.encode()) <= 9000
    for fact in FACTS:
        assert fact in context


def test_other_codex_revisions_keep_full_context():
    expected = orchestrator.active_context(AGENT_CODEX)
    for revision in vars(config).values():
        if isinstance(revision, str) and config.known_revision(revision) and revision != REVISION:
            assert orchestrator.active_context(AGENT_CODEX, revision=revision) == expected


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
