"""Routing decision effort is opt-in and limited to supported integrations."""

import io
import json

import pytest

from ucode.smart_routing import routing


@pytest.mark.parametrize(
    ("harness", "enabled", "expected"),
    [("codex", True, "high"), ("codex", False, None), ("claude", True, "high")],
)
def test_routing_decision_effort_requires_explicit_opt_in(monkeypatch, harness, enabled, expected):
    def respond(request, timeout):
        option = json.loads(request.data)["route_options"][0]
        body = {
            "route_selection": [{"route_option": option, "params": {"reasoning_effort": "high"}}]
        }
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(routing.urllib.request, "urlopen", respond)
    decision, error = routing.select_route(
        "https://example.com",
        "token",
        "task",
        [("model-a", harness)],
        router_name="stable",
        accept_reasoning_effort=enabled,
    )
    assert error is None
    assert decision.reasoning_effort == expected


@pytest.mark.parametrize(
    ("value", "expected"), [("high", "high"), ("max", "max"), ("turbo", None), (None, None)]
)
def test_router_effort_rejects_unknown_levels(value, expected):
    assert routing._router_reasoning_effort({"reasoning_effort": value}) == expected


@pytest.mark.parametrize("field", ["effort", "reasoning_effort"])
def test_explicit_spawn_effort_wins(field):
    route = routing.resolve_spawn_route(
        {"tool_name": "Agent", "tool_input": {"prompt": "task", field: "low"}},
        is_spawn_agent=lambda name: name == "Agent",
        decision_fn=lambda _task: (
            routing.RoutingDecision(model="model-a", reasoning_effort="high"),
            None,
        ),
        model_id_mapper=lambda model: model,
    )
    assert route is not None
    assert route.decision.reasoning_effort is None
    assert route.tool_input[field] == "low"


@pytest.mark.parametrize(
    ("model", "requested", "applied"),
    [("glm-5-2", "high", "high"), ("glm-5-2", "low", None), ("gpt-5.6-luna", "max", None)],
)
def test_spawn_output_and_notice_only_report_supported_effort(model, requested, applied):
    records = []
    result = routing.route_spawn_tool(
        {"tool_name": "Agent", "tool_input": {"message": "task"}},
        is_spawn_agent=lambda name: name == "Agent",
        decision_fn=lambda _task: (
            routing.RoutingDecision(model=model, reasoning_effort=requested),
            None,
        ),
        model_id_mapper=lambda selected: selected,
        notice_config=routing.SubagentNoticeConfig(name_field="task_name", prompt_field="message"),
        record_decision=lambda _payload, _task, decision, _model: records.append(decision),
    )
    assert result is not None
    assert result["hookSpecificOutput"]["updatedInput"].get("reasoning_effort") == applied
    assert records[0].reasoning_effort == applied
    assert ("Effort :" in result["systemMessage"]) is (applied is not None)
