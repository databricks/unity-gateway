"""Component coverage for Cowork's real hook, generator and routing transport."""

import copy
import hashlib
import io
import json
import os
import shlex
import sys
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread, current_thread
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from tests.integration.utils.request_recorder import TuiRequestRecorder
from tests.owners import TestOwner
from ucode import claude_answer_delivery, cli, config_io, managed_config, state
from ucode import databricks as db
from ucode.agents.desktop import claude as desktop
from ucode.agents.desktop import claude_config, cowork, cowork_routing
from ucode.agents.desktop import setup as desktop_setup
from ucode.constants import MODEL_PROVIDER_SERVICE_HEADER, MODEL_SERVICE_PARENT_SCHEMA_HEADER
from ucode.smart_routing import orchestrator, route_validation, routing, session_log
from ucode.workspace import activate_state, selector_headers, workspace_key

WORKSPACE = "https://workspace.example"
HAIKU = "system.ai.claude-haiku-4-5"
SONNET = "system.ai.claude-sonnet-4-6"
CUSTOM_CLAUDE = "main.models.claude-sonnet-4-6"
CUSTOM_CLAUDE_ALIAS = (
    "anthropic-aigw-109097105110.109111100101108115."
    "099108097117100101045115111110110101116045052045054"
)
GPT_CUSTOM_ALIAS = "anthropic-aigw-109097105110.109111100101108115.103112116045054045108117110097"


@pytest.fixture
def configured(monkeypatch, tmp_path):
    saved = {
        "workspace": WORKSPACE,
        "profile": "chosen",
        cowork_routing.ENABLED_STATE_KEY: True,
    }
    state.save_state(saved)
    directory = tmp_path / "native-profile/configLibrary"
    directory.mkdir(parents=True)
    monkeypatch.setattr(desktop, "claude_desktop_directory", lambda: directory)
    desktop.configure_claude_desktop(
        model_ids=[HAIKU, SONNET],
        base_url=WORKSPACE + "/ai-gateway/anthropic",
        helper_command=sys.executable,
        helper_args=["helper"],
    )
    config = cowork_routing.configuration(
        saved,
        {"inferenceModels": [{"name": HAIKU}, {"name": SONNET}]},
    )
    # Databricks authentication is external; the actual hook and router transport run below.
    monkeypatch.setattr(cowork_routing, "get_databricks_token", lambda *a: "test-token")
    return config


def spawn(**changes):
    payload = {
        "hook_event_name": "NativeRoute",
        "session_id": "session",
        "tool_use_id": "spawn-1",
        "tool_name": "Agent",
        "tool_input": {
            "subagent_type": "general-purpose",
            "description": "Read a file",
            "prompt": "Read report.txt and return its value.",
            "run_in_background": True,
            "model": "haiku",
        },
    }
    payload.update(changes)
    return payload


def transport(selected=SONNET, *, status=200, body=None):
    requests = []

    def open_request(request, **kwargs):
        requests.append((request, kwargs))
        if status != 200:
            import urllib.error

            raise urllib.error.HTTPError(request.full_url, status, "error", {}, None)
        response = (
            body
            if body is not None
            else {"route_selection": [{"route_option": {"model": selected, "harness": "claude"}}]}
        )
        response_obj = SimpleNamespace(status=200, read=lambda: json.dumps(response).encode())
        return _Response(response_obj)

    return open_request, requests


class _Response:
    def __init__(self, response):
        self.response = response

    def __enter__(self):
        return self.response

    def __exit__(self, *args):
        return False


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("tool", ["Agent", "Task"])
@pytest.mark.parametrize("selected", [HAIKU, SONNET])
def test_hook_routes_preserves_assignment_and_records_model(configured, selected, tool):
    payload = spawn(tool_name=tool)
    payload["display"] = {
        "phase": "selected",
        "route_origin": "tool-call",
        "display_guard": "server-review",
    }
    original = copy.deepcopy(payload)
    opener, requests = transport(
        body={
            "route_selection": [{"route_option": {"model": selected, "harness": "claude"}}],
            "rationale": "Clear task target.",
        }
    )
    with patch.object(routing.urllib.request, "urlopen", opener):
        output = cowork_routing.hook_output(payload, configured)

    assert output["model"] == selected
    assert output["rationale"] == "Clear task target."
    assert payload == original
    assert len(requests) == 1
    request, options = requests[0]
    body = json.loads(request.data)
    assert body["task"] == {"prompt": original["tool_input"]["prompt"]}
    assert body["route_options"] == [
        {"model": model, "harness": "claude"} for model in (HAIKU, SONNET)
    ]
    assert options["timeout"] == cowork_routing.ROUTE_TIMEOUT_SECONDS
    assert request.get_header("X-claude-code-session-id") == "session"
    records = session_log.read_decisions("cowork", "session")
    assert len(records) == 1
    assert records[0]["selected_model"] == selected
    assert records[0]["tool_use_id"] == "spawn-1"
    assert records[0]["rationale"] == output["rationale"]
    traces = session_log.read_records("cowork", "session", "cowork_display")
    assert len(traces) == 1
    assert {key: traces[0][key] for key in payload["display"]} == payload["display"]


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_routes_when_classifier_takes_longer_than_ten_seconds(configured):
    release_response = Event()

    # Only the external classifier is replaced; use a real delayed HTTP response.
    class Classifier(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            release_response.wait(11)
            body = json.dumps(
                {"route_selection": [{"route_option": {"model": SONNET, "harness": "claude"}}]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # A timed-out client can close the socket before teardown.

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Classifier)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        with TuiRequestRecorder(f"http://127.0.0.1:{server.server_port}") as recorder:
            configured["workspace"] = recorder.url
            saved = state.load_state()
            saved["workspace"] = recorder.url
            state.save_state(saved)
            payload = spawn()
            output = cowork_routing.hook_output(payload, configured)
            requests = recorder.requests_after(0)
            assert requests
            for request in requests:
                response = recorder.response_for(request)
                assert request.path.endswith("/routes:select")
                assert request.payload["task"]["prompt"] == payload["tool_input"]["prompt"]
                assert {option["model"] for option in request.payload["route_options"]} == {
                    HAIKU,
                    SONNET,
                }
                assert response.status_code == 200
                assert (
                    response.payload["route_selection"][0]["route_option"]["model"]
                    == output["model"]
                )
    finally:
        release_response.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert output["model"] == SONNET
    decision = session_log.read_decisions("cowork", "session")[0]
    assert decision["selected_model"] == SONNET
    assert decision["tool_use_id"] == payload["tool_use_id"]
    assert (
        decision["prompt"]["sha256"]
        == hashlib.sha256(requests[0].payload["task"]["prompt"].encode()).hexdigest()
    )


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("agent_type", ["Explore", "Plan", "foreign:custom"])
def test_preserves_specialized_agents_without_auth_or_routing(configured, agent_type, monkeypatch):
    payload = spawn()
    payload["tool_input"]["subagent_type"] = agent_type
    monkeypatch.setattr(
        cowork_routing, "get_databricks_token", lambda *a: pytest.fail("unexpected auth")
    )
    assert cowork_routing.hook_output(payload, configured) == {}


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("field", ["resume"])
def test_preserves_resumed_agents(configured, field, monkeypatch):
    payload = spawn()
    payload["tool_input"][field] = "existing-agent"
    monkeypatch.setattr(
        cowork_routing, "get_databricks_token", lambda *a: pytest.fail("unexpected auth")
    )
    assert cowork_routing.hook_output(payload, configured) == {}


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_off_immediately_stops_cached_hooks(configured, monkeypatch):
    saved = state.load_state()
    saved[cowork_routing.ENABLED_STATE_KEY] = False
    state.save_state(saved)
    monkeypatch.setattr(
        cowork_routing, "get_databricks_token", lambda *a: pytest.fail("unexpected auth")
    )
    assert cowork_routing.hook_output(spawn(), configured) == {}


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("task", ["", "  ", None, "gAAAAA" + "x" * 40])
def test_missing_plaintext_assignment_does_not_authenticate(configured, monkeypatch, task):
    payload = spawn()
    payload["tool_input"] = {"subagent_type": "general-purpose", "prompt": task}
    monkeypatch.setattr(
        cowork_routing, "get_databricks_token", lambda *a: pytest.fail("unexpected auth")
    )
    assert cowork_routing.hook_output(payload, configured) == {}


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("failure", ["http", "unoffered", "malformed"])
def test_router_failures_preserve_original_spawn(configured, failure):
    opener, _ = transport(
        selected="system.ai.gpt-5-6" if failure == "unoffered" else SONNET,
        status=503 if failure == "http" else 200,
        body={} if failure == "malformed" else None,
    )
    payload = spawn()
    original = copy.deepcopy(payload)
    with patch.object(routing.urllib.request, "urlopen", opener):
        output = cowork_routing.hook_output(payload, configured)
    assert set(output) == {"systemMessage"}
    assert "normal delegation" in output["systemMessage"]
    assert payload == original
    assert session_log.read_decisions("cowork", "session") == []


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize(
    "failure, diagnostic",
    [("timeout", "timed out"), ("http", "HTTP 403"), ("network", "could not be reached")],
)
def test_router_failure_reports_safe_reason_without_backend_contents(
    configured, caplog, failure, diagnostic
):
    private_detail = "private-backend-detail"
    if failure == "http":
        private_detail += " timeout"

    def unavailable(request, **kwargs):
        if failure == "timeout":
            raise TimeoutError(f"timed out: {private_detail}")
        if failure == "http":
            raise urllib.error.HTTPError(
                request.full_url, 403, "Forbidden", {}, io.BytesIO(private_detail.encode())
            )
        raise urllib.error.URLError(private_detail)

    with patch.object(routing.urllib.request, "urlopen", unavailable):
        output = cowork_routing.hook_output(spawn(), configured)
    assert set(output) == {"systemMessage"}
    assert diagnostic in output["systemMessage"]
    assert diagnostic in caplog.text
    assert private_detail not in json.dumps(output)
    assert private_detail not in caplog.text
    assert session_log.read_decisions("cowork", "session") == []


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("failure", ["auth", "verdict-write"])
def test_auth_failure_and_missing_config_fail_open(configured, tmp_path, monkeypatch, failure):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(configured))

    def unavailable(*args):
        raise RuntimeError("credentials unavailable")

    startup = {"hook_event_name": "SessionStart", "session_id": "session"}
    with monkeypatch.context() as failed:
        if failure == "auth":
            failed.setattr(cowork_routing, "get_databricks_token", unavailable)
        else:
            failed.setattr(config_io, "atomic_write_json", unavailable)
        assert cowork_routing.run_hook(startup, path, WORKSPACE) == {}
        assert cowork_routing.run_hook(spawn(), path, WORKSPACE) == {}
    with monkeypatch.context() as prompt:
        prompt.setattr(cowork_routing, "get_databricks_token", unavailable)
        for event in (
            {"hook_event_name": "UserPromptSubmit"},
            {"hook_event_name": "SessionStart", "source": "compact"},
        ):
            output = cowork_routing.run_hook({**event, "session_id": "session"}, path, WORKSPACE)
            assert (
                output["hookSpecificOutput"]["additionalContext"] == orchestrator.DISABLED_CONTEXT
            )
    opener, _ = transport()
    with patch.object(routing.urllib.request, "urlopen", opener):
        assert cowork_routing.run_hook(spawn(), path, WORKSPACE)["model"] == SONNET
    active = cowork_routing.run_hook(
        {"hook_event_name": "UserPromptSubmit", "session_id": "session"}, path, WORKSPACE
    )
    assert "Smart Router Orchestrator is on" in active["hookSpecificOutput"]["additionalContext"]
    assert cowork_routing.run_hook(spawn(), tmp_path / "missing.json", WORKSPACE) == {}
    assert cowork_routing.run_hook(spawn(), path, "https://other.example") == {}


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("mismatch", ["workspace", "workspace-id", "selection", "missing"])
def test_stale_workspace_plugin_does_not_authenticate_or_send_assignment(
    configured, tmp_path, monkeypatch, mismatch
):
    path = tmp_path / "retained-routing.json"
    if mismatch == "workspace-id":
        configured["workspace_id"] = "111"
        source = state.load_state()
        source["workspace_id"] = "111"
        state.save_state(source)
    path.write_text(json.dumps(configured))
    directory = desktop.claude_desktop_directory()
    if mismatch in {"workspace", "workspace-id"}:
        desktop.configure_claude_desktop(
            model_ids=[SONNET],
            base_url=(WORKSPACE if mismatch == "workspace-id" else "https://another.example")
            + "/ai-gateway/anthropic",
            helper_command=sys.executable,
            helper_args=["helper"],
            custom_headers=selector_headers("222") if mismatch == "workspace-id" else {},
        )
    elif mismatch == "selection":
        metadata = directory / desktop.META_FILENAME
        data = json.loads(metadata.read_text())
        data["appliedId"] = "another-profile"
        metadata.write_text(json.dumps(data))
    else:
        (directory / f"{desktop.PROFILE_ID}.json").unlink()

    def unexpected(*args, **kwargs):
        pytest.fail("A stale routing hook must not authenticate or send an assignment")

    monkeypatch.setattr(cowork_routing, "get_databricks_token", unexpected)
    monkeypatch.setattr(routing.urllib.request, "urlopen", unexpected)
    assert cowork_routing.run_hook(spawn(), path, WORKSPACE) == {}
    assert session_log.read_decisions("cowork", "session") == []


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_session_toggles_preserve_other_sessions_and_workspace(configured, monkeypatch):
    control = {"hook_event_name": "NativeControl", "session_id": "session"}
    prompt = {"hook_event_name": "UserPromptSubmit", "session_id": "session"}
    validations = []

    def validate(*args, **kwargs):
        validations.append(args)
        return {"is_supported": True}, None

    monkeypatch.setattr(route_validation, "_http_post_json", validate)
    opener, requests = transport()
    with patch.object(routing.urllib.request, "urlopen", opener):
        assert cowork_routing.hook_output(spawn(), configured)["model"] == SONNET
        assert (
            cowork_routing.hook_output({**control, "action": "off"}, configured)["enabled"] is False
        )
        requests.clear()
        assert cowork_routing.hook_output(spawn(tool_use_id="off"), configured) == {}
        assert not requests
        for event in (prompt, {**prompt, "hook_event_name": "SessionStart", "source": "compact"}):
            assert (
                cowork_routing.hook_output(event, configured)["hookSpecificOutput"][
                    "additionalContext"
                ]
                == orchestrator.DISABLED_CONTEXT
            )
        assert (
            cowork_routing.hook_output({**control, "session_id": "another"}, configured)["enabled"]
            is True
        )
        enabled = cowork_routing.hook_output({**control, "action": "on"}, configured)
        assert enabled["enabled"] is True
        assert json.loads(Path(enabled["controls_path"]).read_text()) == {
            "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1"
        }
        assert (
            cowork_routing.hook_output(spawn(tool_use_id="back-on"), configured)["model"] == SONNET
        )
        assert (
            "Smart Router Orchestrator is on"
            in cowork_routing.hook_output(prompt, configured)["hookSpecificOutput"][
                "additionalContext"
            ]
        )
    assert len(validations) == 2
    assert state.load_state()[cowork_routing.ENABLED_STATE_KEY] is True
    assert {row["tool_use_id"] for row in session_log.read_decisions("cowork", "session")} == {
        "spawn-1",
        "back-on",
    }


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_off_needs_no_auth_and_failed_on_stays_disabled(configured, monkeypatch):
    control = {"hook_event_name": "NativeControl", "session_id": "session"}
    monkeypatch.setattr(
        cowork_routing, "get_databricks_token", lambda *a: pytest.fail("off must not authenticate")
    )
    assert cowork_routing.hook_output({**control, "action": "off"}, configured)["enabled"] is False
    assert cowork_routing.hook_output(control, configured)["enabled"] is False
    assert (
        cowork_routing.hook_output({**control, "agent_id": "child", "action": "on"}, configured)
        == {}
    )
    monkeypatch.setattr(cowork_routing, "get_databricks_token", lambda *a: "token")
    monkeypatch.setattr(
        route_validation, "_http_post_json", lambda *a, **k: ({"is_supported": False}, None)
    )
    assert cowork_routing.hook_output({**control, "action": "on"}, configured)["enabled"] is False
    status = cowork_routing.hook_output(control, configured)
    assert status["enabled"] is False
    assert (
        json.loads(Path(status["controls_path"]).read_text())["ENABLE_SMART_ROUTING_SUBAGENT_ONLY"]
        == "0"
    )


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_cowork_logs_list_and_detail_remain_readable_after_off(configured, monkeypatch, tmp_path):
    assignment = (
        "Read report.txt and return its value. "
        + "Preserve all arithmetic context. " * 12
        + "\nFinally, explain why multiplication precedes addition."
    )
    payload = spawn()
    payload["tool_input"]["prompt"] = assignment
    opener, _ = transport()
    with patch.object(routing.urllib.request, "urlopen", opener):
        cowork_routing.hook_output(payload, configured)
    control = {"hook_event_name": "NativeControl", "session_id": "session", "action": "off"}
    cowork_routing.hook_output(control, configured)
    plugin = tmp_path / "plugin"
    cowork_routing.write_plugin(plugin, configured, None)
    command = json.loads((plugin / "hooks/cowork-display.json").read_text())["logsCommand"]
    for module in (db, cli, cowork_routing):
        monkeypatch.setattr(
            module, "get_databricks_token", lambda *a: pytest.fail("logs must not authenticate")
        )
    runner = CliRunner()
    args = [
        *command[command.index("smart-router-logs") :],
        "--session",
        "session",
        "--format",
        "markdown",
    ]
    listing = runner.invoke(cli.app, args)
    assert listing.exit_code == 0, listing.output
    assert "claude-sonnet-4-6" in listing.output
    assert "Read report.txt" in listing.output
    assert "…" in listing.output
    assert "Finally, explain" not in listing.output
    assert any(
        line.startswith("|") and "Read report.txt" in line and "claude-sonnet-4-6" in line
        for line in listing.output.splitlines()
    )
    row = session_log.read_decisions("cowork", "session")[0]
    detail = runner.invoke(cli.app, [*args, "--decision", row["decision_id"][:8]])
    assert detail.exit_code == 0, detail.output
    assert "claude-sonnet-4-6" in detail.output
    assert "| Prompt preview |" in detail.output
    assert row["prompt"]["preview"] in detail.output
    assert "Finally, explain" not in detail.output
    assert "| Rationale |" in detail.output
    empty = runner.invoke(
        cli.app, [*args[:3], "--session", "other-session", "--format", "markdown"]
    )
    assert empty.exit_code == 0, empty.output
    assert "No routed subagents" in empty.output


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize(
    "contents",
    [
        "{broken",
        "null",
        "[]",
        "{}",
        '{"ENABLE_SMART_ROUTING_SUBAGENT_ONLY":"yes"}',
        '{"ENABLE_SMART_ROUTING_SUBAGENT_ONLY":true}',
        "unreadable",
    ],
)
def test_invalid_session_controls_disable_routing_until_explicit_on(
    configured, monkeypatch, contents
):
    control = {"hook_event_name": "NativeControl", "session_id": "session"}
    assert cowork_routing.hook_output(
        {"hook_event_name": "SessionStart", "session_id": "session"}, configured
    )
    controls = Path(cowork_routing.hook_output(control, configured)["controls_path"])
    controls.write_text(contents)
    read_text = Path.read_text

    def read_controls(path, *args, **kwargs):
        if path == controls and contents == "unreadable":
            raise PermissionError("Controls are unreadable")
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as guarded:
        guarded.setattr(Path, "read_text", read_controls)
        assert cowork_routing.hook_output(control, configured)["enabled"] is False
        opener, requests = transport()
        with patch.object(routing.urllib.request, "urlopen", opener):
            assert cowork_routing.hook_output(spawn(), configured) == {}
        assert not requests
        prompt = {"hook_event_name": "UserPromptSubmit", "session_id": "session"}
        assert (
            cowork_routing.hook_output(prompt, configured)["hookSpecificOutput"][
                "additionalContext"
            ]
            == orchestrator.DISABLED_CONTEXT
        )

    assert cowork_routing.hook_output({**control, "action": "on"}, configured)["enabled"] is True
    opener, requests = transport()
    with patch.object(routing.urllib.request, "urlopen", opener):
        assert cowork_routing.hook_output(spawn(), configured)["model"] == SONNET
    assert requests


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_cli_off_wins_over_delayed_status_initialization(cowork_cli, monkeypatch):
    runner, root, _ = cowork_cli
    assert runner.invoke(cli.app, ["cowork-smart-routing", "on"]).exit_code == 0
    config = json.loads((root / cowork_routing.CONFIG_FILENAME).read_text())
    control = {"hook_event_name": "NativeControl", "session_id": "session"}
    controls = cowork_routing._controls_path(config, control)
    writing_status = Event()
    release_status = Event()
    disable_waiting_or_finished = Event()
    results = {}
    write = config_io.atomic_write_json
    acquire = claude_config.acquire_exclusive_file_lock
    clear = cowork_routing.clear_session_cache

    # Pause the real status write at the storage boundary while the CLI disables routing.
    def delayed_write(path, payload, **kwargs):
        if path == controls and current_thread().name == "status":
            writing_status.set()
            assert release_status.wait(5)
        return write(path, payload, **kwargs)

    def observe_acquire(handle, **kwargs):
        if current_thread().name == "disable":
            disable_waiting_or_finished.set()
        return acquire(handle, **kwargs)

    def observe_clear(*args, **kwargs):
        clear(*args, **kwargs)
        disable_waiting_or_finished.set()

    monkeypatch.setattr(config_io, "atomic_write_json", delayed_write)
    monkeypatch.setattr(claude_config, "acquire_exclusive_file_lock", observe_acquire)
    monkeypatch.setattr(cowork_routing, "clear_session_cache", observe_clear)
    status = Thread(
        name="status",
        target=lambda: results.update(status=cowork_routing.hook_output(control, config)),
    )
    disable = Thread(
        name="disable",
        target=lambda: results.update(
            disable=runner.invoke(cli.app, ["cowork-smart-routing", "off"])
        ),
    )
    status.start()
    try:
        assert writing_status.wait(5)
        disable.start()
        assert disable_waiting_or_finished.wait(5)
    finally:
        release_status.set()
        status.join(10)
        if disable.ident is not None:
            disable.join(10)
    assert not status.is_alive() and not disable.is_alive()
    assert results["disable"].exit_code == 0, results["disable"].output
    assert state.load_state()[cowork_routing.ENABLED_STATE_KEY] is False
    assert cowork_routing.hook_output(control, config)["enabled"] is False
    assert json.loads(controls.read_text())["ENABLE_SMART_ROUTING_SUBAGENT_ONLY"] == "0"
    opener, requests = transport()
    with patch.object(routing.urllib.request, "urlopen", opener):
        assert cowork_routing.hook_output(spawn(), config) == {}
    assert not requests


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize(
    "response, reason", [({"is_supported": False}, None), (None, "route validation timed out")]
)
def test_session_validation_disables_unsupported_models(configured, monkeypatch, response, reason):
    monkeypatch.setattr(
        route_validation,
        "_http_post_json",
        lambda *a, **k: (response, reason),
    )
    startup = {"hook_event_name": "SessionStart", "session_id": "session"}
    assert "systemMessage" in cowork_routing.hook_output(startup, configured)
    # The cached disabled verdict persists for the session.
    monkeypatch.setattr(
        route_validation, "_http_post_json", lambda *a, **k: pytest.fail("validated twice")
    )
    assert cowork_routing.hook_output(spawn(), configured) == {}
    monkeypatch.setattr(
        route_validation, "_http_post_json", lambda *a, **k: ({"is_supported": True}, None)
    )
    cowork_routing.hook_output({**startup, "session_id": "another-session"}, configured)
    monkeypatch.setattr(
        route_validation, "_http_post_json", lambda *a, **k: pytest.fail("unexpected validation")
    )
    monkeypatch.setattr(
        cowork_routing,
        "get_databricks_token",
        lambda *a: pytest.fail("prompt hooks must not authenticate"),
    )
    for event in (
        {"hook_event_name": "UserPromptSubmit", "prompt": "Fix it"},
        {"hook_event_name": "SessionStart", "source": "compact"},
    ):
        disabled = cowork_routing.hook_output({**event, "session_id": "session"}, configured)
        assert disabled["hookSpecificOutput"] == {
            "hookEventName": event["hook_event_name"],
            "additionalContext": orchestrator.DISABLED_CONTEXT,
        }
        active = cowork_routing.hook_output({**event, "session_id": "another-session"}, configured)
        assert (
            "Smart Router Orchestrator is on" in active["hookSpecificOutput"]["additionalContext"]
        )
    assert state.load_state()[cowork_routing.ENABLED_STATE_KEY] is True


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_routes_with_provider_schema_and_workspace_context(configured):
    configured["workspace_id"] = "111"
    saved = state.load_state()
    saved["workspace_id"] = "111"
    state.save_state(saved)
    activate_state(saved)
    configured["headers"] = {
        MODEL_PROVIDER_SERVICE_HEADER: "main.models.provider",
        MODEL_SERVICE_PARENT_SCHEMA_HEADER: "main.models",
    }
    opener, requests = transport()
    with patch.object(routing.urllib.request, "urlopen", opener):
        assert cowork_routing.hook_output(spawn(), configured)
    request = requests[0][0]
    assert request.get_header(MODEL_PROVIDER_SERVICE_HEADER.capitalize()) == "main.models.provider"
    assert request.get_header(MODEL_SERVICE_PARENT_SCHEMA_HEADER.capitalize()) == "main.models"
    assert request.get_header("X-databricks-workspace-id") == "111"


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_config_uses_profile_models_without_persisting_auth(configured):
    saved = state.load_state()
    alias = "anthropic-aigw-77df06ea-system.ai.claude-sonnet-4-6"
    glm_alias = "anthropic-aigw-77df06ea-system.ai.glm-5-3-flash"
    profile = {
        "inferenceModels": [
            {"name": SONNET},
            {"name": alias, "labelOverride": "Team Sonnet"},
            {"name": glm_alias},
            {"name": HAIKU},
            {"name": SONNET},
        ],
        "inferenceCustomHeaders": {
            MODEL_PROVIDER_SERVICE_HEADER: "main.models.provider",
            "Authorization": "private-value",
        },
    }
    config = cowork_routing.configuration(saved, profile)
    assert config["models"] == [SONNET, alias, glm_alias, HAIKU]
    assert config["model_display_names"] == {alias: "Team Sonnet"}
    assert config["headers"] == {MODEL_PROVIDER_SERVICE_HEADER: "main.models.provider"}
    assert "private-value" not in json.dumps(config)
    opener, requests = transport(alias)
    with patch.object(routing.urllib.request, "urlopen", opener):
        result = cowork_routing.hook_output(spawn(), config)
    assert result["model"] == alias
    assert result["display_model"] == "Team Sonnet"
    assert {option["model"] for option in json.loads(requests[0][0].data)["route_options"]} == {
        SONNET,
        alias,
        glm_alias,
        HAIKU,
    }
    glm_opener, _ = transport(glm_alias)
    with patch.object(routing.urllib.request, "urlopen", glm_opener):
        glm_result = cowork_routing.hook_output(spawn(), config)
    assert glm_result["model"] == glm_alias
    assert glm_result["display_model"] == "system.ai.glm-5-3-flash"


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_config_routes_non_claude_profile_without_claude_models(configured):
    saved = state.load_state()
    gpt_alias = routing.claude_desktop_model_id("system.ai.gpt-6-luna")
    profile = {
        "inferenceModels": [
            {"name": "anthropic-aigw-77df06ea-system.ai.glm-5-3-flash"},
            {"name": gpt_alias, "labelOverride": "GPT 6 Luna"},
        ]
    }
    config = cowork_routing.configuration(saved, profile)
    assert config["models"] == [
        "anthropic-aigw-77df06ea-system.ai.glm-5-3-flash",
        gpt_alias,
    ]
    opener, requests = transport(gpt_alias)
    with patch.object(routing.urllib.request, "urlopen", opener):
        result = cowork_routing.hook_output(spawn(), config)
    assert result["model"] == gpt_alias
    assert result["display_model"] == "GPT 6 Luna"
    assert [option["model"] for option in json.loads(requests[0][0].data)["route_options"]] == [
        "anthropic-aigw-77df06ea-system.ai.glm-5-3-flash",
        gpt_alias,
    ]


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("source", ["static", "schema"])
@pytest.mark.parametrize("include_hosted", [False, True], ids=["custom-only", "mixed"])
def test_generated_custom_profile_routes_all_profile_models(
    cowork_cli, monkeypatch, source, include_hosted
):
    _, _, profile_path = cowork_cli
    models = [CUSTOM_CLAUDE, "main.models.gpt-6-luna"]
    if include_hosted:
        models.append(SONNET)
    saved = state.load_state()
    saved[cowork_routing.ENABLED_STATE_KEY] = True
    if source == "static":
        saved["claude_static_models"] = models
    else:
        saved["model_locations"] = {"claude": "main.models"}
    state.save_state(saved)
    # Discovery and authentication are external; profile generation and routing stay real.
    monkeypatch.setattr(desktop_setup, "get_databricks_token", lambda *args: "test-token")
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: db.AnthropicModelCatalog(
            model_ids=[
                CUSTOM_CLAUDE,
                "anthropic-aigw-12345678-main.models.gpt-6-luna",
                *([SONNET] if include_hosted else []),
            ],
            model_id_to_display_name={},
        ),
    )
    desktop.configure_claude_desktop(
        **desktop_setup.resolve_gateway_profile(saved),
        helper_command=sys.executable,
        helper_args=["helper"],
    )
    profile = json.loads(profile_path.read_text())
    assert profile["inferenceModels"][0]["name"] == CUSTOM_CLAUDE_ALIAS
    config = cowork_routing.configuration(saved, profile)
    expected = [CUSTOM_CLAUDE_ALIAS, GPT_CUSTOM_ALIAS, *([SONNET] if include_hosted else [])]
    assert config["models"] == expected
    opener, requests = transport(GPT_CUSTOM_ALIAS)
    with patch.object(routing.urllib.request, "urlopen", opener):
        result = cowork_routing.hook_output(spawn(), config)
    assert result["model"] == GPT_CUSTOM_ALIAS
    assert result["display_model"] == "main.models.gpt-6-luna"
    assert json.loads(requests[0][0].data)["route_options"] == [
        {"model": model, "harness": "claude"} for model in expected
    ]


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.usefixtures("isolated_databricks_bearer")
def test_pat_profile_is_resolved_as_a_profile_not_used_as_bearer(configured, monkeypatch):
    configured["use_pat"] = True
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)

    def read_profile(profile):
        assert profile == "chosen"
        return "fixture-pat"

    # Only credential storage is external. Keep the real PAT environment helper in the path.
    monkeypatch.setattr(db, "resolve_pat_token", read_profile)
    monkeypatch.setattr(
        cowork_routing, "get_databricks_token", lambda *a: os.environ["DATABRICKS_BEARER"]
    )
    opener, requests = transport()
    with patch.object(routing.urllib.request, "urlopen", opener):
        assert cowork_routing.hook_output(spawn(), configured)
    assert requests[0][0].get_header("Authorization") == "Bearer fixture-pat"


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("enabled", [False, True])
def test_validation_eviction_preserves_explicit_session_controls(configured, monkeypatch, enabled):
    monkeypatch.setattr(cowork_routing, "MAX_VALIDATION_SESSIONS", 2)
    control = {"hook_event_name": "NativeControl", "session_id": "open-task"}
    assert cowork_routing.hook_output(
        {"hook_event_name": "SessionStart", "session_id": "open-task"}, configured
    )
    result = cowork_routing.hook_output(
        {**control, "action": "on" if enabled else "off"}, configured
    )
    controls = Path(result["controls_path"])
    verdict = cowork_routing._validation_path(configured, control)
    older = controls.stat().st_mtime - 1
    for path in (controls, verdict):
        os.utime(path, (older, older))

    for index in range(4):
        assert cowork_routing.hook_output(
            {"hook_event_name": "SessionStart", "session_id": f"new-task-{index}"}, configured
        )

    assert not verdict.exists()
    assert controls.is_file()
    assert cowork_routing.hook_output(control, configured)["enabled"] is enabled
    assert json.loads(controls.read_text()) == {
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1" if enabled else "0"
    }
    opener, requests = transport()
    with patch.object(routing.urllib.request, "urlopen", opener):
        result = cowork_routing.hook_output(spawn(session_id="open-task"), configured)
    assert bool(requests) is enabled
    assert result.get("model") == (SONNET if enabled else None)


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_validation_cache_is_bounded_and_workspace_cleanup_is_scoped(configured, monkeypatch):
    monkeypatch.setattr(cowork_routing, "MAX_VALIDATION_SESSIONS", 2)
    for index in range(4):
        payload = {"hook_event_name": "SessionStart", "session_id": f"session-{index}"}
        assert cowork_routing.hook_output(payload, configured)
    root = config_io.APP_DIR / "cowork-routing-sessions"
    assert len(list(root.glob("*/*.json"))) == 2
    other = root / "other-workspace" / "verdict.json"
    config_io.atomic_write_json(other, {"routing_disabled": False})
    cowork_routing.clear_session_cache(WORKSPACE)
    assert list(root.glob("*/*.json")) == [other]
    cowork_routing.clear_session_cache()
    assert not root.exists()


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_plugin_keeps_connector_hooks(configured, tmp_path):
    hooks = {"hooks": {"SessionStart": [{"hooks": [{"command": "connector"}]}]}}
    cowork._write_marketplace(
        tmp_path, tmp_path / "plugins/ug", [], [], hooks, routing_config=configured
    )
    root = tmp_path / "plugins/ug"
    generated = json.loads((root / "hooks/hooks.json").read_text())
    assert generated["hooks"]["SessionStart"][0] == hooks["hooks"]["SessionStart"][0]
    assert generated["modules"] == ["./cowork-display.ts"]
    native = json.loads((root / "hooks/cowork-display.json").read_text())
    assert native["routeCommand"] == cowork_routing.hook_argv(WORKSPACE)
    assert native["logsCommand"] == [
        sys.executable,
        "-m",
        "ucode.cli",
        "smart-router-logs",
        "--harness",
        "cowork",
    ]
    assert json.loads((root / cowork_routing.CONFIG_FILENAME).read_text())["models"] == [
        HAIKU,
        SONNET,
    ]
    # Reconfiguration without routing removes every generated routing artifact.
    cowork._write_marketplace(tmp_path, root, [], [], None)
    assert not (root / "agents").exists()
    assert not (root / cowork_routing.CONFIG_FILENAME).exists()


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_windows_hooks_use_bash_quoting(configured, tmp_path, monkeypatch):
    monkeypatch.setattr(cowork_routing.sys, "executable", r"C:\a\_temp\runtime\python.exe")
    cowork_routing.write_plugin(tmp_path, configured, None)
    generated = json.loads((tmp_path / "hooks/hooks.json").read_text())
    argv = shlex.split(generated["hooks"]["SessionStart"][0]["hooks"][0]["command"])
    assert argv[:3] == ["C:/a/_temp/runtime/python.exe", "-m", "ucode.cli"]
    assert argv[argv.index("--config") + 1] == "${CLAUDE_PLUGIN_ROOT}/cowork-routing.json"
    connector = cowork._connector_hooks(
        {
            "mcpServers": {
                "example": {
                    "command": r"C:\a\_temp\runtime\ug.exe",
                    "args": ["--url", "https://workspace.example/mcp"],
                }
            }
        },
        WORKSPACE,
        "chosen",
        use_pat=True,
    )
    command = connector["hooks"]["SessionStart"][0]["hooks"][0]["command"]
    assert shlex.split(command)[0] == "C:/a/_temp/runtime/ug.exe"


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("status", [200, 503])
def test_off_during_classifier_request_preserves_original_spawn(configured, status):
    opener, _ = transport(status=status)

    def disable_then_respond(*args, **kwargs):
        saved = state.load_state()
        saved[cowork_routing.ENABLED_STATE_KEY] = False
        state.save_state(saved)
        return opener(*args, **kwargs)

    with patch.object(routing.urllib.request, "urlopen", disable_then_respond):
        assert cowork_routing.hook_output(spawn(), configured) == {}
    assert session_log.read_decisions("cowork", "session") == []


@pytest.fixture
def cowork_cli(configured, tmp_path, monkeypatch):
    directory = tmp_path / "desktop/configLibrary"
    directory.mkdir(parents=True)
    monkeypatch.setattr(desktop, "claude_desktop_directory", lambda: directory)
    desktop.configure_claude_desktop(
        model_ids=[HAIKU, SONNET],
        base_url=WORKSPACE + "/ai-gateway/anthropic",
        helper_command="/absolute/python",
        helper_args=["helper"],
    )
    account = tmp_path / "desktop/local-agent-mode-sessions/account/org"
    account.mkdir(parents=True)
    monkeypatch.setattr(cowork, "_cowork_sessions_root_exists", lambda: True)
    monkeypatch.setattr(cowork, "discover_cowork_root", lambda: account)
    monkeypatch.setattr(cowork, "_install_plugin", lambda *args: None)
    monkeypatch.setattr(cli, "load_managed_mcp_servers", lambda *args: [])
    monkeypatch.setattr(cowork, "_workspace_skill_records", lambda *args: [])
    saved = state.load_state()
    saved[cowork_routing.ENABLED_STATE_KEY] = False
    state.save_state(saved)
    root = config_io.APP_DIR / cowork.MARKETPLACE_DIRECTORY_NAME / "plugins/ug"
    return (
        CliRunner(),
        root,
        next(path for path in directory.glob("*.json") if path.stem != "_meta"),
    )


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize(
    "models",
    [[SONNET], [HAIKU, SONNET], [CUSTOM_CLAUDE_ALIAS], [CUSTOM_CLAUDE_ALIAS, SONNET]],
    ids=["single-model", "multiple-models", "custom-only", "mixed-custom-hosted"],
)
def test_cli_controls_without_workspace_skills_or_connectors(cowork_cli, monkeypatch, models):
    runner, root, profile = cowork_cli
    data = json.loads(profile.read_text())
    data["inferenceModels"] = [{"name": model} for model in models]
    profile.write_text(json.dumps(data))

    def unavailable(*args, **kwargs):
        pytest.fail("CLI controls must leave routing authentication and validation to Desktop")

    monkeypatch.setattr(cowork_routing, "get_databricks_token", unavailable)
    monkeypatch.setattr(route_validation, "_http_post_json", unavailable)
    for _ in range(2):
        enabled = runner.invoke(cli.app, ["cowork-smart-routing", "on"])
        assert enabled.exit_code == 0, enabled.output
        assert state.load_state()[cowork_routing.ENABLED_STATE_KEY] is True
        assert json.loads((root / cowork_routing.CONFIG_FILENAME).read_text())["models"] == models
        agents = {path.stem for path in (root / "agents").glob("*.md")}
        assert agents == set(orchestrator.role_names())
        assert "UserPromptSubmit" in json.loads((root / "hooks/hooks.json").read_text())["hooks"]
    result = runner.invoke(cli.app, ["cowork-smart-routing", "status"])
    assert result.exit_code == 0, result.output
    assert "Smart Routing is on" in result.output
    assert "Smart Router Orchestrator on" in result.output
    assert state.load_state()[cowork_routing.ENABLED_STATE_KEY] is True
    assert (root / cowork_routing.CONFIG_FILENAME).is_file()
    result = runner.invoke(cli.app, ["cowork-smart-routing", "off"])
    assert result.exit_code == 0, result.output
    assert state.load_state()[cowork_routing.ENABLED_STATE_KEY] is False
    assert not (root / cowork_routing.CONFIG_FILENAME).exists()
    assert not (root / "agents").exists()


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_managed_routing_defaults_and_explicit_workspace_controls(cowork_cli):
    runner, root, _ = cowork_cli
    saved = state.load_state()
    saved.pop(cowork_routing.ENABLED_STATE_KEY)
    state.save_state(saved)

    def publish(enabled, *, workspace=WORKSPACE, agent="CODING_AGENT_CLAUDE_CODE"):
        managed_config.save_managed_state(
            workspace,
            {
                "enabled_agents": [
                    {"agent": agent, "config": {"smart_routing": {"enabled": enabled}}}
                ]
            },
        )

    assert not cowork.configure_cowork(saved, [])
    for workspace, agent in (
        (WORKSPACE, "CODING_AGENT_CODEX"),
        ("https://another.example", "CODING_AGENT_CLAUDE_CODE"),
    ):
        publish(True, workspace=workspace, agent=agent)
        assert not cowork.configure_cowork(saved, [])

    publish(True)
    assert cowork.configure_cowork(saved, [])
    config = json.loads((root / cowork_routing.CONFIG_FILENAME).read_text())
    assert config["models"] == [HAIKU, SONNET]
    assert {path.stem for path in (root / "agents").glob("*.md")} == set(orchestrator.role_names())
    status = runner.invoke(cli.app, ["cowork-smart-routing", "status"])
    assert status.exit_code == 0, status.output
    assert "Smart Routing is on" in status.output
    assert cowork_routing.ENABLED_STATE_KEY not in state.load_state()
    opener, _ = transport()
    with patch.object(routing.urllib.request, "urlopen", opener):
        assert cowork_routing.hook_output(spawn(), config)["model"] == SONNET

    publish(False)
    assert cowork.configure_cowork(saved, [])
    assert not (root / cowork_routing.CONFIG_FILENAME).exists()
    assert cowork_routing.hook_output(spawn(tool_use_id="managed-off"), config) == {}

    publish(True)
    disabled = runner.invoke(cli.app, ["cowork-smart-routing", "off"])
    assert disabled.exit_code == 0, disabled.output
    assert cowork.configure_cowork(state.load_state(), [])
    assert not (root / cowork_routing.CONFIG_FILENAME).exists()
    assert cowork_routing.hook_output(spawn(tool_use_id="explicit-off"), config) == {}

    enabled = runner.invoke(cli.app, ["cowork-smart-routing", "on"])
    assert enabled.exit_code == 0, enabled.output
    publish(False)
    assert cowork.configure_cowork(state.load_state(), [])
    assert (root / cowork_routing.CONFIG_FILENAME).exists()
    assert state.load_state()[cowork_routing.ENABLED_STATE_KEY] is True


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize(
    ("source_override", "destination_override"),
    [(False, None), (True, False)],
    ids=["off-to-managed-on", "on-to-explicit-off"],
)
@pytest.mark.parametrize("shared_host", [False, True], ids=["different-hosts", "shared-host"])
def test_configure_switch_keeps_workspace_routing_preferences(
    cowork_cli, source_override, destination_override, shared_host
):
    runner, _, _ = cowork_cli
    key = cowork_routing.ENABLED_STATE_KEY
    source = {"workspace": WORKSPACE, "profile": "source", key: source_override}
    destination = {
        "workspace": WORKSPACE if shared_host else "https://another.example",
        "profile": "destination",
    }
    if shared_host:
        source["workspace_id"] = "111"
        destination["workspace_id"] = "222"
    if destination_override is not None:
        destination[key] = destination_override
    source_key = workspace_key(source["workspace"], source.get("workspace_id"))
    destination_key = workspace_key(destination["workspace"], destination.get("workspace_id"))
    state.save_state(destination)
    state.save_state(source)
    managed_config.save_managed_state(
        destination_key,
        {
            "enabled_agents": [
                {
                    "agent": "CODING_AGENT_CLAUDE_CODE",
                    "config": {"smart_routing": {"enabled": True}},
                }
            ]
        },
    )

    for target_key, target, expected in (
        (destination_key, destination, destination_override is not False),
        (source_key, source, source_override),
        (destination_key, destination, destination_override is not False),
    ):
        configured = cli.configure_shared_state(
            target_key, profile=target["profile"], tools=["claude"], skip_preflight=True
        )
        assert configured.get(key) is target.get(key)
        assert (key in configured) is (key in target)
        assert cowork_routing.is_enabled(configured) is expected
        status = runner.invoke(cli.app, ["cowork-smart-routing", "status"])
        assert status.exit_code == 0, status.output
        assert f"Smart Routing is {'on' if expected else 'off'}" in status.output
        workspaces = state.load_full_state()["workspaces"]
        assert workspaces[source_key][key] is source_override
        assert workspaces[destination_key].get(key) is destination_override
        assert (key in workspaces[destination_key]) is (destination_override is not None)


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize(
    ("models", "kept_non_claude"),
    [
        (
            [f"system.ai.claude-sonnet-{i}" for i in range(routing.MAX_ROUTE_OPTIONS + 1)],
            [],
        ),
        (
            [
                *[f"system.ai.claude-sonnet-{i}" for i in range(routing.MAX_ROUTE_OPTIONS - 1)],
                "anthropic-aigw-77df06ea-system.ai.glm-5-3-flash",
                routing.claude_desktop_model_id("system.ai.gpt-6-luna"),
            ],
            ["anthropic-aigw-77df06ea-system.ai.glm-5-3-flash"],
        ),
    ],
    ids=["claude-only", "mixed-family"],
)
def test_oversized_routing_inventory_keeps_workspace_skill_sync(
    configured, tmp_path, monkeypatch, models, kept_non_claude
):
    directory = tmp_path / "desktop/configLibrary"
    directory.mkdir(parents=True)
    monkeypatch.setattr(desktop, "claude_desktop_directory", lambda: directory)
    desktop.configure_claude_desktop(
        model_ids=models,
        base_url=WORKSPACE + "/ai-gateway/anthropic",
        helper_command="/absolute/python",
        helper_args=["helper"],
    )
    account = tmp_path / "desktop/account"
    account.mkdir()
    monkeypatch.setattr(cowork, "_cowork_sessions_root_exists", lambda: True)
    monkeypatch.setattr(cowork, "discover_cowork_root", lambda: account)
    monkeypatch.setattr(cowork, "_install_plugin", lambda *a: None)
    skill = tmp_path / ".claude/skills/review"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("Preserved workspace skill")
    monkeypatch.setattr(
        cowork,
        "_workspace_skill_records",
        lambda *a: [{"bundle_name": "review", "dirs": [str(skill)]}],
    )
    assert cowork.configure_cowork(state.load_state(), [])
    root = config_io.APP_DIR / cowork.MARKETPLACE_DIRECTORY_NAME / "plugins/ug"
    assert (root / "skills/review/SKILL.md").read_text() == "Preserved workspace skill"
    config = json.loads((root / cowork_routing.CONFIG_FILENAME).read_text())
    assert len(config["models"]) == routing.MAX_ROUTE_OPTIONS
    assert set(config["models"]) <= set(models)
    # The highest-versioned Claude family member is preferred over later profile entries.
    highest_sonnet = max(
        (model for model in models if model.startswith("system.ai.claude-sonnet-")),
        key=lambda model: int(model.rsplit("-", 1)[1]),
    )
    assert config["models"][0] == highest_sonnet
    assert set(kept_non_claude) <= set(config["models"])


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_empty_routing_inventory_disables_routing(configured):
    profile = {"inferenceModels": [{"name": ""}, {"label": "not a model"}]}
    with pytest.raises(RuntimeError, match="Cowork routing needs at least one model"):
        cowork_routing.configuration(state.load_state(), profile)


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_routing_inventory_at_the_candidate_limit_routes_mixed_families(configured):
    glm_alias = "anthropic-aigw-77df06ea-system.ai.glm-5-3-flash"
    gpt_alias = routing.claude_desktop_model_id("system.ai.gpt-6-luna")
    profile = {
        "inferenceModels": [
            *[
                {"name": f"system.ai.claude-sonnet-{i}"}
                for i in range(routing.MAX_ROUTE_OPTIONS - 2)
            ],
            {"name": glm_alias},
            {"name": gpt_alias},
        ]
    }
    config = cowork_routing.configuration(state.load_state(), profile)
    assert len(config["models"]) == routing.MAX_ROUTE_OPTIONS
    assert glm_alias in config["models"] and gpt_alias in config["models"]
    opener, requests = transport(glm_alias)
    with patch.object(routing.urllib.request, "urlopen", opener):
        result = cowork_routing.hook_output(spawn(), config)
    assert result["model"] == glm_alias
    assert len(json.loads(requests[0][0].data)["route_options"]) == routing.MAX_ROUTE_OPTIONS


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_hook_cli_outputs_only_json_on_invalid_input(tmp_path):
    result = CliRunner().invoke(
        cli.app,
        ["cowork-router-hook", "--host", WORKSPACE, "--config", str(tmp_path / "missing")],
        input="{}",
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {}


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_hook_cli_preserves_utf8_assignment_on_windows(configured, tmp_path, monkeypatch, capsys):
    payload = spawn()
    assignment = "Read résumé.txt — return 日本語 and 🐈 verbatim."
    payload["tool_input"]["prompt"] = assignment
    path = tmp_path / "config.json"
    path.write_text(json.dumps(configured), encoding="utf-8")
    windows_stdin = io.TextIOWrapper(
        io.BytesIO(json.dumps(payload, ensure_ascii=False).encode("utf-8")), encoding="cp1252"
    )
    monkeypatch.setattr(sys, "stdin", windows_stdin)
    opener, requests = transport()
    with patch.object(routing.urllib.request, "urlopen", opener):
        cli.cowork_router_hook_cmd(path, WORKSPACE, None)

    output = json.loads(capsys.readouterr().out)
    assert output["model"] == SONNET
    assert json.loads(requests[0][0].data)["task"]["prompt"] == assignment
    decision = session_log.read_decisions("cowork", "session")[0]
    assert decision["prompt"]["sha256"] == hashlib.sha256(assignment.encode("utf-8")).hexdigest()


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_native_display_trace_is_local_and_excludes_sensitive_fields(configured, monkeypatch):
    def no_auth(*args):
        pytest.fail("Display diagnostics must not authenticate or call the router")

    monkeypatch.setattr(cowork_routing, "get_databricks_token", no_auth)
    payload = {
        "hook_event_name": "NativeDisplay",
        "session_id": "session",
        "tool_use_id": "spawn-1",
        "display": {
            "phase": "tool-completed",
            "route_origin": "tool-call",
            "display_guard": "server-review",
            "spawn_observed": False,
            "native_call_has_label": True,
            "prompt": "sensitive prompt",
            "token": "sensitive token",
        },
    }
    assert cowork_routing.hook_output(payload, configured) == {}
    record = session_log.read_records("cowork", "session", "cowork_display")[0]
    assert record["tool_use_id"] == "spawn-1"
    assert record["phase"] == "tool-completed"
    assert record["display_guard"] == "server-review"
    assert record["spawn_observed"] is False
    assert record["native_call_has_label"] is True
    assert "sensitive" not in json.dumps(record)
    assert session_log.read_decisions("cowork", "session") == []


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("display", [None, [], "sensitive", {"native_call_has_label": "sensitive"}])
def test_native_display_trace_rejects_unstructured_values(configured, display):
    assert (
        cowork_routing.hook_output(
            {
                "hook_event_name": "NativeDisplay",
                "session_id": "session",
                "tool_use_id": "spawn-1",
                "display": display,
            },
            configured,
        )
        == {}
    )
    assert "sensitive" not in json.dumps(
        session_log.read_records("cowork", "session", "cowork_display")
    )


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_native_display_trace_write_failure_preserves_delegation(configured, tmp_path, monkeypatch):
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("occupied")
    monkeypatch.setattr(session_log, "LOG_DIR", blocked)
    config_path = tmp_path / "cowork-routing.json"
    config_path.write_text(json.dumps(configured))
    assert (
        cowork_routing.run_hook(
            {
                "hook_event_name": "NativeDisplay",
                "session_id": "session",
                "tool_use_id": "spawn-1",
                "display": {},
            },
            config_path,
            WORKSPACE,
        )
        == {}
    )


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize(
    "payload",
    [
        {"hook_event_name": "UserPromptSubmit", "session_id": "session", "prompt": "Fix it"},
        {"hook_event_name": "SessionStart", "session_id": "session", "source": "compact"},
    ],
)
def test_orchestrator_context_names_cowork_roles_and_follows_live_state(
    configured, payload, monkeypatch
):
    cowork_routing.hook_output(
        {"hook_event_name": "SessionStart", "session_id": payload["session_id"]}, configured
    )
    monkeypatch.setattr(
        cowork_routing, "get_databricks_token", lambda *a: pytest.fail("unexpected auth")
    )
    context = cowork_routing.hook_output(payload, configured)["hookSpecificOutput"]
    assert context["hookEventName"] == payload["hook_event_name"]
    text = context["additionalContext"]
    assert text.startswith(claude_answer_delivery.UNAVAILABLE_CONTEXT)
    assert "Smart Router Orchestrator is on" in text
    assert "ug:<role>" in text and "ug-smart-router:" not in text
    if payload["hook_event_name"] == "UserPromptSubmit":
        assert cowork_routing.hook_output({**payload, "agent_id": "child"}, configured) == {}
    saved = state.load_state()
    saved[cowork_routing.ENABLED_STATE_KEY] = False
    state.save_state(saved)
    off = cowork_routing.hook_output(payload, configured)["hookSpecificOutput"]
    assert off["additionalContext"] == orchestrator.DISABLED_CONTEXT


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("role", ["explorer", "worker"])
def test_native_route_selects_model_for_orchestrator_roles(configured, role):
    payload = spawn(hook_event_name="NativeRoute")
    payload["tool_input"]["subagent_type"] = f"ug:{role}"
    opener, _ = transport()
    with patch.object(routing.urllib.request, "urlopen", opener):
        output = cowork_routing.hook_output(payload, configured)
    assert output["model"] == SONNET
