"""Tests for Claude Code smart-routing helpers."""

from __future__ import annotations

import hashlib
import json

import pytest

from tests.integration.utils.model_discovery import claude_desktop_model_id
from tests.owners import TestOwner
from ucode.smart_routing import claude_routing, routing


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("main.models.custom", "anthropic-aigw-42886d28-main.models.custom"),
        ("system.ai.glm-5-2", "anthropic-aigw-73ea02b2-system.ai.glm-5-2"),
        ("main.models.custom_39887", "anthropic-aigw-abab0fe9-main.models.custom_39887"),
        ("main.models.claude_haiku", "main.models.claude_haiku"),
        ("main.models.ANTHROPIC_ROUTE", "main.models.ANTHROPIC_ROUTE"),
        (
            "anthropic-aigw-42886d28-main.models.custom",
            "anthropic-aigw-42886d28-main.models.custom",
        ),
    ],
)
def test_claude_discovery_model_id(model, expected):
    assert routing.claude_discovery_model_id(model) == expected


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("system.ai.gpt-5", "anthropic-aigw-115121115116101109.097105.103112116045053[1m]"),
        (
            "system.ai.gpt-5[1m]",
            "anthropic-aigw-115121115116101109.097105.103112116045053[1m]",
        ),
        (
            "system.ai.gpt-5[200k]",
            "anthropic-aigw-115121115116101109.097105.103112116045053[200k]",
        ),
        (
            "system.ai.gpt-oss-120b",
            "anthropic-aigw-115121115116101109.097105.103112116045111115115045049050048098",
        ),
        ("system.ai.claude-sonnet-5", "system.ai.claude-sonnet-5"),
        ("system.ai.claude-opus-5[1m]", "system.ai.claude-opus-5[1m]"),
        (
            "anthropic-aigw-413de6c6-system.ai.claude-sonnet-5",
            "anthropic-aigw-413de6c6-system.ai.claude-sonnet-5",
        ),
        (
            "system.ai.模型",
            "anthropic-aigw-115121115116101109.097105.230168161229158139",
        ),
        ("main.models.claude_haiku", "main.models.claude_haiku"),
        ("us.anthropic.claude-sonnet-4-5-v1:0", "us.anthropic.claude-sonnet-4-5-v1:0"),
        (
            "main.models.custom_39887",
            "main.models.custom_39887",
        ),
        (
            "main.models.custom[1m]",
            "main.models.custom[1m]",
        ),
        (
            "claude.models.gpt-5",
            "claude.models.gpt-5",
        ),
    ],
)
def test_desktop_model_id_matches_backend_wire_format(model, expected):
    assert routing.claude_desktop_model_id(model) == expected
    assert claude_desktop_model_id(model) == expected


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize(
    ("model", "expected_model"),
    [
        ("system.ai.gpt-5", "system.ai.gpt-5[1m]"),
        ("system.ai.glm-5-2", "system.ai.glm-5-2"),
    ],
)
def test_desktop_model_id_encodes_canonical_legacy_and_numeric_ids_once(model, expected_model):
    alias = routing.claude_desktop_model_id(model)
    assert routing.claude_desktop_model_id(routing.claude_discovery_model_id(model)) == alias
    assert routing.claude_desktop_model_id(alias) == alias
    assert routing.unwrap_anthropic_gateway_model(alias) == expected_model
    assert claude_desktop_model_id(routing.claude_discovery_model_id(model)) == alias
    assert claude_desktop_model_id(alias) == alias


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize(
    "model",
    [
        "main.models.custom",
        "main.models.custom[1m]",
        "gpt_catalog.模型.claude[1m]",
        "us.anthropic.claude-sonnet-4-5-v1:0",
        "gpt-5",
        "gpt-5[1m]",
        "anthropic-aigw-42886d28-main.models.custom",
        "anthropic-aigw-109097105110.109111100101108115.099117115116111109",
    ],
)
def test_desktop_preserves_non_hosted_routing_ids(model):
    assert routing.claude_desktop_model_id(model) == model
    assert claude_desktop_model_id(model) == model


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("suffix", ["[1m]", "[200k]"])
def test_desktop_numeric_context_hint_stays_outside_custom_target(suffix):
    alias = "anthropic-aigw-109097105110.109111100101108115.099117115116111109"
    assert routing.claude_desktop_model_id(alias + suffix) == alias + suffix


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_desktop_normalizes_previously_encoded_gpt_hint():
    alias = "anthropic-aigw-115121115116101109.097105.103112116045053091049109093"
    expected = "anthropic-aigw-115121115116101109.097105.103112116045053[1m]"
    assert routing.claude_desktop_model_id(alias) == expected
    assert claude_desktop_model_id(alias) == expected


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize("gateway_hash", ["c442a48", "bf79c578", "BF79C578"])
def test_gateway_model_unwrap_preserves_model_and_context_hint(gateway_hash):
    model = "system.ai.gpt-6-1-sol[1m]"

    assert routing.unwrap_anthropic_gateway_model(f"anthropic-aigw-{gateway_hash}-{model}") == model


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize(
    "model",
    [
        "system.ai.gpt-6-1-sol[1m]",
        "anthropic-aigw-123456-system.ai.gpt-6-1-sol",
        "anthropic-aigw-123456789-system.ai.gpt-6-1-sol",
        "anthropic-aigw-zzzzzzz-system.ai.gpt-6-1-sol",
        "anthropic-aigw-c442a48-",
    ],
)
def test_gateway_model_unwrap_leaves_other_ids_unchanged(model):
    assert routing.unwrap_anthropic_gateway_model(model) == model


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("suffix", ["", "[1m]"])
def test_gateway_desktop_alias_matches_backend_wire_format(suffix):
    alias = "anthropic-aigw-115121115116101109.097105.103112116045053"
    assert routing.unwrap_anthropic_gateway_model(alias + suffix) == "system.ai.gpt-5" + suffix


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize(
    "alias",
    [
        "anthropic-aigw-",
        "anthropic-aigw-1",
        "anthropic-aigw-999",
        "anthropic-aigw-255",
        "anthropic-aigw-195040",
        "anthropic-aigw-115.0971.103",
        "anthropic-aigw-115..103",
        "anthropic-aigw-115.097.103.",
        "anthropic-aigw-.115.097.103",
        "anthropic-aigw-115.abc.103",
        "anthropic-aigw-000",
        "anthropic-aigw-010013",
        "anthropic-aigw-109097105110.109111100101108115.099117115116111109",
        "anthropic-aigw-115121115116101109.097105.103010",
        "anthropic-aigw-115121115116101109.097105.103032112",
        "anthropic-aigw-115121115116101109.097105.103[foo]",
    ],
)
def test_gateway_desktop_alias_preserves_malformed_ids(alias):
    assert routing.unwrap_anthropic_gateway_model(alias) == alias


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize(
    "model,alias,cli_alias",
    [
        (
            "main.models.custom",
            "anthropic-aigw-109097105110.109111100101108115.099117115116111109",
            "anthropic-aigw-42886d28-main.models.custom",
        ),
        (
            "main.mcao.my_gpt[1m]",
            "anthropic-aigw-109097105110.109099097111.109121095103112116091049109093",
            "anthropic-aigw-313b5e6b-main.mcao.my_gpt[1m]",
        ),
        (
            "main.mcao.模型",
            "anthropic-aigw-109097105110.109099097111.230168161229158139",
            "anthropic-aigw-9765a631-main.mcao.模型",
        ),
    ],
)
def test_custom_desktop_aliases_preserve_literal_ids_without_changing_cli(model, alias, cli_alias):
    assert routing.encode_anthropic_gateway_model(model) == alias
    assert routing.unwrap_anthropic_gateway_model(alias, hosted_only=False) == model
    assert routing.unwrap_anthropic_gateway_model(alias + "[200k]", hosted_only=False) == model
    assert routing.unwrap_anthropic_gateway_model(alias) == alias
    assert routing.claude_discovery_model_id(model) == cli_alias
    assert claude_desktop_model_id(model, custom_services=True) == alias
    assert claude_desktop_model_id(alias, custom_services=True) == alias
    assert claude_desktop_model_id(alias + "[200k]", custom_services=True) == alias


@pytest.mark.owner(test_owner=TestOwner.XSH310)
@pytest.mark.parametrize(
    ("tool_name", "expected"),
    [("Agent", True), ("Task", True), (" task ", True), ("Bash", False), (None, False)],
)
def test_spawn_tool_detector_matches_agent_and_legacy_task(tool_name, expected):
    assert claude_routing.is_spawn_agent_tool(tool_name) is expected


@pytest.mark.owner(test_owner=TestOwner.ARNAVSINGHVI11)
@pytest.mark.parametrize(
    ("tool_input", "original_model", "original_subagent_type"),
    [
        ({"model": "sonnet", "subagent_type": "Explore"}, "sonnet", "Explore"),
        ({"subagent_type": "ug-smart-router:sonnet"}, None, "ug-smart-router:sonnet"),
        ({}, None, None),
        (None, None, None),
    ],
)
def test_decision_keeps_original_choice_and_tool_identity(
    tmp_path, tool_input, original_model, original_subagent_type
):
    decisions = tmp_path / "decisions.jsonl"
    payload = {"session_id": "session-1", "tool_use_id": "call-1", "tool_input": tool_input}
    decision = routing.RoutingDecision(model="system.ai.claude-haiku-5-5")

    routing.write_decision_record(decisions, payload, "inspect parser", decision, decision.model)

    record = json.loads(decisions.read_text())
    assert record["tool_use_id"] == "call-1"
    assert record["original_model"] == original_model
    assert record["original_subagent_type"] == original_subagent_type
    assert record["requested_model"] == record["router_model"] == decision.model
    assert payload["tool_input"] == tool_input


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_canary_and_audit_are_written(tmp_path, monkeypatch):
    canary = tmp_path / "canary.json"
    audit = tmp_path / "audit.jsonl"
    monkeypatch.setattr(claude_routing, "CANARY_PATH", canary)
    monkeypatch.setattr(claude_routing, "AUDIT_PATH", audit)

    claude_routing.record_session_start({"session_id": "s1", "model": "system.ai.claude-opus-4-8"})
    claude_routing.record_subagent_start(
        {
            "session_id": "s1",
            "agent_id": "a1",
            "agent_type": "Explore",
            "model": "system.ai.claude-sonnet-5",
        }
    )

    assert json.loads(canary.read_text())["session_id"] == "s1"
    assert json.loads(audit.read_text().strip())["agent_id"] == "a1"


@pytest.mark.owner(test_owner=TestOwner.ARNAVSINGHVI11)
@pytest.mark.parametrize("include_task_text", [True, False])
def test_decision_is_reconciled_with_actual_subagent_model(
    tmp_path, monkeypatch, include_task_text
):
    decisions = tmp_path / "decisions.jsonl"
    audit = tmp_path / "audit.jsonl"
    monkeypatch.setattr(claude_routing, "DECISIONS_PATH", decisions)
    monkeypatch.setattr(claude_routing, "AUDIT_PATH", audit)
    task = "Review this code: " + "x" * 10000
    decision = routing.RoutingDecision(
        model="system.ai.claude-opus-4-8",
        rationale="why " * 1000,
        raw_rationale="raw " * 1000,
        explanation={"task_understanding": task},
    )
    routing.write_decision_record(
        decisions,
        {"session_id": "s1"},
        task,
        decision,
        decision.model,
        include_task_text=include_task_text,
    )
    saved = json.loads(decisions.read_text())
    if include_task_text:
        assert saved["task_name"] == task
        assert saved["explanation"] == decision.explanation
    else:
        assert "task_name" not in saved
        assert "explanation" not in saved
        assert saved["task_sha256"] == hashlib.sha256(task.encode()).hexdigest()
        assert saved["task_length"] == len(task)
        assert task not in decisions.read_text()
    assert saved["rationale"] == decision.rationale
    assert saved["raw_rationale"] == decision.raw_rationale

    record = claude_routing.record_subagent_start(
        {"session_id": "s1", "agent_id": "a1", "model": "system.ai.claude-opus-4-8"}
    )

    assert record["router_model"] == "system.ai.claude-opus-4-8"
    assert record["requested_model"] == "system.ai.claude-opus-4-8"
    assert record["matches_router_decision"] is True


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_subagent_start_without_model_reports_unknown_not_mismatch(tmp_path, monkeypatch):
    # Claude Code's SubagentStart event does not include the subagent's model,
    # so reconciliation can't verify the match — record None (unknown) rather
    # than a false mismatch. The PreToolUse hook already injected the model.
    decisions = tmp_path / "decisions.jsonl"
    audit = tmp_path / "audit.jsonl"
    monkeypatch.setattr(claude_routing, "DECISIONS_PATH", decisions)
    monkeypatch.setattr(claude_routing, "AUDIT_PATH", audit)
    decision = routing.RoutingDecision(model="system.ai.claude-sonnet-5")
    routing.write_decision_record(decisions, {"session_id": "s2"}, "x", decision, decision.model)

    record = claude_routing.record_subagent_start(
        {"session_id": "s2", "agent_id": "a2", "model": None}
    )

    assert record["requested_model"] == "system.ai.claude-sonnet-5"
    assert record["matches_router_decision"] is None


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_capped_route_models_prefers_aliased_claude_families_over_the_limit():
    custom_claude = routing.encode_anthropic_gateway_model("main.models.claude-sonnet-4-6")
    gpt_alias = routing.claude_desktop_model_id("system.ai.gpt-6-luna")
    glm_aliases = [
        f"anthropic-aigw-77df06ea-system.ai.glm-5-3-{index}"
        for index in range(routing.MAX_ROUTE_OPTIONS - 1)
    ]

    capped = routing.capped_route_models([*glm_aliases, custom_claude, gpt_alias])

    assert len(capped) == routing.MAX_ROUTE_OPTIONS
    # The aliased Claude model is rescued by family preference, not dropped by truncation.
    assert capped[0] == custom_claude
    assert capped[1:] == glm_aliases[: routing.MAX_ROUTE_OPTIONS - 1]
    assert gpt_alias not in capped


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_capped_route_models_keeps_at_limit_lists_unchanged():
    models = [f"system.ai.glm-5-3-{index}" for index in range(routing.MAX_ROUTE_OPTIONS)]
    models[0] = "system.ai.claude-sonnet-4-6"
    assert routing.capped_route_models(models) == models
