"""Tests for Codex smart-routing hooks."""

from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
import urllib.error
from decimal import Decimal

import pytest
from typer.testing import CliRunner

from tests.conftest import metric_observations
from ucode import cli, metrics
from ucode.smart_routing import (
    codex_interposer,
    codex_routing,
    orchestrator,
    pricing,
    session_env,
    session_log,
)
from ucode.smart_routing.codex_hooks import routing_models

WS = "https://example.databricks.com"


def test_routing_models_combines_and_deduplicates_codex_and_oss_models():
    assert routing_models(
        {
            "codex_models": ["system.ai.gpt-5-6-sol", "system.ai.gpt-oss-120b"],
            "oss_models": ["system.ai.gpt-oss-120b", "system.ai.glm-5-2"],
        }
    ) == [
        "system.ai.gpt-5-6-sol",
        "system.ai.gpt-oss-120b",
        "system.ai.glm-5-2",
    ]


class _Response:
    def __init__(self, payload: dict):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


def test_routes_with_models_from_stored_state(monkeypatch):
    monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
    captured = {}
    task = "Refactor the parser" + "x" * 5000

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.data)
        captured["timeout"] = timeout
        return _Response(
            {
                "route_selection": [
                    {"route_option": {"model": "system.ai.gpt-5-6-sol", "harness": "codex"}}
                ],
                "rationale": "Needs the strongest coding model.",
            }
        )

    monkeypatch.setattr(codex_routing.urllib.request, "urlopen", fake_urlopen)

    decision, error = codex_routing.request_routing_decision(
        WS,
        "token",
        task,
        ["system.ai.gpt-5-6-luna", "system.ai.gpt-5-6-sol"],
    )

    assert error is None
    assert decision == codex_routing.RoutingDecision(
        model="system.ai.gpt-5-6-sol",
        rationale="Needs the strongest coding model.",
        route_options=(("system.ai.gpt-5-6-luna", "codex"), ("system.ai.gpt-5-6-sol", "codex")),
        router_name=codex_routing.routing.ROUTER_NAME,
    )
    assert captured["url"] == f"{WS}/ai-gateway/routing/v1/routes:select"
    assert captured["headers"]["Authorization"] == "Bearer token"
    assert captured["body"] == {
        "route_options": [
            {"model": "system.ai.gpt-5-6-luna", "harness": "codex"},
            {"model": "system.ai.gpt-5-6-sol", "harness": "codex"},
        ],
        "task": {"prompt": task},
        "route_selector": {"router_name": codex_routing.routing.ROUTER_NAME},
    }


def test_router_name_can_be_overridden_with_environment_variable(monkeypatch):
    captured = {}
    monkeypatch.setenv("SMART_ROUTER_NAME", "  custom_router  ")

    def fake_urlopen(request, timeout):
        captured["body"] = json.loads(request.data)
        return _Response(
            {"route_selection": [{"route_option": {"model": "system.ai.gpt-5-6-sol"}}]}
        )

    monkeypatch.setattr(codex_routing.urllib.request, "urlopen", fake_urlopen)

    decision, error = codex_routing.request_routing_decision(
        WS, "token", "Refactor the parser", ["system.ai.gpt-5-6-sol"]
    )

    assert error is None
    assert decision is not None
    assert captured["body"]["route_selector"] == {"router_name": "custom_router"}


def test_blank_router_name_environment_variable_uses_default(monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_NAME", "  ")

    assert codex_routing.routing.configured_router_name() == codex_routing.routing.ROUTER_NAME


def test_router_pick_that_was_not_offered_fails_open(monkeypatch):
    monkeypatch.setattr(
        codex_routing.urllib.request,
        "urlopen",
        lambda *args, **kwargs: _Response(
            {"route_selection": [{"route_option": {"model": "gpt-5-6-sol", "harness": "codex"}}]}
        ),
    )

    decision, error = codex_routing.request_routing_decision(
        WS, "token", "Refactor the parser", ["system.ai.gpt-5-6-sol"]
    )

    assert decision is None
    assert error == "router selected a model it was not offered: 'gpt-5-6-sol'"


def test_router_failure_fails_open(monkeypatch):
    monkeypatch.setattr(
        codex_routing.urllib.request,
        "urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(urllib.error.URLError("offline")),
    )

    decision, error = codex_routing.request_routing_decision(
        WS,
        "token",
        "task",
        ["system.ai.gpt-5-6-luna", "system.ai.gpt-5-6-sol"],
    )

    assert decision is None
    assert "offline" in str(error)


def test_spawn_rewrite_preserves_original_input(monkeypatch):
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    assignment = "Review the parser's error handling."
    payload = {
        "tool_name": "collaborationspawn_agent",
        "tool_input": {
            "task_name": "reviewer",
            "message": assignment,
            "fork": False,
        },
    }
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *args, **kwargs: (
            codex_routing.RoutingDecision(
                model="databricks-gpt-5-5",
                rationale="Review needs deeper reasoning.",
            ),
            None,
        ),
    )

    output = codex_routing.route_pre_tool_use(
        payload,
        workspace=WS,
        token="token",
        available_models=["databricks-gpt-5-5"],
    )

    hook = output["hookSpecificOutput"]
    expected_message = (
        "\n┌───────────────────────────────────────────────────────────────────────────┐\n"
        "│ Using Unity Gateway Smart Router - Subagent                               │\n"
        "│ Subagent : reviewer                                                       │\n"
        "│ Selected Model : gpt-5.5                                                  │\n"
        "│ Reason : Review needs deeper reasoning.                                   │\n"
        "└───────────────────────────────────────────────────────────────────────────┘"
    )
    assert output["systemMessage"] == expected_message
    assert "Using Unity Gateway Smart Router - Subagent" in expected_message
    assert codex_routing.routing.SUBAGENT_ROUTING_DISCLAIMER not in expected_message
    assert hook["permissionDecision"] == "allow"
    assert hook["updatedInput"] == {
        "task_name": "reviewer",
        "message": assignment,
        "fork": False,
        "model": "gpt-5.5",
    }
    assert hook["permissionDecisionReason"] == expected_message


def test_spawn_rewrite_can_hide_notice_without_changing_routed_model(monkeypatch):
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *args, **kwargs: (
            codex_routing.RoutingDecision(model="system.ai.gpt-5-6-luna"),
            None,
        ),
    )

    output = codex_routing.route_pre_tool_use(
        {
            "tool_name": "collaboration.spawn_agent",
            "tool_input": {"task_name": "reviewer", "message": "Review this change."},
        },
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-5-6-luna"],
        show_notice=False,
    )

    assert output == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": {
                "task_name": "reviewer",
                "message": "Review this change.",
                "model": "gpt-5.6-luna",
            },
        }
    }


def test_spawn_rewrite_uses_codex_model_id_for_uc_endpoint(monkeypatch, tmp_path):
    session_file = tmp_path / "env.json"
    session_file.write_text("{}")
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(session_file))
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *args, **kwargs: (
            codex_routing.RoutingDecision(
                model="system.ai.gpt-5-6-luna",
            ),
            None,
        ),
    )

    output = codex_routing.route_pre_tool_use(
        {
            "tool_name": "collaborationspawn_agent",
            "tool_input": {"task_name": "routing-smoke-test", "message": "encrypted"},
        },
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-5-6-luna"],
    )

    expected_message = (
        "\n┌───────────────────────────────────────────────────────────────────────────┐\n"
        "│ Using Unity Gateway Smart Router - Subagent                               │\n"
        "│ Subagent : routing-smoke-test [orchestrator on]                           │\n"
        "│ Selected Model : gpt-5.6-luna                                             │\n"
        "└───────────────────────────────────────────────────────────────────────────┘"
    )
    assert output["systemMessage"] == expected_message
    assert output["hookSpecificOutput"]["updatedInput"]["model"] == "gpt-5.6-luna"
    assert output["hookSpecificOutput"]["updatedInput"]["task_name"] == "routing-smoke-test"


def test_codex_model_id_maps_uc_gpt_models_to_codex_slugs():
    expected = {
        "system.ai.gpt-5-2": "gpt-5.2",
        "system.ai.gpt-5-4": "gpt-5.4",
        "system.ai.gpt-5-4-mini": "gpt-5.4-mini",
        "system.ai.gpt-5-5": "gpt-5.5",
        "system.ai.gpt-5-6-luna": "gpt-5.6-luna",
        "system.ai.gpt-5-6-sol": "gpt-5.6-sol",
        "system.ai.gpt-5-6-terra": "gpt-5.6-terra",
        "system.ai.gpt-6-1-sol": "gpt-6.1-sol",
    }
    assert {model: codex_routing.codex_model_id(model) for model in expected} == expected
    assert codex_routing.codex_model_id("system.ai.gpt-5-6-experimental") == "gpt-5.6-experimental"
    assert codex_routing.codex_model_id("system.ai.glm-5-2") == "system.ai.glm-5-2"


@pytest.mark.parametrize("model", ["system.ai.gpt-6-1-terra", "system.ai.gpt-5-6-luna"])
def test_codex_model_id_passes_model_location_ids_through(model):
    """A model location's list shows the UC ids, so its GPT ids are not Codex's bundled slugs."""
    assert codex_routing.codex_model_id(model, bundled_catalog=False) == model
    assert codex_routing.codex_model_id(model, bundled_catalog=True) != model


def test_catalog_is_bundled_only_without_a_model_location_or_provider():
    assert codex_routing.catalog_is_bundled(provider=None, model_location=None)
    assert not codex_routing.catalog_is_bundled(provider=None, model_location="system.ai")
    assert not codex_routing.catalog_is_bundled(provider="main.models.svc", model_location=None)


@pytest.mark.parametrize(
    ("bundled_catalog", "expected"),
    [(True, "gpt-6.1-terra"), (False, "system.ai.gpt-6-1-terra")],
    ids=["bundled", "model-location"],
)
def test_spawn_uses_the_id_the_codex_list_shows(monkeypatch, tmp_path, bundled_catalog, expected):
    session_file = tmp_path / "env.json"
    session_file.write_text("{}")
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(session_file))
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *args, **kwargs: (
            codex_routing.RoutingDecision(model="system.ai.gpt-6-1-terra"),
            None,
        ),
    )

    output = codex_routing.route_pre_tool_use(
        {
            "tool_name": "multi_agent_v1__spawn_agent",
            "tool_input": {"task_name": "reviewer", "message": "encrypted"},
        },
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-6-1-terra"],
        bundled_catalog=bundled_catalog,
    )

    assert output["hookSpecificOutput"]["updatedInput"]["model"] == expected


def test_hook_argv_carries_the_model_location_only_when_launched_with_one():
    from ucode.smart_routing import codex_hooks

    base = {"workspace": WS}
    with_location = codex_hooks.route_args(
        {**base, "_codex_launch_parent_schema": "system.ai"}, ["system.ai.gpt-6-1-terra"]
    )
    saved_location = codex_hooks.route_args(
        {**base, "model_locations": {"codex": "main.models"}}, ["main.models.gpt-6-1-terra"]
    )
    bundled = codex_hooks.route_args(base, ["system.ai.gpt-6-1-terra"])

    assert with_location[-4:] == [
        "--model",
        "system.ai.gpt-6-1-terra",
        "--model-location",
        "system.ai",
    ]
    assert saved_location[-2:] == ["--model-location", "main.models"]
    assert "--model-location" not in bundled


def test_spawn_glm_decision_applies_glm_model(monkeypatch):
    # GLM is no longer skipped for Codex subagents: a GLM routing decision is
    # applied like any other arm.
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *args, **kwargs: (
            codex_routing.RoutingDecision(
                model="system.ai.glm-5-2",
            ),
            None,
        ),
    )

    output = codex_routing.route_pre_tool_use(
        {
            "tool_name": "collaborationspawn_agent",
            "tool_input": {"task_name": "glm-task", "message": "encrypted"},
        },
        workspace=WS,
        token="token",
        available_models=[
            "system.ai.gpt-5-6-luna",
            "system.ai.gpt-5-6-sol",
            "system.ai.glm-5-2",
        ],
    )

    assert output["hookSpecificOutput"]["updatedInput"]["model"] == "system.ai.glm-5-2"
    assert "Selected Model : system.ai.glm-5-2" in output["systemMessage"]


def test_non_spawn_tool_has_no_opinion():
    assert (
        codex_routing.route_pre_tool_use(
            {"tool_name": "Bash", "tool_input": {"command": "true"}},
            workspace=WS,
            token="token",
            available_models=["databricks-gpt-5"],
        )
        is None
    )


def test_spawn_routes_on_plaintext_message_when_present(tmp_path, monkeypatch):
    # When the spawn's `message` is a plaintext string at PreToolUse (before
    # Codex encrypts it at send-time), routing uses it as the task — giving the
    # router real signal instead of the generic fallback.
    captured = {}
    assignment = "Review the parser's café/日本語 error handling.\n" + "x" * 10000
    decisions = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(codex_routing, "DECISIONS_PATH", decisions)

    def fake_decision(*args, **kwargs):
        captured["task"] = args[2] if len(args) > 2 else kwargs.get("task")
        return (
            codex_routing.RoutingDecision(
                model="databricks-gpt-5-5", explanation={"summary": "unused display metadata"}
            ),
            None,
        )

    monkeypatch.setattr(codex_routing, "request_routing_decision", fake_decision)
    output = codex_routing.route_pre_tool_use(
        {
            "session_id": "s1",
            "tool_name": "collaborationspawn_agent",
            "tool_input": {
                "task_name": "task_3",
                "message": assignment,
            },
        },
        workspace=WS,
        token="token",
        available_models=["databricks-gpt-5-5"],
        audit_decision=True,
    )
    assert captured["task"] == assignment
    assert output["hookSpecificOutput"]["updatedInput"]["message"] == assignment
    record = json.loads(decisions.read_text())
    assert record["task_sha256"] == hashlib.sha256(assignment.encode("utf-8")).hexdigest()
    assert record["task_length"] == len(assignment)
    assert "explanation" not in record
    assert "task_name" not in record
    assert assignment not in decisions.read_text()
    assert record["session_id"] == "s1"
    assert record["requested_model"] == "gpt-5.5"


@pytest.mark.parametrize(
    "message",
    [
        None,
        "",
        "   ",
        {"encrypted": "opaque-ciphertext"},
        "gAAAAABqqU8EOCRSZac8zPpmJqgyznI8gFYExjTbUKzfT9vq7EAz722mbQxTY2ctkVwoX69",
    ],
)
def test_spawn_without_plaintext_is_not_routed(tmp_path, monkeypatch, message):
    def unexpected_decision(*args, **kwargs):
        pytest.fail("Router must not receive a label or encrypted assignment")

    monkeypatch.setattr(codex_routing, "request_routing_decision", unexpected_decision)
    decisions = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(codex_routing, "DECISIONS_PATH", decisions)
    payload = {
        "tool_name": "collaborationspawn_agent",
        "tool_input": {
            "task_name": "reviewer",
            "agent_name": "reviewer",
            "message": message,
        },
    }
    before = json.dumps(payload)
    assert (
        codex_routing.route_pre_tool_use(
            payload,
            workspace=WS,
            token="token",
            available_models=["requested-model"],
            audit_decision=True,
        )
        is None
    )
    assert json.dumps(payload) == before
    assert not decisions.exists()


def test_spawn_with_named_model_keeps_the_callers_choice(tmp_path, monkeypatch):
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")

    def unexpected_decision(*args, **kwargs):
        pytest.fail("Router must not be consulted for a named model")

    monkeypatch.setattr(codex_routing, "request_routing_decision", unexpected_decision)
    decisions = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(codex_routing, "DECISIONS_PATH", decisions)
    payload = {
        "tool_name": "collaborationspawn_agent",
        "tool_input": {
            "task_name": "reviewer",
            "message": "Review this change.",
            "model": "gpt-5.5",
        },
    }
    before = json.dumps(payload)
    assert (
        codex_routing.route_pre_tool_use(
            payload,
            workspace=WS,
            token="token",
            available_models=["databricks-gpt-5-5"],
            audit_decision=True,
        )
        is None
    )
    assert json.dumps(payload) == before
    assert not decisions.exists()


def test_canary_and_audit_are_written(tmp_path, monkeypatch):
    canary = tmp_path / "canary.json"
    audit = tmp_path / "audit.jsonl"
    monkeypatch.setattr(codex_routing, "CANARY_PATH", canary)
    monkeypatch.setattr(codex_routing, "AUDIT_PATH", audit)

    codex_routing.record_session_start({"session_id": "s1", "model": "gpt-5.5"})
    codex_routing.record_subagent_start(
        {"session_id": "s1", "agent_id": "a1", "agent_type": "reviewer", "model": "gpt-5"}
    )

    assert json.loads(canary.read_text())["session_id"] == "s1"
    assert json.loads(audit.read_text().strip())["agent_id"] == "a1"


def test_decision_is_reconciled_with_actual_subagent_model(tmp_path, monkeypatch):
    decisions = tmp_path / "decisions.jsonl"
    audit = tmp_path / "audit.jsonl"
    monkeypatch.setattr(codex_routing, "DECISIONS_PATH", decisions)
    monkeypatch.setattr(codex_routing, "AUDIT_PATH", audit)
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *args, **kwargs: (
            codex_routing.RoutingDecision(
                model="system.ai.gpt-5-6-luna",
            ),
            None,
        ),
    )

    codex_routing.route_pre_tool_use(
        {
            "session_id": "s1",
            "tool_use_id": "call-1",
            "tool_name": "collaborationspawn_agent",
            "tool_input": {"task_name": "glm-task", "message": "encrypted"},
        },
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-5-6-luna", "system.ai.gpt-5-6-sol"],
        audit_decision=True,
    )
    codex_routing.record_subagent_start(
        {"session_id": "a1", "agent_id": "a1", "model": "gpt-5.6-luna"}
    )
    record = codex_routing.record_subagent_result(
        {
            "session_id": "s1",
            "tool_use_id": "call-1",
            "tool_name": "collaborationspawn_agent",
            "hook_event_name": "PostToolUse",
            "tool_response": json.dumps({"agent_id": "a1"}),
        }
    )

    assert record["router_model"] == "system.ai.gpt-5-6-luna"
    assert record["requested_model"] == "gpt-5.6-luna"
    assert record["matches_router_decision"] is True


@pytest.mark.parametrize(
    "rationale",
    ["", "Cross-cutting refactor needs the strongest model.", "x" * 10000],
    ids=["empty", "short", "long"],
)
def test_decision_record_persists_rationale(tmp_path, monkeypatch, rationale):
    decisions = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(codex_routing, "DECISIONS_PATH", decisions)
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "sessions")
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *args, **kwargs: (
            codex_routing.RoutingDecision(
                model="system.ai.gpt-5-6-sol",
                rationale=rationale,
                raw_rationale="raw " + rationale,
            ),
            None,
        ),
    )

    codex_routing.route_pre_tool_use(
        {
            "session_id": "s1",
            "tool_name": "collaborationspawn_agent",
            "tool_input": {"task_name": "refactor", "message": "encrypted"},
        },
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-5-6-sol", "system.ai.gpt-5-6-luna"],
        audit_decision=True,
    )

    # The rationale is persisted so an empty value distinguishes "gateway
    # returned none" from a display-placement bug.
    record = json.loads(decisions.read_text().strip())
    assert record["rationale"] == rationale[:1000]
    assert record["raw_rationale"] == ("raw " + rationale)[:1000]
    # Like Claude's session log, the per-session record keeps the full rationale.
    (logged,) = session_log.read_decisions("codex", "s1")
    assert logged["rationale"] == rationale
    assert logged["raw_rationale"] == "raw " + rationale


def test_failed_subagent_routing_reports_reason_without_hook_response(monkeypatch, caplog):
    caplog.set_level("DEBUG", logger="ucode.smart_routing.routing")
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *args, **kwargs: (None, "router returned HTTP 400: unsupported model"),
    )
    output = codex_routing.route_pre_tool_use(
        {"tool_name": "spawn_agent", "tool_input": {"message": "Review the parser"}},
        workspace=WS,
        token="private-bearer",
        available_models=["system.ai.gpt-5-6-sol"],
    )
    assert output is None
    assert any(
        record.levelname == "WARNING" and "HTTP 400" in record.message for record in caplog.records
    )
    assert "router returned HTTP 400: unsupported model" in caplog.text
    assert "private-bearer" not in caplog.text
    assert "Review the parser" not in caplog.text


def test_late_refusal_still_denies_the_spawn(monkeypatch):
    declined = threading.Event()

    def late_decline(*_args, **_kwargs):
        # The classifier's pick settled in time, and the gate's check it earned runs past
        # the spawn's deadline: the refusal is enforced once the check lands.
        time.sleep(0.3)
        declined.set()
        return "declined"

    decision = codex_routing.RoutingDecision(model="system.ai.gpt-5-6-sol")
    monkeypatch.setattr(
        codex_routing, "request_routing_decision", lambda *_a, **_k: (decision, None)
    )
    monkeypatch.setattr(codex_routing.orchestrator, "selective_decline", late_decline)
    output = codex_routing.route_pre_tool_use(
        {"tool_name": "spawn_agent", "tool_input": {"message": "Review the parser"}},
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-5-6-sol"],
        deadline=time.monotonic() + 0.1,
    )
    assert output == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "declined",
        }
    }
    # The worker finishes inside the test, so no thread outlives the monkeypatch.
    assert declined.wait(5)


def test_stalled_late_refusal_fails_open(monkeypatch):
    release = threading.Event()

    def stalled_decline(*_args, **_kwargs):
        # The gate's check hangs past the grace, as on stuck file or lock I/O.
        release.wait(5)
        return "declined"

    decision = codex_routing.RoutingDecision(model="system.ai.gpt-5-6-sol")
    monkeypatch.setattr(
        codex_routing, "request_routing_decision", lambda *_a, **_k: (decision, None)
    )
    monkeypatch.setattr(codex_routing.orchestrator, "selective_decline", stalled_decline)
    monkeypatch.setattr(codex_routing, "LATE_DECLINE_GRACE_S", 0.2)
    started = time.monotonic()
    output = codex_routing.route_pre_tool_use(
        {"tool_name": "spawn_agent", "tool_input": {"message": "Review the parser"}},
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-5-6-sol"],
        deadline=time.monotonic() + 0.1,
    )
    release.set()
    assert time.monotonic() - started < 2
    assert (output or {}).get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


@pytest.mark.parametrize(
    ("bundled_catalog", "requested"), [(True, "gpt-5.6-sol"), (False, "system.ai.gpt-5-6-sol")]
)
def test_late_refusal_is_logged_as_declined(monkeypatch, tmp_path, bundled_catalog, requested):
    def late_decline(*_args, **_kwargs):
        time.sleep(0.3)
        return "declined"

    decisions = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(codex_routing, "DECISIONS_PATH", decisions)
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "sessions")
    decision = codex_routing.RoutingDecision(model="system.ai.gpt-5-6-sol", rationale="root cost")
    monkeypatch.setattr(
        codex_routing, "request_routing_decision", lambda *_a, **_k: (decision, None)
    )
    monkeypatch.setattr(codex_routing.orchestrator, "selective_decline", late_decline)
    output = codex_routing.route_pre_tool_use(
        {
            "session_id": "late-session",
            "tool_name": "spawn_agent",
            "tool_input": {"message": "Review the parser"},
        },
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-5-6-sol"],
        audit_decision=True,
        deadline=time.monotonic() + 0.1,
        bundled_catalog=bundled_catalog,
    )
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
    # A declined spawn never starts, so nothing is left pending for a later spawn.
    assert not decisions.exists()
    (record,) = session_log.read_decisions("codex", "late-session")
    assert record["rationale"] == "(declined) root cost"
    assert record["requested_model"] == requested


def test_late_refusal_log_survives_a_briefly_held_lock(monkeypatch, tmp_path):
    """A briefly held session log must not drop the late "(declined)" record."""
    if sys.platform == "win32":
        pytest.skip("the holder takes a POSIX flock")
    import fcntl

    decisions = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(codex_routing, "DECISIONS_PATH", decisions)
    log_dir = tmp_path / "sessions"
    monkeypatch.setattr(session_log, "LOG_DIR", log_dir)
    decision = codex_routing.RoutingDecision(model="system.ai.gpt-5-6-sol", rationale="root cost")
    monkeypatch.setattr(
        codex_routing, "request_routing_decision", lambda *_a, **_k: (decision, None)
    )

    def late_decline(*_args, **_kwargs):
        # The gate's check lands past the spawn's deadline, so only the late
        # path records the denial (the boundary itself recorded nothing).
        time.sleep(0.3)
        return "declined"

    monkeypatch.setattr(codex_routing.orchestrator, "selective_decline", late_decline)

    log_path = log_dir / "codex-late-session.jsonl"
    holder_armed = threading.Event()
    holder_holding = threading.Event()
    real_acquire = session_log.acquire_exclusive_file_lock

    def hold_then_acquire(lock_file, *, timeout=None):
        # Another writer holds the session log briefly on the first attempt, under
        # the lock cap the grace leaves: a zero-timeout try fails, a capped one waits.
        if not holder_armed.is_set():
            holder_armed.set()

            def hold():
                with open(log_path, "ab") as holder:
                    fcntl.flock(holder, fcntl.LOCK_EX)
                    holder_holding.set()
                    time.sleep(0.05)
                    fcntl.flock(holder, fcntl.LOCK_UN)

            threading.Thread(target=hold, daemon=True).start()
            # The real attempt must land while the holder still holds the lock.
            assert holder_holding.wait(5)

        return real_acquire(lock_file, timeout=timeout)

    monkeypatch.setattr(session_log, "acquire_exclusive_file_lock", hold_then_acquire)
    output = codex_routing.route_pre_tool_use(
        {
            "session_id": "late-session",
            "tool_name": "spawn_agent",
            "tool_input": {"message": "Review the parser"},
        },
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-5-6-sol"],
        audit_decision=True,
        deadline=time.monotonic() + 0.1,
    )
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
    (record,) = session_log.read_decisions("codex", "late-session")
    assert record["rationale"] == "(declined) root cost"


def test_late_pick_keeps_the_spawn(monkeypatch):
    decided = threading.Event()

    def slow_classifier(*_args, **_kwargs):
        # The classifier itself answers after the spawn's deadline: its pick is no answer,
        # so the refusal it earns is not enforced either.
        time.sleep(0.2)
        decided.set()
        return decision, None

    decision = codex_routing.RoutingDecision(model="system.ai.gpt-5-6-sol")
    monkeypatch.setattr(codex_routing, "request_routing_decision", slow_classifier)
    monkeypatch.setattr(
        codex_routing.orchestrator, "selective_decline", lambda *_a, **_k: "declined"
    )
    output = codex_routing.route_pre_tool_use(
        {"tool_name": "spawn_agent", "tool_input": {"message": "Review the parser"}},
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-5-6-sol"],
        deadline=time.monotonic() + 0.05,
    )
    assert output is None
    # The worker finishes inside the test, so no thread outlives the monkeypatch.
    assert decided.wait(5)


def test_audited_decision_is_appended_to_session_log(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "sessions")
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *args, **kwargs: (
            codex_routing.RoutingDecision(model="system.ai.gpt-5-6-sol"),
            None,
        ),
    )

    codex_routing.route_pre_tool_use(
        {
            "session_id": "root-session",
            "tool_name": "collaborationspawn_agent",
            "tool_input": {"task_name": "refactor", "message": "encrypted"},
        },
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-5-6-sol"],
        audit_decision=True,
    )

    (record,) = session_log.read_decisions("codex", "root-session")
    assert record["harness"] == "codex"
    assert record["selected_model"] == "system.ai.gpt-5-6-sol"
    assert isinstance(record["routing_ms"], int)


def test_real_hook_preserves_named_reviewer_denial_without_recording_spawn(tmp_path, monkeypatch):
    controls = tmp_path / "controls.json"
    controls.write_text("{}")
    codex_interposer.codex_savings.config_path(controls).write_text("{}")
    (tmp_path / "savings-spawns").mkdir()
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setattr(cli, "_router_hook_token", lambda *_args: "existing-token")
    denial = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "review natively",
        }
    }
    monkeypatch.setattr(
        "ucode.smart_routing.codex_routing.route_pre_tool_use", lambda *_a, **_kw: denial
    )
    result = CliRunner().invoke(
        cli.app,
        ["codex-router-hook", "route-subagent", "--host", "https://example.com"],
        input=json.dumps(
            {
                "tool_name": "spawn_agent",
                "session_id": "root",
                "tool_use_id": "review-1",
                "tool_input": {"task_name": "reviewer", "message": "Review this change"},
            }
        ),
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == denial
    assert not list((tmp_path / "savings-spawns").glob("*.json"))


@pytest.mark.parametrize("existing_decision", [False, True])
def test_declined_reviewer_is_logged_without_pending_decision(
    tmp_path, monkeypatch, existing_decision
):
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(controls))
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    monkeypatch.setenv("UCODE_ORCHESTRATOR_ROOT_MODEL", "system.ai.gpt-6-2-sol")
    cache = tmp_path / "prices.json"
    monkeypatch.setenv("UCODE_ORCHESTRATOR_PRICE_CACHE", str(cache))
    pricing.write_price_cache(
        cache,
        {
            "system.ai.gpt-6-2-sol": pricing.ModelPrice(
                input=Decimal("1"), output=Decimal("1"), cache_read=Decimal("1")
            )
        },
    )
    # The Codex turn-routing producer belongs to the later hook integration.
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda _payload, _agent: True)
    decisions = tmp_path / "decisions.jsonl"
    previous = '{"session_id":"existing","decision_id":"prior"}\n'
    if existing_decision:
        decisions.write_text(previous)
    monkeypatch.setattr(codex_routing, "DECISIONS_PATH", decisions)
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "sessions")
    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *_args, **_kwargs: (
            codex_routing.RoutingDecision(model="system.ai.gpt-6-2-sol", rationale="root cost"),
            None,
        ),
    )
    payload = {
        "session_id": "review-session",
        "tool_name": "spawn_agent",
        "tool_input": {"agent_type": "reviewer", "message": "Review this change"},
    }

    output = codex_routing.route_pre_tool_use(
        payload,
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-6-2-sol"],
        audit_decision=True,
    )

    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert output["hookSpecificOutput"]["permissionDecisionReason"] == (
        orchestrator.SELECTIVE_DECLINE_REASON
    )
    if existing_decision:
        assert decisions.read_text() == previous
    else:
        assert not decisions.exists()
    (record,) = session_log.read_decisions("codex", "review-session")
    assert record["selected_model"] == "system.ai.gpt-6-2-sol"
    assert record["rationale"] == "(declined) root cost"


def test_failed_routing_writes_no_session_log(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "sessions")
    monkeypatch.setattr(
        codex_routing, "request_routing_decision", lambda *args, **kwargs: (None, "HTTP 500")
    )

    output = codex_routing.route_pre_tool_use(
        {"session_id": "s1", "tool_name": "spawn_agent", "tool_input": {"message": "x"}},
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-5-6-sol"],
        audit_decision=True,
    )

    assert output is None
    assert session_log.read_decisions("codex", "s1") == []


def test_codex_session_log_record_matches_claude_record_shape(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "sessions")
    decision = codex_routing.RoutingDecision(
        model="system.ai.gpt-5-6-sol",
        rationale="r" * 5000,
        route_options=(("system.ai.gpt-5-6-sol", "codex"), ("system.ai.gpt-5-6-luna", "codex")),
    )
    monkeypatch.setattr(
        codex_routing, "request_routing_decision", lambda *args, **kwargs: (decision, None)
    )
    assignment = "y" * 400 + "\nsecond line"
    payload = {
        "session_id": "s1",
        "tool_name": "collaborationspawn_agent",
        "tool_input": {"message": assignment, "agent_type": "explorer"},
    }

    codex_routing.route_pre_tool_use(
        payload,
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-5-6-sol"],
        audit_decision=True,
    )
    session_log.append_decision("claude", payload, assignment, decision, "requested", routing_ms=1)

    (codex,) = session_log.read_decisions("codex", "s1")
    (claude,) = session_log.read_decisions("claude", "s1")
    assert codex.keys() == claude.keys()
    assert codex["prompt"]["preview"] == "y" * 160 + "…"
    assert codex["prompt"] == claude["prompt"]
    assert codex["prompt"]["length"] == len(assignment)
    assert len(codex["prompt"]["sha256"]) == 64
    assert codex["rationale"] == claude["rationale"] == "r" * 5000
    assert codex["candidates"] == claude["candidates"]
    assert codex["harness"] == "codex"


@pytest.mark.parametrize(
    "tool_input",
    [
        {"fork_context": True, "message": "Act as the sole implementation owner (worker)."},
        {"agent_type": "worker", "message": "implement"},
        {"agent_type": "reviewer", "message": "review"},
        {"agent_type": "default", "message": "implement"},
    ],
    ids=["no-role", "worker", "reviewer", "default"],
)
def test_owner_spawn_on_a_delegating_turn_reuses_the_prompt_pick(monkeypatch, tmp_path, tool_input):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(
        codex_routing, "request_routing_decision", lambda *_a, **_k: pytest.fail("re-routed")
    )
    payload = {
        "session_id": "s1",
        "tool_name": "multi_agent_v1__spawn_agent",
        "tool_input": tool_input,
    }
    orchestrator._session_file(payload, "pick").write_text(
        json.dumps({"model": "system.ai.gpt-5-6-luna"})
    )

    output = codex_routing.route_pre_tool_use(
        payload,
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-5-6-luna", "system.ai.gpt-5-5"],
    )

    model = output["hookSpecificOutput"]["updatedInput"]["model"]
    assert model == codex_routing.codex_model_id("system.ai.gpt-5-6-luna")


def _throttled(code=503):
    return urllib.error.HTTPError(
        WS,
        code,
        "unavailable",
        {},
        __import__("io").BytesIO(b'{"error_code":"TASK_PROFILING_UNAVAILABLE"}'),
    )


def _router(monkeypatch, answers):
    calls, sleeps = [], []

    def fake_urlopen(request, timeout):
        calls.append(timeout)
        answer = answers[min(len(calls), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return _Response(answer)

    monkeypatch.setattr(codex_routing.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(codex_routing.routing.time, "sleep", sleeps.append)
    return calls, sleeps


_PICK = {"route_selection": [{"route_option": {"model": "system.ai.gpt-5-6-sol"}}]}


@pytest.mark.parametrize("code", [429, 503])
def test_a_throttled_router_is_retried_and_routes_the_task(monkeypatch, code):
    calls, sleeps = _router(monkeypatch, [_throttled(code), _PICK])

    decision, error = codex_routing.request_routing_decision(
        WS, "token", "task", ["system.ai.gpt-5-6-sol"]
    )

    assert error is None and decision.model == "system.ai.gpt-5-6-sol"
    assert len(calls) == 2 and len(sleeps) == 1


def test_a_router_that_stays_throttled_fails_open_after_the_retries(monkeypatch, metrics_recorder):
    calls, sleeps = _router(monkeypatch, [_throttled()])

    decision, error = codex_routing.request_routing_decision(
        WS, "token", "task", ["system.ai.gpt-5-6-sol"]
    )

    assert decision is None and error.startswith("router returned HTTP 503")
    assert len(calls) == codex_routing.routing.ROUTE_MAX_RETRIES + 1
    assert len(sleeps) == codex_routing.routing.ROUTE_MAX_RETRIES
    attempts = metric_observations(metrics_recorder, metrics.HTTP_REQUEST_DURATION_MS)
    assert [labels["attempt"] for _, labels in attempts] == [1, 2, 3]
    assert all(
        labels["api_operation"] == "routes_select"
        and labels["http_method"] == "POST"
        and labels["http_status_code"] == 503
        for _, labels in attempts
    )
    retries = metric_observations(metrics_recorder, metrics.HTTP_RETRY_COUNT)
    assert len(retries) == 2
    assert all(
        value == 1
        and labels["api_operation"] == "routes_select"
        and labels["http_method"] == "POST"
        for value, labels in retries
    )


@pytest.mark.parametrize("code", [400, 499, 500, 502, 504])
def test_non_throttle_router_errors_are_not_retried(monkeypatch, code):
    calls, sleeps = _router(monkeypatch, [_throttled(code), _PICK])

    decision, _ = codex_routing.request_routing_decision(
        WS, "token", "task", ["system.ai.gpt-5-6-sol"]
    )

    assert decision is None and len(calls) == 1 and sleeps == []


def test_retries_stay_inside_the_callers_timeout(monkeypatch):
    calls, sleeps = _router(monkeypatch, [_throttled(), _PICK])

    decision, error = codex_routing.routing.select_route(
        WS,
        "token",
        "task",
        [("system.ai.gpt-5-6-sol", "codex")],
        router_name="r",
        timeout=codex_routing.routing.ROUTE_RETRY_MIN_ATTEMPT_S,
    )

    assert decision is None and error.startswith("router returned HTTP 503")
    assert len(calls) == 1 and sleeps == []
    assert calls[0] <= codex_routing.routing.ROUTE_RETRY_MIN_ATTEMPT_S


def test_retry_timeout_excludes_the_first_attempt_and_backoff(monkeypatch):
    now = 100.0
    calls = []

    def fake_urlopen(request, timeout):
        nonlocal now
        calls.append(timeout)
        if len(calls) == 1:
            now += 3.0
            error = _throttled()
            error.headers["Retry-After"] = "2"
            raise error
        return _Response(_PICK)

    def sleep(delay):
        nonlocal now
        now += delay

    monkeypatch.setattr(codex_routing.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(codex_routing.routing.time, "perf_counter", lambda: now)
    monkeypatch.setattr(codex_routing.routing.time, "sleep", sleep)
    monkeypatch.setattr("ucode.databricks.random.uniform", lambda lower, upper: 0.0)

    decision, error = codex_routing.request_routing_decision(
        WS, "token", "task", ["system.ai.gpt-5-6-sol"], timeout=10.0
    )

    assert error is None and decision.model == "system.ai.gpt-5-6-sol"
    assert calls == [10.0, 5.0]


def _clocked_router(monkeypatch, answers):
    """``_router`` on a fake clock: each sleep advances it, and jitter is zero."""
    calls, sleeps = _router(monkeypatch, answers)
    now = [100.0]

    def sleep(delay):
        sleeps.append(delay)
        now[0] += delay

    monkeypatch.setattr(codex_routing.routing.time, "perf_counter", lambda: now[0])
    monkeypatch.setattr(codex_routing.routing.time, "sleep", sleep)
    monkeypatch.setattr("ucode.databricks.random.uniform", lambda lower, upper: 0.0)
    return calls, sleeps


def _rate_limited(retry_after):
    error = _throttled(429)
    error.headers["Retry-After"] = retry_after
    return error


def _select(timeout):
    return codex_routing.routing.select_route(
        WS, "token", "task", [("system.ai.gpt-5-6-sol", "codex")], router_name="r", timeout=timeout
    )


@pytest.mark.parametrize(
    ("retry_after", "slept"),
    [
        ("30", 30.0),
        ("2", 2.0),
        # Clamped to the router cooldown ceiling.
        ("600", 60.0),
    ],
)
def test_route_retry_honors_retry_after_up_to_the_ceiling(monkeypatch, retry_after, slept):
    calls, sleeps = _clocked_router(monkeypatch, [_rate_limited(retry_after), _PICK])

    decision, error = _select(timeout=120.0)

    assert error is None and decision.model == "system.ai.gpt-5-6-sol"
    assert sleeps == [slept] and len(calls) == 2


def test_route_retry_after_past_the_budget_fails_open_without_retrying(monkeypatch):
    calls, sleeps = _clocked_router(monkeypatch, [_rate_limited("30"), _PICK])

    decision, error = _select(timeout=10.0)

    # A retry inside the router's cooldown would only spend the hook's budget on another 429.
    assert decision is None and error.startswith("router returned HTTP 429")
    assert len(calls) == 1 and sleeps == []


def test_route_retry_without_retry_after_keeps_the_backoff(monkeypatch):
    calls, sleeps = _clocked_router(monkeypatch, [_throttled(503), _PICK])

    decision, error = _select(timeout=120.0)

    assert error is None and decision.model == "system.ai.gpt-5-6-sol"
    assert sleeps == [1.0] and len(calls) == 2


@pytest.mark.parametrize("write_fails", [False, True])
def test_spawn_receipt_includes_explanation_and_decision_id(tmp_path, monkeypatch, write_fails):
    decisions = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(codex_routing, "DECISIONS_PATH", decisions)
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "sessions")
    if write_fails:
        # A failed record write keeps the summary but never claims a pointer.
        monkeypatch.setattr(
            session_log, "_append", lambda *_a: (_ for _ in ()).throw(OSError("disk full"))
        )
    explanation = {
        "selected_model": "gpt-5-6-sol",
        "summary": "Chosen by a refinement rule.",
        "task_understanding": [],
        "models": [
            {
                "id": "gpt-5-6-sol",
                "name": "Sol",
                "selected": True,
                "considered": True,
                "reason": "Best fit.",
            }
        ],
    }
    monkeypatch.setattr(
        codex_routing.urllib.request,
        "urlopen",
        lambda *_a, **_kw: _Response(
            {
                "route_selection": [
                    {
                        "route_option": {"model": "system.ai.gpt-5-6-sol"},
                        "params": {"routing_explanation": explanation},
                    }
                ],
            }
        ),
    )
    output = codex_routing.route_pre_tool_use(
        {
            "session_id": "s1",
            "tool_use_id": "t1",
            "tool_name": "spawn_agent",
            "tool_input": {"message": "Review the parser"},
        },
        workspace=WS,
        token="token",
        available_models=["system.ai.gpt-5-6-sol"],
        audit_decision=True,
        show_notice=False,
    )
    record = json.loads(decisions.read_text())
    assert "explanation" not in record
    context = output["hookSpecificOutput"]["additionalContext"]
    # The receipt is the only JSON object in the context; comparing the parsed
    # object keeps the file path exact on Windows, where json.dumps escapes
    # the backslashes a substring match would miss.
    receipt = json.loads(context[context.index("{") : context.rindex("}") + 1])
    if write_fails:
        assert receipt == {
            "launched_model": "gpt-5.6-sol",
            "explanation_summary": explanation["summary"],
        }
    else:
        (logged,) = session_log.read_decisions("codex", "s1")
        assert logged["explanation"] == explanation
        assert receipt == {
            "launched_model": "gpt-5.6-sol",
            "explanation_summary": explanation["summary"],
            "decision_id": logged["decision_id"],
        }
    assert "Best fit." not in context
    assert "systemMessage" not in output


@pytest.mark.parametrize(
    ("tool_name", "other_input"),
    [("multi_agent_v1__wait_agent", {"targets": ["child"]}), ("wait_agent", {})],
)
def test_wait_hook_clamps_one_hour_without_routing(tmp_path, monkeypatch, tool_name, other_input):
    controls = tmp_path / "controls.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setattr(cli, "_router_hook_token", lambda *_: pytest.fail("wait requested a token"))
    result = CliRunner().invoke(
        cli.app,
        ["codex-router-hook", "wait-agent"],
        input=json.dumps(
            {"tool_name": tool_name, "tool_input": {**other_input, "timeout_ms": 3600000}}
        ),
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"] == {
        **other_input,
        "timeout_ms": cli.CODEX_MAX_WAIT_MS,
    }


@pytest.mark.parametrize("controls_text", [None, "{not json"], ids=["missing", "corrupt"])
def test_wait_hook_clamps_when_controls_are_unreadable(tmp_path, monkeypatch, controls_text):
    controls = tmp_path / "controls.json"
    if controls_text is not None:
        controls.write_text(controls_text)
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    result = CliRunner().invoke(
        cli.app,
        ["codex-router-hook", "wait-agent"],
        input=json.dumps({"tool_name": "wait_agent", "tool_input": {"timeout_ms": 3600000}}),
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"] == {
        "timeout_ms": cli.CODEX_MAX_WAIT_MS
    }


def test_wait_hook_matcher_covers_wait_agent():
    import re

    from ucode.smart_routing.codex_hooks import merge_pre_tool_use_hooks

    groups = merge_pre_tool_use_hooks([], {}, available_models=[])
    assert any(re.search(group["matcher"], "wait_agent") for group in groups)
    assert any(re.search(group["matcher"], "multi_agent_v1__wait_agent") for group in groups)
    # Foreign tools whose names merely end in wait_agent must not be clamped.
    assert not any(re.search(group["matcher"], "custom_wait_agent") for group in groups)
    assert not any(re.search(group["matcher"], "mcp__jobs__wait_agent") for group in groups)


@pytest.mark.parametrize("timeout_ms", [cli.CODEX_MAX_WAIT_MS, 1, None])
def test_wait_hook_preserves_short_and_default_waits(tmp_path, monkeypatch, timeout_ms):
    controls = tmp_path / "controls.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    result = CliRunner().invoke(
        cli.app,
        ["codex-router-hook", "wait-agent"],
        input=json.dumps({"tool_name": "wait_agent", "tool_input": {"timeout_ms": timeout_ms}}),
    )
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
