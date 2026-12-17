"""The router's per-route reasoning effort: parse gate, application, and display."""

from __future__ import annotations

import io
import json

import pytest

from ucode.constants import AGENT_CLAUDE, AGENT_CODEX
from ucode.smart_routing import (
    codex_interposer,
    codex_routing,
    routing,
    session_env,
    session_log,
    v2,
)

WS = "https://example.com"
MODELS = [("system.ai.claude-opus-4-8", "claude")]


def _respond(monkeypatch, payload):
    def fake_urlopen(request, timeout):
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(routing.urllib.request, "urlopen", fake_urlopen)


def _selection_payload(params):
    return {
        "route_selection": [
            {"route_option": {"model": MODELS[0][0], "harness": "claude"}, "params": params}
        ],
        "rationale": "Selected for the task.",
    }


def _select(monkeypatch, params, *, gate_on=True):
    _respond(monkeypatch, _selection_payload(params))
    decision, error = routing.select_route(
        WS, "tok", "task", MODELS, router_name="stable", accept_reasoning_effort=gate_on
    )
    assert error is None
    return decision


@pytest.fixture(autouse=True)
def _isolate_effort_env(monkeypatch):
    """A capable revision, with level lookups reading no session or host catalog."""
    monkeypatch.delenv(session_env.SESSION_ENV_VAR, raising=False)
    monkeypatch.setenv(
        "SMART_ROUTER_CONFIG_VERSION", "subagent_orch_savings_v2_blind_subagent_model"
    )
    monkeypatch.setattr("ucode.codex_config.custom_catalog_path", lambda: None)


def _spawn_payload(tool_input):
    return {
        "session_id": "s1",
        "tool_use_id": "tu1",
        "tool_name": "agent",
        "tool_input": tool_input,
    }


@pytest.mark.parametrize(
    ("revision", "expected_effort"),
    [
        ("subagent_orch_savings_v2_blind_subagent_model", "high"),
        ("subagent_orch_v0", None),
        ("unknown_v99", None),
        ("", None),
    ],
    ids=["capable-revision", "v0-revision", "unknown-selector", "no-record"],
)
@pytest.mark.parametrize("legacy_routing", [False, True])
@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_routed_effort_acceptance_follows_the_revision_record(
    monkeypatch, tmp_path, agent, revision, expected_effort, legacy_routing
):
    """A server-returned effort reaches the decision only for a capable revision.

    The launch records the selected revision beside the session controls; a
    _v0 name, an unknown selector — a no-op — or no record at all keeps its
    existing behavior, so the effort the router returns is dropped.
    """
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_EFFORT", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1" if legacy_routing else "0")
    if revision:
        session_env.record_session_revision(
            revision, env={session_env.SESSION_ENV_VAR: str(controls)}
        )

    def respond(request, timeout):
        option = json.loads(request.data)["route_options"][0]
        return io.BytesIO(
            json.dumps(
                {
                    "route_selection": [
                        {"route_option": option, "params": {"reasoning_effort": "high"}}
                    ]
                }
            ).encode()
        )

    monkeypatch.setattr(routing.urllib.request, "urlopen", respond)
    if agent == AGENT_CODEX:
        decision, error = codex_routing.request_routing_decision(
            "https://example.com", "token", "task", ["system.ai.gpt-6-luna"]
        )
    else:
        decision, error = v2.request_claude_routing_decision(
            "https://example.com",
            "token",
            "task",
            ["system.ai.claude-opus-5-5"],
            accept_subagent_effort=True,
        )
    assert error is None
    assert decision is not None
    assert decision.reasoning_effort == expected_effort


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_a_session_effort_off_beats_a_capable_revision(monkeypatch, tmp_path, agent):
    """An explicit exported off turns routed effort off on a capable revision.

    The restored regression for the capable-revision gate: the flag's off
    value stays the user-facing opt-out through the deprecation window, read
    from the effective environment. Session controls no longer carry the
    key — an older ug's file drops it on the read — so the shell export is
    the live off path.
    """
    controls = tmp_path / "env.json"
    controls.write_text(json.dumps({"ENABLE_SMART_ROUTING_EFFORT": "0"}))
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_EFFORT", "0")
    session_env.record_session_revision("subagent_orch_savings_v2_blind_subagent_model")

    def respond(request, timeout):
        option = json.loads(request.data)["route_options"][0]
        return io.BytesIO(
            json.dumps(
                {
                    "route_selection": [
                        {"route_option": option, "params": {"reasoning_effort": "high"}}
                    ]
                }
            ).encode()
        )

    monkeypatch.setattr(routing.urllib.request, "urlopen", respond)
    if agent == AGENT_CODEX:
        decision, error = codex_routing.request_routing_decision(
            "https://example.com", "token", "task", ["system.ai.gpt-6-luna"]
        )
    else:
        decision, error = v2.request_claude_routing_decision(
            "https://example.com",
            "token",
            "task",
            ["system.ai.claude-opus-5-5"],
            accept_subagent_effort=True,
        )
    assert error is None
    assert decision is not None
    assert decision.reasoning_effort is None


class TestSelectRouteEffortParsing:
    @pytest.mark.parametrize(
        ("params", "expected"),
        [
            ({}, None),
            ({"reasoning_effort": ""}, None),
            ({"reasoning_effort": "   "}, None),
            ({"reasoning_effort": "provider_default"}, None),
            ({"reasoning_effort": "turbo"}, None),
            ({"reasoning_effort": None}, None),
            ({"reasoning_effort": 3}, None),
            ({"reasoning_effort": ["high"]}, None),
            ({"reasoning_effort": "high"}, "high"),
            ({"reasoning_effort": "max"}, "max"),
        ],
    )
    def test_matrix(self, monkeypatch, params, expected):
        decision = _select(monkeypatch, params)
        assert decision.reasoning_effort == expected


class TestCodexSpawnToolEffort:
    MODEL = "system.ai.gpt-5-6-luna"

    def _route(self, monkeypatch, effort, tool_input, show_notice=False, model=None):
        selected = model or self.MODEL
        params = {"reasoning_effort": effort} if effort else {}
        payload = {
            "route_selection": [
                {"route_option": {"model": selected, "harness": "codex"}, "params": params}
            ],
            "rationale": "Selected for the task.",
        }
        _respond(monkeypatch, payload)
        return codex_routing.route_pre_tool_use(
            _spawn_payload(tool_input),
            workspace=WS,
            token="tok",
            available_models=[selected],
            show_notice=show_notice,
        )

    def test_effort_applied_when_spawn_set_none(self, monkeypatch):
        output = self._route(
            monkeypatch,
            "high",
            {"task_name": "t", "message": "do it"},
            model="system.ai.glm-5-2",
        )
        assert output["hookSpecificOutput"]["updatedInput"]["reasoning_effort"] == "high"
        assert output["hookSpecificOutput"]["updatedInput"]["model"]

    def test_explicit_spawn_effort_is_not_reported_as_applied(self, monkeypatch):
        # The caller's effort wins the spawn, and the notice and the rewritten input
        # agree: only an applied effort is claimed.
        output = self._route(
            monkeypatch,
            "max",
            {"task_name": "t", "message": "do it", "reasoning_effort": "low"},
            show_notice=True,
        )
        assert output["hookSpecificOutput"]["updatedInput"]["reasoning_effort"] == "low"
        assert "Effort" not in output["systemMessage"]

    def test_unlisted_gpt5_spawn_clamps_max_to_the_fallback_levels(self, monkeypatch):
        # A gateway GPT model the catalog does not list takes Codex's fallback
        # levels, so a routed `max` clamps to `high` and the notice claims it.
        output = self._route(
            monkeypatch, "max", {"task_name": "t", "message": "do it"}, show_notice=True
        )
        assert output["hookSpecificOutput"]["updatedInput"]["reasoning_effort"] == "high"
        assert "Effort : high" in output["systemMessage"]

    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            # Hosted models keep the router's native level: GLM/Kimi take `max`
            # without `xhigh`, and DeepSeek takes both, so nothing maps to xhigh.
            ("system.ai.glm-5-2", "max"),
            ("system.ai.glm-5-2-fast", "max"),
            ("system.ai.glm-5-3", "max"),
            ("system.ai.glm-5-3-datadog", "max"),
            ("system.ai.glm-5-3-flash", "max"),
            ("system.ai.glm-5-3-flash-fast", "max"),
            ("system.ai.kimi-k3", "max"),
            ("system.ai.kimi-k3-1-pro", "max"),
            ("system.ai.kimi-k3.1-pro", "max"),
            ("system.ai.databricks-kimi-k3-1-pro-fast", "max"),
            ("system.ai.deepseek-v4-1-flash", "max"),
            ("system.ai.deepseek-v4-1-flash-1017", "max"),
            ("system.ai.databricks-deepseek-v4-1-flash-1017-fast", "max"),
            # A GPT-5+ model the catalog does not list takes the GPT fallback
            # levels, so a routed `max` clamps to `high`.
            ("system.ai.gpt-5-6-luna", "high"),
        ],
    )
    def test_max_keeps_native_hosted_levels(self, monkeypatch, model, expected):
        output = self._route(
            monkeypatch, "max", {"task_name": "t", "message": "do it"}, model=model
        )
        assert output["hookSpecificOutput"]["updatedInput"].get("reasoning_effort") == expected

    @pytest.mark.parametrize(
        ("model", "effort"),
        [
            # Models the catalog does not list get no spawn effort, so no turn is rejected.
            ("system.ai.my-custom-model", "max"),
            ("system.ai.my-custom-model", "high"),
            ("system.ai.gpt-4o", "max"),
            ("custom.schema.kimi-k3", "max"),
            ("kimi-k3.prod.custom", "max"),
            ("eu/kimi-k3", "max"),
            ("system.ai.kimi-k30", "max"),
        ],
    )
    def test_codex_effort_skips_models_without_reasoning(self, model, effort):
        assert routing.routed_effort_level(effort, model) is None

    def test_no_effort_key_without_router_effort(self, monkeypatch):
        output = self._route(monkeypatch, None, {"task_name": "t", "message": "do it"})
        assert "reasoning_effort" not in output["hookSpecificOutput"]["updatedInput"]


class TestClaudeSubagentEffort:
    def _route(self, monkeypatch, effort, tool_input, hook_output):
        params = {"reasoning_effort": effort} if effort else {}
        _respond(monkeypatch, _selection_payload(params))
        return v2.route_claude_subagent(
            _spawn_payload(tool_input),
            workspace=WS,
            token="tok",
            available_models=[MODELS[0][0]],
            hook_output=hook_output,
        )

    def test_plain_output_carries_effort(self, monkeypatch):
        output = self._route(monkeypatch, "high", {"prompt": "task"}, hook_output=False)
        assert output["effort"] == "high"

    def test_routed_max_clamps_to_high_on_claude(self, monkeypatch):
        # Claude Code's routed spawns are only proven on low, medium and high, so
        # the record carries the clamped level the mod forwards.
        output = self._route(monkeypatch, "max", {"prompt": "task"}, hook_output=False)
        assert output["effort"] == "high"

    def test_plain_output_without_effort_is_unchanged(self, monkeypatch):
        output = self._route(monkeypatch, None, {"prompt": "task"}, hook_output=False)
        assert "effort" not in output

    def test_hook_output_updated_input_carries_no_routed_effort(self, monkeypatch):
        # Part 1 records the routed level but does not apply it on Claude spawns.
        output = self._route(monkeypatch, "high", {"prompt": "task"}, hook_output=True)
        assert "effort" not in output["hookSpecificOutput"]["updatedInput"]

    def test_hook_output_effort_without_router_effort(self, monkeypatch):
        output = self._route(monkeypatch, None, {"prompt": "task"}, hook_output=True)
        assert "effort" not in output["hookSpecificOutput"]["updatedInput"]

    def test_hook_output_explicit_spawn_effort_wins(self, monkeypatch):
        output = self._route(
            monkeypatch, "high", {"prompt": "task", "effort": "low"}, hook_output=True
        )
        assert output["hookSpecificOutput"]["updatedInput"]["effort"] == "low"
        assert "Effort" not in output["systemMessage"]


class TestSessionLogEffort:
    def _record(self, monkeypatch, tmp_path, effort):
        monkeypatch.setattr(session_log, "session_log_path", lambda harness, sid: tmp_path / "log")
        session_log.append_decision(
            "claude",
            {"session_id": "s1", "tool_input": {"prompt": "task"}},
            "task",
            routing.RoutingDecision(model="system.ai.claude-opus-4-8", reasoning_effort=effort),
            "system.ai.claude-opus-4-8",
            routing_ms=5,
        )
        return json.loads((tmp_path / "log").read_text())

    def test_record_and_detail_show_effort(self, monkeypatch, tmp_path):
        record = self._record(monkeypatch, tmp_path, "high")
        assert record["effort"] == "high"
        assert "Routed effort:" in session_log.render_detail(record)
        assert session_log.overview(record)["effort"] == "high"

    def test_record_without_effort_renders_as_before(self, monkeypatch, tmp_path):
        record = self._record(monkeypatch, tmp_path, None)
        assert "effort" not in record
        assert "Effort" not in session_log.render_detail(record)
        assert "effort" not in session_log.overview(record)


class TestNoticeEffortLine:
    def test_switch_message_shows_effort_only_when_set(self):
        assert "Effort : high" in routing.format_switch_message("m", "r", "high")
        assert "Effort" not in routing.format_switch_message("m", "r")
        assert "Effort" not in routing.format_switch_message("m", "r", None)

    def test_subagent_message_shows_effort_only_when_set(self):
        assert "Effort : max" in routing.format_subagent_message("m", "r", effort="max")
        assert "Effort" not in routing.format_subagent_message("m", "r")

    def test_decision_display_message_passes_effort(self):
        decision = routing.RoutingDecision(model="m", rationale="r", reasoning_effort="high")
        assert "Effort : high" in decision.display_message()
        assert "Effort : high" in decision.display_message(is_subagent=True)


@pytest.mark.parametrize(
    "model", ["system.ai.glm-5-2", "system.ai.kimi-k3", "system.ai.deepseek-v4-1-flash"]
)
def test_routing_and_catalog_agree_on_hosted_model_keys(model):
    from ucode.agents import codex_catalog

    assert routing.codex_model_key(model) == codex_catalog._model_key(model)


class TestInterposerEffortState:
    """Interposer effort state, driven through the frames a Codex TUI and app-server exchange."""

    MODEL_LIST = json.dumps(
        {
            "id": "model-list",
            "result": {
                "data": [
                    {
                        "id": "gpt-5.6-luna",
                        "model": "gpt-5.6-luna",
                        "defaultReasoningEffort": "medium",
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": level, "description": ""}
                            for level in ("low", "medium", "high")
                        ],
                    }
                ]
            },
        }
    )

    def _session(self):
        def select(_prompt, _session_id=None):
            decision = routing.RoutingDecision(
                model="gpt-5.6-luna", rationale="trivial", reasoning_effort="high"
            )
            return decision, None

        sess = codex_interposer._Session(None, log=lambda _m: None, route_decision=select)
        sess.on_engine_frame(self.MODEL_LIST)
        return sess

    def _settings(self, thread_id, effort):
        return json.dumps(
            {
                "method": "thread/settings/updated",
                "params": {
                    "threadId": thread_id,
                    "threadSettings": {"model": "gpt-6-astra", "effort": effort},
                },
            }
        )

    def _turn_start(self, thread_id):
        return json.dumps(
            {
                "method": "turn/start",
                "id": 1,
                "params": {
                    "threadId": thread_id,
                    "model": "gpt-6-astra",
                    "input": [{"type": "text", "text": "do it"}],
                },
            }
        )

    def _mirrored_turn_start(self, thread_id, effort):
        frame = json.loads(self._turn_start(thread_id))
        frame["params"]["collaborationMode"] = {
            "mode": "default",
            "settings": {"model": "gpt-6-astra", "reasoning_effort": effort},
        }
        return json.dumps(frame)

    def _turn_completed(self, thread_id):
        return json.dumps({"method": "turn/completed", "params": {"threadId": thread_id}})

    def test_pre_route_effort_comes_from_the_routed_thread(self):
        # The restore sent upstream carries the routed thread's own effort, never
        # another thread's that a session-wide snapshot could have picked up.
        sess = self._session()
        sess.on_engine_frame(self._settings("t1", "low"))
        sess.on_engine_frame(self._settings("t2", "medium"))
        sess.on_tui_frame(self._turn_start("t1"))
        sess.note_effort_applied()
        sess.on_engine_frame(self._turn_completed("t1"))
        (request,) = sess.take_upstream_requests()
        assert request["method"] == "thread/settings/update"
        assert request["params"] == {"threadId": "t1", "effort": "low"}

    def test_turn_completion_restores_the_thread_effort_upstream(self):
        sess = self._session()
        sess.on_engine_frame(self._settings("t1", "low"))
        sess.on_tui_frame(self._turn_start("t1"))
        sess.note_effort_applied()
        (injection,) = sess.on_engine_frame(self._turn_completed("t1"))
        (request,) = sess.take_upstream_requests()
        assert request["method"] == "thread/settings/update"
        assert request["params"] == {"threadId": "t1", "effort": "low"}
        assert injection == {
            "method": "thread/settings/updated",
            "params": {
                "threadId": "t1",
                "threadSettings": {"model": "gpt-5.6-luna", "effort": "low"},
            },
        }

    def test_mid_turn_user_effort_edit_cancels_the_restore(self):
        sess = self._session()
        sess.on_engine_frame(self._settings("t1", "low"))
        sess.on_tui_frame(self._turn_start("t1"))
        sess.note_effort_applied()
        sess.on_tui_frame(
            json.dumps(
                {
                    "method": "thread/settings/update",
                    "params": {"threadId": "t1", "effort": "medium"},
                }
            )
        )
        assert sess.on_engine_frame(self._turn_completed("t1")) == []
        assert sess.take_upstream_requests() == []

    def test_rejected_apply_holds_the_turn_until_the_retry_answers(self):
        sess = self._session()
        sess.on_engine_frame(self._settings("t1", "low"))
        result = sess.on_tui_frame(self._mirrored_turn_start("t1", "low"))
        sess.expect_settings_update(
            "u1", {"threadId": "t1", "model": "gpt-5.6-luna", "effort": "high"}
        )
        sess.on_engine_frame(json.dumps({"id": "u1", "error": {"code": -32000, "message": "bad"}}))
        # The retry switches the model alone: the rejected effort is not resent.
        (request,) = sess.take_upstream_requests()
        assert request["method"] == "thread/settings/update"
        assert request["params"] == {"threadId": "t1", "model": "gpt-5.6-luna"}
        # The held turn/start is released with the thread's own effort, not the
        # rejected one.
        released = json.loads(sess.turn_frame_after_apply(result.frame))
        assert released["params"]["collaborationMode"]["settings"]["reasoning_effort"] == "low"
        sess.on_engine_frame(json.dumps({"id": request["id"], "result": {}}))
        assert sess.take_upstream_requests() == []

    def test_rejected_apply_drops_the_routed_effort_from_the_notice(self):
        sess = codex_interposer._Session(
            None,
            log=lambda _m: None,
            route_decision=lambda _p, _session_id=None: (
                routing.RoutingDecision(
                    model="gpt-5.6-luna", rationale="trivial", reasoning_effort="high"
                ),
                None,
            ),
            switch_message_fn=lambda model, _reason, effort: f"{model} effort={effort}",
        )
        sess.on_engine_frame(self.MODEL_LIST)
        sess.on_engine_frame(self._settings("t1", "low"))
        sess.on_tui_frame(self._turn_start("t1"))
        sess.expect_settings_update(
            "u1", {"threadId": "t1", "model": "gpt-5.6-luna", "effort": "high"}
        )
        sess.on_engine_frame(json.dumps({"id": "u1", "error": {"code": -32000, "message": "bad"}}))
        assert sess.switch_message == "gpt-5.6-luna effort=None"

    def test_mirrored_thread_effort_does_not_count_as_explicit(self):
        # The TUI mirrors the thread's own effort into collaboration mode on every turn;
        # that is not a user choice, so the routed effort still arms and reaches the
        # app-server through the forwarded frame.
        sess = self._session()
        sess.on_engine_frame(self._settings("t1", "low"))
        result = sess.on_tui_frame(self._mirrored_turn_start("t1", "low"))
        forwarded = json.loads(result.frame)
        assert forwarded["params"]["model"] == "gpt-5.6-luna"
        assert forwarded["params"]["collaborationMode"]["settings"]["reasoning_effort"] == "high"

    def test_late_error_after_a_timed_out_update_does_not_reject_the_plan(self):
        sess = self._session()
        sess.on_engine_frame(self._settings("t1", "low"))
        result = sess.on_tui_frame(self._mirrored_turn_start("t1", "low"))
        sess.expect_settings_update(
            "u1", {"threadId": "t1", "model": "gpt-5.6-luna", "effort": "high"}
        )
        sess.abandon_settings_update()
        sess.on_engine_frame(json.dumps({"id": "u1", "error": {"code": -32000, "message": "late"}}))
        # Nothing is retried, and the held turn/start keeps its routed effort: a late
        # error after the wait gave up does not reject the routed turn.
        assert sess.take_upstream_requests() == []
        assert sess.turn_frame_after_apply(result.frame) == result.frame

    def test_fresh_thread_seeds_its_effort_from_thread_start(self):
        sess = self._session()
        sess.on_engine_frame(
            json.dumps({"id": "ts", "result": {"thread": {"id": "t9"}, "reasoningEffort": "low"}})
        )
        result = sess.on_tui_frame(self._mirrored_turn_start("t9", "low"))
        forwarded = json.loads(result.frame)
        # Without the thread/start seed the mirrored effort reads as the user's
        # explicit choice, and the forwarded frame would keep it.
        assert forwarded["params"]["collaborationMode"]["settings"]["reasoning_effort"] == "high"


def test_env_gate_off_drops_parsed_effort(monkeypatch):
    decision = _select(monkeypatch, {"reasoning_effort": "high"}, gate_on=False)
    assert decision.reasoning_effort is None


def test_claude_first_prompt_drops_effort_on_a_capable_revision(monkeypatch):
    """A first prompt never accepts an effort level, even on a capable revision.

    The autouse fixture's capable selector stands in for the session's
    revision; the first-prompt request carries no effort either way.
    """

    def respond(request, timeout):
        option = json.loads(request.data)["route_options"][0]
        return io.BytesIO(
            json.dumps(
                {
                    "route_selection": [
                        {"route_option": option, "params": {"reasoning_effort": "high"}}
                    ]
                }
            ).encode()
        )

    monkeypatch.setattr(routing.urllib.request, "urlopen", respond)
    decision, error = v2.request_claude_routing_decision(
        "https://example.com",
        "token",
        "task",
        ["system.ai.claude-sonnet-5"],
        accept_subagent_effort=False,
    )
    assert error is None
    assert decision.reasoning_effort is None
