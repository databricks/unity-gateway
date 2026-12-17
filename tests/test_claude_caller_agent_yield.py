"""The orchestrator's step-aside when the caller's own agent types direct the session."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

from tests.test_claude_smart_routing_v2 import (
    _INSTALLED_SKILL,
    _context,
    _prompt_payload,
    _skill_call,
    _skill_context,
    _todays_context,
    _user_line,
    _write_lines,
)

# The redundant spellings re-export the shared fixtures: pytest resolves a fixture
# parameter against the name the fixture is bound to in this module.
from tests.test_claude_smart_routing_v2 import (
    _isolate_session_logs as _isolate_session_logs,
)
from tests.test_claude_smart_routing_v2 import (
    skill_session as skill_session,
)
from ucode import claude_answer_delivery
from ucode.smart_routing import orchestrator, routing, session_env, v2

# A factory's own plugin agent, the spawn shape the caller-agent yield steps aside for.
_CALLER_PLUGIN_AGENT = "query-execution-tools:qe-autodebug-lens"


def _agent_call(subagent_type: str) -> dict:
    return {
        "type": "assistant",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "name": "Task",
                    "input": {"subagent_type": subagent_type, "prompt": "run the case"},
                }
            ]
        },
    }


def _caller_agents_context() -> str:
    return claude_answer_delivery.UNAVAILABLE_CONTEXT + "\n\n" + orchestrator.CALLER_AGENTS_CONTEXT


def _caller_mention_context() -> str:
    return (
        claude_answer_delivery.UNAVAILABLE_CONTEXT
        + "\n\n"
        + orchestrator.CALLER_AGENT_MENTION_CONTEXT
    )


def _disabled_context() -> str:
    # The answer-delivery prefix rides the enabled branch, so the off context stands alone.
    return orchestrator.DISABLED_CONTEXT


def _install_plugin_agent(session: Path) -> None:
    """One installed plugin agent, as Claude Code's plugin cache holds them."""
    agent = (
        session
        / "home"
        / ".claude"
        / "plugins"
        / "cache"
        / "market"
        / "query-execution-tools"
        / "1.0.0"
        / "agents"
        / "qe-autodebug-lens.md"
    )
    agent.parent.mkdir(parents=True)
    agent.write_text(
        "---\nname: qe-autodebug-lens\ndescription: run a lens\n---\n# lens\n",
        encoding="utf-8",
    )


def _launch_plugin(session: Path) -> Path:
    """A plugin directory the launch loaded through ``--plugin-dir``, absent from the cache."""
    root = session / "plugins" / "factory"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "factory"}), encoding="utf-8"
    )
    (root / "agents").mkdir()
    (root / "agents" / "lens.md").write_text("---\nname: lens\n---\n# lens\n", encoding="utf-8")
    return root


class TestCallerAgentYield:
    def _compact_payload(self, transcript: Path) -> dict:
        return {
            "hook_event_name": "SessionStart",
            "source": "compact",
            "session_id": "s1",
            "cwd": str(transcript.parent),
            "transcript_path": str(transcript),
        }

    def test_caller_agent_spawn_supersedes_the_standing_context(self, skill_session):
        _install_plugin_agent(skill_session)
        transcript = _write_lines(skill_session / "t.jsonl", _agent_call(_CALLER_PLUGIN_AGENT))
        assert _context(_prompt_payload(transcript)) == _caller_agents_context()
        assert _context(self._compact_payload(transcript)) == _caller_agents_context()

    def test_prompt_naming_a_caller_agent_steps_aside_on_the_same_turn(self, skill_session):
        # A plugin the launch loaded through --plugin-dir, with no cache entry: the
        # recorded roots answer the mention before any spawn is recorded.
        root = _launch_plugin(skill_session)
        orchestrator.record_caller_plugin_roots(
            session_env.session_env_path(), ["--plugin-dir", str(root), "--print"]
        )
        transcript = _write_lines(skill_session / "t.jsonl", _user_line("hi"))
        payload = _prompt_payload(transcript, prompt="Run the factory: factory:lens for each case.")
        assert _context(payload) == _caller_mention_context()
        # A sentence-final period is punctuation, not part of the type name.
        payload = _prompt_payload(transcript, prompt="Run the factory with factory:lens.")
        assert _context(payload) == _caller_mention_context()

    def test_builtin_and_ug_agent_spawns_keep_the_workflow(self, skill_session):
        # The excluded types carry installed definitions, so the exclusions, not missing
        # files, keep the workflow.
        project = skill_session / ".claude" / "agents"
        project.mkdir(parents=True)
        for name in ("general-purpose", "Explore", "fork"):
            (project / f"{name}.md").write_text(f"---\nname: {name}\n---\n# agent\n")
        own = (
            skill_session
            / "home"
            / ".claude"
            / "plugins"
            / "cache"
            / "market"
            / "ug-smart-router"
            / "1.0.0"
            / "agents"
            / "worker.md"
        )
        own.parent.mkdir(parents=True)
        own.write_text("---\nname: worker\n---\n# role\n")
        transcript = _write_lines(
            skill_session / "t.jsonl",
            _agent_call("general-purpose"),
            _agent_call("Explore"),
            _agent_call("fork"),
            _agent_call("ug-smart-router:worker"),
        )
        payload = _prompt_payload(transcript)
        assert orchestrator.caller_agents_active(payload) is False
        assert _context(payload) == _todays_context()

    def test_plugin_agent_requires_its_installed_definition(self, skill_session):
        transcript = _write_lines(
            skill_session / "t.jsonl", _agent_call("query-execution-tools:absent-lens")
        )
        payload = _prompt_payload(transcript)
        assert orchestrator.caller_agents_active(payload) is False
        assert _context(payload) == _todays_context()

    def test_a_caller_agent_spawn_with_orchestration_off_keeps_the_off_context(
        self, skill_session, monkeypatch
    ):
        # The step-aside rides the orchestrator's enablement: a recorded caller-agent
        # spawn never turns the off context back on.
        _install_plugin_agent(skill_session)
        transcript = _write_lines(skill_session / "t.jsonl", _agent_call(_CALLER_PLUGIN_AGENT))
        payload = _prompt_payload(transcript)
        assert orchestrator.caller_agents_active(payload) is True
        monkeypatch.setattr(orchestrator, "enabled", lambda *args, **kwargs: False)
        assert _context(payload) == _disabled_context()

    def test_a_plugin_dir_agent_without_a_cache_entry_yields(self, skill_session):
        # A plugin the launch loads through --plugin-dir has no cached definition, so
        # recognition comes from the roots the launch records beside the controls.
        root = _launch_plugin(skill_session)
        orchestrator.record_caller_plugin_roots(
            session_env.session_env_path(), ["--plugin-dir", str(root), "--print"]
        )
        transcript = _write_lines(skill_session / "t.jsonl", _user_line("hi"))
        # A type the loaded plugin does not define stays unavailable, cache or no cache.
        unavailable = _prompt_payload(transcript, prompt="run factory:absent today")
        assert _context(unavailable) == _todays_context()
        # A recorded spawn of the plugin-dir agent settles the step-aside for the session;
        # the mention shape itself is covered by the naming test above.
        transcript = _write_lines(skill_session / "t.jsonl", _agent_call("factory:lens"))
        payload = _prompt_payload(transcript)
        assert orchestrator.caller_agents_active(payload) is True
        assert _context(payload) == _caller_agents_context()
        assert _context(self._compact_payload(transcript)) == _caller_agents_context()

    def test_plugin_dirs_named_after_the_prompt_separator_are_not_loaded(self, skill_session):
        # Both spellings count before Claude's `--`; after it every token is prompt text,
        # so a plugin named only there is never recorded as loaded.
        loaded = _launch_plugin(skill_session)
        ghost = skill_session / "plugins" / "ghost"
        (ghost / ".claude-plugin").mkdir(parents=True)
        (ghost / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": "ghost"}), encoding="utf-8"
        )
        (ghost / "agents").mkdir()
        (ghost / "agents" / "spook.md").write_text("---\nname: spook\n---\n# spook\n")
        orchestrator.record_caller_plugin_roots(
            session_env.session_env_path(),
            ["-p", f"--plugin-dir={loaded}", "--", "--plugin-dir", str(ghost)],
        )
        transcript = _write_lines(skill_session / "t.jsonl", _user_line("hi"))
        payload = _prompt_payload(transcript, prompt="run factory:lens today")
        assert _context(payload) == _caller_mention_context()
        payload = _prompt_payload(transcript, prompt="run ghost:spook today")
        assert _context(payload) == _todays_context()

    def test_project_agent_under_the_cwd_counts(self, skill_session):
        project = skill_session / ".claude" / "agents"
        project.mkdir(parents=True)
        (project / "deploy.md").write_text("---\nname: deploy\n---\n# deploy\n")
        transcript = _write_lines(skill_session / "t.jsonl", _agent_call("deploy"))
        payload = _prompt_payload(transcript)
        assert orchestrator.caller_agents_active(payload) is True
        assert _context(self._compact_payload(transcript)) == _caller_agents_context()

    def test_installed_skill_wins_over_caller_agents(self, skill_session):
        _install_plugin_agent(skill_session)
        transcript = _write_lines(
            skill_session / "t.jsonl",
            _skill_call(_INSTALLED_SKILL),
            _agent_call(_CALLER_PLUGIN_AGENT),
        )
        assert _context(self._compact_payload(transcript)) == _skill_context()

    def test_caller_agents_do_not_deny_ug_routed_spawns(self, skill_session, monkeypatch):
        _install_plugin_agent(skill_session)
        transcript = _write_lines(skill_session / "t.jsonl", _agent_call(_CALLER_PLUGIN_AGENT))
        decision = routing.RoutingDecision(model="system.ai.claude-sonnet-4-5")
        resolve = Mock(
            return_value=routing.SpawnRoute(
                tool_input={"subagent_type": "ug-smart-router:sonnet", "prompt": "do it"},
                task="do it",
                decision=decision,
                routed_model="system.ai.claude-sonnet-4-5",
            )
        )
        monkeypatch.setattr(routing, "resolve_spawn_route", resolve)
        spawn = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Agent",
            "session_id": "s1",
            "cwd": str(skill_session),
            "transcript_path": str(transcript),
            "tool_input": {"subagent_type": "ug-smart-router:sonnet", "prompt": "do it"},
        }
        assert orchestrator.caller_agents_active(spawn) is True
        assert v2.installed_skill_refusal(spawn, hook_output=False) is None
        # Routing runs and hands back the routed model: the resolver is the seam that
        # isolates the network decision, and its routed answer is the observable result.
        routed = v2.route_claude_subagent(
            spawn,
            workspace="https://workspace.invalid",
            token="t",
            available_models=[],
            hook_output=False,
        )
        assert routed == {"model": "system.ai.claude-sonnet-4-5", "rationale": ""}

    def test_a_caller_agent_spawn_leaves_the_installed_skill_signal_unset(self, skill_session):
        # The two readers stay separate: a caller-agent spawn settles only its own signal.
        _install_plugin_agent(skill_session)
        transcript = _write_lines(skill_session / "t.jsonl", _agent_call(_CALLER_PLUGIN_AGENT))
        payload = _prompt_payload(transcript)
        assert orchestrator.installed_skill_active(payload) is False
        assert orchestrator.caller_agents_active(payload) is True

    def test_the_caller_agent_signal_stays_settled_across_prompts(self, skill_session, monkeypatch):
        _install_plugin_agent(skill_session)
        # A tiny identity window keeps the appended lines outside it without coupling
        # the filler to the production window's size, so the record's settled answer is
        # what is read.
        monkeypatch.setattr(orchestrator, "_TRANSCRIPT_HEAD_BYTES", 8)
        transcript = skill_session / "t.jsonl"
        with transcript.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(_user_line("x" * 24)) + "\n")
            handle.write(json.dumps(_agent_call(_CALLER_PLUGIN_AGENT)) + "\n")
        payload = _prompt_payload(transcript)
        assert orchestrator.caller_agents_active(payload) is True
        with transcript.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(_user_line("more")) + "\n")
        assert orchestrator.caller_agents_active(payload) is True

    def test_a_prompt_mention_of_a_caller_agent_is_turn_only(self, skill_session):
        _install_plugin_agent(skill_session)
        transcript = _write_lines(skill_session / "t.jsonl", _user_line("hi"))
        payload = _prompt_payload(
            transcript, prompt=f"Run the factory: {_CALLER_PLUGIN_AGENT} for each case."
        )
        assert _context(payload) == _caller_mention_context()
        # A mention that never becomes a spawn is a question or a pasted log, not the
        # caller's protocol: the next prompt keeps today's standing context, and only a
        # recorded spawn settles the signal.
        followup = _prompt_payload(transcript, prompt="the first case, please")
        assert _context(followup) == _todays_context()
        assert orchestrator.caller_agents_active(followup) is False

    def test_a_record_from_before_the_caller_agent_signal_is_rescanned(self, skill_session):
        _install_plugin_agent(skill_session)
        transcript = _write_lines(skill_session / "t.jsonl", _agent_call(_CALLER_PLUGIN_AGENT))
        payload = _prompt_payload(transcript)
        assert orchestrator.caller_agents_active(payload) is True
        # A record written before the signal existed: no key, an offset past the spawn.
        record = orchestrator.installed_skill_record_path(session_env.session_env_path())
        state = json.loads(record.read_text())
        del state["caller_agents"]
        record.write_text(json.dumps(state), encoding="utf-8")
        assert orchestrator.caller_agents_active(payload) is True
