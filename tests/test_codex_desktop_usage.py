"""Desktop rollout accounting and prompt dispatch."""

import json
import os
import time
from contextlib import nullcontext
from decimal import Decimal
from unittest.mock import patch

import pytest

from ucode import config_io, managed_config, managed_files
from ucode.agents.desktop import codex_hook_approval, codex_routing, codex_usage
from ucode.smart_routing import codex_admin, codex_savings, pricing, savings
from ucode.smart_routing import codex_routing as native_routing
from ucode.smart_routing.session_env import SESSION_ENV_VAR

MAIN, CHILD = "example.catalog.main", "example.catalog.child"
COUNTS = {
    "input_tokens": 1000000,
    "cached_input_tokens": 100000,
    "cache_write_input_tokens": 100000,
    "output_tokens": 100000,
    "reasoning_output_tokens": 10000,
}


def _row(kind, payload):
    return {"type": kind, "timestamp": "2026-12-23T21:00:00Z", "payload": payload}


def _usage(thread, turn, response):
    payload = {"thread_id": thread, "turn_id": turn, "response_id": response}
    payload.update(session_id="root", root_turn_id="task", usage=COUNTS)
    return _row("token_usage_record", payload)


def _write(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def _rollouts(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    root = sessions / "root.jsonl"
    child = sessions / "child.jsonl"
    decisions = tmp_path / "decisions"
    root_usage = _usage("root", "task", "r1")
    spawn = {"type": "CollabAgentToolCall", "tool": "spawn_agent", "id": "call"}
    spawn.update(receiver_thread_ids=["child"], model=CHILD)
    root_rows = [
        _row("session_meta", {"id": "root", "session_id": "root"}),
        _row("turn_context", {"turn_id": "task", "model": MAIN}),
        _row("turn_context", {"turn_id": "usage", "model": MAIN}),
        root_usage,
        _usage("root", "usage", "current"),
        _row(
            "response_item",
            {"type": "function_call", "name": "spawn_agent", "call_id": "call", "arguments": "{}"},
        ),
        _row("event_msg", {"type": "item_completed", "item": spawn}),
    ]
    child_usage = _usage("child", "child-task", "r2")
    _write(root, root_rows)
    # The child is still running, and inherited parent history must not be counted twice.
    child_rows = [_row("session_meta", {"id": "child", "session_id": "root"})]
    child_rows.append(_row("turn_context", {"turn_id": "child-task", "model": CHILD}))
    _write(child, child_rows + [root_usage, child_usage, child_usage])
    _write(decisions, [{"session_id": "root", "tool_use_id": "call", "requested_model": CHILD}])
    return root, sessions, decisions, root_rows


@pytest.mark.parametrize("case", ["routed", "v2", "explicit", "missing"])
def test_rollout_usage_and_baseline(tmp_path, case):
    root, sessions, decisions, rows = _rollouts(tmp_path)
    if case == "v2":
        rows[-1]["payload"]["item"] = {
            "type": "SubAgentActivity",
            "kind": "started",
            "id": "call",
            "agent_thread_id": "child",
        }
        _write(root, rows)
    elif case == "explicit":
        rows[-2]["payload"]["arguments"] = json.dumps({"model": CHILD})
        decisions.unlink()
        _write(root, rows)
    elif case == "missing":
        _write(root, rows[:-1])
        state = {"workspace": "https://example.test"}
        diagnostic = {}
        with (
            patch.object(codex_routing, "_desktop_session", return_value=True),
            patch.object(codex_routing, "_desktop_state", return_value=state),
            patch.object(codex_routing, "_configuration", return_value=({}, [MAIN, CHILD], False)),
            patch.object(codex_routing, "_home", return_value=tmp_path),
            patch.object(codex_routing, "enabled", return_value=True),
            patch.object(native_routing, "DECISIONS_PATH", decisions),
            patch.object(managed_config, "load_managed_state", return_value={}),
            patch.object(managed_files, "set_config_scope"),
        ):
            result = codex_routing._usage(
                {"turn_id": "usage", "transcript_path": str(root)},
                None,
                None,
                time.monotonic() + 10,
                diagnostic,
            )
        assert diagnostic == {"stage": "usage_snapshot", "exception_type": "KeyError"}
        assert codex_savings.USAGE_UNAVAILABLE in result["hookSpecificOutput"]["additionalContext"]
        return
    document = codex_usage.snapshot(root, sessions, decisions, "usage", [MAIN, CHILD])
    assert (
        len(document["entries"]) == 2
    )  # The usage turn and inherited/duplicate records are excluded.
    child = next(entry for entry in document["entries"] if entry["agent"] == "child")
    assert child["baseline"] == (CHILD if case == "explicit" else MAIN)
    assert child["routed"] is (case != "explicit")
    if case == "routed":
        cache = tmp_path / "prices.json"
        price = pricing.ModelPrice(
            input=Decimal(10), output=Decimal(20), cache_read=Decimal(1), cache_write_5m=Decimal(2)
        )
        cheaper = pricing.ModelPrice(
            input=Decimal(1),
            output=Decimal(2),
            cache_read=Decimal("0.1"),
            cache_write_5m=Decimal("0.2"),
        )
        pricing.write_price_cache(cache, {MAIN: price, CHILD: cheaper})
        report = codex_savings.render_usage_report(
            savings.usage_summary(document, price_cache=cache)
        )
        assert "Actual estimated cost:   $11.3300" in report
        assert "Baseline estimated cost: $20.6000" in report
        assert MAIN in report and CHILD in report


def test_session_diagnostic_rejects_transcript_outside_codex_home(tmp_path):
    diagnostic = {}
    assert (
        codex_routing._desktop_session({"transcript_path": str(tmp_path)}, diagnostic),
        diagnostic["stage"],
    ) == (False, "usage_session_path")


def test_prompt_hook_passthrough_and_whitespace(capsys):
    output = {
        "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "report"}
    }
    with (
        patch.dict(os.environ, {SESSION_ENV_VAR: "", codex_admin.LAUNCH_ENV: ""}),
        patch.object(codex_routing, "_usage", return_value=output) as usage,
        patch.object(codex_routing.tls, "apply") as tls,
    ):
        for prompt in ("hello", None):
            codex_routing.main(payload={"hook_event_name": "UserPromptSubmit", "prompt": prompt})
        assert not usage.called and not tls.called and not capsys.readouterr().out
        codex_routing.main(
            payload={"hook_event_name": "UserPromptSubmit", "prompt": "  $smart-router usage  \n"}
        )
        assert usage.call_count == 1 and tls.call_count == 1
        assert json.loads(capsys.readouterr().out) == output


def test_prompt_hook_removal_preserves_later_user_trust(tmp_path):
    from tests.test_codex_desktop_routing import _positional_codex_client

    home = tmp_path / ".codex"
    home.mkdir()
    path = home / "hooks.json"
    before = {"hooks": [{"type": "command", "command": "echo before"}]}
    after = {"hooks": [{"type": "command", "command": "echo after"}]}
    groups = [before, codex_routing._user_group(None, prompt=True), after]
    config_io.atomic_write_json(path, {"hooks": {"UserPromptSubmit": groups}})
    request, listed, read_config = _positional_codex_client(home)
    trust = {hook["key"]: {"trusted_hash": hook["currentHash"]} for hook in listed()}
    config_io.write_toml_file(home / "config.toml", {"hooks": {"state": trust}})
    with (
        patch.object(codex_routing, "_home", return_value=home),
        patch.object(codex_hook_approval, "_native_client", return_value=nullcontext(request)),
    ):
        assert codex_routing._sync_user_hook(None, prompt=True)
    remaining = {hook["command"]: hook for hook in listed()}
    assert set(remaining) == {"echo before", "echo after"}
    assert all(hook["trustStatus"] == "trusted" for hook in remaining.values())
    assert remaining["echo after"]["key"].endswith(":user_prompt_submit:1:0")
    assert set(read_config()[0]["hooks"]["state"]) == {hook["key"] for hook in remaining.values()}
