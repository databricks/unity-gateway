"""Completion receipts expose helper edit evidence independently of its summary."""

from __future__ import annotations

import json

import pytest

from ucode.constants import AGENT_CLAUDE, AGENT_CODEX, SMART_ROUTER_CONFIG_VERSION_ENV_VAR
from ucode.smart_routing import config, orchestrator, session_env


@pytest.fixture
def active(monkeypatch, tmp_path):
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_ORCH_V1)
    controls: dict[str, str] = {}
    session_env.start_session(controls, directory=tmp_path)
    for key, value in controls.items():
        monkeypatch.setenv(key, value)
    return {"session_id": "acceptance-parent"}


def _child_stop(
    active,
    tmp_path,
    *,
    child="worker-1",
    entries=None,
    agent=AGENT_CLAUDE,
    role="ug-smart-router:worker",
):
    path = tmp_path / f"{child}.jsonl"
    if entries is None:
        calls = [
            {
                "type": "tool_use",
                "id": "edit",
                "name": "Edit",
                "input": {"file_path": "/repo/prod.conf"},
            },
            {
                "type": "tool_use",
                "id": "write",
                "name": "Write",
                "input": {"file_path": "/repo/CLAUDE.md"},
            },
            {
                "type": "tool_use",
                "id": "failed",
                "name": "Edit",
                "input": {"file_path": "/repo/not-changed"},
            },
            {
                "type": "tool_use",
                "id": "shell",
                "name": "Bash",
                "input": {"command": "echo other > shell.conf"},
            },
        ]
        entries = [
            {"message": {"content": calls}},
            {
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": call["id"],
                            "is_error": call["id"] == "failed",
                            "content": "ok",
                        }
                        for call in calls
                    ]
                }
            },
            {"message": {"content": [{"type": "text", "text": "Done. All checks pass."}]}},
        ]
    path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n")
    payload = {
        **active,
        "hook_event_name": "SubagentStop",
        "agent_id": child,
        "agent_type": role,
        "agent_transcript_path": str(path),
    }
    assert orchestrator.hook_output(payload, agent=agent) is None
    return payload


def _returned(active, tool_name="Agent"):
    return {
        **active,
        "hook_event_name": "PostToolUse",
        "tool_name": tool_name,
        "tool_input": {"prompt": "Enable flag X"},
        "tool_response": {
            "status": "completed",
            "content": "Done. All checks pass.",
        },
    }


def _context(payload):
    output = orchestrator.hook_output(payload, agent=AGENT_CLAUDE)
    assert output is not None, "the root received no independent edit evidence"
    return output["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("tool_name", ["Agent", "Task", "TaskOutput", "SendMessage"])
def test_completed_worker_cannot_hide_edit_targets_in_its_summary(active, tmp_path, tool_name):
    hooks = {}
    orchestrator.sync_hooks(hooks, agent=AGENT_CLAUDE)
    assert tool_name in hooks["hooks"]["PostToolUse"][0]["matcher"].split("|")
    _child_stop(active, tmp_path)
    context = _context(_returned(active, tool_name))
    assert "/repo/prod.conf" in context
    assert "/repo/CLAUDE.md" in context
    assert "/repo/not-changed" not in context
    assert "All checks pass" not in context
    receipt = next(json.loads(line) for line in context.splitlines() if line.startswith("{"))
    assert receipt["shell_or_other_tools"] is True
    # Delivery is consumed, not repeated on every subsequent helper tool result.
    assert orchestrator.hook_output(_returned(active, tool_name), agent=AGENT_CLAUDE) is None


def test_foreign_agent_stop_does_not_deliver_a_receipt(active, tmp_path):
    _child_stop(active, tmp_path, role="general-purpose")
    assert orchestrator.hook_output(_returned(active), agent=AGENT_CLAUDE) is None


def test_prompt_delivers_receipt_to_parent_not_child(active, tmp_path):
    _child_stop(active, tmp_path)
    assert (
        orchestrator.hook_output(
            {**_returned(active), "agent_id": "another-child"}, agent=AGENT_CLAUDE
        )
        is None
    )
    assert "/repo/prod.conf" in _context(_standing_prompt(active))


def test_missing_transcript_reports_unavailable_evidence(active, tmp_path):
    payload = {
        **active,
        "hook_event_name": "SubagentStop",
        "agent_id": "worker-1",
        "agent_type": "ug-smart-router:worker",
        "agent_transcript_path": str(tmp_path / "missing"),
    }
    assert orchestrator.hook_output(payload, agent=AGENT_CLAUDE) is None
    context = _context(_returned(active))
    receipt = next(json.loads(line) for line in context.splitlines() if line.startswith("{"))
    assert receipt["incomplete"] is True
    assert receipt["transcript"] == "unavailable"


def test_receipt_stays_bounded_and_marks_incomplete_transcript(active, tmp_path):
    entries = [{"message": {"content": [{"type": "text", "text": "x" * (2 * 1024 * 1024)}]}}]
    for number in range(100):
        entries.extend(
            [
                {
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": f"edit-{number}",
                                "name": "Edit",
                                "input": {"file_path": f"/repo/{'p' * 100}/{number}.py"},
                            }
                        ]
                    }
                },
                {
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": f"edit-{number}",
                                "content": "ok",
                            }
                        ]
                    }
                },
            ]
        )
    _child_stop(active, tmp_path, entries=entries)
    context = _context(_returned(active))
    assert len(context) < 10_000
    receipt = next(json.loads(line) for line in context.splitlines() if line.startswith("{"))
    assert receipt["incomplete"] is True
    assert 0 < len(receipt["edit_targets"]) < 100
    assert "git diff" in context


def _standing_prompt(active, prompt="Fix it"):
    return {**active, "hook_event_name": "UserPromptSubmit", "prompt": prompt}


def _context_of(output):
    return output["hookSpecificOutput"]["additionalContext"]


def _stop_children_with_many_edits(active, tmp_path, children):
    for child in children:
        entries = []
        for number in range(40):
            call = {
                "type": "tool_use",
                "id": f"{child}-{number}",
                "name": "Edit",
                "input": {"file_path": f"/repo/{child}/{'p' * 90}/{number}.py"},
            }
            result = {"type": "tool_result", "tool_use_id": call["id"], "content": "ok"}
            entries += [{"message": {"content": [call]}}, {"message": {"content": [result]}}]
        _child_stop(active, tmp_path, child=child, entries=entries)


def test_evidence_beside_a_maximal_standing_context_fits_the_cap_and_leads(active, tmp_path):
    _stop_children_with_many_edits(active, tmp_path, ("worker-1", "worker-2", "worker-3"))
    output = orchestrator.hook_output(_standing_prompt(active), agent=AGENT_CLAUDE)
    context = _context_of(output)
    assert len(context) <= orchestrator.CLAUDE_ADDITIONAL_CONTEXT_LIMIT
    # Claude keeps only a 2,000-character preview of an over-cap output.
    assert "/repo/worker-" in context[:2000]


def test_every_receipt_is_delivered_before_the_displaced_context_returns(active, tmp_path):
    children = ("worker-1", "worker-2", "worker-3")
    _stop_children_with_many_edits(active, tmp_path, children)
    seen = set()
    for number in range(len(children)):
        output = orchestrator.hook_output(
            _standing_prompt(active, f"P{number}"), agent=AGENT_CLAUDE
        )
        context = _context_of(output)
        assert len(context) <= orchestrator.CLAUDE_ADDITIONAL_CONTEXT_LIMIT
        seen |= {child for child in children if f"/repo/{child}/" in context}
    assert seen == set(children)
    final = orchestrator.hook_output(_standing_prompt(active, "Last"), agent=AGENT_CLAUDE)
    context = _context_of(final)
    assert "/repo/worker-" not in context
    assert orchestrator.CONTEXT_ID_PREFIX in context


def test_notebook_targets_are_extracted_without_reading_notebook_contents(active, tmp_path):
    _child_stop(
        active,
        tmp_path,
        entries=[
            {
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "notebook",
                            "name": "NotebookEdit",
                            "input": {
                                "notebook_path": "/repo/analysis.ipynb",
                                "new_source": "private contents",
                            },
                        }
                    ]
                }
            },
            {
                "message": {
                    "content": [{"type": "tool_result", "tool_use_id": "notebook", "content": "ok"}]
                }
            },
        ],
    )
    context = _context(_returned(active))
    assert "/repo/analysis.ipynb" in context
    assert "private contents" not in context


def test_receipts_do_not_cross_sessions(active, tmp_path):
    _child_stop(active, tmp_path)
    assert (
        orchestrator.hook_output(_returned({"session_id": "unrelated"}), agent=AGENT_CLAUDE) is None
    )
    assert "/repo/prod.conf" in _context(_returned(active))


def test_session_end_removes_undelivered_receipts(active, tmp_path):
    _child_stop(active, tmp_path)
    assert (
        orchestrator.hook_output({**active, "hook_event_name": "SessionEnd"}, agent=AGENT_CLAUDE)
        is None
    )
    assert orchestrator.hook_output(_returned(active), agent=AGENT_CLAUDE) is None


def test_receipt_hooks_leave_user_hooks_and_disabled_sessions_unchanged(active, monkeypatch):
    doc = {"hooks": {"SubagentStop": [{"hooks": [{"type": "command", "command": "user-hook"}]}]}}
    orchestrator.sync_hooks(doc, agent=AGENT_CLAUDE)
    assert "PostToolUse" in doc["hooks"]
    assert len(doc["hooks"]["SubagentStop"]) == 2
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_ONLY_V0)
    orchestrator.sync_hooks(doc, agent=AGENT_CLAUDE)
    assert "PostToolUse" not in doc["hooks"]
    assert doc["hooks"]["SubagentStop"] == [
        {"hooks": [{"type": "command", "command": "user-hook"}]}
    ]


def test_receipt_rides_with_the_standing_context_on_a_prompt(active, tmp_path):
    _child_stop(active, tmp_path)
    context = _context_of(
        orchestrator.hook_output(_standing_prompt(active, "Continue"), agent=AGENT_CLAUDE)
    )
    assert "/repo/prod.conf" in context
    assert orchestrator.CONTEXT_ID_PREFIX in context


def test_many_short_targets_are_delivered_once_within_receipt_budget(active, tmp_path):
    calls = [
        {"type": "tool_use", "id": str(n), "name": "Edit", "input": {"file_path": f"xxx{n}"}}
        for n in range(1200)
    ]
    results = [
        {"type": "tool_result", "tool_use_id": call["id"], "content": "ok"} for call in calls
    ]
    _child_stop(
        active,
        tmp_path,
        entries=[{"message": {"content": calls}}, {"message": {"content": results}}],
    )
    context = _context(_returned(active))
    receipt_line = next(line for line in context.splitlines() if line.startswith("{"))
    assert len(receipt_line) <= orchestrator.ACCEPTANCE_RECEIPT_BUDGET
    assert json.loads(receipt_line)["incomplete"] is True
    assert orchestrator.hook_output(_returned(active), agent=AGENT_CLAUDE) is None


def test_disabled_orchestration_does_not_record_or_deliver_receipts(active, tmp_path, monkeypatch):
    _child_stop(active, tmp_path, child="before-disable")
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_ONLY_V0)
    _child_stop(active, tmp_path)
    assert orchestrator.hook_output(_returned(active), agent=AGENT_CLAUDE) is None
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_ORCH_V1)
    context = _context(_returned(active))
    assert '"before-disable"' in context
    assert '"worker-1"' not in context
    assert orchestrator.hook_output(_returned(active), agent=AGENT_CLAUDE) is None


def test_codex_does_not_record_or_deliver_receipts(active, tmp_path):
    _child_stop(active, tmp_path, child="claude-worker")
    _child_stop(active, tmp_path, agent=AGENT_CODEX)
    assert orchestrator.hook_output(_returned(active), agent=AGENT_CODEX) is None
    context = _context(_returned(active))
    assert '"claude-worker"' in context
    assert '"worker-1"' not in context
    assert orchestrator.hook_output(_returned(active), agent=AGENT_CLAUDE) is None


def test_first_oversized_receipt_is_not_left_pending(active, tmp_path, monkeypatch):
    _child_stop(active, tmp_path)
    monkeypatch.setattr(orchestrator, "ACCEPTANCE_RECEIPT_BUDGET", 100)
    context = _context(_returned(active))
    assert "/repo/prod.conf" in context
    assert len(context) <= orchestrator.CLAUDE_ADDITIONAL_CONTEXT_LIMIT
    assert orchestrator.hook_output(_returned(active), agent=AGENT_CLAUDE) is None


def test_unrelated_prompt_delivers_and_consumes_pending_receipt(active, tmp_path):
    _child_stop(active, tmp_path)
    context = _context(_standing_prompt(active, "Explain a different topic"))
    assert "/repo/prod.conf" in context
    assert orchestrator.hook_output(_returned(active), agent=AGENT_CLAUDE) is None
