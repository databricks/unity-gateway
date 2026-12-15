"""Completion receipts expose helper edit evidence independently of its summary."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ucode.constants import AGENT_CLAUDE, SMART_ROUTER_CONFIG_VERSION_ENV_VAR
from ucode.os_compatibility import subprocess_cross_os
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
    assert "git diff" in context
    receipt = next(json.loads(line) for line in context.splitlines() if line.startswith("{"))
    assert receipt["shell_or_other_tools"] is True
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


def test_receipt_does_not_scan_large_repository(active, tmp_path, monkeypatch):
    repo = tmp_path / "monorepo"
    repo.mkdir()
    for number in range(500):
        (repo / f"untracked-{number}").touch()
    active["cwd"] = str(repo)

    def forbidden(*args, **kwargs):
        pytest.fail("acceptance receipts must not invoke git or scan the repository")

    original_scandir = os.scandir

    def scoped_scandir(path):
        if isinstance(path, (str, os.PathLike)) and Path(path).is_relative_to(repo):
            forbidden()
        return original_scandir(path)

    monkeypatch.setattr(subprocess_cross_os, "run", forbidden)
    monkeypatch.setattr(os, "scandir", scoped_scandir)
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
    assert "git diff" in context


def test_unreadable_receipt_preserves_delivery_with_an_evidence_warning(
    active, tmp_path, monkeypatch
):
    _child_stop(active, tmp_path)
    original_read = Path.read_text

    def denied_receipt(path, *args, **kwargs):
        if path.name.startswith("orchestrator-acceptance-"):
            raise PermissionError("cannot read receipt")
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", denied_receipt)
    context = _context(_returned(active))
    assert "unavailable" in context
    assert "git diff" in context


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


def test_acceptance_rule_is_visible_before_claudes_truncated_preview(active):
    context = _context({**active, "hook_event_name": "UserPromptSubmit", "prompt": "Fix it"})
    assert "git diff" in context[:2000]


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


def test_receipt_does_not_replace_the_next_real_user_task(active, tmp_path):
    _child_stop(active, tmp_path)
    _context({**active, "hook_event_name": "UserPromptSubmit", "prompt": "A different task"})
    # The ordinary prompt bookkeeping still runs when there is also a completed helper.
    task = orchestrator._session_file(active, "task")
    assert task is not None
    assert task.read_text() == "A different task"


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


def test_receipt_does_not_replace_prompt_routing(active, tmp_path, monkeypatch):
    _child_stop(active, tmp_path)
    monkeypatch.setattr(
        orchestrator,
        "routed_prompt_output",
        lambda *args, **kwargs: {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": "routed decision",
            }
        },
    )
    context = _context({**active, "hook_event_name": "UserPromptSubmit", "prompt": "Continue"})
    assert "routed decision" in context
    assert "/repo/prod.conf" in context
