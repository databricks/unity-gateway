"""routes:select's `params.canonical_model`: parsing, carrying, and the names that display it."""

from __future__ import annotations

import io
import json

import pytest

from ucode.databricks import AnthropicModelCatalog
from ucode.smart_routing import (
    claude_routing,
    codex_routing,
    orchestrator,
    routing,
    session_log,
    v2,
)

WS = "https://example.com"
MODELS = [("system.ai.claude-opus-4-8", "claude")]


def _select(monkeypatch, params, *, model=MODELS[0][0]):
    body = {"route_selection": [{"route_option": {"model": model, "harness": "claude"}}]}
    if params is not None:
        body["route_selection"][0]["params"] = params
    monkeypatch.setattr(
        routing.urllib.request,
        "urlopen",
        lambda request, timeout: io.BytesIO(json.dumps(body).encode()),
    )
    decision, error = routing.select_route(WS, "tok", "task", MODELS, router_name="stable")
    assert error is None
    return decision


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        (None, None),
        ({}, None),
        ({"canonical_model": None}, None),
        ({"canonical_model": ""}, None),
        ({"canonical_model": "  "}, None),
        ({"canonical_model": 7}, None),
        ({"canonical_model": ["claude-opus-4-8"]}, None),
        ({"canonical_model": "claude-opus-4-8"}, "claude-opus-4-8"),
        ({"canonical_model": "\x1b[31mclaude-opus-4-8\x07"}, "claude-opus-4-8"),
    ],
)
def test_select_route_reads_the_canonical_model_from_the_selection_params(
    monkeypatch, params, expected
):
    decision = _select(monkeypatch, params)

    assert decision.canonical_model == expected
    # The offered option stays the identity every request and receipt matches against.
    assert decision.model == MODELS[0][0]


@pytest.mark.parametrize(
    ("config", "routed_model"),
    [
        (claude_routing.SUBAGENT_NOTICE_CONFIG, "system.ai.glm-5-3"),
        (codex_routing.SUBAGENT_NOTICE_CONFIG, "glm-5-3"),
    ],
    ids=["claude", "codex"],
)
def test_subagent_box_names_the_canonical_model_and_falls_back_to_the_offered_one(
    config, routed_model
):
    offered = "main.default.team-glm"
    tool_input = {"subagent_type": "Explore", "task_name": "parser", "prompt": "inspect"}

    def box(canonical_model):
        decision = routing.RoutingDecision(offered, "why", canonical_model=canonical_model)
        return config.message(decision, routed_model, tool_input)

    assert "Selected Model : glm-5-3" in box("glm-5-3")
    assert offered not in box("glm-5-3")
    # An older server sends no canonical id: the model is shown as routed, never reshaped.
    assert f"Selected Model : {routed_model}" in box(None)


def test_claude_subagent_route_hands_the_canonical_model_to_the_mod(tmp_path, monkeypatch):
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    model = "main.default.team-opus"
    payload = {
        "session_id": "s1",
        "tool_name": "Agent",
        "tool_use_id": "call-1",
        "tool_input": {"subagent_type": "Explore", "prompt": "inspect the parser"},
    }

    def route(canonical_model):
        monkeypatch.setattr(
            routing,
            "select_route",
            lambda *args, **kwargs: (
                routing.RoutingDecision(model, canonical_model=canonical_model),
                None,
            ),
        )
        return v2.route_claude_subagent(
            payload, workspace=WS, token="token", available_models=[model], audit_decision=True
        )

    assert route("claude-opus-4-8") == {
        "model": model,
        "rationale": "",
        "canonical_model": "claude-opus-4-8",
    }
    [record] = session_log.read_decisions("claude", "s1")
    assert (record["selected_model"], record["canonical_model"]) == (model, "claude-opus-4-8")
    assert route(None) == {"model": model, "rationale": ""}


@pytest.mark.parametrize(
    ("canonical_model", "shown"),
    [("claude-sonnet-5", "claude-sonnet-5"), (None, "Claude Sonnet 5")],
)
def test_claude_print_mode_notice_names_the_canonical_model(monkeypatch, canonical_model, shown):
    notes: list[str] = []
    monkeypatch.setattr(v2, "print_note", notes.append)
    monkeypatch.setattr(
        v2,
        "_route_claude_prompt",
        lambda *args, **kwargs: routing.RoutingDecision(
            "system.ai.claude-sonnet-5", "why", canonical_model=canonical_model
        ),
    )
    catalog = AnthropicModelCatalog(
        model_ids=["system.ai.claude-sonnet-5"],
        model_id_to_display_name={"system.ai.claude-sonnet-5": "Claude Sonnet 5"},
    )

    launched = v2._route_print_mode_prompt({}, "token", "inspect", catalog, lambda model: model)

    # The launch still uses the offered model; only the notice changes name.
    assert launched == "system.ai.claude-sonnet-5"
    assert f"Selected Model : {shown}" in notes[-1]


def test_codex_first_prompt_notice_names_the_canonical_model(monkeypatch):
    from ucode.smart_routing import codex_interposer

    def select(_prompt, _session_id=None):
        return (
            routing.RoutingDecision(
                model="main.default.team-glm", rationale="Short.", canonical_model="glm-5-2"
            ),
            None,
        )

    sess = codex_interposer._Session(
        None,
        log=lambda _m: None,
        available_models=["system.ai.gpt-5-6-sol", "main.default.team-glm"],
        route_decision=select,
        switch_message_fn=v2.format_routing_notice,
    )
    frame = json.dumps(
        {
            "id": 7,
            "method": "turn/start",
            "params": {
                "threadId": "t1",
                "model": "system.ai.gpt-5-6-sol",
                "input": [{"type": "text", "text": "inspect the parser"}],
            },
        }
    )

    result = sess.on_tui_frame(frame)

    assert json.loads(result.frame)["params"]["model"] == "main.default.team-glm"
    assert "Selected Model : glm-5-2" in sess.switch_message
    assert "team-glm" not in sess.switch_message


def test_owner_pin_keeps_the_canonical_model(tmp_path, monkeypatch):
    # A later owner spawn of the turn re-shows the pick it reuses, so the pin must keep it.
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "_claude_request_matches", lambda *_args: True)
    payload = {"session_id": "s1", "tool_input": {"prompt": "work"}}
    orchestrator._session_file(payload, "task").write_text("first request")

    orchestrator.record_owner_pick(
        payload,
        routing.RoutingDecision(model="main.default.team-opus", canonical_model="claude-opus-4-8"),
        agent=orchestrator.AGENT_CLAUDE,
        task_sha256=orchestrator.owner_task_digest(payload),
    )
    pinned = orchestrator.pinned_pick(payload, agent=orchestrator.AGENT_CLAUDE)

    assert pinned is not None
    assert (pinned.model, pinned.canonical_model) == ("main.default.team-opus", "claude-opus-4-8")
