"""The routed effort gate: per-model levels, precedence, and router opt-in."""

import io
import json
import threading
import time
from unittest.mock import Mock

import pytest

from tests.conftest import metric_observations
from ucode.codex_config import custom_catalog_path as _custom_catalog_path
from ucode.smart_routing import routing, session_env, v2


@pytest.fixture(autouse=True)
def _no_host_catalog(monkeypatch):
    """Level tests read no session env file and no host Codex config."""
    monkeypatch.delenv(session_env.SESSION_ENV_VAR, raising=False)
    monkeypatch.setattr("ucode.codex_config.custom_catalog_path", lambda: None)


def test_spawn_deadline_miss_records_fallback_metric(monkeypatch, metrics_recorder):
    monkeypatch.setattr(routing, "run_within", lambda _deadline, _fn: None)
    result = routing.resolve_spawn_route(
        {"tool_name": "Agent", "tool_input": {"prompt": "task"}},
        is_spawn_agent=lambda name: name == "Agent",
        decision_fn=lambda _task: pytest.fail("Expired spawn budget must not return a pick"),
        model_id_mapper=lambda model: model,
        deadline=0,
    )
    assert result is None
    [(_, labels)] = metric_observations(metrics_recorder, routing.metrics.UG_CLI_ERROR)
    assert labels["operation"] == "routing_decision"
    assert labels["continued_with_fallback"] is True
    assert labels["routing_trigger"] == "subagent"
    # No selection ran, so the miss is a failure without a routing-decision duration sample.
    assert not metric_observations(metrics_recorder, routing.metrics.ROUTING_DECISION_DURATION_MS)


def test_budget_spent_before_selection_records_fallback_metric(metrics_recorder):
    result = routing.resolve_spawn_route(
        {"tool_name": "Agent", "tool_input": {"prompt": "task"}},
        is_spawn_agent=lambda name: name == "Agent",
        # The attachment lookup used the whole budget, so selection never started.
        decision_fn=lambda _task: routing.BUDGET_SPENT,
        model_id_mapper=lambda model: model,
        deadline=time.monotonic() + 5,
    )
    assert result is None
    [(_, labels)] = metric_observations(metrics_recorder, routing.metrics.UG_CLI_ERROR)
    assert labels["operation"] == "routing_decision"
    assert labels["continued_with_fallback"] is True
    assert not metric_observations(metrics_recorder, routing.metrics.ROUTING_DECISION_DURATION_MS)


def test_selection_after_a_reported_miss_sends_no_request(monkeypatch, metrics_recorder):
    from ucode.smart_routing import deadline

    monkeypatch.setattr(
        routing.urllib.request, "urlopen", lambda *_a, **_k: pytest.fail("sent a late request")
    )
    owner = deadline.MissOwner()
    assert owner.settle(finished=False) is False
    scope = deadline.miss_owner.set(owner)
    try:
        result = routing.select_route(
            "https://example.com", "token", "task", [("model", None)], router_name="stable"
        )
    finally:
        deadline.miss_owner.reset(scope)
    assert result == (None, routing.SPAWN_ROUTE_TIMED_OUT_REASON)
    assert not metric_observations(metrics_recorder, routing.metrics.ROUTING_DECISION_DURATION_MS)


def test_late_valid_pick_is_reported_as_a_timeout(metrics_recorder):
    returned = threading.Event()
    settle = threading.Event()

    def late_pick(_task):
        # A selection that starts in time and returns only after the test lets the deadline pass.
        assert routing.miss_owner.get().begin_selection()
        settle.wait(5)
        returned.set()
        return routing.RoutingDecision(model="model-a"), None

    result = routing.resolve_spawn_route(
        {"tool_name": "Agent", "tool_input": {"prompt": "task"}},
        is_spawn_agent=lambda name: name == "Agent",
        decision_fn=late_pick,
        model_id_mapper=lambda model: model,
        deadline=time.monotonic() + 0.5,
    )
    assert result is None
    settle.set()
    assert returned.wait(5)
    [(_, labels)] = metric_observations(metrics_recorder, routing.metrics.UG_CLI_ERROR)
    assert labels["operation"] == "routing_decision"
    assert (
        len(metric_observations(metrics_recorder, routing.metrics.ROUTING_DECISION_DURATION_MS))
        == 1
    )


def test_selection_that_ends_late_leaves_the_miss_to_the_boundary():
    from ucode.smart_routing import deadline

    now = [0.0]
    owner = deadline.MissOwner(10.0, clock=lambda: now[0])
    assert owner.begin_selection()
    now[0] = 10.5
    owner.finish_selection(None)
    assert not owner.settle(finished=True)


def test_pick_past_the_budget_on_arrival_is_not_recorded(monkeypatch):
    """A pick settles inside the budget, but the boundary clock has moved past it before the
    pick is recorded: the spawn falls back and nothing is recorded or printed."""
    from ucode.smart_routing import claude_routing

    clock = [0.0]
    monkeypatch.setattr(routing.time, "monotonic", lambda: clock[0])
    real_resolve = routing.resolve_spawn_route

    def resolve_then_arrive(payload, **kwargs):
        route = real_resolve(payload, **kwargs)
        # The settled pick reaches the hook after the budget has run out.
        clock[0] = kwargs["deadline"] + 0.01
        return route

    monkeypatch.setattr(routing, "resolve_spawn_route", resolve_then_arrive)
    recorded: list[object] = []
    result = routing.route_spawn_tool(
        {"tool_name": "Agent", "tool_input": {"prompt": "task"}},
        is_spawn_agent=lambda name: name == "Agent",
        decision_fn=lambda _task: (routing.RoutingDecision(model="model-a"), None),
        model_id_mapper=lambda model: model,
        notice_config=claude_routing.SUBAGENT_NOTICE_CONFIG,
        record_decision=lambda *args: recorded.append(args),
        deadline=10.0,
    )
    assert result is None
    assert recorded == []


def test_selection_finishing_before_expiry_is_published_once(metrics_recorder):
    """The selection finishes in time, but settlement lands after the deadline: one timeout
    observation, no selection sample and no second duration."""

    def decide(_task):
        # The selection wrapper's begin and finish, for a selection that ends in time.
        owner = routing.miss_owner.get()
        assert owner.begin_selection()
        owner.finish_selection(None)
        # A later step of the same spawn, such as a decline check, outlives the deadline.
        time.sleep(0.1)
        return routing.RoutingDecision(model="model-a"), None

    result = routing.resolve_spawn_route(
        {"tool_name": "Agent", "tool_input": {"prompt": "task"}},
        is_spawn_agent=lambda name: name == "Agent",
        decision_fn=decide,
        model_id_mapper=lambda model: model,
        deadline=time.monotonic() + 0.05,
    )
    assert result is None
    [(_, labels)] = metric_observations(metrics_recorder, routing.metrics.UG_CLI_ERROR)
    assert labels["operation"] == "routing_decision"
    assert labels["continued_with_fallback"] is True
    assert (
        len(metric_observations(metrics_recorder, routing.metrics.ROUTING_DECISION_DURATION_MS))
        == 1
    )


def test_pinned_pick_publishes_no_routing_sample(metrics_recorder):
    """A pick that needs no selection is not a routing decision: no duration, no failure."""
    result = routing.resolve_spawn_route(
        {"tool_name": "Agent", "tool_input": {"prompt": "task"}},
        is_spawn_agent=lambda name: name == "Agent",
        decision_fn=lambda _task: (routing.RoutingDecision(model="model-a"), None),
        model_id_mapper=lambda model: model,
        deadline=time.monotonic() + 5,
    )
    assert result is not None
    assert not metric_observations(metrics_recorder, routing.metrics.ROUTING_DECISION_DURATION_MS)
    assert not metric_observations(metrics_recorder, routing.metrics.UG_CLI_ERROR)


def test_bounded_selection_keeps_its_http_status_label(monkeypatch, metrics_recorder):
    """The bounded path keeps the selector's measurement labels: the HTTP status reaches the
    routing-decision duration, which the boundary publishes once."""
    monkeypatch.setattr(
        routing.urllib.request,
        "urlopen",
        Mock(
            side_effect=routing.urllib.error.HTTPError(
                "https://example.databricks.com", 503, "unavailable", {}, None
            )
        ),
    )
    bound: list[tuple[str, str]] = []
    monkeypatch.setattr(
        routing.metrics, "bind", lambda workspace, token: bound.append((workspace, token))
    )
    result = routing.resolve_spawn_route(
        {"tool_name": "Agent", "tool_input": {"prompt": "task"}},
        is_spawn_agent=lambda name: name == "Agent",
        decision_fn=lambda task: routing.select_route(
            "https://example.databricks.com",
            "token",
            task,
            [("model", "claude")],
            router_name="stable",
        ),
        model_id_mapper=lambda model: model,
        deadline=time.monotonic() + 5,
    )
    assert result is None
    [(_, labels)] = metric_observations(
        metrics_recorder, routing.metrics.ROUTING_DECISION_DURATION_MS
    )
    assert labels["http_status_code"] == 503
    assert labels["routing_trigger"] == "subagent"
    # The bounded path binds the credential as the timed path does.
    assert bound == [("https://example.databricks.com", "token")]


def test_exception_before_selection_publishes_nothing(metrics_recorder):
    def broken(_task):
        raise RuntimeError("decision failed before selecting")

    with pytest.raises(RuntimeError):
        routing.resolve_spawn_route(
            {"tool_name": "Agent", "tool_input": {"prompt": "task"}},
            is_spawn_agent=lambda name: name == "Agent",
            decision_fn=broken,
            model_id_mapper=lambda model: model,
            deadline=time.monotonic() + 5,
        )
    # A call with no message and no selection is not a routing decision: nothing is published.
    assert not metric_observations(metrics_recorder, routing.metrics.ROUTING_DECISION_DURATION_MS)
    assert not metric_observations(metrics_recorder, routing.metrics.UG_CLI_ERROR)


def test_exception_after_selection_publishes_duration_and_failure(metrics_recorder):
    def broken(_task):
        routing.miss_owner.get().begin_selection()
        raise RuntimeError("router connection reset")

    with pytest.raises(RuntimeError):
        routing.resolve_spawn_route(
            {"tool_name": "Agent", "tool_input": {"prompt": "task"}},
            is_spawn_agent=lambda name: name == "Agent",
            decision_fn=broken,
            model_id_mapper=lambda model: model,
            deadline=time.monotonic() + 5,
        )
    assert (
        len(metric_observations(metrics_recorder, routing.metrics.ROUTING_DECISION_DURATION_MS))
        == 1
    )
    assert len(metric_observations(metrics_recorder, routing.metrics.UG_CLI_ERROR)) == 1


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
    ("model", "effort", "expected"),
    [
        # The four routed review targets take the three fallback levels on the
        # Claude route, so `max` clamps to `high`.
        ("gpt-6-luna", "high", "high"),
        ("gpt-6-luna", "max", "high"),
        ("gpt-6-1-terra", "high", "high"),
        ("gpt-6-1-terra", "max", "high"),
        ("gpt-6-2-sol", "high", "high"),
        ("gpt-6-2-sol", "max", "high"),
        ("claude-haiku-5-5", "high", "high"),
        ("claude-haiku-5-5", "max", "high"),
        # A custom UC service establishes no model, even one fronting Claude.
        ("custom.schema.claude-haiku-5-5", "high", None),
        # So does an endpoint whose non-version dots name a service path.
        ("gpt-team.schema.endpoint", "high", None),
        ("gpt.prod.chat", "high", None),
        ("claude-custom.prod.endpoint", "high", None),
        # Version dots still name a gateway GPT model.
        ("gpt-5.6-luna", "high", "high"),
        # Clamping is by rank, never by catalog order: `xhigh` on a high-only
        # hosted model becomes `high`.
        ("glm-5-2", "xhigh", "high"),
    ],
)
def test_routed_effort_gates_against_the_selected_model(model, effort, expected):
    # The Claude route reads no catalog and takes the claude family default.
    assert (
        routing.routed_effort_level(effort, model, read_catalog=False, claude_route=True)
        == expected
    )


def test_codex_route_leaves_unlisted_claude_models_without_effort():
    # The claude family default belongs to the Claude route alone; the Codex gate
    # keeps giving a claude model no catalog lists no effort.
    assert routing.routed_effort_level("max", "claude-haiku-5-5") is None


def test_spawn_output_and_notice_report_the_gated_effort():
    records = []
    result = routing.route_spawn_tool(
        {"tool_name": "Agent", "tool_input": {"message": "task"}},
        is_spawn_agent=lambda name: name == "Agent",
        decision_fn=lambda _task: (
            routing.RoutingDecision(model="gpt-6-1-terra", reasoning_effort="max"),
            None,
        ),
        model_id_mapper=lambda selected: selected,
        notice_config=routing.SubagentNoticeConfig(name_field="task_name", prompt_field="message"),
        record_decision=lambda _payload, _task, decision, _model: records.append(decision),
    )
    # The record, the rewritten spawn input and the notice all carry the gated
    # level, never the raw router `max`.
    assert result is not None
    assert result["hookSpecificOutput"]["updatedInput"]["reasoning_effort"] == "high"
    assert records[0].reasoning_effort == "high"
    assert "Effort : high" in result["systemMessage"]


def _levels(*efforts):
    return [{"effort": effort, "description": f"{effort} reasoning"} for effort in efforts]


# ug's Codex catalog lists the Claude models served through the gateway with no
# reasoning effort, which is what Codex validates them against.
ROUTING_CATALOG = {
    "models": [
        {"slug": "claude-haiku-5-5", "supported_reasoning_levels": _levels("none")},
    ]
}


@pytest.fixture
def session_routing_catalog(tmp_path, monkeypatch):
    """The routing catalog the launch leaves beside the session env file."""
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(tmp_path / "env.json"))
    (tmp_path / "env.models.json").write_text(json.dumps(ROUTING_CATALOG), encoding="utf-8")


@pytest.fixture(autouse=True)
def _capable_revision(monkeypatch):
    """A revision whose selects accept routed effort."""
    monkeypatch.setenv(
        "SMART_ROUTER_CONFIG_VERSION", "subagent_orch_savings_v2_blind_subagent_model"
    )


def _claude_route_record(monkeypatch, model, effort):

    def respond(request, timeout):
        option = json.loads(request.data)["route_options"][0]
        return io.BytesIO(
            json.dumps(
                {
                    "route_selection": [
                        {"route_option": option, "params": {"reasoning_effort": effort}}
                    ],
                    "rationale": "Selected for the task.",
                }
            ).encode()
        )

    monkeypatch.setattr(routing.urllib.request, "urlopen", respond)
    return v2.route_claude_subagent(
        {
            "session_id": "s1",
            "tool_use_id": "tu1",
            "tool_name": "agent",
            "tool_input": {"prompt": "task"},
        },
        workspace="https://example.com",
        token="tok",
        available_models=[model],
    )


@pytest.mark.parametrize(
    ("model", "effort", "expected"),
    [
        # A gateway GPT model clamps `max` to its fallback levels.
        ("gpt-6-luna", "max", "high"),
        # A custom UC service fronting Claude establishes no model and gets none.
        ("custom.schema.claude-haiku-5-5", "high", None),
    ],
)
def test_claude_route_record_carries_the_gated_effort(monkeypatch, model, effort, expected):
    output = _claude_route_record(monkeypatch, model, effort)
    assert output is not None
    # The record may add Claude Code's [1m] context hint to gateway GPT ids.
    assert output["model"].removesuffix("[1m]") == model
    if expected is None:
        assert "effort" not in output
    else:
        assert output["effort"] == expected


def test_claude_route_record_without_a_capable_revision_leaves_effort_out(monkeypatch):
    """A non-capable revision's hook output carries no effort field."""
    monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v0")
    output = _claude_route_record(monkeypatch, "system.ai.claude-opus-5-5", "high")
    assert output is not None
    assert "effort" not in output


@pytest.mark.parametrize(
    ("model", "effort", "expected"),
    [
        ("system.ai.gpt-6-1-terra", "high", "high"),
        ("system.ai.gpt-6-1-terra", "max", "high"),
        ("system.ai.claude-opus-5-5", "high", "high"),
        ("system.ai.claude-opus-5-5", "max", "high"),
        ("system.ai.claude-haiku-5-5", "max", "high"),
    ],
)
def test_claude_route_gates_the_gateway_alias_claude_code_routes(model, effort, expected):
    # Claude Code routes by the gateway alias with its [1m] context suffix.
    alias = routing.encode_anthropic_gateway_model(model) + "[1m]"
    assert (
        routing.routed_effort_level(effort, alias, read_catalog=False, claude_route=True)
        == expected
    )


def test_exact_catalog_slug_wins_over_the_normalized_key(tmp_path, monkeypatch):
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(tmp_path / "env.json"))
    # Both slugs normalize to `gpt-5-5`; only `gpt-5.5` matches exactly.
    (tmp_path / "env.models.json").write_text(
        json.dumps(
            {
                "models": [
                    {"slug": "gpt-5-5", "supported_reasoning_levels": _levels("low")},
                    {"slug": "gpt-5.5", "supported_reasoning_levels": _levels("low", "max")},
                ]
            },
        ),
        encoding="utf-8",
    )
    assert routing.codex_catalog_efforts("gpt-5.5") == ("low", "max")


def test_relative_managed_catalog_resolves_beside_the_managed_config(tmp_path, monkeypatch):
    import ucode.codex_config as codex_config

    managed_dir = tmp_path / "managed"
    managed_dir.mkdir()
    managed = managed_dir / "managed_config.toml"
    managed.write_text('model_catalog_json = "rel/catalog.json"\n', encoding="utf-8")
    catalog = managed_dir / "rel" / "catalog.json"
    catalog.parent.mkdir()
    catalog.write_text(
        json.dumps(
            {
                "models": [
                    {"slug": "gpt-6-1-terra", "supported_reasoning_levels": _levels("low", "high")}
                ]
            },
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(codex_config, "codex_managed_config_path", lambda: managed)
    monkeypatch.setattr(codex_config, "custom_catalog_path", _custom_catalog_path)
    # The relative reference resolves against the managed config's own directory,
    # for the launcher's helper and the gate's catalog lookup alike.
    assert codex_config.managed_catalog_path(managed) == catalog
    assert codex_config.custom_catalog_path() == catalog
    assert routing.codex_catalog_efforts("gpt-6-1-terra") == ("low", "high")


def test_claude_route_skips_the_codex_catalog(session_routing_catalog, monkeypatch):
    # The Codex catalog lists claude models with only `none`, which is what Codex
    # validates, so the Codex gate drops the level; the Claude route reads no catalog.
    assert routing.routed_effort_level("high", "claude-haiku-5-5") is None
    output = _claude_route_record(monkeypatch, "claude-haiku-5-5", "high")
    assert output is not None
    assert output["effort"] == "high"


def test_malformed_catalog_entry_falls_through_to_the_next_catalog(tmp_path, monkeypatch):
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(tmp_path / "env.json"))
    (tmp_path / "env.models.json").write_text(
        json.dumps({"models": [{"slug": "gpt-6-1-terra", "supported_reasoning_levels": "low"}]}),
        encoding="utf-8",
    )
    configured = tmp_path / "managed.json"
    configured.write_text(
        json.dumps(
            {
                "models": [
                    {"slug": "gpt-6-1-terra", "supported_reasoning_levels": _levels("low", "high")}
                ]
            },
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("ucode.codex_config.custom_catalog_path", lambda: configured)
    # The session catalog's malformed entry resolves nothing; the configured one lists it.
    assert routing.codex_catalog_efforts("gpt-6-1-terra") == ("low", "high")


@pytest.mark.parametrize("model", ["system.ai.glm-5-2", "system.ai.kimi-k3"])
def test_claude_route_clamps_hosted_levels_to_proven_spawn_levels(model):
    # Claude Code's routed spawns are only proven on low, medium and high.
    assert (
        routing.routed_effort_level("max", model, read_catalog=False, claude_route=True) == "high"
    )
    assert routing.routed_effort_level("max", model) == "max"


def test_abandoned_selection_is_reported_once_by_the_boundary(monkeypatch, metrics_recorder):
    entered, release, finished = (threading.Event() for _ in range(3))

    def stalled_http(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        raise TimeoutError("selection timed out")

    monkeypatch.setattr(routing.urllib.request, "urlopen", stalled_http)

    def select(_task):
        try:
            return routing.select_route(
                "https://routing.invalid",
                "token",
                "task",
                [("model", "claude")],
                router_name="router",
                timeout=0.05,
            )
        finally:
            finished.set()

    try:
        result = routing.resolve_spawn_route(
            {"tool_name": "Agent", "tool_input": {"prompt": "task"}},
            is_spawn_agent=lambda name: name == "Agent",
            decision_fn=select,
            model_id_mapper=lambda model: model,
            deadline=time.monotonic() + 0.1,
        )
        assert result is None
        assert entered.is_set()
    finally:
        release.set()
        assert finished.wait(5)
    assert (
        len(metric_observations(metrics_recorder, routing.metrics.ROUTING_DECISION_DURATION_MS))
        == 1
    )
    errors = metric_observations(metrics_recorder, routing.metrics.UG_CLI_ERROR)
    assert len(errors) == 1
    assert errors[0][1]["operation"] == "routing_decision"


def test_print_mode_router_failure_falls_back_and_records_the_failure(
    monkeypatch, metrics_recorder
):
    from types import SimpleNamespace

    monkeypatch.setattr(v2, "routing_payload_within", lambda timeout, *_a, **_k: (None, timeout))
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_a, **_k: (None, "router request failed: reset"),
    )
    catalog = SimpleNamespace(model_ids=["claude-x"])
    result = v2._route_print_mode_prompt(
        {"workspace": "https://example.databricks.com"}, "token", "hello", catalog, lambda m: m
    )
    # The headless prompt keeps Claude's default and the fallback is recorded once.
    assert result is None
    assert len(metric_observations(metrics_recorder, routing.metrics.UG_CLI_ERROR)) == 1


def test_decision_duration_starts_at_the_selection(metrics_recorder):
    """The boundary began at 0 s, the selection at 5 s, and the decision ended at 7 s: the
    decision duration is the selection's two seconds, not the boundary's seven."""
    from ucode.smart_routing import deadline

    now = [0.0]
    owner = deadline.MissOwner(100.0, clock=lambda: now[0])
    now[0] = 5.0
    assert owner.begin_selection()
    now[0] = 7.0
    owner.finish_selection(None)
    # A decline check after the selection runs until 9 s; it is not part of the decision.
    now[0] = 9.0
    deadline.report_selection(0.0, None, clock=lambda: now[0], owner=owner)
    [(duration, _)] = metric_observations(
        metrics_recorder, routing.metrics.ROUTING_DECISION_DURATION_MS
    )
    assert duration == 2000
