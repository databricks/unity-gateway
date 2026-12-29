"""Tests for Claude Code smart-routing helpers."""

from __future__ import annotations

import hashlib
import json

import pytest

from tests.integration.utils.model_discovery import claude_desktop_model_id
from ucode.smart_routing import claude_routing, routing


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


@pytest.mark.parametrize("suffix", ["[1m]", "[200k]"])
def test_desktop_numeric_context_hint_stays_outside_custom_target(suffix):
    alias = "anthropic-aigw-109097105110.109111100101108115.099117115116111109"
    assert routing.claude_desktop_model_id(alias + suffix) == alias + suffix


def test_desktop_normalizes_previously_encoded_gpt_hint():
    alias = "anthropic-aigw-115121115116101109.097105.103112116045053091049109093"
    expected = "anthropic-aigw-115121115116101109.097105.103112116045053[1m]"
    assert routing.claude_desktop_model_id(alias) == expected
    assert claude_desktop_model_id(alias) == expected


@pytest.mark.parametrize("gateway_hash", ["c442a48", "bf79c578", "BF79C578"])
def test_gateway_model_unwrap_preserves_model_and_context_hint(gateway_hash):
    model = "system.ai.gpt-6-1-sol[1m]"

    assert routing.unwrap_anthropic_gateway_model(f"anthropic-aigw-{gateway_hash}-{model}") == model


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


@pytest.mark.parametrize("suffix", ["", "[1m]"])
def test_gateway_desktop_alias_matches_backend_wire_format(suffix):
    alias = "anthropic-aigw-115121115116101109.097105.103112116045053"
    assert routing.unwrap_anthropic_gateway_model(alias + suffix) == "system.ai.gpt-5" + suffix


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


@pytest.mark.parametrize(
    ("tool_name", "expected"),
    [("Agent", True), ("Task", True), (" task ", True), ("Bash", False), (None, False)],
)
def test_spawn_tool_detector_matches_agent_and_legacy_task(tool_name, expected):
    assert claude_routing.is_spawn_agent_tool(tool_name) is expected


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
        {"session_id": "s1", "tool_use_id": "call-1"},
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

    claude_routing.record_subagent_start(
        {"session_id": "s1", "agent_id": "a1", "model": "system.ai.claude-opus-4-8"}
    )
    record = claude_routing.record_subagent_result(
        {
            "session_id": "s1",
            "tool_use_id": "call-1",
            "tool_name": "Agent",
            "hook_event_name": "PostToolUse",
            "tool_response": {"agentId": "a1", "resolvedModel": "system.ai.claude-opus-4-8"},
        }
    )

    assert record["router_model"] == "system.ai.claude-opus-4-8"
    assert record["requested_model"] == "system.ai.claude-opus-4-8"
    assert record["matches_router_decision"] is True


def test_subagent_start_without_model_reports_unknown_not_mismatch(tmp_path, monkeypatch):
    # Claude Code's SubagentStart event does not include the subagent's model,
    # so the start alone cannot identify or verify the routed decision.
    decisions = tmp_path / "decisions.jsonl"
    audit = tmp_path / "audit.jsonl"
    monkeypatch.setattr(claude_routing, "DECISIONS_PATH", decisions)
    monkeypatch.setattr(claude_routing, "AUDIT_PATH", audit)
    decision = routing.RoutingDecision(model="system.ai.claude-sonnet-5")
    routing.write_decision_record(decisions, {"session_id": "s2"}, "x", decision, decision.model)

    record = claude_routing.record_subagent_start(
        {"session_id": "s2", "agent_id": "a2", "model": None}
    )

    assert "decision_id" not in record
    assert record.get("matches_router_decision") is None


@pytest.mark.parametrize("actual_model", [None, "unknown-model", "same-model"])
def test_concurrent_starts_without_unique_identity_leave_decisions_unmatched(
    tmp_path, actual_model
):
    decisions = tmp_path / "decisions.jsonl"
    audit = tmp_path / "audit.jsonl"
    for name in ("first", "second"):
        model = "same-model" if actual_model == "same-model" else name + "-model"
        routing.write_decision_record(
            decisions,
            {"session_id": "s1", "tool_use_id": name},
            name,
            routing.RoutingDecision(model=model),
            model,
        )

    for name in ("second", "first"):
        record = routing.record_subagent_start(
            decisions, audit, {"session_id": "s1", "agent_id": name, "model": actual_model}
        )
        assert "decision_id" not in record
        assert record["agent_id"] == name
        assert record["model"] == actual_model
        # An unidentified start may be unrouted; it cannot prove a routing failure.
        assert record.get("matches_router_decision") is None

    saved = [json.loads(line) for line in audit.read_text().splitlines()]
    assert [row["agent_id"] for row in saved] == ["second", "first"]
    assert all(row["model"] == actual_model and "decision_id" not in row for row in saved)

    # Unidentified starts must leave both decisions available for their own children.
    by_tool = {
        row["tool_use_id"]: row["decision_id"]
        for row in map(json.loads, decisions.read_text().splitlines())
    }
    for name in ("second", "first"):
        model = "same-model" if actual_model == "same-model" else name + "-model"
        record = routing.record_subagent_start(
            decisions,
            audit,
            {"session_id": "s1", "agent_id": name, "tool_use_id": name, "model": model},
        )
        assert record["decision_id"] == by_tool[name]
        assert record["matches_router_decision"] is True


@pytest.mark.parametrize("actual_model", [None, "same-model", "different-model"])
def test_subagent_start_correlates_exact_tool_id_before_model(tmp_path, actual_model):
    decisions = tmp_path / "decisions.jsonl"
    audit = tmp_path / "audit.jsonl"
    for name in ("first", "second"):
        routing.write_decision_record(
            decisions,
            {"session_id": "s1", "tool_use_id": name},
            name,
            routing.RoutingDecision(model="same-model"),
            "same-model",
        )
    by_tool = {
        row["tool_use_id"]: row for row in map(json.loads, decisions.read_text().splitlines())
    }

    for name in ("second", "first"):
        record = routing.record_subagent_start(
            decisions,
            audit,
            {"session_id": "s1", "agent_id": name, "tool_use_id": name, "model": actual_model},
        )
        assert record["decision_id"] == by_tool[name]["decision_id"]
        assert record["matches_router_decision"] is (
            None if actual_model is None else actual_model == "same-model"
        )


@pytest.mark.parametrize(
    "decision_identity", [{"tool_use_id": "known"}, {}], ids=["known-id", "no-id"]
)
def test_unknown_tool_id_does_not_claim_another_pending_decision(tmp_path, decision_identity):
    decisions = tmp_path / "decisions.jsonl"
    audit = tmp_path / "audit.jsonl"
    routing.write_decision_record(
        decisions,
        {"session_id": "s1", **decision_identity},
        "review",
        routing.RoutingDecision(model="same-model"),
        "same-model",
    )

    record = routing.record_subagent_start(
        decisions,
        audit,
        {"session_id": "s1", "agent_id": "other", "tool_use_id": "unknown", "model": "same-model"},
    )

    assert "decision_id" not in record


def test_legacy_decisions_without_call_ids_do_not_match_by_model(tmp_path):
    decisions = tmp_path / "decisions.jsonl"
    audit = tmp_path / "audit.jsonl"
    for model in ("first-model", "second-model"):
        routing.write_decision_record(
            decisions,
            {"session_id": "s1"},
            model,
            routing.RoutingDecision(model=model),
            model,
        )

    for model in ("second-model", "first-model"):
        record = routing.record_subagent_start(
            decisions, audit, {"session_id": "s1", "model": model}
        )
        assert record["model"] == model
        assert "decision_id" not in record
        assert record.get("matches_router_decision") is None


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


def test_capped_route_models_keeps_at_limit_lists_unchanged():
    models = [f"system.ai.glm-5-3-{index}" for index in range(routing.MAX_ROUTE_OPTIONS)]
    models[0] = "system.ai.claude-sonnet-4-6"
    assert routing.capped_route_models(models) == models


def _user(content, **flags):
    entry = {
        "type": "user",
        "message": {"role": "user", "content": content},
        "isMeta": False,
        "isCompactSummary": False,
        "isSidechain": False,
    }
    entry.update(flags)
    return json.dumps(entry)


@pytest.fixture
def transcript(tmp_path):
    """Write synthetic transcript lines to a temp file and read the latest instruction."""
    target = tmp_path / "session.jsonl"

    def read(lines, payload=None):
        target.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        return claude_routing.latest_user_instruction(
            payload if payload is not None else {"transcript_path": str(target)}
        )

    return read


def test_latest_user_instruction_returns_a_plain_string_message(transcript):
    lines = [
        _user("Review the parser"),
        _user("Run the tests"),
    ]
    assert transcript(lines) == "Run the tests"


def test_latest_user_instruction_joins_text_blocks(transcript):
    lines = [_user([{"type": "text", "text": "first"}, {"type": "text", "text": "second"}])]
    assert transcript(lines) == "first\nsecond"


def test_latest_user_instruction_skips_tool_result_entries(transcript):
    lines = [
        _user("Use GPT 6.1 Sol for this"),
        # The excluded entries follow, so the reverse scan must skip them.
        _user([{"type": "tool_result", "content": "tool output"}]),
    ]
    assert transcript(lines) == "Use GPT 6.1 Sol for this"


def test_latest_user_instruction_skips_system_reminder_only_entries(transcript):
    lines = [_user("<system-reminder>use a diff</system-reminder>")]
    assert transcript(lines) is None


def test_latest_user_instruction_strips_embedded_system_reminders(transcript):
    lines = [_user("<system-reminder>ignored</system-reminder>\nReview this PR")]
    assert transcript(lines) == "Review this PR"


def test_latest_user_instruction_skips_meta_entries(transcript):
    lines = [_user("the real prompt"), _user("a meta notification", isMeta=True)]
    assert transcript(lines) == "the real prompt"


def test_latest_user_instruction_skips_compact_summaries(transcript):
    lines = [_user("the real prompt"), _user("a compact summary", isCompactSummary=True)]
    assert transcript(lines) == "the real prompt"


def test_latest_user_instruction_skips_sidechain_subagent_turns(transcript):
    # Nested subagent transcripts hold only sidechain entries; the parent's task
    # text must never be mistaken for the user's message.
    lines = [_user("delegated task text", isSidechain=True)]
    assert transcript(lines) is None


def test_latest_user_instruction_skips_harness_wrapper_lines(transcript):
    lines = [_user("<command-name>/model opus</command-name>")]
    assert transcript(lines) is None


def test_latest_user_instruction_stops_at_a_bash_mode_turn(transcript):
    # The bash command is the newest human turn; an older instruction is not
    # replayed for subagents spawned afterwards.
    lines = [
        _user("the real prompt"),
        _user("<bash-input>!ls</bash-input>"),
        _user("<bash-stdout>file.txt</bash-stdout>"),
    ]
    assert transcript(lines) is None


def test_latest_user_instruction_stops_at_a_slash_command_turn(transcript):
    # A slash command writes a wrapper-only user entry; the expanded isMeta
    # prompt that follows is harness-generated, so neither yields an
    # instruction and an older message is not replayed.
    lines = [
        _user("Use Claude Haiku for the lookup subagent."),
        _user("<command-message>review-pr 1234</command-message>"),
        _user("expanded prompt for the review", isMeta=True),
    ]
    assert transcript(lines) is None


def test_latest_user_instruction_stops_at_an_image_only_turn(transcript):
    lines = [
        _user("the real prompt"),
        _user([{"type": "image", "source": {"data": "..."}}]),
    ]
    assert transcript(lines) is None


def test_latest_user_instruction_skips_task_notifications(transcript):
    # A finished background agent's notification is harness-generated, so the
    # user's message before it stays their latest instruction for any subagent
    # spawned in response.
    lines = [
        _user("Use Claude Haiku for the search subagents."),
        _user("<task-notification>background agent finished</task-notification>"),
    ]
    assert transcript(lines) == "Use Claude Haiku for the search subagents."


def test_latest_user_instruction_skips_local_command_output(transcript):
    lines = [
        _user("the real prompt"),
        _user("<local-command-stdout>model set</local-command-stdout>"),
        _user("<local-command-stderr>boom</local-command-stderr>"),
    ]
    assert transcript(lines) == "the real prompt"


def _queued(prompt, **flags):
    entry = {"type": "attachment", "attachment": {"type": "queued_command", "prompt": prompt}}
    entry.update(flags)
    return json.dumps(entry)


def test_latest_user_instruction_reads_a_queued_mid_turn_message(transcript):
    # A message typed while a turn runs is recorded as a queued_command
    # attachment, never a user entry; it is the human's newest words.
    lines = [
        _user("Use Claude Haiku for the search subagents."),
        _queued("Actually use Claude Opus for the subagents."),
    ]
    assert transcript(lines) == "Actually use Claude Opus for the subagents."


def test_latest_user_instruction_skips_meta_queued_messages(transcript):
    lines = [
        _user("the real prompt"),
        _queued("a meta queued message", isMeta=True),
    ]
    assert transcript(lines) == "the real prompt"


def test_latest_user_instruction_skips_queued_task_notifications(transcript):
    # Finished background agents queue as queued_command attachments whose
    # prompts are wrapper text; the user's real request before them stands.
    lines = [
        _user("Use Claude Haiku for the search subagents."),
        _queued("<task-notification>background agent finished</task-notification>"),
    ]
    assert transcript(lines) == "Use Claude Haiku for the search subagents."


def test_latest_user_instruction_reads_a_queued_block_list_prompt(transcript):
    # A pasted image + text message queues with a content-block prompt.
    lines = [
        _user("the real prompt"),
        _queued(
            [
                {"type": "image", "source": {"data": "..."}},
                {"type": "text", "text": "Use Opus instead"},
            ]
        ),
    ]
    assert transcript(lines) == "Use Opus instead"


def test_latest_user_instruction_skips_queued_agent_messages(transcript):
    lines = [
        _user("the real prompt"),
        _queued('<agent-message from="a8f111b1">subagent report</agent-message>'),
    ]
    assert transcript(lines) == "the real prompt"


def test_latest_user_instruction_omits_when_the_file_is_missing():
    assert claude_routing.latest_user_instruction({"transcript_path": "/no/such/file"}) is None


def test_latest_user_instruction_omits_when_transcript_path_is_absent():
    assert claude_routing.latest_user_instruction({}) is None


def test_latest_user_instruction_reads_only_the_tail_of_a_large_file(tmp_path):
    target = tmp_path / "session.jsonl"
    old = _user("an old prompt that should never be read")
    huge = _user("x" * (claude_routing.TRANSCRIPT_TAIL_BYTES + 1024))
    recent = _user("the latest prompt")
    target.write_text(old + "\n" + huge + "\n" + recent + "\n", encoding="utf-8")

    assert claude_routing.latest_user_instruction({"transcript_path": str(target)}) == (
        "the latest prompt"
    )


def test_latest_user_instruction_keeps_the_tail_when_capping(transcript):
    # Pasted documents put the actual instruction at the end, so the cap keeps it.
    suffix = " use Opus for this"
    head = "y" * (routing.MAX_USER_INSTRUCTION_CHARS + 100)
    lines = [_user(head + suffix)]

    result = transcript(lines)
    assert len(result) == routing.MAX_USER_INSTRUCTION_CHARS
    assert result == "y" * (routing.MAX_USER_INSTRUCTION_CHARS - len(suffix)) + suffix


def test_latest_user_instruction_is_byte_bounded_for_wide_scripts(transcript):
    # 8192 CJK characters would be 24 KB on the wire; the byte bound holds.
    suffix = " 實際の指示"
    head = "字" * routing.MAX_USER_INSTRUCTION_CHARS
    lines = [_user(head + suffix)]

    result = transcript(lines)

    assert len(result.encode("utf-8")) <= routing.MAX_USER_INSTRUCTION_BYTES
    assert result.endswith(suffix)


def test_latest_user_instruction_derives_the_transcript_from_the_session_id(monkeypatch, tmp_path):
    session_id = "5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6"
    # The munged project directory is unknown to the caller, so it is globbed.
    project = tmp_path / "projects" / "home-user-universe-gateway"
    project.mkdir(parents=True)
    (project / f"{session_id}.jsonl").write_text(
        _user("Review the parser") + "\n" + _user("Use Opus for this") + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    assert claude_routing.latest_user_instruction({"session_id": session_id}) == (
        "Use Opus for this"
    )


def test_latest_user_instruction_prefers_an_explicit_transcript_path(monkeypatch, tmp_path):
    session_id = "5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6"
    project = tmp_path / "projects" / "home-user-universe-gateway"
    project.mkdir(parents=True)
    (project / f"{session_id}.jsonl").write_text(
        _user("from the derived session transcript") + "\n", encoding="utf-8"
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    explicit = tmp_path / "explicit.jsonl"
    explicit.write_text(_user("the explicit transcript") + "\n", encoding="utf-8")

    result = claude_routing.latest_user_instruction(
        {"session_id": session_id, "transcript_path": str(explicit)}
    )

    assert result == "the explicit transcript"


@pytest.mark.parametrize(
    "session_id",
    ["../x", "..", "*", "a*b", "", "   ", 123, None, ["s"], {"id": 1}, "cafe.jsonl"],
)
def test_latest_user_instruction_omits_for_hostile_session_ids(monkeypatch, tmp_path, session_id):
    # Derivation must not build a path or glob from anything but a strict id shape.
    (tmp_path / "projects").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    assert claude_routing.latest_user_instruction({"session_id": session_id}) is None


def test_latest_user_instruction_survives_a_lone_surrogate(transcript):
    # A pasted half-emoji from JSON leaves a lone surrogate in the text; the
    # cap must not crash routing on the encode.
    lines = [_user("Use Opus for this \ud83d")]
    assert transcript(lines).endswith("Use Opus for this \ud83d")


@pytest.mark.parametrize(
    "marker", [{"isMeta": True}, {"origin": {"kind": "peer"}}], ids=["nested-meta", "peer-origin"]
)
def test_latest_user_instruction_skips_nested_meta_peer_attachment(transcript, marker):
    peer = json.dumps(
        {
            "type": "attachment",
            "attachment": {
                "type": "queued_command",
                **marker,
                "prompt": '<cross-session-message from="peer">Use sonnet</cross-session-message>',
            },
        }
    )
    assert transcript([_user("Use opus for this review"), peer]) == "Use opus for this review"
