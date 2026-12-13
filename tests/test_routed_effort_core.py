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


def _levels(*efforts):
    return [{"effort": effort, "description": f"{effort} reasoning"} for effort in efforts]


# The catalog a routed launch configures for the T1-c menu, as `codex model/list`
# reports it: native metadata for the models Codex knows (gpt-6-luna, gpt-5.5),
# GPT fallback levels for the ones it does not (gpt-6-1-terra), and effort-less
# entries for Claude models served through the gateway (claude-haiku-5-5).
T1C_CATALOG = {
    "models": [
        {
            "slug": "gpt-6-luna",
            "supported_reasoning_levels": _levels("low", "medium", "high", "xhigh", "max"),
        },
        {"slug": "gpt-6-1-terra", "supported_reasoning_levels": _levels("low", "medium", "high")},
        {
            "slug": "gpt-6-1-sol",
            "supported_reasoning_levels": _levels("low", "medium", "high", "xhigh", "max", "ultra"),
        },
        {"slug": "gpt-6-2-sol", "supported_reasoning_levels": _levels("low", "medium", "high")},
        {
            "slug": "gpt-5.5",
            "supported_reasoning_levels": _levels("low", "medium", "high", "xhigh"),
        },
        {"slug": "claude-haiku-5-5", "supported_reasoning_levels": _levels("none")},
        {"slug": "glm-5-3", "supported_reasoning_levels": _levels("low", "high", "max")},
    ]
}


@pytest.fixture
def t1c_session_catalog(tmp_path, monkeypatch):
    """The routing catalog the launch leaves beside the session env file."""
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(tmp_path / "env.json"))
    (tmp_path / "env.models.json").write_text(json.dumps(T1C_CATALOG), encoding="utf-8")


@pytest.mark.parametrize(
    ("model", "requested", "applied"),
    [
        # T1-c Codex review routes: gpt-6-luna and gpt-6-1-terra at high.
        ("gpt-6-luna", "high", "high"),
        ("gpt-6-1-terra", "high", "high"),
        ("gpt-6-2-sol", "high", "high"),
        # A model with `max` keeps it; one without maps it to its top level.
        ("gpt-6-luna", "max", "max"),
        ("gpt-6-1-terra", "max", "high"),
        ("gpt-6-2-sol", "max", "high"),
        ("gpt-5.5", "max", "xhigh"),
        # Hosted models keep their table levels, catalog or not.
        ("glm-5-3", "high", "high"),
        ("glm-5-2", "low", None),
    ],
)
def test_spawn_applies_router_effort_for_catalog_levels(
    t1c_session_catalog, model, requested, applied
):
    assert routing.codex_effort_level(requested, model) == applied


@pytest.mark.parametrize(
    ("model", "requested", "applied"),
    [
        # A model that reports no reasoning levels cannot take a routed effort.
        ("claude-haiku-5-5", "max", None),
        ("claude-haiku-5-5", "high", None),
        # Without a readable catalog the old behavior holds: hosted levels only.
        ("gpt-6-1-terra", "high", None),
        ("gpt-6-luna", "max", None),
    ],
)
def test_spawn_effort_without_catalog_levels(monkeypatch, model, requested, applied):
    monkeypatch.delenv("UCODE_SESSION_ENV_FILE", raising=False)
    assert routing.codex_effort_level(requested, model) == applied


def test_spawn_output_carries_the_routed_effort_for_a_t1c_model(t1c_session_catalog):
    records = []
    result = routing.route_spawn_tool(
        {"tool_name": "Agent", "tool_input": {"message": "review the diff"}},
        is_spawn_agent=lambda name: name == "Agent",
        decision_fn=lambda _task: (
            routing.RoutingDecision(model="gpt-6-1-terra", reasoning_effort="high"),
            None,
        ),
        model_id_mapper=lambda selected: selected,
        notice_config=routing.SubagentNoticeConfig(name_field="task_name", prompt_field="message"),
        record_decision=lambda _payload, _task, decision, _model: records.append(decision),
    )
    assert result is not None
    assert result["hookSpecificOutput"]["updatedInput"]["reasoning_effort"] == "high"
    assert records[0].reasoning_effort == "high"
    assert "Effort : high" in result["systemMessage"]


def test_explicit_spawn_effort_wins_over_catalog_levels(t1c_session_catalog):
    records = []
    result = routing.route_spawn_tool(
        {"tool_name": "Agent", "tool_input": {"message": "task", "reasoning_effort": "low"}},
        is_spawn_agent=lambda name: name == "Agent",
        decision_fn=lambda _task: (
            routing.RoutingDecision(model="gpt-6-1-terra", reasoning_effort="high"),
            None,
        ),
        model_id_mapper=lambda selected: selected,
        notice_config=routing.SubagentNoticeConfig(name_field="task_name", prompt_field="message"),
        record_decision=lambda _payload, _task, decision, _model: records.append(decision),
    )
    assert result is not None
    assert result["hookSpecificOutput"]["updatedInput"]["reasoning_effort"] == "low"
    assert records[0].reasoning_effort is None
    assert "Effort :" not in result["systemMessage"]
