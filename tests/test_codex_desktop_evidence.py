"""Reject false positives in the native desktop skill/MCP evidence checks."""

import copy
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.integration.utils import codex_desktop, windows_app
from tests.integration.utils.codex_commands import (
    command_diagnostics,
    command_evidence,
    desktop_settings_preserved,
    latest_log_id,
    record_task_failure,
    settings_diagnostics,
    task_diagnostics,
    wait_for_command,
)
from tests.integration.utils.codex_desktop import (
    MCP_SERVER,
    SKILL_NAME,
    assert_skill_mcp_turn,
    macos_bundled_codex,
    write_search_skill,
)

QUERY = "Databricks Unity Catalog documentation a13b42"
MARKER = "b39c21"
MODEL = "system.ai.gpt-5-6-sol"


@pytest.mark.parametrize(
    "old,new,label,critical",
    [
        (b'model="private-old"', b'model="private-new"', "model", False),
        (b'notify=["private-old"]', b'notify=["private-new"]', "notify", False),
        (
            b'[mcp_servers.private-name]\nurl="private-old"',
            b'[mcp_servers.private-name]\nurl="private-new"',
            "mcp_servers",
            False,
        ),
        (b'private-root="private-old"', b'private-root="private-new"', "other", False),
        (b'service_tier="private-old"', b'service_tier="private-new"', "service_tier", False),
        (b'code_mode="private-old"', b'code_mode="private-new"', "code_mode", False),
        (
            b'[desktop]\nprivate_key="private-old"',
            b'[desktop]\nprivate_key="private-new"',
            "desktop",
            False,
        ),
        (
            b'[skills]\nprivate_key="private-old"',
            b'[skills]\nprivate_key="private-new"',
            "skills",
            False,
        ),
        (b'model_provider="private-old"', b'model_provider="private-new"', "model_provider", True),
        (b"[features]\nhooks=true", b"[features]\nhooks=false", "features", True),
    ],
)
def test_settings_failure_reports_only_fixed_changed_root_labels(old, new, label, critical):
    path = Path("/private-home/.codex/config.toml")

    rows = settings_diagnostics({path: old}, {path: new})

    assert rows[0]["file_role"] == "codex_config"
    assert rows[0]["bytes_equal"] is False
    assert rows[0]["changed_root_labels"] == [label]
    assert rows[0]["critical_roots_equal"] is not critical
    assert rows[0]["changed_critical_roots"] == ([label] if critical else [])
    assert "private-" not in json.dumps(rows)


def test_settings_failure_distinguishes_formatting_and_hook_values():
    config = Path("/private-home/.codex/config.toml")
    hooks = config.with_name("hooks.json")
    before = {config: b'model="same"\n', hooks: b'{"hooks":{"private-event":[]}}'}
    after = {
        config: b'# private-comment\nmodel = "same"\n',
        hooks: b'{"hooks":{"private-event":["private-command"]}}',
    }

    config_row, hooks_row = settings_diagnostics(before, after)

    assert config_row["bytes_equal"] is False and config_row["values_equal"] is True
    assert config_row["changed_root_labels"] == []
    assert config_row["critical_roots_equal"] is True
    assert hooks_row["file_role"] == "codex_hooks"
    assert hooks_row["changed_root_labels"] == ["hooks"]
    assert "private-" not in json.dumps([config_row, hooks_row])


@pytest.mark.parametrize(
    "config_after,hooks_after,expected",
    [
        (
            b'model_provider = "Databricks"\nmodel = "parent"\n\n'
            b'[marketplaces]\ncodex = "local"\n\n[plugins]\ncodex = true\n',
            b'{"hooks":{}}',
            True,
        ),
        (b'model_provider = "foreign"\nmodel = "parent"\n', b'{"hooks":{}}', False),
        (
            b'model_provider = "Databricks"\nmodel = "parent"\nunrelated = true\n',
            b'{"hooks":{}}',
            False,
        ),
        (
            b'model_provider = "Databricks"\nmodel = "parent"\n',
            b'{"hooks":{"PreToolUse":[]}}',
            False,
        ),
    ],
)
def test_desktop_settings_only_allow_native_marketplace_sync(config_after, hooks_after, expected):
    config = Path("/private-home/.codex/config.toml")
    hooks = config.with_name("hooks.json")
    before = {config: b'model_provider = "Databricks"\nmodel = "parent"\n', hooks: b'{"hooks":{}}'}
    after = {config: config_after, hooks: hooks_after}

    assert desktop_settings_preserved(before, after) is expected


@pytest.mark.parametrize("value", [None, b'private-invalid = "', b"x" * 1_048_577])
def test_settings_failure_bounds_missing_invalid_and_oversized_files(value):
    path = Path("/private-home/.codex/config.toml")

    rows = settings_diagnostics(
        {path: b'model="private-old"'}, {} if value is None else {path: value}
    )

    assert rows[0]["parsed"] is False
    assert rows[0]["bytes_equal"] is False
    assert "private-" not in json.dumps(rows)


def task_records(prompt, answer=None, *, turn="task-turn"):
    records = [
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": turn}},
        {"type": "turn_context", "payload": {"turn_id": turn, "model": MODEL}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": prompt}},
    ]
    if answer is not None:
        records.append(
            {
                "type": "event_msg",
                "payload": {"type": "task_complete", "turn_id": turn, "last_agent_message": answer},
            }
        )
    return records


def test_task_failure_reads_fresh_public_parent_and_child_outcomes(tmp_path):
    prompt, answer = "private-prompt asking for ug_123abc=76", "ug_123abc=76"
    root = [{"type": "session_meta", "payload": {"id": "root"}}]
    directory = tmp_path / ".codex/sessions"
    directory.mkdir(parents=True)
    path = directory / "private-root.jsonl"
    path.write_text(json.dumps(root[0]) + "\n")
    root += task_records(prompt, answer)
    root += [
        {"type": "response_item", "payload": {"type": "reasoning", "text": "private-reasoning"}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "channel": "analysis",
                "content": [{"type": "output_text", "text": "private-analysis"}],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "functions.spawn_agent",
                "call_id": "spawn-call",
                "arguments": '{"message":"private-child-instructions"}',
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "spawn-call",
                "output": '{"agent_id":"child","secret":"private-tool-output"}',
            },
        },
    ]
    root[2]["payload"]["developer_instructions"] = "private-developer"
    path.write_text("\n".join(json.dumps(row) for row in root) + "\n")
    child = [
        {
            "type": "session_meta",
            "payload": {
                "id": "child",
                "source": {"subagent": {"thread_spawn": {"parent_thread_id": "root"}}},
            },
        },
        *root[1:],
        *task_records(answer, answer, turn="child-turn"),
    ]
    (directory / "private-child.jsonl").write_text(
        "\n".join(json.dumps(row) for row in child) + "\n"
    )
    captured = {}
    session = SimpleNamespace(home=tmp_path, record=captured.__setitem__)

    record_task_failure(session, "root", prompt, answer, "off")

    evidence = captured["smart-router-task-failure-off.json"]
    assert evidence["phase"] == "off" and evidence["captured_at"]
    assert evidence["matching_turn_count"] == 1
    assert evidence["turns"][0]["completed"] is True
    assert evidence["turns"][0]["final_answer"] == answer
    assert evidence["turns"][0]["expected_answer_in_final"] is True
    assert evidence["turns"][0]["tool_calls"] == [
        {
            "tool": "spawn_agent",
            "call_id": "spawn-call",
            "output_recorded": True,
            "error_present": False,
            "agent_id": "child",
        }
    ]
    assert [turn["turn_id"] for turn in evidence["children"][0]["turns"]] == ["child-turn"]
    assert evidence["children"][0]["turns"][0]["completed"] is True
    assert "private-" not in json.dumps(evidence)


def test_task_failure_keeps_incomplete_final_and_wait_error_distinct_from_completion():
    prompt, answer = "private-request ug_123abc=76", "ug_123abc=76"
    records = [{"type": "session_meta", "payload": {"id": "root"}}, *task_records(prompt)]
    records += [
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "wait",
                "call_id": "wait-call",
                "arguments": "private-arguments",
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "wait-call",
                "output": json.dumps(
                    {
                        "error": "private-error",
                        "timed_out": False,
                        "status": {"child": {"errored": "private-child-error"}},
                    }
                ),
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "channel": "final",
                "content": [{"type": "output_text", "text": "Child did not complete."}],
            },
        },
        {"type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": "task-turn"}},
    ]
    result = task_diagnostics({"private-path": records}, "root", prompt, answer)

    turn = result["turns"][0]
    assert turn["completed"] is False and turn["aborted"] is True
    assert turn["public_final_message"] == "Child did not complete."
    assert "final_answer" not in turn
    assert turn["tool_calls"][0]["child_statuses"] == {"child": "errored"}
    assert turn["tool_calls"][0]["error_present"] is True
    assert turn["tool_calls"][0]["timed_out"] is False
    assert "private-" not in json.dumps(result)


def test_task_failure_excludes_other_roots_and_inherited_parent_completion():
    prompt, answer = "private-request ug_123abc=76", "ug_123abc=76"
    root = [{"type": "session_meta", "payload": {"id": "root"}}, *task_records(prompt, answer)]
    child = [
        {
            "type": "session_meta",
            "payload": {
                "id": "child",
                "source": {"subagent": {"thread_spawn": {"parent_thread_id": "root"}}},
            },
        },
        *root[1:],
        *task_records(answer, turn="child-turn"),
    ]
    other = [
        {"type": "session_meta", "payload": {"id": "other"}},
        *task_records(prompt, "private-unrelated-answer"),
    ]

    result = task_diagnostics(
        {"root": root, "child": child, "other": other}, "root", prompt, answer
    )

    assert len(result["children"]) == 1
    assert result["children"][0]["turns"][0]["completed"] is False
    assert "final_answer" not in result["children"][0]["turns"][0]
    assert "private-" not in json.dumps(result)


def test_task_failure_bounds_answers_calls_children_and_record_window():
    prompt, answer = "request ug_123abc=76", "ug_123abc=76"
    root = [{"type": "session_meta", "payload": {"id": "root"}}]
    root += [{"type": "event_msg", "payload": {"type": "token_count"}}] * 2001
    root += task_records(prompt)
    root += [
        {"type": "response_item", "payload": {"type": "function_call", "name": "private-tool-name"}}
    ] * 33
    root += task_records(prompt, "x" * 5000 + answer)
    sessions = {"root": root}
    for index in range(9):
        sessions[str(index)] = [
            {
                "type": "session_meta",
                "payload": {
                    "id": f"child-{index}",
                    "source": {"subagent": {"thread_spawn": {"parent_thread_id": "root"}}},
                },
            },
            *task_records(answer, answer, turn=f"child-turn-{index}"),
        ]

    result = task_diagnostics(sessions, "root", prompt, answer)

    assert result["records_truncated"] is True
    assert len(result["turns"][0]["final_answer"]) == 4000
    assert result["turns"][0]["final_answer_truncated"] is True
    assert result["turns"][0]["expected_answer_in_final"] is True
    assert len(result["turns"][0]["tool_calls"]) == 32
    assert result["turns"][0]["tool_calls_truncated"] is True
    assert len(result["children"]) == 8 and result["children_truncated"] is True
    assert "private-" not in json.dumps(result)


def test_logs_detail_selects_latest_displayed_history_id():
    report = (
        "2 routed subagents this session (showing last 2)\n"
        "│ ID        WHEN  TASK                              MODEL │\n"
        "│ a13b42c5  2m    user mentioned deadbeef1234        Luna  │\n"
        "│ fd02c0f9  now   calculate 31 + 44                  Luna  │\n"
        "Show one: $smart-router logs --id <ID>"
    )

    assert latest_log_id(report) == "fd02c0f9"


@pytest.mark.parametrize(
    "report",
    [
        "No routed subagents recorded this session yet.",
        "Use audit ID 9bf5cdb1f79549c28698843cd0f818d8",
        "│ ID  TASK                       │\n│ ?   user mentioned fd02c0f9     │",
        "│ abc  invalid short identifier  │",
    ],
)
def test_logs_detail_refuses_ids_outside_the_native_table_id_column(report):
    with pytest.raises(AssertionError, match="Native logs table contained no decision ID"):
        latest_log_id(report)


def test_macos_runtime_discovery_uses_nested_native_bundle_executable(tmp_path):
    bundle = tmp_path / "ChatGPT.app"
    runtime = bundle / "Contents/Resources/native/arm64/codex"
    runtime.parent.mkdir(parents=True)
    runtime.write_bytes(bytes.fromhex("cffaedfe") + b"native fixture header")
    runtime.chmod(0o755)
    (runtime.parent / "codex.js").write_text("JavaScript resource, not a CLI")
    for name in ("codex-exec-server", "codex-code-mode-host"):
        helper = runtime.parent / name
        helper.write_bytes(bytes.fromhex("cffaedfe"))
        helper.chmod(0o755)

    assert macos_bundled_codex(bundle) == runtime


@pytest.mark.parametrize(
    "invalid",
    ["missing", "text", "ambiguous"] + (["outside", "non-executable"] if os.name != "nt" else []),
)
def test_macos_runtime_discovery_refuses_unverified_bundle_runtime(tmp_path, invalid):
    bundle = tmp_path / "ChatGPT.app"
    resources = bundle / "Contents/Resources"
    resources.mkdir(parents=True)
    runtime = resources / "codex"
    if invalid != "missing":
        runtime.write_bytes(bytes.fromhex("cffaedfe"))
        runtime.chmod(0o755)
    if invalid == "text":
        runtime.write_text("#!/bin/sh\nexit 0\n")
    elif invalid == "outside":
        external = tmp_path / "external-codex"
        runtime.rename(external)
        runtime.symlink_to(external)
    elif invalid == "ambiguous":
        other = resources / "other-architecture/codex"
        other.parent.mkdir()
        other.write_bytes(bytes.fromhex("cffaedfe"))
        other.chmod(0o755)
    elif invalid == "non-executable":
        runtime.chmod(0o644)
    with pytest.raises(AssertionError, match="Expected one executable native Codex CLI"):
        macos_bundled_codex(bundle)


def native_command_records(prompt="$smart-router status", action="status", result=None):
    result = {"enabled": True} if result is None else result
    return [
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "command-turn"}},
        {"type": "turn_context", "payload": {"turn_id": "command-turn", "model": MODEL}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": prompt}],
            },
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "turn_id": "command-turn",
                "item": {
                    "type": "DynamicToolCall",
                    "tool": "ug_smart_router",
                    "arguments": {"action": action},
                    "status": "completed",
                    "success": True,
                    "content_items": [{"type": "inputText", "text": json.dumps(result)}],
                },
            },
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "turn_id": "command-turn",
                "last_agent_message": "Smart Router is on.",
            },
        },
    ]


def test_desktop_command_evidence_requires_fresh_completed_native_result():
    records = native_command_records()
    evidence = command_evidence(records, "$smart-router status", set())
    assert evidence["turn_id"] == "command-turn"
    assert evidence["results"] == [{"enabled": True}]
    assert evidence["models"] == [MODEL]
    assert command_evidence(records, "$smart-router status", {"command-turn"}) is None
    assert command_evidence(records[:-1], "$smart-router status", set()) is None
    assert command_evidence(records, "$smart-router off", set()) is None


def test_native_command_failure_retains_focused_turn_evidence(tmp_path):
    records = [
        {"type": "session_meta", "payload": {"id": "root-thread"}},
        *native_command_records(),
    ]
    records.pop(4)
    records.insert(
        3, {"type": "response_item", "payload": {"type": "reasoning", "text": "private-reasoning"}}
    )
    directory = tmp_path / ".codex/sessions"
    directory.mkdir(parents=True)
    (directory / "root.jsonl").write_text("\n".join(json.dumps(row) for row in records) + "\n")
    captured = {}
    session = SimpleNamespace(home=tmp_path, record=captured.__setitem__)

    with pytest.raises(AssertionError, match="without its native tool result"):
        wait_for_command(session, "root-thread", "$smart-router status", set())

    evidence = captured["smart-router-command-failure.json"]
    assert evidence["thread_id"] == "root-thread"
    assert evidence["prompt"] == "$smart-router status"
    assert any(
        row.get("last_agent_message") == "Smart Router is on." for row in evidence["records"]
    )
    assert "private-reasoning" not in json.dumps(evidence)


def test_native_command_diagnostics_exclude_private_context_and_unrelated_tool_output():
    records = [
        {
            "type": "turn_context",
            "payload": {
                "turn_id": "turn",
                "model": MODEL,
                "developer_instructions": "private-developer",
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "channel": "analysis",
                "content": [{"type": "output_text", "text": "private-analysis"}],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "ug_smart_router",
                "call_id": "router-call",
                "arguments": '{"action":"status"}',
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "router-call",
                "output": '{"enabled":true}',
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "unrelated-call",
                "output": "unrelated-private-output",
            },
        },
        {"type": "response_item", "payload": {"type": "function_call", "name": "ug_smart_router"}},
        {
            "type": "response_item",
            "payload": {"type": "function_call_output", "output": "uncorrelated-private-output"},
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "item": {
                    "type": "DynamicToolCall",
                    "tool": "unrelated",
                    "arguments": {"secret": "private-tool-argument"},
                    "contentItems": [{"type": "inputText", "text": "private-tool-result"}],
                },
            },
        },
    ]

    evidence = command_diagnostics(records)
    encoded = json.dumps(evidence)

    assert all(
        value not in encoded
        for value in (
            "private-developer",
            "private-analysis",
            "unrelated-private-output",
            "uncorrelated-private-output",
            "private-tool-argument",
            "private-tool-result",
        )
    )
    assert any(row.get("output") == '{"enabled":true}' for row in evidence)
    assert any(row.get("arguments") == '{"action":"status"}' for row in evidence)
    assert any(row.get("model") == MODEL for row in evidence)


@pytest.mark.parametrize("failure", ["no-tool", "wrong-action", "failed-tool", "extra-failed-tool"])
def test_desktop_command_evidence_rejects_model_claims_and_failed_native_calls(failure):
    records = native_command_records()
    item = records[3]["payload"]["item"]
    if failure == "no-tool":
        records.pop(3)
    elif failure == "wrong-action":
        item["arguments"]["action"] = "on"
    elif failure == "failed-tool":
        item.update(status="failed", success=False)
    else:
        extra = copy.deepcopy(records[3])
        extra["payload"]["item"].update(status="failed", success=False)
        records.insert(4, extra)
    with pytest.raises(AssertionError):
        command_evidence(records, "$smart-router status", set())


def test_desktop_log_detail_evidence_matches_requested_decision_id():
    decision_id = "fd02c0f9"
    prompt = f"$smart-router logs --id {decision_id}"
    report = f"Routing decision {decision_id} · 1s\nSelected Model: {MODEL}"
    records = native_command_records(prompt, "logs", {"report": report})
    records[3]["payload"]["item"]["arguments"]["decision"] = decision_id
    records[-1]["payload"]["last_agent_message"] = f"```text\n{report}\n```"

    evidence = command_evidence(records, prompt, set())

    assert evidence["results"] == [{"report": report}]

    wrong_call = copy.deepcopy(records)
    wrong_call[3]["payload"]["item"]["arguments"]["decision"] = "deadbeef"
    with pytest.raises(AssertionError, match="did not request"):
        command_evidence(wrong_call, prompt, set())

    wrong_report = copy.deepcopy(records)
    wrong_report[3]["payload"]["item"]["content_items"][0]["text"] = json.dumps(
        {"report": "Routing decision deadbeef"}
    )
    with pytest.raises(AssertionError, match="did not match the requested decision"):
        command_evidence(wrong_report, prompt, set())


@pytest.mark.parametrize("answer", ["summary", "drop-row", "exact"])
def test_desktop_log_evidence_requires_literal_native_report(answer):
    report = "Two rows\nID   MODEL\n1234 model-one\n5678 model-two"
    records = native_command_records("$smart-router logs", "logs", {"report": report})
    response = {
        "summary": "Two routing decisions recorded.",
        "drop-row": "```text\n" + report.rsplit("\n", 1)[0] + "\n```",
        "exact": f"```text\n{report}\n```",
    }[answer]
    records[-1]["payload"]["last_agent_message"] = response
    if answer == "exact":
        assert command_evidence(records, "$smart-router logs", set())["results"] == [
            {"report": report}
        ]
    else:
        with pytest.raises(AssertionError):
            command_evidence(records, "$smart-router logs", set())


def test_persistent_windows_uia_protocol_preserves_process_and_errors():
    helper = (
        "import json,sys\n"
        "print(json.dumps({'event':'ready','metrics':{'init_ms':0}}),flush=True)\n"
        "for line in sys.stdin:\n"
        " r=json.loads(line)\n"
        " print(json.dumps({'ok':r['command'] != 'bad', 'output':str(len(r['args'])), "
        "'error':'bad command'}),flush=True)\n"
    )
    client = windows_app.WindowsUIAProcess([sys.executable, "-u", "-c", helper])
    try:
        pid = client.proc.pid
        assert client.request("tree") == "0"
        assert client.request("type", "private input", "enter") == "2"
        assert client.proc.pid == pid
        with pytest.raises(AssertionError, match="bad command"):
            client.request("bad")
    finally:
        client.close()
    assert client.proc.poll() is not None


def test_persistent_uia_reports_closed_input_and_preserves_stderr(monkeypatch):
    helper = "import sys; print('helper evidence', file=sys.stderr, flush=True)"
    client = windows_app.WindowsUIAProcess([sys.executable, "-u", "-c", helper])
    try:
        client.proc.wait(timeout=5)
        client.ready = True
        # Model an exit immediately after a successful liveness check.
        monkeypatch.setattr(client.proc, "poll", lambda: None)
        with pytest.raises(AssertionError, match="helper input closed"):
            client.request("tree")
        assert client.broken
    finally:
        client.close()
    assert "helper evidence" in client.stderr_output


def test_persistent_uia_preserves_helper_stderr_after_exit():
    helper = "import sys; print('startup failed', file=sys.stderr)"
    client = windows_app.WindowsUIAProcess([sys.executable, "-u", "-c", helper])
    try:
        client.proc.wait(timeout=5)
    finally:
        client.close()
    assert "startup failed" in client.stderr_output


def test_persistent_uia_waits_for_helper_ready_before_sending_command():
    class Responses:
        def __init__(self):
            self.messages = iter(
                [
                    '{"event":"ready","metrics":{"init_ms":12}}',
                    '{"ok":true,"output":"1","error":"","metrics":{"wait_ms":3}}',
                ]
            )
            self.timeouts = []

        def get(self, timeout):
            self.timeouts.append(timeout)
            return next(self.messages)

    client = object.__new__(windows_app.WindowsUIAProcess)
    client.proc = SimpleNamespace(poll=lambda: None, stdin=io.StringIO())
    client.responses = Responses()
    client.broken = False
    client.ready = False
    client.started = windows_app.time.monotonic()
    assert client.request("wait", "ControlType.Text", "Ready", "30") == "1"
    assert client.responses.timeouts == [60, 35]
    assert client.last_metrics["init_ms"] == 12
    assert client.last_metrics["wait_ms"] == 3


def test_persistent_uia_timeout_cannot_reuse_a_stale_response():
    class Responses:
        def get(self, timeout):
            raise windows_app.queue.Empty

    client = object.__new__(windows_app.WindowsUIAProcess)
    client.proc = SimpleNamespace(poll=lambda: None, stdin=io.StringIO())
    client.responses = Responses()
    client.stderr = io.StringIO("uia phase=find-descendants\n")
    client.broken = False
    client.ready = True
    client.init_metrics = {}
    with pytest.raises(AssertionError, match="did not respond") as error:
        client.request("tree")
    assert isinstance(error.value, subprocess.TimeoutExpired)
    assert error.value.stderr == "uia phase=find-descendants\n"
    with pytest.raises(AssertionError, match="unavailable"):
        client.request("tree")


def test_persistent_uia_wait_keeps_the_original_timeout():
    class Responses:
        timeout = 0

        def get(self, timeout):
            self.timeout = timeout
            return '{"ok":true,"output":"1","error":""}'

    client = object.__new__(windows_app.WindowsUIAProcess)
    client.proc = SimpleNamespace(poll=lambda: None, stdin=io.StringIO())
    client.responses = Responses()
    client.broken = False
    client.ready = True
    client.init_metrics = {}
    assert client.request("wait", "ControlType.Text", "answer", "240") == "1"
    assert client.responses.timeout >= 240


def test_windows_click_uses_single_native_condition_wait():
    app = object.__new__(windows_app.WindowsApp)
    actions = []
    app.uia = lambda *args: actions.append(args)
    app.click("ControlType.Button", "Continue", timeout=17)
    assert actions == [("click", "ControlType.Button", "Continue", "17")]


def test_windows_failed_native_click_records_accessibility_tree():
    app = object.__new__(windows_app.WindowsApp)
    app.name = "chatgpt"
    evidence = {}
    app.session = SimpleNamespace(record=lambda name, value: evidence.update({name: value}))
    app.read_tree = lambda: [["ControlType.Text", "stuck", ""]]

    def fail(*args):
        raise AssertionError("target unavailable")

    app.uia = fail
    with pytest.raises(AssertionError, match="target unavailable"):
        app.click("ControlType.Button", "Continue")
    assert evidence["chatgpt-tree.json"]["tree"] == [["ControlType.Text", "stuck", ""]]


def test_windows_uia_uses_persistent_client_for_each_action():
    helper = (
        "import json,sys\n"
        "print(json.dumps({'event':'ready','metrics':{'init_ms':0}}),flush=True)\n"
        "for line in sys.stdin:\n"
        " r=json.loads(line)\n"
        " print(json.dumps({'ok':True, 'output':r['command'], 'error':''}),flush=True)\n"
    )
    app = object.__new__(windows_app.WindowsApp)
    app.proc = SimpleNamespace(poll=lambda: None, pid=123)
    app.name = "chatgpt"
    app.timings = []
    app.uia_process = windows_app.WindowsUIAProcess([sys.executable, "-u", "-c", helper])
    try:
        assert app.uia("tree") == "tree"
        assert app.uia("type", "hello", "enter") == "type"
    finally:
        app.uia_process.close()
    assert [row["action"] for row in app.timings] == ["tree", "type"]


def test_windows_uia_records_native_click_poll_count():
    helper = (
        "import json,sys\n"
        "print(json.dumps({'event':'ready','metrics':{'init_ms':0}}),flush=True)\n"
        "for line in sys.stdin:\n"
        " print(json.dumps({'ok':True, 'output':'3', 'error':'', "
        "'metrics':{'init_ms':11, 'wait_ms':22, 'click_ms':3, 'secret':'private'}}),flush=True)\n"
    )
    app = object.__new__(windows_app.WindowsApp)
    app.proc = SimpleNamespace(poll=lambda: None, pid=123)
    app.name = "chatgpt"
    app.timings = []
    app.uia_process = windows_app.WindowsUIAProcess([sys.executable, "-u", "-c", helper])
    try:
        app.click("ControlType.Button", "Continue")
    finally:
        app.uia_process.close()
    assert app.timings[0]["polls"] == 3
    assert app.timings[0]["init_ms"] == 11
    assert app.timings[0]["wait_ms"] == 22
    assert app.timings[0]["click_ms"] == 3
    start = datetime.fromisoformat(app.timings[0]["started_at"])
    end = datetime.fromisoformat(app.timings[0]["ended_at"])
    assert start.utcoffset().total_seconds() == end.utcoffset().total_seconds() == 0
    assert start <= end
    assert "Continue" not in repr(app.timings) and "private" not in repr(app.timings)


def test_restart_experiment_requires_post_setup_start_connected_and_model_list():
    app = object.__new__(windows_app.WindowsApp)
    app.setup_condition = threading.Condition()
    app.setup_events = [
        {"event": "start_process"},
        {"event": "connected"},
        {"event": "model/list"},
        {"event": "setupStart", "error_code": "null"},
        {"event": "start_process"},
        {"event": "connected"},
        {"event": "model/list"},
    ]
    app.timings = []
    app.wait_for_setup_restart(time.monotonic() + 1)
    assert app.timings[-1]["phase"] == "restart-experiment-gate-open"


def test_restart_experiment_accepts_setup_the_app_started_before_any_click():
    # The order a failed CI journey recorded before its first onboarding click.
    order = (
        "start_process stdio-transport-spawn connected readiness model/list setupStart readiness "
        "stop_process start_process stdio-transport-spawn connected readiness model/list model/list"
    )
    app = object.__new__(windows_app.WindowsApp)
    app.setup_condition = threading.Condition()
    app.setup_events = [{"event": kind, "error_code": "null"} for kind in order.split()]
    app.timings = []
    app.wait_for_setup_restart(time.monotonic())
    assert app.timings[-1]["phase"] == "restart-experiment-gate-open"


def test_restart_experiment_rejects_stale_or_out_of_order_responses():
    app = object.__new__(windows_app.WindowsApp)
    app.setup_condition = threading.Condition()
    app.setup_events = [
        {"event": "setupStart", "error_code": "null"},
        {"event": "connected"},
        {"event": "model/list"},
        {"event": "start_process"},
        {"event": "connected"},
        {"event": "stop_process"},
        {"event": "model/list"},
    ]
    app.timings = []
    with pytest.raises(AssertionError, match="post-setup restart"):
        app.wait_for_setup_restart(time.monotonic())


def test_runtime_install_wait_accepts_already_recorded_outcome():
    app = object.__new__(windows_app.WindowsApp)
    app.setup_condition = threading.Condition()
    app.setup_events = [{"event": "primary-runtime-install-outcome", "outcome": "installed"}]
    app.timings = []
    app.wait_for_runtime_install(time.monotonic() + 1)
    assert app.timings[-1]["phase"] == "runtime-install-complete"


def test_runtime_install_wait_wakes_for_later_log_event(tmp_path):
    waiting = threading.Event()

    class Condition(threading.Condition):
        def wait(self, timeout=None):
            waiting.set()
            return super().wait(timeout)

    app = object.__new__(windows_app.WindowsApp)
    app.setup_condition = Condition()
    app.setup_events = []
    app.timings = []
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(app.wait_for_runtime_install, time.monotonic() + 2)
        assert waiting.wait(timeout=1)
        windows_app._capture_app_log(
            io.StringIO("primary_runtime_install_call_outcome outcome=installed\n"),
            tmp_path / "app.log",
            app.setup_events,
            app.setup_condition,
        )
        result.result(timeout=1)
    assert app.timings[-1]["phase"] == "runtime-install-complete"


def test_runtime_install_wait_rejects_non_installed_outcome():
    app = object.__new__(windows_app.WindowsApp)
    app.setup_condition = threading.Condition()
    app.setup_events = [
        {"event": "primary-runtime-install-outcome", "outcome": "failed"},
        {"event": "primary-runtime-install-outcome", "outcome": "installed"},
    ]
    app.timings = []
    with pytest.raises(AssertionError, match="outcome: failed"):
        app.wait_for_runtime_install(time.monotonic() + 1)
    assert app.timings == []


def test_runtime_install_wait_rejects_missing_outcome_at_deadline():
    app = object.__new__(windows_app.WindowsApp)
    app.setup_condition = threading.Condition()
    app.setup_events = [{"event": "setupComplete"}]
    app.timings = []
    with pytest.raises(AssertionError, match="never finished its first-launch runtime install"):
        app.wait_for_runtime_install(time.monotonic())
    assert app.timings == []


def test_restart_experiment_reports_identity_errors_relative_to_first_interaction():
    timings = [
        {"phase": "restart-experiment-gate-open", "started_at": "2026-11-25T00:00:01+00:00"},
        {"phase": "first-interaction-start", "started_at": "2026-11-25T00:00:02+00:00"},
    ]
    events = [
        {"event": "identity-not-ready", "observed_at": "2026-11-25T00:00:00+00:00"},
        {"event": "identity-not-ready", "observed_at": "2026-11-25T00:00:02.250+00:00"},
    ]
    result = windows_app._restart_experiment_summary(timings, events)
    assert result["identity_not_ready_after_gate"] == [
        {"observed_at": "2026-11-25T00:00:02.250+00:00", "relative_to_first_interaction_ms": 250}
    ]
    assert result["gate_opened"] is True


def test_windows_setup_banner_wait_has_a_utc_boundary():
    app = object.__new__(windows_app.WindowsApp)
    app.timings = []
    app.mark_setup_phase("banner-wait-start")
    entry = app.timings[0]
    assert entry["action"] == "setup-phase" and entry["phase"] == "banner-wait-start"
    assert datetime.fromisoformat(entry["started_at"]).utcoffset().total_seconds() == 0


def test_windows_picker_trace_is_forwarded_to_the_helper():
    helper = (
        "import json,sys\n"
        "print(json.dumps({'event':'ready','metrics':{}}),flush=True)\n"
        "for line in sys.stdin:\n"
        " request=json.loads(line)\n"
        " print(json.dumps({'ok':True,'output':'1','error':'','metrics':{},"
        "'diagnostics':{'picker':request['args'][-1]}}),flush=True)\n"
    )
    app = object.__new__(windows_app.WindowsApp)
    app.proc = SimpleNamespace(poll=lambda: None, pid=123)
    app.name = "chatgpt"
    app.timings = []
    app.uia_process = windows_app.WindowsUIAProcess([sys.executable, "-u", "-c", helper])
    try:
        app.click("ControlType.Button", "picker", trace_picker=True)
    finally:
        app.uia_process.close()
    assert app.timings[0]["diagnostics"] == {"picker": "picker"}


def test_windows_uia_samples_legacy_tree_only_once(monkeypatch):
    monkeypatch.setenv("UG_UIA_BASELINE_SAMPLE", "1")
    monkeypatch.setattr(windows_app.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    calls = []
    monkeypatch.setattr(
        windows_app.subprocess,
        "run",
        lambda *args, **kwargs: calls.append(args) or SimpleNamespace(returncode=0),
    )
    app = object.__new__(windows_app.WindowsApp)
    app.proc = SimpleNamespace(pid=123)
    app.powershell = "powershell"
    app.uia = lambda command: "ControlType.Text\tReady\t"
    app.baseline_sampled = False
    app.timings = []
    assert app.read_tree() == [["ControlType.Text", "Ready", ""]]
    assert app.read_tree() == [["ControlType.Text", "Ready", ""]]
    assert len(calls) == 1
    assert app.timings[0]["action"] == "legacy_tree_sample"
    assert app.timings[0]["returncode"] == 0


def test_windows_sandbox_diagnostic_records_only_selection_and_availability(tmp_path):
    directory = tmp_path / ".codex" / ".sandbox"
    directory.mkdir(parents=True)
    log = directory / "sandbox.2026-11-25.log"
    selected = "[2026-11-25 12:34:56.789 codex.exe] Windows sandbox selection: unelevated"
    available = "[2026-11-25 12:34:56.790 codex.exe] MXC availability: false"
    log.write_text(
        "\n".join(
            [
                selected,
                "[2026-11-25 12:34:56.789 codex.exe] token=secret",
                selected + " token=secret",
                available,
            ]
        ),
        encoding="utf-8",
    )
    evidence = {}
    session = SimpleNamespace(
        home=tmp_path, record=lambda name, value: evidence.update({name: value})
    )
    windows_app.record_windows_sandbox_selection(session)
    assert evidence["windows-sandbox-selection.json"] == {"lines": [selected, available]}
    assert "secret" not in repr(evidence)


def test_windows_provisioning_snapshot_excludes_credentials(tmp_path, monkeypatch):
    home = tmp_path / "home"
    codex = home / ".codex"
    (codex / ".sandbox").mkdir(parents=True)
    (codex / ".sandbox-secrets").mkdir()
    (codex / "config.toml").write_text(
        '[windows]\nsandbox = "unelevated"\n[features]\nexperimental_windows_sandbox = true\n'
        'elevated_windows_sandbox = false\n[other]\ntoken = "private-token"\n'
    )
    (codex / ".sandbox/setup_marker.json").write_text(
        json.dumps({"version": 5, "offline_username": "private-name"})
    )
    (codex / ".sandbox-secrets/sandbox_users.json").write_text(
        json.dumps({"version": 5, "offline": {"password": "private-password"}})
    )
    monkeypatch.setattr(
        windows_app,
        "_windows_machine_provisioning",
        lambda home: {"offline": {"exists": True, "disabled": False}},
        raising=False,
    )
    snapshot = windows_app.windows_sandbox_provisioning_snapshot(home)
    assert snapshot["config"]["mode"] == "unelevated"
    assert snapshot["config"]["features"] == {
        "experimental_windows_sandbox": True,
        "elevated_windows_sandbox": False,
    }
    assert snapshot["marker"]["version"] == snapshot["users_file"]["version"] == 5
    assert snapshot["machine"]["offline"]["exists"] is True
    assert datetime.fromisoformat(snapshot["observed_at"]).utcoffset().total_seconds() == 0
    assert "private" not in repr(snapshot)


def test_windows_registered_receipt_reports_only_provisioning_booleans(tmp_path):
    receipt = {
        "user_sid": "private-sid",
        "codex_home": str(tmp_path / ".codex"),
        "runtime": {
            "ready_package": "private-package",
            "retiring": None,
            "accounts": [
                {
                    "account": "offline",
                    "alias_path": "private-path",
                    "cleanup_logon_pending": False,
                },
                {"account": "online", "alias_path": "private-path", "cleanup_logon_pending": True},
            ],
        },
    }
    result = windows_app._sandbox_receipt_state(json.dumps(receipt), tmp_path)
    assert result == {
        "exists": True,
        "home_matches": True,
        "ready_package_present": True,
        "retiring": False,
        "accounts": {
            "offline": {"alias_present": True, "cleanup_pending": False},
            "online": {"alias_present": True, "cleanup_pending": True},
        },
    }
    assert "private" not in repr(result)


def test_windows_machine_provisioning_reports_platform_state(tmp_path):
    state = windows_app._windows_machine_provisioning(tmp_path)
    if sys.platform == "win32":
        assert "accounts" in state and "registration" in state
    else:
        assert state == {"status": "unsupported"}


def test_windows_sandbox_account_state_reports_missing_account():
    api = SimpleNamespace(NetUserGetInfo=lambda server, account, level, buffer: 2221)
    assert windows_app._windows_sandbox_account(api, "CodexSandboxOffline") == {"exists": False}


def test_windows_sandbox_account_reports_disabled_without_password():
    import ctypes
    from ctypes import wintypes

    class UserInfo(ctypes.Structure):
        _fields_ = [
            ("name", wintypes.LPWSTR),
            ("password", wintypes.LPWSTR),
            ("password_age", wintypes.DWORD),
            ("privilege", wintypes.DWORD),
            ("home_dir", wintypes.LPWSTR),
            ("comment", wintypes.LPWSTR),
            ("flags", wintypes.DWORD),
            ("script_path", wintypes.LPWSTR),
        ]

    info = UserInfo()
    info.password = "private-password"
    info.flags = 0x0002
    freed = []

    def get_info(server, account, level, output):
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.addressof(info)
        return 0

    api = SimpleNamespace(
        NetUserGetInfo=get_info, NetApiBufferFree=lambda ptr: freed.append(ptr.value)
    )
    result = windows_app._windows_sandbox_account(api, "CodexSandboxOffline")
    assert result == {"exists": True, "disabled": True}
    assert freed == [ctypes.addressof(info)]
    assert "private" not in repr(result)


def test_windows_sandbox_account_empty_success_is_not_reported_as_ready():
    api = SimpleNamespace(NetUserGetInfo=lambda server, account, level, buffer: 0)
    assert windows_app._windows_sandbox_account(api, "CodexSandboxOffline") == {
        "exists": None,
        "error": "empty-response",
    }


def test_windows_sandbox_account_query_error_is_not_reported_as_absent():
    api = SimpleNamespace(NetUserGetInfo=lambda server, account, level, buffer: 5)
    assert windows_app._windows_sandbox_account(api, "CodexSandboxOffline") == {
        "exists": None,
        "error_code": 5,
    }


def test_windows_proxy_diagnostics_allowlist_traceback_without_credentials(tmp_path):
    log = tmp_path / ".ucode/mcp-proxy/private-key/backend.log"
    log.parent.mkdir(parents=True)
    log.write_text(
        "Traceback (most recent call last):\n"
        '  File "C:/Users/private/site-packages/httpx2/_transports/default.py", line 115, in map_httpcore_exceptions\n'
        '  File "C:/Users/private/site-packages/ucode/mcp_proxy.py", line 27, in run\n'
        "httpx2.ConnectTimeout: private-token\n"
        "ug mcp-proxy: upstream returned HTTP 429 private-token\n"
        "ug mcp-proxy: backend exited with code 2 private-token\n"
        "Authorization: Bearer private-token\n",
        encoding="utf-8",
    )
    evidence = {}
    session = SimpleNamespace(
        home=tmp_path, record=lambda name, value: evidence.update({name: value})
    )
    windows_app.record_windows_proxy_diagnostics(session)
    assert evidence["windows-mcp-proxy-diagnostics.json"] == {
        "log_count": 1,
        "events": [
            {"kind": "traceback"},
            {"kind": "frame", "package": "httpx2", "file": "default.py", "line": 115},
            {"kind": "frame", "package": "ucode", "file": "mcp_proxy.py", "line": 27},
            {"kind": "exception", "type": "httpx2.ConnectTimeout"},
            {"kind": "http_status", "status": 429},
            {"kind": "exit_code", "code": 2},
        ],
    }
    assert "private" not in repr(evidence)


def test_windows_app_records_provisioning_before_launch(tmp_path, monkeypatch):
    evidence = {}
    app = object.__new__(windows_app.WindowsApp)
    app.session = SimpleNamespace(
        home=tmp_path,
        artifacts=tmp_path,
        env={},
        record=lambda name, value: evidence.update({name: value}),
    )
    app.name = "chatgpt"
    app.version = "pinned"
    app.executable = "app"
    monkeypatch.setattr(
        windows_app.subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("no launch")),
    )
    with pytest.raises(OSError, match="no launch"):
        app.__enter__()
    assert evidence["windows-sandbox-prelaunch.json"]["config"]["exists"] is False


def test_windows_app_log_preserves_and_timestamps_every_line(tmp_path):
    log = tmp_path / "app.log"
    windows_app._capture_app_log(io.StringIO("first\nsecond\n"), log, [], threading.Condition())
    lines = log.read_text().splitlines()
    assert len(lines) == 2
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\S+ first", lines[0])
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\S+ second", lines[1])


def test_app_log_records_sandbox_and_app_server_process_timestamps(tmp_path, monkeypatch):
    monkeypatch.setattr(
        windows_app,
        "_windows_process_start",
        lambda pid: "2026-11-25T00:00:00+00:00",
        raising=False,
    )
    lines = (
        "[StdioConnection] stdio_transport_spawned pid=42\n"
        "[AppServerConnection] response_routed method=windowsSandbox/readiness errorCode=null\n"
        "[AppServerConnection] response_routed method=windowsSandbox/setupStart errorCode=null\n"
        "[AppServerConnection] app_server_connection.state_changed cause=start_process hostId=remote\n"
        "[AppServerConnection] app_server_connection.state_changed cause=stop_process hostId=local\n"
        "[AppServerConnection] app_server_connection.state_changed cause=start_process hostId=local\n"
        "[AppServerConnection] app_server_connection.state_changed hostId=local initialized=trueX next=connected\n"
        "[AppServerConnection] app_server_connection.state_changed hostId=local initialized=true next=connectedX\n"
        "[AppServerConnection] app_server_connection.state_changed cause=post_initialize_connection_state hostId=remote initialized=true next=connected\n"
        "[AppServerConnection] app_server_connection.state_changed cause=post_initialize_connection_state hostId=local initialized=true next=connected\n"
        "[AppServerConnection] response_routed method=model/list errorCode=BAD_REQUEST\n"
        "[AppServerConnection] response_routed method=model/listExtra errorCode=null\n"
        "[AppServerConnection] response_routed method=model/list errorCode=nullish\n"
        "[AppServerConnection] response_routed method=model/list errorCode=null\n"
        "Failed to load Windows sandbox readiness: Hosted AppServerManager identity is not ready\n"
    )
    events = []
    windows_app._capture_app_log(
        io.StringIO(lines), tmp_path / "app.log", events, threading.Condition()
    )
    assert [event["event"] for event in events] == [
        "stdio-transport-spawn",
        "readiness",
        "setupStart",
        "stop_process",
        "start_process",
        "connected",
        "model/list",
        "identity-not-ready",
    ]
    assert events[0]["pid"] == 42
    assert events[0]["process_started_at"] == "2026-11-25T00:00:00+00:00"
    assert all(
        datetime.fromisoformat(event["observed_at"]).utcoffset().total_seconds() == 0
        for event in events
    )


def test_app_log_records_only_bounded_runtime_install_outcome(tmp_path):
    lines = (
        "[install-primary-runtime] primary_runtime_bundle_install_outcome outcome=installed\n"
        "[install-primary-runtime] primary_runtime_install_call_outcome outcome=installed-extra!\n"
        "[install-primary-runtime] primary_runtime_install_call_outcome "
        "bundleOperationId=private outcome=installed release=latest\n"
        "[install-primary-runtime] primary_runtime_install_call_outcome outcome=failed\n"
    )
    events = []
    windows_app._capture_app_log(
        io.StringIO(lines), tmp_path / "app.log", events, threading.Condition()
    )
    assert [event["outcome"] for event in events] == ["installed", "failed"]
    for event in events:
        assert event.keys() == {"event", "observed_at", "outcome"}
        assert event["event"] == "primary-runtime-install-outcome"
        assert datetime.fromisoformat(event["observed_at"]).utcoffset().total_seconds() == 0


def test_windows_app_log_redacts_service_principal_secret(monkeypatch):
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "private-client-secret")
    session = SimpleNamespace(redact=lambda text: text)
    result = windows_app._redact_app_log(session, "error private-client-secret")
    assert result == "error <redacted>"


def test_windows_uia_timing_excludes_input_and_records_failed_actions():
    helper = (
        "import json,sys\n"
        "print(json.dumps({'event':'ready','metrics':{'init_ms':0}}),flush=True)\n"
        "for line in sys.stdin:\n"
        " print(json.dumps({'ok':False, 'output':'', 'error':'failed'}),flush=True)\n"
    )
    app = object.__new__(windows_app.WindowsApp)
    app.proc = SimpleNamespace(poll=lambda: None, pid=123)
    app.name = "chatgpt"
    app.timings = []
    app.uia_process = windows_app.WindowsUIAProcess([sys.executable, "-u", "-c", helper])
    try:
        with pytest.raises(AssertionError, match="UI Automation type failed"):
            app.uia("type", "private-prompt", "enter")
    finally:
        app.uia_process.close()
    assert len(app.timings) == 1
    assert app.timings[0]["action"] == "type"
    assert app.timings[0]["seconds"] >= 0
    assert "private-prompt" not in repr(app.timings)


def test_windows_wait_uses_native_condition_and_returns_tree():
    app = object.__new__(windows_app.WindowsApp)
    app.name = "chatgpt"
    actions = []
    app.uia = lambda *args: actions.append(args) or "2"
    app.read_tree = lambda: [["ControlType.Text", "Ready", ""]]
    assert app.wait_for("ControlType.Text", "Ready", timeout=17) == [
        ["ControlType.Text", "Ready", ""]
    ]
    assert actions == [("wait", "ControlType.Text", "Ready", "17")]


def test_windows_wait_requires_the_returned_tree_to_contain_the_target():
    app = object.__new__(windows_app.WindowsApp)
    app.name = "chatgpt"
    app.uia = lambda *args: "1"
    app.read_tree = lambda: []
    app.session = SimpleNamespace(record=lambda *args: None)
    with pytest.raises(AssertionError, match="disappeared"):
        app.wait_for("ControlType.Text", "Ready")


def test_windows_wait_records_poll_count_without_control_text():
    helper = (
        "import json,sys\n"
        "print(json.dumps({'event':'ready','metrics':{'init_ms':0}}),flush=True)\n"
        "for line in sys.stdin:\n"
        " print(json.dumps({'ok':True, 'output':'2', 'error':''}),flush=True)\n"
    )
    app = object.__new__(windows_app.WindowsApp)
    app.proc = SimpleNamespace(poll=lambda: None, pid=123)
    app.timings = []
    app.name = "chatgpt"
    app.read_tree = lambda: [["ControlType.Text", "private-label", ""]]
    app.uia_process = windows_app.WindowsUIAProcess([sys.executable, "-u", "-c", helper])
    try:
        app.wait_for("ControlType.Text", "private-label")
    finally:
        app.uia_process.close()
    assert app.timings[0]["action"] == "wait"
    assert app.timings[0]["polls"] == 2
    assert app.timings[0]["seconds"] >= 0
    assert "private-label" not in repr(app.timings)


@pytest.mark.parametrize("failure", [None, "configure", "identity"])
def test_token_profile_removes_bypasses_and_stops_on_failure(tmp_path, failure):
    calls = []
    session = SimpleNamespace(
        env={
            "HOME": str(tmp_path),
            "DATABRICKS_BEARER": "ci-token",
            "DATABRICKS_BEARER_COMMAND": "credential-broker",
            "DATABRICKS_CONFIG_FILE": "other-profile-file",
        },
        which=lambda name: tmp_path / name,
    )

    def run(*args, **kwargs):
        assert session.env == {"HOME": str(tmp_path)}
        assert kwargs["binary"] == tmp_path / "databricks"
        assert "ci-token" not in args
        calls.append(args)
        if args[0] == "configure":
            assert kwargs["input_text"] == "ci-token\n"
            if failure == "configure":
                raise AssertionError("Profile setup failed")
        elif failure == "identity":
            raise AssertionError("Identity verification failed")

    session.run = run
    if failure:
        with pytest.raises(AssertionError, match="failed"):
            codex_desktop.configure_databricks_token_profile(session, "https://workspace.example")
    else:
        profile = codex_desktop.configure_databricks_token_profile(
            session, "https://workspace.example"
        )
        assert calls == [
            ("configure", "--host", "https://workspace.example", "--profile", profile),
            ("current-user", "me", "--profile", profile),
        ]
    assert len(calls) == (1 if failure == "configure" else 2)


@pytest.mark.parametrize("state", ["ready", "recovers", "fails"])
def test_windows_readiness_recheck_is_visible_and_bounded(state):
    error = [["ControlType.Text", "Couldn’t check Windows setup", ""]]
    tree = [] if state == "ready" else list(error)
    clicks = []

    def click(role, label):
        clicks.append((role, label))
        if state == "recovers":
            tree.clear()

    app = SimpleNamespace(
        read_tree=lambda: tree, click=click, session=SimpleNamespace(record=lambda *args: None)
    )
    if state == "fails":
        with pytest.raises(AssertionError, match="readiness still failed"):
            codex_desktop.finish_windows_readiness_check(app, timeout=0)
    else:
        codex_desktop.finish_windows_readiness_check(app, timeout=0)
    assert clicks == ([] if state == "ready" else [("ControlType.Button", "Try again")])


@pytest.mark.parametrize("state", ["banner", "recovers", "repeats", "stuck", "elevated"])
def test_windows_setup_finishes_one_transient_readiness_error(state, monkeypatch, tmp_path):
    monkeypatch.setattr(codex_desktop.time, "sleep", lambda seconds: None)
    if state == "elevated":
        (tmp_path / ".codex").mkdir()
        (tmp_path / ".codex/config.toml").write_text('[windows]\nsandbox = "elevated"\n')
    banner = "Finish Windows setup to continue"
    error = [["ControlType.Text", "Couldn’t check Windows setup", ""]]
    ready = [["ControlType.Text", banner, ""]]
    # Trees read in order, then the last one forever; Try again clears the error once.
    first, rest = {
        "banner": ([], ready),
        "recovers": ([error, []], ready),
        "repeats": ([error, []], error),
        "stuck": ([], []),
        # The app can finish setup after the recheck without ever showing the banner.
        "elevated": ([error, []], []),
    }[state]
    trees = iter(first)
    clicks = []
    evidence = {}
    app = SimpleNamespace(
        name="chatgpt",
        read_tree=lambda: next(trees, rest),
        click=lambda role, label: clicks.append((role, label)),
        session=SimpleNamespace(
            home=tmp_path, record=lambda name, value: evidence.update({name: value})
        ),
    )
    if state in ("repeats", "stuck"):
        with pytest.raises(AssertionError, match="never showed"):
            codex_desktop.wait_for_windows_setup(app, timeout=0.05)
        assert evidence["chatgpt-tree.json"]["waiting_for"] == ["ControlType.Text", banner]
        assert evidence["chatgpt-tree.json"]["tree"] == rest
    else:
        assert codex_desktop.wait_for_windows_setup(app, timeout=0.05) == (state != "elevated")
    assert clicks == ([("ControlType.Button", "Try again")] if first else [])


@pytest.mark.parametrize("mode", [None, "unelevated", "elevated"])
def test_windows_setup_requires_the_native_elevated_mode(tmp_path, mode):
    config = tmp_path / ".codex/config.toml"
    config.parent.mkdir()
    config.write_text(f'[windows]\nsandbox = "{mode}"\n' if mode else "")
    evidence = {}
    app = SimpleNamespace(
        read_tree=lambda: [],
        session=SimpleNamespace(
            home=tmp_path, record=lambda name, value: evidence.update({name: value})
        ),
    )
    if mode == "elevated":
        codex_desktop.wait_for_windows_sandbox(app, timeout=0)
        assert evidence["windows-sandbox.json"] == {"mode": "elevated"}
    else:
        with pytest.raises(AssertionError, match="never completed elevated Windows sandbox setup"):
            codex_desktop.wait_for_windows_sandbox(app, timeout=0)
        assert "chatgpt-tree.json" in evidence


@pytest.mark.parametrize("initial", [None, "[windows"])
@pytest.mark.parametrize("recovers", [False, True])
def test_windows_setup_waits_for_missing_or_partial_config(
    tmp_path, monkeypatch, initial, recovers
):
    config = tmp_path / ".codex/config.toml"
    config.parent.mkdir()
    if initial is not None:
        config.write_text(initial)
    elapsed = [0]

    def sleep(seconds):
        elapsed[0] += seconds
        if recovers:
            config.write_text('[windows]\nsandbox = "elevated"\n')

    monkeypatch.setattr(codex_desktop.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(codex_desktop.time, "sleep", sleep)
    app = SimpleNamespace(
        read_tree=lambda: [],
        session=SimpleNamespace(home=tmp_path, record=lambda *args: None),
    )
    if recovers:
        codex_desktop.wait_for_windows_sandbox(app, timeout=2)
        assert elapsed[0] == 1
    else:
        with pytest.raises(AssertionError, match="never completed elevated Windows sandbox setup"):
            codex_desktop.wait_for_windows_sandbox(app, timeout=2)
        assert elapsed[0] == 2


@pytest.mark.parametrize(
    ("text_role", "button_role"),
    [("AXStaticText", "AXButton"), ("ControlType.Text", "ControlType.Button")],
)
@pytest.mark.parametrize("invalid", [None, "server", "tool", "query", "echoed_query", "ambiguous"])
def test_gui_approves_only_the_requested_search(monkeypatch, text_role, button_role, invalid):
    approval = codex_desktop.SEARCH_APPROVAL
    if invalid == "server":
        approval = approval.replace(MCP_SERVER, "other-server")
    if invalid == "tool":
        approval = approval.replace('"web_search"', '"other-tool"')
    tree = [
        [text_role, "", approval],
        [text_role, "", "query"],
        [text_role, "", "other query" if invalid in {"query", "echoed_query"} else QUERY],
        [button_role, "Allow once", ""],
    ]
    if invalid == "ambiguous":
        tree.append([button_role, "Allow once", ""])
    if invalid == "echoed_query":
        tree.insert(0, [text_role, "", QUERY])
    clicks = []

    def click(role, label):
        clicks.append((role, label))
        tree[:] = [["Group", "Conversation", ""], [text_role, "", MARKER]]

    app = SimpleNamespace(
        read_tree=lambda: tree,
        click=click,
        session=SimpleNamespace(record=lambda *args: None),
    )
    monkeypatch.setattr(codex_desktop.time, "sleep", lambda seconds: None)
    if invalid:
        with pytest.raises(AssertionError, match="Unexpected tool approval"):
            codex_desktop.wait_for_skill_answer(app, QUERY, MARKER, text_role, button_role, 1)
        assert not clicks
    else:
        codex_desktop.wait_for_skill_answer(app, QUERY, MARKER, text_role, button_role, 1)
        assert clicks == [(button_role, "Allow once")]


def test_gui_skill_answer_ignores_a_chat_title_equal_to_the_token(monkeypatch):
    # A failed Windows journey: the app titled the chat with the token before asking for approval.
    tree = [["ControlType.Text", MARKER, ""], ["ControlType.Group", "Conversation", ""]]
    app = SimpleNamespace(read_tree=lambda: tree, session=SimpleNamespace(record=lambda *a: None))
    monkeypatch.setattr(codex_desktop.time, "sleep", lambda seconds: None)
    args = (app, QUERY, MARKER, "ControlType.Text", "ControlType.Button")
    with pytest.raises(AssertionError, match="never displayed the completed skill answer"):
        codex_desktop.wait_for_skill_answer(*args, 0)
    tree.append(["ControlType.Text", MARKER, ""])
    codex_desktop.wait_for_skill_answer(*args, 0)


@pytest.mark.parametrize(
    ("kind", "role", "text", "submitted"),
    [
        ("response_item", "user", "Use the skill.\n", True),
        ("response_item", "assistant", "Use the skill.", False),
        ("response_item", "user", "Another prompt.", False),
        ("event_msg", "user", "Use the skill.", False),
    ],
)
def test_submission_requires_the_native_user_prompt(monkeypatch, kind, role, text, submitted):
    sessions = {
        "desktop": [
            {
                "type": kind,
                "payload": {
                    "type": "message",
                    "role": role,
                    "content": [{"type": "input_text", "text": text}],
                },
            }
        ]
    }
    monkeypatch.setattr(codex_desktop, "agent_sessions", lambda *args: sessions)
    evidence = {}
    session = SimpleNamespace(record=lambda name, value: evidence.update({name: value}))
    if submitted:
        codex_desktop.wait_for_submitted_prompt(session, "Use the skill.", timeout=0)
    else:
        with pytest.raises(AssertionError, match="never recorded the submitted prompt"):
            codex_desktop.wait_for_submitted_prompt(session, "Use the skill.", timeout=0)
        assert evidence["agent-sessions.json"] == sessions


@pytest.fixture
def records():
    return [
        {
            "type": "session_meta",
            "payload": {"originator": "Codex Desktop", "model_provider": "Databricks"},
        },
        {"type": "turn_context", "payload": {"turn_id": "turn-1", "model": MODEL}},
        {
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "turn_id": "turn-1",
                "item": {
                    "type": "McpToolCall",
                    "id": "call-1",
                    "server": MCP_SERVER,
                    "tool": "web_search",
                    "arguments": {"query": QUERY},
                    "status": "completed",
                    "result": {"content": [{"type": "text", "text": "Databricks documentation"}]},
                },
            },
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "turn_id": "turn-1",
                "last_agent_message": MARKER,
            },
        },
    ]


def test_skill_values_are_only_in_the_reference_file(tmp_path):
    skill = write_search_skill(tmp_path, QUERY, MARKER)

    assert skill == tmp_path / ".codex/skills" / SKILL_NAME
    instructions = (skill / "SKILL.md").read_text()
    assert "references/task.md" in instructions and MCP_SERVER in instructions
    assert QUERY not in instructions and MARKER not in instructions
    assert (skill / "references/task.md").read_text() == (
        f"Query: {QUERY}\nCompletion token: {MARKER}\n"
    )


def test_native_mcp_receipts_allow_extra_successful_calls(records):
    assert_skill_mcp_turn(records, QUERY, MARKER, MODEL)
    extra_call = copy.deepcopy(records[2])
    extra_call["payload"]["item"]["id"] = "call-2"
    records.insert(3, extra_call)
    assert_skill_mcp_turn(records, QUERY, MARKER, MODEL)


@pytest.fixture
def desktop_session(monkeypatch, records):
    child = copy.deepcopy(records)
    child[0]["payload"]["source"] = {"subagent": {"thread_spawn": {"parent_thread_id": "root"}}}
    sessions = {"child.jsonl": child, "root.jsonl": records}
    evidence = {}
    session = SimpleNamespace(
        sessions=sessions,
        evidence=evidence,
        record=lambda name, value: evidence.update({name: value}),
    )
    monkeypatch.setattr(codex_desktop, "agent_sessions", lambda *args: sessions)
    return session


def test_desktop_root_allows_child_rollouts_and_records_all_evidence(desktop_session):
    codex_desktop.assert_desktop_skill_mcp_session(desktop_session, QUERY, MARKER, MODEL)
    assert desktop_session.evidence["agent-sessions.json"] == desktop_session.sessions


@pytest.mark.parametrize("root_count", [0, 2])
def test_missing_or_ambiguous_desktop_roots_fail(desktop_session, root_count):
    if root_count == 0:
        del desktop_session.sessions["root.jsonl"]
    else:
        desktop_session.sessions["another-root.jsonl"] = desktop_session.sessions["root.jsonl"]
    with pytest.raises(AssertionError, match="Expected one desktop root session"):
        codex_desktop.assert_desktop_skill_mcp_session(desktop_session, QUERY, MARKER, MODEL)


@pytest.mark.parametrize(
    ("index", "changes"),
    [
        (0, {"originator": "codex_cli_rs"}),
        (0, {"model_provider": "OpenAI"}),
        (1, {"model": "another-model"}),
        (1, {"turn_id": "another-turn"}),
        (2, {"turn_id": "earlier-turn"}),
        (2, {"type": "item_started"}),
        (3, {"type": "agent_message"}),
        (3, {"last_agent_message": f"I could not finish {MARKER}"}),
    ],
)
def test_wrong_origin_model_turn_or_answer_fails(records, desktop_session, index, changes):
    records[index]["payload"].update(changes)
    with pytest.raises(AssertionError):
        codex_desktop.assert_desktop_skill_mcp_session(desktop_session, QUERY, MARKER, MODEL)


@pytest.mark.parametrize(
    "changes",
    [
        {"type": "WebSearch"},
        {"server": "another-server"},
        {"tool": "another-tool"},
        {"arguments": {"query": "an unrelated query"}},
        {"status": "inProgress"},
        {"status": "failed"},
        {"error": {"message": "permission denied"}},
        {"result": None},
        {"result": {"isError": True, "content": [{"type": "text", "text": "error"}]}},
        {"result": {"content": []}},
        {"result": {"content": [{"type": "text", "text": " "}]}},
    ],
)
def test_every_matching_mcp_receipt_must_succeed(records, changes):
    records[2]["payload"]["item"].update(changes)
    with pytest.raises(AssertionError):
        assert_skill_mcp_turn(records, QUERY, MARKER, MODEL)


def test_success_cannot_hide_another_failed_matching_call(records):
    failed_call = copy.deepcopy(records[2])
    failed_call["payload"]["item"].update(id="failed-call", status="failed")
    records.insert(3, failed_call)
    with pytest.raises(AssertionError):
        assert_skill_mcp_turn(records, QUERY, MARKER, MODEL)


def test_final_answer_alone_cannot_prove_tool_use(records, desktop_session):
    del records[2]
    with pytest.raises(AssertionError, match="No native web_search receipt"):
        codex_desktop.assert_desktop_skill_mcp_session(desktop_session, QUERY, MARKER, MODEL)
