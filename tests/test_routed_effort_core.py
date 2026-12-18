"""The routed effort gate: per-model levels, precedence, and router opt-in."""

import io
import json

import pytest

from ucode.codex_config import custom_catalog_path as _custom_catalog_path
from ucode.smart_routing import routing, session_env, v2


@pytest.fixture(autouse=True)
def _no_host_catalog(monkeypatch):
    """Level tests read no session env file and no host Codex config."""
    monkeypatch.delenv(session_env.SESSION_ENV_VAR, raising=False)
    monkeypatch.setattr("ucode.codex_config.custom_catalog_path", lambda: None)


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
