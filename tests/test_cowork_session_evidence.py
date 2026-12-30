"""Offline checks prevent native Desktop task evidence from producing false passes."""

import copy
import json
import os
import runpy
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ucode.agents.desktop.cowork_routing import active_orchestrator_context
from ucode.smart_routing.orchestrator import DISABLED_CONTEXT
from ucode.smart_routing.routing import encode_anthropic_gateway_model

session_evidence = runpy.run_path(
    str(Path(__file__).parents[1] / "scripts/cowork-inference/session-evidence.py")
)
evaluate = session_evidence["evaluate"]
inspect_sessions = session_evidence["inspect_sessions"]
MTIME_SLACK_S = session_evidence["MTIME_SLACK_S"]
evaluate_routing = session_evidence["evaluate_routing"]


def test_transcript_checkpoint_ignores_trailing_native_metadata(tmp_path):
    transcript = tmp_path / "session.jsonl"
    rows = [
        {"type": "assistant", "uuid": "older-turn"},
        {"type": "system", "subtype": "local_command", "uuid": "latest-command"},
        {"type": "last-prompt", "leafUuid": "latest-command"},
        {"type": "atis-latch", "atis": {}},
        {"uuid": ""},
        {"uuid": "   "},
        {"uuid": 42},
    ]
    transcript.write_text("\n".join(map(json.dumps, rows)))
    assert session_evidence["transcript_checkpoint"](transcript) == "latest-command"
    assert session_evidence["read_records"](transcript) == rows


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"type": "last-prompt", "leafUuid": "unbacked"}],
        [{"uuid": None}],
        [{"uuid": ""}],
        [{"uuid": "  "}],
        [{"uuid": 42}],
    ],
)
def test_transcript_checkpoint_rejects_missing_or_invalid_uuids(tmp_path, rows):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("\n".join(map(json.dumps, rows)))
    with pytest.raises(RuntimeError, match="no valid UUID checkpoint"):
        session_evidence["transcript_checkpoint"](transcript)


@pytest.mark.parametrize("subagent_status", [None, "completed", "running"])
def test_task_work_completion_requires_a_fresh_finished_turn_and_terminal_tools(subagent_status):
    task = {"prompt": "Current task 8c71f1ab"}
    records = [
        {"message": {"role": "user", "content": task["prompt"]}},
        {
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "spawn", "name": "Agent", "input": {}}],
            },
        },
        {
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "spawn", "content": "done"}],
            },
            "toolUseResult": {"status": subagent_status} if subagent_status else None,
        },
        {
            "message": {
                "role": "assistant",
                "model": "claude-haiku-4-5",
                "stop_reason": "end_turn",
                "content": "A complete answer that fails the task assertion.",
            }
        },
    ]

    assert session_evidence["task_work_complete"](records, task) is (subagent_status == "completed")
    assert not session_evidence["task_work_complete"](
        [
            {"message": {"role": "user", "content": "Previous task 7c1d3a02"}},
            records[-1],
        ],
        task,
    )
    assert not session_evidence["task_work_complete"](records[:-1], task)
    malformed_tool = copy.deepcopy(records)
    malformed_tool[1]["message"]["content"][0].pop("id")
    assert not session_evidence["task_work_complete"](malformed_tool, task)


@pytest.mark.parametrize(
    "activity",
    [
        {"message": {"role": "assistant", "stop_reason": "tool_use", "content": []}},
        {"message": {"role": "assistant", "content": "Still working"}},
        {"message": {"role": "user", "content": "Continue with another request"}},
        {
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "background"}],
            },
            "toolUseResult": {"status": "completed"},
        },
        {"type": "system", "subtype": "local_command", "content": "follow-up command"},
    ],
)
def test_task_work_completion_rejects_native_activity_after_end_turn(activity):
    task = {"prompt": "Current task 6b7f24a1"}
    records = [
        {"message": {"role": "user", "content": task["prompt"]}},
        {
            "message": {
                "role": "assistant",
                "model": "claude-haiku-4-5",
                "stop_reason": "end_turn",
                "content": "The task answer is complete.",
            }
        },
        activity,
    ]

    assert not session_evidence["task_work_complete"](records, task)


def test_task_work_completion_rejects_background_launch_acknowledged_before_end_turn():
    task = {"prompt": "Current task 2a61d94c"}
    records = [
        {"message": {"role": "user", "content": task["prompt"]}},
        {
            "message": {
                "role": "assistant",
                "stop_reason": "tool_use",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "background-command",
                        "name": "Bash",
                        "input": {"command": "sleep 300", "run_in_background": True},
                    }
                ],
            }
        },
        {
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "background-command",
                        "content": "Command started in the background.",
                    }
                ],
            }
        },
        {
            "message": {
                "role": "assistant",
                "model": "claude-haiku-4-5",
                "stop_reason": "end_turn",
                "content": "The requested work is complete.",
            }
        },
    ]

    assert not session_evidence["task_work_complete"](records, task)


@pytest.mark.parametrize("audit", [False, True])
@pytest.mark.parametrize(
    "invalid", [None, "command", "action", "model", "unbacked", "stderr", "malformed"]
)
def test_native_command_receipts_require_matching_local_execution(audit, invalid):
    run = {"command": "ug:smart-router", "args": "off"}
    output = "ug: Smart Router is off"
    row = (
        {
            "type": "assistant",
            "local_command_run": run,
            "message": {"model": "<synthetic>", "content": [{"type": "text", "text": output}]},
        }
        if audit
        else {
            "type": "system",
            "subtype": "local_command",
            "commandRun": run,
            "content": f"<local-command-stdout>{output}</local-command-stdout>",
        }
    )
    if invalid in {"command", "action"}:
        run["command" if invalid == "command" else "args"] = "other"
    elif invalid == "model":
        row.update(type="assistant", message={"model": "real-model", "content": output})
    elif invalid == "unbacked":
        row.pop("local_command_run" if audit else "commandRun")
    elif invalid == "malformed":
        row["local_command_run" if audit else "commandRun"] = ["invalid"]
    elif invalid == "stderr":
        row = {
            "type": "system",
            "subtype": "local_command",
            "commandRun": run,
            "content": f"<local-command-stderr>{output}</local-command-stderr>",
        }
    assert session_evidence["command_output"](row, "off") == (None if invalid else output)


def prompt_hook_context(text, *, sidechain=False, event="UserPromptSubmit"):
    """A redacted parent hook-context record, shaped like Cowork's (Desktop 2.1.299) session.jsonl."""
    return {
        "parentUuid": "prompt",
        "isSidechain": sidechain,
        "attachment": {
            "type": "hook_additional_context",
            "content": [text],
            "hookName": event,
            "toolUseID": "hook-redacted",
            "hookEvent": event,
        },
        "rendered": [
            {"content": f"<system-reminder>\n{event} hook additional context: [redacted]"}
        ],
        "renderedRole": "system",
        "type": "attachment",
        "uuid": "hook-context",
        "timestamp": "2026-12-22T00:00:00.000Z",
        "userType": "external",
        "entrypoint": "local-agent",
        "cwd": "/sessions/redacted",
        "sessionId": "session-id",
        "version": "2.1.299",
        "gitBranch": "",
    }


def without_hook_contexts(records):
    return [
        row for row in records if row.get("attachment", {}).get("type") != "hook_additional_context"
    ]


def disable_routing(parent, task):
    """Routing-off legs have no prompt hook, so they carry no orchestrator context."""
    task["routingEnabled"] = False
    parent[:] = without_hook_contexts(parent)


@pytest.fixture
def routed_evidence():
    import hashlib

    haiku = "system.ai.claude-haiku-4-5"
    sonnet = "system.ai.claude-sonnet-4-6"
    assignment = "Say hello"
    task = {
        "parentModel": haiku,
        "candidates": [haiku, sonnet],
        "routingEnabled": True,
    }
    parent = [
        {
            "message": {
                "role": "assistant",
                "model": haiku,
                "content": [
                    {
                        "type": "tool_use",
                        "id": "spawn",
                        "name": "Agent",
                        "input": {"prompt": assignment},
                    }
                ],
            }
        },
        {
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "spawn"}],
            },
            "toolUseResult": {
                "agentId": "child",
                "status": "completed",
                "resolvedModel": sonnet,
                "agentType": "ug:ucode-route-sonnet",
            },
        },
        prompt_hook_context(active_orchestrator_context()),
        {
            "message": {
                "role": "assistant",
                "model": haiku,
                "stop_reason": "end_turn",
                "content": "hidden-value",
            }
        },
    ]
    children = {
        "child": [
            {
                "message": {
                    "role": "assistant",
                    "model": sonnet,
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "read",
                            "name": "Read",
                            "input": {"file_path": "/mnt/CoworkProbe/input.txt"},
                        }
                    ],
                }
            },
            {
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "read", "content": "hidden-value"}
                    ],
                }
            },
            {
                "message": {
                    "role": "assistant",
                    "model": sonnet,
                    "stop_reason": "end_turn",
                    "content": "hidden-value",
                }
            },
        ]
    }
    decisions = [
        {
            "tool_use_id": "spawn",
            "selected_model": sonnet,
            "requested_model": sonnet,
            "prompt": {"sha256": hashlib.sha256(assignment.encode()).hexdigest()},
        }
    ]
    return parent, children, decisions, task


def test_native_routing_requires_correlated_models_and_a_completed_child(routed_evidence):
    assert evaluate_routing(*routed_evidence)["status"] == "passed"


@pytest.mark.parametrize(
    "delivered",
    [
        [],
        [prompt_hook_context(DISABLED_CONTEXT)],
        [prompt_hook_context("ACTIVE", sidechain=True)],
        [prompt_hook_context("ACTIVE", event="SessionStart")],
    ],
    ids=["missing", "disabled", "sidechain", "session_start"],
)
def test_routing_on_requires_the_active_orchestrator_context_on_a_parent_prompt(
    routed_evidence, delivered
):
    parent, children, decisions, task = routed_evidence
    active = active_orchestrator_context()
    for row in delivered:
        row["attachment"]["content"] = [
            text.replace("ACTIVE", active) for text in row["attachment"]["content"]
        ]
    parent[:] = [*without_hook_contexts(parent), *delivered]
    assert evaluate_routing(parent, children, decisions, task) == {
        "status": "failed",
        "error": "Parent prompt lacks the active orchestrator context",
    }


@pytest.mark.parametrize("followup", [False, True])
def test_routing_off_rejects_the_active_orchestrator_context(routed_evidence, followup):
    parent, children, _, task = routed_evidence
    active = prompt_hook_context(active_orchestrator_context())
    disable_routing(parent, task)
    parent[1]["toolUseResult"]["agentType"] = "general-purpose"
    task["followup"] = followup
    parent.append(prompt_hook_context(DISABLED_CONTEXT))
    assert evaluate_routing(parent, children, [], task)["status"] == "passed"
    parent.append(active)
    assert evaluate_routing(parent, children, [], task) == {
        "status": "failed",
        "error": "Disabled routing still delivered the active orchestrator context",
    }
    active["isSidechain"] = True
    assert evaluate_routing(parent, children, [], task)["status"] == "passed"


def test_fresh_routing_off_needs_no_prompt_hook(routed_evidence):
    parent, children, _, task = routed_evidence
    disable_routing(parent, task)
    parent[1]["toolUseResult"]["agentType"] = "general-purpose"
    parent.append(prompt_hook_context("Unity Gateway connectors configured", event="SessionStart"))
    assert evaluate_routing(parent, children, [], task)["status"] == "passed"


@pytest.mark.parametrize(
    "contexts",
    [
        [],
        ["DISABLED", "Other hook context"],
        ["DISABLED\nresume automatic delegation"],
        ["DISABLED", "DISABLED"],
    ],
    ids=["missing", "superseded", "suffixed", "disabled"],
)
def test_same_task_off_requires_the_newest_prompt_context_to_be_disabled(routed_evidence, contexts):
    parent, children, _, task = routed_evidence
    disable_routing(parent, task)
    parent[1]["toolUseResult"]["agentType"] = "general-purpose"
    task["followup"] = True
    parent.extend(
        prompt_hook_context(text.replace("DISABLED", DISABLED_CONTEXT)) for text in contexts
    )
    parent.append(prompt_hook_context("Unrelated hook context", sidechain=True))
    result = evaluate_routing(parent, children, [], task)
    if contexts and contexts[-1] == "DISABLED":
        assert result["status"] == "passed"
    else:
        assert result == {
            "status": "failed",
            "error": "Same-task off did not deliver the disabled orchestrator context",
        }


@pytest.mark.parametrize("requested", ["system.ai.claude-sonnet-4-6", "system.ai.gpt-6-luna", None])
def test_native_routing_requires_the_requested_model_to_match_the_selected_route(
    routed_evidence, requested
):
    parent, children, decisions, task = routed_evidence
    decisions[0]["requested_model"] = requested
    result = evaluate_routing(parent, children, decisions, task)
    if requested == decisions[0]["selected_model"]:
        assert result["status"] == "passed"
    else:
        assert result["status"] == "failed"
        assert result["error"] == "UG requested model differs from the selected route"


@pytest.mark.parametrize(
    ("where", "reported", "status"),
    [
        ("parent", "anthropic.claude-haiku-4-5-20251001", "passed"),
        ("child", "anthropic.claude-sonnet-4-6-20260101", "passed"),
        ("parent", "system.ai.gpt-6-luna", "failed"),
        ("child", "system.ai.gpt-6-luna", "failed"),
    ],
)
def test_parent_and_child_share_generic_response_family_checks(
    routed_evidence, where, reported, status
):
    parent, children, decisions, task = routed_evidence
    records = parent if where == "parent" else children["child"]
    for row in records:
        if row.get("message", {}).get("role") == "assistant":
            row["message"]["model"] = reported
    result = evaluate_routing(parent, children, decisions, task)
    assert result["status"] == status
    if status == "failed":
        assert f"{where.title()} response does not match" in result["error"]


@pytest.mark.parametrize(
    "answer", ["hidden-value", "The subagent says: hidden-value", "something else entirely"]
)
def test_native_routing_accepts_any_completed_reply_text(routed_evidence, answer):
    parent, children, decisions, task = routed_evidence
    parent[-1]["message"]["content"] = answer
    children["child"][-1]["message"]["content"] = answer
    # A completed child reply does not require a file or a tool call.
    children["child"] = [children["child"][-1]]
    assert evaluate_routing(parent, children, decisions, task)["status"] == "passed"


@pytest.mark.parametrize("routing_enabled", [False, True])
@pytest.mark.parametrize(
    ("defect", "expected_error"),
    [
        (None, None),
        ("empty", "Child has no completed non-empty assistant reply"),
        ("mismatch", "Child has no completed non-empty assistant reply"),
        ("missing_receipt", "Child has no completed non-empty assistant reply"),
        ("running", "No completed native delegation receipt"),
        ("error", "No completed native delegation receipt"),
        ("model", "Child response does not match the selected model"),
        ("tool_use", "Child has no completed non-empty assistant reply"),
        ("tool_content", "Child has no completed non-empty assistant reply"),
        ("tool_content_missing_stop", "Child has no completed non-empty assistant reply"),
    ],
)
def test_native_child_without_stop_reason_requires_matching_completed_handback(
    routed_evidence, routing_enabled, defect, expected_error
):
    parent, children, decisions, task = routed_evidence
    if not routing_enabled:
        disable_routing(parent, task)
    receipt = parent[1]["toolUseResult"]
    receipt["agentType"] = "general-purpose"
    child = children["child"][-1]["message"]
    child.update(stop_reason=None, content=[{"type": "text", "text": "Hello there!"}])
    receipt["content"] = copy.deepcopy(child["content"])
    if defect == "empty":
        child["content"] = receipt["content"] = []
    elif defect == "mismatch":
        receipt["content"] = [{"type": "text", "text": "Another reply"}]
    elif defect == "missing_receipt":
        del receipt["content"]
    elif defect == "running":
        receipt["status"] = "running"
    elif defect == "error":
        parent[1]["message"]["content"][0]["is_error"] = True
    elif defect == "model":
        child["model"] = task["parentModel"]
    elif defect == "tool_use":
        child["stop_reason"] = "tool_use"
    elif defect in {"tool_content", "tool_content_missing_stop"}:
        child["content"].append(
            {"type": "tool_use", "id": "pending", "name": "Read", "input": {"file_path": "/tmp/a"}}
        )
        if defect == "tool_content_missing_stop":
            del child["stop_reason"]
    result = evaluate_routing(parent, children, decisions if routing_enabled else [], task)
    assert result["status"] == ("passed" if defect is None else "failed")
    assert result.get("error") == expected_error


def api_error_row(status):
    # The shape Claude Code persists for a failed request: a synthetic assistant message.
    row = {
        "type": "assistant",
        "isApiErrorMessage": True,
        "message": {
            "role": "assistant",
            "model": "<synthetic>",
            "stop_reason": "stop_sequence",
            "content": [{"type": "text", "text": f"API Error: {status} request failed"}],
        },
    }
    if status is not None:
        row["apiErrorStatus"] = status
    return row


@pytest.mark.parametrize("marker", ["all", "flag", "status", "text"])
@pytest.mark.parametrize("where", ["parent", "child"])
def test_native_routing_fails_on_each_recorded_inference_error_marker(
    routed_evidence, marker, where
):
    parent, children, decisions, task = routed_evidence
    row = api_error_row(400)
    if marker != "all":
        # Keep only one marker so each is proven independently of the others.
        if marker != "flag":
            del row["isApiErrorMessage"]
        if marker != "status":
            del row["apiErrorStatus"]
        if marker != "text":
            row["message"].update(model="system.ai.other", content="Request rejected")
    rows = parent if where == "parent" else children["child"]
    rows.insert(1, row)
    result = evaluate_routing(parent, children, decisions, task)
    assert result["status"] == "failed"
    prefix = "Parent" if where == "parent" else "Child child"
    assert result["error"].startswith(f"{prefix} inference call failed: ")
    assert ("HTTP 400" in result["error"]) == (marker in {"all", "status"})


def test_native_routing_ignores_an_api_error_in_a_failed_extra_child(routed_evidence):
    # Native recovery replaced the failed attempt; only completed delegations must succeed.
    parent, children, decisions, task = routed_evidence
    extra_call = copy.deepcopy(parent[0]["message"]["content"][0])
    extra_call["id"] = "extra"
    parent[0]["message"]["content"].append(extra_call)
    extra_receipt = copy.deepcopy(parent[1])
    extra_receipt["message"]["content"][0]["tool_use_id"] = "extra"
    extra_receipt["toolUseResult"].update(agentId="failed", status="failed")
    parent.insert(1, extra_receipt)
    children["failed"] = [api_error_row(400)]
    result = evaluate_routing(parent, children, decisions, task)
    assert result["status"] == "passed"
    assert result["incompleteDelegations"] == ["extra"]


def test_native_routing_allows_the_parent_to_read_the_file(routed_evidence):
    parent, children, decisions, task = routed_evidence
    parent[0]["message"]["content"].append(
        copy.deepcopy(children["child"][0]["message"]["content"][0])
    )
    assert evaluate_routing(parent, children, decisions, task)["status"] == "passed"


def test_native_routing_fails_when_the_parent_reply_is_an_api_error(routed_evidence):
    parent, children, decisions, task = routed_evidence
    parent[-1] = api_error_row(503)
    assert evaluate_routing(parent, children, decisions, task) == {
        "status": "failed",
        "error": "Parent inference call failed: HTTP 503: API Error: 503 request failed",
    }


@pytest.mark.parametrize("current_state", [None, "pending", "completed"])
def test_session_selection_rejects_a_recently_rewritten_task_with_a_different_nonce(
    routed_evidence, tmp_path, current_state
):
    parent, children, decisions, task = routed_evidence
    parent = without_hook_contexts(parent)
    base_prompt = "Delegate the file read"
    task.update(
        capability="routing",
        prompt=f"Task 22222222. {base_prompt}",
        startedAfter=datetime.now(UTC).isoformat(),
        routingEnabled=False,
        routerLogDirectory=str(tmp_path / "logs"),
    )
    directory = tmp_path / "projects/session"
    directory.mkdir(parents=True)
    stale = directory / "previous.jsonl"
    stale.write_text(
        "\n".join(
            map(
                json.dumps,
                [
                    {"message": {"role": "user", "content": f"Task 11111111. {base_prompt}"}},
                    *parent,
                ],
            )
        )
    )
    logs = Path(task["routerLogDirectory"])
    logs.mkdir()
    (logs / "cowork-previous.jsonl").write_text(
        json.dumps({**decisions[0], "type": "decision"}) + "\n"
    )
    if current_state:
        current = directory / "current.jsonl"
        records = [{"message": {"role": "user", "content": task["prompt"]}}]
        if current_state == "completed":
            fresh_parent = copy.deepcopy(parent)
            fresh_parent[1]["toolUseResult"]["agentType"] = "general-purpose"
            records.extend(fresh_parent)
            child = directory / "current/subagents/agent-child.jsonl"
            child.parent.mkdir(parents=True)
            child.write_text(
                "\n".join(json.dumps({**row, "agentId": "child"}) for row in children["child"])
            )
        current.write_text("\n".join(map(json.dumps, records)))
        earlier = datetime.fromisoformat(task["startedAfter"]).timestamp() - 0.5
        os.utime(current, (earlier, earlier))
    # A native metadata append can make the previous task the newest candidate.
    recent = time.time() + 60
    os.utime(stale, (recent, recent))
    result = inspect_sessions(tmp_path, task)
    assert result["status"] == ("passed" if current_state == "completed" else "pending")
    assert result.get("transcript") == (str(current) if current_state else None)


def test_followup_routing_checks_only_the_checkpointed_turn(routed_evidence, tmp_path):
    parent, children, decisions, task = copy.deepcopy(routed_evidence)
    parent = without_hook_contexts(parent)
    root = tmp_path / "sessions"
    directory = root / "account/org/run/.claude/projects/session"
    directory.mkdir(parents=True)
    path = directory / "session-id.jsonl"
    task.update(
        capability="routing",
        startedAfter="2020-01-01T00:00:00+00:00",
        prompt="Read current invoice",
        routingEnabled=False,
        candidates=task["candidates"],
        routerLogDirectory=str(tmp_path / "router"),
        sessionId="session-id",
        afterParentUuid="checkpoint",
        routingHistoryOffset=1,
    )
    old = {
        "uuid": "checkpoint",
        "message": {
            "role": "assistant",
            "model": task["parentModel"],
            "stop_reason": "end_turn",
            "content": "old invoice",
        },
    }
    parent.insert(0, {"message": {"role": "user", "content": task["prompt"]}})
    parent[2]["toolUseResult"]["agentType"] = "general-purpose"
    path.write_text("\n".join(map(json.dumps, [old, *parent])))
    child_dir = directory / path.stem / "subagents"
    child_dir.mkdir(parents=True)
    (child_dir / "agent-child.jsonl").write_text(
        "\n".join(json.dumps({**row, "agentId": "child"}) for row in children["child"])
    )
    logs = Path(task["routerLogDirectory"])
    logs.mkdir()
    history = logs / f"cowork-{path.stem}.jsonl"
    history.write_text(json.dumps({"type": "decision", **decisions[0]}) + "\n")
    assert inspect_sessions(root, task)["status"] == "passed"
    history.write_text(
        history.read_text() + json.dumps({"type": "decision", **decisions[0]}) + "\n"
    )
    result = inspect_sessions(root, task)
    assert result["status"] == "failed"
    assert result["workComplete"] is True
    assert result["error"] == "Disabled routing produced a classifier decision"


def test_native_routing_waits_for_a_nonblank_answer(routed_evidence):
    parent, children, decisions, task = routed_evidence
    parent[-1]["message"]["content"] = []
    assert evaluate_routing(parent, children, decisions, task)["status"] == "pending"


@pytest.mark.parametrize("finished", [False, True])
def test_native_routing_collects_only_its_own_children(routed_evidence, tmp_path, finished):
    parent, children, decisions, task = routed_evidence
    task.update(
        capability="routing",
        prompt="Delegate the file read",
        startedAfter="2020-01-01T00:00:00+00:00",
        routerLogDirectory=str(tmp_path / "logs"),
    )
    parent.insert(0, {"message": {"role": "user", "content": task["prompt"]}})
    if not finished:
        parent[-1]["message"]["content"] = []
    root = tmp_path / "projects/session/current.jsonl"
    child = root.parent / "current/subagents/agent-child.jsonl"
    unrelated = root.parent / "previous/subagents/agent-other.jsonl"
    log = tmp_path / "logs/cowork-current.jsonl"
    for path, records in [
        (root, parent),
        (child, [{**row, "agentId": "child"} for row in children["child"]]),
        (unrelated, [{"agentId": "other", "message": {"role": "assistant", "model": "unrelated"}}]),
        (log, [{**row, "type": "decision"} for row in decisions]),
    ]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(row) for row in records) + "\n")
    result = inspect_sessions(tmp_path, task)
    assert result["status"] == ("passed" if finished else "pending")
    assert result["childTranscripts"] == [str(child)]
    assert result["routingHistory"] == [{**row, "type": "decision"} for row in decisions]


@pytest.mark.parametrize("outcome", ["denied", "failed", "running", "missing"])
@pytest.mark.parametrize("routed", [False, True])
def test_native_routing_accepts_recovery_without_accepting_missing_route_evidence(
    routed_evidence, outcome, routed
):
    parent, children, decisions, task = routed_evidence
    completed_decisions = copy.deepcopy(decisions)
    extra_call = copy.deepcopy(parent[0]["message"]["content"][0])
    extra_call["id"] = "extra"
    parent[0]["message"]["content"].append(extra_call)
    if outcome == "denied":
        parent.insert(
            1,
            {
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "extra", "is_error": True},
                    ],
                }
            },
        )
    elif outcome != "missing":
        extra_receipt = copy.deepcopy(parent[1])
        extra_receipt["message"]["content"][0]["tool_use_id"] = "extra"
        extra_receipt["toolUseResult"].update(agentId="incomplete", status=outcome)
        parent.insert(1, extra_receipt)
    if routed:
        decisions.append({**decisions[0], "tool_use_id": "extra"})
    result = evaluate_routing(parent, children, decisions, task)
    expected = "failed" if routed and outcome == "missing" else "passed"
    assert result["status"] == expected
    if expected == "passed":
        assert result["routingDecisions"] == completed_decisions
        assert result["incompleteDelegations"] == ([] if outcome == "missing" else ["extra"])


@pytest.mark.parametrize("defect", ["assignment", "unoffered", "unknown_call", "only_failed_route"])
def test_failed_delegations_cannot_hide_invalid_decisions_or_prove_routing(routed_evidence, defect):
    parent, children, decisions, task = routed_evidence
    extra_call = copy.deepcopy(parent[0]["message"]["content"][0])
    extra_call["id"] = "denied"
    parent[0]["message"]["content"].append(extra_call)
    parent.insert(
        1,
        {
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "denied", "is_error": True},
                ],
            }
        },
    )
    denied_decision = {**decisions[0], "tool_use_id": "denied"}
    if defect == "assignment":
        denied_decision["prompt"] = {"sha256": "wrong"}
    elif defect == "unoffered":
        denied_decision["selected_model"] = "other-model"
    elif defect == "unknown_call":
        denied_decision["tool_use_id"] = "unknown"
    else:
        decisions.clear()
    decisions.append(denied_decision)
    assert evaluate_routing(parent, children, decisions, task)["status"] == "failed"


def test_disabled_routing_rejects_ug_roles_even_on_failed_extra_calls(routed_evidence):
    parent, children, decisions, task = routed_evidence
    disable_routing(parent, task)
    parent[1]["toolUseResult"]["agentType"] = "general-purpose"
    extra = copy.deepcopy(parent[0]["message"]["content"][0])
    extra.update(id="denied", input={"subagent_type": "ug:explorer"})
    parent[0]["message"]["content"].append(extra)
    parent.insert(
        1,
        {
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "denied", "is_error": True},
                ],
            }
        },
    )
    assert evaluate_routing(parent, children, [], task)["status"] == "failed"


def test_native_routing_ignores_synthetic_models_but_requires_real_model_evidence(routed_evidence):
    parent, children, decisions, task = routed_evidence
    for records in (parent, children["child"]):
        records.insert(0, {"message": {"role": "assistant", "model": "<synthetic>", "content": []}})
        records.insert(0, {"message": {"role": "assistant", "content": []}})
    assert evaluate_routing(parent, children, decisions, task)["status"] == "passed"
    for row in children["child"]:
        if row.get("message", {}).get("role") == "assistant":
            row["message"].pop("model", None)
    assert evaluate_routing(parent, children, decisions, task)["status"] == "failed"


@pytest.mark.parametrize(
    "defect",
    [
        "fallback",
        "blank_child_answer",
        "incomplete_child",
        "failed_child_call",
        "missing_child_result",
        "no_child",
        "no_decision",
        "assignment",
        "unoffered",
    ],
)
def test_native_routing_rejects_false_success(routed_evidence, defect):
    parent, children, decisions, task = routed_evidence
    if defect == "fallback":
        parent[1]["toolUseResult"]["resolvedModel"] = task["parentModel"]
    elif defect == "blank_child_answer":
        children["child"][-1]["message"]["content"] = ""
    elif defect == "incomplete_child":
        children["child"][-1]["message"].pop("stop_reason")
    elif defect == "failed_child_call":
        parent[1]["message"]["content"][0]["is_error"] = True
    elif defect == "missing_child_result":
        parent[1]["message"]["content"][0]["type"] = "text"
    elif defect == "no_child":
        children.clear()
    elif defect == "no_decision":
        decisions.clear()
    elif defect == "assignment":
        decisions[0]["prompt"]["sha256"] = "wrong"
    else:
        task["candidates"] = [task["parentModel"]]
    assert evaluate_routing(parent, children, decisions, task)["status"] == "failed"


@pytest.mark.parametrize("agent_type", ["ug:ucode-route-sonnet", "ug:explorer", "ug:researcher"])
@pytest.mark.parametrize("location", ["call", "receipt"])
def test_native_routing_disabled_control_rejects_routed_roles(
    routed_evidence, agent_type, location
):
    parent, children, decisions, task = routed_evidence
    disable_routing(parent, task)
    parent[1]["toolUseResult"]["agentType"] = "general-purpose"
    agent_input = parent[0]["message"]["content"][0]["input"]
    agent_input["subagent_type"] = "general-purpose"
    target, key = (
        (agent_input, "subagent_type")
        if location == "call"
        else (parent[1]["toolUseResult"], "agentType")
    )
    target[key] = agent_type
    assert evaluate_routing(parent, children, [], task)["status"] == "failed"
    target[key] = "general-purpose"
    assert evaluate_routing(parent, children, [], task)["status"] == "passed"
    assert evaluate_routing(parent, children, decisions, task)["status"] == "failed"


@pytest.fixture
def evidence():
    task = {
        "capability": "skill",
        "prompt": "Use the fixture skill and read its reference file.",
        "expected": "proof-a12345",
        "expectedFile": r"C:\fixture\facts.txt",
        "skill": "fixture:summary",
    }
    records = [
        {"message": {"role": "user", "content": task["prompt"]}},
        {
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "skill",
                        "name": "Skill",
                        "input": {"skill": task["skill"]},
                    },
                    {
                        "type": "tool_use",
                        "id": "read",
                        "name": "Read",
                        "input": {"file_path": task["expectedFile"]},
                    },
                ],
            }
        },
        {
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "skill", "content": "Launching skill"},
                    {
                        "type": "tool_result",
                        "tool_use_id": "read",
                        "content": "1→" + task["expected"],
                    },
                ],
            }
        },
        {
            "message": {
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": task["expected"]}],
            }
        },
    ]
    return records, task


def test_pinned_task_rejects_missing_model_on_an_earlier_response(evidence):
    records, task = evidence
    task.update(
        expectedModel="system.ai.claude-haiku-4-5", candidates=["system.ai.claude-haiku-4-5"]
    )
    records[1]["message"]["model"] = None
    records[-1]["message"]["model"] = task["expectedModel"]
    result = evaluate(records, task)
    assert result["status"] == "failed"
    assert "pinned model" in result["error"]


@pytest.mark.parametrize("kind", ["explicit", "routed"])
@pytest.mark.parametrize(
    ("expected", "reported", "status"),
    [
        ("system.ai.glm-5-3", "GLM-5.3-worker-7", "passed"),
        ("system.ai.glm-5-3-flash", "glm-5-3-flash-worker-7", "passed"),
        ("system.ai.glm-5-3", "glm-5-3-flash-worker-7", "failed"),
        ("system.ai.glm-5-3-flash", "glm-5-3-worker-7", "failed"),
        ("system.ai.kimi-k3", "provider_KIMI-K3_worker-2", "passed"),
        ("system.ai.gpt-6-luna", "glm-5-3-worker-7", "failed"),
        ("system.ai.glm-5-3", "claude-haiku-4-5", "failed"),
        ("system.ai.glm-5-3", "glm-5-30-worker-7", "failed"),
        ("system.ai.glm-5-3", "otherglm-5-3-worker-7", "failed"),
        ("system.ai.glm-5-3", None, "failed"),
        ("system.ai.claude-haiku-4-5", "claude-haiku-4-5-20251001", "passed"),
        ("system.ai.claude-haiku-4-5", "anthropic.claude-haiku-4-5-20251001", "passed"),
        ("system.ai.claude-haiku-4-5", "system.ai.claude-haiku-4-5", "passed"),
        ("system.ai.claude-haiku-4-5", "system.ai.gpt-6-luna", "failed"),
        ("system.ai.future-model-7", "provider.future-model-7-r2", "passed"),
    ],
)
def test_model_response_requires_the_catalog_keyword(
    evidence, routed_evidence, kind, expected, reported, status
):
    candidates = [
        encode_anthropic_gateway_model(model)
        for model in (
            "system.ai.glm-5-3",
            "system.ai.glm-5-3-flash",
            "system.ai.kimi-k3",
            "system.ai.gpt-6-luna",
            "system.ai.claude-haiku-4-5",
            "system.ai.claude-sonnet-4-6",
            "system.ai.future-model-7",
        )
    ]
    if kind == "explicit":
        records, task = evidence
        task.update(expectedModel=expected, candidates=candidates)
        for record in records:
            if record["message"]["role"] == "assistant":
                record["message"]["model"] = reported
        result = evaluate(records, task)
    else:
        parent, children, decisions, task = routed_evidence
        selected = encode_anthropic_gateway_model(expected)
        task["candidates"] = candidates
        decisions[0].update(selected_model=selected, requested_model=selected)
        parent[1]["toolUseResult"]["resolvedModel"] = selected
        for row in children["child"]:
            if row["message"]["role"] == "assistant":
                row["message"]["model"] = reported
        result = evaluate_routing(parent, children, decisions, task)
    assert result["status"] == status


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize(
    ("expected", "reported", "status"),
    [
        ("system.ai.glm-5-3", "GLM-5.3-worker-7", "passed"),
        ("system.ai.glm-5-3", "glm-5-3-flash-worker-7", "failed"),
        ("system.ai.claude-haiku-4-5", "anthropic.claude-haiku-4-5-20251001", "passed"),
    ],
)
def test_explicit_task_loads_ug_profile_inventory_for_variant_checks(
    evidence, tmp_path, platform, expected, reported, status
):
    records, task = evidence
    application = tmp_path / (
        "Library/Application Support/Claude-3p"
        if platform == "macos"
        else "AppData/Local/Claude-3p"
    )
    root = application / "local-agent-mode-sessions"
    transcript = root / "account/org/run/.claude/projects/session/current.jsonl"
    transcript.parent.mkdir(parents=True)
    task.update(expectedModel=expected, startedAfter="2020-01-01T00:00:00+00:00")
    for row in records:
        if row["message"]["role"] == "assistant":
            row["message"]["model"] = reported
    transcript.write_text("\n".join(map(json.dumps, records)))
    profile = application / "configLibrary/5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6.json"
    profile.parent.mkdir()
    profile.write_text(
        json.dumps(
            {
                "inferenceModels": [
                    {"name": encode_anthropic_gateway_model(name)}
                    for name in (
                        "system.ai.glm-5-3",
                        "system.ai.glm-5-3-flash",
                        "system.ai.claude-haiku-4-5",
                    )
                ]
            }
        )
    )
    assert inspect_sessions(root, task)["status"] == status


@pytest.mark.parametrize("defect", ["missing", "unreadable", "invalid", "empty"])
def test_missing_or_unreadable_inventory_cannot_skip_model_variant_checks(
    tmp_path, monkeypatch, defect
):
    root = tmp_path / "local-agent-mode-sessions"
    root.mkdir()
    profile = tmp_path / "configLibrary/5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6.json"
    if defect != "missing":
        profile.parent.mkdir()
        profile.write_text("invalid" if defect == "invalid" else '{"inferenceModels": []}')
    if defect == "unreadable":
        read_text = Path.read_text

        def denied(path, *args, **kwargs):
            if path == profile:
                raise PermissionError("profile is unreadable")
            return read_text(path, *args, **kwargs)

        # File-access denial is external; inventory loading and error propagation stay real.
        monkeypatch.setattr(Path, "read_text", denied)
    result = inspect_sessions(
        root, {"expectedModel": "system.ai.glm-5-3", "startedAfter": "2020-01-01T00:00:00+00:00"}
    )
    assert result["status"] == "failed"
    assert "model inventory" in result["error"]


@pytest.mark.parametrize("real_model", ["gpt-6-luna", "claude-haiku-4-5", None, "<synthetic>"])
def test_completed_tool_task_requires_a_real_reply_despite_synthetic_records(evidence, real_model):
    records, task = evidence
    task.update(expectedModel="system.ai.gpt-6-luna", candidates=["system.ai.gpt-6-luna"])
    for record in records:
        if record["message"]["role"] == "assistant":
            record["message"]["model"] = real_model
    records.insert(
        1, {"message": {"role": "assistant", "model": "<synthetic>", "content": "API error"}}
    )

    result = evaluate(records, task)

    assert result["status"] == ("passed" if real_model == "gpt-6-luna" else "failed")
    assert result["assistantModels"] == (
        [] if real_model == "<synthetic>" else [real_model, real_model]
    )


@pytest.mark.parametrize("capability", ["file", "skill"])
def test_requires_completed_native_file_and_skill_results(evidence, capability):
    records, task = evidence
    task["capability"] = capability
    if capability == "file":
        records[1]["message"]["content"].pop(0)
    assert evaluate(records, task)["status"] == "passed"


@pytest.fixture
def delegated_evidence(evidence):
    child, task = evidence
    task.update(expectedModel="system.ai.gpt-6-luna", candidates=["system.ai.gpt-6-luna"])
    parent = [
        copy.deepcopy(child[0]),
        {
            "message": {
                "role": "assistant",
                "model": task["expectedModel"],
                "content": [{"type": "tool_use", "id": "delegate", "name": "Agent", "input": {}}],
            }
        },
        {
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "delegate", "content": task["expected"]}
                ],
            },
            "toolUseResult": {"status": "completed", "agentId": "child"},
        },
        copy.deepcopy(child[-1]),
    ]
    parent[-1]["message"]["model"] = task["expectedModel"]
    for row in child:
        row["agentId"] = "child"
        if row["message"].get("role") == "assistant":
            row["message"]["model"] = task["expectedModel"]
    return parent, {"child": child}, task


@pytest.mark.parametrize("platform", ["macos", "windows"])
@pytest.mark.parametrize("capability", ["file", "skill"])
def test_completed_delegated_tool_evidence_is_scoped_to_the_native_child(
    delegated_evidence, tmp_path, platform, capability
):
    parent, children, task = delegated_evidence
    task.update(platform=platform, capability=capability, startedAfter="2020-01-01T00:00:00+00:00")
    if platform == "macos":
        task["expectedFile"] = "/Users/runner/CoworkProbe/input.txt"
        children["child"][1]["message"]["content"][1]["input"]["file_path"] = task["expectedFile"]
    transcript = tmp_path / "projects/session/current.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("\n".join(map(json.dumps, parent)))
    child_path = transcript.parent / "current/subagents/agent-child.jsonl"
    child_path.parent.mkdir(parents=True)
    child_path.write_text("\n".join(map(json.dumps, children["child"])))

    result = inspect_sessions(tmp_path, task)

    assert result["status"] == "passed"
    assert result["workComplete"] is True
    assert result["file"] == task["expectedFile"]
    assert result["answer"] == task["expected"]
    assert result["childTranscripts"] == [str(child_path)]
    assert set(result["assistantModels"]) == {task["expectedModel"]}


@pytest.mark.parametrize(
    "invalid",
    [
        "missing_child",
        "wrong_agent",
        "running",
        "failed",
        "delegation_error",
        "not_delegation",
        "wrong_file",
        "wrong_contents",
        "read_error",
        "wrong_id",
        "wrong_answer",
        "wrong_model",
        "child_wrong_model",
        "child_api_error",
        "cross_transcript_result",
    ],
)
def test_delegated_handbacks_cannot_replace_correlated_native_tool_evidence(
    delegated_evidence, invalid
):
    parent, children, task = delegated_evidence
    task["capability"] = "file"
    child = children["child"]
    if invalid == "missing_child":
        children.clear()
    elif invalid == "wrong_agent":
        parent[2]["toolUseResult"]["agentId"] = "other"
    elif invalid in {"running", "failed"}:
        parent[2]["toolUseResult"]["status"] = invalid
    elif invalid == "delegation_error":
        parent[2]["message"]["content"][0]["is_error"] = True
    elif invalid == "not_delegation":
        parent[1]["message"]["content"][0]["name"] = "Bash"
    elif invalid == "wrong_file":
        child[1]["message"]["content"][1]["input"]["file_path"] = "other.txt"
    elif invalid == "wrong_contents":
        child[2]["message"]["content"][1]["content"] = "other value"
    elif invalid == "read_error":
        child[2]["message"]["content"][1]["is_error"] = True
    elif invalid == "wrong_id":
        child[2]["message"]["content"][1]["tool_use_id"] = "unrelated"
    elif invalid == "wrong_answer":
        parent[-1]["message"]["content"][0]["text"] = "other answer"
    elif invalid == "wrong_model":
        parent[-1]["message"]["model"] = "claude-haiku-4-5"
    elif invalid == "child_wrong_model":
        child[1]["message"]["model"] = "claude-haiku-4-5"
    elif invalid == "child_api_error":
        child.append({"type": "assistant", "isApiErrorMessage": True, "apiErrorStatus": 500})
    elif invalid == "cross_transcript_result":
        parent[2]["message"]["content"].append(child[2]["message"]["content"].pop())

    assert evaluate(parent, task, children)["status"] == "failed"


@pytest.mark.parametrize(
    ("expected", "answer", "status"),
    [
        ("c8dcd8", "c8dcd8", "passed"),
        ("c8dcd8", "c8dcd8-d8", "failed"),
        ("file-proof-c8dc-dcd8-4f63", "file-proof-c8dc-dcd8-4f63-4f63", "failed"),
    ],
)
def test_file_values_require_an_exact_completed_answer(evidence, expected, answer, status):
    records, task = evidence
    task.update(capability="file", expected=expected)
    records[2]["message"]["content"][1]["content"] = "0\t" + expected
    records[-1]["message"]["content"][0]["text"] = answer
    result = evaluate(records, task)
    assert result["status"] == status
    if status == "failed":
        assert result["error"] == "Completed answer does not match the file"


def test_accepts_windows_path_separators_used_by_native_read(evidence):
    records, task = evidence
    records[1]["message"]["content"][1]["input"]["file_path"] = r"c:\\fixture\\facts.txt"
    assert evaluate(records, task)["status"] == "passed"


@pytest.mark.parametrize("same_case", [True, False])
def test_macos_file_paths_preserve_case(evidence, same_case):
    records, task = evidence
    task.update(platform="macos", expectedFile="/Users/runner/CoworkProbe/input.txt")
    records[1]["message"]["content"][1]["input"]["file_path"] = (
        task["expectedFile"] if same_case else task["expectedFile"].lower()
    )
    assert evaluate(records, task)["status"] == ("passed" if same_case else "failed")


@pytest.mark.parametrize(
    "invalid",
    [
        "wrong_file",
        "wrong_contents",
        "read_error",
        "skill_error",
        "wrong_id",
        "missing_skill",
        "wrong_answer",
    ],
)
def test_rejects_invalid_tool_evidence(evidence, invalid):
    records, task = evidence
    calls = records[1]["message"]["content"]
    results = records[2]["message"]["content"]
    if invalid == "wrong_file":
        calls[1]["input"]["file_path"] = r"C:\other\facts.txt"
    elif invalid == "wrong_contents":
        results[1]["content"] = "different value"
    elif invalid == "read_error":
        results[1]["is_error"] = True
    elif invalid == "skill_error":
        results[0]["is_error"] = True
    elif invalid == "wrong_id":
        results[1]["tool_use_id"] = "unrelated"
    elif invalid == "missing_skill":
        calls.pop(0)
    elif invalid == "wrong_answer":
        records[3]["message"]["content"][0]["text"] = "different answer"
    assert evaluate(records, task)["status"] == "failed"


@pytest.mark.parametrize("tool_index", [0, 1], ids=["skill", "read"])
@pytest.mark.parametrize("value", [None, [], 42, "invalid"])
def test_malformed_tool_inputs_cannot_prove_execution(evidence, tool_index, value):
    records, task = evidence
    records[1]["message"]["content"][tool_index]["input"] = value
    result = evaluate(records, task)
    assert result["status"] == "failed"
    assert "No successful" in result["error"]


@pytest.mark.parametrize("value", [None, [], 42, {}])
def test_malformed_read_paths_cannot_prove_execution(evidence, value):
    records, task = evidence
    records[1]["message"]["content"][1]["input"]["file_path"] = value
    assert evaluate(records, task) == {
        "status": "failed",
        "error": "No successful Read of the expected file and contents",
    }


@pytest.mark.parametrize("record_index, field", [(1, "id"), (2, "tool_use_id")])
@pytest.mark.parametrize("value", [None, [], {}])
def test_malformed_tool_ids_cannot_prove_execution(evidence, record_index, field, value):
    records, task = evidence
    records[record_index]["message"]["content"][1][field] = value
    assert evaluate(records, task)["status"] == "failed"


@pytest.mark.parametrize("incomplete", ["other_prompt", "unfinished", "no_answer"])
def test_unrelated_or_incomplete_sessions_cannot_pass(evidence, incomplete):
    records, task = evidence
    if incomplete == "other_prompt":
        records[0]["message"]["content"] = "A different task"
    elif incomplete == "unfinished":
        records[3]["message"]["stop_reason"] = "tool_use"
    else:
        records.pop()
    assert evaluate(records, task)["status"] == "pending"


@pytest.mark.parametrize(
    "content", [None, [None, "unstructured text", {"type": "text", "text": None}]]
)
def test_ignores_unrelated_non_message_content(evidence, content):
    records, task = evidence
    records[:0] = [None, "metadata", {"message": {"role": "user", "content": content}}]
    records[4]["message"]["content"].extend([None, "metadata"])
    assert evaluate(records, task)["status"] == "passed"


@pytest.mark.parametrize("content", [None, ["proof-a12345"], [{"type": "text", "text": None}]])
def test_unstructured_tool_result_cannot_prove_a_read(evidence, content):
    records, task = evidence
    records[2]["message"]["content"][1]["content"] = content
    assert evaluate(records, task)["status"] == "failed"


@pytest.mark.parametrize("missing_at", ["stat", "read_text"])
@pytest.mark.parametrize("remaining_session", [False, True])
def test_transcript_rotation_preserves_pending_and_valid_sessions(
    evidence, tmp_path, monkeypatch, missing_at, remaining_session
):
    records, task = evidence
    task["startedAfter"] = datetime.fromtimestamp(0, tz=UTC).isoformat()
    directory = tmp_path / "projects" / "session"
    directory.mkdir(parents=True)
    disappearing = directory / "rotated.jsonl"
    disappearing.write_text("{}\n")
    if remaining_session:
        (directory / "active.jsonl").write_text("\n".join(map(json.dumps, records)))
    newest = time.time() + 60
    os.utime(disappearing, (newest, newest))
    original = getattr(Path, missing_at)

    def remove_during_inspection(path, *args, **kwargs):
        if path == disappearing:
            path.unlink(missing_ok=True)
        return original(path, *args, **kwargs)

    # Force the filesystem race at its boundary; the parser and surviving file stay real.
    monkeypatch.setattr(Path, missing_at, remove_during_inspection)
    result = inspect_sessions(tmp_path, task)
    assert result["status"] == ("passed" if remaining_session else "pending")


def test_pending_matching_transcript_is_available_for_timeout_evidence(mcp_evidence, tmp_path):
    records, task = mcp_evidence
    task["startedAfter"] = datetime.fromtimestamp(0, tz=UTC).isoformat()
    directory = tmp_path / "projects" / "session"
    directory.mkdir(parents=True)
    unrelated = directory / "other.jsonl"
    unrelated.write_text(json.dumps({"message": {"role": "user", "content": "other"}}))
    pending = directory / "pending.jsonl"
    pending.write_text("\n".join(map(json.dumps, records[:2])) + "\n{partial")
    result = inspect_sessions(tmp_path, task)
    assert result == {"status": "pending", "transcript": str(pending)}


@pytest.mark.parametrize("role", ["user", "assistant"])
def test_pending_session_requires_the_task_prompt_from_the_user(mcp_evidence, tmp_path, role):
    _, task = mcp_evidence
    task["startedAfter"] = datetime.fromtimestamp(0, tz=UTC).isoformat()
    directory = tmp_path / "projects" / "session"
    directory.mkdir(parents=True)
    transcript = directory / "pending.jsonl"
    transcript.write_text(json.dumps({"message": {"role": role, "content": task["prompt"]}}))
    result = inspect_sessions(tmp_path, task)
    assert result == (
        {"status": "pending", "transcript": str(transcript)}
        if role == "user"
        else {"status": "pending"}
    )


def test_transcript_permission_errors_are_not_hidden(tmp_path, monkeypatch):
    directory = tmp_path / "projects" / "session"
    directory.mkdir(parents=True)
    (directory / "unreadable.jsonl").write_text("{}\n")

    def denied(*args, **kwargs):
        raise PermissionError("unreadable transcript")

    monkeypatch.setattr(Path, "read_text", denied)
    with pytest.raises(PermissionError, match="unreadable transcript"):
        inspect_sessions(tmp_path, {"startedAfter": "1970-01-01T00:00:00+00:00"})


@pytest.mark.parametrize("template", ["1\t{}", "```\n1\t{}\n```"])
def test_tool_display_format_is_not_the_file_value(evidence, template):
    records, task = evidence
    records[-1]["message"]["content"][0]["text"] = template.format(task["expected"])
    assert evaluate(records, task)["status"] == "failed"


@pytest.fixture
def mcp_evidence():
    task = {
        "capability": "mcp",
        "prompt": "Use the web_search connector to find the Databricks website.",
        "mcpServer": "web_search",
        "mcpTool": "web_search",
    }
    records = [
        {"message": {"role": "user", "content": task["prompt"]}},
        {
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "search",
                        "name": "mcp__web_search__web_search",
                        "input": {"query": "Databricks official website"},
                    }
                ],
            }
        },
        {
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "search",
                        "content": [
                            {"type": "text", "text": "Databricks (https://www.databricks.com/)"}
                        ],
                    }
                ],
            }
        },
        {
            "message": {
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "**https://www.databricks.com**"}],
            }
        },
    ]
    return records, task


def test_mcp_search_requires_a_shared_official_databricks_url(mcp_evidence):
    records, task = mcp_evidence
    result = evaluate(records, task)
    assert result["status"] == "passed", result
    assert result["mcpToolName"] == "mcp__web_search__web_search"
    assert result["url"] == "https://www.databricks.com"


@pytest.mark.parametrize("model", ["gpt-6-luna", "claude-haiku-4-5", None])
def test_mcp_search_requires_the_expected_non_claude_keyword(mcp_evidence, model):
    records, task = mcp_evidence
    task.update(expectedModel="system.ai.gpt-6-luna", candidates=["system.ai.gpt-6-luna"])
    for record in records:
        if record["message"]["role"] == "assistant":
            record["message"]["model"] = model

    result = evaluate(records, task)

    assert result["status"] == ("passed" if model == "gpt-6-luna" else "failed")
    assert result["assistantModels"] == [model, model]


def test_mcp_search_ignores_utm_source_attribution(mcp_evidence):
    records, task = mcp_evidence
    _search_result(records)["content"] = [
        {"type": "text", "text": "https://www.databricks.com/?utm_source=openai"}
    ]
    result = evaluate(records, task)
    assert result["status"] == "passed", result
    assert result["url"] == "https://www.databricks.com"


@pytest.mark.parametrize(
    "search_url, answer_url, expected_status",
    [
        (
            "https://www.databricks.com/product?category=ai&utm_source=openai#overview",
            "https://www.databricks.com/product?category=ai#overview",
            "passed",
        ),
        (
            "https://www.databricks.com/product?category=ai&utm_source=openai#overview",
            "https://www.databricks.com/product?category=data#overview",
            "failed",
        ),
        (
            "https://www.databricks.com/product?category=ai&utm_source=openai#overview",
            "https://www.databricks.com/product?category=ai#details",
            "failed",
        ),
    ],
)
def test_mcp_search_preserves_other_query_parameters_and_fragments(
    mcp_evidence, search_url, answer_url, expected_status
):
    records, task = mcp_evidence
    _search_result(records)["content"] = [{"type": "text", "text": search_url}]
    records[3]["message"]["content"][0]["text"] = answer_url
    result = evaluate(records, task)
    assert result["status"] == expected_status


def test_mcp_search_requires_full_result_url_not_just_homepage(mcp_evidence):
    records, task = mcp_evidence
    result_url = "https://www.databricks.com/example/guide.pdf?source=search"
    _search_result(records)["content"] = [{"type": "text", "text": result_url}]
    records[3]["message"]["content"] = [{"type": "text", "text": "https://www.databricks.com"}]
    assert evaluate(records, task)["status"] == "failed"
    records[3]["message"]["content"] = [{"type": "text", "text": result_url}]
    result = evaluate(records, task)
    assert result["status"] == "passed"
    assert result["url"] == result_url


def test_mcp_search_ignores_malformed_urls_beside_an_official_one(mcp_evidence):
    records, task = mcp_evidence
    _search_result(records)["content"] = [
        {"type": "text", "text": "https://[invalid https://www.databricks.com/"}
    ]
    result = evaluate(records, task)
    assert result["status"] == "passed", result
    assert result["url"] == "https://www.databricks.com"


def test_mcp_search_accepts_a_url_from_a_later_search(mcp_evidence):
    records, task = mcp_evidence
    first_call, first_result = _search_call(records), _search_result(records)
    second_call = {**first_call, "id": "search-2"}
    second_result = {
        **first_result,
        "tool_use_id": "search-2",
        "content": [{"type": "text", "text": "https://databricks.com/product"}],
    }
    records[1]["message"]["content"].append(second_call)
    records[2]["message"]["content"].append(second_result)
    records[3]["message"]["content"] = [{"type": "text", "text": "https://databricks.com/product"}]
    result = evaluate(records, task)
    assert result["status"] == "passed", result
    assert result["mcpToolId"] == "search-2"
    assert result["url"] == "https://databricks.com/product"


def _search_call(records):
    return records[1]["message"]["content"][0]


def _search_result(records):
    return records[2]["message"]["content"][0]


@pytest.mark.parametrize(
    "invalid",
    [
        "native_web_search",
        "other_tool",
        "other_connector",
        "empty_query",
        "tool_error",
        "missing_result",
        "lookalike_host",
        "answer_without_url",
        "answer_url_not_searched",
    ],
)
def test_mcp_search_rejects_unproven_or_unrelated_answers(mcp_evidence, invalid):
    records, task = mcp_evidence
    answer = records[3]["message"]["content"][0]
    match invalid:
        case "native_web_search":
            _search_call(records)["name"] = "WebSearch"
        case "other_tool":
            _search_call(records)["name"] = "mcp__web_search__fetch"
        case "other_connector":
            _search_call(records)["name"] = "mcp__other__web_search"
        case "empty_query":
            _search_call(records)["input"] = {"query": " "}
        case "tool_error":
            _search_result(records)["is_error"] = True
        case "missing_result":
            records.pop(2)
        case "lookalike_host":
            _search_result(records)["content"] = "https://databricks.com.example.org/"
            answer["text"] = "https://databricks.com.example.org"
        case "answer_without_url":
            answer["text"] = "The Databricks website."
        case "answer_url_not_searched":
            answer["text"] = "https://databricks.com/product"
    assert evaluate(records, task)["status"] == "failed"


def _deferred_tools(*names):
    return {"attachment": {"type": "deferred_tools_delta", "addedNames": list(names)}}


def _without_search(records):
    # The model looked for the connector, found nothing, and ended the turn without a URL.
    unavailable = "I don't have access to the mcp__web_search__web_search tool."
    return [
        records[0],
        {"message": {"role": "assistant", "content": [{"type": "text", "text": "Searching"}]}},
        {
            "message": {
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": unavailable}],
            }
        },
    ]


def test_mcp_session_without_the_connector_tool_reports_the_desktop_race(mcp_evidence):
    records, task = mcp_evidence
    records = [
        _deferred_tools("TaskCreate", "mcp__cowork__create_artifact"),
        *_without_search(records),
    ]
    result = evaluate(records, task)
    assert result["status"] == "failed"
    assert result["connectorAttached"] is False
    assert result["error"] == "web_search connector not attached to session (Desktop race)"


@pytest.mark.parametrize(
    "shape", ["offered_without_search", "offered_with_failed_search", "no_tool_listing"]
)
def test_mcp_connector_race_requires_proof_that_the_tool_was_never_offered(mcp_evidence, shape):
    records, task = mcp_evidence
    match shape:
        case "offered_without_search":
            records = [_deferred_tools("mcp__web_search__web_search"), *_without_search(records)]
        case "offered_with_failed_search":
            _search_result(records)["is_error"] = True
            records = [_deferred_tools("TaskCreate"), *records]
        case "no_tool_listing":
            records = _without_search(records)
    result = evaluate(records, task)
    assert result["status"] == "failed"
    assert "connectorAttached" not in result
    assert result["error"] == "No successful MCP web search returned an official Databricks URL"


def test_offered_connector_still_requires_a_shared_official_url(mcp_evidence):
    records, task = mcp_evidence
    records = [_deferred_tools("mcp__web_search__web_search"), *records]
    assert evaluate(records, task)["status"] == "passed"
    records[-1]["message"]["content"][0]["text"] = "https://databricks.com/product"
    assert evaluate(records, task)["status"] == "failed"


def local_time(value):
    return (
        datetime.fromisoformat(value).replace(tzinfo=UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    )


def test_timeout_progress_preserves_only_safe_signals_from_stalled_session(tmp_path):
    import subprocess
    import sys

    task = tmp_path / "task.json"
    task.write_text(json.dumps({"startedAfter": "2026-12-03T09:28:00Z"}))
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        "\n".join(
            json.dumps(row)
            for row in [
                {
                    "timestamp": "2026-12-03T09:29:57.531Z",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "content": "private tool content"}],
                    },
                },
                {"timestamp": "2026-12-03T09:29:57.542Z", "type": "attachment"},
            ]
        )
    )
    logs = tmp_path / "desktop-logs"
    logs.mkdir()

    (logs / "log-AppData-Local-Claude-3p-logs-main.log").write_text(
        f"{local_time('2026-12-03 09:29:52')} [info] Received permission response\n"
        f"{local_time('2026-12-03 09:30:12')} [info] [process-memory] private prompt Bearer secret\n"
        f"{local_time('2026-12-03 09:33:02')} [info] [process-memory] hidden thinking\n"
        f"{local_time('2026-12-03 09:33:30')} [error] HTTP 500 after deadline\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parents[1] / "scripts/cowork-inference/session-evidence.py"),
            "--task",
            str(task),
            "--sessions-root",
            str(tmp_path),
            "--progress",
            "--transcript",
            str(transcript),
            "--logs-dir",
            str(logs),
            "--ended-at",
            "2026-12-03T09:33:19Z",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    progress = json.loads(result.stdout)
    assert progress["lastToolResultAt"] == "2026-12-03T09:29:57.531000Z"
    assert progress["assistantOutputAfterToolAt"] is None
    assert progress["lastInferenceRequestAt"] is None
    assert not progress["inferenceRequestObservedAfterTool"]
    assert progress["inferenceOrTransportErrorsAfterTool"] == []
    assert len(progress["desktopLogTail"]) == 2
    assert "absence does not prove" in progress["limitations"]
    assert not any(
        secret in result.stdout for secret in ("private", "Bearer", "thinking", "secret")
    )


def test_timeout_progress_reports_later_assistant_inference_and_transport_errors(tmp_path):
    summarize = session_evidence["summarize_progress"]
    records = [
        {
            "timestamp": "2026-12-03T09:29:57Z",
            "message": {"role": "user", "content": [{"type": "tool_result"}]},
        },
        {
            "timestamp": "2026-12-03T09:30:10Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "thinking", "thinking": "do not reveal"}],
            },
        },
    ]

    log = tmp_path / "log-AppData-Local-Claude-3p-logs-main.log"
    log.write_text(
        f"{local_time('2026-12-03 09:29:58')} [info] inference request sent token=secret\n"
        f"{local_time('2026-12-03 09:30:01')} [error] inference response HTTP 503 with private body\n"
        f"{local_time('2026-12-03 09:30:02')} [error] transport connection failed private detail\n"
    )
    result = summarize(
        records, tmp_path, "2026-12-03T09:28:00Z", "2026-12-03T09:33:19Z", tail_lines=2
    )
    assert result["assistantOutputAfterToolAt"] == "2026-12-03T09:30:10Z"
    assert result["lastInferenceRequestAt"] == "2026-12-03T09:29:58Z"
    assert result["lastInferenceResponseAt"] == "2026-12-03T09:30:01Z"
    assert result["inferenceRequestObservedAfterTool"]
    assert result["inferenceOrTransportErrorsAfterTool"] == [
        {
            "timestamp": "2026-12-03T09:30:01Z",
            "httpStatus": "503",
            "inference": False,
            "transport": True,
        },
        {
            "timestamp": "2026-12-03T09:30:02Z",
            "httpStatus": None,
            "inference": False,
            "transport": True,
        },
    ]
    assert len(result["desktopLogTail"]) == 2
    assert (
        "secret" not in str(result)
        and "private" not in str(result)
        and "do not reveal" not in str(result)
    )


@pytest.mark.parametrize(
    ("line", "request_at", "response_at", "observed"),
    [
        ("inference request sent", "2026-12-03T09:29:57Z", None, None),
        ("/v1/messages request failed, no response", None, None, False),
        ("inference request received response", None, "2026-12-03T09:29:57Z", False),
    ],
)
def test_timeout_progress_distinguishes_ambiguous_timing_and_failed_requests(
    tmp_path, line, request_at, response_at, observed
):
    records = [
        {
            "timestamp": "2026-12-03T09:29:57.531Z",
            "message": {"role": "user", "content": [{"type": "tool_result"}]},
        }
    ]
    log = tmp_path / "log-AppData-Local-Claude-3p-logs-main.log"
    log.write_text(f"{local_time('2026-12-03 09:29:57')} [info] {line}\n")
    result = session_evidence["summarize_progress"](
        records, tmp_path, "2026-12-03T09:28:00Z", "2026-12-03T09:33:19Z"
    )
    assert result["lastInferenceRequestAt"] == request_at
    assert result["lastInferenceResponseAt"] == response_at
    assert result["inferenceRequestObservedAfterTool"] is observed
    if "failed" in line:
        assert result["inferenceOrTransportErrorsAfterTool"][0]["inference"]


def test_session_inspector_failure_has_nonzero_exit_and_stderr(tmp_path):
    import subprocess
    import sys

    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parents[1] / "scripts/cowork-inference/session-evidence.py"),
            "--task",
            str(tmp_path / "missing.json"),
            "--sessions-root",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert "FileNotFoundError" in result.stderr


def test_session_selection_skips_a_transcript_older_than_the_mtime_slack(routed_evidence, tmp_path):
    _, _, _, task = routed_evidence
    started = datetime.now(UTC)
    task.update(
        capability="routing",
        prompt="Task 22222222. Delegate",
        startedAfter=started.isoformat(),
        routerLogDirectory=str(tmp_path / "logs"),
    )
    path = tmp_path / "projects/session/current.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"message": {"role": "user", "content": task["prompt"]}}))
    for age, selected in ((MTIME_SLACK_S - 1, True), (MTIME_SLACK_S + 1, False)):
        os.utime(path, (started.timestamp() - age,) * 2)
        assert inspect_sessions(tmp_path, task).get("transcript") == (
            str(path) if selected else None
        )
