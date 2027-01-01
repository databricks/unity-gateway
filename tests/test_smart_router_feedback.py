"""Codex off collection with a controlled Isaac subprocess boundary."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from ucode import cli
from ucode.constants import (
    SMART_ROUTER_USAGE_BASE_URL_ENV_VAR,
    SMART_ROUTING_CONFIG_KEYS,
    SMART_ROUTING_ENV_KEYS,
)
from ucode.smart_routing import (
    codex_savings,
    feedback,
    route_validation,
    session_env,
    session_log,
    v2,
)
from ucode.smart_routing.codex_smart_router import (
    TOOL_NAME,
    TOOL_SPEC,
    CodexSmartRouter,
    ThreadOwnership,
    collect_feedback,
)

runner = CliRunner()
SESSION_ID = "1cbd36a0-177f-4df1-a5c2-5495a86a04a7"
OFF_TURN_ID = "off-command-turn"
TASK_ID = "44160a3a-e643-4259-bc9d-3a40b1803704"
REASON = "  The routed model didn't finish my task.\nPlease check its tool use.  "
OBSERVATION_CONTRACT = json.loads(
    (Path(__file__).parent / "fixtures" / "routing_off_observation.json").read_text()
)


@pytest.fixture
def inline_feedback(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("CODEX_THREAD_ID", SESSION_ID)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION_ID)
    monkeypatch.setenv("ISAAC_SMART_ROUTER_FEEDBACK", "1")
    monkeypatch.setenv("ISAAC_FEEDBACK_SAMPLING_DISABLED", "0")
    monkeypatch.setenv("ISAAC_LAUNCH_MODE", "direct")
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.delenv(SMART_ROUTER_USAGE_BASE_URL_ENV_VAR, raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "0")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    controls = tmp_path / "session" / "env.json"
    controls.parent.mkdir()
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.setattr(feedback.shutil, "which", lambda _: "/installed isaac")
    calls = []

    def isaac(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(
            args, 0, json.dumps({"session_id": SESSION_ID, "turn_id": TASK_ID}), ""
        )

    def upload(args, **kwargs):
        calls.append((args, {**kwargs, "input": kwargs["stdin"].read()}))
        return Mock(poll=Mock(return_value=0), wait=Mock(return_value=0))

    run = Mock(side_effect=isaac)
    popen = Mock(side_effect=upload)
    monkeypatch.setattr(feedback.subprocess_cross_os, "run", run)
    monkeypatch.setattr(feedback.subprocess_cross_os, "popen", popen)
    return controls, run, popen, calls


def off(reason=None, *, agent="codex", feedback_collected=False):
    args = [agent, "--disable-smart-routing"]
    if reason is not None:
        args.extend(["--smart-router-feedback", reason])
    if feedback_collected:
        args.append("--feedback-collected")
    return runner.invoke(cli.app, args)


@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize("mode", ["omni", "direct", "", None])
def test_cli_feedback_rule_by_agent_and_launch_mode(inline_feedback, monkeypatch, agent, mode):
    controls, run, popen, _ = inline_feedback
    if mode is None:
        monkeypatch.delenv("ISAAC_LAUNCH_MODE")
    else:
        monkeypatch.setenv("ISAAC_LAUNCH_MODE", mode)

    result = off(agent=agent)

    run.assert_not_called()
    popen.assert_not_called()
    assert not controls.with_name("feedback-target.json").exists()
    if mode == "omni" and agent == "codex":
        assert result.exit_code == 2, result.output
        text = " ".join(result.output.split())
        assert "switch off Smart Routing" in text
        assert "reason" not in text
        assert json.loads(controls.read_text()) == {}
        return
    if mode == "omni":
        assert result.exit_code == 0, result.output
        assert "Smart Router is off" in result.output
        assert not session_env.session_routing_enabled(controls)
        return
    assert result.exit_code == 2, result.output
    text = " ".join(result.output.split())
    assert "16 characters" in text
    assert "Smart Router skill to collect and submit feedback" in text
    assert "direct CLI command does not submit feedback" in text
    assert json.loads(controls.read_text()) == {}


def test_native_concurrent_off_does_not_confirm_capture(native_router, inline_feedback):
    controls, run, popen, calls = inline_feedback
    upload = popen.side_effect

    def concurrent_off(args, **kwargs):
        result = upload(args, **kwargs)
        # Another off wins while this command is handing off its preparation.
        controls.write_text(json.dumps(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")))
        return result

    popen.side_effect = concurrent_off

    result = native_call(native_router, "off")

    assert "Smart Router is off" in result["message"]
    assert not session_env.session_routing_enabled(controls)
    assert [json.loads(options["input"])["stage"] for _, options in calls] == ["prepare"]
    run.assert_not_called()


@pytest.mark.parametrize(
    "mode,feedback_rule,reason,feedback_collected,expected_text",
    [
        pytest.param("omni", "1", None, True, None, id="omni-marked"),
        pytest.param(
            "omni", "1", REASON, False, "switch off Smart Routing", id="omni-reason-unmarked"
        ),
        pytest.param(
            "omni", "0", None, False, "switch off Smart Routing", id="omni-feedback-rule-off"
        ),
        pytest.param("direct", "1", None, True, "16 characters", id="direct-marker-ignored"),
        pytest.param("direct", "1", REASON, True, None, id="direct-reason"),
        pytest.param("direct", "0", None, False, None, id="direct-feedback-rule-off"),
    ],
)
def test_codex_cli_off_needs_the_marker_in_omnigent(
    inline_feedback, monkeypatch, mode, feedback_rule, reason, feedback_collected, expected_text
):
    controls, run, popen, _ = inline_feedback
    monkeypatch.setenv("ISAAC_LAUNCH_MODE", mode)
    monkeypatch.setenv("ISAAC_SMART_ROUTER_FEEDBACK", feedback_rule)

    result = off(reason, feedback_collected=feedback_collected)

    turned_off = expected_text is None
    assert result.exit_code == (0 if turned_off else 2), result.output
    assert session_env.session_routing_enabled(controls) is not turned_off
    text = " ".join(result.output.split())
    if expected_text is not None:
        assert expected_text in text
    if expected_text == "switch off Smart Routing":
        assert "reason" not in text
    run.assert_not_called()
    popen.assert_not_called()


def test_codex_cli_on_and_repeated_off_need_no_marker(inline_feedback, monkeypatch):
    controls, _, _, _ = inline_feedback
    monkeypatch.setenv("ISAAC_LAUNCH_MODE", "omni")
    assert off(feedback_collected=True).exit_code == 0

    repeated = off()
    assert repeated.exit_code == 0, repeated.output
    assert "already off" in repeated.output

    result = runner.invoke(cli.app, ["codex", "--enable-smart-routing"])
    assert result.exit_code == 0, result.output
    assert "Smart Router is on for this session" in " ".join(result.output.split())
    assert session_env.session_routing_enabled(controls)


@pytest.mark.parametrize("reason", ["", "  too short  ", "界" * 15])
@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_short_cli_reason_does_not_capture_or_disable(inline_feedback, reason, agent):
    controls, run, popen, _ = inline_feedback

    result = off(reason, agent=agent)

    assert result.exit_code == 2
    assert json.loads(controls.read_text()) == {}
    run.assert_not_called()
    popen.assert_not_called()


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_cli_reason_toggles_without_capturing_or_uploading(inline_feedback, monkeypatch, agent):
    controls, run, popen, _ = inline_feedback
    monkeypatch.setattr(feedback.shutil, "which", lambda _: None)
    assert off(agent=agent).exit_code == 2

    result = off(REASON, agent=agent)

    assert result.exit_code == 0, result.output
    assert "Smart Router is off" in result.output
    assert not controls.with_name("feedback-target.json").exists()
    assert "Feedback ID:" not in result.output

    repeated = off(agent=agent)
    assert repeated.exit_code == 0, repeated.output
    assert "already off" in repeated.output
    run.assert_not_called()
    popen.assert_not_called()
    assert not session_env.session_routing_enabled(controls)


@pytest.mark.parametrize("reenable", ["claude", "codex", "native"])
def test_native_off_after_reenable_identifies_current_task(
    native_router, inline_feedback, reenable
):
    controls, run, popen, calls = inline_feedback
    assert "is off" in native_call(native_router, "off")["message"]
    if reenable == "native":
        assert "is on" in native_call(native_router, "on")["message"]
    else:
        assert runner.invoke(cli.app, [reenable, "--enable-smart-routing"]).exit_code == 0
    assert session_env.session_routing_enabled(controls)
    assert "is off" in native_call(native_router, "off")["message"]
    events = [
        json.loads(options["input"])
        for _, options in calls
        if json.loads(options["input"])["stage"] == "commit"
    ]
    assert len(events) == 2
    assert events[0]["feedback_id"] != events[1]["feedback_id"]
    assert all(event["session_id"] == SESSION_ID for event in events)
    run.assert_not_called()
    assert popen.call_count == 4


@pytest.mark.parametrize("flag", ["0", "false", "off", ""])
@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_feedback_disabled_keeps_ordinary_toggle(inline_feedback, monkeypatch, flag, agent):
    controls, run, popen, _ = inline_feedback
    monkeypatch.setenv("ISAAC_SMART_ROUTER_FEEDBACK", flag)

    assert off(agent=agent).exit_code == 0

    assert not session_env.session_routing_enabled(controls)
    run.assert_not_called()
    popen.assert_not_called()


def test_turning_on_needs_no_feedback(inline_feedback):
    controls, run, popen, _ = inline_feedback
    controls.write_text(json.dumps(dict.fromkeys(v2.SMART_ROUTING_ENV_KEYS, "0")))

    result = runner.invoke(cli.app, ["codex", "--enable-smart-routing"])

    assert result.exit_code == 0
    assert json.loads(controls.read_text()) == {}
    run.assert_not_called()
    popen.assert_not_called()


def test_unavailable_native_collection_does_not_block_routing_off(
    native_router, inline_feedback, monkeypatch, caplog
):
    import asyncio

    controls, run, popen, _ = inline_feedback
    monkeypatch.setattr(feedback.shutil, "which", lambda name: None)
    caplog.set_level("DEBUG", logger=feedback.__name__)
    result = asyncio.run(
        native_router.call(
            {"threadId": SESSION_ID, "turnId": OFF_TURN_ID, "arguments": {"action": "off"}}
        )
    )
    assert result["success"], result
    assert not session_env.session_routing_enabled(controls)
    run.assert_not_called()
    popen.assert_not_called()
    assert any(
        record.name == feedback.__name__ and record.levelname == "DEBUG" and record.exc_info
        for record in caplog.records
    )


@pytest.mark.parametrize("failure", ["foreign_session", "invalid_json", "timeout"])
def test_manual_inspection_failure_keeps_routing_on(native_router, inline_feedback, failure):
    controls, run, popen, _ = inline_feedback
    run.side_effect = None
    run.return_value = subprocess.CompletedProcess(
        [],
        0,
        "not json" if failure == "invalid_json" else json.dumps({"session_id": str(uuid4())}),
        "",
    )
    if failure == "timeout":
        run.side_effect = subprocess.TimeoutExpired("isaac", 10)
    with pytest.raises(RuntimeError, match="Could not prepare feedback"):
        native_call(native_router, "off", manual_model_selection=True)
    assert session_env.session_routing_enabled(controls)
    run.assert_called_once()
    popen.assert_not_called()


@pytest.fixture
def native_router(inline_feedback):
    controls, *_ = inline_feedback
    router = CodexSmartRouter(controls)
    request = {"id": "start", "method": "thread/start", "params": {}}
    router.before_tui(request)
    assert request["params"]["dynamicTools"][0]["name"] == TOOL_NAME
    router.observe({"id": "start", "result": {"thread": {"id": SESSION_ID}}})
    register_off_command(router)
    return router


def register_off_command(router, turn_id=OFF_TURN_ID):
    router.before_tui(
        {
            "id": "off-command",
            "method": "turn/start",
            "params": {
                "threadId": SESSION_ID,
                "input": [
                    {"type": "text", "text": "$smart-router off"},
                    {
                        "type": "skill",
                        "name": "smart-router",
                        "path": "/skills/smart-router/SKILL.md",
                    },
                ],
            },
        }
    )
    router.observe({"id": "off-command", "result": {"turn": {"id": turn_id}}})


def native_call(router, action, *, manual_model_selection=False, **kwargs):
    return router.execute(
        {"threadId": SESSION_ID, "turnId": OFF_TURN_ID, "arguments": {"action": action, **kwargs}},
        manual_model_selection=manual_model_selection,
    )


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("validation_disabled", [None, False, True])
def test_native_status_reads_effective_state_without_changing_session(
    native_router, inline_feedback, enabled, validation_disabled
):
    controls, run, popen, _ = inline_feedback
    controls.write_text(json.dumps({} if enabled else dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")))
    validation_path = session_env.validation_result_path(controls)
    dismissed_path = session_env.validation_dismissed_path(controls)
    dismissed_path.touch()
    if validation_disabled is not None:
        validation_path.write_text(
            json.dumps(
                {
                    "routing_disabled": validation_disabled,
                    "validation_failed": validation_disabled,
                    "validation_diagnostics": "private diagnostics",
                }
            )
        )
    before = {path.name: path.read_bytes() for path in controls.parent.iterdir()}

    def must_not_validate():
        raise AssertionError("Reading status must not validate or authenticate")

    native_router.validate = must_not_validate
    result = native_call(native_router, "status")

    assert result["enabled"] is (enabled and validation_disabled is not True)
    if validation_disabled is not None:
        assert result["validation"] == {
            "routing_disabled": validation_disabled,
            "validation_failed": validation_disabled,
        }
    else:
        assert "validation" not in result
    assert {path.name: path.read_bytes() for path in controls.parent.iterdir()} == before
    assert not native_router.pending_feedback and not native_router.uploads
    run.assert_not_called()
    popen.assert_not_called()


def test_native_status_reports_unreadable_controls_without_repairing_them(
    native_router, inline_feedback
):
    controls, run, popen, _ = inline_feedback
    controls.write_text("not json")
    result = asyncio.run(
        native_router.call(
            {"threadId": SESSION_ID, "turnId": OFF_TURN_ID, "arguments": {"action": "status"}}
        )
    )
    assert result["success"] is False
    assert controls.read_text() == "not json"
    run.assert_not_called()
    popen.assert_not_called()


def test_native_usage_binds_report_to_the_calling_root_and_turn(native_router, inline_feedback):
    controls, run, popen, _ = inline_feedback
    before = controls.read_bytes()
    calls = []
    expected = "Smart Routing usage\nActual estimated cost: $0.004321"

    def report(thread, turn):
        calls.append((thread, turn))
        return expected

    native_router.usage_report = report
    assert native_call(native_router, "usage") == {"report": expected}
    assert calls == [(SESSION_ID, OFF_TURN_ID)]
    assert controls.read_bytes() == before
    assert not native_router.pending_feedback and not native_router.uploads
    run.assert_not_called()
    popen.assert_not_called()
    assert "usage" in TOOL_SPEC["inputSchema"]["properties"]["action"]["enum"]


def test_native_usage_without_accounting_does_not_toggle(native_router, inline_feedback):
    controls, run, popen, _ = inline_feedback
    before = controls.read_bytes()
    assert "not available" in native_call(native_router, "usage")["report"]
    assert controls.read_bytes() == before
    assert not native_router.pending_feedback and not native_router.uploads
    run.assert_not_called()
    popen.assert_not_called()


@pytest.mark.parametrize(
    ("base_url", "link"),
    [
        (
            "https://savings.example/",
            f"Full session breakdown (updates within 5m): https://savings.example/sessions/{SESSION_ID}",
        ),
        (None, None),
        ("0", None),
        ("http://savings.example", None),
    ],
)
def test_native_usage_adds_the_session_link_only_for_an_https_base(
    native_router, inline_feedback, base_url, link
):
    if base_url is not None:
        native_router.environment[SMART_ROUTER_USAGE_BASE_URL_ENV_VAR] = base_url
    report = f"summary\n\n{codex_savings.REQUESTS_HEADING}\nrows"
    native_router.usage_report = lambda thread, turn: report
    assert native_call(native_router, "usage") == {
        "report": report.replace("\n\nRequests", f"\n\n{link}\n\nRequests") if link else report
    }


@pytest.mark.parametrize("action", ["on", "off"])
def test_native_usage_does_not_block_routing_changes(native_router, inline_feedback, action):
    import asyncio
    import threading

    controls, run, popen, _ = inline_feedback
    if action == "on":
        controls.write_text(json.dumps(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")))
    assert session_env.session_routing_enabled(controls) is (action == "off")
    expected_report = "Completed-turn usage report"

    async def run_test():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def report(thread, turn):
            assert (thread, turn) == (SESSION_ID, "usage-turn")
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise RuntimeError("Usage report was not released")
            return expected_report

        native_router.usage_report = report
        task = asyncio.create_task(
            native_router.call(
                {"threadId": SESSION_ID, "turnId": "usage-turn", "arguments": {"action": "usage"}}
            )
        )
        try:
            await asyncio.wait_for(started.wait(), 2)
            result = await asyncio.wait_for(
                native_router.call(
                    {
                        "threadId": SESSION_ID,
                        "turnId": OFF_TURN_ID,
                        "arguments": {"action": action},
                    },
                ),
                2,
            )
            assert result["success"], result
            assert session_env.session_routing_enabled(controls) is (action == "on")
            assert not task.done()
        finally:
            release.set()
            reported = await asyncio.wait_for(task, 2)
        assert reported["success"], reported
        assert json.loads(reported["contentItems"][0]["text"]) == {"report": expected_report}
        assert session_env.session_routing_enabled(controls) is (action == "on")

    asyncio.run(run_test())
    if action == "off":
        assert popen.call_count == 2
    else:
        run.assert_not_called()
        popen.assert_not_called()


def test_native_off_handoffs_freeze_evidence_before_disabling(native_router, inline_feedback):
    controls, run, popen, calls = inline_feedback
    routing_context = {
        key: "router-policies-v1" if key == "ROUTER_POLICIES_VERSION" else "1"
        for key in SMART_ROUTING_CONFIG_KEYS
    }
    controls.write_text(json.dumps(routing_context))
    start = popen.side_effect

    def before_disable(args, **kwargs):
        event = json.load(kwargs["stdin"])
        kwargs["stdin"].seek(0)
        assert session_env.session_routing_enabled(controls) is (event["stage"] == "prepare")
        return start(args, **kwargs)

    popen.side_effect = before_disable
    result = native_call(native_router, "off")
    args, options = calls[-1]
    assert args == ["/installed isaac", "feedback", "--automatic-observation"]
    event = json.loads(options["input"])
    # The collector selects the prior task; the off command is not its target.
    assert event["run_id"] is None
    assert "turn_id" not in event
    assert not session_env.session_routing_enabled(controls)
    assert "is off" in result["message"]
    assert "already off" in native_call(native_router, "off")["message"]
    run.assert_not_called()
    assert popen.call_count == 2
    events = [json.loads(options["input"]) for _, options in calls]
    assert [event["stage"] for event in events] == OBSERVATION_CONTRACT["stages"]
    assert events[0]["feedback_id"] == events[1]["feedback_id"]
    for event in events:
        assert set(event) == set(OBSERVATION_CONTRACT["fields"])
        assert event["schema_version"] == OBSERVATION_CONTRACT["schema_version"]
        assert event["harness"] == "codex"
        assert event["session_id"] == SESSION_ID
        assert event["trigger"] == OBSERVATION_CONTRACT["trigger"]
        assert "message" not in event
    for _, options in calls:
        environment = options["env"]
        assert {key: environment[key] for key in routing_context} == routing_context
        assert environment[session_env.SESSION_ENV_VAR] == ""
        assert environment["CODEX_THREAD_ID"] == SESSION_ID
        assert "CLAUDE_CODE_SESSION_ID" not in environment


@pytest.mark.parametrize(
    "outcome", ["submitted", "unconfirmed", "upload_start_failure", "control_write_failure"]
)
def test_manual_feedback_submits_evidence_and_reports_delivery(
    native_router, inline_feedback, monkeypatch, outcome
):
    import asyncio

    controls, run, popen, calls = inline_feedback
    assert native_call(native_router, "off", manual_model_selection=True) == {"needs_reason": True}
    assert native_router.pending_feedback[SESSION_ID] == TASK_ID
    if outcome == "upload_start_failure":
        popen.side_effect = OSError("cannot start")
    elif outcome == "control_write_failure":
        monkeypatch.setattr(
            session_env, "atomic_write_json", Mock(side_effect=PermissionError("denied"))
        )
    result = native_call(native_router, "off", manual_model_selection=True, reason=REASON)
    run.assert_called_once()
    popen.assert_called_once()
    assert not native_router.pending_feedback
    assert session_env.session_routing_enabled(controls) is (outcome == "control_write_failure")
    if outcome == "upload_start_failure":
        assert result["delivery"] == "unconfirmed"
        assert "could not start" in result["message"]
        assert "is off" in result["message"]
        assert not native_router.uploads
        return
    report_id = result["feedback_id"]
    args, options = calls[-1]
    assert args == [
        "/installed isaac",
        "feedback",
        "--category",
        "smart-routing",
        "--harness",
        "codex",
        "--session-id",
        SESSION_ID,
        "--feedback-id",
        report_id,
        "--with-evidence",
        "--turn-id",
        TASK_ID,
    ]
    assert options["input"] == REASON
    assert options["env"]["CODEX_THREAD_ID"] == SESSION_ID
    assert options["env"]["ENABLE_SMART_ROUTING_SUBAGENT_ONLY"] == "1"
    assert options["env"][session_env.SESSION_ENV_VAR] == ""
    assert result["delivery"] == "pending"
    process = native_router.uploads[report_id]
    if outcome == "control_write_failure":
        assert "Could not turn Smart Router off" in result["message"]
        assert "Routing is unchanged" in result["message"]
        process.kill.assert_not_called()
    process.poll.return_value = int(outcome == "unconfirmed")
    completed = asyncio.run(native_router.delivery(report_id, process))
    assert completed["delivery"] == ("unconfirmed" if outcome == "unconfirmed" else "submitted")
    assert report_id in completed["message"]


def test_native_cancel_clears_pending_without_upload(native_router, inline_feedback):
    controls, run, popen, _ = inline_feedback
    assert native_call(native_router, "off", manual_model_selection=True) == {"needs_reason": True}
    assert native_router.pending_feedback[SESSION_ID] == TASK_ID
    assert "remains on" in native_call(native_router, "cancel")["message"]
    assert SESSION_ID not in native_router.pending_feedback
    with pytest.raises(ValueError, match="Open the Smart Router feedback prompt first"):
        native_call(native_router, "off", manual_model_selection=True, reason=REASON)
    assert session_env.session_routing_enabled(controls)
    run.assert_called_once()
    popen.assert_not_called()


def test_manual_feedback_without_prior_task_keeps_empty_task_selector(
    native_router, inline_feedback
):
    _, run, _, calls = inline_feedback
    run.side_effect = None
    run.return_value = subprocess.CompletedProcess(
        [], 0, json.dumps({"session_id": SESSION_ID}), ""
    )
    assert native_call(native_router, "off", manual_model_selection=True) == {"needs_reason": True}
    result = native_call(native_router, "off", manual_model_selection=True, reason=REASON)
    assert any("no task or model request to analyze" in notice for notice in result["notices"])
    args, _ = calls[-1]
    assert args[args.index("--turn-id") + 1] == "no-prior-task"


@pytest.mark.parametrize("entry", ["inline", "text"])
@pytest.mark.parametrize("length", [15, 16])
def test_manual_feedback_discloses_capture_and_counts_trimmed_unicode(
    native_router, inline_feedback, entry, length
):
    controls, _, popen, calls = inline_feedback
    reason = "  " + "界" * length + "  "
    note = "user_note: " + reason
    answers = [["Provide a reason", note]] if entry == "inline" else [["Provide a reason"], [note]]
    ask = AsyncMock(side_effect=answers)
    assert native_call(native_router, "off", manual_model_selection=True) == {"needs_reason": True}
    assert asyncio.run(collect_feedback(ask)) == reason
    for call in ask.call_args_list:
        question = call.args[0]["question"]
        assert "reason" in question and "session details" in question and "Isaac team" in question
    result = native_call(native_router, "off", manual_model_selection=True, reason=reason)
    if length < 16:
        assert result["validation_error"] == "reason_too_short"
        assert session_env.session_routing_enabled(controls)
        popen.assert_not_called()
    else:
        assert not session_env.session_routing_enabled(controls)
        popen.assert_called_once()
        assert calls[-1][1]["input"] == reason


@pytest.mark.parametrize(
    "answers",
    [
        pytest.param([None], id="missing-choice"),
        pytest.param([[]], id="empty-choice"),
        pytest.param([["Cancel", "user_note: " + REASON]], id="cancel-with-note"),
        pytest.param([["Provide a reason"], None], id="missing-text"),
        pytest.param([["Provide a reason"], []], id="empty-text"),
    ],
)
def test_manual_feedback_empty_or_cancelled_answers_return_no_reason(answers):
    assert asyncio.run(collect_feedback(AsyncMock(side_effect=answers))) is None


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(["Provide a reason", "invented text"], id="unstructured-note"),
        pytest.param(
            ["Provide a reason", "user_note: first", "user_note: second"], id="multiple-notes"
        ),
    ],
)
def test_manual_feedback_rejects_malformed_notes(answer):
    with pytest.raises(ValueError, match="Invalid feedback reason"):
        asyncio.run(collect_feedback(AsyncMock(return_value=answer)))


@pytest.mark.parametrize(
    "flag,mode,skip,disabled,capture_expected",
    [
        ("0", "direct", "0", "0", False),
        ("1", "omni", "0", "0", True),
        ("0", "omni", "0", "0", False),
        ("1", "direct", "1", "0", True),
        ("1", "direct", "0", "1", False),
        ("1", "omni", "1", "1", False),
        ("1", "direct", "0", " TRUE ", False),
    ],
)
def test_native_prompt_exemptions_preserve_collection_permissions(
    inline_feedback, monkeypatch, flag, mode, skip, disabled, capture_expected
):
    import asyncio

    controls, run, popen, calls = inline_feedback
    monkeypatch.setenv("ISAAC_SMART_ROUTER_FEEDBACK", flag)
    monkeypatch.setenv("ISAAC_LAUNCH_MODE", mode)
    monkeypatch.setenv("SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING", skip)
    monkeypatch.setenv("ISAAC_FEEDBACK_SAMPLING_DISABLED", disabled)
    router = CodexSmartRouter(controls)
    router.threads[SESSION_ID] = ThreadOwnership.ROOT
    register_off_command(router)

    response = asyncio.run(
        router.call({"threadId": SESSION_ID, "turnId": OFF_TURN_ID, "arguments": {"action": "off"}})
    )
    assert response["success"], response
    assert "is off" in response["contentItems"][0]["text"]
    assert json.loads(controls.read_text()) == dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")
    assert not controls.with_name("feedback-target.json").exists()
    assert "is on" in native_call(router, "on")["message"]
    assert json.loads(controls.read_text()) == {}
    assert "is off" in native_call(router, "off")["message"]
    assert not router.pending_feedback
    assert not router.uploads
    run.assert_not_called()
    if not capture_expected:
        popen.assert_not_called()
    stages_by_id: dict[str, list[str]] = {}
    for args, options in calls:
        assert "--automatic-observation" in args
        payload = json.loads(options["input"])
        assert payload["session_id"] == SESSION_ID
        stages_by_id.setdefault(payload["feedback_id"], []).append(payload["stage"])
    expected = [["prepare", "commit"], ["prepare", "commit"]]
    assert list(stages_by_id.values()) == (expected if capture_expected else [])


# A fixed id keeps collection identical across pytest-xdist workers.
@pytest.mark.parametrize("thread_id", ["5b0f6c1e-2d47-4b8e-9a3c-7e1d2f4a6b90", None, {}])
@pytest.mark.parametrize("action", ["off", "status", "usage"])
def test_native_rejects_unbound_sessions(native_router, inline_feedback, thread_id, action):
    controls, run, popen, _ = inline_feedback
    with pytest.raises(ValueError, match="only to this session's root"):
        native_router.execute(
            {"threadId": thread_id, "turnId": OFF_TURN_ID, "arguments": {"action": action}}
        )
    assert json.loads(controls.read_text()) == {}
    run.assert_not_called()
    popen.assert_not_called()


def test_native_off_does_not_wait_for_collector_exit(native_router, inline_feedback):
    controls, _, popen, _ = inline_feedback
    process = Mock()
    popen.return_value = process
    popen.side_effect = None
    result = native_call(native_router, "off")
    assert "is off" in result["message"]
    assert "delivery" not in result
    assert not session_env.session_routing_enabled(controls)
    assert not native_router.uploads
    process.poll.assert_not_called()
    process.wait.assert_not_called()


@pytest.mark.parametrize("commit_starts", [False, True])
def test_native_upload_start_failure_keeps_off(native_router, inline_feedback, commit_starts):
    controls, _, popen, _ = inline_feedback
    attempts = []

    def start(args, **options):
        payload = json.loads(options["stdin"].read())
        attempts.append((payload, options["env"]))
        if payload["stage"] == "prepare" or not commit_starts:
            raise OSError("cannot start")
        return Mock()

    popen.side_effect = start
    result = native_call(native_router, "off")
    assert not session_env.session_routing_enabled(controls)
    assert "is off" in result["message"]
    assert "delivery" not in result
    assert [payload["stage"] for payload, _ in attempts] == ["prepare", "commit"]
    prepare, commit = [payload for payload, _ in attempts]
    assert commit == {**prepare, "stage": "commit"}
    assert attempts[0][1] == attempts[1][1]
    assert attempts[1][1]["ENABLE_SMART_ROUTING_SUBAGENT_ONLY"] == "1"
    assert attempts[1][1][session_env.SESSION_ENV_VAR] == ""


@pytest.mark.parametrize("method", ["thread/start", "thread/resume"])
def test_native_binds_only_correlated_root_responses(inline_feedback, method):
    controls, *_ = inline_feedback
    router = CodexSmartRouter(controls)
    existing = {"name": "user_tool", "description": "preserve"}
    request = {"id": 42, "method": method, "params": {"dynamicTools": [existing]}}
    router.before_tui(request)
    if method == "thread/start":
        assert request["params"]["dynamicTools"] == [existing, TOOL_SPEC]
    else:
        assert request["params"]["dynamicTools"] == [existing]
    router.observe({"id": 41, "result": {"thread": {"id": SESSION_ID}}})
    router.observe({"id": 42, "method": "item/tool/call", "params": {"tool": "caller_tool"}})
    assert not router.threads
    assert 42 in router.thread_requests
    router.observe({"id": 42, "result": {"thread": {"id": SESSION_ID}}})
    assert router.threads == {SESSION_ID: ThreadOwnership.ROOT}
    assert not router.thread_requests


@pytest.mark.parametrize(
    "thread",
    [
        {"id": SESSION_ID, "parentThreadId": "parent"},
        {"id": SESSION_ID, "source": {"subAgent": {}}},
        {"id": "invalid"},
    ],
)
def test_native_does_not_bind_child_or_malformed_thread(inline_feedback, thread):
    controls, *_ = inline_feedback
    router = CodexSmartRouter(controls)
    router.before_tui({"id": 1, "method": "thread/resume", "params": {}})
    router.observe({"id": 1, "result": {"thread": thread}})
    assert not router.threads


@pytest.mark.parametrize("tools", ["invalid", [{"name": TOOL_NAME}]])
@pytest.mark.parametrize("method", ["thread/start", "thread/resume"])
def test_native_preserves_conflicting_user_tools(inline_feedback, tools, method):
    controls, *_ = inline_feedback
    router = CodexSmartRouter(controls)
    request = {"id": 1, "method": method, "params": {"dynamicTools": tools}}
    router.before_tui(request)
    assert request["params"]["dynamicTools"] == tools
    if tools == "invalid":
        assert not router.thread_requests
        return
    assert router.thread_requests == {1: False}
    router.observe({"id": 1, "result": {"thread": {"id": SESSION_ID}}})
    assert not router.thread_requests
    assert router.threads == {SESSION_ID: ThreadOwnership.CALLER}
    assert not router.handles(
        {
            "id": "caller-tool",
            "method": "item/tool/call",
            "params": {
                "threadId": SESSION_ID,
                "turnId": "caller-turn",
                "tool": TOOL_NAME,
                "arguments": {"action": "on"},
            },
        }
    )


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "off", "command": "arbitrary"},
        {"action": "off", "session_id": SESSION_ID},
        {"action": "off", "reason": []},
        {"action": "status", "reason": REASON},
    ],
)
def test_native_invalid_calls_return_errors_without_mutation(
    native_router, inline_feedback, arguments
):
    import asyncio

    controls, run, popen, _ = inline_feedback
    response = asyncio.run(
        native_router.call({"threadId": SESSION_ID, "turnId": OFF_TURN_ID, "arguments": arguments})
    )
    assert response["success"] is False
    assert json.loads(controls.read_text()) == {}
    run.assert_not_called()
    popen.assert_not_called()


def test_codex_skill_falls_back_to_exact_cli_toggles_without_the_native_tool():
    text = (Path(__file__).parents[1] / "skills/smart-router/SKILL.md").read_text()
    commands = [
        '"$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli codex --enable-smart-routing',
        '"$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli codex --disable-smart-routing',
    ]
    assert "ug_smart_router" in text
    for command in commands:
        assert f"`{command}`" in text
        assert f"Bash({command})" in text
    assert "-m ucode.cli codex --disable-smart-routing --" not in text
    assert "sandbox_permissions" not in text


def test_feedback_worker_stops_and_reaps_on_timeout():
    import asyncio

    process = Mock(poll=Mock(return_value=None))
    assert asyncio.run(feedback.wait_for_feedback(process, timeout=0.01)) is False
    process.kill.assert_called_once()
    process.wait.assert_called_once()


def test_closing_codex_leaves_detached_feedback_running():
    import asyncio

    process = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read(); print('finished')"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )

    async def run():
        task = asyncio.create_task(feedback.wait_for_feedback(process))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)

    try:
        asyncio.run(run())
        assert process.poll() is None, "Closing Codex killed feedback already sending"
        stdout, stderr = process.communicate("", timeout=3)
        assert process.returncode == 0, stderr
        assert stdout.strip() == "finished"
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=3)


@pytest.mark.parametrize(
    "write_error",
    [PermissionError("denied"), RuntimeError("failed")],
    ids=["permission", "runtime"],
)
def test_native_toggle_failure_does_not_commit_feedback_or_request_approval(
    native_router, inline_feedback, monkeypatch, write_error
):
    import asyncio

    controls, _, popen, calls = inline_feedback
    monkeypatch.setattr(session_env, "atomic_write_json", Mock(side_effect=write_error))
    response = asyncio.run(
        native_router.call(
            {"threadId": SESSION_ID, "turnId": OFF_TURN_ID, "arguments": {"action": "off"}}
        )
    )
    assert not response["success"]
    assert "approval" not in response["contentItems"][0]["text"].lower()
    assert session_env.session_routing_enabled(controls)
    popen.assert_called_once()
    assert json.loads(calls[0][1]["input"])["stage"] == "prepare"


@pytest.mark.parametrize("feedback_enabled", ["0", "1"])
def test_native_model_supplied_reason_cannot_bypass_prompt(
    inline_feedback, monkeypatch, request, feedback_enabled
):
    import asyncio

    controls, run, popen, _ = inline_feedback
    monkeypatch.setenv("ISAAC_SMART_ROUTER_FEEDBACK", feedback_enabled)
    native_router = request.getfixturevalue("native_router")
    response = asyncio.run(
        native_router.call(
            {
                "threadId": SESSION_ID,
                "turnId": OFF_TURN_ID,
                "arguments": {"action": "off", "reason": REASON},
            },
        )
    )
    assert not response["success"]
    assert "accept no reason" in response["contentItems"][0]["text"]
    assert ("isaac feedback" in response["contentItems"][0]["text"]) == (feedback_enabled == "1")
    run.assert_not_called()
    popen.assert_not_called()
    assert session_env.session_routing_enabled(controls)


def test_native_duplicate_off_is_consumed_once(native_router, inline_feedback):
    import asyncio

    controls, run, popen, _ = inline_feedback

    async def run_test():
        params = {"threadId": SESSION_ID, "turnId": OFF_TURN_ID, "arguments": {"action": "off"}}
        return await asyncio.gather(native_router.call(params), native_router.call(params))

    replies = asyncio.run(run_test())
    assert sum(reply["success"] for reply in replies) == 1
    assert not session_env.session_routing_enabled(controls)
    run.assert_not_called()
    assert popen.call_count == 2


@pytest.mark.parametrize("method", ["turn/start", "turn/steer"])
@pytest.mark.parametrize(
    "text,selected_skill,allowed",
    [
        ("$smart-router off", True, True),
        (" /smart-router off\n", True, True),
        ("$smart-router off", False, False),
        ("Turn off Smart Router.", False, False),
        ("Turn off Smart Router. My reason: delegation is slow and models are worse.", True, False),
        ("$smart-router off because delegation is slow", True, False),
        ("`$smart-router off`", True, False),
        ("Explain $smart-router off", True, False),
        ("$smart-router on", True, False),
    ],
)
def test_native_off_requires_explicit_skill_command_in_current_turn(
    native_router, inline_feedback, method, text, selected_skill, allowed
):
    import asyncio

    controls, run, upload, _ = inline_feedback
    native_router.off_turns.clear()
    inputs = [{"type": "text", "text": text}]
    if selected_skill:
        inputs.append(
            {"type": "skill", "name": "smart-router", "path": "/skills/smart-router/SKILL.md"}
        )
    params = {"threadId": SESSION_ID, "input": inputs}
    result = {"turn": {"id": "current-turn"}}
    if method == "turn/steer":
        params["expectedTurnId"] = "current-turn"
        result = {"turnId": "current-turn"}
    native_router.before_tui({"id": "command-check", "method": method, "params": params})
    native_router.observe({"id": "command-check", "result": result})
    response = asyncio.run(
        native_router.call(
            {"threadId": SESSION_ID, "turnId": "current-turn", "arguments": {"action": "off"}}
        )
    )
    assert response["success"] == allowed
    run.assert_not_called()
    assert session_env.session_routing_enabled(controls) == (not allowed)
    assert upload.call_count == 2 * int(allowed)
    if not allowed:
        hint = response["contentItems"][0]["text"]
        assert "Use $smart-router off" in hint
        assert "Select $smart-router from the menu" in hint
        assert "Routing is unchanged" in hint


def test_codex_rejected_off_retry_uses_the_selected_menu_entry(inline_feedback):
    controls, run, upload, _ = inline_feedback
    router = CodexSmartRouter(controls)
    start = {"id": "start", "method": "thread/start", "params": {}}
    router.before_tui(start)
    router.observe({"id": "start", "result": {"thread": {"id": SESSION_ID}}})

    skill = (Path(__file__).parents[1] / "skills/smart-router/SKILL.md").read_text()
    description = start["params"]["dynamicTools"][0]["description"]
    for instructions in (description, skill):
        normalized = " ".join(instructions.replace("`", "").lower().split())
        assert "natural-language request" in normalized
        assert "rejected" in normalized
        assert "select $smart-router from the menu, then type off and send" in normalized
    assert "name $smart-router as the menu entry" in " ".join(
        skill.replace("`", "").lower().split()
    )

    initial = controls.read_bytes()
    for turn_id, text in [
        ("chat", "Turn off Smart Router."),
        ("unselected", "$smart-router off"),
    ]:
        router.before_tui(
            {
                "id": turn_id,
                "method": "turn/start",
                "params": {"threadId": SESSION_ID, "input": [{"type": "text", "text": text}]},
            }
        )
        router.observe({"id": turn_id, "result": {"turn": {"id": turn_id}}})
        response = asyncio.run(
            router.call({"threadId": SESSION_ID, "turnId": turn_id, "arguments": {"action": "off"}})
        )
        assert response["success"] is False
        hint = response["contentItems"][0]["text"]
        assert "Select $smart-router from the menu before typing off" in hint
        assert "Routing is unchanged" in hint
        assert controls.read_bytes() == initial
        assert session_env.session_routing_enabled(controls)
        upload.assert_not_called()

    register_off_command(router, turn_id="selected")
    response = asyncio.run(
        router.call({"threadId": SESSION_ID, "turnId": "selected", "arguments": {"action": "off"}})
    )
    assert response["success"] is True
    assert "Smart Router is off" in json.loads(response["contentItems"][0]["text"])["message"]
    assert not session_env.session_routing_enabled(controls)
    assert upload.call_count == 2

    router.before_tui(
        {
            "id": "on",
            "method": "turn/start",
            "params": {
                "threadId": SESSION_ID,
                "input": [{"type": "text", "text": "$smart-router on"}],
            },
        }
    )
    router.observe({"id": "on", "result": {"turn": {"id": "on"}}})
    response = asyncio.run(
        router.call({"threadId": SESSION_ID, "turnId": "on", "arguments": {"action": "on"}})
    )
    assert response["success"] is True
    assert "Smart Router is on" in json.loads(response["contentItems"][0]["text"])["message"]
    assert session_env.session_routing_enabled(controls)
    run.assert_not_called()


@pytest.mark.parametrize("ending", ["used", "completed", "foreign_turn", "foreign_thread"])
def test_native_off_command_authorization_cannot_be_reused(native_router, inline_feedback, ending):
    import asyncio

    controls, run, upload, _ = inline_feedback
    params = {"threadId": SESSION_ID, "turnId": OFF_TURN_ID, "arguments": {"action": "off"}}
    if ending == "completed":
        native_router.observe(
            {
                "method": "turn/completed",
                "params": {"threadId": SESSION_ID, "turn": {"id": OFF_TURN_ID}},
            }
        )
    elif ending == "foreign_turn":
        params["turnId"] = "ordinary-chat-turn"
    elif ending == "foreign_thread":
        params["threadId"] = str(uuid4())
    else:
        assert asyncio.run(native_router.call(params))["success"]
    before = run.call_count
    response = asyncio.run(native_router.call(params))
    assert not response["success"]
    assert run.call_count == before
    assert session_env.session_routing_enabled(controls) == (ending != "used")
    assert upload.call_count == 2 * int(ending == "used")


@pytest.mark.parametrize(
    "method,reply,allowed",
    [
        ("turn/start", {"result": {"turn": {"id": "delayed-turn"}}}, True),
        ("turn/start", {"error": {"message": "turn did not start"}}, False),
        ("turn/steer", {"result": {"turnId": "delayed-turn"}}, True),
        ("turn/steer", {"error": {"message": "turn is no longer active"}}, False),
    ],
)
def test_native_off_waits_for_correlated_reply(
    native_router, inline_feedback, method, reply, allowed
):
    import asyncio

    controls, run, upload, _ = inline_feedback

    async def scenario():
        native_router.before_tui(
            {
                "id": "delayed-command",
                "method": method,
                "params": {
                    "threadId": SESSION_ID,
                    **({"expectedTurnId": "delayed-turn"} if method == "turn/steer" else {}),
                    "input": [
                        {"type": "text", "text": "$smart-router off"},
                        {
                            "type": "skill",
                            "name": "smart-router",
                            "path": "/skills/smart-router/SKILL.md",
                        },
                    ],
                },
            }
        )
        task = asyncio.create_task(
            native_router.call(
                {"threadId": SESSION_ID, "turnId": "delayed-turn", "arguments": {"action": "off"}},
            )
        )
        await asyncio.sleep(0)
        native_router.observe({"id": "unrelated", "result": {"turn": {"id": "delayed-turn"}}})
        native_router.observe(
            {"id": "delayed-command", "method": "item/tool/call", "params": {"tool": "caller_tool"}}
        )
        await asyncio.sleep(0)
        assert not task.done()
        native_router.observe({"id": "delayed-command", **reply})
        response = await asyncio.wait_for(task, 2)
        assert response["success"] == allowed

    asyncio.run(scenario())
    run.assert_not_called()
    assert session_env.session_routing_enabled(controls) == (not allowed)
    assert upload.call_count == 2 * int(allowed)


@pytest.mark.parametrize("case", ["missing_id", "mismatch", "completed"])
def test_native_off_rejects_unbound_or_stale_steers(native_router, inline_feedback, case):
    controls, _, upload, _ = inline_feedback
    params = {
        "threadId": SESSION_ID,
        "input": [
            {"type": "text", "text": "$smart-router off"},
            {"type": "skill", "name": "smart-router", "path": "/skills/smart-router/SKILL.md"},
        ],
    }
    if case != "missing_id":
        params["expectedTurnId"] = TASK_ID
    native_router.before_tui({"id": "steer", "method": "turn/steer", "params": params})
    if case == "completed":
        native_router.observe(
            {
                "method": "turn/completed",
                "params": {"threadId": SESSION_ID, "turn": {"id": TASK_ID}},
            }
        )
    acknowledged = "another-turn" if case == "mismatch" else TASK_ID
    native_router.observe({"id": "steer", "result": {"turnId": acknowledged}})
    for turn_id in {TASK_ID, acknowledged}:
        response = asyncio.run(
            native_router.call(
                {"threadId": SESSION_ID, "turnId": turn_id, "arguments": {"action": "off"}}
            )
        )
        assert not response["success"]
    assert session_env.session_routing_enabled(controls)
    upload.assert_not_called()


UNSUPPORTED_CHECK = {
    "routing_disabled": True,
    "router_name": "stable",
    "routing_unsupported_reason": "insufficient_eligible_options",
    "eligible_route_options": [],
    "ineligible_route_options": [],
    "available_route_options": [{"model": "gpt-5", "harness": "codex"}],
    "validation_ms": 120,
}
FAILED_CHECK = {
    "routing_disabled": True,
    "router_name": "stable",
    "validation_failed": True,
    "validation_failure_reason": "Smart Router didn't respond in time",
    "eligible_route_options": [],
    "ineligible_route_options": [],
    "available_route_options": [],
    "validation_ms": 4000,
}
SUPPORTED_CHECK = {"routing_disabled": False}
CHECK_RAISES = RuntimeError("token unavailable")
UNEXPECTED_FAILURE_CHECK = {
    **FAILED_CHECK,
    "validation_failure_reason": route_validation.CHECK_FAILED_REASON,
}


@pytest.fixture
def session_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "sessions")


def toggle_router(controls, validate):
    router = CodexSmartRouter(controls, validate)
    request = {"id": "start", "method": "thread/start", "params": {}}
    router.before_tui(request)
    router.observe({"id": "start", "result": {"thread": {"id": SESSION_ID}}})
    return router


@pytest.mark.parametrize(
    ("initially_on", "outcome", "enabled", "message", "published"),
    [
        pytest.param(
            False,
            SUPPORTED_CHECK,
            True,
            "Smart Router is on for this session.",
            None,
            id="turn-on-supported",
        ),
        pytest.param(
            True,
            SUPPORTED_CHECK,
            True,
            "Smart Router is already on for this session.",
            None,
            id="already-on-supported",
        ),
        pytest.param(
            False,
            UNSUPPORTED_CHECK,
            False,
            "Smart Router is off for this session.",
            UNSUPPORTED_CHECK,
            id="turn-on-unsupported",
        ),
        pytest.param(
            True,
            UNSUPPORTED_CHECK,
            False,
            "Smart Router is off for this session.",
            UNSUPPORTED_CHECK,
            id="already-on-unsupported",
        ),
        pytest.param(
            False,
            FAILED_CHECK,
            False,
            "Smart Router is off for this session.",
            FAILED_CHECK,
            id="turn-on-failed-check",
        ),
        pytest.param(
            False,
            CHECK_RAISES,
            False,
            "Smart Router is off for this session.",
            UNEXPECTED_FAILURE_CHECK,
            id="turn-on-check-raises",
        ),
    ],
)
def test_on_checks_the_model_list_before_turning_routing_on(
    inline_feedback, session_logs, initially_on, outcome, enabled, message, published
):
    controls, *_ = inline_feedback
    if not initially_on:
        controls.write_text(json.dumps(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")))

    def validate():
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    router = toggle_router(controls, validate)
    assert native_call(router, "on") == {"message": message}
    assert session_env.session_routing_enabled(controls) is enabled
    result_path = session_env.validation_result_path(controls)
    records = session_log.read_records("codex", SESSION_ID, session_log.ROUTE_VALIDATION_TYPE)
    if published is None:
        assert not result_path.exists()
        assert records == []
        return
    result = json.loads(result_path.read_text())
    [row] = records
    if isinstance(outcome, Exception):
        published = {**published, "validation_ms": result["validation_ms"]}
    assert result == {**published, "logged": True}
    # The row is already written, so the first-prompt recorder must not log it again.
    assert session_env.read_unsupported_validation(controls) is None
    assert {key: row[key] for key in published} == published
    assert "Reason:" in session_log.render_validation_detail(row)


@pytest.mark.parametrize(
    ("initial", "action"),
    [("{}", "on"), (json.dumps(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")), "off")],
    ids=["on", "off-while-already-off"],
)
def test_toggling_clears_the_previous_warning(inline_feedback, session_logs, initial, action):
    controls, *_ = inline_feedback
    controls.write_text(initial)
    result_path = session_env.validation_result_path(controls)
    result_path.write_text(json.dumps(UNSUPPORTED_CHECK))
    session_env.validation_dismissed_path(controls).touch()
    router = toggle_router(controls, lambda: SUPPORTED_CHECK)
    native_call(router, action)
    assert not result_path.exists()
    assert not session_env.validation_dismissed_path(controls).exists()


@pytest.mark.parametrize("skip", [None, "0", "1", "true", " 1 ", ""])
def test_feedback_skip_requires_exactly_one(inline_feedback, monkeypatch, skip):
    if skip is None:
        monkeypatch.delenv("SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING", raising=False)
    else:
        monkeypatch.setenv("SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING", skip)
    assert feedback.smart_router_feedback_required() is (skip != "1")


@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize("version", [None, "subagent_auto_v0"])
def test_cli_feedback_skip_disables_without_a_reason(inline_feedback, monkeypatch, agent, version):
    controls, run, popen, _ = inline_feedback
    monkeypatch.setenv("SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING", "1")
    if version is not None:
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", version)
    result = off(agent=agent)
    assert result.exit_code == 0, result.output
    assert not session_env.session_routing_enabled(controls)
    run.assert_not_called()
    popen.assert_not_called()
