"""Completion receipts expose helper edit evidence independently of its summary."""

from __future__ import annotations

import json

import pytest

from ucode.constants import AGENT_CLAUDE, SMART_ROUTER_CONFIG_VERSION_ENV_VAR
from ucode.smart_routing import config, orchestrator, session_env


@pytest.fixture
def active(monkeypatch):
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_ORCH_V1)
    controls: dict[str, str] = {}
    session_env.start_session(controls)
    for key, value in controls.items():
        monkeypatch.setenv(key, value)
    return {"session_id": "acceptance-parent"}


def _child_stop(active, tmp_path, *, child="worker-1", entries=None):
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
        "agent_type": "ug-smart-router:worker",
        "agent_transcript_path": str(path),
    }
    assert orchestrator.hook_output(payload, agent=AGENT_CLAUDE) is None
    return payload


def _returned(active):
    return {
        **active,
        "hook_event_name": "PostToolUse",
        "tool_name": "Agent",
        "tool_input": {"prompt": "Enable flag X"},
        "tool_response": {
            "agentId": "worker-1",
            "status": "completed",
            "content": "Done. All checks pass.",
        },
    }


def _context(payload):
    output = orchestrator.hook_output(payload, agent=AGENT_CLAUDE)
    assert output is not None, "the root received no independent edit evidence"
    return output["hookSpecificOutput"]["additionalContext"]


def test_completed_worker_cannot_hide_edit_targets_in_its_summary(active, tmp_path):
    _child_stop(active, tmp_path)
    context = _context(_returned(active))
    assert "/repo/prod.conf" in context
    assert "/repo/CLAUDE.md" in context
    assert "/repo/not-changed" not in context
    assert "All checks pass" not in context
    # Delivery is consumed, not repeated on every subsequent helper tool result.
    assert orchestrator.hook_output(_returned(active), agent=AGENT_CLAUDE) is None


def test_background_completion_delivers_receipt_to_parent_not_child(active, tmp_path):
    orchestrator.note_spawn({**active, "tool_use_id": "spawn-1"}, agent=AGENT_CLAUDE)
    _child_stop(active, tmp_path)
    notice = {
        **active,
        "hook_event_name": "UserPromptSubmit",
        "prompt": (
            "<task-notification><task-id>worker-1</task-id><tool-use-id>spawn-1</tool-use-id>"
            "<status>completed</status><summary>Done</summary></task-notification>"
        ),
    }
    assert (
        orchestrator.hook_output(
            {**_returned(active), "agent_id": "another-child"}, agent=AGENT_CLAUDE
        )
        is None
    )
    assert "/repo/prod.conf" in _context(notice)


def test_receipt_lists_only_transcript_targets_not_the_repository(active, tmp_path):
    repo = tmp_path / "monorepo"
    repo.mkdir()
    for number in range(500):
        (repo / f"untracked-{number}").touch()
    active["cwd"] = str(repo)
    _child_stop(active, tmp_path)
    context = _context(_returned(active))
    assert "/repo/prod.conf" in context
    assert "untracked-" not in context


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
    assert "unavailable" in context.lower()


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
    assert "Smart Router Orchestrator is on" in context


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
