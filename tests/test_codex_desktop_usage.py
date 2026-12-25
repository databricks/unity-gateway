"""Desktop rollout accounting and prompt dispatch."""

import io
import json
import os
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from ucode import config_io, databricks, managed_config, managed_files
from ucode.agents.desktop import codex_hook_approval, codex_routing, codex_usage
from ucode.smart_routing import codex_admin, codex_savings, pricing, prompt_route, savings
from ucode.smart_routing.session_env import SESSION_ENV_VAR

MAIN = "example.catalog.main"
CHILD = "example.catalog.child"
COUNTS = {
    "input_tokens": 1_000_000,
    "cached_input_tokens": 100_000,
    "cache_write_input_tokens": 100_000,
    "output_tokens": 100_000,
    "reasoning_output_tokens": 10_000,
}


def _row(kind, payload):
    return {"type": kind, "timestamp": "2026-12-23T21:00:00Z", "payload": payload}


def _write(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def _usage(thread, turn, response, *, root_turn="task"):
    return _row(
        "token_usage_record",
        {
            "thread_id": thread,
            "session_id": "root",
            "turn_id": turn,
            "root_turn_id": root_turn,
            "response_id": response,
            "usage": COUNTS,
        },
    )


def _rollouts(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    root = sessions / "root.jsonl"
    child = sessions / "child.jsonl"
    root_usage = _usage("root", "task", "r1")
    child_usage = _usage("child", "child-task", "r2")
    _write(
        root,
        [
            _row("session_meta", {"id": "root", "session_id": "root"}),
            _row("turn_context", {"turn_id": "task", "model": MAIN}),
            root_usage,
            _row(
                "response_item",
                {
                    "type": "function_call",
                    "name": "spawn_agent",
                    "call_id": "call",
                    "arguments": "{}",
                },
            ),
            _row(
                "event_msg",
                {
                    "type": "item_completed",
                    "turn_id": "task",
                    "item": {
                        "type": "CollabAgentToolCall",
                        "tool": "spawn_agent",
                        "id": "call",
                        "receiver_thread_ids": ["child"],
                        "model": CHILD,
                    },
                },
            ),
            _row("turn_context", {"turn_id": "usage", "model": MAIN}),
            _usage("root", "usage", "r3", root_turn="usage"),
        ],
    )
    # No task_complete: the child is still active, but its recorded response must count.
    _write(
        child,
        [
            _row("session_meta", {"id": "child", "session_id": "root"}),
            _row("turn_context", {"turn_id": "child-task", "model": CHILD}),
            root_usage,
            child_usage,
            child_usage,
        ],
    )
    decisions = tmp_path / "decisions.jsonl"
    _write(decisions, [{"session_id": "root", "tool_use_id": "call", "requested_model": CHILD}])
    return root, sessions, decisions


def _snapshot(tmp_path):
    root, sessions, decisions = _rollouts(tmp_path)
    return codex_usage.snapshot(root, sessions, decisions, "usage", [MAIN, CHILD])


def _rates(source, multiplier):
    return {
        "model_service": source,
        "costs": [
            {
                "unit": "USD",
                "token_costs": [
                    {"token_type": kind, "cost": str(value * multiplier)}
                    for kind, value in (
                        ("TOKEN_TYPE_INPUT", 10),
                        ("TOKEN_TYPE_OUTPUT", 20),
                        ("TOKEN_TYPE_CACHE_READ", 1),
                        ("TOKEN_TYPE_CACHE_CREATION", 2),
                    )
                ],
            }
        ],
    }


def test_rollouts_price_each_source_and_include_active_child(tmp_path):
    document = _snapshot(tmp_path)
    assert len(document["entries"]) == 2
    child = next(entry for entry in document["entries"] if entry["agent"] == "child")
    assert (child["served"], child["baseline"], child["routed"]) == (CHILD, MAIN, True)
    cache = tmp_path / "prices.json"
    prices = pricing.prices_from_endpoint_rates([_rates(MAIN, 1), _rates(CHILD, 0.1)])
    pricing.write_price_cache(cache, prices)
    report = codex_savings.render_usage_report(savings.usage_summary(document, price_cache=cache))
    assert "Actual estimated cost:   $11.3300" in report
    assert "Baseline estimated cost: $20.6000" in report
    assert "Est. saved: $9.27 (45%)" in report
    assert MAIN in report and CHILD in report


def test_native_v2_activity_without_model_uses_child_turn_model(tmp_path):
    root, sessions, decisions = _rollouts(tmp_path)
    rows = [json.loads(line) for line in root.read_text().splitlines()]
    spawn = next(row for row in rows if row.get("payload", {}).get("type") == "item_completed")
    spawn["payload"]["item"] = {
        "type": "SubAgentActivity",
        "kind": "started",
        "id": "call",
        "agent_thread_id": "child",
    }
    _write(root, rows)
    document = codex_usage.snapshot(root, sessions, decisions, "usage", [MAIN, CHILD])
    child = next(entry for entry in document["entries"] if entry["agent"] == "child")
    assert (child["served"], child["baseline"], child["routed"]) == (CHILD, MAIN, True)


def test_missing_child_usage_or_routing_receipt_never_disappears(tmp_path):
    root, sessions, decisions = _rollouts(tmp_path)
    child = sessions / "child.jsonl"
    child_rows = [json.loads(line) for line in child.read_text().splitlines()]
    _write(child, child_rows[:2])
    with pytest.raises(ValueError, match="Child usage"):
        codex_usage.snapshot(root, sessions, decisions, "usage", [MAIN, CHILD])
    _write(child, child_rows)
    decisions.unlink()
    with pytest.raises(ValueError, match="Cannot identify child routing"):
        codex_usage.snapshot(root, sessions, decisions, "usage", [MAIN, CHILD])


def test_explicit_child_without_router_decision_uses_its_own_baseline(tmp_path):
    root, sessions, decisions = _rollouts(tmp_path)
    rows = [json.loads(line) for line in root.read_text().splitlines()]
    call = next(row for row in rows if row.get("payload", {}).get("type") == "function_call")
    call["payload"]["arguments"] = json.dumps({"model": CHILD})
    _write(root, rows)
    decisions.unlink()
    document = codex_usage.snapshot(root, sessions, decisions, "usage", [MAIN, CHILD])
    child = next(entry for entry in document["entries"] if entry["agent"] == "child")
    assert (child["served"], child["baseline"], child["routed"]) == (CHILD, CHILD, False)


def test_prompt_hook_ignores_other_prompts_and_dispatches_explicit_usage(capsys):
    output = {
        "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "report"}
    }
    with (
        patch.dict(os.environ, {SESSION_ENV_VAR: "", codex_admin.LAUNCH_ENV: ""}),
        patch.object(codex_routing, "_usage", return_value=output) as usage,
        patch.object(codex_routing.tls, "apply") as tls,
    ):
        codex_routing.main(payload={"hook_event_name": "UserPromptSubmit", "prompt": "hello"})
        assert not usage.called and not tls.called and not capsys.readouterr().out
        codex_routing.main(
            payload={"hook_event_name": "UserPromptSubmit", "prompt": "$smart-router usage"}
        )
        assert usage.call_count == 1 and tls.call_count == 1
        assert json.loads(capsys.readouterr().out) == output


def test_missing_usage_turn_cannot_count_the_current_command():
    with patch.object(codex_routing, "_desktop_session", return_value=True):
        output = codex_routing._usage({"turn_id": ""}, None, None, time.monotonic() + 10)
    assert codex_savings.USAGE_UNAVAILABLE in output["hookSpecificOutput"]["additionalContext"]


def test_managed_prompt_hook_only_dispatches_explicit_usage(tmp_path):
    home = tmp_path / ".codex"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    transcript = sessions / "root.jsonl"
    _write(
        transcript,
        [
            _row(
                "session_meta",
                {"id": "root", "originator": "Codex Desktop", "model_provider": "Databricks"},
            )
        ],
    )
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "root",
        "transcript_path": str(transcript),
    }
    with (
        patch.dict(
            os.environ, {"CODEX_HOME": str(home), SESSION_ENV_VAR: "", codex_admin.LAUNCH_ENV: ""}
        ),
        patch.object(sys, "argv", ["hook", "orchestrate-prompt", "/protected/databricks"]),
        patch.object(codex_admin, "_protected_cli") as protect,
        patch.object(codex_routing, "main") as dispatch,
    ):
        for prompt in ("ordinary prompt", "$smart-router usage"):
            data = json.dumps({**payload, "prompt": prompt}).encode()
            with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(data))):
                codex_admin.main()
        protect.assert_called_once_with(Path("/protected/databricks"))
        dispatch.assert_called_once_with(
            managed_cli=Path("/protected/databricks"),
            payload={**payload, "prompt": "$smart-router usage"},
        )


def test_prompt_hook_trust_rekeys_later_user_hooks(tmp_path):
    from tests.test_codex_desktop_routing import _positional_codex_client

    home = tmp_path / ".codex"
    home.mkdir()
    path = home / "hooks.json"
    before = {"hooks": [{"type": "command", "command": "echo before"}]}
    after = {"hooks": [{"type": "command", "command": "echo after"}]}
    owned = codex_routing._user_group(None, prompt=True)
    config_io.atomic_write_json(path, {"hooks": {"UserPromptSubmit": [before, owned, after]}})
    request, listed, read_config = _positional_codex_client(home)
    originals = {hook["command"]: hook for hook in listed()}
    config_io.write_toml_file(
        home / "config.toml",
        {
            "hooks": {
                "state": {
                    hook["key"]: {"trusted_hash": hook["currentHash"]}
                    for hook in originals.values()
                }
            }
        },
    )

    @contextmanager
    def client(_):
        yield request

    with (
        patch.object(codex_routing, "_home", return_value=home),
        patch.object(codex_hook_approval, "_native_client", side_effect=client),
    ):
        assert codex_routing._sync_user_hook(None, prompt=True)
    remaining = {hook["command"]: hook for hook in listed()}
    assert set(remaining) == {"echo before", "echo after"}
    assert all(hook["trustStatus"] == "trusted" for hook in remaining.values())
    assert remaining["echo after"]["key"].endswith(":user_prompt_submit:1:0")
    assert set(read_config()[0]["hooks"]["state"]) == {hook["key"] for hook in remaining.values()}


@pytest.mark.parametrize(
    "defect",
    [
        "unavailable",
        "no completed requests",
        "undercounted",
        "may be missing",
        "omitted",
        "missing_model",
        "missing_cost",
        "changed_answer",
    ],
)
def test_live_report_check_rejects_incomplete_or_changed_output(defect):
    from tests.integration.utils.codex_desktop import assert_priced_usage

    report = (
        "Smart Routing usage\nActual estimated cost: $1.0000\n"
        "Baseline estimated cost: $2.0000\nEst. saved: $1.00 (50%)\n"
        f"Requests (newest last)\nUsage by model\n{MAIN}\n{CHILD}"
    )
    assert_priced_usage(report, f"```text\n{report}\n```", {MAIN, CHILD})
    if defect == "missing_model":
        report = report.replace(CHILD, "")
    elif defect == "missing_cost":
        report = report.replace("$1.0000", "unknown")
    elif defect != "changed_answer":
        report += "\n" + defect
    answer = f"```text\n{report}\n```"
    if defect == "changed_answer":
        answer += " extra"
    with pytest.raises(AssertionError):
        assert_priced_usage(report, answer, {MAIN, CHILD})


def test_usage_hook_fetches_each_observed_source_rates(tmp_path):
    document = _snapshot(tmp_path)
    state = {"workspace": "https://workspace.example", "profile": "test"}
    with ExitStack() as stack:

        def replace(obj, name, **kwargs):
            return stack.enter_context(patch.object(obj, name, **kwargs))

        replace(codex_routing, "_desktop_session", return_value=True)
        replace(codex_routing, "_desktop_state", return_value=state)
        configuration = replace(
            codex_routing, "_configuration", return_value=({}, [MAIN, CHILD], False)
        )
        replace(codex_routing, "enabled", return_value=True)
        replace(codex_routing, "load_config_scope", return_value="user")
        replace(managed_files, "set_config_scope")
        replace(managed_config, "load_managed_state", return_value={})
        replace(codex_usage, "snapshot", return_value=document)
        replace(config_io, "APP_DIR", new=tmp_path)
        replace(prompt_route, "router_hook_token_with_deadline", return_value="token")
        fetch = replace(
            databricks,
            "fetch_endpoint_rates",
            return_value=([_rates(MAIN, 1), _rates(CHILD, 0.1)], None),
        )
        result = codex_routing._usage(
            {"transcript_path": "unused", "turn_id": "usage"}, None, None, time.monotonic() + 10
        )
        assert fetch.call_count == 1
        assert fetch.call_args.args[2] == sorted([MAIN, CHILD])
        report = result["hookSpecificOutput"]["additionalContext"]
        assert "Actual estimated cost:   $11.3300" in report
        assert "Baseline estimated cost: $20.6000" in report
        configuration.side_effect = [
            ({}, [MAIN, CHILD], False),
            ({"changed": True}, [MAIN, CHILD], False),
        ]
        result = codex_routing._usage(
            {"transcript_path": "unused", "turn_id": "usage"}, None, None, time.monotonic() + 10
        )
        assert codex_savings.USAGE_UNAVAILABLE in result["hookSpecificOutput"]["additionalContext"]
