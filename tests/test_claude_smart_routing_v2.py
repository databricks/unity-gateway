"""Tests for Claude's experimental first-prompt PTY routing path."""

from __future__ import annotations

import io
import json
import os
import re
import signal
import socket
import sys
import threading
import time
from contextlib import nullcontext
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import ANY, Mock, patch

import pytest
from typer.testing import CliRunner

from tests.conftest import (
    _MEASURED_PRICES,
    _write_launch_price_cache,
    assert_poll_hold_hook,
    metric_observations,
)
from ucode import (
    claude_answer_delivery,
    custom_oauth,
    databricks,
    gateway_proxy,
    launcher,
    metrics,
    workspace,
)
from ucode import state as state_mod
from ucode.agents import LaunchOptions, claude
from ucode.agents.desktop import cowork
from ucode.constants import (
    AGENT_CLAUDE,
    CLAUDE_SUMMARIES_FLAG,
    CLAUDE_SUMMARIES_ORIGINAL,
    ISAAC_LAUNCH_MODE_ENV_VAR,
    ISAAC_OMNI_LAUNCH_MODE,
    SMART_ROUTING_ENV_KEYS,
)
from ucode.databricks import AnthropicModelCatalog
from ucode.smart_routing import (
    claude_hooks,
    claude_launch_directory,
    config,
    orchestrator,
    pricing,
    routing,
    savings,
    session_env,
    session_log,
    v2,
)

if sys.platform != "win32":
    from ucode.smart_routing import claude_pty

requires_pty = pytest.mark.skipif(
    sys.platform == "win32", reason="Claude PTY routing is POSIX-only"
)


@pytest.fixture(autouse=True)
def _isolate_session_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "sessions")


_EXPLANATION = {
    "selected_model": "model-b",
    "summary": "Chosen for lower expected cost.",
    "task_understanding": [],
    "models": [
        {
            "id": "model-b",
            "name": "Selected model",
            "selected": True,
            "considered": True,
            "reason": "Best expected fit.",
        },
        {
            "id": "alternative",
            "name": "Alternative",
            "selected": False,
            "considered": False,
            "reason": "Excluded by the routing policy.",
        },
    ],
}


@pytest.mark.parametrize(
    ("explanation", "retained"),
    [
        (_EXPLANATION, True),
        (json.dumps(_EXPLANATION), True),
        (
            {**_EXPLANATION, "session_id": "s1", "tool_use_id": "t1"},
            True,
        ),
        (
            {
                **_EXPLANATION,
                "evidence": {"session_id": "s1", "tool_use_id": "t1"},
            },
            True,
        ),
        (
            {
                **_EXPLANATION,
                "session_id": "s1",
                "tool_use_id": "t1",
                "evidence": {"session_id": "s1", "tool_use_id": "t1"},
            },
            True,
        ),
        (None, False),
        ({"summary": "private-invalid-metadata"}, False),
    ],
    ids=[
        "object",
        "json-string",
        "matching-direct-identities",
        "matching-nested-identities",
        "matching-direct-and-nested-identities",
        "absent",
        "invalid",
    ],
)
def test_explanation_roundtrip_does_not_change_subagent_selection(
    tmp_path, monkeypatch, caplog, explanation, retained
):
    caplog.set_level("DEBUG", logger="ucode.smart_routing.routing")
    selected = "system.ai.model-b"
    calls = []
    original = {"prompt": "inspect parser", "subagent_type": "general-purpose", "model": "inherit"}
    payload = {
        "session_id": "s1",
        "tool_use_id": "t1",
        "tool_name": "Agent",
        "tool_input": original.copy(),
    }

    def reply(request, timeout):
        calls.append(json.loads(request.data))
        return io.BytesIO(
            json.dumps(
                {
                    "route_selection": [
                        {
                            "route_option": {"model": selected},
                            "params": {"routing_explanation": explanation},
                        }
                    ],
                    "rationale": "Selected by router.",
                }
            ).encode()
        )

    monkeypatch.setattr(routing.urllib.request, "urlopen", reply)
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    result = v2.route_claude_subagent(
        payload,
        workspace="https://example.com",
        token="token",
        available_models=[selected, "system.ai.alternative"],
        audit_decision=True,
    )
    assert result["model"] == selected
    assert result["rationale"] == "Selected by router."
    assert payload["tool_input"] == original
    assert len(calls) == 1
    assert calls[0]["task"] == {"prompt": "inspect parser"}
    record = json.loads((tmp_path / "decisions.jsonl").read_text())
    session_records = session_log.read_decisions("claude", "s1")
    assert len(session_records) == 1
    session_record = session_records[0]
    assert record["session_id"] == "s1" and record["tool_use_id"] == "t1"
    assert record["rationale"] == "Selected by router."
    if retained:
        expected = json.loads(explanation) if isinstance(explanation, str) else explanation
        assert record["explanation"] == session_record["explanation"] == expected
        assert result["explanation_summary"] == expected["summary"]
        assert result["decision_id"] == session_record["decision_id"]
        assert session_record["prompt"]["preview"] == "inspect parser"
    else:
        assert "explanation" not in record
        assert "explanation" not in session_record
        # The discarded explanation drops the summary, never the pointer.
        assert "explanation_summary" not in result
        assert result["decision_id"] == session_record["decision_id"]
    assert ("Discarded routing explanation" in caplog.text) == (
        explanation is not None and not retained
    )
    assert "private-invalid-metadata" not in caplog.text


@pytest.mark.parametrize(
    "explanation",
    [
        *[
            pytest.param(
                {
                    **_EXPLANATION,
                    **(
                        {"selected_model": model_id}
                        if field == "selected_model"
                        else {
                            "models": [
                                {**_EXPLANATION["models"][0], "id": model_id},
                                _EXPLANATION["models"][1],
                            ]
                        }
                    ),
                },
                id=f"model-{case}-{field}",
            )
            for field in ["selected_model", "candidate_id"]
            for case, model_id in [("ansi", "\x1b[35mmodel-b\x1b[0m"), ("control", "model-b\x00")]
        ],
        *[
            pytest.param(
                {
                    **_EXPLANATION,
                    "models": [
                        {**_EXPLANATION["models"][0], field: value},
                        _EXPLANATION["models"][1],
                    ],
                },
                id=case,
            )
            for case, field, value in [
                ("boolean-quality", "quality_estimate", True),
                ("boolean-score", "routing_score", False),
                ("negative-cost", "estimated_cost_usd", -0.1),
                ("breakdown-array", "components", []),
                ("breakdown-boolean", "components", {"quality": True}),
                ("breakdown-nonfinite", "difference_from_winner", {"cost": float("nan")}),
                ("breakdown-invalid-key", "components", {"cost\n": 1}),
                ("breakdown-too-many", "components", {f"field{i}": i for i in range(9)}),
            ]
        ],
        pytest.param(
            {**_EXPLANATION, "models": _EXPLANATION["models"][:1]},
            id="missing-model",
        ),
        pytest.param(
            {
                **_EXPLANATION,
                "models": [
                    _EXPLANATION["models"][0],
                    {**_EXPLANATION["models"][1], "id": "unoffered"},
                ],
            },
            id="unoffered-model",
        ),
        pytest.param(
            {
                **_EXPLANATION,
                "models": [
                    _EXPLANATION["models"][0],
                    {**_EXPLANATION["models"][1], "id": "model-b", "considered": True},
                    _EXPLANATION["models"][1],
                ],
            },
            id="duplicate-model",
        ),
        pytest.param(
            {
                **_EXPLANATION,
                "models": [
                    *_EXPLANATION["models"],
                    {
                        "id": "unoffered",
                        "name": "Unoffered model",
                        "selected": False,
                        "considered": True,
                        "reason": "Outside the offered menu.",
                    },
                ],
            },
            id="extra-model",
        ),
        pytest.param("invalid", id="invalid-json"),
        pytest.param("[]", id="array"),
        pytest.param(
            json.dumps(
                {
                    **_EXPLANATION,
                    "models": [
                        {**_EXPLANATION["models"][0], "estimated_cost_usd": float("nan")},
                        _EXPLANATION["models"][1],
                    ],
                }
            ),
            id="nonfinite-json",
        ),
        pytest.param(
            json.dumps({**_EXPLANATION, "evidence": {"audit": "x" * 65536}}),
            id="oversized-json",
        ),
        pytest.param("[" * 2000 + "0" + "]" * 2000, id="deeply-nested"),
        pytest.param(
            {**_EXPLANATION, "evidence": {"audit": "x" * 65536}},
            id="oversized-object",
        ),
        pytest.param(
            {key: value for key, value in _EXPLANATION.items() if key != "task_understanding"},
            id="missing-task-understanding",
        ),
        pytest.param(
            {**_EXPLANATION, "task_understanding": [""]},
            id="empty-task-understanding-item",
        ),
        pytest.param(
            {
                **_EXPLANATION,
                "models": [
                    {**_EXPLANATION["models"][0], "name": ""},
                    _EXPLANATION["models"][1],
                ],
            },
            id="empty-model-name",
        ),
        pytest.param(
            {**_EXPLANATION, "selected_model": "alternative"},
            id="invalid-selected-model",
        ),
        pytest.param(
            {**_EXPLANATION, "session_id": "s\x1b[31m1"},
            id="identity-ansi",
        ),
        pytest.param(
            {**_EXPLANATION, "tool_use_id": "t\x00"},
            id="identity-control",
        ),
        pytest.param(
            {**_EXPLANATION, "session_id": "s" * 257},
            id="identity-too-long",
        ),
        pytest.param(
            {**_EXPLANATION, "tool_use_id": 1},
            id="identity-nonstring",
        ),
        pytest.param(
            {**_EXPLANATION, "evidence": {"session_id": []}},
            id="evidence-identity-nonstring",
        ),
        pytest.param(
            {
                **_EXPLANATION,
                "models": [
                    _EXPLANATION["models"][0],
                    {**_EXPLANATION["models"][1], "selected": True, "considered": True},
                ],
            },
            id="double-selected",
        ),
        pytest.param(
            {
                **_EXPLANATION,
                "models": [
                    {**_EXPLANATION["models"][0], "considered": False},
                    _EXPLANATION["models"][1],
                ],
            },
            id="selected-not-considered",
        ),
        pytest.param(
            {
                **_EXPLANATION,
                "models": [
                    {**_EXPLANATION["models"][0], "selected": 1},
                    _EXPLANATION["models"][1],
                ],
            },
            id="nonbool-selected",
        ),
        pytest.param(
            {
                **_EXPLANATION,
                "models": [
                    _EXPLANATION["models"][0],
                    {**_EXPLANATION["models"][1], "considered": 1},
                ],
            },
            id="nonbool-considered",
        ),
    ],
)
def test_parse_routing_explanation_rejects_invalid_metadata(explanation):
    assert (
        routing._parse_routing_explanation(
            explanation,
            "system.ai.model-b",
            (("system.ai.model-b", "claude"), ("system.ai.alternative", "claude")),
        )
        is None
    )


@pytest.mark.parametrize(
    "identity_fields",
    [
        pytest.param({"session_id": "stale-session", "tool_use_id": "t1"}, id="stale-session"),
        pytest.param({"session_id": "s1", "tool_use_id": "stale-call"}, id="stale-tool-use"),
        pytest.param(
            {
                "session_id": "s1",
                "tool_use_id": "t1",
                "evidence": {"session_id": "other-session"},
            },
            id="nested-session-conflict",
        ),
        pytest.param(
            {
                "session_id": "s1",
                "tool_use_id": "t1",
                "evidence": {"tool_use_id": "other-call"},
            },
            id="nested-tool-use-conflict",
        ),
    ],
)
def test_explanation_roundtrip_rejects_stale_identity_before_audit(
    tmp_path, monkeypatch, caplog, identity_fields
):
    caplog.set_level("DEBUG", logger="ucode.smart_routing.routing")
    selected = "system.ai.model-b"
    explanation = {**_EXPLANATION, **identity_fields}
    payload = {
        "session_id": "s1",
        "tool_use_id": "t1",
        "tool_name": "Agent",
        "tool_input": {"prompt": "inspect parser", "subagent_type": "general-purpose"},
    }

    def reply(request, timeout):
        return io.BytesIO(
            json.dumps(
                {
                    "route_selection": [
                        {
                            "route_option": {"model": selected},
                            "params": {"routing_explanation": explanation},
                        }
                    ],
                    "rationale": "Selected by router.",
                }
            ).encode()
        )

    monkeypatch.setattr(routing.urllib.request, "urlopen", reply)
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    result = v2.route_claude_subagent(
        payload,
        workspace="https://example.com",
        token="token",
        available_models=[selected, "system.ai.alternative"],
        audit_decision=True,
    )

    assert result["model"] == selected
    assert result["rationale"] == "Selected by router."
    # The stale identity discards the explanation, not the pointer to the record
    # of the pick that was still made and logged.
    assert "explanation_summary" not in result
    assert "decision_id" in result and "decision_file" not in result
    record = json.loads((tmp_path / "decisions.jsonl").read_text())
    assert record["session_id"] == "s1" and record["tool_use_id"] == "t1"
    assert record["router_model"] == selected
    assert record["rationale"] == "Selected by router."
    assert "explanation" not in record
    assert "session or tool-call identity does not match request" in caplog.text


def test_explanation_sanitizes_allowlisted_fields_without_mutating_input():
    selected = {
        **_EXPLANATION["models"][0],
        "name": " \x1b[34mSelected\x1b[0m model ",
        "reason": " Best\x01 fit ",
        "quality_estimate": 0.91,
        "estimated_cost_usd": 0.24,
        "routing_score": -0.1,
        "components": {"quality": 0.91},
        "difference_from_winner": {"quality": -0.09},
        "internal_trace": {"discard": "this"},
    }
    alternative = {
        **_EXPLANATION["models"][1],
        "internal_trace": "discard this too",
    }
    explanation = {
        **_EXPLANATION,
        "summary": "\x1b[31mSummary\x1b[0m\x01more\n" + "x" * 2050,
        "task_understanding": ["\x1b[32mStep\x1b[0m\x00 two"],
        "recipe": {"malformed": "unused optional metadata"},
        "formula": "formula\x7f text",
        "session_id": "s1",
        "tool_use_id": "t1",
        "evidence": {
            "session_id": "s1",
            "tool_use_id": "t1",
            "internal_trace": "discard this",
        },
        "internal_trace": "discard this",
        "models": [selected, alternative],
    }
    original = json.loads(json.dumps(explanation))

    normalized = routing._parse_routing_explanation(
        explanation,
        "system.ai.model-b",
        (("system.ai.model-b", "claude"), ("system.ai.alternative", "claude")),
    )

    assert normalized is not None
    summary_prefix = "Summary more "
    assert normalized["summary"] == summary_prefix + "x" * (2000 - len(summary_prefix))
    assert normalized["task_understanding"] == ["Step two"]
    assert "recipe" not in normalized
    assert normalized["formula"] == "formula text"
    assert normalized["models"] == [
        {
            "id": "model-b",
            "name": "Selected model",
            "selected": True,
            "considered": True,
            "reason": "Best fit",
            "quality_estimate": 0.91,
            "estimated_cost_usd": 0.24,
            "routing_score": -0.1,
            "components": {"quality": 0.91},
            "difference_from_winner": {"quality": -0.09},
        },
        {
            "id": "alternative",
            "name": "Alternative",
            "selected": False,
            "considered": False,
            "reason": "Excluded by the routing policy.",
        },
    ]
    assert normalized["session_id"] == "s1"
    assert normalized["tool_use_id"] == "t1"
    assert normalized["evidence"] == {
        "session_id": "s1",
        "tool_use_id": "t1",
    }
    assert set(normalized) == {
        "selected_model",
        "summary",
        "task_understanding",
        "models",
        "formula",
        "session_id",
        "tool_use_id",
        "evidence",
    }
    assert explanation == original

    null_identity = {
        **_EXPLANATION,
        "session_id": None,
        "tool_use_id": None,
        "evidence": {"session_id": None, "tool_use_id": None},
    }
    normalized_null_identity = routing._parse_routing_explanation(
        null_identity,
        "system.ai.model-b",
        (("system.ai.model-b", "claude"), ("system.ai.alternative", "claude")),
    )
    assert normalized_null_identity is not None
    assert normalized_null_identity["session_id"] is None
    assert normalized_null_identity["tool_use_id"] is None
    assert normalized_null_identity["evidence"] == {"session_id": None, "tool_use_id": None}


def test_explanation_prefers_exact_catalog_name_over_dropped_context_hint():
    offered = (("custom.catalog.model[1m]", "claude"), ("custom.catalog.model", "claude"))

    def explanation(selected):
        return {
            **_EXPLANATION,
            "selected_model": selected,
            "models": [
                {**_EXPLANATION["models"][0], "id": "custom.catalog.model[1m]"},
                {**_EXPLANATION["models"][1], "id": "custom.catalog.model"},
            ],
        }

    selected = explanation("custom.catalog.model[1m]")
    selected["models"][0]["selected"], selected["models"][1]["selected"] = True, False
    assert routing._parse_routing_explanation(selected, "custom.catalog.model[1m]", offered)
    other = explanation("custom.catalog.model")
    other["models"][0]["selected"], other["models"][1]["selected"] = False, True
    other["models"][1]["considered"] = True
    assert routing._parse_routing_explanation(other, "custom.catalog.model[1m]", offered) is None


@pytest.mark.parametrize(
    ("selected", "execution_model", "explanation_id"),
    [
        (
            "anthropic-aigw-c442a48-system.ai.model-b",
            "anthropic-aigw-c442a48-system.ai.model-b",
            "model-b",
        ),
        (
            "anthropic-aigw-01234567-system.ai.model-b",
            "anthropic-aigw-01234567-system.ai.model-b",
            "model-b",
        ),
        ("gpt-5.4.1", "gpt-5.4.1[1m]", "gpt-5.4.1"),
        (
            "anthropic-aigw-c442a48-gpt-5.4.1",
            "anthropic-aigw-c442a48-gpt-5.4.1",
            "gpt-5.4.1",
        ),
        ("system.ai.gpt-5.4.1", "system.ai.gpt-5.4.1[1m]", "gpt-5.4.1"),
        (
            "anthropic-aigw-01234567-system.ai.gpt-5.4.1",
            "anthropic-aigw-01234567-system.ai.gpt-5.4.1[1m]",
            "gpt-5.4.1",
        ),
        (
            "anthropic-aigw-c442a48-system.ai.gpt-5.4.1",
            "anthropic-aigw-c442a48-system.ai.gpt-5.4.1",
            "gpt-5.4.1",
        ),
        ("databricks-gpt-5.4.1", "databricks-gpt-5.4.1[1m]", "databricks-gpt-5.4.1"),
        ("anthropic-aigw-01234567-gpt-5.4.1", "anthropic-aigw-01234567-gpt-5.4.1[1m]", "gpt-5.4.1"),
        ("gpt-5.4.1[1m]", "gpt-5.4.1[1m]", "gpt-5.4.1[1m]"),
        ("custom.catalog.gpt-5.4.1", "custom.catalog.gpt-5.4.1", "custom.catalog.gpt-5.4.1"),
        (
            "custom.catalog.gpt-5.4.1[1m]",
            "custom.catalog.gpt-5.4.1[1m]",
            "custom.catalog.gpt-5.4.1[1m]",
        ),
        (
            "custom.catalog.gpt-5.4.1[1m]",
            "custom.catalog.gpt-5.4.1[1m]",
            "custom.catalog.gpt-5.4.1",
        ),
    ],
)
def test_gateway_wrappers_and_context_hint_preserve_valid_explanation(
    tmp_path, monkeypatch, selected, execution_model, explanation_id
):
    explanation = {
        **_EXPLANATION,
        "selected_model": explanation_id,
        "models": [
            {**model, "id": explanation_id if model["selected"] else model["id"]}
            for model in _EXPLANATION["models"]
        ],
    }

    def reply(request, timeout):
        return io.BytesIO(
            json.dumps(
                {
                    "route_selection": [
                        {
                            "route_option": {"model": selected},
                            "params": {"routing_explanation": explanation},
                        }
                    ],
                    "rationale": "Selected by router.",
                }
            ).encode()
        )

    monkeypatch.setattr(routing.urllib.request, "urlopen", reply)
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    result = v2.route_claude_subagent(
        {
            "session_id": "wrapped-session",
            "tool_use_id": "wrapped-call",
            "tool_name": "Agent",
            "tool_input": {"prompt": "inspect the repository"},
        },
        workspace="https://example.com",
        token="token",
        available_models=[selected, "system.ai.alternative"],
        audit_decision=True,
    )

    assert result["model"] == execution_model
    assert result["rationale"] == "Selected by router."
    records = session_log.read_decisions("claude", "wrapped-session")
    assert len(records) == 1
    assert records[0]["explanation"] == explanation
    assert result["explanation_summary"] == explanation["summary"]
    assert result["decision_id"] == records[0]["decision_id"]


@pytest.mark.parametrize(
    ("selected", "offered", "exact"),
    [
        ("main.default.claude-sonnet-4.5[1m]", ["main.default.claude-sonnet-4.5"], True),
        (
            "anthropic-aigw-01234567-c.s.model[1m]",
            ["anthropic-aigw-c442a48-c.s.model"],
            True,
        ),
        ("c.s.model[1m]", ["c.s.other"], False),
        ("system.ai.gpt-5.4.1[1m]", ["system.ai.gpt-5.4.1"], False),
        ("c.s.model", ["c.s.model[1m]"], False),
    ],
)
def test_literal_1m_selection_beside_its_bare_twin_requires_an_exact_launch(
    tmp_path, monkeypatch, selected, offered, exact
):
    def reply(request, timeout):
        return io.BytesIO(
            json.dumps(
                {"route_selection": [{"route_option": {"model": selected}}], "rationale": "r"}
            ).encode()
        )

    monkeypatch.setattr(routing.urllib.request, "urlopen", reply)
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    result = v2.route_claude_subagent(
        {
            "session_id": "s",
            "tool_use_id": "t",
            "tool_name": "Agent",
            "tool_input": {"prompt": "p"},
        },
        workspace="https://example.com",
        token="token",
        available_models=[selected, *offered],
    )

    assert result["model"] == selected
    assert result.get("requires_exact_launch", False) is exact


@pytest.mark.parametrize("wrapped", [False, True])
def test_custom_twenty_model_menu_keeps_preselector_filtered_rows(tmp_path, monkeypatch, wrapped):
    model_ids = [f"custom.catalog.model-{index:02d}" for index in range(20)]
    model_ids[1] = model_ids[0] + "[1m]"
    model_ids[2] = "custom.catalog.namespace.model-02"
    model_ids[3] = model_ids[2] + "[1m]"
    offered_models = [
        ("anthropic-aigw-01234567-" if wrapped else "") + model for model in model_ids
    ]
    selected_model = offered_models[0]
    explanation = {
        "selected_model": model_ids[0],
        "summary": "Selected from the offered custom catalog.",
        "task_understanding": [],
        "models": [
            {
                "id": model_id,
                "name": f"Custom model {index:02d}",
                "selected": model_id == model_ids[0],
                "considered": index < 18,
                "reason": (
                    "Not available for comparison."
                    if index >= 18
                    else "Selected for the task."
                    if model_id == model_ids[0]
                    else "Evaluated by the router."
                ),
            }
            for index, model_id in enumerate(model_ids)
        ],
    }
    calls = []
    payload = {
        "session_id": "s20",
        "tool_use_id": "t20",
        "tool_name": "Agent",
        "tool_input": {"prompt": "inspect the repository", "subagent_type": "general-purpose"},
    }

    def reply(request, timeout):
        calls.append(json.loads(request.data))
        return io.BytesIO(
            json.dumps(
                {
                    "route_selection": [
                        {
                            "route_option": {"model": selected_model},
                            "params": {"routing_explanation": explanation},
                        }
                    ],
                    "rationale": "Selected from the custom catalog.",
                }
            ).encode()
        )

    monkeypatch.setattr(routing.urllib.request, "urlopen", reply)
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")

    result = v2.route_claude_subagent(
        payload,
        workspace="https://example.com",
        token="token",
        available_models=offered_models,
        audit_decision=True,
    )

    assert result["model"] == selected_model
    assert result["rationale"] == "Selected from the custom catalog."
    assert result["explanation_summary"] == explanation["summary"]
    assert len(calls) == 1
    assert calls[0]["route_options"] == [
        {"model": model_id, "harness": "claude"} for model_id in offered_models
    ]
    record = json.loads((tmp_path / "decisions.jsonl").read_text())
    rows = record["explanation"]["models"]
    assert len(rows) == 20
    assert [row["id"] for row in rows] == model_ids
    assert all(row["considered"] for row in rows[:18])
    assert all(not row["considered"] for row in rows[-2:])
    assert [row["reason"] for row in rows[-2:]] == ["Not available for comparison."] * 2

    assert record["explanation"] == explanation


@pytest.mark.parametrize("catalog_size", [128, 129, 256])
def test_claude_route_options_keep_latest_families_within_api_limit(catalog_size):
    preferred = [
        "global.anthropic.claude-opus-5-5",
        "us.anthropic.claude-sonnet-5-5",
        "us.anthropic.claude-haiku-5-5",
    ]
    models = [
        "anthropic.claude-opus-5-5",
        "anthropic.claude-sonnet-5-5",
        "anthropic.claude-haiku-5-5",
        *(f"anthropic.claude-sonnet-4-{index}" for index in range(catalog_size - 6)),
    ]
    models += preferred

    options = v2.claude_route_options(models)
    offered = [model for model, _harness in options]

    assert len(options) == 128
    assert set(preferred) <= set(offered) <= set(models)
    assert all(harness == "claude" for _model, harness in options)
    if catalog_size == routing.MAX_ROUTE_OPTIONS:
        assert offered == models


def _plugin_agent_models(plugin_dir: Path) -> set[str]:
    models = set()
    for agent_path in (plugin_dir / "agents").glob("*.md"):
        model_line = next(
            line for line in agent_path.read_text().splitlines() if line.startswith("model: ")
        )
        model = model_line.removeprefix("model: ")
        models.add(json.loads(model) if model.startswith('"') else model)
    return models


class TestManagedModelPicker:
    def test_reads_model_ids_from_managed_picker(self, tmp_path, monkeypatch):
        path = tmp_path / "managed-settings.json"
        path.write_text(
            json.dumps(
                {
                    "modelPicker": {
                        "options": [
                            {"model": "system.ai.claude-opus-4-8", "label": "Opus"},
                            {"model": "system.ai.claude-sonnet-5", "label": "Sonnet"},
                        ]
                    }
                }
            )
        )
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: path)

        catalog = v2.model_picker_catalog()

        assert catalog is not None
        assert catalog.model_ids == ["system.ai.claude-opus-4-8", "system.ai.claude-sonnet-5"]
        assert catalog.model_id_to_display_name == {
            "system.ai.claude-opus-4-8": "Opus",
            "system.ai.claude-sonnet-5": "Sonnet",
        }

    def test_ignores_empty_or_missing_picker(self, tmp_path, monkeypatch):
        path = tmp_path / "managed-settings.json"
        path.write_text(json.dumps({"env": {}}))
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: path)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "ucode-settings.json")

        assert v2.model_picker_catalog() is None

    def test_falls_back_to_ucode_settings_picker(self, tmp_path, monkeypatch):
        managed = tmp_path / "managed-settings.json"
        managed.write_text(json.dumps({"env": {}}))
        ucode_settings = tmp_path / "ucode-settings.json"
        ucode_settings.write_text(
            json.dumps({"modelPicker": {"options": [{"model": "system.ai.claude-opus-5"}]}})
        )
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", ucode_settings)

        catalog = v2.model_picker_catalog()

        assert catalog is not None
        assert catalog.model_ids == ["system.ai.claude-opus-5"]

    def test_falls_back_to_user_settings_picker(self, tmp_path, monkeypatch):
        user_settings = tmp_path / "settings.json"
        user_settings.write_text(
            json.dumps({"modelPicker": {"options": [{"model": "system.ai.claude-sonnet-5"}]}})
        )
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: tmp_path / "missing-managed")
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "missing-ucode")
        monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", user_settings)

        catalog = v2.model_picker_catalog()

        assert catalog is not None
        assert catalog.model_ids == ["system.ai.claude-sonnet-5"]

    def test_user_picker_follows_claude_config_dir(self, tmp_path, monkeypatch):
        config = tmp_path / "alternate"
        config.mkdir()
        (config / "settings.json").write_text(
            json.dumps({"modelPicker": {"options": [{"model": "custom-user-model"}]}})
        )
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "missing-ug")
        monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", tmp_path / "missing-user")
        catalog = v2.model_picker_catalog()
        assert catalog is not None and catalog.model_ids == ["custom-user-model"]


@requires_pty
class TestDirectModelCommand:
    @pytest.mark.parametrize(
        "name",
        ["system.ai.claude-opus-4-8[1m]", "databricks-claude-sonnet-5", "opus"],
    )
    def test_accepts_model_names(self, name):
        assert claude_pty.valid_model_name(name)

    @pytest.mark.parametrize("name", ["", "a b", "a\nb", "x" * 201, None])
    def test_rejects_unsafe_model_names(self, name):
        assert not claude_pty.valid_model_name(name)


class TestFirstPromptHook:
    @pytest.fixture
    def routed_claude_session(self, monkeypatch):
        """A prompt-routing Claude session: session env, V2 flags, and a live token."""
        controls: dict[str, str] = {}
        session_env.start_session(controls)
        for key, value in controls.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv(
            v2.SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
            config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V1,
        )
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
        from ucode.smart_routing import prompt_route as prompt_route_module

        monkeypatch.setattr(prompt_route_module, "router_hook_token", lambda *a, **_k: "token")
        # A priced root, so a routed pick can win the price gate instead of the
        # missing-price pre-check stopping the route.
        from ucode.constants import SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR

        monkeypatch.setenv(
            SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, "databricks-claude-opus-5-5"
        )
        _write_launch_price_cache(monkeypatch)

    def test_held_claude_session_routes_nothing(self, tmp_path, monkeypatch, routed_claude_session):
        """A held session's module hook routes nothing and emits main's standing output.

        The launch's first-prompt hold owns prompt-time routing for the whole session
        in this slice: the first prompt, the replay, and every later prompt all get
        main's standing output and zero router calls from the module hook.
        """
        routed: list[str] = []

        def route(_workspace, _token, prompt, _models, _provider=None, **_kwargs):
            routed.append(prompt)
            return routing.RoutingDecision(model="databricks-claude-haiku-5-5"), None

        monkeypatch.setattr(v2, "request_claude_routing_decision", route)
        socket = tmp_path / "first.sock"
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket))
        launch = {"host": "https://w", "models": ["databricks-claude-haiku-5-5"]}
        for turn_id, prompt in (
            ("turn1", "fix the parser"),
            ("turn2", "fix the parser"),  # the hold's replay
            ("turn3", "fix the tests"),
        ):
            payload = {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "s1",
                "turn_id": turn_id,
                "prompt": prompt,
            }
            held = orchestrator.hook_output(payload, agent="claude", launch=launch)
            # Exactly main's standing output: the same call with no launch at all,
            # real and carrying the standing marker.
            assert held is not None
            assert held == orchestrator.hook_output(payload, agent="claude")
            assert orchestrator.CONTEXT_ID_PREFIX in held["hookSpecificOutput"]["additionalContext"]
        assert routed == []
        # No routing state is left behind: the standing flow is all that ran.
        assert not list(session_env.session_env_path().parent.glob("orchestrator-prompt-routed-*"))

    def test_hold_less_claude_session_routes_each_prompt(self, monkeypatch, routed_claude_session):
        """A Claude session without the hold keeps this slice's per-prompt routing."""
        routed: list[str] = []

        def route(_workspace, _token, prompt, _models, _provider=None, **_kwargs):
            routed.append(prompt)
            return routing.RoutingDecision(model="databricks-claude-haiku-5-5"), None

        monkeypatch.setattr(v2, "request_claude_routing_decision", route)
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "turn_id": "turn1",
            "prompt": "fix the parser",
            "permission_mode": "auto",
        }
        output = orchestrator.hook_output(
            payload, agent="claude", launch={"host": "https://w", "models": ["x"]}
        )
        assert routed == ["fix the parser"]
        # The priced pick wins the gate: the turn got the delegate instruction.
        assert (
            orchestrator.PROMPT_DELEGATE_CONTEXT["claude"]
            in output["hookSpecificOutput"]["additionalContext"]
        )

    @requires_pty
    def test_renders_boxed_router_notice(self):
        model = "system.ai.claude-sonnet-4-6[1m]"
        reason = "Routed to Sonnet because the task is narrowly scoped."
        result = claude_pty.first_prompt_hook_output(
            {"action": "block", "model": model, "rationale": reason}
        )

        assert result == {
            "decision": "block",
            "reason": v2.format_routing_notice(model, reason),
        }

    @requires_pty
    def test_omits_reason_when_router_returns_none(self):
        result = claude_pty.first_prompt_hook_output(
            {"action": "block", "model": "system.ai.claude-sonnet-5"}
        )

        assert "Reason" not in result["reason"]

    @requires_pty
    def test_displays_catalog_name_while_retaining_routable_model(self):
        result = claude_pty.first_prompt_hook_output(
            {
                "action": "block",
                "model": "anthropic-aigw-77df06ea-system.ai.glm-5-3-flash",
                "display_model": "GLM 5.3 Flash",
            }
        )

        assert "Selected Model : GLM 5.3 Flash" in result["reason"]
        assert "anthropic-aigw-77df06ea" not in result["reason"]

    @requires_pty
    def test_blocks_once_then_allows_replay(self, tmp_path):
        socket_path = tmp_path / "first.sock"
        blocked: list[tuple[str, str]] = []
        stop = threading.Event()
        ready = threading.Event()
        claude_pty.serve_first_prompt_socket(
            socket_path,
            lambda _prompt, _session_id=None, _deadline=None: claude_pty.FirstPromptRoute(
                model="sonnet", display_model="sonnet", rationale="Selected for a narrow task."
            ),
            lambda prompt, model: blocked.append((prompt, model)),
            stop,
            # Wait on [READY], logged after listen(); the socket file exists from bind().
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        try:
            assert ready.wait(5)
            first = claude_pty.request_first_prompt_route(
                socket_path, {"session_id": "s1", "prompt": "fix the parser"}
            )
            replay = claude_pty.request_first_prompt_route(
                socket_path, {"session_id": "s1", "prompt": "fix the parser"}
            )
            assert first == {
                "action": "block",
                "model": "sonnet",
                "display_model": "sonnet",
                "rationale": "Selected for a narrow task.",
            }
            assert replay == {"action": "allow"}
            assert blocked == [("fix the parser", "sonnet")]
        finally:
            stop.set()

    @requires_pty
    def test_orchestrator_context_survives_the_first_prompt_hold(self, tmp_path, monkeypatch):
        monkeypatch.setenv(
            "SMART_ROUTER_CONFIG_VERSION", config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_CLAUDE_ONLY
        )
        controls: dict[str, str] = {}
        session_env.start_session(controls)
        for key, value in controls.items():
            monkeypatch.setenv(key, value)
        socket_path = tmp_path / "first.sock"
        stop = threading.Event()
        ready = threading.Event()
        claude_pty.serve_first_prompt_socket(
            socket_path,
            lambda _prompt, _session_id=None, _deadline=None: claude_pty.FirstPromptRoute(
                model="sonnet", display_model="sonnet", rationale="Selected for a narrow task."
            ),
            lambda _prompt, _model: None,
            stop,
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "prompt": "fix the parser",
        }
        try:
            assert ready.wait(5)
            held = claude_pty.request_first_prompt_route(socket_path, payload)
            held_context = orchestrator.hook_output(payload, agent=AGENT_CLAUDE)
            replay = claude_pty.request_first_prompt_route(socket_path, payload)
            replay_context = orchestrator.hook_output(payload, agent=AGENT_CLAUDE)
        finally:
            stop.set()

        assert claude_pty.first_prompt_hook_output(held)["decision"] == "block"
        assert claude_pty.first_prompt_hook_output(replay) is None
        # Claude discards a blocked prompt's context, so a once per session injection would be lost.
        assert replay_context == held_context
        context = replay_context["hookSpecificOutput"]["additionalContext"]
        assert "Smart Router Orchestrator is on for this session" in context
        assert orchestrator.CLAUDE_AGENT_DESCRIPTION in context

    def test_first_prompt_hook_is_per_launch(self):
        settings = {
            "hooks": {
                "PreToolUse": [{"hooks": [{"command": "user-policy"}]}],
                "UserPromptSubmit": [
                    {"hooks": [{"command": "ucode claude-router-hook route-first-prompt"}]}
                ],
            }
        }
        claude_hooks.sync_first_prompt_hook(settings, "/bin/ug")
        claude_hooks.sync_first_prompt_hook(settings, "/bin/ug")
        command = settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
        assert command == "/bin/ug claude-router-hook route-first-prompt"
        assert len(settings["hooks"]["UserPromptSubmit"]) == 1
        assert "user-policy" in str(settings["hooks"]["PreToolUse"])


class TestSmartRoutingEnvVars:
    def test_either_flag_enables_smart_routing(self, monkeypatch):
        monkeypatch.delenv(v2.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, raising=False)
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.delenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, raising=False)
        assert not v2.smart_routing_enabled(None, default=False, agent=AGENT_CLAUDE)
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
        assert v2.smart_routing_enabled(None, default=False, agent=AGENT_CLAUDE)
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        assert v2.smart_routing_enabled(None, default=False, agent=AGENT_CLAUDE)

    def test_subagent_only_flag_suppresses_first_prompt_routing(self, monkeypatch):
        monkeypatch.delenv(v2.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, raising=False)
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
        assert not v2.first_prompt_routing_enabled(agent=AGENT_CLAUDE)
        # Subagent-only wins when both are set: an ambient full flag cannot
        # override an explicit subagent-only session.
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        assert not v2.first_prompt_routing_enabled(agent=AGENT_CLAUDE)
        monkeypatch.delenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR)
        assert v2.first_prompt_routing_enabled(agent=AGENT_CLAUDE)


class TestV2Launch:
    @pytest.fixture(autouse=True)
    def _isolate_gateway_cache_io(self, monkeypatch):
        # Native cache I/O is covered by TestGatewayModelsCache; these tests own routing.
        refresh = claude._refresh_gateway_models_cache
        monkeypatch.setattr(claude, "_refresh_gateway_models_cache", Mock(return_value=None))
        return refresh

    @pytest.mark.parametrize(
        ("mode", "catalog_source"),
        [
            ("subagent", "provider"),
            ("first_prompt", "provider"),
            ("print", "provider"),
            ("subagent", "static"),
        ],
    )
    def test_relayed_routing_preserves_proxy_auth_and_catalog(
        self, tmp_path, monkeypatch, mode, catalog_source
    ):
        if mode == "first_prompt" and sys.platform == "win32":
            pytest.skip("First-prompt PTY routing is POSIX-only")
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "private-oauth-token")
        workspace = "https://example.com"
        provider = "team.models.subscription" if catalog_source == "provider" else None
        models = (
            ["claude-sonnet-4-6", "claude-haiku-4-5"]
            if provider
            else ["team.models.relay", "system.ai.claude-haiku-4-5"]
        )
        settings = {
            "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:12345"},
            "apiKeyHelper": "stale-helper",
        }
        if not provider:
            settings["modelPicker"] = {"options": [{"model": model} for model in models]}
            settings["availableModels"] = models
            settings["enforceAvailableModels"] = True
        claude.CLAUDE_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        claude.CLAUDE_SETTINGS_PATH.write_text(json.dumps(settings))
        claude.CLAUDE_USER_SETTINGS_PATH.write_text(json.dumps({}))
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)
        monkeypatch.setattr(claude, "header_mod_active", lambda **_kw: True)
        monkeypatch.setattr(claude, "_resolve_launch_binary", lambda binary: binary)
        monkeypatch.setattr(claude, "_ensure_subscription_login", Mock())
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_a, **_kw: "db-token")
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_a, **_kw: "db-token")
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_a, **_kw: ["ug"])
        monkeypatch.setattr("ucode.databricks.ug_binary", lambda: "ug")
        monkeypatch.setattr(claude, "claude_code_config_path", lambda: tmp_path / "claude.json")
        (tmp_path / "claude.json").write_text(
            json.dumps({"mcpServers": {"user-server": {"command": "user-mcp"}}})
        )
        monkeypatch.setenv(
            v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR
            if mode == "subagent"
            else v2.ENABLE_SMART_ROUTING_ENV_VAR,
            "1",
        )
        server = Mock(server_address=("127.0.0.1", 12345))
        cache, client = Mock(), Mock()
        monkeypatch.setattr(
            gateway_proxy, "start_relay_proxy", Mock(return_value=(server, cache, client))
        )
        catalog = Mock(
            return_value=AnthropicModelCatalog(model_ids=models, model_id_to_display_name={})
        )
        monkeypatch.setattr(v2, "list_anthropic_model_catalog", catalog)
        refreshed = Mock(
            return_value=AnthropicModelCatalog(model_ids=models, model_id_to_display_name={})
        )
        monkeypatch.setattr(claude, "_refresh_gateway_models_cache", refreshed)
        selection = Mock(return_value=(routing.RoutingDecision(models[1], "Small task"), None))
        monkeypatch.setattr(routing, "select_route", selection)
        captured = {}

        def native_launch(argv, **kwargs):
            cache.stop.assert_not_called()
            server.shutdown.assert_not_called()
            client.close.assert_not_called()
            assert "--setting-sources" not in argv
            assert "--mcp-config" not in argv
            settings_file = Path(argv[argv.index("--settings") + 1])
            assert all("private-oauth-token" not in arg for arg in argv)
            if os.name != "nt":
                assert settings_file.stat().st_mode & 0o777 == 0o600
                assert settings_file.parent.stat().st_mode & 0o777 == 0o700
            generated = json.loads(settings_file.read_text())
            assert generated["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "private-oauth-token"
            assert generated["apiKeyHelper"] == ""
            assert generated["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:12345"
            for key in claude.CLAUDE_BLANKED_ENV_KEYS:
                assert generated["env"][key] == ""
            command = generated["pluginConfigs"][v2.CLAUDE_ROUTING_PLUGIN_NAME]["options"][
                "routeCommand"
            ]
            offered = [command[i + 1] for i, arg in enumerate(command) if arg == "--model"]
            assert offered == models
            if provider:
                assert command[command.index("--provider") + 1] == provider
            else:
                assert "--provider" not in command
                assert generated["availableModels"] == models
                assert generated["enforceAvailableModels"] is True
            if mode == "first_prompt":
                assert kwargs["route_prompt"]("small task").model == claude._maybe_add_1m_suffix(
                    models[1]
                )
            elif mode == "subagent":
                result = v2.route_claude_subagent(
                    {"tool_name": "Agent", "tool_input": {"prompt": "small task"}},
                    workspace=workspace,
                    token="db-token",
                    available_models=offered,
                    provider=provider,
                )
                assert result["model"] == models[1]
            else:
                assert argv[argv.index("--model") + 1] == claude._maybe_add_1m_suffix(models[1])
            captured["launched"] = True
            return 0

        monkeypatch.setattr(
            v2.subprocess_cross_os,
            "popen",
            lambda argv, **kw: Mock(wait=lambda: native_launch(argv, **kw)),
        )
        if mode == "first_prompt":
            monkeypatch.setattr(claude_pty, "run_claude_pty", native_launch)
        state = {"workspace": workspace, "claude_relayed": True, "relayed_proxy_port": 12345}
        if provider:
            state["_claude_launch_provider"] = provider
        tool_args = ["--settings", json.dumps({"env": {"ANTHROPIC_API_KEY": "caller-key"}})]
        if mode == "print":
            tool_args += ["-p", "small task"]
        with pytest.raises(SystemExit) as exc:
            claude.launch(state, tool_args, options=LaunchOptions(launch_smart_routing=True))

        assert exc.value.code == 0
        assert captured["launched"] is True
        selection.assert_called_once()
        assert selection.call_args.args[:2] == (workspace, "db-token")
        assert [model for model, _harness in selection.call_args.args[3]] == models
        assert selection.call_args.kwargs["provider"] == provider
        catalog.assert_not_called()
        refreshed.assert_called_once_with(state, None)
        cache.stop.assert_called_once()
        server.shutdown.assert_called_once()
        server.server_close.assert_called_once()
        client.close.assert_called_once()

    def test_relayed_routing_dry_run_keeps_oauth_private(self, tmp_path, monkeypatch, capsys):
        token = "private-dry-run-oauth"
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", token)
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.setattr(v2.config_io, "_dry_run", True)
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(
            v2,
            "model_picker_catalog",
            lambda **_kw: AnthropicModelCatalog(
                model_ids=["system.ai.claude-opus-4-8"], model_id_to_display_name={}
            ),
        )
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_a, **_kw: "db-token")
        monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_a, **_kw: ["ug"])
        monkeypatch.setattr(v2, "_write_routed_claude_plugin", lambda _path: None)
        observed = {}

        def popen(argv, **_kwargs):
            assert all(token not in arg for arg in argv)
            settings_path = Path(argv[argv.index("--settings") + 1])
            observed["mode"] = settings_path.stat().st_mode & 0o777
            observed["settings"] = json.loads(settings_path.read_text())
            return Mock(wait=lambda: 0)

        monkeypatch.setattr(v2.subprocess_cross_os, "popen", popen)
        with pytest.raises(SystemExit) as exc:
            v2.launch_claude(
                {"workspace": "https://example.com"},
                [],
                binary="claude",
                user_settings_path=tmp_path / "user.json",
                launch_model=None,
                compose_settings=lambda args: ({}, list(args)),
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
                relayed=True,
            )
        assert exc.value.code == 0
        assert observed["settings"]["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == token
        if os.name != "nt":
            assert observed["mode"] == 0o600
        output = capsys.readouterr()
        assert token not in output.out and token not in output.err

    def test_routing_dry_run_keeps_private_settings_off_the_terminal(
        self, tmp_path, monkeypatch, capsys
    ):
        secret = "private-dry-run-header"
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.setattr(v2.config_io, "_dry_run", True)
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(
            v2,
            "model_picker_catalog",
            lambda **_kw: AnthropicModelCatalog(
                model_ids=["system.ai.claude-opus-4-8"], model_id_to_display_name={}
            ),
        )
        monkeypatch.setattr(v2, "launch_token", lambda *_args: "token")
        monkeypatch.setattr(v2, "_write_routed_claude_plugin", lambda _path: None)
        # It can outlive ug for a background session, so it must never hold these settings.
        monkeypatch.setattr(
            v2, "persistent_launch_directory", Mock(side_effect=AssertionError("persistent"))
        )
        observed = {}

        def popen(argv, **_kwargs):
            settings_path = Path(argv[argv.index("--settings") + 1])
            observed["path"] = settings_path
            observed["mode"] = settings_path.stat().st_mode & 0o777
            observed["settings"] = json.loads(settings_path.read_text())
            return Mock(wait=lambda: 0)

        monkeypatch.setattr(v2.subprocess_cross_os, "popen", popen)
        settings = {"env": {"ANTHROPIC_CUSTOM_HEADERS": f"X-Launch: {secret}"}}
        with pytest.raises(SystemExit) as exc:
            v2.launch_claude(
                {"workspace": "https://example.com"},
                [],
                binary="claude",
                user_settings_path=tmp_path / "user.json",
                launch_model=None,
                compose_settings=lambda args: (settings, list(args)),
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
                private_settings=True,
            )
        assert exc.value.code == 0
        assert secret in observed["settings"]["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        assert not observed["path"].parent.exists()
        if os.name != "nt":
            assert observed["mode"] == 0o600
        output = capsys.readouterr()
        assert secret not in output.out and secret not in output.err

    @pytest.mark.parametrize("scrub", ["scrubs", "fails", "interrupted"])
    @pytest.mark.parametrize("named", [True, False], ids=["kept-for-a-job", "unnamed"])
    def test_private_settings_kept_for_the_agent_view_lose_their_secrets(
        self, tmp_path, monkeypatch, scrub, named
    ):
        secret = "private-launch-header"
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(
            v2,
            "model_picker_catalog",
            lambda **_kw: AnthropicModelCatalog(
                model_ids=["system.ai.claude-opus-4-8"], model_id_to_display_name={}
            ),
        )
        monkeypatch.setattr(v2, "launch_token", lambda *_args: "token")
        monkeypatch.setattr(v2, "_write_routed_claude_plugin", lambda _path: None)
        # Stands in for a session moved into the agent view, which names the launch's files.
        monkeypatch.setattr(
            claude_launch_directory, "_possibly_named_by_background_job", lambda _dir: named
        )
        observed = {}

        def popen(argv, **_kwargs):
            settings_path = Path(argv[argv.index("--settings") + 1])
            observed["path"] = settings_path
            observed["settings"] = json.loads(settings_path.read_text())
            return Mock(wait=lambda: 0)

        def scrub_settings(settings):
            if scrub == "fails":
                raise RuntimeError("scrub failed")
            if scrub == "interrupted":
                # As an ending signal would, which unwinds as a BaseException.
                raise launcher.EndingSignal(signal.SIGTERM)
            return {**settings, "env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Base: kept"}}

        monkeypatch.setattr(v2.subprocess_cross_os, "popen", popen)
        settings = {"env": {"ANTHROPIC_CUSTOM_HEADERS": f"X-Base: kept\nX-Launch: {secret}"}}
        expected = launcher.EndingSignal if scrub == "interrupted" else SystemExit
        with pytest.raises(expected) as exc:
            v2.launch_claude(
                {"workspace": "https://example.com"},
                [],
                binary="claude",
                user_settings_path=tmp_path / "user.json",
                launch_model=None,
                compose_settings=lambda args: (settings, list(args)),
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
                private_settings=True,
                scrub_settings=scrub_settings,
            )

        if scrub != "interrupted":
            assert exc.value.code == 0
        assert secret in observed["settings"]["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        assert observed["path"].parent.exists() is named
        if not named:
            return
        assert sorted(path.name for path in observed["path"].parent.glob("*settings*")) == (
            [] if scrub != "scrubs" else ["settings.json"]
        )
        if scrub != "scrubs":
            assert not observed["path"].exists()
        else:
            kept = json.loads(observed["path"].read_text())
            assert kept["env"] == {"ANTHROPIC_CUSTOM_HEADERS": "X-Base: kept"}
            if os.name != "nt":
                assert observed["path"].stat().st_mode & 0o777 == 0o600

    @pytest.mark.skipif(os.name == "nt", reason="POSIX ending signals")
    @pytest.mark.parametrize("signum", ["SIGTERM", "SIGHUP", "SIGQUIT"])
    def test_an_ending_signal_reaches_claude_and_deletes_private_settings(
        self, tmp_path, monkeypatch, signum
    ):
        number = int(getattr(signal, signum))
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.setattr(v2.config_io, "_dry_run", True)
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(
            v2,
            "model_picker_catalog",
            lambda **_kw: AnthropicModelCatalog(
                model_ids=["system.ai.claude-opus-4-8"], model_id_to_display_name={}
            ),
        )
        monkeypatch.setattr(v2, "launch_token", lambda *_args: "token")
        monkeypatch.setattr(v2, "_write_routed_claude_plugin", lambda _path: None)
        # Dying of the signal would end the test run, so ug's death is recorded instead.
        monkeypatch.setattr(launcher, "exit_like_child", Mock(side_effect=SystemExit("died")))
        monkeypatch.setattr(launcher, "interrupt_from_terminal", lambda: False)
        observed = {}

        def popen(argv, **_kwargs):
            observed["path"] = Path(argv[argv.index("--settings") + 1])
            # The signal arrives while ug waits; Claude then dies of the one ug passes on.
            observed["proc"] = Mock(
                wait=lambda: os.kill(os.getpid(), number), poll=Mock(return_value=-number)
            )
            return observed["proc"]

        monkeypatch.setattr(v2.subprocess_cross_os, "popen", popen)
        settings = {"env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Launch: private"}}
        with pytest.raises(SystemExit):
            v2.launch_claude(
                {"workspace": "https://example.com"},
                [],
                binary="claude",
                user_settings_path=tmp_path / "user.json",
                launch_model=None,
                compose_settings=lambda args: (settings, list(args)),
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
                private_settings=True,
            )

        observed["proc"].send_signal.assert_called_once_with(number)
        observed["proc"].poll.assert_called()  # reaped
        assert not observed["path"].parent.exists()
        launcher.exit_like_child.assert_called_once_with(-number)

    @pytest.mark.parametrize("setup_failure", [False, True])
    def test_relayed_routing_failure_cleans_proxy_and_preserves_subscription_fallback(
        self, tmp_path, monkeypatch, setup_failure
    ):
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)
        monkeypatch.setattr(claude, "header_mod_active", lambda **_kw: True)
        monkeypatch.setattr(claude, "_resolve_launch_binary", lambda binary: binary)
        monkeypatch.setattr(claude, "_ensure_subscription_login", Mock())
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "1")
        server = Mock(server_address=("127.0.0.1", 12345))
        cache, client = Mock(), Mock()
        proxy = Mock(return_value=(server, cache, client))
        monkeypatch.setattr(gateway_proxy, "start_relay_proxy", proxy)
        failure = (
            v2.ClaudeRoutingSetupError("setup failed")
            if setup_failure
            else RuntimeError("process failed")
        )
        monkeypatch.setattr(v2, "launch_claude", Mock(side_effect=failure))
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_a, **_kw: "db-token")
        captured = {}

        def native_launch(argv):
            generated = json.loads(Path(argv[argv.index("--settings") + 1]).read_text())
            captured.update(generated)
            return Mock(wait=lambda: 0)

        process = Mock(side_effect=native_launch)
        monkeypatch.setattr(claude.subprocess_cross_os, "popen", process)
        state = {
            "workspace": "https://example.com",
            "claude_relayed": True,
            "relayed_proxy_port": 12345,
        }
        expected_exception = SystemExit if setup_failure else RuntimeError
        with pytest.raises(expected_exception):
            claude.launch(state, [], options=LaunchOptions(launch_smart_routing=True))

        if setup_failure:
            assert captured["apiKeyHelper"] == ""
            assert captured["env"][v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR] == "0"
            assert captured["env"][v2.ENABLE_SMART_ROUTING_ENV_VAR] == "0"
            proxy.assert_called_once()
        else:
            process.assert_not_called()
            proxy.assert_called_once()
        assert cache.stop.call_count == proxy.call_count
        assert server.shutdown.call_count == proxy.call_count
        assert server.server_close.call_count == proxy.call_count
        assert client.close.call_count == proxy.call_count

    def test_relayed_setup_fallback_reuses_listener_and_releases_port(
        self, monkeypatch, tmp_path, _isolate_gateway_cache_io
    ):
        monkeypatch.setattr(claude, "_refresh_gateway_models_cache", _isolate_gateway_cache_io)
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)
        monkeypatch.setattr(claude, "native_settings_paths", lambda **kwargs: ())
        monkeypatch.setattr(claude, "header_mod_active", lambda **_kw: True)
        monkeypatch.setattr(claude, "_resolve_launch_binary", lambda binary: binary)
        login = Mock()
        monkeypatch.setattr(claude, "_ensure_subscription_login", login)
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_a, **_kw: "test-secret")
        monkeypatch.setattr(databricks, "_http_open", Mock(side_effect=AssertionError))
        monkeypatch.setenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, "1")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "1")
        monkeypatch.setattr(
            v2, "launch_claude", Mock(side_effect=v2.ClaudeRoutingSetupError("setup failed"))
        )
        claude.CLAUDE_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        claude.CLAUDE_SETTINGS_PATH.write_text(
            json.dumps(
                {
                    "env": {
                        "ANTHROPIC_BASE_URL": "http://127.0.0.1:0",
                        "ANTHROPIC_CUSTOM_HEADERS": "x-databricks-use-coding-agent-mode: true",
                    },
                    "permissions": {"deny": ["WebSearch", "Bash(rm:*)"]},
                }
            )
        )
        servers = []
        start_proxy = gateway_proxy.start_relay_proxy

        def retain_proxy(*args, **kwargs):
            resources = start_proxy(*args, **kwargs)
            servers.append(resources[0])
            return resources

        monkeypatch.setattr(gateway_proxy, "start_relay_proxy", retain_proxy)

        def native_launch(argv):
            assert len(servers) == 1
            server = servers[0]
            assert server.socket.fileno() != -1
            with socket.socket() as occupied:
                with pytest.raises(OSError):
                    occupied.bind(server.server_address)
            settings = json.loads(Path(argv[argv.index("--settings") + 1]).read_text())
            assert settings["env"]["ANTHROPIC_BASE_URL"] == (
                f"http://127.0.0.1:{server.server_address[1]}"
            )
            assert settings["apiKeyHelper"] == ""
            assert settings["env"][v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR] == "0"
            assert settings["env"][v2.ENABLE_SMART_ROUTING_ENV_VAR] == "0"
            assert settings["permissions"]["deny"] == ["Bash(rm:*)"]
            assert {"serverName": claude.WEB_SEARCH_MCP_NAME} in settings["deniedMcpServers"]
            return Mock(wait=lambda: 0)

        monkeypatch.setattr(claude.subprocess_cross_os, "popen", native_launch)
        url = "https://example.com"
        reserved_listener = socket.socket()
        reserved_listener.bind(("127.0.0.1", 0))
        reserved_listener.listen()
        state = {
            "workspace": url,
            "claude_relayed": True,
            "relayed_proxy_port": reserved_listener.getsockname()[1],
            "claude_server_side_web_search": True,
        }
        catalog = databricks.AnthropicModelCatalog(
            model_ids=["catalog-model"],
            model_id_to_display_name={},
            request_identity=databricks._anthropic_request_identity(
                f"{url}/ai-gateway/anthropic/v1/models?limit=1000",
                {"Authorization": "Bearer test-secret", "Accept": "application/json"},
            ),
            raw_models=[{"id": "catalog-model"}],
        )
        try:
            with pytest.raises(SystemExit) as exc:
                claude.launch(
                    state,
                    [],
                    options=LaunchOptions(
                        launch_smart_routing=True, claude_gateway_catalog=catalog
                    ),
                )
            assert exc.value.code == 0
            login.assert_called_once()
            assert len(servers) == 1
            assert servers[0].server_address[1] != reserved_listener.getsockname()[1]
            persisted_text = state_mod.STATE_PATH.read_text()
            persisted = json.loads(persisted_text)
            assert (
                persisted["workspaces"][state["workspace"]]["relayed_proxy_port"]
                == (servers[0].server_address[1])
            )
            assert "catalog-model" not in persisted_text
            assert "test-secret" not in persisted_text
            assert "catalog-model" not in json.dumps(state)
            assert "test-secret" not in json.dumps(state)
            cache = json.loads((tmp_path / "claude/cache/gateway-models.json").read_text())
            assert cache["models"] == [{"id": "catalog-model"}]
            assert servers[0].socket.fileno() == -1
            with socket.socket() as released:
                released.bind(servers[0].server_address)
        finally:
            reserved_listener.close()
            for server in servers:
                server.server_close()

    def test_strips_gateway_prefix_for_interposer(self):
        model = "anthropic-aigw-73ea02b2-system.ai.glm-5-2"
        assert v2._unwrapped_claude_model_id(model) == "system.ai.glm-5-2"

    @pytest.mark.skipif(os.name == "nt", reason="Claude smart routing requires Unix PTY support")
    def test_non_setup_failure_does_not_launch_claude_again(self, monkeypatch):
        monkeypatch.setattr(v2, "launch_claude", Mock(side_effect=RuntimeError("process failed")))
        monkeypatch.setattr(claude, "exec_or_spawn", Mock())

        with pytest.raises(RuntimeError, match="process failed"):
            claude.launch({}, [], options=LaunchOptions(launch_smart_routing=True))

        claude.exec_or_spawn.assert_not_called()

    def test_setup_failure_launches_claude_unrouted_with_a_warning(self, monkeypatch):
        error = v2.ClaudeRoutingSetupError("Smart routing could not start its socket")
        monkeypatch.setattr(v2, "launch_claude", Mock(side_effect=error))
        monkeypatch.setattr(claude, "_resolve_launch_binary", lambda binary: binary)
        monkeypatch.setattr(claude, "exec_or_spawn", Mock())
        monkeypatch.setattr(claude, "print_warning", Mock())

        with patch.dict(os.environ):
            claude.launch({}, [], options=LaunchOptions(launch_smart_routing=True))
            assert os.environ[v2.ENABLE_SMART_ROUTING_ENV_VAR] == "0"
            assert os.environ[v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR] == "0"

        claude.exec_or_spawn.assert_called_once()
        claude.print_warning.assert_any_call(
            "Smart routing could not start its socket; starting Claude Code without Smart Routing."
        )

    @pytest.mark.parametrize("fallback", [False, True])
    @pytest.mark.parametrize("retain", [False, True])
    def test_nested_plain_claude_drops_parent_summary_flag(self, monkeypatch, fallback, retain):
        flag, marker = CLAUDE_SUMMARIES_FLAG, CLAUDE_SUMMARIES_ORIGINAL
        monkeypatch.setenv(flag, "1")
        monkeypatch.setenv(marker, "null")
        if retain:
            version = config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1
            monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", version)
        else:
            monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
        monkeypatch.setattr(claude, "_resolve_launch_binary", lambda binary: binary)
        monkeypatch.setattr(
            v2, "launch_claude", Mock(side_effect=v2.ClaudeRoutingSetupError("fixture"))
        )
        seen = []

        def capture(_argv):
            seen.append((os.getenv(flag), os.getenv(marker)))

        monkeypatch.setattr(claude, "exec_or_spawn", capture)
        monkeypatch.setattr(os, "environ", os.environ.copy())
        claude.launch({}, [], options=LaunchOptions(launch_smart_routing=fallback))
        assert seen == [(None, None)]
        assert (os.environ[flag], os.environ[marker]) == ("1", "null")

    @requires_pty
    def test_prompt_route_launch_waits_for_its_first_turns_prices(self, tmp_path, monkeypatch):
        """A launch whose prompts route waits for its first turn's rates.

        Only the wait is asserted here: the unpinned launch passes the
        app-server refresh bound for its missing rates and warms the
        workspace's persistent cache, while the sibling restore test holds the
        full launch shape for every other launch and the pinned counterpart
        waits for nothing (`test_pinned_and_headless_launches_wait_for_no_prompt_route_rates`).
        """
        ucode_settings = tmp_path / "ucode-settings.json"
        user_settings = tmp_path / "settings.json"
        ucode_settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://gw"}}))
        user_settings.write_text(json.dumps({"model": "opus", "theme": "dark"}))
        # A per-prompt-route revision whose V2 routing keeps the PTY harness running.
        monkeypatch.setenv(
            config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
            config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V1,
        )
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "1")
        refresh_prices = Mock()
        monkeypatch.setattr(v2, "_start_savings_price_refresh", refresh_prices)
        state = {"workspace": "https://example.com", "workspace_id": "111"}
        workspace.activate_state(state)
        monkeypatch.setattr(claude, "APP_DIR", tmp_path)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", ucode_settings)
        monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", user_settings)
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(v2, "CLAUDE_PTY_LOG", tmp_path / "v2.log")
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kwargs: "token")
        monkeypatch.setattr("ucode.databricks.ug_binary", lambda: "/bin/ug")
        monkeypatch.setattr(
            v2,
            "list_anthropic_model_catalog",
            lambda *_args, provider=None: AnthropicModelCatalog(
                model_ids=[
                    "system.ai.claude-opus-4-8",
                    "system.ai.claude-sonnet-5",
                    "team.models.worker",
                    "main.bugbash.bedrock_mps.us.anthropic.claude-opus-5-5",
                ],
                model_id_to_display_name={"system.ai.claude-sonnet-5": "Claude Sonnet 5"},
            ),
        )
        monkeypatch.setattr(
            v2,
            "_route_claude_prompt",
            lambda *_args, **_kwargs: v2.routing.RoutingDecision(
                model="system.ai.claude-sonnet-5",
                rationale="Selected for the parser task.",
            ),
        )

        def fake_run(argv, **kwargs):
            controls = Path(os.environ[session_env.SESSION_ENV_VAR])
            assert (
                session_env.revision_record_path(controls).read_text()
                == "first_prompt_and_subagent_orch_v1"
            )
            return 0

        monkeypatch.setattr(claude_pty, "run_claude_pty", fake_run)
        with pytest.raises(SystemExit) as exc:
            v2.launch_claude(
                state,
                ["--debug"],
                binary="claude",
                user_settings_path=user_settings,
                launch_model=None,
                compose_settings=claude._compose_v2_settings,
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
            )
        assert exc.value.code == 0
        refresh_prices.assert_called_once()
        call = refresh_prices.call_args
        assert call.kwargs["join_timeout"] == v2.APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS
        assert call.kwargs["persistent_cache"] == pricing.price_cache_path(
            v2.APP_DIR / "price-cache", workspace.state_workspace_key(state)
        )
        # Custom UC services and MPS sources travel to the query endpoint like hosted ones.
        services = call.args[2]
        assert "system.ai.claude-opus-4-8" in services
        assert "team.models.worker" in services
        assert "main.bugbash.bedrock_mps.us.anthropic.claude-opus-5-5" in services

    @requires_pty
    @pytest.mark.parametrize(
        ("canonical_model", "shown_model"),
        [(None, "Claude Sonnet 5"), ("claude-sonnet-5", "claude-sonnet-5")],
        ids=["catalog-label", "canonical"],
    )
    def test_restores_model_captured_immediately_before_switch(
        self, tmp_path, monkeypatch, canonical_model, shown_model
    ):
        ucode_settings = tmp_path / "ucode-settings.json"
        user_settings = tmp_path / "settings.json"
        ucode_settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://gw"}}))
        user_settings.write_text(json.dumps({"model": "opus", "theme": "dark"}))
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        parent_estimate = '{"session_id":"parent-session","amount":"$99.00"}'
        monkeypatch.setenv("UCODE_CLAUDE_SAVINGS", parent_estimate)
        # The shell's model defaults would add its custom services to the priced list.
        for key in v2._MAIN_MODEL_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
        # Launch wiring is local; fetching workspace prices is a separate transport boundary.
        refresh_prices = Mock()
        monkeypatch.setattr(v2, "_start_savings_price_refresh", refresh_prices)
        state = {"workspace": "https://example.com", "workspace_id": "111"}
        workspace.activate_state(state)
        monkeypatch.setattr(claude, "APP_DIR", tmp_path)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", ucode_settings)
        monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", user_settings)
        # This scenario supplies the API catalog below, not a host-managed picker.
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(v2, "CLAUDE_PTY_LOG", tmp_path / "v2.log")
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kwargs: "token")
        monkeypatch.setattr("ucode.databricks.ug_binary", lambda: "/bin/ug")
        monkeypatch.setattr(
            v2,
            "list_anthropic_model_catalog",
            lambda *_args, provider=None: AnthropicModelCatalog(
                model_ids=["system.ai.claude-opus-4-8", "system.ai.claude-sonnet-5"],
                model_id_to_display_name={"system.ai.claude-sonnet-5": "Claude Sonnet 5"},
            ),
        )
        monkeypatch.setattr(
            v2,
            "_route_claude_prompt",
            lambda *_args, **_kwargs: v2.routing.RoutingDecision(
                model="system.ai.claude-sonnet-5",
                rationale="Selected for the parser task.",
                canonical_model=canonical_model,
            ),
        )
        captured: dict = {}

        def fake_run(argv, **kwargs):
            captured["argv"] = argv
            plugin_dir = Path(argv[argv.index("--plugin-dir") + 1])
            captured["plugin_models"] = _plugin_agent_models(plugin_dir)
            assert json.loads((plugin_dir / "hooks/hooks.json").read_text()) == {
                "modules": ["./register.ts"]
            }
            assert (plugin_dir / "hooks/register.ts").is_file()
            assert "--agents" not in argv
            captured["routed_model"] = kwargs["route_prompt"]("fix the parser")
            generated = Path(argv[argv.index("--settings") + 1])
            captured["settings"] = json.loads(generated.read_text())
            captured["launch_dir"] = generated.parent
            controls = Path(captured["settings"]["env"][v2.SESSION_ENV_VAR])
            assert controls.parent == generated.parent
            assert controls.is_file()
            assert "UCODE_CLAUDE_SAVINGS" not in captured["settings"]["env"]
            assert "UCODE_CLAUDE_SAVINGS" not in os.environ
            mod_options = captured["settings"]["pluginConfigs"][v2.CLAUDE_ROUTING_PLUGIN_NAME][
                "options"
            ]
            assert mod_options["savings_statusline_receipt"] == (
                str(controls.with_suffix(".savings-rendered.json"))
            )
            cache = pricing.price_cache_path(generated.parent, "https://example.com?w=111")
            assert cache != pricing.price_cache_path(generated.parent, "https://example.com?w=222")
            assert mod_options["savings_pricer"][
                mod_options["savings_pricer"].index("--price-cache") + 1
            ] == str(cache)
            refresh_prices.assert_called_once_with(
                "https://example.com?w=111",
                "token",
                ["system.ai.claude-opus-4-8", "system.ai.claude-sonnet-5"],
                cache,
                file_writes=ANY,
                join_timeout=None,
                persistent_cache=ANY,
            )
            pricing.write_price_cache(
                cache, {"system.ai.claude-opus-4-8": pricing.ModelPrice(input=Decimal("5"))}
            )
            usage = Path(mod_options["savings_usage_dir"]) / "native-session.json"
            assert usage.parent == savings.usage_directory(tmp_path, "https://example.com?w=111")
            usage.parent.mkdir(parents=True)
            # The native process is the launch boundary; its saved totals must outlive it.
            usage.write_text('{"version":2,"entries":[]}')
            captured["usage"] = usage
            # A user-selected model before the first prompt becomes the value to restore.
            user_settings.write_text(json.dumps({"model": "haiku", "theme": "dark"}))
            kwargs["prepare_model_switch"]("system.ai.claude-sonnet-5")
            # Simulate `/model` changing the user file, plus an unrelated concurrent edit.
            user_settings.write_text(json.dumps({"model": "routed", "theme": "light", "new": True}))
            kwargs["restore_model_setting"]()
            captured["restored_during_run"] = json.loads(user_settings.read_text())
            # A later user choice must survive session exit.
            user_settings.write_text(
                json.dumps({"model": "user-selected", "theme": "light", "new": True})
            )
            return 0

        monkeypatch.setattr(claude_pty, "run_claude_pty", fake_run)
        with pytest.raises(SystemExit) as exc:
            v2.launch_claude(
                state,
                ["--debug"],
                binary="claude",
                user_settings_path=user_settings,
                launch_model="opus",
                compose_settings=claude._compose_v2_settings,
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
            )

        assert exc.value.code == 0
        assert os.environ["UCODE_CLAUDE_SAVINGS"] == parent_estimate
        assert not captured["launch_dir"].exists()
        assert json.loads(captured["usage"].read_text()) == {"version": 2, "entries": []}
        assert captured["argv"][captured["argv"].index("--model") + 1] == "opus"
        assert captured["argv"][-1] == "--debug"
        assert captured["routed_model"] == claude_pty.FirstPromptRoute(
            model="system.ai.claude-sonnet-5[1m]",
            display_model=shown_model,
            rationale="Selected for the parser task.",
        )
        assert captured["plugin_models"] == set()
        assert captured["settings"]["modelOverrides"] == {
            "claude-opus-4-8": "system.ai.claude-opus-4-8",
            "claude-sonnet-5": "system.ai.claude-sonnet-5",
        }
        assert captured["settings"]["env"][v2.ENABLE_SMART_ROUTING_ENV_VAR] == "1"
        # Routing stays in the mod; the only ucode PreToolUse hook holds subagent polls.
        pretooluse = captured["settings"]["hooks"]["PreToolUse"]
        assert len(pretooluse) == 1
        assert_poll_hold_hook(pretooluse[0])
        for key in (v2.SESSION_ENV_VAR, v2.SESSION_PYTHON_ENV_VAR):
            assert captured["settings"]["env"][key] == os.environ[key]
        assert claude_hooks.FIRST_PROMPT_SOCKET_ENV in captured["settings"]["env"]
        first_prompt_command = captured["settings"]["hooks"]["UserPromptSubmit"][0]["hooks"][0][
            "command"
        ]
        assert first_prompt_command == "/bin/ug claude-router-hook route-first-prompt"
        command = captured["settings"]["pluginConfigs"][v2.CLAUDE_ROUTING_PLUGIN_NAME]["options"][
            "routeCommand"
        ]
        assert captured["settings"]["pluginConfigs"][v2.CLAUDE_ROUTING_PLUGIN_NAME]["options"][
            "logsCommand"
        ] == ["/bin/ug", "smart-router-logs"]
        assert command == [
            "/bin/ug",
            "claude-router-hook",
            "route-subagent-mod",
            "--host",
            "https://example.com",
            "--workspace-id",
            "111",
            "--model",
            "system.ai.claude-opus-4-8",
            "--model",
            "system.ai.claude-sonnet-5",
        ]
        pricer = captured["settings"]["pluginConfigs"][v2.CLAUDE_ROUTING_PLUGIN_NAME]["options"][
            "savings_pricer"
        ]
        assert "--baseline-session-start" in pricer
        assert "modelPicker" not in captured["settings"]
        assert captured["restored_during_run"] == {
            "model": "haiku",
            "theme": "light",
            "new": True,
        }
        assert json.loads(user_settings.read_text()) == {
            "model": "user-selected",
            "theme": "light",
            "new": True,
        }

    @requires_pty
    def test_does_not_restore_when_wrapper_never_switches(self, tmp_path, monkeypatch):
        user_settings = tmp_path / "settings.json"
        user_settings.write_text(json.dumps({"model": "opus"}))
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kwargs: "token")
        monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_args, **_kwargs: ["ug"])
        monkeypatch.setattr(
            v2,
            "list_anthropic_model_catalog",
            lambda *_args, provider=None: AnthropicModelCatalog(
                model_ids=["opus"], model_id_to_display_name={}
            ),
        )

        def fake_run(_argv, **_kwargs):
            user_settings.write_text(json.dumps({"model": "user-selected"}))
            return 0

        monkeypatch.setattr(claude_pty, "run_claude_pty", fake_run)
        with pytest.raises(SystemExit):
            v2.launch_claude(
                {"workspace": "https://example.com"},
                [],
                binary="claude",
                user_settings_path=user_settings,
                launch_model="opus",
                compose_settings=lambda _args: ({}, []),
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
            )

        assert json.loads(user_settings.read_text()) == {"model": "user-selected"}

    @requires_pty
    def test_restores_after_routed_model_persists_and_preserves_later_choice(
        self, tmp_path, monkeypatch
    ):
        user_settings = tmp_path / "settings.json"
        user_settings.write_text(json.dumps({"model": "haiku", "theme": "dark"}))
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kwargs: "token")
        monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_args, **_kwargs: ["ug"])
        monkeypatch.setattr(
            v2,
            "list_anthropic_model_catalog",
            lambda *_args, provider=None: AnthropicModelCatalog(
                model_ids=["opus"], model_id_to_display_name={}
            ),
        )

        def fake_run(_argv, **kwargs):
            routed_model = "system.ai.claude-opus-4-8"
            kwargs["prepare_model_switch"](routed_model)
            user_settings.write_text(json.dumps({"model": routed_model, "theme": "dark"}))
            assert kwargs["model_switch_persisted"]() is True
            kwargs["restore_model_setting"]()
            assert json.loads(user_settings.read_text()) == {"model": "haiku", "theme": "dark"}
            # The same model chosen explicitly later in the session must survive.
            user_settings.write_text(json.dumps({"model": v2.CLAUDE_TARGET_MODEL, "theme": "dark"}))
            return 0

        monkeypatch.setattr(claude_pty, "run_claude_pty", fake_run)
        with pytest.raises(SystemExit):
            v2.launch_claude(
                {"workspace": "https://example.com"},
                [],
                binary="claude",
                user_settings_path=user_settings,
                launch_model=None,
                compose_settings=lambda _args: ({}, []),
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
            )

        assert json.loads(user_settings.read_text()) == {
            "model": v2.CLAUDE_TARGET_MODEL,
            "theme": "dark",
        }

    @pytest.mark.parametrize("omnigent", [False, True])
    @pytest.mark.parametrize("auto_picker", [False, True])
    def test_subagent_only_launch_skips_first_prompt_routing(
        self, tmp_path, monkeypatch, auto_picker, omnigent
    ):
        parent_estimate = '{"session_id":"parent-session","amount":"$99.00"}'
        monkeypatch.setenv("UCODE_CLAUDE_SAVINGS", parent_estimate)
        if omnigent:
            monkeypatch.setenv(ISAAC_LAUNCH_MODE_ENV_VAR, ISAAC_OMNI_LAUNCH_MODE)
        monkeypatch.setenv(
            "SMART_ROUTER_CONFIG_VERSION", "subagent_auto_v0_claude_only" if auto_picker else ""
        )
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: tmp_path / "absent")
        monkeypatch.setattr("ucode.databricks.ug_binary", lambda: "/bin/ug")
        user_settings = tmp_path / "settings.json"
        user_settings.write_text(json.dumps({"model": "opus"}))
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
        monkeypatch.setenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, "")
        monkeypatch.setenv("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY", "")
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(v2, "model_picker_catalog", lambda **_kw: None)
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kwargs: "token")
        monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_args, **_kwargs: ["ug"])
        monkeypatch.setattr(
            v2,
            "list_anthropic_model_catalog",
            lambda *_args, provider=None: AnthropicModelCatalog(
                model_ids=["system.ai.claude-opus-4-8"], model_id_to_display_name={}
            ),
        )
        if sys.platform != "win32":
            monkeypatch.setattr(
                claude_pty,
                "run_claude_pty",
                lambda *_args, **_kwargs: pytest.fail("subagent-only routing must not use the PTY"),
            )
        caller_args = [
            "--agents",
            json.dumps({"reviewer": {"description": "Review code", "prompt": "Review it."}}),
            "--plugin-dir",
            str(tmp_path / "user plugin"),
            "--",
            "prompt",
        ]
        captured: dict = {}

        class FakeProcess:
            def __init__(self, argv, **_kwargs):
                assert "UCODE_CLAUDE_SAVINGS" not in os.environ
                captured["argv"] = argv
                settings_path = Path(argv[argv.index("--settings") + 1])
                captured["settings_path"] = settings_path
                captured["settings"] = json.loads(settings_path.read_text())
                captured["launch_options"] = v2._claude_mod_launch_options(
                    {**os.environ, **captured["settings"]["env"]}
                )
                captured["controls"] = json.loads(
                    Path(captured["settings"]["env"][v2.SESSION_ENV_VAR]).read_text()
                )
                plugin_dir = Path(argv[argv.index("--plugin-dir") + 1])
                captured["plugin_dir"] = plugin_dir
                captured["plugin_models"] = _plugin_agent_models(plugin_dir)
                assert json.loads((plugin_dir / "hooks/hooks.json").read_text()) == {
                    "modules": ["./register.ts"]
                }
                assert (plugin_dir / "hooks/register.ts").is_file()

            def wait(self):
                return 4

            def send_signal(self, _signal):
                raise AssertionError("test does not interrupt Claude")

        monkeypatch.setattr(v2.subprocess, "Popen", FakeProcess)

        with pytest.raises(SystemExit) as exc:
            v2.launch_claude(
                {"workspace": "https://example.com"},
                caller_args,
                binary="claude",
                user_settings_path=user_settings,
                launch_model="opus",
                compose_settings=lambda args: ({}, args),
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
            )

        assert exc.value.code == 4
        assert os.environ["UCODE_CLAUDE_SAVINGS"] == parent_estimate
        settings = captured["settings"]
        assert "deniedModels" not in settings
        plugin_config = settings["pluginConfigs"][v2.CLAUDE_ROUTING_PLUGIN_NAME]
        if auto_picker:
            auto = json.loads(plugin_config["options"].pop("autoPicker"))
            assert auto["mainModel"] == "system.ai.claude-opus-4-8"
        assert captured["controls"] == (
            dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0") if auto_picker else {}
        )
        route_argv = [
            "/bin/ug",
            "claude-router-hook",
            "route-subagent-mod",
            "--host",
            "https://example.com",
            "--model",
            "system.ai.claude-opus-4-8",
        ]
        validate_command = (
            {}
            if omnigent
            else {
                "validateCommand": [
                    *route_argv[:2],
                    claude_hooks.ROUTE_VALIDATION_MOD_EVENT,
                    *route_argv[3:],
                ]
            }
        )
        assert plugin_config == {
            "options": {
                **captured["launch_options"],
                "savings_pricer": savings.pricer_argv(
                    python=sys.executable,
                    price_cache=pricing.price_cache_path(
                        captured["settings_path"].parent, "https://example.com"
                    ),
                    baseline_session_start=False,
                ),
                "savings_usage_dir": str(savings.usage_directory(tmp_path, "https://example.com")),
                "savings_statusline_receipt": str(
                    v2.claude_statusline.receipt_path(Path(settings["env"][v2.SESSION_ENV_VAR]))
                ),
                "savings_publication_ttl_ms": v2.claude_statusline.PUBLICATION_TTL_MS,
                "logsCommand": ["/bin/ug", "smart-router-logs"],
                "routeCommand": route_argv,
                **validate_command,
            }
        }
        env = settings["env"]
        assert "UCODE_CLAUDE_SAVINGS" not in env
        assert env[v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR] == "1"
        assert env["UCODE_AGENT_LABELS_DIR"] == str(v2.APP_DIR / "claude-agent-labels")
        for key in (v2.SESSION_ENV_VAR, v2.SESSION_PYTHON_ENV_VAR):
            assert env[key] == os.environ[key]
        assert v2.ENABLE_SMART_ROUTING_ENV_VAR not in env
        assert claude_hooks.FIRST_PROMPT_SOCKET_ENV not in env
        # The managed recipe mod reads its recipe from the environment, not pluginConfigs.
        assert env[routing.ROUTER_NAME_ENV_VAR] == routing.ROUTER_NAME
        # Subagent routing is fully wired; only the first-prompt machinery is absent.
        assert ("UserPromptSubmit" in settings["hooks"]) is auto_picker
        # Routing stays in the mod; the only ucode PreToolUse hook holds subagent polls.
        pretooluse = settings["hooks"]["PreToolUse"]
        assert len(pretooluse) == 1
        assert_poll_hold_hook(pretooluse[0])
        expected_overrides = {"claude-opus-4-8": "system.ai.claude-opus-4-8"}
        if auto_picker:
            expected_overrides[auto["model"]] = "system.ai.claude-opus-4-8"
        assert settings["modelOverrides"] == expected_overrides
        assert captured["plugin_models"] == ({"sonnet"} if auto_picker else set())
        if auto_picker:
            assert captured["argv"][3:5] == ["--system-prompt-snapshot", "off"]
        model_index = 5 if auto_picker else 3
        assert captured["argv"][model_index : model_index + 2] == ["--model", "opus"]
        assert captured["argv"].count("--agents") == 1
        assert captured["argv"].count("--plugin-dir") == 2
        assert captured["argv"][-len(caller_args) :] == caller_args
        assert not captured["settings_path"].exists()
        assert not captured["plugin_dir"].exists()
        # The model-setting guard is a first-prompt concern; user settings stay untouched.
        assert json.loads(user_settings.read_text()) == {"model": "opus"}

    @pytest.mark.parametrize(
        ("replace", "managed_policy", "auto_enabled"),
        [
            (False, {}, True),
            (None, {}, True),
            (False, {"modelOverrides": {}}, False),
            (False, {"availableModels": []}, False),
            (True, {}, False),
            (False, {"env": {"ANTHROPIC_CUSTOM_MODEL_OPTION": "admin-model"}}, False),
        ],
    )
    def test_auto_launch_respects_managed_policy_with_session_aliases(
        self, tmp_path, monkeypatch, replace, managed_policy, auto_enabled
    ):
        from ucode.agents.claude_auto import auto_variant, is_auto_model

        models = ["team.models.admin", "system.ai.claude-sonnet-5", "claude-haiku-4-5"]
        rows = [{"model": model} for model in models]
        rows[0]["behavesAs"] = "claude-opus-4-8[1m]"
        managed = tmp_path / "managed-settings.json"
        managed.write_text(
            json.dumps(
                {
                    "modelPicker": {
                        **({"replaceBuiltInOptions": replace} if replace is not None else {}),
                        "options": rows,
                    },
                    "deniedModels": [models[1]],
                    **managed_policy,
                }
            )
        )
        before = managed.read_bytes()
        launch_settings = {"deniedModels": [auto_variant({"model": models[2]})]}
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_auto_v0_claude_only")
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed)
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_a, **_kw: "token")
        monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_a, **_kw: ["/bin/ug"])
        monkeypatch.setattr("ucode.databricks.ug_binary", lambda: "/bin/ug")
        captured = {}

        def fake_popen(argv, **_kwargs):
            captured.update(json.loads(Path(argv[argv.index("--settings") + 1]).read_text()))
            return Mock(wait=lambda: 0)

        monkeypatch.setattr(v2.subprocess, "Popen", fake_popen)
        with pytest.raises(SystemExit) as exc:
            v2.launch_claude(
                {"workspace": "https://example.com"},
                [],
                binary="claude",
                user_settings_path=tmp_path / "settings.json",
                launch_model=None,
                compose_settings=lambda args: (launch_settings, args),
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
            )

        assert exc.value.code == 0
        assert managed.read_bytes() == before
        assert captured["deniedModels"] == launch_settings["deniedModels"]
        options = captured["pluginConfigs"][v2.CLAUDE_ROUTING_PLUGIN_NAME]["options"]
        if not auto_enabled:
            assert "autoPicker" not in options
            assert not any(is_auto_model(k) for k in captured["modelOverrides"])
            return
        auto = json.loads(options["autoPicker"])
        assert [row["model"] for row in auto["models"]] == [models[0]]
        assert {k: v for k, v in captured["modelOverrides"].items() if is_auto_model(k)} == {
            auto_variant(rows[0]): models[0]
        }

    def test_auto_launch_serves_configured_static_catalog_row(self, tmp_path, monkeypatch):
        """A managed static Auto catalog drives the mod without a custom-model slot.

        Configure wrote the replacement picker with one Auto row (the default
        variant) plus per-main-model aliases; the launch recognizes it as Auto's
        source and keeps the managed file untouched.
        """
        from ucode.agents.claude_auto import auto_variant, is_auto_model, picker_has_auto_row

        models = ["team.models.admin", "system.ai.claude-sonnet-5", "claude-haiku-4-5"]
        rows = [{"model": model} for model in models]
        rows[0]["behavesAs"] = "claude-opus-4-8[1m]"
        aliases = {auto_variant(row): row["model"] for row in rows}
        managed = tmp_path / "managed-settings.json"
        managed.write_text(
            json.dumps(
                {
                    "availableModels": [*models, *aliases],
                    "enforceAvailableModels": True,
                    "modelOverrides": aliases,
                    "modelPicker": {
                        "replaceBuiltInOptions": True,
                        "options": [
                            *rows,
                            {
                                "model": auto_variant(rows[0]),
                                "label": "Auto",
                                "description": "Delivers frontier-model quality.",
                            },
                        ],
                    },
                }
            )
        )
        before = managed.read_bytes()
        assert picker_has_auto_row(json.loads(before)) is True
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_auto_v0_claude_only")
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed)
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_a, **_kw: "token")
        monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_a, **_kw: ["/bin/ug"])
        monkeypatch.setattr("ucode.databricks.ug_binary", lambda: "/bin/ug")
        captured = {}

        def fake_popen(argv, **_kwargs):
            captured["argv"] = argv
            captured.update(json.loads(Path(argv[argv.index("--settings") + 1]).read_text()))
            return Mock(wait=lambda: 0)

        monkeypatch.setattr(v2.subprocess, "Popen", fake_popen)
        with pytest.raises(SystemExit) as exc:
            v2.launch_claude(
                {"workspace": "https://example.com"},
                [],
                binary="claude",
                user_settings_path=tmp_path / "settings.json",
                launch_model=None,
                compose_settings=lambda args: ({}, list(args)),
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
            )

        assert exc.value.code == 0
        assert managed.read_bytes() == before
        options = captured["pluginConfigs"][v2.CLAUDE_ROUTING_PLUGIN_NAME]["options"]
        assert options["orchestratorInstructions"] == orchestrator.CLAUDE_AGENT_DESCRIPTION
        auto = json.loads(options["autoPicker"])
        assert auto["mainModel"] == models[0]
        assert auto["model"] == auto_variant(rows[0])
        # Native stays on the immutable static row; the mod holds the main model and,
        # without a launch-only model, restores the user's saved one.
        assert auto["staticModel"] == auto_variant(rows[0])
        assert auto["preferSaved"] is True
        assert captured["argv"][captured["argv"].index("--model") + 1] == auto_variant(rows[0])
        assert [row["model"] for row in auto["models"]] == models
        assert {row["autoModel"] for row in auto["models"]} == set(aliases)
        # The managed aliases stay in the managed file; launch settings carry no copies.
        assert not any(is_auto_model(k) for k in captured.get("modelOverrides", {}))

    @pytest.mark.parametrize(
        ("launch_model", "tool_args", "expected_model"),
        [
            (None, [], None),
            ("system.ai.claude-sonnet-5", [], "system.ai.claude-sonnet-5"),
            (None, ["--model", "claude-haiku-4-5"], "claude-haiku-4-5"),
        ],
        ids=["plain", "launch-model", "forwarded-model"],
    )
    def test_installed_static_auto_row_enters_auto_with_the_auto_version(
        self, tmp_path, monkeypatch, launch_model, tool_args, expected_model
    ):
        """The exact Auto version enables the installed picker without changing its file."""
        from ucode.agents.claude_auto import add_picker_entry, auto_variant

        models = ["system.ai.claude-opus-5-5", "system.ai.claude-sonnet-5", "claude-haiku-4-5"]
        managed = tmp_path / "managed-settings.json"
        managed.write_text(
            json.dumps(
                add_picker_entry(
                    {
                        "env": {"ANTHROPIC_MODEL": models[0]},
                        "availableModels": models,
                        "modelPicker": {
                            "replaceBuiltInOptions": True,
                            "options": [{"model": model} for model in models],
                        },
                    },
                    static_auto_row=True,
                )
            )
        )
        before = managed.read_bytes()
        static_alias = auto_variant({"model": models[0]})
        monkeypatch.setenv("ENABLE_SMART_ROUTER_AUTO_MODE", "0")
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_auto_v0_claude_only")
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed)
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_a, **_kw: "token")
        monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_a, **_kw: ["/bin/ug"])
        monkeypatch.setattr("ucode.databricks.ug_binary", lambda: "/bin/ug")
        captured = {}

        def fake_popen(argv, **_kwargs):
            captured["argv"] = argv
            captured.update(json.loads(Path(argv[argv.index("--settings") + 1]).read_text()))
            return Mock(wait=lambda: 0)

        monkeypatch.setattr(v2.subprocess, "Popen", fake_popen)
        with pytest.raises(SystemExit) as exc:
            v2.launch_claude(
                {"workspace": "https://example.com"},
                list(tool_args),
                binary="claude",
                user_settings_path=tmp_path / "settings.json",
                launch_model=launch_model,
                orchestrator_root_model=models[0],
                compose_settings=lambda args: ({}, list(args)),
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
            )

        assert exc.value.code == 0
        assert managed.read_bytes() == before
        assert os.environ["ENABLE_SMART_ROUTER_AUTO_MODE"] == "0"
        assert captured["env"]["ENABLE_SMART_ROUTER_AUTO_MODE"] == "1"
        options = captured["pluginConfigs"][v2.CLAUDE_ROUTING_PLUGIN_NAME]["options"]
        assert options["ENABLE_SMART_ROUTER_AUTO_MODE"] == "1"
        auto = json.loads(options["autoPicker"])
        assert auto["staticModel"] == static_alias
        argv = captured["argv"]
        assert argv[argv.index("--model") + 1] == (expected_model or static_alias)
        assert argv.count("--model") == 1
        assert auto["preferSaved"] is (launch_model is None)

    @pytest.mark.parametrize("version", [None, "", "unknown_v99", "subagent_orch_v0_claude_only"])
    def test_static_auto_row_without_auto_version_stays_ordinary(
        self, tmp_path, monkeypatch, version
    ):
        from ucode.agents.claude_auto import add_picker_entry

        models = ["system.ai.claude-opus-5-5"]
        managed = tmp_path / "managed-settings.json"
        managed.write_text(
            json.dumps(
                add_picker_entry(
                    {
                        "availableModels": models,
                        "modelPicker": {
                            "replaceBuiltInOptions": True,
                            "options": [{"model": models[0]}],
                        },
                    },
                    static_auto_row=True,
                )
            )
        )
        monkeypatch.setenv("ENABLE_SMART_ROUTER_AUTO_MODE", "1")
        if version is None:
            monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
        else:
            monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", version)
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed)
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_a, **_kw: "token")
        monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_a, **_kw: ["/bin/ug"])
        monkeypatch.setattr("ucode.databricks.ug_binary", lambda: "/bin/ug")
        captured = {}

        def fake_popen(argv, **_kwargs):
            captured.update(json.loads(Path(argv[argv.index("--settings") + 1]).read_text()))
            return Mock(wait=lambda: 0)

        monkeypatch.setattr(v2.subprocess, "Popen", fake_popen)
        with pytest.raises(SystemExit):
            v2.launch_claude(
                {"workspace": "https://example.com"},
                [],
                binary="claude",
                user_settings_path=tmp_path / "settings.json",
                launch_model=None,
                compose_settings=lambda args: ({}, list(args)),
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
            )

        options = captured["pluginConfigs"][v2.CLAUDE_ROUTING_PLUGIN_NAME]["options"]
        assert "autoPicker" not in options
        assert options["ENABLE_SMART_ROUTER_AUTO_MODE"] == "0"
        assert captured["env"]["ENABLE_SMART_ROUTER_AUTO_MODE"] == "0"
        assert os.environ["ENABLE_SMART_ROUTER_AUTO_MODE"] == "1"

    def test_subagent_only_launch_keeps_the_forwarded_model(self, tmp_path, monkeypatch):
        model = "system.ai.claude-opus-5-5"
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(
            v2,
            "model_picker_catalog",
            lambda **_kw: AnthropicModelCatalog(
                model_ids=["system.ai.claude-opus-4-8"], model_id_to_display_name={}
            ),
        )
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kwargs: "token")
        monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_args, **_kwargs: ["ug"])
        if sys.platform != "win32":
            monkeypatch.setattr(
                claude_pty,
                "run_claude_pty",
                lambda *_args, **_kwargs: pytest.fail("subagent-only routing must not use the PTY"),
            )
        captured: dict = {}

        class FakeProcess:
            def __init__(self, argv, **_kwargs):
                captured["argv"] = argv
                captured["settings"] = json.loads(
                    Path(argv[argv.index("--settings") + 1]).read_text()
                )

            def wait(self):
                return 0

        monkeypatch.setattr(v2.subprocess, "Popen", FakeProcess)

        with pytest.raises(SystemExit) as exc:
            v2.launch_claude(
                {"workspace": "https://example.com"},
                ["--model", model],
                binary="claude",
                user_settings_path=tmp_path / "settings.json",
                launch_model=model,
                compose_settings=lambda args: ({}, list(args)),
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
            )

        assert exc.value.code == 0
        argv = captured["argv"]
        assert argv.count("--model") == 1
        assert argv[argv.index("--model") + 1] == model
        assert captured["settings"]["env"][v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR] == "1"
        assert claude_hooks.FIRST_PROMPT_SOCKET_ENV not in captured["settings"]["env"]

    def v2_launch_harness(
        self, tmp_path, monkeypatch, *, revision: str | None, on_handoff=None
    ) -> dict:
        """The shared stubs of an orchestrated Claude launch, with its hook recorder.

        Settings files, workspace state, the token and catalog stubs, and the
        three spawn surfaces (PTY, answer delivery, direct spawn) all record the
        generated UserPromptSubmit hook command, so each test adds only what
        its own revision and shape need.
        """
        ucode_settings = tmp_path / "ucode-settings.json"
        user_settings = tmp_path / "settings.json"
        ucode_settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://gw"}}))
        user_settings.write_text(json.dumps({"model": "opus", "theme": "dark"}))
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "1")
        if revision is None:
            monkeypatch.delenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
        else:
            monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, revision)
        refresh_prices = Mock()
        monkeypatch.setattr(v2, "_start_savings_price_refresh", refresh_prices)
        state = {"workspace": "https://example.com", "workspace_id": "111"}
        workspace.activate_state(state)
        monkeypatch.setattr(claude, "APP_DIR", tmp_path)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", ucode_settings)
        monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", user_settings)
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(v2, "CLAUDE_PTY_LOG", tmp_path / "v2.log")
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_a, **_kw: "token")
        monkeypatch.setattr("ucode.databricks.ug_binary", lambda: "/bin/ug")
        monkeypatch.setattr(
            v2,
            "list_anthropic_model_catalog",
            lambda *_args, provider=None: AnthropicModelCatalog(
                model_ids=["system.ai.claude-opus-4-8", "system.ai.claude-sonnet-5"],
                model_id_to_display_name={"system.ai.claude-sonnet-5": "Claude Sonnet 5"},
            ),
        )
        hook_commands = []
        launch_settings = []

        def record_hook(argv):
            if on_handoff is not None:
                on_handoff()
            generated = Path(argv[argv.index("--settings") + 1])
            settings = json.loads(generated.read_text())
            launch_settings.append(settings)
            if "UserPromptSubmit" in settings.get("hooks", {}):
                hook_commands.append(
                    settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
                )

        def fake_run(argv, **_kwargs):
            record_hook(argv)
            return 0

        # A print launch hands Claude to the answer-delivery runner instead of
        # the PTY, and a subagent-routing revision spawns Claude directly: stub
        # all three so no claude binary is needed and the exit code is pinned.
        if sys.platform != "win32":
            monkeypatch.setattr(claude_pty, "run_claude_pty", fake_run)
        monkeypatch.setattr(v2.claude_answer_delivery, "run", fake_run)

        def fake_popen(argv, **_kwargs):
            record_hook(argv)
            return Mock(wait=lambda: 0, pid=1)

        monkeypatch.setattr(v2.subprocess_cross_os, "popen", fake_popen)
        return {
            "hook_commands": hook_commands,
            "launch_settings": launch_settings,
            "state": state,
            "user_settings": user_settings,
            "refresh_prices": refresh_prices,
        }

    @requires_pty
    @pytest.mark.parametrize(
        ("revision", "inherited", "owner", "expected"),
        [
            (None, None, None, None),
            (config.DEFAULT_ENABLED_VERSION, None, None, None),
            (config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V0, None, None, None),
            (config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1, None, None, "1"),
            (config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1, "0", None, "1"),
            (config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1, "", None, "1"),
            (config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1, "1", None, "1"),
            (config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1, "1", "null", "1"),
            (config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED, None, None, None),
            (None, "1", None, "1"),
            (None, "0", None, "0"),
            (config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V0, "1", "null", None),
            (config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V0, "1", '"0"', "0"),
            (config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V0, "1", '""', ""),
            (config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V0, "0", "null", "0"),
        ],
    )
    def test_progress_summary_opt_in_is_launch_scoped(
        self, tmp_path, monkeypatch, revision, inherited, owner, expected
    ):
        flag, marker = CLAUDE_SUMMARIES_FLAG, CLAUDE_SUMMARIES_ORIGINAL
        for key, value in ((flag, inherited), (marker, owner)):
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, value)
        handoff = []
        harness = self.v2_launch_harness(
            tmp_path,
            monkeypatch,
            revision=revision,
            on_handoff=lambda: handoff.append((os.environ.get(flag), os.environ.get(marker))),
        )
        with config.version_scope():
            previous = config.apply_config(agent=AGENT_CLAUDE)
            try:
                if revision is None:
                    assert config.selected_version() == ""
                with pytest.raises(SystemExit):
                    v2.launch_claude(
                        harness["state"],
                        [],
                        binary="claude",
                        user_settings_path=harness["user_settings"],
                        launch_model=None,
                        compose_settings=claude._compose_v2_settings,
                        launch_model_args=claude._launch_model_args,
                        model_name=claude._maybe_add_1m_suffix,
                    )
            finally:
                v2.restore_smart_routing_env(previous)
        launch_env = harness["launch_settings"][0]["env"]
        assert launch_env.get(flag, handoff[0][0]) == expected
        assert os.environ.get(flag) == inherited and os.environ.get(marker) == owner
        if revision == config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1:
            assert launch_env[flag] == "1"
            baseline = json.loads(owner) if owner is not None and inherited == "1" else inherited
            assert launch_env.get(marker) == (None if baseline == "1" else json.dumps(baseline))
        else:
            assert marker not in launch_env and handoff[0][1] is None

    @requires_pty
    @pytest.mark.parametrize(
        ("tool_args", "launch_model"),
        [(["--model", "opus"], None), ([], "opus"), (["-p", "do it"], None)],
        ids=["forwarded-model", "launch-model", "print"],
    )
    def test_pinned_and_print_launches_keep_the_prompt_hook_unrouted(
        self, tmp_path, monkeypatch, tool_args, launch_model
    ):
        """A pinned or headless print launch registers the prompt hook without route options.

        The hook still runs and delivers the standing context, but without the
        launch's routing options it can make no routes:select, and the launch
        waits for none of the prompt route's rates (`route_options` and
        `rate_wait` are both false).
        """
        # A per-prompt-route subagent-only revision, so only the pin or print shape
        # closes the gate (a V2 first-prompt revision keeps the hold's options
        # on pin, which test_pinned_launches_preserve_shipped_revision_behavior
        # covers).
        harness = self.v2_launch_harness(
            tmp_path, monkeypatch, revision=config.SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL
        )
        hook_commands = harness["hook_commands"]
        refresh_prices = harness["refresh_prices"]
        state = harness["state"]
        user_settings = harness["user_settings"]
        monkeypatch.setattr(
            v2,
            "_route_claude_prompt",
            lambda *_args, **_kwargs: v2.routing.RoutingDecision(
                model="system.ai.claude-sonnet-5",
                rationale="Selected for the parser task.",
            ),
        )
        with pytest.raises(SystemExit) as exc:
            v2.launch_claude(
                state,
                tool_args,
                binary="claude",
                user_settings_path=user_settings,
                launch_model=launch_model,
                compose_settings=claude._compose_v2_settings,
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
            )
        assert exc.value.code == 0
        # The hook is registered (it delivers the standing context) but with no
        # routing options, so it can make no routes:select.
        assert hook_commands and all("--host" not in command for command in hook_commands)
        refresh_prices.assert_called_once()
        assert refresh_prices.call_args.kwargs["join_timeout"] is None
        assert refresh_prices.call_args.kwargs["persistent_cache"] is None

    @requires_pty
    def test_a_refused_resolver_launch_notices_once_on_stderr_and_proceeds(
        self, tmp_path, monkeypatch, capsys
    ):
        """The Claude launch carries the resolver refusal notice, and still launches.

        A group-writable resolver under a capable revision is refused: the
        routing calls stay silent under the live TUI, so the launch, which
        runs before the TUI starts, owns the notice — one line on stderr,
        never stdout, and the spawn happens exactly as without it.
        """
        from ucode import config_io
        from ucode.smart_routing import attachment_context

        handoff_notices = []
        harness = self.v2_launch_harness(
            tmp_path,
            monkeypatch,
            revision=config.SUBAGENT_ORCH_V3,
            on_handoff=lambda: handoff_notices.append(capsys.readouterr()),
        )
        monkeypatch.setattr(config_io, "APP_DIR", tmp_path)
        # The installed resolver sits in trusted directories; its own
        # group-writable mode is the one thing the trust rule refuses.
        resolver_directory = tmp_path / "resolver-dir"
        resolver_directory.mkdir()
        resolver = resolver_directory / "resolver.py"
        resolver.write_text("def routing_context(*args, **kwargs):\n    return None\n")
        monkeypatch.setattr(attachment_context, "_user_private_group", lambda _gid: False)
        resolver_directory.chmod(0o700)
        resolver.chmod(0o620)
        monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(resolver_directory))
        hook_commands = harness["hook_commands"]
        state = harness["state"]
        user_settings = harness["user_settings"]
        with pytest.raises(SystemExit) as exc:
            v2.launch_claude(
                state,
                [],
                binary="claude",
                user_settings_path=user_settings,
                launch_model=None,
                compose_settings=claude._compose_v2_settings,
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
            )
        assert exc.value.code == 0
        # The refusal reached the user once, on stderr, before any spawn
        # surface handed Claude its TUI: nothing may print under it.
        assert [handoff.err.count("not in use") for handoff in handoff_notices] == [1]
        assert all(handoff.out == "" for handoff in handoff_notices)
        notice = capsys.readouterr()
        assert notice.err == ""
        assert notice.out == ""
        assert hook_commands

    @pytest.mark.parametrize(
        ("version", "pins_keep_route"),
        [
            (config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0, True),
            (None, True),
            (config.SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL, False),
        ],
        ids=["v0-first-prompt", "no-selector-v2", "per-prompt-route-default"],
    )
    def test_pinned_launches_preserve_shipped_revision_behavior(
        self, monkeypatch, version, pins_keep_route
    ):
        """A pinned or headless launch keeps the per-prompt route off, and only it.

        The launch hold's first-prompt routing — the pre-revision behavior of
        every V2 first-prompt name and a no-selector session — keeps its hook
        route options on pin and print with its existing behavior; the revision-scoped
        per-prompt route is what a pin turns off.
        """
        monkeypatch.delenv(session_env.SESSION_ENV_VAR, raising=False)
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "0")
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
        if version:
            monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, version)
        else:
            monkeypatch.delenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
        for tool_args, launch_model in (
            (["--model", "opus"], None),
            ([], "opus"),
            (["-p", "do it"], None),
        ):
            assert (
                v2._launch_prompt_route("claude", tool_args, launch_model).route_options
                is pins_keep_route
            )
        # Unpinned, the per-prompt-route default routes; the shipped names route via the
        # hold either way.
        assert v2._launch_prompt_route("claude", [], None).route_options is True


class TestSavingsModelServices:
    def test_prices_routable_and_main_models_by_system_ai_name(self):
        services = v2._savings_model_services(
            [
                "system.ai.claude-opus-4-8[1m]",
                "anthropic-aigw-73ea02b2-system.ai.glm-5-2",
                "databricks-claude-sonnet-5",
                "opus",
                None,
            ],
            {
                "env": {
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-5-5",
                    "ANTHROPIC_MODEL": "system.ai.gpt-6.1-sol[1m]",
                    "UNRELATED": "system.ai.not-a-main-model",
                }
            },
        )

        assert services == [
            "system.ai.claude-opus-4-8",
            "system.ai.claude-opus-5-5",
            "system.ai.claude-sonnet-5",
            "system.ai.glm-5-2",
            "system.ai.gpt-6.1-sol",
        ]

    def test_prices_custom_and_mps_sources_by_their_own_names(self):
        services = v2._savings_model_services(
            [
                "team.models.worker",
                "main.bugbash.bedrock_mps.us.anthropic.claude-opus-5-5",
                None,
            ],
            {"env": {"ANTHROPIC_MODEL": "catalog.schema.svc[1m]"}},
        )
        # Like the Codex path, the query endpoint prices custom services and MPS sources
        # (whose model part may contain dots) from their own rates.
        assert services == [
            "catalog.schema.svc",
            "main.bugbash.bedrock_mps.us.anthropic.claude-opus-5-5",
            "team.models.worker",
        ]


class TestV2ModelPickerDiscovery:
    """modelPicker takes priority over gateway model discovery for smart routing."""

    @staticmethod
    def _launch(monkeypatch, tmp_path, *, picker_catalog, provider=None):
        user_settings = tmp_path / "settings.json"
        user_settings.write_text(json.dumps({"model": "opus"}))
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(v2, "CLAUDE_PTY_LOG", tmp_path / "v2.log")
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kwargs: "token")
        monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_args, **_kwargs: ["ug"])
        monkeypatch.setattr(v2, "model_picker_catalog", lambda **_kw: picker_catalog)

        discovery_calls = 0

        def fake_discovery(*_args, provider=None):
            nonlocal discovery_calls
            discovery_calls += 1
            return AnthropicModelCatalog(
                model_ids=["system.ai.claude-opus-4-8"], model_id_to_display_name={}
            )

        monkeypatch.setattr(v2, "list_anthropic_model_catalog", fake_discovery)
        if sys.platform == "win32":
            # Windows launches Claude directly instead of through the PTY wrapper.
            monkeypatch.setattr(
                v2.subprocess, "Popen", lambda *_args, **_kwargs: Mock(wait=lambda: 0)
            )
        else:
            monkeypatch.setattr(claude_pty, "run_claude_pty", lambda _argv, **_kwargs: 0)

        with pytest.raises(SystemExit) as exc:
            v2.launch_claude(
                {"workspace": "https://example.com", "_claude_launch_provider": provider},
                [],
                binary="claude",
                user_settings_path=user_settings,
                launch_model="opus",
                compose_settings=lambda _args: ({}, []),
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
            )
        assert exc.value.code == 0
        return discovery_calls

    @pytest.mark.parametrize(
        ("provider", "model", "expected"),
        [
            (None, "databricks-claude-opus-4-8", "system.ai.claude-opus-4-8"),
            (
                "main.default.anthropic-mps",
                "anthropic.claude-opus-4-8",
                "anthropic.claude-opus-4-8",
            ),
        ],
    )
    def test_startup_validation_gets_the_launch_model_list_and_provider(
        self, tmp_path, monkeypatch, provider, model, expected
    ):
        validation_start = Mock()
        monkeypatch.setattr(v2.route_validation, "start", validation_start)
        monkeypatch.setenv(routing.ROUTER_NAME_ENV_VAR, "chosen-recipe")
        catalog = AnthropicModelCatalog(model_ids=[model], model_id_to_display_name={})

        assert self._launch(monkeypatch, tmp_path, picker_catalog=catalog, provider=provider) == 0

        validation_start.assert_called_once_with(
            "https://example.com",
            "token",
            [(expected, "claude")],
            router_name="chosen-recipe",
            session_controls=Path(os.environ[v2.SESSION_ENV_VAR]),
            file_writes=ANY,
            provider=provider,
        )

    def test_startup_validation_is_skipped_for_omnigent(self, tmp_path, monkeypatch):
        validation_start = Mock()
        monkeypatch.setattr(v2.route_validation, "start", validation_start)
        monkeypatch.setenv(ISAAC_LAUNCH_MODE_ENV_VAR, ISAAC_OMNI_LAUNCH_MODE)
        catalog = AnthropicModelCatalog(model_ids=["m"], model_id_to_display_name={})

        assert self._launch(monkeypatch, tmp_path, picker_catalog=catalog) == 0

        validation_start.assert_not_called()

    def test_model_picker_disables_model_discovery(self, tmp_path, monkeypatch):
        discovery_calls = self._launch(
            monkeypatch,
            tmp_path,
            picker_catalog=AnthropicModelCatalog(
                model_ids=["system.ai.claude-opus-4-8", "system.ai.claude-sonnet-5"],
                model_id_to_display_name={},
            ),
        )
        # The picker supplied the models, so discovery never ran and the launch left
        # gateway model discovery disabled instead of enabling it alongside the picker.
        assert discovery_calls == 0
        assert "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY" not in os.environ
        assert "ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY" not in os.environ

    @pytest.mark.parametrize(
        ("args", "include_user"),
        [
            ([], True),
            (["--setting-sources", "project,local"], False),
        ],
    )
    def test_relayed_uses_only_enabled_user_picker(self, tmp_path, monkeypatch, args, include_user):
        user_settings = tmp_path / "user.json"
        user_settings.write_text(
            json.dumps({"modelPicker": {"options": [{"model": "user-model"}]}})
        )
        monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", user_settings)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "ug.json")
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_a, **_kw: "token")
        monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_a, **_kw: ["ug"])
        discovery = Mock(
            return_value=AnthropicModelCatalog(
                model_ids=["gateway-model"], model_id_to_display_name={}
            )
        )
        monkeypatch.setattr(v2, "list_anthropic_model_catalog", discovery)
        offered = []

        def capture(argv):
            settings_path = Path(argv[argv.index("--settings") + 1])
            settings = json.loads(settings_path.read_text())
            command = settings["pluginConfigs"][v2.CLAUDE_ROUTING_PLUGIN_NAME]["options"][
                "routeCommand"
            ]
            offered.extend(command[i + 1] for i, arg in enumerate(command) if arg == "--model")
            return 0

        if sys.platform == "win32":
            monkeypatch.setattr(
                v2.subprocess, "Popen", lambda argv, **_kwargs: Mock(wait=lambda: capture(argv))
            )
        else:
            monkeypatch.setattr(claude_pty, "run_claude_pty", lambda argv, **_kw: capture(argv))
        with pytest.raises(SystemExit) as exc:
            v2.launch_claude(
                {"workspace": "https://example.com"},
                args,
                binary="claude",
                user_settings_path=user_settings,
                launch_model=None,
                compose_settings=lambda args: ({}, list(args)),
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
                relayed=True,
            )
        assert exc.value.code == 0
        assert offered == ["user-model" if include_user else "gateway-model"]
        assert discovery.call_count == (0 if include_user else 1)

    def test_no_model_picker_enables_model_discovery(self, tmp_path, monkeypatch):
        discovery_calls = self._launch(monkeypatch, tmp_path, picker_catalog=None)
        # Without a picker the router falls back to gateway discovery and enables Claude
        # Code's model-discovery feature for the launch.
        assert discovery_calls == 1
        assert os.environ.get("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY") == "1"
        assert os.environ.get("ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY") == "1"


class TestSubagentRouting:
    def test_offers_gateway_alias_ids_unchanged(self, monkeypatch):
        gateway_alias = "anthropic-aigw-73ea02b2-system.ai.glm-5-2"
        captured = {}
        monkeypatch.setenv("SMART_ROUTER_NAME", "task_v2")

        def fake_select(workspace, token, task, route_options, **kwargs):
            captured["route_options"] = list(route_options)
            captured["router_name"] = kwargs["router_name"]
            return (
                routing.RoutingDecision(model=gateway_alias),
                None,
            )

        monkeypatch.setattr(routing, "select_route", fake_select)
        decision, error = v2.request_claude_routing_decision(
            "https://example.com",
            "secret-token",
            "inspect the parser",
            ["system.ai.claude-opus-4-8", gateway_alias],
        )

        assert error is None
        assert decision.model == gateway_alias
        assert captured == {
            "route_options": [
                ("system.ai.claude-opus-4-8", "claude"),
                (gateway_alias, "claude"),
            ],
            "router_name": "task_v2",
        }

    @pytest.mark.parametrize(
        "assignment",
        [
            {"prompt": "inspect the parser"},
            {"prompt": " \n", "description": "inspect the parser"},
        ],
        ids=["prompt", "blank-prompt-description"],
    )
    def test_routes_agent_prompt_with_initialized_model_menu(
        self, tmp_path, monkeypatch, assignment
    ):
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
        captured = {}
        decisions_path = tmp_path / "decisions.jsonl"
        monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", decisions_path)

        def fake_select(workspace, token, task, route_options, **kwargs):
            captured.update(
                workspace=workspace,
                token=token,
                task=task,
                route_options=list(route_options),
            )
            return (
                routing.RoutingDecision(
                    model="system.ai.claude-opus-4-8",
                ),
                None,
            )

        monkeypatch.setattr(routing, "select_route", fake_select)
        output = v2.route_claude_subagent(
            {
                "tool_name": "Agent",
                "tool_use_id": "inherit-model-call",
                "tool_input": {
                    "subagent_type": "Explore",
                    **assignment,
                    "model": "inherit",
                },
            },
            workspace="https://example.com",
            token="token",
            available_models=[
                "system.ai.claude-opus-4-8",
                "databricks-claude-sonnet-5",
            ],
            audit_decision=True,
        )

        assert captured == {
            "workspace": "https://example.com",
            "token": "token",
            "task": "inspect the parser",
            "route_options": [
                ("system.ai.claude-opus-4-8", "claude"),
                ("system.ai.claude-sonnet-5", "claude"),
            ],
        }
        assert output == {"model": "system.ai.claude-opus-4-8", "rationale": ""}
        decision_record = json.loads(decisions_path.read_text())
        assert decision_record["requested_model"] == "system.ai.claude-opus-4-8"
        assert decision_record["original_model"] == "inherit"
        assert decision_record["original_subagent_type"] == "Explore"
        assert decision_record["tool_use_id"] == "inherit-model-call"

    def test_label_only_agent_keeps_requested_model(self, tmp_path, monkeypatch):
        decisions_path = tmp_path / "decisions.jsonl"
        monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", decisions_path)
        select = Mock()
        monkeypatch.setattr(routing, "select_route", select)
        payload = {
            "tool_name": "Agent",
            "tool_input": {"task_name": "parser", "agent_name": "Explore", "model": "sonnet"},
        }
        original = json.dumps(payload)

        assert (
            v2.route_claude_subagent(
                payload,
                workspace="https://example.com",
                token="token",
                available_models=["system.ai.claude-opus-4-8"],
                audit_decision=True,
            )
            is None
        )
        select.assert_not_called()
        assert json.dumps(payload) == original
        assert not decisions_path.exists()

    def test_named_model_keeps_the_callers_choice(self, tmp_path, monkeypatch):
        decisions_path = tmp_path / "decisions.jsonl"
        monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", decisions_path)

        def unexpected_select(*args, **kwargs):
            pytest.fail("Router must not be consulted for a named model")

        monkeypatch.setattr(routing, "select_route", unexpected_select)
        payload = {
            "tool_name": "Agent",
            "tool_use_id": "named-opus-call",
            "tool_input": {
                "subagent_type": "general-purpose",
                "prompt": "inspect the parser",
                "model": "opus",
            },
        }
        original = json.dumps(payload)

        assert (
            v2.route_claude_subagent(
                payload,
                workspace="https://example.com",
                token="token",
                available_models=["system.ai.claude-opus-4-8"],
                audit_decision=True,
            )
            is None
        )
        assert json.dumps(payload) == original
        assert not decisions_path.exists()

    @pytest.mark.parametrize(
        "model", ["", "inherit", " Inherit ", None], ids=["empty", "inherit", "padded", "absent"]
    )
    def test_blank_or_inherit_model_still_routes(self, tmp_path, monkeypatch, model):
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
        monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
        decision = routing.RoutingDecision(
            model="system.ai.claude-opus-4-8", rationale="Selected by router."
        )
        monkeypatch.setattr(routing, "select_route", lambda *args, **kwargs: (decision, None))
        tool_input = {"subagent_type": "general-purpose", "prompt": "inspect the parser"}
        if model is not None:
            tool_input["model"] = model
        payload = {
            "tool_name": "Agent",
            "tool_use_id": "blank-model-call",
            "tool_input": tool_input,
        }

        output = v2.route_claude_subagent(
            payload,
            workspace="https://example.com",
            token="token",
            available_models=["system.ai.claude-opus-4-8"],
            audit_decision=True,
        )

        assert output["model"] == "system.ai.claude-opus-4-8"
        decision_record = json.loads((tmp_path / "decisions.jsonl").read_text())
        assert decision_record["original_model"] == model

    def test_decision_log_keeps_the_request_menu_and_router(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        decisions_path = tmp_path / "decisions.jsonl"
        monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", decisions_path)
        captured = {}

        def fake_urlopen(request, timeout):
            captured["body"] = json.loads(request.data)
            first_option = captured["body"]["route_options"][0]
            return io.BytesIO(
                json.dumps({"route_selection": [{"route_option": first_option}]}).encode()
            )

        monkeypatch.setattr(routing.urllib.request, "urlopen", fake_urlopen)
        v2.route_claude_subagent(
            {
                "session_id": "s1",
                "tool_name": "Agent",
                "tool_input": {
                    "subagent_type": "Explore",
                    "prompt": "find all Python entry points",
                    "description": "explore the repo",
                },
            },
            workspace="https://example.com",
            token="token",
            available_models=["system.ai.claude-opus-4-8", "system.ai.claude-sonnet-5"],
            audit_decision=True,
        )

        body = captured["body"]
        assert body["route_options"] == [
            {"model": "system.ai.claude-opus-4-8", "harness": "claude"},
            {"model": "system.ai.claude-sonnet-5", "harness": "claude"},
        ]
        assert body["task"] == {"prompt": "find all Python entry points"}
        record = json.loads(decisions_path.read_text())
        assert record["route_options"] == body["route_options"]
        assert record["router_name"] == body["route_selector"]["router_name"]
        assert record["router_name"] == routing.ROUTER_NAME

    def test_legacy_hook_records_routed_effort_without_changing_spawn(self, tmp_path, monkeypatch):
        decisions_path = tmp_path / "decisions.jsonl"
        monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", decisions_path)
        monkeypatch.setattr(
            v2,
            "request_claude_routing_decision",
            lambda *_args, **_kwargs: (
                routing.RoutingDecision(model="system.ai.claude-opus-4-8", reasoning_effort="high"),
                None,
            ),
        )
        output = v2.route_claude_subagent(
            {"tool_name": "Task", "tool_input": {"prompt": "Inspect the parser"}},
            workspace="https://example.com",
            token="token",
            available_models=["system.ai.claude-opus-4-8"],
            audit_decision=True,
            hook_output=True,
        )
        assert "effort" not in output["hookSpecificOutput"]["updatedInput"]
        assert "Effort :" not in output["systemMessage"]
        assert json.loads(decisions_path.read_text())["effort"] == "high"

    def test_legacy_hook_notice_shows_the_unwrapped_gateway_model(self, monkeypatch):
        gateway_model = "anthropic-aigw-77df06ea-system.ai.glm-5-3"
        monkeypatch.setattr(
            v2,
            "request_claude_routing_decision",
            lambda *_args, **_kwargs: (
                routing.RoutingDecision(model=gateway_model),
                None,
            ),
        )

        output = v2.route_claude_subagent(
            {"tool_name": "Task", "tool_input": {"prompt": "Inspect the parser"}},
            workspace="https://example.com",
            token="token",
            available_models=[gateway_model],
            hook_output=True,
        )

        assert "Selected Model : system.ai.glm-5-3 " in output["systemMessage"]

    @pytest.mark.parametrize(
        ("selected_model", "spawn_model"),
        [
            ("system.ai.claude-opus-4-8", "system.ai.claude-opus-4-8"),
            ("system.ai.gpt-5-6-sol", "system.ai.gpt-5-6-sol[1m]"),
            (
                "anthropic-aigw-77df06ea-system.ai.gpt-5-6-sol",
                "anthropic-aigw-77df06ea-system.ai.gpt-5-6-sol[1m]",
            ),
            ("system.ai.gpt-oss-120b", "system.ai.gpt-oss-120b"),
        ],
    )
    def test_returns_routing_details_to_mod_without_writing_files(
        self, tmp_path, monkeypatch, selected_model, spawn_model
    ):
        monkeypatch.setenv(v2.SESSION_ENV_VAR, str(tmp_path / "env.json"))
        monkeypatch.setattr(
            routing,
            "select_route",
            lambda *a, **k: (
                routing.RoutingDecision(
                    model=selected_model,
                    rationale="A focused task with an explicit target",
                ),
                None,
            ),
        )

        output = v2.route_claude_subagent(
            {
                "tool_name": "Agent",
                "tool_input": {"prompt": "inspect the parser", "model": "inherit"},
            },
            workspace="https://example.com",
            token="token",
            available_models=[selected_model, "databricks-claude-sonnet-5"],
        )

        assert output == {
            "model": spawn_model,
            "rationale": "A focused task with an explicit target",
        }
        assert not any(path.is_file() for path in tmp_path.rglob("*"))

    def test_mod_replaces_legacy_pretooluse_hook_and_preserves_user_hooks(self):
        settings = {
            "hooks": {
                "PreToolUse": [
                    {"hooks": [{"command": "user-policy"}]},
                    {"hooks": [{"command": "ug claude-router-hook route-subagent"}]},
                ]
            }
        }

        claude_hooks.sync_smart_routing_hooks(settings, {"workspace": "https://x"}, enabled=True)

        pretooluse = settings["hooks"]["PreToolUse"]
        assert pretooluse[0] == {"hooks": [{"command": "user-policy"}]}
        # The legacy routing hook is gone; the only ucode entry holds subagent polls.
        assert len(pretooluse) == 2
        assert_poll_hold_hook(pretooluse[1])
        assert "session-start" in str(settings["hooks"]["SessionStart"])
        assert "record-subagent" in str(settings["hooks"]["SubagentStart"])

    @pytest.mark.parametrize("orchestrator_enabled", ["0", "1"])
    def test_routed_agent_details_match_executed_agent(
        self, tmp_path, monkeypatch, orchestrator_enabled
    ):
        session_file = tmp_path / "env.json"
        session_file.write_text("{}")
        monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(session_file))
        monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", orchestrator_enabled)
        selected_model = "system.ai.claude-haiku-5-5"
        requested_agent = v2._routed_claude_agent_name("system.ai.glm-5-3-flash")
        routed_agent = v2._routed_claude_agent_name(selected_model)
        # Control only the remote router response; exercise routing and the mod details together.
        monkeypatch.setattr(
            v2,
            "request_claude_routing_decision",
            lambda *_args, **_kwargs: (
                routing.RoutingDecision(model=selected_model),
                None,
            ),
        )
        payload = {
            "session_id": "s1",
            "tool_use_id": "mod-tool",
            "tool_name": "Agent",
            "_legacy_hook_registered": True,
            "tool_input": {
                "description": "Create a proof file",
                "subagent_type": requested_agent,
                "prompt": "Write a small proof file.",
            },
        }

        def route(**kwargs):
            return v2.route_claude_subagent(
                payload,
                workspace="https://example.com",
                token="token",
                available_models=[selected_model, "system.ai.glm-5-3-flash"],
                **kwargs,
            )

        output = route()
        assert output == {"model": selected_model, "rationale": ""}
        assert requested_agent not in json.dumps(output)

        # Hooks persisted by earlier UG versions keep their PreToolUse response and notice.
        if orchestrator_enabled == "0":
            payload["tool_use_id"] = "independent-legacy-tool"
        legacy = route(hook_output=True)
        if orchestrator_enabled == "1":
            # Roles-only registration: the mod applies the model at spawn, so the legacy
            # hook leaves the call alone instead of writing a schema-invalid model id.
            assert legacy is None
            return
        hook = legacy["hookSpecificOutput"]
        assert hook["permissionDecision"] == "allow"
        for notice in (legacy["systemMessage"], hook["permissionDecisionReason"]):
            assert "[orchestrator on]" not in notice
        assert hook["updatedInput"] == {
            **payload["tool_input"],
            "subagent_type": routed_agent,
        }
        for notice in (legacy["systemMessage"], hook["permissionDecisionReason"]):
            assert f"Subagent:{routed_agent}" in "".join(notice.split())
            assert requested_agent not in notice

    @pytest.mark.parametrize("orchestration", ["0", "1"])
    def test_native_plugin_offers_roles_without_model_specific_agent_types(
        self, tmp_path, monkeypatch, orchestration
    ):
        monkeypatch.delenv(v2.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, orchestration)
        v2._write_routed_claude_plugin(tmp_path)

        agents = list((tmp_path / "agents").glob("*.md"))
        assert not any(agent.stem.startswith("ucode-route-") for agent in agents)
        assert {agent.stem for agent in agents} == (
            {"worker", "reviewer", "explorer", "researcher", "tester"}
            if orchestration == "1"
            else set()
        )
        assert (tmp_path / "hooks/subagent-routing.ts").is_file()

    def test_writes_routed_agents_as_launch_scoped_plugin(self, tmp_path):
        plugin_dir = tmp_path / "routing-plugin"
        models = ["databricks-claude-opus-4-8", "system.ai.glm-5-3", "system.ai.gpt-5-6-sol"]

        v2._write_routed_claude_plugin(plugin_dir, models)

        manifest = json.loads((plugin_dir / ".claude-plugin" / "plugin.json").read_text())
        assert manifest["name"] == "ug-smart-router"
        assert _plugin_agent_models(plugin_dir) == {
            "system.ai.claude-opus-4-8",
            "system.ai.glm-5-3",
            "system.ai.gpt-5-6-sol[1m]",
        }
        for model in models:
            slug = v2._routed_claude_agent_slug(model)
            agent = (plugin_dir / "agents" / f"{slug}.md").read_text()
            assert f"name: {json.dumps(slug)}" in agent
            assert v2.CLAUDE_ROUTED_AGENT_PROMPT in agent
            assert v2._routed_claude_agent_name(model) == f"{manifest['name']}:{slug}"

    def test_leaves_non_claude_custom_agent_model_unchanged(self):
        definitions = v2._routed_claude_agent_definitions(["catalog.schema.gpt-5"])

        assert next(iter(definitions.values()))["model"] == "catalog.schema.gpt-5"

    def test_maps_gateway_claude_ids_to_known_model_metadata(self):
        assert v2._claude_model_overrides(
            [
                "system.ai.claude-opus-4-8",
                "databricks-claude-sonnet-5",
                "catalog.schema.gpt-5",
            ]
        ) == {
            "claude-opus-4-8": "system.ai.claude-opus-4-8",
            "claude-sonnet-5": "system.ai.claude-sonnet-5",
        }

    def test_model_switch_lock_serializes_routed_sessions(self, tmp_path, monkeypatch):
        user_settings = tmp_path / "settings.json"
        user_settings.write_text(json.dumps({"model": "haiku"}))
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        first = v2._ClaudeModelSettingGuard(user_settings)
        second = v2._ClaudeModelSettingGuard(user_settings)
        captured: list[str] = []

        first.begin("system.ai.claude-opus-4-8")
        user_settings.write_text(json.dumps({"model": "system.ai.claude-opus-4-8"}))

        def run_second() -> None:
            second.begin("system.ai.claude-sonnet-5")
            captured.append(json.loads(user_settings.read_text())["model"])
            second.restore()

        thread = threading.Thread(target=run_second)
        thread.start()
        first.restore()
        thread.join(timeout=5)

        assert not thread.is_alive()
        assert captured == ["haiku"]
        assert json.loads(user_settings.read_text()) == {"model": "haiku"}


@requires_pty
class TestPtyFlow:
    def test_does_not_launch_when_socket_startup_fails(self, tmp_path, monkeypatch):
        class StoppedThread:
            @staticmethod
            def is_alive():
                return False

        monkeypatch.setattr(
            claude_pty,
            "serve_first_prompt_socket",
            lambda *_args, **_kwargs: StoppedThread(),
        )
        monkeypatch.setattr(
            claude_pty.pty,
            "fork",
            lambda: pytest.fail("Claude must not launch without the routing socket"),
        )

        with pytest.raises(v2.ClaudeRoutingSetupError, match="prompt-routing socket"):
            claude_pty.run_claude_pty(
                ["claude"],
                route_prompt=lambda _prompt, _session_id=None, _deadline=None: (
                    claude_pty.FirstPromptRoute(
                        model="sonnet", display_model="sonnet", rationale=""
                    )
                ),
                socket_path=tmp_path / "missing.sock",
            )

    def test_direct_switch_restore_and_replay(self, tmp_path):
        fake_claude = tmp_path / "fake_claude.py"
        capture = tmp_path / "capture.json"
        restored = tmp_path / "restored"
        socket_path = tmp_path / "first.sock"
        fake_claude.write_text(
            """
import json
import os
import socket
import sys
import tty
from pathlib import Path

socket_path = sys.argv[1]
capture_path = Path(sys.argv[2])
restored_path = Path(sys.argv[3])
client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
client.connect(socket_path)
client.sendall((json.dumps({
    "method": "route_first_prompt",
    "prompt": "fix\\nthe parser",
    "session_id": "s1",
}) + "\\n").encode())
response = client.makefile("rb").readline()
client.close()
assert json.loads(response)["action"] == "block"
print("Smart Routing blocked the prompt", flush=True)
tty.setraw(0)

def read_until(suffix):
    data = b""
    while not data.endswith(suffix):
        data += os.read(0, 1)
    return data

model_command = read_until(b"\\r")
print("Set model to system.ai.claude-sonnet-5", flush=True)
replayed = read_until(b"\\x1b[201~\\r")
capture_path.write_text(json.dumps({
    "command": model_command.decode(),
    "replayed": replayed.decode(),
    "restored_before_replay": restored_path.exists(),
}))
""".lstrip()
        )
        result = claude_pty.run_claude_pty(
            [
                sys.executable,
                str(fake_claude),
                str(socket_path),
                str(capture),
                str(restored),
            ],
            route_prompt=lambda _prompt, _session_id=None, _deadline=None: (
                claude_pty.FirstPromptRoute(
                    model="system.ai.claude-sonnet-5",
                    display_model="system.ai.claude-sonnet-5",
                    rationale="",
                )
            ),
            socket_path=socket_path,
            restore_model_setting=lambda: restored.write_text("restored"),
        )

        assert result == 0
        captured = json.loads(capture.read_text())
        # Claude Code 2.1.295+ keeps the blocked prompt in the input box, so both
        # writes start with Ctrl-U presses that clear it.
        for key, payload in (
            ("command", "/model system.ai.claude-sonnet-5\r"),
            ("replayed", "\x1b[200~fix\nthe parser\x1b[201~\r"),
        ):
            written = captured[key]
            assert written.endswith(payload)
            clear = written[: -len(payload)]
            assert clear and set(clear) == {"\x15"}, f"{key} must start with Ctrl-U presses"
        assert captured["restored_before_replay"] is True


class TestV2HeadlessClaude:
    """Print-mode launches route the prompt before launch instead of through the PTY."""

    @staticmethod
    def _launch(monkeypatch, tmp_path, tool_args, *, stdin=None, route=None, exit_code=0):
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(v2, "APP_DIR", tmp_path)
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kwargs: "token")
        monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_args, **_kwargs: ["ug"])
        monkeypatch.setattr(v2, "model_picker_catalog", lambda **_kw: None)
        monkeypatch.setattr(
            v2,
            "list_anthropic_model_catalog",
            lambda *_args, provider=None: AnthropicModelCatalog(
                model_ids=["system.ai.claude-opus-4-8", "system.ai.claude-sonnet-5"],
                model_id_to_display_name={"system.ai.claude-sonnet-5": "Claude Sonnet 5"},
            ),
        )
        prompts: list[str] = []

        def fake_route(_state, _token, prompt, _model_ids, *, deadline=None):
            prompts.append(prompt)
            if route is not None:
                return route()
            return v2.routing.RoutingDecision(model="system.ai.claude-sonnet-5", rationale="parser")

        monkeypatch.setattr(v2, "_route_claude_prompt", fake_route)
        if sys.platform != "win32":
            monkeypatch.setattr(
                claude_pty, "run_claude_pty", Mock(side_effect=AssertionError("PTY used"))
            )
        monkeypatch.setattr(
            v2.sys,
            "stdin",
            Mock(isatty=lambda: stdin is None, buffer=Mock(read=lambda: stdin or b"")),
        )
        launched: dict = {}

        class FakeProc:
            def __init__(self, argv, **kwargs):
                launched["argv"] = argv
                # The child's inherited env, so direct launches can prove no
                # launch-scoped default leaked into them.
                launched["env"] = dict(os.environ)
                launched["settings"] = json.loads(
                    Path(argv[argv.index("--settings") + 1]).read_text()
                )
                launched["stdin_bytes"] = b""
                self.stdin = (
                    Mock(write=lambda data: launched.update(stdin_bytes=data))
                    if kwargs.get("stdin") is not None
                    else None
                )

            def wait(self):
                return 0

        monkeypatch.setattr(v2.subprocess, "Popen", FakeProc)
        with pytest.raises(SystemExit) as exc:
            v2.launch_claude(
                {"workspace": "https://example.com"},
                tool_args,
                binary="claude",
                user_settings_path=tmp_path / "settings.json",
                launch_model=None,
                compose_settings=lambda args: ({}, list(args)),
                launch_model_args=claude._launch_model_args,
                model_name=claude._maybe_add_1m_suffix,
            )
        assert exc.value.code == exit_code
        return launched, prompts

    def test_stdin_prompt_is_routed_and_passed_to_claude(self, tmp_path, monkeypatch):
        launched, prompts = self._launch(
            monkeypatch, tmp_path, ["-p", "--output-format", "json"], stdin=b"fix the parser\n"
        )

        assert prompts == ["fix the parser"]
        argv = launched["argv"]
        assert argv[argv.index("--model") + 1] == "system.ai.claude-sonnet-5[1m]"
        assert launched["stdin_bytes"] == b"fix the parser\n"
        # Subagents still route; the PTY's first-prompt hook isn't installed.
        assert launched["settings"]["env"][v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR] == "1"
        assert v2.FIRST_PROMPT_SOCKET_ENV not in launched["settings"]["env"]

    def test_prompt_argument_is_routed_without_reading_stdin(self, tmp_path, monkeypatch):
        launched, prompts = self._launch(
            monkeypatch, tmp_path, ["-p", "fix the parser", "--output-format", "json"]
        )

        assert prompts == ["fix the parser"]
        argv = launched["argv"]
        assert argv[argv.index("--model") + 1] == "system.ai.claude-sonnet-5[1m]"
        assert argv[-4:] == ["-p", "fix the parser", "--output-format", "json"]

    def test_explicit_model_skips_routing(self, tmp_path, monkeypatch):
        launched, prompts = self._launch(
            monkeypatch, tmp_path, ["-p", "fix the parser", "--model", "opus"]
        )

        assert prompts == []
        assert launched["argv"].count("--model") == 1

    def test_router_failure_launches_on_claude_default(self, tmp_path, monkeypatch, capsys, caplog):
        caplog.set_level("DEBUG", logger="ucode.smart_routing.v2")

        def fail():
            raise RuntimeError("router timed out")

        launched, prompts = self._launch(
            monkeypatch, tmp_path, ["-p", "fix the parser"], route=fail
        )

        assert prompts == ["fix the parser"]
        assert "--model" not in launched["argv"]
        output = capsys.readouterr()
        assert "router timed out" not in output.out + output.err
        assert "router timed out" in caplog.text

    @pytest.mark.parametrize("orchestrator_enabled", ["0", "1"])
    def test_answer_delivery_handles_only_orchestrated_print_launches(
        self, tmp_path, monkeypatch, orchestrator_enabled
    ):
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, orchestrator_enabled)
        delivery = Mock(return_value=7)
        monkeypatch.setattr(v2.claude_answer_delivery, "run", delivery)

        launched, _ = self._launch(
            monkeypatch,
            tmp_path,
            ["-p", "--output-format", "json"],
            stdin=b"fix the parser\n",
            exit_code=7 if orchestrator_enabled == "1" else 0,
        )

        if orchestrator_enabled == "1":
            delivery.assert_called_once()
            argv = delivery.call_args.args[0]
            assert "argv" not in launched
            assert argv[argv.index("--model") + 1] == "system.ai.claude-sonnet-5[1m]"
            assert delivery.call_args.kwargs["stdin_prompt"] == b"fix the parser\n"
            assert str(delivery.call_args.kwargs["session_path"]).startswith(str(tmp_path))
        else:
            delivery.assert_not_called()
            assert launched["stdin_bytes"] == b"fix the parser\n"

    def test_interactive_orchestrated_launch_skips_answer_delivery(self, tmp_path, monkeypatch):
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "1")
        # Subagent-only routing keeps the interactive prompt off the first-prompt PTY path.
        monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
        delivery = Mock(side_effect=AssertionError("answer delivery used outside print mode"))
        monkeypatch.setattr(v2.claude_answer_delivery, "run", delivery)

        launched, _ = self._launch(monkeypatch, tmp_path, ["fix the parser"])

        delivery.assert_not_called()
        assert launched["argv"][-1] == "fix the parser"

    @pytest.mark.parametrize(
        ("tool_args", "orchestrator_enabled", "expected"),
        [
            (["-p", "fix the parser"], "1", "300000"),
            (["-p", "fix the parser"], "0", None),
            (["fix the parser"], "1", None),
        ],
        ids=["print-orchestrated", "print-unorchestrated", "interactive-orchestrated"],
    )
    def test_headless_wait_env_follows_the_delivery_launch(
        self, tmp_path, monkeypatch, tool_args, orchestrator_enabled, expected
    ):
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, orchestrator_enabled)
        # Subagent-only routing keeps the interactive prompt off the first-prompt PTY path.
        monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
        captured: dict = {}

        def delivery(argv, *, session_path, stdin_prompt):
            captured["wait_env"] = os.environ.get(v2.UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_ENV_VAR)
            return 7

        monkeypatch.setattr(v2.claude_answer_delivery, "run", delivery)
        launched, _ = self._launch(
            monkeypatch,
            tmp_path,
            tool_args,
            exit_code=7 if expected == "300000" else 0,
        )
        assert captured.get("wait_env") == expected
        assert os.environ.get(v2.UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_ENV_VAR) is None
        # The direct path proves no default reached the launched process either.
        if expected is None:
            assert v2.UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_ENV_VAR not in launched["env"]

    def test_explicit_headless_wait_setting_wins_over_the_default(self, tmp_path, monkeypatch):
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "1")
        monkeypatch.setenv(v2.UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_ENV_VAR, "0")
        captured: dict = {}

        def delivery(argv, *, session_path, stdin_prompt):
            captured["wait_env"] = os.environ.get(v2.UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_ENV_VAR)
            return 7

        monkeypatch.setattr(v2.claude_answer_delivery, "run", delivery)
        self._launch(monkeypatch, tmp_path, ["-p", "fix the parser"], exit_code=7)
        assert captured["wait_env"] == "0"


def test_routing_hook_command_keeps_posix_quoting_on_windows(monkeypatch):
    """Claude Code runs hooks through Git Bash on Windows, which strips unquoted backslashes."""
    from ucode.os_compatibility import subprocess_cross_os
    from ucode.smart_routing import claude_hooks

    monkeypatch.setattr(subprocess_cross_os.platform, "system", lambda: "Windows")
    hook = claude_hooks._routing_command_hook([r"C:\Users\me\.local\bin\ug.EXE", "route-subagent"])
    assert hook["command"] == r"'C:\Users\me\.local\bin\ug.EXE' route-subagent"


@pytest.mark.parametrize(
    "rates",
    [
        [],
        [
            {
                "model_service": "system.ai.opus",
                "costs": [
                    {
                        "unit": "DBU",
                        "token_costs": [
                            {"token_type": "TOKEN_TYPE_INPUT", "cost": "5"},
                        ],
                    }
                ],
            }
        ],
        [
            {
                "model_service": "system.ai.opus",
                "costs": [
                    {
                        "unit": "USD",
                        "token_costs": [
                            {"token_type": "TOKEN_TYPE_INPUT", "cost": "NaN"},
                        ],
                    }
                ],
            }
        ],
    ],
    ids=["no-longer-visible", "no-usd-group", "unusable-rate"],
)
def test_savings_refresh_removes_unpriced_models(tmp_path, monkeypatch, rates):
    path = tmp_path / "prices.json"
    old = pricing.ModelPrice(input=Decimal("5"))
    pricing.write_price_cache(path, {"system.ai.opus": old, "system.ai.other": old})
    # Only the HTTP boundary is controlled; exercise the real parser and locked cache update.
    monkeypatch.setattr(v2, "fetch_endpoint_rates", lambda *_, **__: (rates, None))

    v2._refresh_savings_prices("workspace.example", "test-token", ["system.ai.opus"], path)

    assert pricing.read_price_cache(path) == {"other": old}


@pytest.mark.parametrize(
    "failure",
    [
        "http",
        "network",
        "exception",
        "malformed-rates",
        "non-object-rate",
        "unidentified-rate",
        "mixed-rates",
    ],
)
@pytest.mark.parametrize("cached", [False, True], ids=["cold-cache", "prior-cache"])
def test_savings_refresh_failure_preserves_cache_and_reports_fallback(
    tmp_path, monkeypatch, metrics_recorder, failure, cached
):
    path = tmp_path / "prices.json"
    selected_workspace = "https://shared.cloud.databricks.com?w=111"
    workspace.activate("https://shared.cloud.databricks.com", "111")
    if cached:
        pricing.write_price_cache(path, {"opus": pricing.ModelPrice(input=Decimal("5"))})
    before = path.read_bytes() if cached else None

    def open_request(request, timeout):
        assert request.full_url == (
            "https://shared.cloud.databricks.com/api/ai-gateway/v2/endpoint-rates:queryEndpointRates"
        )
        headers = {key.lower(): value for key, value in request.header_items()}
        assert headers["x-databricks-workspace-id"] == "111"
        assert headers["x-databricks-org-id"] == "111"
        if failure == "http":
            raise databricks.urllib_error.HTTPError(
                request.full_url, 404, "private response detail", {}, None
            )
        if failure == "network":
            raise OSError("private transport detail")
        if failure == "exception":
            raise ValueError("private unexpected error")
        rates = {
            "malformed-rates": None,
            "non-object-rate": ["x"],
            "unidentified-rate": [{}],
            "mixed-rates": [{"model_source": "system.ai.opus"}, {}],
        }[failure]
        return nullcontext(
            Mock(
                status=200,
                headers={},
                read=lambda: json.dumps({"endpoint_rates": rates}).encode(),
            )
        )

    # Control the transport boundary so either HTTP backend exercises refresh and telemetry.
    monkeypatch.setattr(databricks, "_http_open", open_request)
    v2._refresh_savings_prices(selected_workspace, "test-token", ["system.ai.opus"], path)

    assert (path.read_bytes() if path.exists() else None) == before
    # Startup validation can also publish HTTP observations to this process-wide recorder.
    [(duration, http_labels)] = [
        observation
        for observation in metric_observations(metrics_recorder, metrics.HTTP_REQUEST_DURATION_MS)
        if observation[1]["api_operation"] == "endpoint_rates_query"
    ]
    assert duration >= 0
    assert http_labels["api_operation"] == "endpoint_rates_query"
    assert http_labels["http_method"] == "POST"
    assert http_labels["attempt"] == 1
    if failure not in {"network", "exception"}:
        assert http_labels["http_status_code"] == (404 if failure == "http" else 200)
    else:
        assert "http_status_code" not in http_labels
    [(count, labels)] = [
        observation
        for observation in metric_observations(metrics_recorder, metrics.UG_CLI_ERROR)
        if observation[1]["operation"] == "savings_price_refresh"
    ]
    assert count == 1
    assert [
        target
        for target, metric, _value, attrs in metrics_recorder.pending
        if metric == metrics.UG_CLI_ERROR and attrs.get("operation") == "savings_price_refresh"
    ] == [selected_workspace]
    assert labels["continued_with_fallback"] is True
    assert "private" not in json.dumps(list(metrics_recorder.pending))
    assert "test-token" not in json.dumps(list(metrics_recorder.pending))


@pytest.mark.parametrize("failure_at", ["construction", "start"])
def test_optional_savings_worker_failure_preserves_launch(
    tmp_path, monkeypatch, metrics_recorder, failure_at
):
    path = tmp_path / "prices.json"
    pricing.write_price_cache(path, {"opus": pricing.ModelPrice(input=Decimal("5"))})
    before = path.read_bytes()

    # Fail the OS thread boundary without starting a worker or contacting the rates API.
    class UnavailableThread:
        def __init__(self, **_kwargs):
            if failure_at == "construction":
                raise RuntimeError("thread construction unavailable")

        def start(self):
            raise RuntimeError("thread start unavailable")

    monkeypatch.setattr(v2.threading, "Thread", UnavailableThread)

    v2._start_savings_price_refresh("workspace.example", "test-token", ["system.ai.opus"], path)

    assert path.read_bytes() == before
    [(count, labels)] = metric_observations(metrics_recorder, metrics.UG_CLI_ERROR)
    assert count == 1
    assert labels["operation"] == "savings_price_refresh"
    assert labels["continued_with_fallback"] is True
    assert "test-token" not in json.dumps(list(metrics_recorder.pending))


def test_savings_refresh_success_is_not_an_error(tmp_path, monkeypatch, metrics_recorder):
    path = tmp_path / "prices.json"
    monkeypatch.setattr(
        v2,
        "fetch_endpoint_rates",
        lambda *_, **__: (
            [
                {
                    "model_service": "system.ai.opus",
                    "costs": [
                        {
                            "unit": "USD",
                            "token_costs": [
                                {"token_type": "TOKEN_TYPE_INPUT", "cost": "7"},
                            ],
                        }
                    ],
                }
            ],
            None,
        ),
    )

    v2._refresh_savings_prices("workspace.example", "test-token", ["system.ai.opus"], path)

    assert pricing.read_price_cache(path) == {"opus": pricing.ModelPrice(input=Decimal("7"))}
    assert metric_observations(metrics_recorder, metrics.UG_CLI_ERROR) == []


@pytest.mark.parametrize("existing_cache", [False, True])
def test_savings_refresh_without_models_preserves_cache(tmp_path, metrics_recorder, existing_cache):
    path = tmp_path / "prices.json"
    if existing_cache:
        pricing.write_price_cache(path, {"opus": pricing.ModelPrice(input=Decimal("5"))})
    before = path.read_bytes() if existing_cache else None

    v2._refresh_savings_prices("workspace.example", "test-token", [], path)

    assert (path.read_bytes() if path.exists() else None) == before
    assert metric_observations(metrics_recorder, metrics.UG_CLI_ERROR) == []


def test_late_savings_prices_do_not_recreate_an_exited_launch(
    tmp_path, monkeypatch, metrics_recorder
):
    launch = tmp_path / "launch"
    launch.mkdir()
    path = pricing.price_cache_path(launch, "workspace.example")

    def delayed_rates(*_args, **_kwargs):
        launch.rmdir()
        return [], None

    # The HTTP response completes after TemporaryDirectory has removed the launch files.
    monkeypatch.setattr(v2, "fetch_endpoint_rates", delayed_rates)
    v2._refresh_savings_prices("workspace.example", "test-token", ["system.ai.opus"], path)
    assert not launch.exists()
    errors = metric_observations(metrics_recorder, metrics.UG_CLI_ERROR)
    assert any(labels["operation"] == "savings_price_refresh" for _, labels in errors)


def test_launch_closes_price_publication_without_waiting_for_the_response(tmp_path, monkeypatch):
    writer = session_env.SessionFileWrites()
    started, release = threading.Event(), threading.Event()
    path = tmp_path / "prices.json"

    def rates(*_args, **_kwargs):
        started.set()
        assert release.wait(5)
        return [], None

    monkeypatch.setattr(v2, "fetch_endpoint_rates", rates)
    worker = threading.Thread(
        target=v2._refresh_savings_prices,
        args=("https://workspace.example", "test-token", ["system.ai.opus"], path, writer),
    )
    worker.start()
    try:
        assert started.wait(5)
        writer.close()
        assert worker.is_alive()
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert not path.exists()


def test_failed_refresh_does_not_repeat_gateway_discovery(monkeypatch, tmp_path):
    monkeypatch.setattr(v2, "model_picker_catalog", lambda **kwargs: None)
    monkeypatch.setattr(v2, "launch_token", lambda *_args: "token")
    fetch = Mock()
    monkeypatch.setattr(v2, "list_anthropic_model_catalog", fetch)
    failed_catalog = AnthropicModelCatalog(
        model_ids=[], model_id_to_display_name={}, error_msg="refresh deadline exceeded"
    )
    with pytest.raises(v2.ClaudeRoutingSetupError, match="refresh deadline exceeded"):
        v2.launch_claude(
            {"workspace": "https://example.com"},
            [],
            binary="claude",
            user_settings_path=tmp_path / "settings.json",
            launch_model=None,
            compose_settings=lambda args: ({}, args),
            launch_model_args=claude._launch_model_args,
            model_name=claude._maybe_add_1m_suffix,
            discovery_catalog=failed_catalog,
        )
    fetch.assert_not_called()


_INSTALLED_SKILL = "example-skill"


def _skill_call(skill: str) -> dict:
    return {
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": skill}}]},
    }


def _invoked_skills(*skills: tuple[str, str]) -> dict:
    return {
        "type": "attachment",
        "attachment": {
            "type": "invoked_skills",
            "skills": [{"name": name, "path": path} for name, path in skills],
        },
    }


def _slash_invocation(name: str, path: str) -> dict:
    # The user message a slash command writes, carrying the invokedSkill metadata.
    return {
        "type": "user",
        "isMeta": True,
        "message": {"role": "user", "content": f"/{name}"},
        "invokedSkill": {"name": name, "path": path},
    }


def _slash_command(name: str, *, skill: bool = True) -> tuple[dict, ...]:
    # The entries a slash command writes when Claude Code omits invokedSkill; a skill's body
    # names its base directory, a plain command's body does not.
    command = _user_line(
        f"<command-message>{name}</command-message>\n<command-name>/{name}</command-name>"
    )
    body = f"Base directory for this skill: /skills/{name}\n\n# body" if skill else "# body"
    return command, {"type": "user", "isMeta": True, "message": {"role": "user", "content": body}}


def _user_line(text: str) -> dict:
    return {"type": "user", "message": {"role": "user", "content": text}}


def _write_lines(path: Path, *entries: object) -> Path:
    path.write_text(
        "".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8", newline="\n"
    )
    return path


@pytest.fixture
def skill_session(tmp_path, monkeypatch):
    """A smart-routed session with an isolated home that holds one user skill."""
    home = tmp_path / "home"
    (home / ".claude" / "skills" / _INSTALLED_SKILL).mkdir(parents=True)
    (home / ".claude" / "skills" / _INSTALLED_SKILL / "SKILL.md").write_text("# skill\n")
    monkeypatch.setenv("HOME", str(home))
    # Windows resolves Path.home() from USERPROFILE, so the fixture must isolate both.
    monkeypatch.setenv("USERPROFILE", str(home))
    # A configured Claude directory takes precedence over HOME.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    controls = tmp_path / "session" / "env.json"
    controls.parent.mkdir()
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.setattr(orchestrator, "enabled", lambda *args, **kwargs: True)
    return tmp_path


def _prompt_payload(transcript: Path, **extra) -> dict:
    return {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s1",
        "cwd": str(transcript.parent),
        "transcript_path": str(transcript),
        "prompt": "continue",
        **extra,
    }


def _context(payload: dict) -> str:
    context = orchestrator.hook_output(payload, agent=AGENT_CLAUDE)["hookSpecificOutput"][
        "additionalContext"
    ]
    # The leading id line only marks the copy for deduplication; these tests compare the text.
    return orchestrator.strip_context_id(context)


def _compact_payload(transcript: Path, **extra) -> dict:
    """The standing context rides the compact SessionStart event."""
    return {
        "hook_event_name": "SessionStart",
        "source": "compact",
        "session_id": "s1",
        "cwd": str(transcript.parent),
        "transcript_path": str(transcript),
        **extra,
    }


def _todays_context() -> str:
    return (
        claude_answer_delivery.UNAVAILABLE_CONTEXT
        + "\n\n"
        + orchestrator.active_context(AGENT_CLAUDE)
    )


def _skill_context() -> str:
    return (
        claude_answer_delivery.UNAVAILABLE_CONTEXT + "\n\n" + orchestrator.INSTALLED_SKILL_CONTEXT
    )


class TestInstalledSkillYield:
    def test_no_skill_keeps_todays_context_byte_identical(self, skill_session):
        transcript = _write_lines(skill_session / "t.jsonl", _user_line("hi"))
        assert _context(_prompt_payload(transcript)) == _todays_context()
        assert _context(_compact_payload(transcript)) == _todays_context()

    def test_skill_tool_use_supersedes_the_workflow(self, skill_session):
        transcript = _write_lines(skill_session / "t.jsonl", _skill_call(_INSTALLED_SKILL))
        assert _context(_prompt_payload(transcript)) == _skill_context()
        assert _context(_compact_payload(transcript)) == _skill_context()

    def test_invoked_skills_attachment_after_compaction_supersedes(self, skill_session):
        transcript = _write_lines(
            skill_session / "t.jsonl",
            _invoked_skills((_INSTALLED_SKILL, f"userSettings:{_INSTALLED_SKILL}")),
        )
        payload = {
            "hook_event_name": "SessionStart",
            "source": "compact",
            "session_id": "s1",
            "cwd": str(skill_session),
            "transcript_path": str(transcript),
        }
        assert _context(payload) == _skill_context()

    def test_builtin_skills_do_not_count(self, skill_session):
        transcript = _write_lines(
            skill_session / "t.jsonl",
            _invoked_skills(("claude-api", "bundled:claude-api")),
            _skill_call("dataviz"),
        )
        assert _context(_prompt_payload(transcript)) == _todays_context()
        assert _context(_compact_payload(transcript)) == _todays_context()

    def test_ug_own_skills_do_not_count(self, skill_session):
        transcript = _write_lines(
            skill_session / "t.jsonl",
            _skill_call("smart-router-orchestrator"),
            _skill_call("ug-smart-router:sonnet"),
            _invoked_skills(("smart-router", "userSettings:smart-router")),
        )
        assert _context(_prompt_payload(transcript)) == _todays_context()
        assert _context(_compact_payload(transcript)) == _todays_context()

    @pytest.mark.parametrize("kind", ["missing", "directory", "malformed"])
    def test_unreadable_or_malformed_transcript_fails_open(self, skill_session, kind):
        if kind == "missing":
            transcript = skill_session / "absent.jsonl"
        elif kind == "directory":
            transcript = skill_session / "as-directory.jsonl"
            transcript.mkdir()
        else:
            transcript = skill_session / "t.jsonl"
            transcript.write_text("{not json\n" + json.dumps(_user_line("hi")) + "\n")
        assert _context(_prompt_payload(transcript)) == _todays_context()
        assert _context(_compact_payload(transcript)) == _todays_context()

    def test_incremental_scan_reads_only_appended_bytes(self, skill_session, monkeypatch):
        transcript = skill_session / "large.jsonl"
        filler = json.dumps(_user_line("x" * 1000)) + "\n"
        with transcript.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(filler * 1000)
        size = transcript.stat().st_size
        payload = _prompt_payload(transcript)
        read_sizes: list[int] = []
        original = orchestrator._complete_lines

        def counting(path, start):
            for line in original(path, start):
                read_sizes.append(len(line))
                yield line

        monkeypatch.setattr(orchestrator, "_complete_lines", counting)

        assert orchestrator.installed_skill_active(payload) is False
        assert sum(read_sizes) == size

        appended = json.dumps(_user_line("more")) + "\n" + json.dumps(_skill_call(_INSTALLED_SKILL))
        appended += "\n"
        with transcript.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(appended)
        read_sizes.clear()
        assert orchestrator.installed_skill_active(payload) is True
        assert sum(read_sizes) == len(appended.encode())

        read_sizes.clear()
        assert orchestrator.installed_skill_active(payload) is True
        assert read_sizes == []

    def test_mid_turn_skill_steps_aside_before_the_next_ug_spawn(self, skill_session, monkeypatch):
        # A skill the root invokes mid-turn must tell it the workflow stepped aside before
        # its next ug-smart-router spawn is refused, not only at the next prompt.
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
        settings = {}
        orchestrator.sync_hooks(settings, agent=AGENT_CLAUDE)
        (group,) = settings["hooks"]["PostToolUse"]
        assert re.fullmatch(group["matcher"], "Skill")

        transcript = _write_lines(
            skill_session / "t.jsonl", _user_line("benchmark it"), _skill_call(_INSTALLED_SKILL)
        )
        base = {"session_id": "s1", "cwd": str(skill_session), "transcript_path": str(transcript)}
        skill_done = {
            **base,
            "hook_event_name": "PostToolUse",
            "tool_name": "Skill",
            "tool_input": {"skill": _INSTALLED_SKILL},
        }
        output = orchestrator.hook_output(skill_done, agent=AGENT_CLAUDE)
        assert output["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
        assert _context(skill_done) == _skill_context()
        # The context names the refusal the next spawn would meet, so the root avoids it.
        assert "ug-smart-router:* agents are refused" in _skill_context()

        spawn = {
            **base,
            "hook_event_name": "PreToolUse",
            "tool_name": "Agent",
            "tool_input": {"subagent_type": "ug-smart-router:explorer", "prompt": "map it"},
        }
        refusal = v2.installed_skill_refusal(spawn, hook_output=True)
        assert refusal["hookSpecificOutput"]["permissionDecision"] == "deny"

        for skill in ("dataviz", "smart-router-orchestrator"):
            other = {**skill_done, "tool_input": {"skill": skill}}
            assert orchestrator.hook_output(other, agent=AGENT_CLAUDE) is None

    def test_repeated_skill_load_delivers_the_context_once(self, skill_session, monkeypatch):
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
        path = skill_session / "t.jsonl"
        transcript = _write_lines(path, _user_line("benchmark it"), _skill_call(_INSTALLED_SKILL))
        skill_done = {
            "session_id": "s1",
            "cwd": str(skill_session),
            "transcript_path": str(transcript),
            "hook_event_name": "PostToolUse",
            "tool_name": "Skill",
            "tool_input": {"skill": _INSTALLED_SKILL},
        }
        first = orchestrator.hook_output(skill_done, agent=AGENT_CLAUDE)
        delivered = first["hookSpecificOutput"]["additionalContext"]
        assert orchestrator.CONTEXT_ID_PREFIX in delivered
        # Claude records the delivered context; a second load in the turn must not repeat it.
        attachment = {
            "type": "attachment",
            "attachment": {
                "type": "hook_additional_context",
                "hookEvent": "PostToolUse",
                "content": [delivered],
            },
        }
        again = _skill_call(_INSTALLED_SKILL)
        chain = (_user_line("benchmark it"), _skill_call(_INSTALLED_SKILL), attachment, again)
        _write_lines(
            path,
            *(
                {**entry, "uuid": f"e{i}", "parentUuid": f"e{i - 1}" if i else None}
                for i, entry in enumerate(chain)
            ),
        )
        assert orchestrator.hook_output(skill_done, agent=AGENT_CLAUDE) is None

    def test_skill_load_is_silent_when_the_orchestrator_is_off(self, skill_session, monkeypatch):
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
        # The fixture forces the gate on; restore its env-driven feature check.
        monkeypatch.setattr(
            orchestrator,
            "enabled",
            lambda *args, agent: orchestrator.feature_enabled(os.environ, agent=agent),
        )
        transcript = _write_lines(skill_session / "t.jsonl", _skill_call(_INSTALLED_SKILL))
        skill_done = {
            "session_id": "s1",
            "cwd": str(skill_session),
            "transcript_path": str(transcript),
            "hook_event_name": "PostToolUse",
            "tool_name": "Skill",
            "tool_input": {"skill": _INSTALLED_SKILL},
        }
        assert orchestrator.hook_output(skill_done, agent=AGENT_CLAUDE) is None

    def test_installed_skill_denies_ug_routed_spawns(self, skill_session, monkeypatch):
        transcript = _write_lines(skill_session / "t.jsonl", _skill_call(_INSTALLED_SKILL))
        resolve = Mock(return_value=None)
        monkeypatch.setattr(routing, "resolve_spawn_route", resolve)
        spawn = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Agent",
            "session_id": "s1",
            "cwd": str(skill_session),
            "transcript_path": str(transcript),
            "tool_input": {"subagent_type": "ug-smart-router:sonnet", "prompt": "do it"},
        }
        output = v2.installed_skill_refusal(spawn, hook_output=True)
        assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert (
            output["hookSpecificOutput"]["permissionDecisionReason"]
            == orchestrator.INSTALLED_SKILL_SPAWN_DENIAL
        )
        resolve.assert_not_called()

        for subagent in ("general-purpose", "example-skill-agent"):
            resolve.reset_mock()
            spawn["tool_input"] = {"subagent_type": subagent, "prompt": "do it"}
            assert v2.installed_skill_refusal(spawn, hook_output=True) is None
            assert (
                v2.route_claude_subagent(
                    spawn,
                    workspace="https://workspace.invalid",
                    token="t",
                    available_models=[],
                    hook_output=True,
                )
                is None
            )
            resolve.assert_called_once()

    def test_without_installed_skill_ug_routed_spawns_are_routed(self, skill_session, monkeypatch):
        transcript = _write_lines(skill_session / "t.jsonl", _user_line("hi"))
        resolve = Mock(return_value=None)
        monkeypatch.setattr(routing, "resolve_spawn_route", resolve)
        spawn = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Agent",
            "session_id": "s1",
            "cwd": str(skill_session),
            "transcript_path": str(transcript),
            "tool_input": {"subagent_type": "ug-smart-router:sonnet", "prompt": "do it"},
        }
        assert v2.installed_skill_refusal(spawn, hook_output=True) is None
        assert (
            v2.route_claude_subagent(
                spawn,
                workspace="https://workspace.invalid",
                token="t",
                available_models=[],
                hook_output=True,
            )
            is None
        )
        resolve.assert_called_once()

    def test_spawn_is_routed_when_the_orchestrator_is_off(self, skill_session, monkeypatch):
        transcript = _write_lines(skill_session / "t.jsonl", _skill_call(_INSTALLED_SKILL))
        monkeypatch.setattr(orchestrator, "enabled", lambda *args, **kwargs: False)
        resolve = Mock(return_value=None)
        monkeypatch.setattr(routing, "resolve_spawn_route", resolve)
        spawn = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Agent",
            "session_id": "s1",
            "cwd": str(skill_session),
            "transcript_path": str(transcript),
            "tool_input": {"subagent_type": "ug-smart-router:sonnet", "prompt": "do it"},
        }
        assert v2.installed_skill_refusal(spawn, hook_output=True) is None
        assert (
            v2.route_claude_subagent(
                spawn,
                workspace="https://workspace.invalid",
                token="t",
                available_models=[],
                hook_output=True,
            )
            is None
        )
        resolve.assert_called_once()

    def test_unchanged_state_is_not_rewritten_and_paths_share_one_offset(
        self, skill_session, monkeypatch
    ):
        transcript = _write_lines(skill_session / "t.jsonl", _user_line("hi"))
        spelled = skill_session / "sub" / ".." / "t.jsonl"
        (skill_session / "sub").mkdir()
        writes = []
        real_write = orchestrator.atomic_write_json

        def counting(path, payload, **kwargs):
            writes.append(payload)
            return real_write(path, payload, **kwargs)

        monkeypatch.setattr(orchestrator, "atomic_write_json", counting)
        payload = _prompt_payload(transcript)
        assert orchestrator.installed_skill_active(payload) is False
        assert orchestrator.installed_skill_active(_prompt_payload(spelled)) is False
        assert len(writes) == 1
        assert writes[0]["transcript"] == str(transcript.resolve())

    def test_direct_slash_invocation_before_compaction_supersedes(self, skill_session):
        transcript = _write_lines(
            skill_session / "t.jsonl",
            _slash_invocation(_INSTALLED_SKILL, f"userSettings:{_INSTALLED_SKILL}"),
        )
        assert _context(_prompt_payload(transcript)) == _skill_context()
        assert _context(_compact_payload(transcript)) == _skill_context()

    def test_direct_slash_invocation_of_a_bundled_skill_does_not_count(self, skill_session):
        transcript = _write_lines(
            skill_session / "t.jsonl",
            _slash_invocation("claude-api", "bundled:claude-api"),
        )
        assert _context(_prompt_payload(transcript)) == _todays_context()
        assert _context(_compact_payload(transcript)) == _todays_context()

    def test_slash_command_without_invoked_skill_metadata_supersedes(self, skill_session):
        transcript = _write_lines(skill_session / "t.jsonl", *_slash_command(_INSTALLED_SKILL))
        assert _context(_prompt_payload(transcript)) == _skill_context()
        assert _context(_compact_payload(transcript)) == _skill_context()

    @pytest.mark.parametrize("name", ["model", "claude-api", "ug:unity-gateway-connectors"])
    def test_slash_command_of_a_builtin_or_own_skill_does_not_count(self, skill_session, name):
        transcript = _write_lines(skill_session / "t.jsonl", *_slash_command(name))
        assert orchestrator.installed_skill_active(_prompt_payload(transcript)) is False

    def test_slash_prompt_on_the_same_turn_supersedes(self, skill_session):
        # UserPromptSubmit fires before the transcript records the command.
        transcript = _write_lines(skill_session / "t.jsonl", _user_line("hi"))
        payload = _prompt_payload(transcript, prompt=f"/{_INSTALLED_SKILL} go")
        assert _context(payload) == _skill_context()

    @pytest.mark.parametrize(
        ("prompt", "installed"),
        [("/tools:review now", True), ("/tools:deploy", False), ("/model", False)],
    )
    def test_slash_prompt_counts_only_an_installed_skill(self, skill_session, prompt, installed):
        skill = skill_session / "home" / ".claude" / "plugins" / "cache" / "market" / "tools"
        (skill / "1.0.0" / "skills" / "review").mkdir(parents=True)
        (skill / "1.0.0" / "skills" / "review" / "SKILL.md").write_text("# review\n")
        transcript = _write_lines(skill_session / "t.jsonl", _user_line("hi"))
        expected = _skill_context() if installed else _todays_context()
        assert _context(_prompt_payload(transcript, prompt=prompt)) == expected

    @pytest.mark.parametrize(
        ("name", "installed"), [("tools:review", True), ("tools:deploy", False)]
    )
    def test_skill_tool_counts_a_plugin_name_only_when_its_skill_is_installed(
        self, skill_session, name, installed
    ):
        skill = skill_session / "home" / ".claude" / "plugins" / "cache" / "market" / "tools"
        (skill / "1.0.0" / "skills" / "review").mkdir(parents=True)
        (skill / "1.0.0" / "skills" / "review" / "SKILL.md").write_text("# review\n")
        transcript = _write_lines(skill_session / "t.jsonl", _skill_call(name))
        assert orchestrator.installed_skill_active(_prompt_payload(transcript)) is installed

    def test_a_slash_prompt_that_cannot_be_resolved_fails_open(self, skill_session, monkeypatch):
        def no_home():
            raise RuntimeError("could not determine home directory")

        transcript = _write_lines(skill_session / "t.jsonl", _user_line("hi"))
        monkeypatch.setattr(orchestrator, "_claude_config_dir", no_home)
        payload = _prompt_payload(transcript, prompt=f"/{_INSTALLED_SKILL}")
        assert orchestrator._prompt_invokes_installed_skill(payload) is False
        long_name = _prompt_payload(transcript, prompt="/" + "x" * 5000)
        monkeypatch.undo()
        assert orchestrator._prompt_invokes_installed_skill(long_name) is False

    def test_a_name_the_filesystem_rejects_does_not_stop_the_scan(self, skill_session, monkeypatch):
        long_name = "x" * 5000
        real_is_file = Path.is_file

        def is_file(self):
            # Python 3.12 raises ENAMETOOLONG here; later versions answer False.
            if long_name in str(self):
                raise OSError(36, "File name too long")
            return real_is_file(self)

        monkeypatch.setattr(Path, "is_file", is_file)
        transcript = _write_lines(
            skill_session / "t.jsonl", _skill_call(long_name), _skill_call(_INSTALLED_SKILL)
        )
        assert orchestrator.installed_skill_active(_prompt_payload(transcript)) is True

    def test_plain_plugin_command_does_not_count(self, skill_session):
        transcript = _write_lines(
            skill_session / "t.jsonl", *_slash_command("tools:deploy", skill=False)
        )
        assert orchestrator.installed_skill_active(_prompt_payload(transcript)) is False

    def test_a_command_body_quoting_the_skill_header_does_not_count(self, skill_session):
        command, _ = _slash_command("tools:deploy", skill=False)
        quoted = {
            "type": "user",
            "isMeta": True,
            "message": {"role": "user", "content": "# deploy\nBase directory for this skill: /x"},
        }
        transcript = _write_lines(skill_session / "t.jsonl", command, quoted)
        assert orchestrator.installed_skill_active(_prompt_payload(transcript)) is False

    def test_a_malformed_line_with_the_skill_header_does_not_count(self, skill_session):
        command, _ = _slash_command("tools:deploy", skill=False)
        transcript = skill_session / "t.jsonl"
        transcript.write_text(
            json.dumps(command) + '\n{"isMeta": true, "Base directory for this skill: /x"\n',
            encoding="utf-8",
            newline="\n",
        )
        assert orchestrator.installed_skill_active(_prompt_payload(transcript)) is False

    def test_slash_command_whose_body_is_not_yet_written_is_rescanned(self, skill_session):
        command, body = _slash_command("tools:review")
        transcript = _write_lines(skill_session / "t.jsonl", command)
        payload = _prompt_payload(transcript)
        assert orchestrator.installed_skill_active(payload) is False
        with transcript.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(body) + "\n")
        assert orchestrator.installed_skill_active(payload) is True

    def test_connector_exemption_names_the_installed_connector_skill(self):
        # The hook avoids importing the installer; this catches a rename of either name.
        assert orchestrator._UG_CONNECTOR_SKILL == (
            f"{cowork.PLUGIN_NAME}:{cowork.CONNECTOR_SKILL_NAME}"
        )

    @pytest.mark.parametrize("kind", ["tool_use", "attachment", "slash"])
    def test_ug_connector_skill_is_exempt_in_both_representations(self, skill_session, kind):
        name = "ug:unity-gateway-connectors"
        entry = {
            "tool_use": lambda: _skill_call(name),
            "attachment": lambda: _invoked_skills((name, "plugin:ug:unity-gateway-connectors")),
            "slash": lambda: _slash_invocation(name, "plugin:ug:unity-gateway-connectors"),
        }[kind]()
        transcript = _write_lines(skill_session / "t.jsonl", entry)
        assert orchestrator.installed_skill_active(_prompt_payload(transcript)) is False

    def test_replaced_transcript_is_scanned_from_its_start(self, skill_session):
        transcript = _write_lines(skill_session / "t.jsonl", _user_line("hi"))
        payload = _prompt_payload(transcript)
        assert orchestrator.installed_skill_active(payload) is False
        replacement = _write_lines(
            skill_session / "replacement.jsonl",
            _skill_call(_INSTALLED_SKILL),
            _user_line("x" * 5000),
        )
        os.replace(replacement, transcript)
        assert orchestrator.installed_skill_active(payload) is True

    def test_deleted_transcript_is_not_installed(self, skill_session):
        transcript = _write_lines(skill_session / "t.jsonl", _skill_call(_INSTALLED_SKILL))
        payload = _prompt_payload(transcript)
        record = orchestrator.installed_skill_record_path(session_env.session_env_path())
        assert orchestrator.installed_skill_active(payload) is True
        assert record.exists()
        transcript.unlink()
        assert orchestrator.installed_skill_active(payload) is False
        assert not record.exists()

    def test_in_place_truncation_before_the_invocation_is_rescanned(self, skill_session):
        transcript = skill_session / "t.jsonl"
        leading = json.dumps(_user_line("x" * 5000)) + "\n"
        with transcript.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(leading + json.dumps(_skill_call(_INSTALLED_SKILL)) + "\n")
        payload = _prompt_payload(transcript)
        assert orchestrator.installed_skill_active(payload) is True
        # Same inode, and the first 4096 bytes are unchanged: only the size shows the cut.
        with transcript.open("r+b") as handle:
            handle.truncate(len(leading.encode()))
        assert orchestrator.installed_skill_active(payload) is False

    def test_failed_record_write_fails_open(self, skill_session, monkeypatch):
        transcript = _write_lines(skill_session / "t.jsonl", _skill_call(_INSTALLED_SKILL))

        def full_disk(*args, **kwargs):
            raise OSError("no space left on device")

        monkeypatch.setattr(orchestrator, "atomic_write_json", full_disk)
        assert orchestrator.installed_skill_active(_prompt_payload(transcript)) is False

    def test_failed_reset_publication_agrees_with_the_mod(self, skill_session, monkeypatch):
        transcript = _write_lines(skill_session / "t.jsonl", _skill_call(_INSTALLED_SKILL))
        payload = _prompt_payload(transcript)
        record = orchestrator.installed_skill_record_path(session_env.session_env_path())
        assert orchestrator.installed_skill_active(payload) is True
        # Replace the transcript with one that has no skill; the reset then cannot be published.
        replacement = _write_lines(skill_session / "replacement.jsonl", _user_line("hi"))
        os.replace(replacement, transcript)

        def full_disk(*args, **kwargs):
            raise OSError(28, "no space left on device")

        monkeypatch.setattr(orchestrator, "atomic_write_json", full_disk)
        assert orchestrator.installed_skill_active(payload) is False
        # The stale positive record is gone, so the mod no longer keeps the advice.
        assert not record.exists()

    def test_failed_reset_with_an_undeletable_record_keeps_the_mods_answer(
        self, skill_session, monkeypatch
    ):
        transcript = _write_lines(skill_session / "t.jsonl", _skill_call(_INSTALLED_SKILL))
        payload = _prompt_payload(transcript)
        record = orchestrator.installed_skill_record_path(session_env.session_env_path())
        assert orchestrator.installed_skill_active(payload) is True
        replacement = _write_lines(skill_session / "replacement.jsonl", _user_line("hi"))
        os.replace(replacement, transcript)

        def full_disk(*args, **kwargs):
            raise OSError(28, "no space left on device")

        real_unlink = Path.unlink

        def stuck(self, *args, **kwargs):
            if self == record:
                raise OSError(16, "device busy")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(orchestrator, "atomic_write_json", full_disk)
        monkeypatch.setattr(Path, "unlink", stuck)
        # The record still says installed, so the answer matches the mod's reading of it.
        assert orchestrator.installed_skill_active(payload) is True
        assert json.loads(record.read_text())["installed"] is True

    def test_deleted_transcript_agrees_with_the_native_reader_when_unlink_fails(
        self, skill_session, monkeypatch
    ):
        transcript = _write_lines(skill_session / "t.jsonl", _skill_call(_INSTALLED_SKILL))
        payload = _prompt_payload(transcript)
        record = orchestrator.installed_skill_record_path(session_env.session_env_path())
        assert orchestrator.installed_skill_active(payload) is True
        transcript.unlink()
        real_unlink = Path.unlink

        def stuck(self, *args, **kwargs):
            if self == record:
                raise OSError(13, "permission denied")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", stuck)
        # The record stays readable and names this session, so the native reader keeps its answer.
        assert orchestrator.installed_skill_active(payload) is True
        assert json.loads(record.read_text())["session_id"] == payload["session_id"]

    def test_foreign_session_record_is_ignored_when_publication_fails(
        self, skill_session, monkeypatch
    ):
        first = _write_lines(skill_session / "a.jsonl", _skill_call(_INSTALLED_SKILL))
        assert orchestrator.installed_skill_active(_prompt_payload(first)) is True
        second = _write_lines(skill_session / "b.jsonl", _user_line("hi"))
        record = orchestrator.installed_skill_record_path(session_env.session_env_path())
        real_unlink = Path.unlink

        def full_disk(*args, **kwargs):
            raise OSError(28, "no space left on device")

        def stuck(self, *args, **kwargs):
            if self == record:
                raise OSError(16, "device busy")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(orchestrator, "atomic_write_json", full_disk)
        monkeypatch.setattr(Path, "unlink", stuck)
        # The record belongs to session s1, so session s2 must not inherit its installed skill.
        assert (
            orchestrator.installed_skill_active(_prompt_payload(second, session_id="s2")) is False
        )

    def test_permitted_spawn_refreshes_the_record(self, skill_session):
        transcript = _write_lines(skill_session / "t.jsonl", _skill_call(_INSTALLED_SKILL))
        spawn = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Agent",
            "session_id": "s1",
            "cwd": str(skill_session),
            "transcript_path": str(transcript),
            "tool_input": {"subagent_type": "general-purpose", "prompt": "do it"},
        }
        assert v2.installed_skill_refusal(spawn, hook_output=False) is None
        record = json.loads(
            orchestrator.installed_skill_record_path(session_env.session_env_path()).read_text()
        )
        assert record["installed"] is True

    def test_record_path_follows_the_suffix_rule_for_dot_led_names(self):
        assert orchestrator.installed_skill_record_path(Path("/s/env.json")) == Path(
            "/s/env.installed-skills.json"
        )
        assert orchestrator.installed_skill_record_path(Path("/s/.env")) == Path(
            "/s/.env.installed-skills.json"
        )

    def test_unresolvable_home_fails_open_for_the_mod_request(self, skill_session, monkeypatch):
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

        def no_home():
            raise RuntimeError("could not determine home directory")

        monkeypatch.setattr(orchestrator.Path, "home", staticmethod(no_home))
        spawn = {
            "session_id": "sess-1",
            "tool_name": "Agent",
            "tool_input": {"subagent_type": "ug-smart-router:sonnet", "prompt": "do it"},
        }
        assert orchestrator.installed_skill_active(spawn) is False
        assert v2.installed_skill_refusal(spawn, hook_output=False) is None

    def test_user_skills_come_from_the_configured_claude_directory(
        self, skill_session, monkeypatch
    ):
        config_dir = skill_session / "claude-config"
        (config_dir / "skills" / "configured-skill").mkdir(parents=True)
        (config_dir / "skills" / "configured-skill" / "SKILL.md").write_text("# skill\n")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
        configured = _write_lines(skill_session / "a.jsonl", _skill_call("configured-skill"))
        home_only = _write_lines(skill_session / "b.jsonl", _skill_call(_INSTALLED_SKILL))
        assert orchestrator.installed_skill_active({"transcript_path": str(configured)}) is True
        assert orchestrator.installed_skill_active({"transcript_path": str(home_only)}) is False

    def test_a_missed_session_lookup_keeps_the_hook_record(self, skill_session):
        transcript = _write_lines(skill_session / "t.jsonl", _skill_call(_INSTALLED_SKILL))
        assert orchestrator.installed_skill_active(_prompt_payload(transcript)) is True
        record = orchestrator.installed_skill_record_path(session_env.session_env_path())
        # The mod's request names only the session; its transcript is not under this config.
        spawn = {"session_id": "s1", "tool_name": "Agent", "tool_input": {"prompt": "do it"}}
        assert orchestrator.installed_skill_active(spawn) is True
        assert json.loads(record.read_text())["installed"] is True

    def test_native_mod_request_resolves_the_transcript_by_session_id(
        self, skill_session, monkeypatch
    ):
        config_dir = skill_session / "claude-config"
        (config_dir / "skills" / _INSTALLED_SKILL).mkdir(parents=True)
        (config_dir / "skills" / _INSTALLED_SKILL / "SKILL.md").write_text("# skill\n")
        transcript = config_dir / "projects" / "example-project" / "sess-1.jsonl"
        transcript.parent.mkdir(parents=True)
        _write_lines(transcript, _skill_call(_INSTALLED_SKILL))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
        resolve = Mock(return_value=None)
        monkeypatch.setattr(routing, "resolve_spawn_route", resolve)
        spawn = {
            "session_id": "sess-1",
            "tool_name": "Agent",
            "tool_input": {"subagent_type": "ug-smart-router:sonnet", "prompt": "do it"},
        }
        assert v2.installed_skill_refusal(spawn, hook_output=False) == {
            "deny": orchestrator.INSTALLED_SKILL_SPAWN_DENIAL
        }
        resolve.assert_not_called()

        traversal = {**spawn, "session_id": "../sess-1"}
        assert v2.installed_skill_refusal(traversal, hook_output=False) is None


@pytest.mark.parametrize("auto_mode", [False, True])
@pytest.mark.parametrize(
    ("managed_model", "expected"),
    [("system.ai.claude-opus-5-5", "system.ai.claude-opus-5-5"), (123, None)],
)
def test_launch_uses_managed_settings_root_model(
    tmp_path, monkeypatch, auto_mode, managed_model, expected
):
    managed = tmp_path / "managed-settings.json"
    managed.write_text(json.dumps({"env": {"ANTHROPIC_MODEL": managed_model}}))
    user_settings = tmp_path / "settings.json"
    user_settings.write_text("{}")
    captured = {}

    def fake_launch(_state, _tool_args, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", user_settings)
    monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed)
    monkeypatch.setattr(claude, "auto_mode_enabled", lambda: auto_mode)
    monkeypatch.setattr(claude, "published_agent_config_used", lambda: False)
    monkeypatch.setattr(claude, "recipe_mod_active", lambda: True)
    monkeypatch.setattr(claude, "header_mod_active", lambda **_kwargs: True)
    monkeypatch.setattr(claude, "_resolve_launch_binary", lambda binary: binary)
    monkeypatch.setattr(claude, "use_server_side_web_search", lambda _state: False)
    monkeypatch.setattr(claude, "_refresh_gateway_models_cache", lambda _state, _catalog: None)
    monkeypatch.setattr(v2, "launch_claude", fake_launch)

    claude._launch_configured_claude(
        {"workspace": "https://example.com"},
        [],
        options=LaunchOptions(launch_smart_routing=True),
    )
    assert captured["default_model"] is None
    assert captured["orchestrator_root_model"] == expected


@pytest.mark.parametrize(
    "model_args", [["--model", "system.ai.gpt-6-luna"], ["--model=system.ai.gpt-6-luna"]]
)
def test_explicit_root_is_included_in_price_refresh(tmp_path, monkeypatch, model_args):
    monkeypatch.delenv(v2.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "1")
    monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
    monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    monkeypatch.setattr(v2, "install_skill", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(v2, "model_picker_catalog", lambda **_kwargs: None)
    monkeypatch.setattr(
        v2,
        "list_anthropic_model_catalog",
        lambda *_args, **_kwargs: AnthropicModelCatalog(
            model_ids=["system.ai.claude-opus-4-8"], model_id_to_display_name={}
        ),
    )
    monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kwargs: "token")
    monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_args, **_kwargs: ["/bin/ug"])
    refresh = Mock()
    monkeypatch.setattr(v2, "_start_savings_price_refresh", refresh)
    monkeypatch.setattr(
        v2.subprocess_cross_os, "popen", lambda *_args, **_kwargs: Mock(wait=lambda: 0)
    )

    with pytest.raises(SystemExit):
        v2.launch_claude(
            {"workspace": "https://example.com"},
            model_args,
            binary="claude",
            user_settings_path=tmp_path / "settings.json",
            launch_model=None,
            compose_settings=lambda args: ({"env": {}}, list(args)),
            launch_model_args=claude._launch_model_args,
            model_name=claude._maybe_add_1m_suffix,
        )

    assert "system.ai.gpt-6-luna" in refresh.call_args.args[2]


def test_legacy_hook_leaves_single_registry_spawns_to_the_mod(monkeypatch, tmp_path):
    """Claude's Agent schema accepts only family aliases in updatedInput.model."""
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.delenv(v2.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "1")
    calls = []
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_a, **_k: (
            calls.append(1) or (routing.RoutingDecision(model="system.ai.claude-sonnet-5"), None)
        ),
    )
    payload = {
        "session_id": "s1",
        "tool_use_id": "mod-tool",
        "tool_name": "Agent",
        "_legacy_hook_registered": True,
        "tool_input": {"prompt": "Inspect the parser"},
    }
    kwargs = {"workspace": "https://example.com", "token": "t"}
    kwargs["available_models"] = ["system.ai.claude-sonnet-5"]
    assert v2.route_claude_subagent(payload, **kwargs)["model"] == "system.ai.claude-sonnet-5"
    assert v2.route_claude_subagent(payload, hook_output=True, **kwargs) is None
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("managed_value", "expected", "excluded"),
    [
        ("system.ai.managed-main", "system.ai.managed-main", "system.ai.private-main"),
        (123, "system.ai.private-main", "system.ai.managed-main"),
    ],
)
def test_managed_family_target_overrides_private_root_in_price_refresh(
    tmp_path, monkeypatch, managed_value, expected, excluded
):
    managed = tmp_path / "managed.json"
    managed.write_text(json.dumps({"env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": managed_value}}))
    monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed)
    monkeypatch.delenv(v2.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "1")
    monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
    monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    monkeypatch.setattr(v2, "install_skill", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(v2, "model_picker_catalog", lambda **_kwargs: None)
    monkeypatch.setattr(
        v2,
        "list_anthropic_model_catalog",
        lambda *_args, **_kwargs: AnthropicModelCatalog(
            model_ids=["system.ai.catalog"], model_id_to_display_name={}
        ),
    )
    monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kwargs: "token")
    monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_args, **_kwargs: ["/bin/ug"])
    refresh = Mock()
    monkeypatch.setattr(v2, "_start_savings_price_refresh", refresh)
    captured = {}

    def launch(argv, **_kwargs):
        path = Path(argv[argv.index("--settings") + 1])
        captured.update(json.loads(path.read_text()))
        return Mock(wait=lambda: 0)

    monkeypatch.setattr(v2.subprocess_cross_os, "popen", launch)

    with pytest.raises(SystemExit):
        v2.launch_claude(
            {"workspace": "https://example.com"},
            [],
            binary="claude",
            user_settings_path=tmp_path / "settings.json",
            launch_model="opus",
            compose_settings=lambda args: (
                {"env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.private-main"}},
                list(args),
            ),
            launch_model_args=claude._launch_model_args,
            model_name=claude._maybe_add_1m_suffix,
        )

    services = refresh.call_args.args[2]
    assert expected in services
    assert excluded not in services
    assert captured["env"][v2.SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR] == expected


def test_auto_root_uses_serving_model_not_picker_alias(tmp_path, monkeypatch):
    from ucode.agents import claude_auto

    monkeypatch.delenv(v2.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "1")
    monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
    monkeypatch.setattr(v2, "auto_mode_enabled", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(v2, "first_prompt_routing_enabled", lambda **_kwargs: False)
    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    monkeypatch.setattr(v2, "install_skill", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)
    monkeypatch.setattr(v2, "model_picker_catalog", lambda **_kwargs: None)
    monkeypatch.setattr(
        v2,
        "list_anthropic_model_catalog",
        lambda *_args, **_kwargs: AnthropicModelCatalog(
            model_ids=["system.ai.claude-opus-5"], model_id_to_display_name={}
        ),
    )
    monkeypatch.setattr(
        claude_auto,
        "picker_config",
        lambda *_args, **_kwargs: {
            "model": "ug-auto-test",
            "mainModel": "system.ai.claude-opus-5",
            "models": [{"autoModel": "ug-auto-test", "model": "system.ai.claude-opus-5"}],
            "description": "Auto",
            "storeKey": "main",
        },
    )
    monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kwargs: "token")
    monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_args, **_kwargs: ["/bin/ug"])
    monkeypatch.setattr(v2, "_start_savings_price_refresh", lambda *_args, **_kwargs: None)
    captured = {}

    def launch(argv, **_kwargs):
        captured.update(json.loads(Path(argv[argv.index("--settings") + 1]).read_text()))
        return Mock(wait=lambda: 0)

    monkeypatch.setattr(v2.subprocess_cross_os, "popen", launch)
    with pytest.raises(SystemExit):
        v2.launch_claude(
            {"workspace": "https://example.com"},
            [],
            binary="claude",
            user_settings_path=tmp_path / "settings.json",
            launch_model=None,
            compose_settings=lambda args: ({"env": {}}, list(args)),
            launch_model_args=claude._launch_model_args,
            model_name=claude._maybe_add_1m_suffix,
        )
    assert (
        captured["env"][v2.SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR]
        == "system.ai.claude-opus-5"
    )


@pytest.mark.parametrize("source", ["file", "env"])
def test_recorded_and_launch_root_family_aliases_use_serving_model(tmp_path, monkeypatch, source):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_OPUS_MODEL", "system.ai.claude-opus-5")
    payload = {"session_id": "s1"}
    if source == "file":
        orchestrator._session_file(payload, "root-model").write_text("opus")
    else:
        monkeypatch.setattr(
            orchestrator,
            "effective_environment",
            lambda *_a, **_k: {
                v2.SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR: "opus",
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-5",
            },
        )
    assert orchestrator._session_root_model(payload, AGENT_CLAUDE) == "system.ai.claude-opus-5"


def test_explicit_expensive_reviewer_keeps_the_named_model(monkeypatch):
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)

    def price(value):
        rate = Decimal(value)
        return pricing.ModelPrice(input=rate, output=rate, cache_read=rate, cache_write_5m=rate)

    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": price(1), "expensive": price(2)}),
    )
    payload = {
        "session_id": "s1",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "reviewer", "model": "expensive", "prompt": "review"},
    }
    result = v2.route_claude_subagent(
        payload, workspace="https://example.com", token="token", available_models=["expensive"]
    )
    assert result is None


def test_failed_mod_before_outcome_does_not_suppress_legacy_hook(tmp_path, monkeypatch):
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
    payload = {
        "session_id": "s1",
        "tool_use_id": "t1",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "worker", "prompt": "inspect"},
    }

    def fail(*_args, **_kwargs):
        raise RuntimeError("mod process failed")

    monkeypatch.setattr(v2, "request_claude_routing_decision", fail)
    kwargs = {"workspace": "https://example.com", "token": "token", "available_models": ["model"]}
    with pytest.raises(RuntimeError):
        v2.route_claude_subagent(payload, **kwargs)
    assert not orchestrator._mod_route_marker(payload).is_file()
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="model"), None),
    )
    assert (
        v2.route_claude_subagent(payload, hook_output=True, **kwargs)["hookSpecificOutput"][
            "permissionDecision"
        ]
        == "allow"
    )


def test_brief_uses_full_request_when_assignment_only_contains_substring(tmp_path, monkeypatch):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"content": "fix it"}}) + "\n")
    payload = {
        "session_id": "s1",
        "transcript_path": str(transcript),
        "tool_input": {"subagent_type": "worker", "prompt": "Explain how to fix it later"},
    }
    orchestrator._session_file(payload, "task").write_text("fix it")
    orchestrator.promise_brief_attachment(payload)
    result = orchestrator.with_verbatim_brief(payload, agent=AGENT_CLAUDE)
    assert result["tool_input"]["prompt"] == "fix it\n\nParent note: Explain how to fix it later"


def test_brief_composes_only_on_a_turn_that_promised_the_attach(tmp_path, monkeypatch):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "_claude_request_matches", lambda *_a, **_k: True)
    payload = {"session_id": "s1", "tool_input": {"subagent_type": "worker", "prompt": "note"}}
    orchestrator._session_file(payload, "task").write_text("fix it")
    # No attach promise on this turn: the root was told to write the full brief.
    assert orchestrator.with_verbatim_brief(payload, agent=AGENT_CLAUDE) == payload
    orchestrator.promise_brief_attachment(payload)
    composed = orchestrator.with_verbatim_brief(payload, agent=AGENT_CLAUDE)
    assert composed["tool_input"]["prompt"] == "fix it\n\nParent note: note"


def test_only_worker_roles_reuse_owner_pin_and_native_explore_uses_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    payload = {"session_id": "s1", "tool_input": {"subagent_type": "tester"}}
    orchestrator._session_file(payload, "pick").write_text(json.dumps({"model": "owner"}))
    assert orchestrator.pinned_pick(payload, agent=AGENT_CLAUDE) is None
    assert orchestrator._is_explorer_spawn({**payload, "tool_input": {"subagent_type": "Explore"}})


def test_nested_worker_cannot_publish_a_root_owner_pin(tmp_path, monkeypatch):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    payload = {
        "session_id": "s1",
        "agent_id": "nested",
        "tool_input": {"subagent_type": "ug-smart-router:worker", "prompt": "nested work"},
    }
    task = orchestrator._session_file(payload, "task")
    task.write_text("root request")
    digest = orchestrator.owner_task_digest(payload)
    result = orchestrator.record_owner_pick(
        payload, routing.RoutingDecision(model="nested"), agent=AGENT_CLAUDE, task_sha256=digest
    )
    assert result is None
    assert not orchestrator._session_file(payload, "pick").exists()


@pytest.mark.parametrize("policy_enabled", [False, True])
def test_core_tool_heavy_turn_preserves_brief_and_pin_with_one_transcript_scan(
    monkeypatch, tmp_path, policy_enabled
):
    import builtins

    from ucode.smart_routing import claude_routing, routing

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"content": "ship it"}}) + "\n")
    payload = {
        "session_id": "s1",
        "transcript_path": str(transcript),
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "ug-smart-router:worker", "prompt": "implement"},
    }
    orchestrator._remember_user_task({**payload, "prompt": "ship it"}, agent=AGENT_CLAUDE)
    orchestrator.promise_brief_attachment(payload)
    kwargs = {"workspace": "https://example.com", "token": "token", "available_models": ["model"]}
    if policy_enabled:
        monkeypatch.setenv("ROUTER_POLICIES_VERSION", "v1")
    else:
        monkeypatch.delenv("ROUTER_POLICIES_VERSION", raising=False)
    transcript = Path(payload["transcript_path"])
    with transcript.open("a") as output:
        for _ in range(40):
            output.write(
                json.dumps(
                    {
                        "type": "user",
                        "message": {"content": [{"type": "tool_result", "content": "x" * 65536}]},
                    }
                )
                + "\n"
            )
    assert transcript.stat().st_size > claude_routing.TRANSCRIPT_TAIL_BYTES
    reads = []
    original_open = builtins.open

    def tracked_open(path, *args, **kwargs):
        if str(path) == str(transcript) and args and args[0] == "rb":
            reads.append(1)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", tracked_open)
    calls = []

    def select(*_args, **_kwargs):
        calls.append(1)
        return routing.RoutingDecision(model="model"), None

    monkeypatch.setattr(v2, "request_claude_routing_decision", select)

    first = v2.route_claude_subagent({**payload, "tool_use_id": "t1"}, **kwargs)
    assert first.get("prompt") == "ship it\n\nParent note: implement"
    assert len(reads) == 1
    reads.clear()
    second = v2.route_claude_subagent({**payload, "tool_use_id": "t2"}, **kwargs)
    assert second.get("prompt") == first["prompt"]
    assert len(reads) == 1
    assert calls == [1]
    with transcript.open("a") as output:
        output.write(json.dumps({"type": "user", "message": {"content": "new request"}}) + "\n")
        for _ in range(40):
            output.write(
                json.dumps(
                    {
                        "type": "user",
                        "message": {"content": [{"type": "tool_result", "content": "x" * 65536}]},
                    }
                )
                + "\n"
            )
    reads.clear()
    stale = v2.route_claude_subagent({**payload, "tool_use_id": "t3"}, **kwargs)
    assert "prompt" not in stale
    assert len(reads) == 1
    assert calls == [1, 1]


def test_owner_pin_publishes_without_hard_link_support(tmp_path, monkeypatch):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(
        orchestrator.os, "link", lambda *_args: (_ for _ in ()).throw(OSError("not supported"))
    )
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"content": "ship"}}) + "\n")
    payload = {
        "session_id": "s1",
        "transcript_path": str(transcript),
        "tool_input": {"subagent_type": "ug-smart-router:worker", "prompt": "implement"},
    }
    orchestrator._session_file(payload, "task").write_text("ship")
    digest = orchestrator.owner_task_digest(payload)
    first = orchestrator.record_owner_pick(
        payload, routing.RoutingDecision(model="first"), agent=AGENT_CLAUDE, task_sha256=digest
    )
    second = orchestrator.record_owner_pick(
        payload, routing.RoutingDecision(model="second"), agent=AGENT_CLAUDE, task_sha256=digest
    )
    assert first is not None and second is not None
    assert first.model == second.model == "first"


def test_completed_mod_marker_is_consumed_without_duplicate_spawn_record(tmp_path, monkeypatch):
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "1")
    monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
    monkeypatch.delenv(v2.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="model"), None),
    )
    payload = {
        "session_id": "s1",
        "tool_use_id": "t1",
        "tool_name": "Agent",
        "_legacy_hook_registered": True,
        "tool_input": {"subagent_type": "worker", "prompt": "inspect"},
    }
    kwargs = {"workspace": "https://example.com", "token": "token", "available_models": ["model"]}
    assert v2.route_claude_subagent(payload, **kwargs)["model"] == "model"
    assert orchestrator._mod_route_marker(payload).is_file()
    assert v2.route_claude_subagent(payload, hook_output=True, **kwargs) is None
    assert not orchestrator._mod_route_marker(payload).is_file()
    assert orchestrator._session_file(payload, "spawned-tool-uses").read_text().splitlines() == [
        "t1"
    ]


@pytest.mark.parametrize("orchestrator_enabled", ["0", "1"])
def test_mod_routes_without_legacy_hook_leave_no_markers(
    tmp_path, monkeypatch, orchestrator_enabled
):
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
    monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, orchestrator_enabled)
    monkeypatch.delenv(v2.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="model"), None),
    )
    for index in range(3):
        payload = {
            "session_id": "s1",
            "tool_use_id": f"tool-{index}",
            "tool_name": "Agent",
            # The mod read the session settings and verified no legacy hook is registered.
            "_legacy_hook_registered": False,
            "tool_input": {"subagent_type": "worker", "prompt": "inspect"},
        }
        assert (
            v2.route_claude_subagent(
                payload, workspace="https://example.com", token="token", available_models=["model"]
            )["model"]
            == "model"
        )
    assert not list(tmp_path.glob("orchestrator-mod-route-*"))


@pytest.mark.parametrize("source", ["file", "env"])
def test_unknown_auto_alias_is_not_used_as_a_serving_root(tmp_path, monkeypatch, source):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    payload = {"session_id": "s1"}
    if source == "file":
        orchestrator._session_file(payload, "root-model").write_text("ug-auto-unmapped")
    else:
        monkeypatch.setattr(
            orchestrator,
            "effective_environment",
            lambda *_a, **_k: {v2.SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR: "ug-auto-unmapped"},
        )
    assert orchestrator._session_root_model(payload, AGENT_CLAUDE) == ""


def test_session_end_removes_private_task_and_completed_markers(tmp_path, monkeypatch):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    payload = {"session_id": "s1", "tool_use_id": "t1", "hook_event_name": "SessionEnd"}
    paths = [
        orchestrator._session_file(payload, kind)
        for kind in (
            "task",
            "pick",
            "delegated",
            "root-model",
            "spawned-tool-uses",
            "explorer-filter",
        )
    ]
    paths.append(paths[1].with_name(paths[1].name + ".lock"))
    paths.append(paths[5].with_name(paths[5].name + ".lock"))
    for path in paths:
        path.write_text("private request")
    other = orchestrator._session_file({"session_id": "other"}, "task")
    other.write_text("other session")
    orchestrator.note_mod_route(payload)
    assert orchestrator._mod_route_marker(payload).is_file()
    assert orchestrator.hook_output(payload, agent=AGENT_CLAUDE) is None
    assert not any(path.exists() for path in paths)
    assert other.read_text() == "other session"
    assert not orchestrator._mod_route_marker(payload).is_file()


def test_missing_child_price_does_not_deny_reviewer(monkeypatch):
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    price = pricing.ModelPrice(
        input=Decimal(1), output=Decimal(1), cache_read=Decimal(1), cache_write_5m=Decimal(1)
    )
    monkeypatch.setattr(
        orchestrator, "_orchestrator_context", lambda *_args: ("root", {"root": price})
    )
    payload = {"session_id": "s1", "tool_input": {"subagent_type": "reviewer"}}
    assert orchestrator.selective_decline(payload, "unpriced-child", agent=AGENT_CLAUDE) is None


def test_mod_launch_options_honor_disabled_session_controls(tmp_path):
    controls = tmp_path / "env.json"
    controls.write_text(json.dumps({"ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0"}))
    environment = {
        session_env.SESSION_ENV_VAR: str(controls),
        "ENABLE_SMART_ROUTER_ORCHESTRATOR": "1",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
        "ENABLE_SMART_ROUTING_V2": "0",
    }
    assert v2._claude_mod_launch_options(environment)["orchestratorInstructions"] == ""


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("http", orchestrator.REVIEW_ROUTER_FAILURE_REASON),
        ("timeout", orchestrator.REVIEW_ROUTER_FAILURE_REASON),
        ("wrapped", orchestrator.REVIEW_ROUTER_FAILURE_REASON),
        ("https-read", orchestrator.REVIEW_ROUTER_FAILURE_REASON),
        ("https-handshake", orchestrator.REVIEW_ROUTER_FAILURE_REASON),
        # A router that answers after the budget keeps the spawn: no deny follows a late answer.
        ("stalled", None),
    ],
)
def test_reviewer_router_failures_have_one_truthful_reason(monkeypatch, failure, expected):
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    # The outage falls the pick back to the root, so the deny needs prices that make that
    # fallback one the price gates would decline anyway.
    price = pricing.ModelPrice(
        input=Decimal(1), output=Decimal(1), cache_read=Decimal(1), cache_write_5m=Decimal(1)
    )
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("system.ai.root", {"root": price, "child": price}),
    )

    release = threading.Event()

    def fail(request, **_kwargs):
        from urllib.error import HTTPError, URLError

        if failure == "stalled":
            release.wait(5)
            raise TimeoutError("timed out")
        if failure == "timeout":
            raise TimeoutError("timed out")
        if failure == "wrapped":
            raise URLError(TimeoutError("timed out"))
        if failure == "https-read":
            raise TimeoutError("The read operation timed out")
        if failure == "https-handshake":
            raise URLError(TimeoutError("_ssl.c:835: The handshake operation timed out"))
        raise HTTPError(
            request.full_url, 503, "unavailable", {}, io.BytesIO(b"upstream timeout was mentioned")
        )

    monkeypatch.setattr(routing.urllib.request, "urlopen", fail)
    payload = {
        "session_id": "s1",
        "root_model": "system.ai.root",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "reviewer", "prompt": "review"},
    }
    try:
        result = v2.route_claude_subagent(
            payload,
            workspace="https://example.com",
            token="token",
            available_models=["model"],
            deadline=time.monotonic() + 0.2 if failure == "stalled" else None,
        )
    finally:
        release.set()
    assert result == ({"deny": expected} if expected else None)


def test_late_pinned_pick_cannot_deny_a_timed_out_spawn(monkeypatch):
    def parked_timeout(*_args, **_kwargs):
        # The boundary reports the miss only after the abandoned scan finished, so the
        # answered check below sees the worker's late append in the unfixed order.
        time.sleep(0.2)

    monkeypatch.setattr(routing, "report_spawn_timeout", parked_timeout)

    def slow_transcript_scan(*_args, **_kwargs):
        # The transcript scan finishes after the deadline, on the abandoned worker.
        time.sleep(0.05)
        return routing.RoutingDecision(model="system.ai.child")

    monkeypatch.setattr(orchestrator, "pinned_pick", slow_transcript_scan)
    monkeypatch.setattr(orchestrator, "selective_decline", lambda *_args, **_kwargs: "declined")
    payload = {
        "session_id": "s1",
        "root_model": "system.ai.root",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "reviewer", "prompt": "review"},
    }
    result = v2.route_claude_subagent(
        payload,
        workspace="https://example.com",
        token="token",
        available_models=["model"],
        deadline=time.monotonic() + 0.02,
    )
    # A timed-out spawn keeps its settings: the late scan is not an answer, so the
    # reviewer-refusal branch never runs on it.
    assert result is None


def test_reviewer_router_outage_with_unknown_prices_keeps_the_spawn(monkeypatch):
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)

    def fail(*_args, **_kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr(routing.urllib.request, "urlopen", fail)
    payload = {
        "session_id": "s1",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "reviewer", "prompt": "review"},
    }
    # No prices are known, so the reviewer spawn is kept on the session's root instead
    # of denied; a router outage must not break a workflow the price gates allow.
    assert (
        v2.route_claude_subagent(
            payload, workspace="https://example.com", token="token", available_models=["model"]
        )
        is None
    )


@pytest.mark.parametrize("root_state", ["missing", "missing_cache_read"])
def test_reviewer_allowed_when_switched_root_cannot_be_priced(monkeypatch, root_state):
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    rate = pricing.ModelPrice(
        input=Decimal(1), output=Decimal(1), cache_read=Decimal(1), cache_write_5m=Decimal(1)
    )
    prices = {"child": rate}
    if root_state == "missing_cache_read":
        prices["new-root"] = pricing.ModelPrice(
            input=Decimal(1), output=Decimal(1), cache_read=None, cache_write_5m=Decimal(1)
        )
    monkeypatch.setattr(orchestrator, "_orchestrator_context", lambda *_args: ("new-root", prices))
    payload = {"session_id": "s1", "tool_input": {"subagent_type": "reviewer"}}
    assert orchestrator.selective_decline(payload, "child", agent=AGENT_CLAUDE) is None


@pytest.mark.parametrize("prompt", [None, "gAAAAA" + "fake_token"])
def test_reviewer_without_plaintext_or_model_is_not_declined(monkeypatch, prompt):
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    rate = pricing.ModelPrice(
        input=Decimal(1), output=Decimal(1), cache_read=Decimal(1), cache_write_5m=Decimal(1)
    )
    monkeypatch.setattr(
        orchestrator, "_orchestrator_context", lambda *_args: ("root", {"root": rate})
    )
    payload = {
        "session_id": "s1",
        "root_model": "root",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "reviewer", "prompt": prompt},
    }
    result = v2.route_claude_subagent(
        payload, workspace="https://example.com", token="token", available_models=["root"]
    )
    assert result is None


def test_spawn_history_keeps_only_recent_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    payload = {"session_id": "s1", "tool_input": {"subagent_type": "worker"}}
    for index in range(260):
        orchestrator.note_spawn({**payload, "tool_use_id": f"t{index}"}, agent=AGENT_CLAUDE)
    rows = orchestrator._session_file(payload, "spawned-tool-uses").read_text().splitlines()
    assert rows == [f"t{index}" for index in range(4, 260)]


def test_native_brief_delimiter_matches_python():
    import re

    source = (
        Path(__file__).resolve().parents[1] / "src/ucode/agents/claude_mods/subagent-routing.ts"
    ).read_text(encoding="utf-8")
    match = re.search(r"export const VERBATIM_BRIEF_NOTE = '([^']+)'", source)
    assert match is not None
    assert match.group(1) == orchestrator.VERBATIM_BRIEF_NOTE


@pytest.mark.parametrize("newer_request", [False, True])
def test_huge_turn_skips_brief_without_reusing_an_unverified_task(
    tmp_path, monkeypatch, newer_request
):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    transcript = tmp_path / "transcript.jsonl"
    with transcript.open("w") as output:
        output.write(json.dumps({"type": "user", "message": {"content": "old request"}}) + "\n")
        if newer_request:
            output.write(json.dumps({"type": "user", "message": {"content": "new request"}}) + "\n")
        tool = (
            json.dumps(
                {
                    "type": "user",
                    "message": {"content": [{"type": "tool_result", "content": "x" * 65536}]},
                }
            )
            + "\n"
        )
        for _ in range(129):
            output.write(tool)
    payload = {
        "session_id": "s1",
        "transcript_path": str(transcript),
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "ug-smart-router:worker", "prompt": "implement"},
    }
    orchestrator._session_file(payload, "task").write_text("old request")
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="model"), None),
    )
    result = v2.route_claude_subagent(
        payload, workspace="https://example.com", token="token", available_models=["model"]
    )
    assert "prompt" not in result


def test_orchestrator_off_launch_clears_inherited_price_context(tmp_path, monkeypatch):
    monkeypatch.delenv(v2.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "0")
    monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
    monkeypatch.setenv(v2.SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, "parent-root")
    monkeypatch.setenv(
        v2.SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR, "/ephemeral/parent-prices.json"
    )
    monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)
    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    monkeypatch.setattr(v2, "install_skill", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(v2, "model_picker_catalog", lambda **_kwargs: None)
    monkeypatch.setattr(
        v2,
        "list_anthropic_model_catalog",
        lambda *_args, **_kwargs: AnthropicModelCatalog(
            model_ids=["system.ai.claude-opus-5"], model_id_to_display_name={}
        ),
    )
    monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kwargs: "token")
    monkeypatch.setattr(v2, "build_auth_token_argv", lambda *_args, **_kwargs: ["/bin/ug"])
    monkeypatch.setattr(v2, "_start_savings_price_refresh", lambda *_args, **_kwargs: None)
    captured = {}

    def launch(argv, **_kwargs):
        captured.update(json.loads(Path(argv[argv.index("--settings") + 1]).read_text()))
        return Mock(wait=lambda: 0)

    monkeypatch.setattr(v2.subprocess_cross_os, "popen", launch)
    with pytest.raises(SystemExit):
        v2.launch_claude(
            {"workspace": "https://example.com"},
            [],
            binary="claude",
            user_settings_path=tmp_path / "settings.json",
            launch_model=None,
            compose_settings=lambda args: ({"env": {}}, list(args)),
            launch_model_args=claude._launch_model_args,
            model_name=claude._maybe_add_1m_suffix,
        )
    child = {**os.environ, **captured["env"]}
    assert not child.get(v2.SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR)
    assert not child.get(v2.SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR)


def _measured_prices() -> dict:
    """The conftest rates as priced models, for cache-writing tests."""
    return {
        key: price
        for key, raw in _MEASURED_PRICES.items()
        if (price := pricing.load_price(raw)) is not None
    }


def _launch_wait(agent, services, tool_args=(), launch_model=None):
    """The bounded wait a fresh launch of workspace.example plans for this shape."""
    with TemporaryDirectory() as launch:
        plan = v2._prepare_launch_price_refresh(
            agent,
            "workspace.example",
            services,
            Path(launch) / "prices.json",
            prompt_route_launch=v2._launch_prompt_route(
                agent, list(tool_args), launch_model
            ).rate_wait,
        )
    return plan.join_timeout


def test_price_refresh_join_timeout_follows_the_prompt_route_gate(monkeypatch, tmp_path):
    """Only a revision carrying the per-prompt route waits for rates; the hold never does.

    The wait belongs to the per-prompt route alone: a first-prompt hold — every
    _v0 first-prompt preset and a no-selector V2 session — keeps the
    non-blocking refresh its launch always had, free or pinned, while the
    orchestrator-off and routing-off launches never wait either.
    """
    services = ["system.ai.claude-opus-5-5", "system.ai.claude-sonnet-5-5"]

    def join_timeout(version):
        monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, version)
        return _launch_wait(config.AGENT_CLAUDE, services)

    # The managed default carries the per-prompt route, so its cold launch waits for rates;
    # the explicit savings v1 opt-in is subagent-only: no prompt route, no wait. The
    # stem's new revision and the main-branch opt-in carry the per-prompt route too.
    assert (
        join_timeout(config.DEFAULT_ENABLED_VERSION) == v2.APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS
    )
    assert join_timeout(config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL) is None
    assert join_timeout(config.SUBAGENT_ORCH_V3) == v2.APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS
    assert (
        join_timeout(config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1)
        == v2.APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS
    )
    # A V2 first-prompt name keeps its hold's existing behavior: its launch
    # prices no per-prompt-routed turn, so it never waits — free or pinned.
    assert join_timeout(config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0) is None
    assert _launch_wait(config.AGENT_CLAUDE, services, tool_args=["--model", "opus"]) is None
    # Other _v0 names keep their existing behavior: no prompt route, no wait,
    # even with the orchestrator on. A non-orchestrating revision never prices
    # a turn.
    assert join_timeout(config.SUBAGENT_ORCH_V0) is None
    assert join_timeout(config.SUBAGENT_ONLY_V2) is None
    assert join_timeout(config.SUBAGENT_ONLY_V1) is None
    # A no-selector V2 session keeps the same hold-only behavior, free or pinned.
    monkeypatch.delenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "0")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    assert _launch_wait(config.AGENT_CLAUDE, services) is None
    assert _launch_wait(config.AGENT_CLAUDE, services, tool_args=["--model", "opus"]) is None
    # A bare flag cannot force a wait over routing that is off, whatever it says.
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "0")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_PROMPT_ROUTE", "1")
    assert _launch_wait(config.AGENT_CLAUDE, services) is None


def test_price_refresh_join_timeout_waits_only_under_the_revision(monkeypatch, tmp_path):
    """The revision's real gate makes a cold Claude or Codex launch wait for its rates."""
    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    services = ["system.ai.claude-opus-5-5", "system.ai.claude-sonnet-5-5"]
    monkeypatch.setenv(
        config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
        config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1,
    )
    for agent in (config.AGENT_CLAUDE, config.AGENT_CODEX):
        assert _launch_wait(agent, services) == v2.APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS


def test_prompt_route_refresh_warms_the_persistent_cache(monkeypatch, tmp_path):
    """One launch's refresh leaves the next one waiting-free.

    The first launch of a cold workspace refreshes and warms the persistent
    cache; the next launch's gate finds the rates and seeds its own cache
    instead of waiting on the rates API again.
    """
    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    monkeypatch.setenv(
        config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
        config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1,
    )
    services = ["system.ai.claude-opus-5-5", "system.ai.claude-sonnet-5-5"]

    def refresh(_workspace, _token, _services, cache, *_args, **_kwargs):
        measured = _measured_prices()
        pricing.write_price_cache(cache, measured)
        return v2.RefreshResult.WROTE

    monkeypatch.setattr(v2, "_refresh_savings_prices", refresh)
    first = _launch_wait(config.AGENT_CLAUDE, services)
    v2._start_savings_price_refresh(
        "workspace.example",
        "token",
        services,
        tmp_path / "first.json",
        join_timeout=first,
        persistent_cache=pricing.price_cache_path(v2.APP_DIR / "price-cache", "workspace.example"),
    )
    assert first == v2.APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS
    # After the refresh warmed the persistent cache, the next launch seeds and
    # never waits: measured by the gate's own decision, not wall time.
    assert _launch_wait(config.AGENT_CLAUDE, services) is None


def test_override_smart_routing_clears_the_revision_flag(monkeypatch):
    """The Python override clears the config-key set like the mod's off write.

    A routing-off launch leaves no revision flag behind in the environment,
    so a session that later turns routing back on starts from a clean flag.
    """
    # The v1 revision turns the flag on, so without the clear it would stay "1".
    source = {
        config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR: (
            config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1
        ),
        "ENABLE_SMART_ROUTER_PROMPT_ROUTE": "1",
    }
    previous = v2.override_smart_routing(False, source, agent=config.AGENT_CLAUDE)
    assert source["ENABLE_SMART_ROUTER_PROMPT_ROUTE"] == "0"
    v2.restore_smart_routing_env(previous, source)
    assert source["ENABLE_SMART_ROUTER_PROMPT_ROUTE"] == "1"


def test_seed_completes_before_the_refresh_starts(monkeypatch, tmp_path):
    """The refresh starts on a session cache the persistent seed already warmed.

    The Codex launch site seeds the session cache from the workspace's
    persistent one, then starts the refresh thread; the refresh therefore
    sees the seeded rates when it begins, and its own rates land beside them.
    """

    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    monkeypatch.setenv(
        config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
        config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1,
    )
    services = ["system.ai.claude-opus-5-5", "system.ai.claude-sonnet-5-5"]
    persistent = pricing.price_cache_path(v2.APP_DIR / "price-cache", "workspace.example")
    # The persistent cache prices only sonnet; the refresh prices opus.
    pricing.write_price_cache(
        persistent, {"claude-sonnet-5-5": pricing.ModelPrice(input="1", output="2")}
    )

    seen_at_start = []
    refresh_done = threading.Event()

    def refresh(_workspace, _token, _services, cache, *_args, **_kwargs):
        # A refresh that started before the seed would not see sonnet here.
        seen_at_start.append(pricing.read_price_cache_keys(cache))
        pricing.write_price_cache(
            cache,
            {"claude-opus-5-5": pricing.ModelPrice(input="9", output="9")},
        )
        refresh_done.set()
        return v2.RefreshResult.WROTE

    monkeypatch.setattr(v2, "_refresh_savings_prices", refresh)

    state = {"workspace": "workspace.example"}
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    with v2._codex_savings_launch(
        state,
        controls,
        "token",
        services,
        interactive=True,
        file_writes=session_env.SessionFileWrites(),
        prompt_route_launch=True,
    ):
        pass

    assert refresh_done.wait(5), "the refresh never ran"
    assert "claude-sonnet-5-5" in seen_at_start[0]
    cache = pricing.price_cache_path(controls.parent, "workspace.example")
    final = pricing.read_price_cache(cache) or {}
    assert final["claude-opus-5-5"].input == 9
    assert final["claude-sonnet-5-5"].input == 1


def test_recent_refresh_failure_skips_the_wait(monkeypatch, tmp_path):
    """A launch within ten minutes of a rates failure skips the bounded wait."""
    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    monkeypatch.setenv(
        config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
        config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1,
    )
    services = ["system.ai.claude-opus-5-5"]
    persistent = pricing.price_cache_path(v2.APP_DIR / "price-cache", "workspace.example")
    persistent.parent.mkdir(parents=True, exist_ok=True)
    # The cache is cold (no rates) but a recent failure is stamped: the mtime
    # is pinned a second in the past so no touch/time clock race can leave it
    # in the future, which the recency check rejects.
    stamp = persistent.with_suffix(".refresh-failed")
    stamp.touch()
    recent = time.time() - 1
    os.utime(stamp, (recent, recent))
    assert _launch_wait(config.AGENT_CLAUDE, services) is None
    # Ten minutes later the stamp is stale and the wait returns.

    os.utime(persistent.with_suffix(".refresh-failed"), (time.time() - 700, time.time() - 700))
    assert (
        _launch_wait(config.AGENT_CLAUDE, services) == v2.APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS
    )


def test_refresh_failure_writes_the_stamp(monkeypatch, tmp_path):
    """A failing rates refresh stamps the persistent cache, so the next launch skips."""
    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    monkeypatch.setenv(
        config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
        config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1,
    )
    persistent = pricing.price_cache_path(v2.APP_DIR / "price-cache", "workspace.example")

    def failing_fetch(*_args, **_kwargs):
        raise RuntimeError("rates down")

    # The real refresh swallows the fetch error, as it does in production.
    monkeypatch.setattr(v2, "fetch_endpoint_rates", failing_fetch)
    v2._start_savings_price_refresh(
        "workspace.example",
        "token",
        ["system.ai.claude-opus-5-5"],
        tmp_path / "session.json",
        join_timeout=8.0,
        persistent_cache=persistent,
    )
    assert persistent.with_suffix(".refresh-failed").exists()


def test_refresh_success_clears_the_stamp(monkeypatch, tmp_path):
    """A rates refresh that answers clears the stamp, so later launches wait again."""
    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    persistent = pricing.price_cache_path(v2.APP_DIR / "price-cache", "workspace.example")
    persistent.parent.mkdir(parents=True)
    persistent.with_suffix(".refresh-failed").touch()
    monkeypatch.setattr(v2, "fetch_endpoint_rates", lambda *_, **__: ([], None))
    v2._start_savings_price_refresh(
        "workspace.example",
        "token",
        ["system.ai.claude-opus-5-5"],
        tmp_path / "session.json",
        join_timeout=8.0,
        persistent_cache=persistent,
    )
    assert not persistent.with_suffix(".refresh-failed").exists()


def test_refresh_past_its_deadline_clears_the_stamp_after_late_rates(monkeypatch, tmp_path):
    """The launch stops waiting, but a later response still warms prices and clears its stamp."""
    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    persistent = pricing.price_cache_path(v2.APP_DIR / "price-cache", "workspace.example")
    session = tmp_path / "session.json"
    release = threading.Event()
    started = threading.Event()
    workers = []

    def delayed_fetch(*_args, timeout, **_kwargs):
        workers.append(threading.current_thread())
        started.set()
        # Model a one-second response after the 50 ms launch wait, without sleeping for it.
        if not release.wait(5) or timeout < 1:
            return [], "endpoint rates timed out"
        return [
            {
                "model_service": "system.ai.claude-opus-5-5",
                "costs": [
                    {"unit": "USD", "token_costs": [{"token_type": "TOKEN_TYPE_INPUT", "cost": 1}]}
                ],
            }
        ], None

    monkeypatch.setattr(v2, "fetch_endpoint_rates", delayed_fetch)
    try:
        v2._start_savings_price_refresh(
            "workspace.example",
            "token",
            ["system.ai.claude-opus-5-5"],
            session,
            join_timeout=0.05,
            persistent_cache=persistent,
        )
        assert started.wait(2)
        assert persistent.with_suffix(".refresh-failed").exists()
        assert pricing.read_price_cache(session) is None
    finally:
        release.set()
        for worker in workers:
            worker.join(5)
            assert not worker.is_alive()
    expected = {"claude-opus-5-5": pricing.ModelPrice(input=Decimal(1))}
    assert pricing.read_price_cache(session) == expected
    assert pricing.read_price_cache(persistent) == expected
    assert not persistent.with_suffix(".refresh-failed").exists()


def test_answered_refresh_with_a_slow_session_write_does_not_write_the_stamp(monkeypatch, tmp_path):
    """The API answered, so a session-cache write still waiting at the deadline is not stamped."""
    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    persistent = pricing.price_cache_path(v2.APP_DIR / "price-cache", "workspace.example")
    monkeypatch.setattr(v2, "fetch_endpoint_rates", lambda *_, **__: ([], None))
    release = threading.Event()
    original_write = pricing.write_price_cache

    def slow_write(*args, **kwargs):
        # The session cache's lock is held elsewhere past the launch's deadline.
        release.wait(5)
        return original_write(*args, **kwargs)

    monkeypatch.setattr(v2.pricing, "write_price_cache", slow_write)
    started_before = set(threading.enumerate())
    try:
        v2._start_savings_price_refresh(
            "workspace.example",
            "token",
            ["system.ai.claude-opus-5-5"],
            tmp_path / "session.json",
            join_timeout=0.5,
            persistent_cache=persistent,
        )
        assert not persistent.with_suffix(".refresh-failed").exists()
    finally:
        release.set()
        for thread in set(threading.enumerate()) - started_before:
            if thread.name == "ug-savings-prices":
                thread.join(5)


@pytest.mark.parametrize(
    ("seeded", "waits"),
    [((), True), (("claude-opus-5-5",), True), (("claude-opus-5-5", "claude-sonnet-5-5"), False)],
    ids=["cold", "partly-seeded", "fully-seeded"],
)
def test_launch_waits_until_the_seed_covers_every_service(monkeypatch, tmp_path, seeded, waits):
    """A launch waits for rates unless the seeded cache already covers every service."""
    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    services = ["system.ai.claude-opus-5-5", "system.ai.claude-sonnet-5-5"]
    persistent = pricing.price_cache_path(tmp_path / "price-cache", "workspace.example")
    price = pricing.ModelPrice(input="1", output="2")
    pricing.write_price_cache(persistent, dict.fromkeys(seeded, price))

    plan = v2._prepare_launch_price_refresh(
        config.AGENT_CLAUDE,
        "workspace.example",
        services,
        tmp_path / "launch.json",
        prompt_route_launch=True,
    )
    assert plan.join_timeout == (v2.APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS if waits else None)


def test_bounded_wait_keeps_the_full_request_timeout(monkeypatch, tmp_path):
    """Only the launch's join is bounded; the rates request keeps its own timeout."""
    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    timeouts = []

    def recording_fetch(*_args, timeout, **_kwargs):
        timeouts.append(timeout)
        return [], None

    monkeypatch.setattr(v2, "fetch_endpoint_rates", recording_fetch)
    v2._start_savings_price_refresh(
        "workspace.example",
        "token",
        ["system.ai.claude-opus-5-5"],
        tmp_path / "session.json",
        join_timeout=8.0,
        persistent_cache=pricing.price_cache_path(tmp_path / "price-cache", "workspace.example"),
    )
    assert timeouts == [v2.routing.REQUEST_TIMEOUT_S]


def test_future_stamp_does_not_skip_the_wait(tmp_path):
    """A stamp from a skewed clock, dated in the future, does not suppress the wait."""
    persistent = tmp_path / "prices.json"
    stamp = persistent.with_suffix(".refresh-failed")
    stamp.touch()
    os.utime(stamp, (time.time() + 3600, time.time() + 3600))
    assert not v2._refresh_failed_recently(persistent)


def test_local_write_failure_does_not_write_the_stamp(monkeypatch, tmp_path):
    """Only a rates-API failure stamps; a failed local cache write does not."""
    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    persistent = pricing.price_cache_path(v2.APP_DIR / "price-cache", "workspace.example")
    monkeypatch.setattr(v2, "fetch_endpoint_rates", lambda *_, **__: ([], None))

    def failing_write(*_args, **_kwargs):
        raise OSError("lock timeout")

    monkeypatch.setattr(v2.pricing, "write_price_cache", failing_write)
    v2._start_savings_price_refresh(
        "workspace.example",
        "token",
        ["system.ai.claude-opus-5-5"],
        tmp_path / "session.json",
        join_timeout=8.0,
        persistent_cache=persistent,
    )
    assert not persistent.with_suffix(".refresh-failed").exists()


@pytest.mark.parametrize(
    ("role", "records"),
    [
        ("ug-smart-router:worker", True),
        ("general-purpose", True),
        (None, True),
        ("ug-smart-router:reviewer", False),
        ("someplugin:worker", False),
    ],
    ids=["worker", "general-purpose", "untyped", "reviewer", "foreign-namespace"],
)
def test_record_owner_pick_records_only_worker_and_unnamed_owners(
    tmp_path, monkeypatch, role, records
):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "_claude_request_matches", lambda *_args: True)
    tool_input = {"prompt": "work"} | ({"subagent_type": role} if role else {})
    payload = {"session_id": "s1", "tool_input": tool_input}
    task = orchestrator._session_file(payload, "task")
    task.write_text("first request")
    first_digest = orchestrator.owner_task_digest(payload)
    pick = orchestrator._session_file(payload, "pick")

    first = orchestrator.record_owner_pick(
        payload,
        routing.RoutingDecision(model="first"),
        agent=AGENT_CLAUDE,
        task_sha256=first_digest,
    )
    if not records:
        assert first is None
        assert not pick.exists()
        return
    assert first.model == "first"
    again = orchestrator.record_owner_pick(
        payload,
        routing.RoutingDecision(model="other"),
        agent=AGENT_CLAUDE,
        task_sha256=first_digest,
    )
    assert again.model == "first"

    task.write_text("second request")
    second_digest = orchestrator.owner_task_digest(payload)
    replaced = orchestrator.record_owner_pick(
        payload,
        routing.RoutingDecision(model="second"),
        agent=AGENT_CLAUDE,
        task_sha256=second_digest,
    )
    assert replaced.model == "second"
    assert json.loads(pick.read_text())["task_sha256"] == second_digest


def test_claude_reviewer_owner_reuses_the_prompt_pick_without_a_second_route(tmp_path, monkeypatch):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "selective_decline", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        v2, "request_claude_routing_decision", lambda *_a, **_k: pytest.fail("re-routed")
    )
    payload = {
        "session_id": "s1",
        "tool_use_id": "t1",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "ug-smart-router:reviewer", "prompt": "Do the task."},
    }
    orchestrator._session_file(payload, "pick").write_text(json.dumps({"model": "prompt-pick"}))

    output = v2.route_claude_subagent(
        payload,
        workspace="https://example.com",
        token="token",
        available_models=["prompt-pick", "other"],
    )

    assert output["model"] == "prompt-pick"


@pytest.mark.parametrize(
    ("pick_rate", "declined"),
    [(4, False), (10, True), (12, True)],
    ids=["under-half-of-root", "at-root-cost", "above-root-cost"],
)
def test_claude_reviewer_pinned_pick_is_declined_only_at_or_above_the_root_cost(
    tmp_path, monkeypatch, pick_rate, declined
):
    def price(value):
        rate = Decimal(value)
        return pricing.ModelPrice(input=rate, output=rate, cache_read=rate, cache_write_5m=rate)

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": price(10), "prompt-pick": price(pick_rate)}),
    )
    monkeypatch.setattr(
        v2, "request_claude_routing_decision", lambda *_a, **_k: pytest.fail("re-routed")
    )
    payload = {
        "session_id": "s1",
        "tool_use_id": "t1",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "ug-smart-router:reviewer", "prompt": "Do the task."},
    }
    orchestrator._session_file(payload, "pick").write_text(json.dumps({"model": "prompt-pick"}))

    output = v2.route_claude_subagent(
        payload,
        workspace="https://example.com",
        token="token",
        available_models=["prompt-pick", "other"],
    )

    if declined:
        assert output == {"deny": orchestrator.SELECTIVE_DECLINE_REASON}
    else:
        assert output["model"] == "prompt-pick"


def test_savings_refresh_prices_a_catalog_qualified_claude_root(tmp_path, monkeypatch):
    root = "catalog.schema.claude-opus-5-5"
    path = tmp_path / "prices.json"
    queried = []

    def rates(_workspace, _token, names, **_kwargs):
        queried.append(names)
        return [
            {
                "model_service": root,
                "costs": [
                    {
                        "unit": "USD",
                        "token_costs": [
                            {"token_type": "TOKEN_TYPE_INPUT", "cost": "4"},
                            {"token_type": "TOKEN_TYPE_OUTPUT", "cost": "20"},
                            {"token_type": "TOKEN_TYPE_CACHE_READ", "cost": "0.2"},
                        ],
                    }
                ],
            }
        ], None

    monkeypatch.setattr(v2, "fetch_endpoint_rates", rates)
    result = v2._refresh_savings_prices("workspace.example", "test-token", [root], path)
    assert result == v2.RefreshResult.WROTE
    assert queried == [[root]]
    assert pricing.read_price_cache(path)[pricing.model_key(root)] == pricing.ModelPrice(
        input=Decimal("4"), output=Decimal("20"), cache_read=Decimal("0.2")
    )


def test_savings_refresh_does_not_price_from_another_hosted_source(tmp_path, monkeypatch):
    root = "system.ai.claude-opus-5-5"
    other = "system.ai.claude-sonnet-5"
    path = tmp_path / "prices.json"
    queried = []

    def rates(_workspace, _token, names, **_kwargs):
        queried.extend(names)
        return [
            {
                "model_service": other,
                "costs": [
                    {
                        "unit": "USD",
                        "token_costs": [{"token_type": "TOKEN_TYPE_INPUT", "cost": "4"}],
                    }
                ],
            }
        ], None

    monkeypatch.setattr(v2, "fetch_endpoint_rates", rates)
    assert (
        v2._refresh_savings_prices("workspace.example", "test-token", [root], path)
        == v2.RefreshResult.WROTE
    )
    assert queried == [root]
    assert pricing.read_price_cache(path) is None


@pytest.mark.parametrize("parent_off", [False, True])
def test_prompt_launch_uses_its_own_revision_before_its_session_exists(
    monkeypatch, tmp_path, parent_off
):
    controls = tmp_path / "parent-controls.json"
    controls.write_text(
        json.dumps(dict.fromkeys(config.SMART_ROUTING_ENV_KEYS, "0") if parent_off else {})
    )
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    session_env.record_session_revision("subagent_orch_v0")
    monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "subagent_orch_v3")
    with config.version_scope():
        previous = config.apply_config(agent="claude")
        try:
            assert v2._launch_prompt_route("claude", [], None).route_options is True
        finally:
            v2.restore_smart_routing_env(previous)


def test_mod_route_carries_explanation_and_decision_id(tmp_path, monkeypatch):
    decisions = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", decisions)
    explanation = {
        "selected_model": "model-b",
        "summary": "Chosen by a refinement rule.",
        "task_understanding": [],
        "models": [
            {
                "id": "model-b",
                "name": "Model B",
                "selected": True,
                "considered": True,
                "reason": "Best fit.",
            }
        ],
    }
    monkeypatch.setattr(
        routing.urllib.request,
        "urlopen",
        lambda *_a, **_kw: io.BytesIO(
            json.dumps(
                {
                    "route_selection": [
                        {
                            "route_option": {"model": "model-b"},
                            "params": {"routing_explanation": explanation},
                        }
                    ]
                }
            ).encode()
        ),
    )
    output = v2.route_claude_subagent(
        {
            "session_id": "s1",
            "tool_use_id": "t1",
            "tool_name": "Agent",
            "tool_input": {"prompt": "Inspect the parser"},
        },
        workspace="https://example.com",
        token="token",
        available_models=["model-b"],
        audit_decision=True,
    )
    record = json.loads(decisions.read_text())
    assert record["explanation"] == explanation
    assert output["explanation_summary"] == explanation["summary"]
    (logged,) = session_log.read_decisions("claude", "s1")
    assert output["decision_id"] == logged["decision_id"]
    assert "decision_file" not in output


@pytest.mark.parametrize(
    ("agent", "tool_args", "launch_model"),
    [
        (config.AGENT_CLAUDE, ["--model", "opus"], None),
        (config.AGENT_CLAUDE, [], "opus"),
        (config.AGENT_CLAUDE, ["-p", "do it"], None),
        (config.AGENT_CODEX, ["--model", "glm-5-3"], None),
        (config.AGENT_CODEX, ["exec", "do it"], None),
        (config.AGENT_CODEX, ["-c", "model=gpt-6-luna"], None),
        (config.AGENT_CODEX, ["--config", "model=gpt-6-luna"], None),
        (config.AGENT_CODEX, ["-p", "team"], None),
    ],
    ids=[
        "claude-forwarded-model",
        "claude-launch-model",
        "claude-print",
        "codex-model",
        "codex-exec",
        "codex-config-model",
        "codex-config-model-long",
        "codex-profile",
    ],
)
def test_pinned_and_headless_launches_wait_for_no_prompt_route_rates(
    monkeypatch, tmp_path, agent, tool_args, launch_model
):
    """A pinned or headless launch neither prompt-routes nor waits for its rates.

    The prompt route replaces the session's own model choice, so a pinned root
    model (ug's ``--model`` or a forwarded flag) keeps it off; a headless run
    (Claude ``--print``, Codex ``exec``) has no turn to hand a delegated answer
    back through. Neither waits for the rates only a prompt route prices its
    first turn with, while the unpinned interactive launch still does.
    """
    monkeypatch.setattr(v2, "APP_DIR", tmp_path)
    monkeypatch.setenv(
        config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
        config.SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL,
    )
    services = ["system.ai.claude-opus-5-5", "system.ai.claude-sonnet-5-5"]
    assert _launch_wait(agent, services, tool_args=tool_args, launch_model=launch_model) is None
    assert _launch_wait(agent, services) == v2.APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS


def _enable_hook_session(monkeypatch, tmp_path):
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    controls = tmp_path / "session.env"
    controls.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(controls))


@pytest.mark.parametrize("stall_at", ["controls", "auth"])
def test_inflight_mod_attempt_stops_legacy_reentry_but_not_unseen_spawns(
    monkeypatch, tmp_path, stall_at
):
    from ucode import cli

    _enable_hook_session(monkeypatch, tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    call = {
        "session_id": "s1",
        "tool_use_id": "reentry-1",
        "tool_name": "Agent",
        "tool_input": {"prompt": "inspect parser"},
    }
    hook = ["claude-router-hook", "route-subagent", "--host", "https://routing.invalid"]
    legacy_results = []
    entered = False
    original_environment = cli.effective_environment

    def reenter():
        nonlocal entered
        if not entered:
            entered = True
            legacy_results.append(CliRunner().invoke(cli.app, hook, input=json.dumps(call)))

    def environment(*args, **kwargs):
        if stall_at == "controls":
            reenter()
        return original_environment(*args, **kwargs)

    def auth(*_args, **_kwargs):
        if stall_at == "auth":
            reenter()
        return "token"

    monkeypatch.setattr(cli, "effective_environment", environment)
    monkeypatch.setattr(cli, "_router_hook_token", auth)
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_a, **_k: (routing.RoutingDecision(model="sonnet"), None),
    )
    mod = CliRunner().invoke(
        cli.app,
        ["claude-router-hook", "route-subagent-mod", "--host", "https://routing.invalid"],
        input=json.dumps({**call, "_legacy_hook_registered": True}),
    )
    assert mod.exit_code == 0, mod.output
    assert len(legacy_results) == 1
    assert legacy_results[0].exit_code == 0, legacy_results[0].output
    assert legacy_results[0].stdout == ""

    unseen = CliRunner().invoke(cli.app, hook, input=json.dumps({**call, "tool_use_id": "unseen"}))
    assert unseen.exit_code == 0, unseen.output
    output = json.loads(unseen.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] == "allow"
    assert output["updatedInput"]["subagent_type"].startswith("ug-smart-router:ucode-route-sonnet-")


@pytest.mark.parametrize(
    "tool_input", [{"fork": True}, {"resume": "prior-child"}], ids=["fork", "resume"]
)
@pytest.mark.parametrize("orchestrator_on", [True, False], ids=["deny", "pass-through"])
def test_legacy_hook_enforces_nested_policy_before_claimed_mod_route(
    monkeypatch, tmp_path, tool_input, orchestrator_on
):
    from ucode import cli

    _enable_hook_session(monkeypatch, tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1" if orchestrator_on else "0")
    call = {
        "session_id": "s1",
        "agent_id": "child",
        "tool_use_id": "nested-call",
        "tool_name": "Agent",
        "tool_input": tool_input,
    }
    hook = ["claude-router-hook", "route-subagent", "--host", "https://routing.invalid"]
    token_lookup = Mock(side_effect=AssertionError("unexpected token lookup"))
    monkeypatch.setattr(cli, "_router_hook_token", token_lookup)
    original_environment = cli.effective_environment
    legacy_results = []
    entered = False

    def environment(*args, **kwargs):
        nonlocal entered
        if not entered:
            entered = True
            legacy_results.append(CliRunner().invoke(cli.app, hook, input=json.dumps(call)))
        return original_environment(*args, **kwargs)

    monkeypatch.setattr(cli, "effective_environment", environment)
    mod = CliRunner().invoke(
        cli.app,
        ["claude-router-hook", "route-subagent-mod", "--host", "https://routing.invalid"],
        input=json.dumps({**call, "_legacy_hook_registered": True}),
    )
    assert mod.exit_code == 0, mod.output
    assert len(legacy_results) == 1
    legacy = legacy_results[0]
    assert legacy.exit_code == 0, legacy.output
    if orchestrator_on:
        assert legacy.stdout, "legacy hook must refuse the nested spawn"
        assert json.loads(legacy.stdout) == orchestrator.deny_output(
            orchestrator.NESTED_SPAWN_DENIAL
        )
        assert json.loads(mod.stdout) == {"deny": orchestrator.NESTED_SPAWN_DENIAL}
    else:
        assert legacy.stdout == ""
        assert json.loads(mod.stdout) == {}
        unseen = CliRunner().invoke(
            cli.app, hook, input=json.dumps({**call, "tool_use_id": "unseen-nested-call"})
        )
        assert unseen.exit_code == 0, unseen.output
        assert json.loads(unseen.stdout) == {}
    token_lookup.assert_not_called()


@pytest.mark.parametrize("legacy_hook_registered", [True, None, False])
def test_expired_mod_attempt_stops_the_retained_legacy_hook(
    monkeypatch, tmp_path, legacy_hook_registered
):
    from ucode import cli

    _enable_hook_session(monkeypatch, tmp_path)
    fetched = []

    def auth(*_args, **_kwargs):
        fetched.append(True)
        return "token"

    monkeypatch.setattr(cli, "_router_hook_token", auth)
    monkeypatch.setattr(
        v2, "request_claude_routing_decision", lambda *_a, **_k: (None, "routing failed")
    )
    call = {
        "session_id": "s1",
        "tool_use_id": "t1",
        "tool_name": "Agent",
        "tool_input": {"prompt": "inspect parser"},
    }
    marker = orchestrator._mod_route_marker(call)
    hook = ["claude-router-hook", "--host", "https://routing.invalid"]
    # The mod's settings read used the routing time; the hook keeps only its emission margin.
    mod_call = {**call, "_routing_timeout_ms": 2000}
    if legacy_hook_registered is not None:
        mod_call["_legacy_hook_registered"] = legacy_hook_registered
    mark = CliRunner().invoke(
        cli.app, [hook[0], "route-subagent-mod", *hook[1:]], input=json.dumps(mod_call)
    )
    assert mark.exit_code == 0, mark.output
    assert mark.stdout == ""
    # Only a mod that verified no legacy hook leaves the call unmarked.
    assert marker.is_file() is (legacy_hook_registered is not False)
    legacy = CliRunner().invoke(
        cli.app, [hook[0], "route-subagent", *hook[1:]], input=json.dumps(call)
    )
    assert legacy.exit_code == 0, legacy.output
    assert legacy.stdout == ""
    assert fetched == ([] if legacy_hook_registered is not False else [True])
    assert not marker.is_file()


@pytest.mark.parametrize(
    ("command", "event", "stalled"),
    [
        ("claude-router-hook", "route-subagent-mod", "auth"),
        ("claude-router-hook", "route-subagent-mod", "attachments"),
        ("claude-router-hook", "route-subagent-mod", "selection"),
        ("claude-router-hook", "route-subagent", "auth"),
        ("claude-router-hook", "route-subagent", "selection"),
        ("codex-router-hook", "route-subagent", "auth"),
        ("codex-router-hook", "route-subagent", "attachments"),
        ("codex-router-hook", "route-subagent", "selection"),
        ("claude-router-hook", "route-subagent", "owner"),
    ],
)
def test_spawn_hook_drops_a_late_pick(monkeypatch, tmp_path, command, event, stalled):
    from ucode import cli
    from ucode.smart_routing import codex_routing

    _enable_hook_session(monkeypatch, tmp_path)
    if event != "route-subagent-mod":
        monkeypatch.setattr(routing, "SPAWN_ROUTE_BUDGET_S", 0.25)
    decisions = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", decisions)
    release = threading.Event()
    reached = threading.Event()

    def stage(name):
        if name == stalled:
            reached.set()
            if name == "owner":
                # The owner write outlives the budget, then reports that nothing was published.
                time.sleep(0.4)
            else:
                release.wait(5)

    def auth(*args, **kwargs):
        stage("auth")
        return "token"

    def attachments(*args, **kwargs):
        stage("attachments")
        return None, 1.0

    def select(*args, **kwargs):
        stage("selection")
        return routing.RoutingDecision(model="late-model", rationale="late"), None

    monkeypatch.setattr(cli, "_router_hook_token", auth)
    monkeypatch.setattr(v2, "routing_payload_within", attachments)
    monkeypatch.setattr(codex_routing, "routing_payload_within", attachments)
    monkeypatch.setattr(v2, "request_claude_routing_decision", select)
    monkeypatch.setattr(codex_routing, "request_routing_decision", select)
    monkeypatch.setattr(orchestrator, "record_owner_pick", lambda *a, **k: stage("owner"))
    payload = {
        "session_id": "s1",
        "tool_use_id": "t1",
        "tool_name": "spawn_agent" if command == "codex-router-hook" else "Agent",
        "tool_input": {"prompt": "inspect parser", "subagent_type": "general-purpose"},
        # The mod has 2.25 s left; after its emission margin, every stage shares 0.25 s.
        "_routing_timeout_ms": 2250,
    }
    try:
        started = time.monotonic()
        result = CliRunner().invoke(
            cli.app,
            [command, event, "--host", "https://routing.invalid"],
            input=json.dumps(payload),
        )
        # The stalled stage waits up to five seconds; the hook must return on its budget.
        elapsed = time.monotonic() - started
        assert elapsed < 4.0, elapsed
        assert result.exit_code == 0, result.output
        assert reached.is_set()
        assert "late-model" not in result.stdout
        assert not decisions.exists()
        if command == "claude-router-hook":
            assert result.stdout == ""
    finally:
        release.set()
        # The abandoned routing worker runs the later stages; let it finish inside the test.
        for thread in threading.enumerate():
            if thread.name == "ug-route-deadline":
                thread.join(5)


def _incident_spawn(row):
    tool = next(block for block in row["message"]["content"] if block.get("name") == "Agent")
    return {
        "session_id": row["session_id"],
        "agent_id": row["agent_id"],
        "tool_use_id": tool["id"],
        "tool_name": tool["name"],
        "tool_input": tool["input"],
    }


def _nested_spawn_incident():
    return json.loads(
        (Path(__file__).parent / "fixtures" / "claude_nested_spawn_incident.json").read_text()
    )


@pytest.mark.parametrize(
    "hook_output,registered,marked",
    [(False, True, True), (False, False, False), (True, True, False)],
)
def test_nested_spawn_refusal_marks_native_attempt(
    monkeypatch, tmp_path, hook_output, registered, marked
):
    _enable_hook_session(monkeypatch, tmp_path)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    payload = _incident_spawn(_nested_spawn_incident()["nested_spawn"])
    payload["_legacy_hook_registered"] = registered
    result = v2.installed_skill_refusal(payload, hook_output=hook_output)
    expected = (
        orchestrator.deny_output(orchestrator.NESTED_SPAWN_DENIAL)
        if hook_output
        else {"deny": orchestrator.NESTED_SPAWN_DENIAL}
    )
    assert result == expected
    assert orchestrator.consume_mod_route(payload) is marked


def test_nested_spawn_is_preserved_when_caller_agents_are_active(monkeypatch, tmp_path):
    _enable_hook_session(monkeypatch, tmp_path)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    agents = tmp_path / ".claude" / "agents"
    agents.mkdir(parents=True)
    (agents / "custom-reviewer.md").write_text("Review changes.")
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Agent",
                            "input": {"subagent_type": "custom-reviewer"},
                        }
                    ]
                }
            }
        )
        + "\n"
    )
    payload = _incident_spawn(_nested_spawn_incident()["nested_spawn"])
    payload.update({"cwd": str(tmp_path), "transcript_path": str(transcript)})
    payload["tool_input"]["subagent_type"] = "general-purpose"
    resolve = Mock(return_value=None)
    monkeypatch.setattr(routing, "resolve_spawn_route", resolve)
    assert orchestrator.caller_agents_active(payload)
    assert v2.installed_skill_refusal(payload, hook_output=False) is None
    assert (
        v2.route_claude_subagent(
            payload, workspace="https://example.com", token="token", available_models=["model"]
        )
        is None
    )
    resolve.assert_called_once()


@pytest.mark.parametrize("appended", [False, True], ids=["same-scan", "later-scan"])
def test_caller_agent_after_skill_keeps_nested_spawn(skill_session, monkeypatch, appended):
    _enable_hook_session(monkeypatch, skill_session)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    agents = skill_session / ".claude" / "agents"
    agents.mkdir(parents=True)
    (agents / "custom-reviewer.md").write_text("Review changes.")
    caller = {
        "message": {
            "content": [
                {"type": "tool_use", "name": "Agent", "input": {"subagent_type": "custom-reviewer"}}
            ]
        }
    }
    transcript = _write_lines(
        skill_session / "transcript.jsonl",
        _skill_call(_INSTALLED_SKILL),
        *([] if appended else [caller]),
    )
    payload = _incident_spawn(_nested_spawn_incident()["nested_spawn"])
    payload.update({"cwd": str(skill_session), "transcript_path": str(transcript)})
    payload["tool_input"]["subagent_type"] = "general-purpose"
    assert orchestrator.installed_skill_active(payload)
    if appended:
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(caller) + "\n")
    assert v2.installed_skill_refusal(payload, hook_output=False) is None
    assert orchestrator.installed_skill_active(payload)
    assert orchestrator.caller_agents_active(payload)
    resolve = Mock(return_value=None)
    monkeypatch.setattr(routing, "resolve_spawn_route", resolve)
    assert (
        v2.route_claude_subagent(
            payload, workspace="https://example.com", token="token", available_models=["model"]
        )
        is None
    )
    resolve.assert_called_once()


@pytest.mark.parametrize("event", ["route-subagent", "route-subagent-mod"])
@pytest.mark.parametrize(
    "tool_input",
    [
        {"subagent_type": "fork"},
        {"subagentType": "fork"},
        {"fork": True},
        {"resume": "prior-child"},
        {"subagent_type": "general-purpose", "resume": "prior-child"},
    ],
    ids=["fork", "subagentType-fork", "fork-true", "resume", "typed-resume"],
)
@pytest.mark.parametrize("tool_name", ["Agent", "Task"])
@pytest.mark.parametrize("orchestrator_on", [False, True], ids=["off", "on"])
def test_nested_fork_or_resume_skips_token_lookup(
    monkeypatch, tmp_path, event, tool_input, tool_name, orchestrator_on
):
    from ucode import cli

    _enable_hook_session(monkeypatch, tmp_path)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1" if orchestrator_on else "0")
    token_lookup = Mock(return_value="token")
    resolve = Mock(return_value=None)
    monkeypatch.setattr(cli, "_router_hook_token", token_lookup)
    monkeypatch.setattr(routing, "resolve_spawn_route", resolve)
    payload = _incident_spawn(_nested_spawn_incident()["nested_spawn"])
    payload["tool_name"] = tool_name
    payload["tool_input"] = tool_input
    expected = orchestrator.deny_output(orchestrator.NESTED_SPAWN_DENIAL) if orchestrator_on else {}
    assert v2.installed_skill_refusal(payload, hook_output=True) == expected
    result = CliRunner().invoke(
        cli.app,
        ["claude-router-hook", event, "--host", "https://routing.invalid"],
        input=json.dumps(payload),
    )
    assert result.exit_code == 0, result.output
    if orchestrator_on and event == "route-subagent-mod":
        expected = {"deny": orchestrator.NESTED_SPAWN_DENIAL}
    assert json.loads(result.stdout) == expected
    token_lookup.assert_not_called()
    resolve.assert_not_called()
    payload.pop("agent_id")
    assert v2.installed_skill_refusal(payload, hook_output=True) is None
    if event == "route-subagent" and not orchestrator_on:
        monkeypatch.setattr(cli, "_router_hook_token", lambda *_args, **_kwargs: "token")
        resolve = Mock(return_value=None)
        monkeypatch.setattr(routing, "resolve_spawn_route", resolve)
        result = CliRunner().invoke(
            cli.app,
            ["claude-router-hook", event, "--host", "https://routing.invalid"],
            input=json.dumps(payload),
        )
        assert result.exit_code == 0, result.output
        assert result.stdout == ""
        resolve.assert_called_once()


@pytest.mark.parametrize(
    "case",
    json.loads((Path(__file__).parent / "fixtures" / "fork_resume_cases.json").read_text()),
    ids=lambda case: case["name"],
)
def test_fork_resume_predicate_cases(case):
    payload = {"agent_id": "child", "tool_name": "Agent", "tool_input": case["input"]}
    assert v2._nested_fork_or_resume(payload) is case["expected"]


def test_route_validation_event_still_validates(monkeypatch, tmp_path):
    from ucode import cli

    _enable_hook_session(monkeypatch, tmp_path)
    token_lookup = Mock(return_value="token")
    validate = Mock(return_value={"routing_disabled": False})
    monkeypatch.setattr(cli, "_router_hook_token", token_lookup)
    monkeypatch.setattr(v2, "validate_claude_model_list", validate)
    result = CliRunner().invoke(
        cli.app,
        [
            "claude-router-hook",
            claude_hooks.ROUTE_VALIDATION_MOD_EVENT,
            "--host",
            "https://routing.invalid",
        ],
        input=json.dumps({"session_id": "s1"}),
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"routing_disabled": False}
    token_lookup.assert_called_once()
    validate.assert_called_once()


@pytest.mark.parametrize("tool_name", ["Agent", "Task"])
def test_nested_spawn_repeat_preflight_denial_is_stable(monkeypatch, tmp_path, tool_name):
    _enable_hook_session(monkeypatch, tmp_path)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    payload = _incident_spawn(_nested_spawn_incident()["nested_spawn"])
    payload["tool_name"] = tool_name
    expected = {"deny": orchestrator.NESTED_SPAWN_DENIAL}
    assert v2.installed_skill_refusal(payload, hook_output=False) == expected
    assert v2.installed_skill_refusal(payload, hook_output=False) == expected


@pytest.mark.parametrize("shape", ["fork", "resume"])
def test_nested_non_spawn_fork_or_resume_reaches_resolver(monkeypatch, tmp_path, shape):
    _enable_hook_session(monkeypatch, tmp_path)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    payload = _incident_spawn(_nested_spawn_incident()["nested_spawn"])
    payload["tool_name"] = "Other"
    payload["tool_input"] = {
        "prompt": "inspect",
        **({"subagent_type": "fork"} if shape == "fork" else {"resume": "prior-child"}),
    }
    resolve = Mock(return_value=None)
    monkeypatch.setattr(routing, "resolve_spawn_route", resolve)
    assert v2.installed_skill_refusal(payload, hook_output=False) is None
    assert (
        v2.route_claude_subagent(
            payload, workspace="https://example.com", token="token", available_models=["model"]
        )
        is None
    )
    resolve.assert_called_once()


@pytest.mark.parametrize("event", ["route-subagent", "route-subagent-mod"])
def test_nested_spawn_is_denied_before_token_lookup(monkeypatch, tmp_path, event):
    from ucode import cli

    _enable_hook_session(monkeypatch, tmp_path)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    token_lookup = Mock(return_value=None)
    monkeypatch.setattr(cli, "_router_hook_token", token_lookup)
    incident = _nested_spawn_incident()
    payload = _incident_spawn(incident["nested_spawn"])
    assert payload["agent_id"] == incident["skill_spawn"]["task_id"]
    result = CliRunner().invoke(
        cli.app,
        ["claude-router-hook", event, "--host", "https://routing.invalid"],
        input=json.dumps(payload),
    )
    assert result.exit_code == 0
    assert result.stdout
    expected = (
        orchestrator.deny_output(orchestrator.NESTED_SPAWN_DENIAL)
        if event == "route-subagent"
        else {"deny": orchestrator.NESTED_SPAWN_DENIAL}
    )
    assert json.loads(result.stdout) == expected
    token_lookup.assert_not_called()


@pytest.mark.parametrize(
    "environment,session,denied",
    [("1", None, True), ("0", None, False), ("1", "0", False), ("0", "1", True)],
    ids=["incident", "env-off", "session-off", "session-on"],
)
def test_nested_spawn_follows_orchestrator_controls(
    monkeypatch, tmp_path, environment, session, denied
):
    _enable_hook_session(monkeypatch, tmp_path)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", environment)
    if session is not None:
        (tmp_path / "session.env").write_text(
            json.dumps({"ENABLE_SMART_ROUTER_ORCHESTRATOR": session})
        )
    payload = _incident_spawn(_nested_spawn_incident()["nested_spawn"])
    payload["tool_input"]["subagent_type"] = "general-purpose"
    resolve = Mock(return_value=None)
    monkeypatch.setattr(routing, "resolve_spawn_route", resolve)
    expected = {"deny": orchestrator.NESTED_SPAWN_DENIAL} if denied else None
    assert v2.installed_skill_refusal(payload, hook_output=False) == expected
    if not denied:
        assert (
            v2.route_claude_subagent(
                payload, workspace="https://example.com", token="token", available_models=["model"]
            )
            is None
        )
    assert resolve.call_count == (0 if denied else 1)


@pytest.mark.parametrize("event", ["route-subagent", "route-subagent-mod"])
def test_nested_spawn_hook_is_empty_when_routing_off(monkeypatch, tmp_path, event):
    from ucode import cli

    _enable_hook_session(monkeypatch, tmp_path)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "0")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "0")
    token_lookup = Mock(return_value=None)
    monkeypatch.setattr(cli, "_router_hook_token", token_lookup)
    payload = _incident_spawn(_nested_spawn_incident()["nested_spawn"])
    result = CliRunner().invoke(
        cli.app,
        ["claude-router-hook", event, "--host", "https://routing.invalid"],
        input=json.dumps(payload),
    )
    assert result.exit_code == 0
    assert result.stdout == ""
    token_lookup.assert_not_called()


def _revision_route(payload, **kwargs):
    # The mod applies a pick by its tool_use_id and sends its start clock with every spawn.
    payload = {
        "tool_use_id": "call-test",
        "_routing_cutoff_epoch_ms": (time.time() + 60) * 1000,
        **payload,
    }
    kwargs.setdefault("workspace", "https://example.com")
    kwargs.setdefault("token", "token")
    kwargs.setdefault("available_models", ["model"])
    return v2.route_claude_subagent(payload, **kwargs)


_FAIL_CLOSED_REVISION = config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED


def _record_test_revision(monkeypatch, tmp_path, revision):
    _enable_hook_session(monkeypatch, tmp_path)
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv(session_env.CLAUDE_SESSION_ID_ENV_VAR, "s1")  # Restores what hooks adopt.
    session_env.record_session_revision(revision)


@pytest.mark.parametrize(
    ("role", "nested", "reason_name"),
    [
        ("ug-smart-router:reviewer", False, "REVIEW_ROUTER_FAILURE_REASON"),
        ("general-purpose", True, "ROUTER_SPAWN_FAILURE_REASON"),
    ],
)
def test_revision_incident_503_denied(monkeypatch, tmp_path, role, nested, reason_name):
    from urllib.error import HTTPError

    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    incident = _nested_spawn_incident()
    payload = _incident_spawn(incident["http_503_spawn"])
    if not nested:
        del payload["agent_id"]
    payload["tool_input"]["subagent_type"] = role
    captured = incident["http_503_route"]

    def fail(request, **_kwargs):
        raise HTTPError(
            request.full_url,
            captured["status"],
            "unavailable",
            {},
            io.BytesIO(captured["error"].encode()),
        )

    monkeypatch.setattr(routing.urllib.request, "urlopen", fail)
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    result = _revision_route(payload, audit_decision=True)
    assert result == {"deny": getattr(orchestrator, reason_name), "fail_closed": True}
    rows = session_log.read_decisions("claude", payload["session_id"])
    assert [row["rationale"] for row in rows] == [v2._NO_PICK_MARKER]


_PARITY = json.loads((Path(__file__).parent / "fixtures" / "spawn_routing_parity.json").read_text())
_PARITY_PICK = routing.RoutingDecision(model="system.ai.claude-sonnet-5-5", rationale="picked")
_PARITY_ROUTER = {
    "pick_on_time": (0.0, (_PARITY_PICK, None)),
    "pick_late": (0.001, (_PARITY_PICK, None)),
    "pick_just_in_time": (-0.001, (_PARITY_PICK, None)),
    "timeout": (1.0, (None, routing.SPAWN_ROUTE_TIMED_OUT_REASON)),
    "http_503": (0.0, (None, "router returned HTTP 503")),
    "empty_reply": (0.0, (None, "router returned no model selection")),
    "no_pick_no_reason": (0.0, (None, None)),
    "explicit_model": (0.0, (_PARITY_PICK, None)),
}


@pytest.mark.parametrize(
    ("state", "outcome", "with_id"),
    [
        (state, outcome, with_id)
        for state, kind in _PARITY["states"].items()
        for outcome in _PARITY["outcomes"]
        for with_id in (True, False)
        if with_id or kind == "guarded" or state in ("file_missing", "read_transient")
    ],
)
def test_spawn_routing_parity_table(monkeypatch, tmp_path, state, outcome, with_id):
    from ucode import cli

    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    controls = tmp_path / "session.env"
    off = {"ENABLE_SMART_ROUTING_V2": "0", "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0"}
    shapes = {**dict.fromkeys(("off", "read_locked_off"), off), **_PARITY["wrong_shapes"]}
    setups = {
        **{k: lambda v=v: controls.write_text(json.dumps(v)) for k, v in shapes.items()},
        "file_unreadable": lambda: controls.write_text("{not json"),
        "file_missing": controls.unlink,
        "read_throws": lambda: (controls.unlink(), controls.mkdir()),
        **dict.fromkeys(("on", "read_stalls", "read_transient"), lambda: None),
    }
    setups[state]()  # A fixture state without a setup here raises KeyError.
    if state == "read_locked_off":  # Locked through the hook's first read and clear by its second.
        locked = [PermissionError("locked")] * session_env.CONTROLS_READ_ATTEMPTS
        monkeypatch.setattr(session_env, "_read", Mock(side_effect=[*locked, *[off] * 99]))
        monkeypatch.setattr(session_env, "CONTROLS_READ_RETRY_SECONDS", 0)
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    offset, reply = _PARITY_ROUTER[outcome]

    def route(*_args, **_kwargs):
        now[0] += (routing.SPAWN_ROUTE_BUDGET_S + offset) if offset else 0
        return reply

    monkeypatch.setattr(v2, "request_claude_routing_decision", route)
    monkeypatch.setattr(orchestrator, "selective_decline", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "_router_hook_token", lambda *_args, **_kwargs: "token")
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    payload = {"session_id": "parity", "tool_name": "Agent", "tool_input": {"prompt": "inspect"}}
    payload["_routing_cutoff_epoch_ms"] = (time.time() + 60) * 1000
    payload["tool_input"].update({"model": "haiku"} if outcome == "explicit_model" else {})
    payload.update({"tool_use_id": "call-parity"} if with_id else {})
    kind = _PARITY["states"][state]
    # A mod whose controls read failed sends no positive verdict, so the spawn is unguarded.
    payload["_guarded"] = kind == "guarded" and state not in _PARITY["mod_read_fails"]
    result = CliRunner().invoke(
        cli.app,
        ["claude-router-hook", "route-subagent-mod", "--host", "https://example.com"]
        + ["--model", _PARITY_PICK.model],
        input=json.dumps(payload),
    )
    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout) if result.stdout else {}
    expected = _PARITY["outcomes"][outcome][kind]
    unrecordable = not with_id and expected == "apply"
    if unrecordable and kind == "guarded":
        expected = _PARITY["unrecordable_pick"][kind]
    if expected == "apply":
        assert output["model"] == _PARITY_PICK.model
        assert "deny" not in output
    elif expected == "deny":
        assert output == {"deny": orchestrator.ROUTER_SPAWN_FAILURE_REASON, "fail_closed": True}
    else:
        assert "model" not in output and "deny" not in output
    rows = session_log.read_decisions("claude", "parity")
    assert all((r.get("unselected") is True) == (r["selected_model"] is None) for r in rows)
    assert bool(rows) == (expected != "keep")
    # Only a gated pick leaves an unrecordable denial in the audit log.
    marked = unrecordable and kind == "guarded"
    assert marked == any(r["rationale"].startswith(v2._UNRECORDABLE_MARKER) for r in rows)


def _break_revision_record(record: Path, state: str) -> None:
    """Make the launch's revision record missing, empty, or unreadable."""
    if state == "missing":
        record.unlink()
    elif state == "empty":
        record.write_text("")
    else:
        record.unlink()
        record.mkdir()


@pytest.mark.parametrize("state", ["missing", "empty", "unreadable"])
@pytest.mark.parametrize("outcome", ["empty_catalog", "http_503", "pick_on_time"])
def test_guard_without_the_revision_record(monkeypatch, tmp_path, state, outcome):
    # Without a readable revision record the verdict is unknown: it is treated as absent, so the
    # spawn is never denied.
    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    _break_revision_record(session_env.revision_record_path(tmp_path / "session.env"), state)
    reply = _PARITY_ROUTER.get(outcome, (0, (None, None)))[1]
    monkeypatch.setattr(v2, "request_claude_routing_decision", lambda *_args, **_kwargs: reply)
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    spawn = {"session_id": "lost", "tool_name": "Agent", "tool_input": {"prompt": "inspect"}}
    models = [] if outcome == "empty_catalog" else [_PARITY_PICK.model]
    out = _revision_route({**spawn, "_guarded": True}, available_models=models, audit_decision=True)
    assert "deny" not in (out or {})
    rows = session_log.read_decisions("claude", "lost")
    if outcome == "pick_on_time":
        assert out["model"] == _PARITY_PICK.model
        assert [(row["selected_model"], row["rationale"]) for row in rows] == [
            (_PARITY_PICK.model, "picked")
        ]
    else:
        assert out is None
        assert rows == []


def test_locked_controls_are_read_again_before_the_spawn_is_left_unguarded(monkeypatch, tmp_path):
    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    read, failed = session_env._read, []

    def locked_once(path):
        if not failed:
            failed.append(path)
            raise PermissionError("locked by an atomic replace")
        return read(path)

    monkeypatch.setattr(session_env, "_read", locked_once)
    monkeypatch.setattr(session_env, "CONTROLS_READ_RETRY_SECONDS", 0)
    assert session_env.readable_environment(agent=v2.AGENT_CLAUDE) is not None


@pytest.mark.parametrize("audit_decision", [False, True])
@pytest.mark.parametrize("late_pin", [False, True])
def test_revision_slow_post_pick_is_denied_and_audited(
    monkeypatch, tmp_path, audit_decision, late_pin
):
    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="model"), None),
    )
    monkeypatch.setattr(orchestrator, "selective_decline", lambda *_args, **_kwargs: None)
    now = [1000.0]
    deadline = now[0] + 10
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    def slow_record(*_args, **_kwargs):
        now[0] = deadline + 1
        return routing.RoutingDecision(model="late-pin") if late_pin else None

    monkeypatch.setattr(orchestrator, "record_owner_pick", slow_record)
    decisions = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", decisions)
    result = _revision_route(
        {"session_id": "slow", "tool_name": "Agent", "tool_input": {"prompt": "inspect"}},
        audit_decision=audit_decision,
        deadline=deadline,
    )
    assert result == {"deny": orchestrator.ROUTER_SPAWN_FAILURE_REASON, "fail_closed": True}
    assert not decisions.exists()
    rows = session_log.read_decisions("claude", "slow")
    if audit_decision:
        assert len(rows) == 1 and rows[0]["rationale"].startswith(v2._DISCARDED_MARKER)
    else:
        assert rows == []


def test_subagent_start_after_a_denial_reconciles_the_real_pick(monkeypatch, tmp_path):
    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    replies = iter([(None, "HTTP 503"), (routing.RoutingDecision(model="model"), None)])
    monkeypatch.setattr(v2, "request_claude_routing_decision", lambda *_a, **_kw: next(replies))
    for name in ("DECISIONS_PATH", "AUDIT_PATH"):
        monkeypatch.setattr(v2.claude_routing, name, tmp_path / name)
    spawn = {"session_id": "s1", "tool_name": "Agent", "tool_input": {"prompt": "inspect"}}
    assert "deny" in _revision_route(spawn, audit_decision=True)
    assert _revision_route(spawn, audit_decision=True)["model"] == "model"
    record = v2.claude_routing.record_subagent_start({"session_id": "s1", "agent_id": "child"})
    assert record["router_model"] == "model" and record["requested_model"] == "model"


@pytest.mark.parametrize("revision", ["", config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3])
def test_revision_off_hook_503_keeps_original_model(monkeypatch, tmp_path, revision):
    import http.server
    import subprocess

    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(503)
            self.end_headers()
            self.wfile.write(b"private detail")

        def log_message(self, _format, *_args):
            pass

    _record_test_revision(monkeypatch, tmp_path, revision)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    monkeypatch.setenv("DATABRICKS_BEARER", "test-token")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "ucode.cli",
                "claude-router-hook",
                "route-subagent-mod",
                "--host",
                f"http://127.0.0.1:{server.server_port}",
                "--model",
                "system.ai.claude-sonnet-5-5",
            ],
            input=json.dumps({"tool_name": "Agent", "tool_input": {"prompt": "inspect"}}),
            capture_output=True,
            text=True,
            timeout=20,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert result.returncode == 0
    assert result.stdout == ""
    assert requests and all(r["task"]["prompt"] == "inspect" for r in requests)


@pytest.mark.parametrize("hook_output", [False, True])
@pytest.mark.parametrize("models", [[], [""]])
def test_revision_empty_catalog_keeps_spawn(monkeypatch, tmp_path, caplog, hook_output, models):
    from ucode import cli

    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    monkeypatch.setattr(cli, "_router_hook_token", lambda *_args, **_kwargs: "token")
    caplog.set_level("WARNING", logger="ucode.smart_routing.routing")
    payload = {"tool_name": "Agent", "tool_input": {"prompt": "inspect"}}
    payload["_routing_cutoff_epoch_ms"] = (time.time() + 60) * 1000
    expected = None if hook_output else {"routing_skip": v2.EMPTY_CATALOG_SKIP}
    assert _revision_route(payload, available_models=models, hook_output=hook_output) == expected
    event = "route-subagent" if hook_output else "route-subagent-mod"
    result = CliRunner().invoke(
        cli.app,
        ["claude-router-hook", event, "--host", "https://example.com"]
        + [arg for model in models for arg in ("--model", model)],
        input=json.dumps(payload),
    )
    assert result.exit_code == 0
    assert (json.loads(result.stdout) if result.stdout else None) == expected
    assert not caplog.records


@pytest.mark.parametrize("hook_output", [False, True])
def test_revision_empty_catalog_lookup_timeout_keeps_spawn(monkeypatch, tmp_path, hook_output):
    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    deadline = now[0] + routing.SPAWN_ROUTE_BUDGET_S
    lookups = []

    def late_lookup(*_args, **_kwargs):
        # The lookup starts inside the budget and reads the clock only after the cutoff.
        lookups.append(now[0] < deadline)
        now[0] = deadline + 1
        return None

    monkeypatch.setattr(orchestrator, "pinned_pick", late_lookup)
    result = _revision_route(
        {"session_id": "late", "tool_name": "Agent", "tool_input": {"prompt": "inspect"}},
        available_models=[],
        hook_output=hook_output,
        deadline=deadline,
    )
    assert lookups == [True]
    assert result == (None if hook_output else {"routing_skip": v2.EMPTY_CATALOG_SKIP})


@pytest.mark.parametrize("hook_output", [False, True])
@pytest.mark.parametrize("revision", ["", config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3])
def test_revision_off_empty_catalog_matches_main(
    monkeypatch, tmp_path, caplog, hook_output, revision
):
    _record_test_revision(monkeypatch, tmp_path, revision)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    caplog.set_level("WARNING", logger="ucode.smart_routing.routing")
    result = _revision_route(
        {"tool_name": "Agent", "tool_input": {"prompt": "inspect"}},
        available_models=[],
        hook_output=hook_output,
    )
    assert result is None
    assert [row.levelname for row in caplog.records] == ["WARNING"]


@pytest.mark.parametrize("event", ["route-subagent", "route-subagent-mod"])
@pytest.mark.parametrize("shape", ["fork", "resume"])
def test_revision_fork_resume_cli_hook_keeps_spawn(monkeypatch, tmp_path, event, shape):
    from ucode import cli

    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    monkeypatch.setattr(cli, "_router_hook_token", lambda *_args, **_kwargs: "token")
    resolve = Mock(return_value=None)
    monkeypatch.setattr(routing, "resolve_spawn_route", resolve)
    payload = _incident_spawn(_nested_spawn_incident()["nested_spawn"])
    payload["tool_input"] = {
        "prompt": "inspect",
        "subagent_type": "fork" if shape == "fork" else "general-purpose",
    }
    if shape == "resume":
        payload["tool_input"]["resume"] = "prior-child"
    payload["_legacy_hook_registered"] = False
    result = CliRunner().invoke(
        cli.app,
        ["claude-router-hook", event, "--host", "https://example.com", "--model", "model"],
        input=json.dumps(payload),
    )
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {}
    resolve.assert_not_called()


def _run_503_hook(
    monkeypatch,
    root,
    event,
    payload,
    *,
    revision=_FAIL_CLOSED_REVISION,
    orchestrator_on="0",
    prepare=lambda: None,
    models=("model",),
):
    """Run the real claude-router-hook CLI with the router answering 503.

    Returns the CLI result and the URLs the router was asked, so a test can show the 503 arrived.
    """
    from types import SimpleNamespace
    from urllib.error import HTTPError

    from ucode import cli

    root.mkdir(exist_ok=True)
    _record_test_revision(monkeypatch, root, revision)
    prepare()
    # Replace only the router's time reference, not the shared stdlib module.
    monkeypatch.setattr(
        routing,
        "time",
        SimpleNamespace(
            perf_counter=time.perf_counter,
            monotonic=time.monotonic,
            time=time.time,
            sleep=lambda _: None,
        ),
    )
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", orchestrator_on)
    monkeypatch.setattr(cli, "_router_hook_token", lambda *_args, **_kwargs: "token")
    asked = []

    def fail(request, **_kwargs):
        asked.append(request.full_url)
        raise HTTPError(request.full_url, 503, "unavailable", {}, io.BytesIO(b"unavailable"))

    monkeypatch.setattr(routing.urllib.request, "urlopen", fail)
    result = CliRunner().invoke(
        cli.app,
        ["claude-router-hook", event, "--host", "https://example.com"]
        + [arg for model in models for arg in ("--model", model)],
        input=json.dumps(payload),
    )
    assert result.exit_code == 0
    return result, asked


def _invoke_503_hook(monkeypatch, tmp_path, event, payload):
    result, calls = _run_503_hook(monkeypatch, tmp_path, event, payload)
    assert calls, "the spawn never reached the router"
    return result.stdout


@pytest.mark.parametrize("event", ["route-subagent", "route-subagent-mod"])
@pytest.mark.parametrize(
    "shape",
    [
        {"fork": True},
        {"subagentType": "fork"},
        {"subagent_type": "fork"},
        {"resume": "prior-child"},
    ],
)
def test_revision_root_fork_resume_503_is_not_denied(monkeypatch, tmp_path, event, shape):
    payload = _incident_spawn(_nested_spawn_incident()["http_503_spawn"])
    del payload["agent_id"]
    payload["tool_input"]["subagent_type"] = "general-purpose"
    payload["tool_input"].update(shape)
    if event == "route-subagent-mod":
        payload.update(_guarded=True, _routing_cutoff_epoch_ms=(time.time() + 60) * 1000)
    assert "deny" not in _invoke_503_hook(monkeypatch, tmp_path, event, payload)


def test_revision_mod_spawn_without_cutoff_skips_the_gate(monkeypatch, tmp_path):
    gate_read = Mock(wraps=v2.readable_environment)
    monkeypatch.setattr(v2, "readable_environment", gate_read)
    payload = _incident_spawn(_nested_spawn_incident()["http_503_spawn"])
    payload["tool_input"]["subagent_type"] = "general-purpose"
    payload["_guarded"] = True
    assert "deny" not in _invoke_503_hook(monkeypatch, tmp_path, "route-subagent-mod", payload)
    gate_read.assert_not_called()


def _gated_503_payload(event):
    payload = _incident_spawn(_nested_spawn_incident()["http_503_spawn"])
    payload["tool_input"]["subagent_type"] = "general-purpose"
    if event == "route-subagent-mod":
        payload["_routing_cutoff_epoch_ms"] = (time.time() + 60) * 1000
    return payload


def _damage_controls(monkeypatch, controls, state, *, gate):
    """Put the launch's controls into one damaged state after the session is recorded."""
    if state == "missing":
        controls.unlink()
    elif state == "unresolvable":
        # The selector keeps the gate's revision while the controls path is unknown.
        monkeypatch.delenv("UCODE_SESSION_ENV_FILE")
        if gate:
            monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, _FAIL_CLOSED_REVISION)
    elif state == "invalid_flag":
        # The inherited V2 ON would hide a malformed SUBAGENT_ONLY value if the gate read it loosely.
        controls.write_text(json.dumps({"ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "not-a-boolean"}))
    elif state == "malformed":
        controls.write_text("{not json")
    else:
        controls.unlink()
        controls.mkdir()


@pytest.mark.parametrize("event", ["route-subagent", "route-subagent-mod"])
@pytest.mark.parametrize(
    "state", ["missing", "unresolvable", "invalid_flag", "malformed", "unreadable"]
)
def test_revision_unknown_controls_fall_back_on_503(monkeypatch, tmp_path, event, state):
    controls = tmp_path / "gate" / "session.env"
    gated, asked = _run_503_hook(
        monkeypatch,
        tmp_path / "gate",
        event,
        _gated_503_payload(event),
        prepare=lambda: _damage_controls(monkeypatch, controls, state, gate=True),
    )
    # Main's fallback for the same damaged controls: the revision is off, so the gate never reads them.
    main, main_asked = _run_503_hook(
        monkeypatch,
        tmp_path / "main",
        event,
        _gated_503_payload(event),
        revision="",
        prepare=lambda: _damage_controls(
            monkeypatch, tmp_path / "main" / "session.env", state, gate=False
        ),
    )
    assert asked and asked == main_asked  # the 503 arrived on time in both runs
    assert gated.stdout == main.stdout
    assert gated.stderr == main.stderr
    assert "deny" not in gated.stdout


@pytest.mark.parametrize("event", ["route-subagent", "route-subagent-mod"])
def test_revision_stalled_controls_read_falls_back_on_503(monkeypatch, tmp_path, event):
    # The read finishes after the spawn's deadline. The clock moves inside the read, so the miss
    # is deterministic and the test measures no wall-clock time.
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    real_read = v2.readable_environment
    reads = []

    def late_read(**kwargs):
        reads.append(True)
        now[0] += routing.SPAWN_ROUTE_BUDGET_S + 1
        return real_read(**kwargs)

    monkeypatch.setattr(v2, "readable_environment", late_read)
    result, _asked = _run_503_hook(monkeypatch, tmp_path, event, _gated_503_payload(event))
    assert reads == [True]  # the stalled read ran before the spawn was routed
    assert result.stdout == ""  # no refusal: the hook leaves the spawn to main
    assert "deny" not in result.stdout


@pytest.mark.parametrize("event", ["route-subagent", "route-subagent-mod"])
def test_revision_post_503_stalled_read_falls_back(monkeypatch, tmp_path, event):
    # The pre-selection read is on time and the 503 lands on time; only the reread that follows the
    # failure stalls past the deadline. The clock moves inside that second read, so the miss is exact.
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    real_read = v2.readable_environment
    reads = []

    def stalled_second_read(**kwargs):
        reads.append(True)
        if len(reads) == 2:
            now[0] += routing.SPAWN_ROUTE_BUDGET_S + 1
        return real_read(**kwargs)

    monkeypatch.setattr(v2, "readable_environment", stalled_second_read)
    result, asked = _run_503_hook(monkeypatch, tmp_path, event, _gated_503_payload(event))
    assert asked  # the 503 arrived before the reread
    assert reads == [True, True]  # the gate read first, and reread after the failure
    assert result.stdout == ""  # no refusal: the hook leaves the spawn to main
    assert "deny" not in result.stdout


def test_forged_verdict_on_a_missing_controls_file_cannot_deny(monkeypatch, tmp_path):
    # A verdict bit is the mod's protocol; on the legacy hook the controls decide, and they are missing.
    payload = _gated_503_payload("route-subagent")
    payload["_guarded"] = True
    result, asked = _run_503_hook(
        monkeypatch,
        tmp_path,
        "route-subagent",
        payload,
        prepare=lambda: (tmp_path / "session.env").unlink(),
    )
    assert asked
    assert "deny" not in result.stdout


def test_forged_verdict_under_another_revision_cannot_deny(monkeypatch, tmp_path):
    # The session is recorded on a revision that never gates, so the verdict is ignored and the
    # controls (ON here) cannot deny either; the output is main's, stderr included.
    payload = _gated_503_payload("route-subagent-mod")
    payload["_guarded"] = True
    result, asked = _run_503_hook(
        monkeypatch,
        tmp_path / "gate",
        "route-subagent-mod",
        payload,
        revision=config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3,
    )
    main, main_asked = _run_503_hook(
        monkeypatch,
        tmp_path / "main",
        "route-subagent-mod",
        _gated_503_payload("route-subagent-mod"),
        revision="",
    )
    assert asked and asked == main_asked
    assert result.stdout == main.stdout
    assert result.stderr == main.stderr


def test_verified_mod_with_controls_off_gets_an_empty_hook_reply(monkeypatch, tmp_path):
    # The hook's own eligibility check reads OFF after the mod's ON, so routing never runs and the
    # hook answers nothing. The mod must not treat that empty reply as a refusal.
    payload = _gated_503_payload("route-subagent-mod")
    payload["_guarded"] = True
    result, asked = _run_503_hook(
        monkeypatch,
        tmp_path,
        "route-subagent-mod",
        payload,
        prepare=lambda: (tmp_path / "session.env").write_text(
            json.dumps({"ENABLE_SMART_ROUTING_V2": "0", "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0"})
        ),
    )
    assert asked == []
    assert result.stdout == ""


def test_revision_verified_mod_verdict_is_not_reread(monkeypatch, tmp_path):
    # The mod's own strict read already verified ON; a second read could only spend the budget.
    reads = Mock(side_effect=AssertionError("re-read"))
    monkeypatch.setattr(v2, "readable_environment", reads)
    payload = _gated_503_payload("route-subagent-mod")
    payload["_guarded"] = True
    result, _asked = _run_503_hook(monkeypatch, tmp_path, "route-subagent-mod", payload)
    reads.assert_not_called()
    assert json.loads(result.stdout) == {
        "deny": orchestrator.ROUTER_SPAWN_FAILURE_REASON,
        "fail_closed": True,
    }


@pytest.mark.parametrize("event", ["route-subagent", "route-subagent-mod"])
def test_revision_unresolvable_agent_view_session_falls_back_on_503(monkeypatch, tmp_path, event):
    # An agent-view launch whose session id names no controls file cannot be read as the launch's ON.
    launch = tmp_path / "agent-view" / "env.json"

    def prepare():
        launch.parent.mkdir(parents=True)
        (launch.parent / "sessions").mkdir()
        launch.write_text("{}")
        monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(launch))
        monkeypatch.setenv(session_env.CLAUDE_SESSION_ID_ENV_VAR, "../escape")
        session_env.record_session_revision(
            _FAIL_CLOSED_REVISION, env={session_env.SESSION_ENV_VAR: str(launch)}
        )

    payload = _gated_503_payload(event)
    payload["session_id"] = "../escape"
    result, _asked = _run_503_hook(monkeypatch, tmp_path / "gate", event, payload, prepare=prepare)
    assert "deny" not in result.stdout


def test_revision_created_agent_view_session_is_still_denied(monkeypatch, tmp_path):
    # A resolved session whose own controls file is not created yet reads the launch's ON.
    launch = tmp_path / "agent-view" / "env.json"

    def prepare():
        launch.parent.mkdir(parents=True)
        (launch.parent / "sessions").mkdir()
        launch.write_text("{}")
        monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(launch))
        session_env.record_session_revision(
            _FAIL_CLOSED_REVISION, env={session_env.SESSION_ENV_VAR: str(launch)}
        )

    payload = _gated_503_payload("route-subagent")
    payload["session_id"] = "s1"
    result, _asked = _run_503_hook(
        monkeypatch, tmp_path / "gate", "route-subagent", payload, prepare=prepare
    )
    assert "deny" in result.stdout


def test_revision_gated_deny_carries_its_marker(monkeypatch, tmp_path):
    result, _asked = _run_503_hook(
        monkeypatch, tmp_path, "route-subagent-mod", _gated_503_payload("route-subagent-mod")
    )
    assert json.loads(result.stdout) == {
        "deny": orchestrator.ROUTER_SPAWN_FAILURE_REASON,
        "fail_closed": True,
    }


def test_priced_reviewer_refusal_survives_a_mod_read_failure(monkeypatch, tmp_path):
    # The mod's first strict controls read failed, so it sends no verdict (_guarded false). The
    # price is real: the launch price cache prices the priced root, and the orchestrator is on, so
    # note_spawn writes the reviewer's delegation marker that the price gate reads.
    payload = _gated_503_payload("route-subagent-mod")
    del payload["agent_id"]  # a root spawn: a nested spawn is refused before routing
    payload["tool_input"]["subagent_type"] = "ug-smart-router:reviewer"
    payload["root_model"] = "databricks-claude-opus-5-5"
    payload["_guarded"] = False

    def price_the_workspace():
        # The price gate reads the cache keyed by the spawn's workspace, so write the launch rates there.
        launch_cache = _write_launch_price_cache(monkeypatch)
        keyed = pricing.price_cache_path(
            session_env.session_env_path().parent, "https://example.com"
        )
        keyed.write_text(launch_cache.read_text())

    result, asked = _run_503_hook(
        monkeypatch,
        tmp_path,
        "route-subagent-mod",
        payload,
        orchestrator_on="1",
        prepare=price_the_workspace,
    )
    assert asked, result.stdout  # the router was asked and answered 503 before the price gate ran
    assert json.loads(result.stdout) == {"deny": orchestrator.REVIEW_ROUTER_FAILURE_REASON}


def test_revision_normal_launch_denies_nested_503(monkeypatch, tmp_path):
    # A real launch writes its controls as {} and routes from the environment alone.
    def prepare_launch():
        target = {"ENABLE_SMART_ROUTING_V2": "1", "ENABLE_SMART_ROUTER_ORCHESTRATOR": "0"}
        controls = session_env.start_session(target, directory=tmp_path)
        session_env.record_session_revision(_FAIL_CLOSED_REVISION, env=target)
        for key, value in target.items():
            monkeypatch.setenv(key, value)
        assert json.loads(controls.read_text()) == {}

    for event in ("route-subagent", "route-subagent-mod"):
        result, asked = _run_503_hook(
            monkeypatch, tmp_path, event, _gated_503_payload(event), prepare=prepare_launch
        )
        assert asked
        assert "deny" in result.stdout


@pytest.mark.parametrize("hook_output", [False, True])
@pytest.mark.parametrize("shape", ["fork", "resume"])
def test_revision_delegated_fork_resume_is_still_denied(monkeypatch, tmp_path, hook_output, shape):
    from ucode import cli

    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    payload = _incident_spawn(_nested_spawn_incident()["nested_spawn"])
    payload["tool_input"] = {
        "prompt": "inspect",
        "subagent_type": "fork" if shape == "fork" else "general-purpose",
    }
    if shape == "resume":
        payload["tool_input"]["resume"] = "prior-child"
    refusal = v2.installed_skill_refusal(payload, hook_output=hook_output)
    assert refusal is not None
    expected = (
        orchestrator.deny_output(orchestrator.NESTED_SPAWN_DENIAL)
        if hook_output
        else {"deny": orchestrator.NESTED_SPAWN_DENIAL}
    )
    assert refusal == expected
    token = Mock(return_value=None)
    monkeypatch.setattr(cli, "_router_hook_token", token)
    event = "route-subagent" if hook_output else "route-subagent-mod"
    result = CliRunner().invoke(
        cli.app,
        ["claude-router-hook", event, "--host", "https://example.com"],
        input=json.dumps(payload),
    )
    assert result.exit_code == 0 and json.loads(result.stdout) == expected
    token.assert_not_called()


def test_revision_installed_skill_refusal_precedes_resume_skip(monkeypatch, tmp_path):
    from ucode import cli

    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    monkeypatch.setattr(v2, "_denied_by_installed_skill", lambda _payload: True)
    monkeypatch.setattr(routing, "resolve_spawn_route", Mock(return_value=None))
    payload = {"tool_name": "Agent", "tool_input": {"prompt": "inspect", "resume": "prior-child"}}
    assert v2.installed_skill_refusal(payload, hook_output=False) == {
        "deny": orchestrator.INSTALLED_SKILL_SPAWN_DENIAL
    }
    token = Mock(return_value=None)
    monkeypatch.setattr(cli, "_router_hook_token", token)
    result = CliRunner().invoke(
        cli.app,
        ["claude-router-hook", "route-subagent-mod", "--host", "https://example.com"],
        input=json.dumps(payload),
    )
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {"deny": orchestrator.INSTALLED_SKILL_SPAWN_DENIAL}
    token.assert_not_called()


@pytest.mark.parametrize(
    ("tool", "tool_input", "reason"),
    [
        ("Read", {"prompt": "inspect"}, "not_a_spawn"),
        ("Agent", None, "invalid_input"),
        ("Agent", {"prompt": "gAAAAAopaque"}, "no_assignment"),
        ("Agent", {"prompt": "inspect", "model": "model"}, "explicit_model"),
    ],
)
def test_revision_intentional_keep_has_explicit_native_skip(
    monkeypatch, tmp_path, tool, tool_input, reason
):
    payload = {"tool_name": tool, "tool_input": tool_input}
    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    assert v2.installed_skill_refusal(payload, hook_output=False) is None
    assert _revision_route(payload) == {"routing_skip": reason}
    assert _revision_route(payload, hook_output=True) is None


@pytest.mark.parametrize("phase", ["attachments", "selection"])
@pytest.mark.parametrize("audit_decision", [False, True])
def test_revision_timeout_is_synchronously_audited(monkeypatch, tmp_path, phase, audit_decision):
    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    release = threading.Event()
    method = (
        "routing_payload_within" if phase == "attachments" else "request_claude_routing_decision"
    )
    monkeypatch.setattr(v2, method, lambda *_args, **_kwargs: (release.wait(5), None))
    decisions = tmp_path / "timeout.jsonl"
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", decisions)
    try:
        result = _revision_route(
            {"session_id": "timeout", "tool_name": "Agent", "tool_input": {"prompt": "inspect"}},
            audit_decision=audit_decision,
            deadline=time.monotonic() + 0.05,
        )
        rows = session_log.read_decisions("claude", "timeout")
    finally:
        release.set()
    assert result == {"deny": orchestrator.ROUTER_SPAWN_FAILURE_REASON, "fail_closed": True}
    assert not decisions.exists()
    if audit_decision:
        assert len(rows) == 1 and rows[0]["selected_model"] is None
        assert rows[0]["rationale"] == v2._NO_ANSWER_MARKER
    else:
        assert rows == []


@pytest.mark.parametrize("slow", [False, True])
def test_revision_audit_deadline_controls_pick(monkeypatch, tmp_path, slow):
    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (
            routing.RoutingDecision(model="model", rationale="selected"),
            None,
        ),
    )
    monkeypatch.setattr(orchestrator, "selective_decline", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(orchestrator, "record_owner_pick", lambda *_args, **_kwargs: None)
    decisions = tmp_path / "audit.jsonl"
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", decisions)
    original = routing.write_decision_record
    now = [1000.0]
    deadline = now[0] + 10
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    def audit(*args, **kwargs):
        original(*args, **kwargs)
        if slow:
            now[0] = deadline + 1

    monkeypatch.setattr(routing, "write_decision_record", audit)
    result = _revision_route(
        {"session_id": "audit", "tool_name": "Agent", "tool_input": {"prompt": "inspect"}},
        audit_decision=True,
        deadline=deadline,
    )
    records = [json.loads(row) for row in decisions.read_text().splitlines()]
    rows = session_log.read_decisions("claude", "audit")
    assert result is not None and result["model"] == "model"
    assert len(records) == 1 and records[0]["requested_model"] == "model"
    assert not records[0]["rationale"].startswith(v2._DISCARDED_MARKER)
    assert len(rows) == 1 and not rows[0]["rationale"].startswith(v2._DISCARDED_MARKER)


def test_pick_accepted_just_before_cutoff_gets_a_bounded_audit_allowance(monkeypatch, tmp_path):
    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    now = [1000.0]
    deadline = now[0] + 10
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    def pick_just_before_cutoff(*_args, **_kwargs):
        now[0] = deadline - 0.001
        return routing.RoutingDecision(model="model", rationale="selected"), None

    monkeypatch.setattr(v2, "request_claude_routing_decision", pick_just_before_cutoff)
    monkeypatch.setattr(orchestrator, "selective_decline", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(orchestrator, "record_owner_pick", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", tmp_path / "allowance.jsonl")
    audit_deadlines = []

    def append_decision(*_args, **kwargs):
        audit_deadlines.append(kwargs["deadline"])

    monkeypatch.setattr(session_log, "append_decision", append_decision)
    result = _revision_route(
        {"session_id": "allowance", "tool_name": "Agent", "tool_input": {"prompt": "inspect"}},
        audit_decision=True,
        deadline=deadline,
    )
    # The audit gets the post-deadline allowance, and the accepted pick is kept.
    assert audit_deadlines == [deadline + v2.POST_DEADLINE_AUDIT_S]
    assert result is not None and result["model"] == "model"


def test_revision_unaudited_on_time_pick_survives_a_late_return(monkeypatch, tmp_path):
    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="model"), None),
    )
    monkeypatch.setattr(orchestrator, "selective_decline", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(orchestrator, "record_owner_pick", lambda *_args, **_kwargs: None)
    now = [1000.0]
    deadline = now[0] + 10
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    def late_output_build(*_args):
        now[0] = deadline + 1
        return False

    monkeypatch.setattr(routing, "launches_as_bare_twin", late_output_build)
    result = _revision_route(
        {"session_id": "late", "tool_name": "Agent", "tool_input": {"prompt": "inspect"}},
        audit_decision=False,
        deadline=deadline,
    )
    assert result is not None and result["model"] == "model"


@pytest.mark.parametrize("recorded", [True, False])
def test_mod_pick_marks_only_verified_revision(monkeypatch, tmp_path, recorded):
    _record_test_revision(monkeypatch, tmp_path, _FAIL_CLOSED_REVISION)
    if not recorded:
        session_env.revision_record_path(tmp_path / "session.env").unlink()
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="model"), None),
    )
    monkeypatch.setattr(orchestrator, "selective_decline", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(orchestrator, "record_owner_pick", lambda *_args, **_kwargs: None)
    result = _revision_route(
        {"tool_name": "Agent", "tool_input": {"prompt": "inspect"}, "_guarded": True}
    )
    assert result["model"] == "model"
    assert result.get("gate_verified") is (True if recorded else None)


@pytest.mark.parametrize("state", ["missing", "empty", "unreadable"])
@pytest.mark.parametrize("event", ["route-subagent", "route-subagent-mod"])
def test_forged_verdict_without_a_revision_record_matches_main(monkeypatch, tmp_path, event, state):
    # No readable revision record makes the verdict unknown, so a forged ON cannot deny a 503 on either
    # event; the output is main's fallback, stderr included.
    def break_record(root):
        return lambda: _break_revision_record(
            session_env.revision_record_path(root / "session.env"), state
        )

    payload = _gated_503_payload(event)
    payload["_guarded"] = True
    gated, gated_asked = _run_503_hook(
        monkeypatch, tmp_path / "gate", event, payload, prepare=break_record(tmp_path / "gate")
    )
    main, main_asked = _run_503_hook(
        monkeypatch,
        tmp_path / "main",
        event,
        _gated_503_payload(event),
        revision="",
        prepare=break_record(tmp_path / "main"),
    )
    assert gated_asked and gated_asked == main_asked  # the 503 arrived on time in both runs
    assert gated.stdout == main.stdout
    assert gated.stderr == main.stderr
    assert "deny" not in gated.stdout


@pytest.mark.parametrize("event", ["route-subagent", "route-subagent-mod"])
def test_revision_read_stalled_on_an_empty_catalog_keeps_the_spawn(monkeypatch, tmp_path, event):
    # A verified mod spawn on an empty catalog: the record read finishes after the budget. The spawn is
    # kept, and nothing is routed or refused. The clock moves inside the read: no wall-clock time.
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    real_recorded = session_env.recorded_session_revision

    def late_recorded_revision():
        now[0] += routing.SPAWN_ROUTE_BUDGET_S + 1
        return real_recorded()

    monkeypatch.setattr(v2, "recorded_session_revision", late_recorded_revision)
    payload = _gated_503_payload(event)
    payload["_guarded"] = True
    result, asked = _run_503_hook(
        monkeypatch, tmp_path, event, payload, prepare=lambda: None, models=()
    )
    assert asked == []  # the empty catalog routes nothing, so no router was asked
    assert "deny" not in result.stdout


@pytest.mark.parametrize(
    ("event", "exempt"),
    [
        ("route-subagent", "fork"),
        ("route-subagent", "resume"),
        ("route-subagent-mod", "fork"),
        ("route-subagent-mod", "resume"),
        ("route-subagent-mod", "no_clock"),
        ("route-subagent-mod", "opt_out"),
    ],
)
def test_exempt_spawns_never_read_the_revision(monkeypatch, tmp_path, event, exempt):
    # Forks, resumes, a clockless mod spawn, and a spawn the mod opted out of never read the
    # revision, so none of them can wait on the record inside the spawn budget.
    payload = _gated_503_payload(event)
    if exempt in ("fork", "resume"):
        del payload["agent_id"]
        payload["tool_input"]["subagent_type"] = "fork" if exempt == "fork" else "general-purpose"
        if exempt == "resume":
            payload["tool_input"]["resume"] = "prior-child"
    elif exempt == "no_clock":
        payload.pop("_routing_cutoff_epoch_ms", None)
    else:
        payload["_guarded"] = False
    recorded = Mock(wraps=session_env.recorded_session_revision)
    monkeypatch.setattr(v2, "recorded_session_revision", recorded)
    result, _asked = _run_503_hook(monkeypatch, tmp_path, event, payload)
    recorded.assert_not_called()
    assert "deny" not in result.stdout


def test_revision_selector_without_a_record_does_not_gate(monkeypatch, tmp_path):
    # A fail-closed selector without a recorded revision is unknown: it does not gate the spawn.
    def drop_record_keep_selector():
        session_env.revision_record_path(tmp_path / "session.env").unlink()
        monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, _FAIL_CLOSED_REVISION)

    payload = _gated_503_payload("route-subagent-mod")
    del payload["agent_id"]  # a root spawn: a nested spawn is refused before the gate
    result, _asked = _run_503_hook(
        monkeypatch, tmp_path, "route-subagent-mod", payload, prepare=drop_record_keep_selector
    )
    assert "deny" not in result.stdout
