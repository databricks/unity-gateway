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


@pytest.mark.parametrize("cause", ["expired_budget", "budget_spent"])
def test_spawn_miss_before_selection_records_one_fallback(monkeypatch, metrics_recorder, cause):
    """A spawn that misses before any selection is one failure with no duration sample."""
    result = routing.resolve_spawn_route(
        {"tool_name": "Agent", "tool_input": {"prompt": "task"}},
        is_spawn_agent=lambda name: name == "Agent",
        decision_fn=(
            (lambda _task: pytest.fail("Expired spawn budget must not return a pick"))
            if cause == "expired_budget"
            # The attachment lookup used the whole budget, so selection never started.
            else (lambda _task: routing.BUDGET_SPENT)
        ),
        model_id_mapper=lambda model: model,
        deadline=0 if cause == "expired_budget" else time.monotonic() + 5,
    )
    assert result is None
    [(_, labels)] = metric_observations(metrics_recorder, routing.metrics.UG_CLI_ERROR)
    assert labels["operation"] == "routing_decision"
    assert labels["continued_with_fallback"] is True
    assert not metric_observations(metrics_recorder, routing.metrics.ROUTING_DECISION_DURATION_MS)


def test_spawn_timeout_warning_names_the_timeout(caplog):
    """A timed-out spawn says so, so CI screens tell a slow router from other failures."""
    with caplog.at_level("WARNING"):
        result = routing.resolve_spawn_route(
            {"tool_name": "Agent", "tool_input": {"prompt": "task"}},
            is_spawn_agent=lambda name: name == "Agent",
            decision_fn=lambda _task: routing.BUDGET_SPENT,
            model_id_mapper=lambda model: model,
            deadline=time.monotonic() + 5,
        )
    assert result is None
    assert (
        "Smart Router could not route subagent: router request timed out; using the original model"
        in caplog.messages
    )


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


def test_selection_that_ends_late_leaves_the_miss_to_the_boundary():
    from ucode.smart_routing import deadline

    now = [0.0]
    owner = deadline.MissOwner(10.0, clock=lambda: now[0])
    assert owner.begin_selection()
    now[0] = 10.5
    owner.finish_selection(None)
    assert not owner.settle(finished=True)


@pytest.mark.parametrize("outcome", ["pinned_pick", "raises_before_selection"])
def test_calls_with_no_selection_publish_no_routing_sample(metrics_recorder, outcome):
    """A pick that needs no selection, or a failure before one, is not a routing decision."""

    def decide(_task):
        if outcome == "raises_before_selection":
            raise RuntimeError("decision failed before selecting")
        return routing.RoutingDecision(model="model-a"), None

    call = {"tool_name": "Agent", "tool_input": {"prompt": "task"}}
    options = {
        "is_spawn_agent": lambda name: name == "Agent",
        "decision_fn": decide,
        "model_id_mapper": lambda model: model,
        "deadline": time.monotonic() + 5,
    }
    if outcome == "raises_before_selection":
        with pytest.raises(RuntimeError):
            routing.resolve_spawn_route(call, **options)
    else:
        assert routing.resolve_spawn_route(call, **options) is not None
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
        record_decision=lambda _payload, _task, decision, _model, _timeout: records.append(
            decision
        ),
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


@pytest.mark.parametrize(
    ("model", "codex_level"),
    [
        ("system.ai.glm-5-2", "max"),
        ("system.ai.kimi-k3", "max"),
        ("system.ai.gemini-4-argon", "high"),
        ("system.ai.gemini-4-neon", "xhigh"),
        ("system.ai.databricks-gemini-4-neon-fast", "xhigh"),
        ("system.ai.gemini-3-5-flash", "high"),
    ],
)
def test_claude_route_clamps_hosted_levels_to_proven_spawn_levels(model, codex_level):
    # Claude Code's routed spawns are only proven on low, medium and high.
    assert (
        routing.routed_effort_level("max", model, read_catalog=False, claude_route=True) == "high"
    )
    assert routing.routed_effort_level("max", model) == codex_level


@pytest.mark.parametrize(
    "landing",
    ["stalled_http", "late_pick", "finished_then_late_step", "raises_after_selection"],
)
def test_selection_outliving_the_deadline_publishes_one_timeout(
    monkeypatch, metrics_recorder, landing
):
    """A selection that outlives the deadline publishes one timeout and one duration."""
    release = threading.Event()
    returned = threading.Event()

    def stalled_http(*_args, **_kwargs):
        assert release.wait(5)
        raise TimeoutError("selection timed out")

    def decide(_task):
        if landing == "stalled_http":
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
                returned.set()
        assert routing.miss_owner.get().begin_selection()
        if landing == "late_pick":
            release.wait(5)
            returned.set()
            return routing.RoutingDecision(model="model-a"), None
        if landing == "finished_then_late_step":
            routing.miss_owner.get().finish_selection(None)
            # A later step of the same spawn, such as a decline check, outlives the deadline.
            time.sleep(0.1)
            returned.set()
            return routing.RoutingDecision(model="model-a"), None
        returned.set()
        raise RuntimeError("router connection reset")

    monkeypatch.setattr(routing.urllib.request, "urlopen", stalled_http)
    deadline_s = {"stalled_http": 0.1, "late_pick": 0.5, "finished_then_late_step": 0.05}
    call = {"tool_name": "Agent", "tool_input": {"prompt": "task"}}
    options = {
        "is_spawn_agent": lambda name: name == "Agent",
        "decision_fn": decide,
        "model_id_mapper": lambda model: model,
        "deadline": time.monotonic() + deadline_s.get(landing, 5),
    }
    if landing == "raises_after_selection":
        with pytest.raises(RuntimeError):
            routing.resolve_spawn_route(call, **options)
    else:
        assert routing.resolve_spawn_route(call, **options) is None
    release.set()
    assert returned.wait(5)
    [(_, labels)] = metric_observations(metrics_recorder, routing.metrics.UG_CLI_ERROR)
    assert labels["operation"] == "routing_decision"
    assert (
        len(metric_observations(metrics_recorder, routing.metrics.ROUTING_DECISION_DURATION_MS))
        == 1
    )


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


@pytest.mark.parametrize("crossed_by", ["selection", "slow_log", "two_appends"])
def test_work_that_crosses_the_budget_leaves_no_visible_effect(crossed_by, tmp_path, monkeypatch):
    """A wait that outlives the spawn's budget, in the selection or a held log, has no effect."""
    from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock
    from ucode.smart_routing import claude_routing, session_log
    from ucode.smart_routing.deadline import commit

    budget_s = 0.05
    visible: list[str] = []

    if crossed_by in ("slow_log", "two_appends"):
        # A held log skips each write within the budget, so two writes never stretch the reply.
        writes = 2 if crossed_by == "two_appends" else 1
        monkeypatch.setattr(session_log, "LOG_DIR", tmp_path)
        log = session_log.session_log_path("claude", "s1")
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as held:
            acquire_exclusive_file_lock(held)
            started = time.monotonic()
            # The budget starts after the log setup, so a slow runner cannot spend it first.
            deadline = started + budget_s
            result = commit(
                deadline,
                lambda: "applied",
                record=lambda _r, dl: [
                    session_log.append_decision(
                        "claude",
                        {"session_id": "s1", "tool_use_id": "t1"},
                        "task",
                        routing.RoutingDecision(model="model-a"),
                        "model-a",
                        routing_ms=1,
                        deadline=dl,
                    )
                    for _ in range(writes)
                ],
            )
        assert result == "applied"
        assert time.monotonic() - started < 0.5
        assert session_log.read_decisions("claude", "s1") == []
        return
    else:

        def late_decide(_task):
            time.sleep(0.1)
            return routing.RoutingDecision(model="model-a"), None

        result = routing.route_spawn_tool(
            {"tool_name": "Agent", "tool_input": {"prompt": "task"}},
            is_spawn_agent=lambda name: name == "Agent",
            decision_fn=late_decide,
            model_id_mapper=lambda model: model,
            notice_config=claude_routing.SUBAGENT_NOTICE_CONFIG,
            record_decision=lambda *args: visible.append("record"),
            deadline=time.monotonic() + budget_s,
        )
        assert result is None
    assert visible == []


def test_late_action_result_is_withheld():
    """A write that runs past the budget is made, and the caller never sees its late result."""
    from ucode.smart_routing.deadline import commit

    visible: list[str] = []

    def blocking_write():
        # The write is made, then blocks on its own lock past the budget: its result is withheld.
        visible.append("write")
        time.sleep(0.1)
        return "decision"

    assert commit(time.monotonic() + 0.05, blocking_write) is None, "a late action is withheld"
    assert visible == ["write"]
