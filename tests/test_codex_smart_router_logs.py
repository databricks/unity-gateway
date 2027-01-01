"""Session-bound log reports, using the real local reader without agent inference."""

import asyncio
import json
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from ucode import cli
from ucode.constants import SMART_ROUTER_USAGE_BASE_URL_ENV_VAR, SMART_ROUTING_ENV_KEYS
from ucode.smart_routing import feedback, routing, session_env, session_log
from ucode.smart_routing.codex_smart_router import TOOL_SPEC, CodexSmartRouter

ROOT = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"


@pytest.fixture
def router(tmp_path, monkeypatch):
    monkeypatch.delenv(SMART_ROUTER_USAGE_BASE_URL_ENV_VAR, raising=False)
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "sessions")
    monkeypatch.setattr(session_log.time, "time", lambda: 1_000_000_000)
    controls = tmp_path / "controls.json"
    controls.write_text("{}")
    result = CodexSmartRouter(controls, Mock(return_value={"routing_disabled": False}))
    request = {"id": "start", "method": "thread/start", "params": {}}
    result.before_tui(request)
    result.observe({"id": "start", "result": {"thread": {"id": ROOT}}})
    return result


def params(action="logs", *, thread_id=ROOT, **arguments):
    return {
        "threadId": thread_id,
        "turnId": "logs-turn",
        "arguments": {"action": action, **arguments},
    }


def call(router, **arguments):
    return asyncio.run(router.call(params(**arguments)))


def report(response):
    assert response["success"], response
    return json.loads(response["contentItems"][0]["text"])["report"]


def record_decision(session=ROOT, *, harness="codex", task="Read `résumé` $5 | 日本語"):
    session_log.append_decision(
        harness,
        {"session_id": session},
        task,
        routing.RoutingDecision(
            "custom.team.model",
            "Keep literal `quotes`, $5 and <tags>.",
            (("custom.team.model", "codex"), ("custom.other.model", "codex")),
            "stable",
            canonical_model="gpt-recorded",
            reasoning_effort="high",
        ),
        "requested",
        routing_ms=1234,
    )
    return session_log.read_decisions(harness, session)[-1]


def test_empty_history_does_not_create_a_log_or_change_controls(router):
    before = router.controls.read_bytes()
    assert report(call(router)) == session_log.render_table([])
    assert not session_log.LOG_DIR.exists()
    assert router.controls.read_bytes() == before
    router.validate.assert_not_called()


@pytest.mark.parametrize("populated", [False, True])
def test_native_report_transport_keeps_literal_unicode_and_original_report(router, populated):
    if populated:
        record_decision()
    expected = session_log.render_table(session_log.read_history("codex", ROOT))

    response = call(router)
    text = response["contentItems"][0]["text"]

    assert response["success"] is True
    assert "│" in text
    assert "\\u2502" not in text
    assert json.loads(text)["report"] == expected
    if populated:
        assert "résumé" in text and "日本語" in text


@pytest.mark.parametrize("state", ["enabled", "off", "missing", "unreadable"])
@pytest.mark.parametrize("detail", [False, True])
def test_native_report_matches_cli_and_preserves_history(router, monkeypatch, state, detail):
    record = record_decision()
    record_decision(OTHER, task="other conversation")
    record_decision(ROOT, harness="claude", task="other harness")
    if state == "off":
        router.controls.write_text(json.dumps(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")))
    elif state == "missing":
        router.controls.unlink()
    elif state == "unreadable":
        router.controls.write_text("not-json")
    forbidden = Mock(side_effect=AssertionError("History must stay local and read-only"))
    monkeypatch.setattr(routing, "select_route", forbidden)
    monkeypatch.setattr(feedback, "queue_routing_off_observation", forbidden)
    before = {
        file.name: file.read_bytes() for file in router.controls.parent.rglob("*") if file.is_file()
    }
    arguments = {"decision": record["decision_id"][:8]} if detail else {}
    native = report(call(router, **arguments))
    fallback = CliRunner().invoke(
        cli.app,
        [
            "smart-router-logs",
            "--harness",
            "codex",
            "--session",
            ROOT,
            "--format",
            "table",
            *(["--decision", arguments["decision"]] if detail else []),
        ],
    )
    assert fallback.exit_code == 0, fallback.output
    assert native + "\n" == fallback.output
    assert "other conversation" not in native and "other harness" not in native
    assert "gpt-recorded" in native
    if detail:
        assert "Keep literal `quotes`, $5 and <tags>." in native
        assert "custom.team.model" in native
    assert {
        file.name: file.read_bytes() for file in router.controls.parent.rglob("*") if file.is_file()
    } == before
    assert not router.pending_feedback and not router.uploads
    router.validate.assert_not_called()
    forbidden.assert_not_called()


@pytest.mark.parametrize("size", [4, 8, 32])
def test_detail_accepts_unique_lowercase_hex_prefix_or_full_id(router, size):
    record = record_decision()
    assert report(call(router, decision=record["decision_id"][:size])) == session_log.render_detail(
        record
    )


@pytest.mark.parametrize(
    "query",
    [
        "",
        "abc",
        "a" * 33,
        "ABCD",
        "Abcd",
        "0xabc",
        "abcd\n",
        " abcd",
        "abcd ",
        "abcd;pwd",
        "../abcd",
        "日本語a",
        None,
        1234,
        ["abcd"],
    ],
)
def test_invalid_detail_ids_rejected_before_any_history_read(router, monkeypatch, query):
    forbidden = Mock(side_effect=AssertionError("Invalid IDs must not read history"))
    monkeypatch.setattr(session_log, "read_history", forbidden)
    response = call(router, decision=query)
    assert response["success"] is False
    assert "4–32 lowercase hex" in response["contentItems"][0]["text"]
    forbidden.assert_not_called()


def test_other_conversations_decision_is_unknown_to_current_root(router):
    foreign = record_decision(OTHER)
    response = call(router, decision=foreign["decision_id"])
    assert response["success"] is False
    assert response["contentItems"][0]["text"] == "decision not found"


def test_ambiguous_detail_id_keeps_shared_reader_error(router):
    record = record_decision()
    path = session_log.session_log_path("codex", ROOT)
    records = [{**record, "decision_id": "abcd" + suffix * 28} for suffix in ("0", "1")]
    path.write_text("".join(json.dumps(item) + "\n" for item in records))
    response = call(router, decision="abcd")
    assert response["success"] is False
    assert "ambiguous" in response["contentItems"][0]["text"]
    assert report(call(router, decision=records[1]["decision_id"])) == session_log.render_detail(
        records[1]
    )


def test_saved_validation_failure_uses_shared_detail_without_revalidating(router):
    session_log.append_route_validation(
        "codex",
        ROOT,
        {
            "routing_disabled": True,
            "validation_failed": True,
            "validation_failure_reason": "Recorded `failure` $5 | 日本語",
            "validation_ms": 234,
            "eligible_route_options": [{"model": "custom.team.model"}],
            "ineligible_route_options": [],
            "available_route_options": [],
            "validation_diagnostics": {"internal": "not for display"},
        },
    )
    [record] = session_log.read_history("codex", ROOT)
    assert report(call(router)) == session_log.render_table([record])
    detail = report(call(router, decision=record["validation_id"][:8]))
    assert detail == session_log.render_validation_detail(record)
    assert "Recorded `failure` $5 | 日本語" in detail
    assert "not for display" not in detail
    router.validate.assert_not_called()


@pytest.mark.parametrize("thread_id", [OTHER, "../other", "", None])
def test_unbound_threads_cannot_read_root_history(router, monkeypatch, thread_id):
    reader = Mock(side_effect=AssertionError("Unbound callers must not read history"))
    monkeypatch.setattr(session_log, "read_history", reader)
    response = call(router, thread_id=thread_id)
    assert response["success"] is False
    assert "only to this session's root" in response["contentItems"][0]["text"]
    reader.assert_not_called()


@pytest.mark.parametrize(
    "extra", [{"session": OTHER}, {"session_id": OTHER}, {"harness": "claude"}]
)
def test_arguments_cannot_override_native_session_binding(router, monkeypatch, extra):
    reader = Mock(side_effect=AssertionError("Invalid arguments must not read history"))
    monkeypatch.setattr(session_log, "read_history", reader)
    assert call(router, **extra)["success"] is False
    reader.assert_not_called()


def test_unreadable_history_is_an_error_without_mutation(router, monkeypatch):
    record_decision()
    path = session_log.session_log_path("codex", ROOT)
    original = Path.read_text

    def read_text(file, *args, **kwargs):
        if file == path:
            raise PermissionError("history unavailable")
        return original(file, *args, **kwargs)

    before = path.read_bytes()
    monkeypatch.setattr(Path, "read_text", read_text)
    response = call(router)
    assert response["success"] is False
    assert "history unavailable" in response["contentItems"][0]["text"]
    assert path.read_bytes() == before


@pytest.mark.parametrize("action", ["on", "off"])
def test_pending_log_read_does_not_block_or_undo_controls(router, monkeypatch, action):
    record = record_decision()
    path = session_log.session_log_path("codex", ROOT)
    if action == "on":
        router.controls.write_text(json.dumps(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")))
    monkeypatch.setattr(feedback, "queue_routing_off_observation", lambda _: None)
    request = {
        "id": "off",
        "method": "turn/start",
        "params": {
            "threadId": ROOT,
            "input": [
                {"type": "text", "text": "$smart-router off"},
                {"type": "skill", "name": "smart-router"},
            ],
        },
    }
    router.before_tui(request)
    router.observe({"id": "off", "result": {"turn": {"id": "logs-turn"}}})

    async def run():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        original = Path.read_text

        def read_text(file, *args, **kwargs):
            if file == path:
                loop.call_soon_threadsafe(started.set)
                if not release.wait(5):
                    raise RuntimeError("Log read was not released")
            return original(file, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)
        task = asyncio.create_task(router.call(params()))
        try:
            await asyncio.wait_for(started.wait(), 2)
            response = await asyncio.wait_for(router.call(params(action)), 2)
            assert response["success"], response
            assert session_env.session_routing_enabled(router.controls) is (action == "on")
            assert not task.done()
        finally:
            release.set()
            response = await asyncio.wait_for(task, 2)
        assert report(response) == session_log.render_table([record])
        assert session_env.session_routing_enabled(router.controls) is (action == "on")

    asyncio.run(run())


def test_logs_capability_does_not_replace_existing_usage(router):
    assert "logs" in TOOL_SPEC["inputSchema"]["properties"]["action"]["enum"]
    expected = "Usage report\nRecorded total: $0.000042\n"
    router.usage_report = lambda thread, turn: expected
    assert report(call(router, action="usage")) == expected
    assert call(router, action="usage", decision="abcd")["success"] is False
