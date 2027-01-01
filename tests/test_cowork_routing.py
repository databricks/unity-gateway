"""Component coverage for Cowork's real hook, generator and routing transport."""

import copy
import hashlib
import io
import json
import os
import shlex
import sys
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread, current_thread
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from tests.conftest import metric_observations
from tests.integration.utils.request_recorder import TuiRequestRecorder
from ucode import claude_answer_delivery, cli, config_io, managed_config, state
from ucode import databricks as db
from ucode.agents.desktop import claude as desktop
from ucode.agents.desktop import claude_config, cowork, cowork_routing
from ucode.agents.desktop import setup as desktop_setup
from ucode.constants import (
    AGENT_CLAUDE,
    MODEL_PROVIDER_SERVICE_HEADER,
    MODEL_SERVICE_PARENT_SCHEMA_HEADER,
    SMART_ROUTER_USAGE_BASE_URL_ENV_VAR,
)
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock
from ucode.smart_routing import config as routing_config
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


@pytest.mark.parametrize(
    "old_revision", [None, {"invalid": "revision"}], ids=["missing", "malformed"]
)
def test_spawn_attachment_payload_follows_the_configured_revision(
    configured, monkeypatch, tmp_path, old_revision
):
    """The revision the cowork config carries drives the attachment payload.

    A config whose revision enables attachment context sends the resolver's
    payload into the recorded routes:select body through the real gate; a
    config without a revision sends none.
    """
    from ucode.smart_routing import attachment_context

    directory = tmp_path / "resolver-dir"
    directory.mkdir()
    (directory / "resolver.py").write_text(
        "def routing_context(prompt, session_id, parent_session_id=None):\n"
        "    return {'items': [{'kind': 'file', 'ref': 'input.txt'}]}\n",
        encoding="utf-8",
    )
    directory.chmod(0o700)
    (directory / "resolver.py").chmod(0o600)
    monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(directory))
    monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v3")
    with_revision = {**configured, "attachment_revision": "subagent_orch_v3"}
    without_revision = {**configured}
    without_revision.pop("attachment_revision", None)
    if old_revision is not None:
        without_revision["attachment_revision"] = old_revision

    opener, requests = transport()
    with patch.object(routing.urllib.request, "urlopen", opener):
        cowork_routing.hook_output(spawn(), with_revision)
        cowork_routing.hook_output(spawn(), without_revision)

    bodies = [
        json.loads(request.data.decode() if isinstance(request.data, bytes) else request.data)
        for request, _kwargs in requests
    ]
    assert len(bodies) == 2
    payloads = [
        b.get("route_selector", {})
        .get("config", {})
        .get("smart_router", {})
        .get("attachment_context")
        for b in bodies
    ]
    assert payloads[0], bodies[0]
    assert not any(payloads[1:]), bodies[1:]


@pytest.mark.parametrize("opted_out", [True, False])
def test_configuration_stores_the_resolved_attachment_opt_out(opted_out):
    """Cowork hooks inherit no shell env, so the config carries the opt-out resolved at configure."""
    saved = {
        "workspace": WORKSPACE,
        "profile": "chosen",
        cowork_routing.ENABLED_STATE_KEY: True,
    }
    state.save_state(saved)
    config = cowork_routing.configuration(
        saved, {"inferenceModels": [{"name": HAIKU}]}, attachment_opt_out=opted_out
    )
    assert config["attachment_opt_out"] is opted_out


def test_status_reports_a_saved_attachment_opt_out(cowork_cli):
    runner, _, _ = cowork_cli
    assert "opted out" not in runner.invoke(cli.app, ["cowork-smart-routing", "status"]).output
    config_io.atomic_write_json(
        config_io.APP_DIR / cowork.ATTACHMENT_OPT_OUT_FILENAME, {"version": 1}
    )
    assert "opted out" in runner.invoke(cli.app, ["cowork-smart-routing", "status"]).output


@pytest.mark.parametrize(
    "revision",
    [None, "unknown_v99", {"invalid": "revision"}],
    ids=["missing", "unknown", "malformed"],
)
def test_legacy_flag_never_enables_a_cowork_config_without_a_known_revision(
    configured, monkeypatch, tmp_path, revision
):
    """The inherited legacy opt-in plus routing cannot reach the resolver without a known revision."""
    from ucode.smart_routing import attachment_context

    directory = tmp_path / "resolver-dir"
    directory.mkdir()
    calls = tmp_path / "calls"
    (directory / "resolver.py").write_text(
        "def routing_context(prompt, session_id, parent_session_id=None):\n"
        f"    open({str(calls)!r}, 'a').write('x')\n"
        "    return {'items': []}\n",
        encoding="utf-8",
    )
    directory.chmod(0o700)
    (directory / "resolver.py").chmod(0o600)
    monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(directory))
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    config = {**configured, "attachment_revision": revision}

    opener, requests = transport()
    with patch.object(routing.urllib.request, "urlopen", opener):
        cowork_routing.hook_output(spawn(), config)

    assert requests
    assert not calls.exists()


def test_spawn_attachment_opt_out_keeps_the_hook_silent(configured, monkeypatch, tmp_path):
    """A config that captured the opt-out sends no payload from its hooks."""
    from ucode.smart_routing import attachment_context

    directory = tmp_path / "resolver-dir"
    directory.mkdir()
    (directory / "resolver.py").write_text(
        "def routing_context(prompt, session_id, parent_session_id=None):\n"
        f"    open({str(tmp_path / 'calls')!r}, 'a').write('x')\n"
        "    return {'items': []}\n",
        encoding="utf-8",
    )
    directory.chmod(0o700)
    (directory / "resolver.py").chmod(0o600)
    monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(directory))
    # A revision that sends attachments, so only the opt-out keeps the hook silent.
    opted_out = {
        **configured,
        "attachment_revision": "subagent_orch_v3",
        "attachment_opt_out": True,
    }

    opener, requests = transport()
    with patch.object(routing.urllib.request, "urlopen", opener):
        cowork_routing.hook_output(spawn(), opted_out)

    bodies = [
        json.loads(request.data.decode() if isinstance(request.data, bytes) else request.data)
        for request, _kwargs in requests
    ]
    assert bodies
    assert not (tmp_path / "calls").exists()
    assert not any(
        b.get("route_selector", {})
        .get("config", {})
        .get("smart_router", {})
        .get("attachment_context")
        for b in bodies
    )


@pytest.mark.parametrize(
    ("selector", "expected"),
    [
        (None, routing_config.DEFAULT_ENABLED_VERSION),
        ("unknown_v99", routing_config.DEFAULT_ENABLED_VERSION),
        ("subagent_orch_v3", "subagent_orch_v3"),
        (
            "subagent_orch_savings_v2_blind_subagent_model",
            routing_config.SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL,
        ),
    ],
    ids=["no-selector", "unknown-selector", "known-selector", "savings-selector"],
)
def test_configure_resolves_the_selector_like_the_cli(monkeypatch, selector, expected):
    """Cowork's configure resolves the selector exactly as the CLI's launches.

    A known name is kept; an absent or unknown one falls back to the default,
    so a typo cannot silently drop capabilities the CLI would apply.
    """
    if selector is None:
        monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    else:
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", selector)
    saved = {
        "workspace": WORKSPACE,
        "profile": "chosen",
        cowork_routing.ENABLED_STATE_KEY: True,
    }
    state.save_state(saved)
    config = cowork_routing.configuration(
        saved,
        {"inferenceModels": [{"name": HAIKU}, {"name": SONNET}]},
    )
    assert config["attachment_revision"] == expected


def test_configuration_policy_version_matches_the_revision(monkeypatch):
    """The captured policy layer follows the shell's preset resolution.

    A selector whose preset carries its own routing-policy version must land
    that version in the config, not the raw environment's leftover value;
    `subagent_orch_v0` carries none. A launch with no selector sends no
    policy: the revision is recorded beside it for the attachment gate, and
    the policy keeps the resolution a CLI launch already shipped.
    """
    for name in (
        "SMART_ROUTER_CONFIG_VERSION",
        "ROUTER_POLICIES_VERSION",
        "ENABLE_SMART_ROUTING_EFFORT",
        "ENABLE_SMART_ROUTER_PROMPT_ROUTE",
    ):
        monkeypatch.delenv(name, raising=False)
    saved = {
        "workspace": WORKSPACE,
        "profile": "chosen",
        cowork_routing.ENABLED_STATE_KEY: True,
    }
    state.save_state(saved)
    profile = {"inferenceModels": [{"name": HAIKU}, {"name": SONNET}]}

    monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v0")
    config = cowork_routing.configuration(saved, profile)
    assert config["attachment_revision"] == "subagent_orch_v0"
    assert config["policy_version"] == ""

    monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v0_router_policies_v2")
    config = cowork_routing.configuration(saved, profile)
    assert config["attachment_revision"] == "subagent_orch_v0_router_policies_v2"
    assert config["policy_version"] == "router-policies-v1"

    # A leftover raw export never overrides `subagent_orch_v0`'s blank policy.
    monkeypatch.setenv("ROUTER_POLICIES_VERSION", "router-policies-v1")
    monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v0")
    config = cowork_routing.configuration(saved, profile)
    assert config["attachment_revision"] == "subagent_orch_v0"
    assert config["policy_version"] == ""

    # No selector: the default revision is recorded, and the policy stays the
    # shell's own blank resolution.
    monkeypatch.delenv("ROUTER_POLICIES_VERSION")
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION")
    config = cowork_routing.configuration(saved, profile)
    assert config["attachment_revision"] == routing_config.DEFAULT_ENABLED_VERSION
    assert config["policy_version"] == ""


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
        },
    }
    payload.update(changes)
    return payload


def canonical_selection(model, canonical_model):
    """A routes:select body whose selection carries the router's canonical model id."""
    return {
        "route_selection": [
            {
                "route_option": {"model": model, "harness": "claude"},
                "params": {"canonical_model": canonical_model},
            }
        ]
    }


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


def test_hook_refreshes_profile_candidates_without_regenerating_plugin(
    configured, tmp_path, monkeypatch
):
    config_path = tmp_path / "routing.json"
    config_path.write_text(json.dumps(configured))
    profile_path = desktop.claude_desktop_directory() / f"{desktop.PROFILE_ID}.json"
    profile = json.loads(profile_path.read_text())
    glm = "anthropic-aigw-77df06ea-system.ai.glm-5-3"
    validations = []

    def validate(workspace, token, options, **kwargs):
        validations.append((options, kwargs.get("provider")))
        return {"routing_disabled": False}

    monkeypatch.setattr(route_validation, "validate", validate)
    opener, _ = transport()
    with monkeypatch.context() as upstream:
        upstream.setattr(routing.urllib.request, "urlopen", opener)
        assert cowork_routing.run_hook(spawn(), config_path, WORKSPACE)["model"] == SONNET

    for models, headers, selected in (
        ([SONNET, glm], {MODEL_PROVIDER_SERVICE_HEADER: "main.models.provider"}, glm),
        ([SONNET], {}, SONNET),
    ):
        profile["inferenceModels"] = [
            {"name": model, "labelOverride": f"Current {model}"} for model in models
        ]
        profile["inferenceCustomHeaders"] = headers
        profile_path.write_text(json.dumps(profile))
        opener, requests = transport(selected)
        with monkeypatch.context() as upstream:
            upstream.setattr(routing.urllib.request, "urlopen", opener)
            result = cowork_routing.run_hook(spawn(), config_path, WORKSPACE)
        assert result["model"] == selected
        assert result["display_model"] == f"Current {selected}"
        assert json.loads(requests[0][0].data)["route_options"] == [
            {"model": model, "harness": "claude"} for model in models
        ]
        assert requests[0][0].get_header(MODEL_PROVIDER_SERVICE_HEADER.capitalize()) == headers.get(
            MODEL_PROVIDER_SERVICE_HEADER
        )

    assert validations == [
        ([(HAIKU, "claude"), (SONNET, "claude")], None),
        ([(SONNET, "claude"), (glm, "claude")], "main.models.provider"),
        ([(SONNET, "claude")], None),
    ]
    assert json.loads(config_path.read_text()) == configured
    profile["inferenceModels"] = []
    profile_path.write_text(json.dumps(profile))
    monkeypatch.setattr(
        cowork_routing,
        "get_databricks_token",
        lambda *args: pytest.fail("An empty profile must not route cached candidates"),
    )
    assert cowork_routing.run_hook(spawn(), config_path, WORKSPACE) == {}


@pytest.mark.parametrize("event", ["UserPromptSubmit", "SessionStart"])
def test_profile_edit_suppresses_stale_orchestration(configured, tmp_path, monkeypatch, event):
    config_path = tmp_path / "routing.json"
    config_path.write_text(json.dumps(configured))
    profile_path = desktop.claude_desktop_directory() / f"{desktop.PROFILE_ID}.json"
    profile = json.loads(profile_path.read_text())
    control = {"hook_event_name": "NativeControl", "session_id": "session"}
    startup = {"hook_event_name": "SessionStart", "session_id": "session"}
    prompt = {**startup, "hook_event_name": event, "source": "compact"}

    profile["inferenceModels"] = [{"name": SONNET}]
    profile_path.write_text(json.dumps(profile))
    assert cowork_routing.run_hook(startup, config_path, WORKSPACE)
    for models in ([HAIKU, SONNET], [HAIKU]):
        profile["inferenceModels"] = [{"name": model} for model in models]
        profile_path.write_text(json.dumps(profile))
        with monkeypatch.context() as cached:
            cached.setattr(
                cowork_routing,
                "get_databricks_token",
                lambda *args: pytest.fail("Prompt and status hooks must use cached validation"),
            )
            cached.setattr(
                route_validation,
                "validate",
                lambda *args, **kwargs: pytest.fail("Prompt hooks must not revalidate"),
            )
            output = cowork_routing.run_hook(prompt, config_path, WORKSPACE)
            assert (
                output["hookSpecificOutput"]["additionalContext"] == orchestrator.DISABLED_CONTEXT
            )
            assert cowork_routing.run_hook(control, config_path, WORKSPACE)["enabled"] is True
        opener, requests = transport(models[0])
        with monkeypatch.context() as upstream:
            upstream.setattr(routing.urllib.request, "urlopen", opener)
            assert cowork_routing.run_hook(spawn(), config_path, WORKSPACE)["model"] == models[0]
        assert json.loads(requests[0][0].data)["route_options"] == [
            {"model": model, "harness": "claude"} for model in models
        ]
        active = cowork_routing.run_hook(prompt, config_path, WORKSPACE)
        assert (
            "Smart Router Orchestrator is on" in active["hookSpecificOutput"]["additionalContext"]
        )

    cowork_routing.run_hook({**control, "action": "off"}, config_path, WORKSPACE)
    disabled = cowork_routing.run_hook(prompt, config_path, WORKSPACE)
    assert disabled["hookSpecificOutput"]["additionalContext"] == orchestrator.DISABLED_CONTEXT


@pytest.mark.parametrize("failure", ["empty", "rejected", "timeout"])
@pytest.mark.parametrize("resume", ["on", "restart"])
def test_profile_validation_failure_requires_explicit_retry(
    configured, tmp_path, monkeypatch, failure, resume
):
    config_path = tmp_path / "routing.json"
    config_path.write_text(json.dumps(configured))
    profile_path = desktop.claude_desktop_directory() / f"{desktop.PROFILE_ID}.json"
    original = profile_path.read_text()
    profile = json.loads(original)
    startup = {"hook_event_name": "SessionStart", "session_id": "session"}
    control = {**startup, "hook_event_name": "NativeControl"}
    assert cowork_routing.run_hook(startup, config_path, WORKSPACE)
    profile["inferenceModels"] = [] if failure == "empty" else [{"name": SONNET}]
    profile_path.write_text(json.dumps(profile))
    with monkeypatch.context() as rejected:
        response = (
            ({"is_supported": False}, None)
            if failure == "rejected"
            else (None, route_validation.TIMED_OUT_FAILURE_REASON)
        )
        rejected.setattr(route_validation, "_http_post_json", lambda *a, **k: response)
        assert cowork_routing.run_hook(spawn(), config_path, WORKSPACE) == {}
    profile_path.write_text(original)
    with monkeypatch.context() as paused:

        def unexpected(*args, **kwargs):
            pytest.fail("Restoring candidates must not automatically retry a disabled session")

        paused.setattr(cowork_routing, "get_databricks_token", unexpected)
        paused.setattr(route_validation, "validate", unexpected)
        assert cowork_routing.run_hook(control, config_path, WORKSPACE)["enabled"] is False
        assert cowork_routing.run_hook(spawn(), config_path, WORKSPACE) == {}
        for event in (
            {**startup, "hook_event_name": "UserPromptSubmit"},
            {**startup, "source": "compact"},
        ):
            result = cowork_routing.run_hook(event, config_path, WORKSPACE)
            assert (
                result["hookSpecificOutput"]["additionalContext"] == orchestrator.DISABLED_CONTEXT
            )
    if resume == "on":
        assert cowork_routing.run_hook({**control, "action": "on"}, config_path, WORKSPACE)[
            "enabled"
        ]
        session = "session"
    else:
        session = "restarted"
        assert cowork_routing.run_hook({**startup, "session_id": session}, config_path, WORKSPACE)
    opener, _ = transport()
    with monkeypatch.context() as upstream:
        upstream.setattr(routing.urllib.request, "urlopen", opener)
        assert (
            cowork_routing.run_hook(spawn(session_id=session), config_path, WORKSPACE)["model"]
            == SONNET
        )


def test_empty_profile_hooks_return_disabled_without_errors(
    configured, tmp_path, monkeypatch, caplog
):
    config_path = tmp_path / "routing.json"
    config_path.write_text(json.dumps(configured))
    profile_path = desktop.claude_desktop_directory() / f"{desktop.PROFILE_ID}.json"
    profile = json.loads(profile_path.read_text())
    startup = {"hook_event_name": "SessionStart", "session_id": "session"}
    assert cowork_routing.run_hook(startup, config_path, WORKSPACE)
    profile["inferenceModels"] = []
    profile_path.write_text(json.dumps(profile))

    def unexpected(*args, **kwargs):
        pytest.fail("Empty candidates must not authenticate, route, validate or report a failure")

    monkeypatch.setattr(cowork_routing, "get_databricks_token", unexpected)
    monkeypatch.setattr(route_validation, "validate", unexpected)
    monkeypatch.setattr(routing.urllib.request, "urlopen", unexpected)
    monkeypatch.setattr(cowork_routing.metrics, "failure", unexpected)
    for event in (
        startup,
        spawn(),
        {**startup, "hook_event_name": "NativeDisplay"},
    ):
        assert cowork_routing.run_hook(event, config_path, WORKSPACE) == {}
    for event in ("UserPromptSubmit", "SessionStart"):
        result = cowork_routing.run_hook(
            {**startup, "hook_event_name": event, "source": "compact"}, config_path, WORKSPACE
        )
        assert result["hookSpecificOutput"]["additionalContext"] == orchestrator.DISABLED_CONTEXT
    for action in ("status", "on", "off"):
        result = cowork_routing.run_hook(
            {**startup, "hook_event_name": "NativeControl", "action": action},
            config_path,
            WORKSPACE,
        )
        assert result["enabled"] is False
        assert Path(result["controls_path"]).is_file()
    assert not caplog.records


def test_profile_candidate_refresh_preserves_session_off(configured, tmp_path, monkeypatch):
    config_path = tmp_path / "routing.json"
    config_path.write_text(json.dumps(configured))
    control = {"hook_event_name": "NativeControl", "session_id": "session"}
    off = cowork_routing.run_hook({**control, "action": "off"}, config_path, WORKSPACE)
    profile_path = desktop.claude_desktop_directory() / f"{desktop.PROFILE_ID}.json"
    profile = json.loads(profile_path.read_text())
    profile["inferenceModels"] = [{"name": SONNET}]
    profile_path.write_text(json.dumps(profile))

    def unexpected(*args, **kwargs):
        pytest.fail("Session off must survive profile edits without authentication or routing")

    monkeypatch.setattr(cowork_routing, "get_databricks_token", unexpected)
    monkeypatch.setattr(routing.urllib.request, "urlopen", unexpected)
    status = cowork_routing.run_hook(control, config_path, WORKSPACE)
    assert status["enabled"] is False
    assert status["controls_path"] == off["controls_path"]
    assert cowork_routing.run_hook(spawn(), config_path, WORKSPACE) == {}


def test_status_uses_current_candidates_after_enabling(configured, tmp_path, monkeypatch):
    config_path = tmp_path / "routing.json"
    profile_path = desktop.claude_desktop_directory() / f"{desktop.PROFILE_ID}.json"
    profile = json.loads(profile_path.read_text())
    config_path.write_text(json.dumps(cowork_routing.configuration(state.load_state(), profile)))
    monkeypatch.setattr(
        route_validation, "validate", lambda *args, **kwargs: {"routing_disabled": True}
    )
    startup = {"hook_event_name": "SessionStart", "session_id": "session"}
    assert "systemMessage" in cowork_routing.run_hook(startup, config_path, WORKSPACE)

    profile["inferenceModels"] = [{"name": SONNET}]
    profile_path.write_text(json.dumps(profile))
    monkeypatch.setattr(
        route_validation, "validate", lambda *args, **kwargs: {"routing_disabled": False}
    )
    control = {"hook_event_name": "NativeControl", "session_id": "session"}
    enabled = cowork_routing.run_hook({**control, "action": "on"}, config_path, WORKSPACE)
    assert enabled["enabled"] is True
    status = cowork_routing.run_hook(control, config_path, WORKSPACE)
    assert status["enabled"] is True
    assert status["controls_path"] == enabled["controls_path"]


@pytest.mark.parametrize("tool", ["Agent", "Task"])
@pytest.mark.parametrize("selected", [HAIKU, SONNET])
@pytest.mark.parametrize("log_held", [False, True])
def test_hook_routes_preserves_assignment_and_records_model(configured, selected, tool, log_held):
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
    log = session_log.session_log_path("cowork", "session")
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as held, patch.object(routing.urllib.request, "urlopen", opener):
        # A held session log skips its writes inside the budget; the in-time pick still replies.
        if log_held:
            acquire_exclusive_file_lock(held)
        started = time.monotonic()
        output = cowork_routing.hook_output(payload, configured)
        assert time.monotonic() - started < cowork_routing.ROUTE_TIMEOUT_SECONDS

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
    assert 0 < options["timeout"] <= cowork_routing.ROUTE_TIMEOUT_SECONDS
    assert request.get_header("X-claude-code-session-id") == "session"
    if log_held:
        assert session_log.read_decisions("cowork", "session") == []
        return
    records = session_log.read_decisions("cowork", "session")
    assert len(records) == 1
    assert records[0]["selected_model"] == selected
    assert records[0]["tool_use_id"] == "spawn-1"
    assert records[0]["rationale"] == output["rationale"]
    traces = session_log.read_records("cowork", "session", "cowork_display")
    assert len(traces) == 1
    assert {key: traces[0][key] for key in payload["display"]} == payload["display"]


def test_auth_timeout_reports_the_spawn_budget_before_selection(
    configured, monkeypatch, metrics_recorder
):
    monkeypatch.setattr(cowork_routing, "ROUTE_TIMEOUT_SECONDS", 0.1)
    release = Event()
    started = Event()

    def stalled_auth(*args, **kwargs):
        started.set()
        release.wait(5)
        return "token"

    monkeypatch.setattr(cowork_routing, "get_databricks_token", stalled_auth)
    try:
        output = cowork_routing.hook_output(spawn(), configured)
        assert started.is_set()
        assert "spawn routing timed out" in output["systemMessage"]
        assert "model" not in output
        # The auth exhaustion is this spawn's one routing observation: its timeout.
        [(_, labels)] = metric_observations(metrics_recorder, routing.metrics.UG_CLI_ERROR)
        assert labels["operation"] == "routing_decision"
        assert labels["continued_with_fallback"] is True
        # Auth exhaustion ran no selection, so it publishes the failure but no duration.
        assert not metric_observations(
            metrics_recorder, routing.metrics.ROUTING_DECISION_DURATION_MS
        )
    finally:
        release.set()


def test_timeout_after_routing_turned_off_reports_nothing(configured, monkeypatch):
    monkeypatch.setattr(cowork_routing, "ROUTE_TIMEOUT_SECONDS", 0.1)
    release = Event()
    controls = cowork_routing._controls_path(configured, spawn())

    def disable_and_stall_auth(*args, **kwargs):
        # Routing is turned off while the spawn's auth is still running.
        config_io.atomic_write_json(controls, {cowork_routing.ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0"})
        release.wait(5)
        return "token"

    monkeypatch.setattr(cowork_routing, "get_databricks_token", disable_and_stall_auth)
    try:
        # Like the selection path, a timeout that finds routing off is a quiet skip.
        assert cowork_routing.hook_output(spawn(), configured) == {}
    finally:
        release.set()


def test_classifier_slower_than_spawn_budget_falls_back(configured, monkeypatch):
    # Long enough for the request to reach the recorder on a loaded CI runner; the
    # classifier still blocks until teardown, so the spawn falls back.
    monkeypatch.setattr(cowork_routing, "ROUTE_TIMEOUT_SECONDS", 1.0)
    release_response = Event()

    # Only the external classifier is replaced; use a real delayed HTTP response.
    class Classifier(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            release_response.wait()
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
            # Release the blocked classifier before the recorder drains, or its exit waits out
            # the whole drain window for the request still in flight.
            release_response.set()
            requests = recorder.requests_after(0)
            assert requests
            for request in requests:
                assert request.path.endswith("/routes:select")
                assert request.payload["task"]["prompt"] == payload["tool_input"]["prompt"]
                assert {option["model"] for option in request.payload["route_options"]} == {
                    HAIKU,
                    SONNET,
                }
    finally:
        release_response.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    # The spawn drops a classifier response that arrives after its shared budget.
    assert "model" not in output
    assert "timed out" in output["systemMessage"]
    assert not session_log.read_decisions("cowork", "session")


def test_classifier_within_spawn_budget_records_the_decision(configured, monkeypatch):
    # A real HTTP 200 that arrives inside the budget routes the spawn and records the
    # decision; the recorder confirms the prompt and offered models reached the router.
    class Classifier(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.endswith("routes:validate"):
                body = json.dumps({"is_supported": True}).encode()
            else:
                body = json.dumps(
                    {"route_selection": [{"route_option": {"model": SONNET, "harness": "claude"}}]}
                ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Classifier)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    payload = spawn()
    try:
        with TuiRequestRecorder(f"http://127.0.0.1:{server.server_port}") as recorder:
            configured["workspace"] = recorder.url
            saved = state.load_state()
            saved["workspace"] = recorder.url
            state.save_state(saved)
            output = cowork_routing.hook_output(payload, configured)
            requests = recorder.requests_after(0)
            assert requests
            for request in requests:
                assert request.path.endswith(("/routes:select", "/routes:validate"))
                if request.path.endswith("/routes:select"):
                    assert request.payload["task"]["prompt"] == payload["tool_input"]["prompt"]
                    assert {option["model"] for option in request.payload["route_options"]} == {
                        HAIKU,
                        SONNET,
                    }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert output["model"] == SONNET
    (record,) = session_log.read_decisions("cowork", "session")
    assert record["selected_model"] == SONNET
    assert record["tool_use_id"] == "spawn-1"


@pytest.mark.parametrize("agent_type", ["Explore", "Plan", "foreign:custom"])
def test_preserves_specialized_agents_without_auth_or_routing(configured, agent_type, monkeypatch):
    payload = spawn()
    payload["tool_input"]["subagent_type"] = agent_type
    monkeypatch.setattr(
        cowork_routing, "get_databricks_token", lambda *a: pytest.fail("unexpected auth")
    )
    assert cowork_routing.hook_output(payload, configured) == {}


@pytest.mark.parametrize("field", ["resume"])
def test_preserves_resumed_agents(configured, field, monkeypatch):
    payload = spawn()
    payload["tool_input"][field] = "existing-agent"
    monkeypatch.setattr(
        cowork_routing, "get_databricks_token", lambda *a: pytest.fail("unexpected auth")
    )
    assert cowork_routing.hook_output(payload, configured) == {}


def test_off_immediately_stops_cached_hooks(configured, monkeypatch):
    saved = state.load_state()
    saved[cowork_routing.ENABLED_STATE_KEY] = False
    state.save_state(saved)
    monkeypatch.setattr(
        cowork_routing, "get_databricks_token", lambda *a: pytest.fail("unexpected auth")
    )
    assert cowork_routing.hook_output(spawn(), configured) == {}


@pytest.mark.parametrize("task", ["", "  ", None, "gAAAAA" + "x" * 40])
def test_missing_plaintext_assignment_does_not_authenticate(configured, monkeypatch, task):
    payload = spawn()
    payload["tool_input"] = {"subagent_type": "general-purpose", "prompt": task}
    monkeypatch.setattr(
        cowork_routing, "get_databricks_token", lambda *a: pytest.fail("unexpected auth")
    )
    assert cowork_routing.hook_output(payload, configured) == {}


def test_named_model_skips_routing_without_auth(configured, monkeypatch):
    payload = spawn()
    payload["tool_input"]["model"] = "haiku"
    monkeypatch.setattr(
        cowork_routing, "get_databricks_token", lambda *a: pytest.fail("unexpected auth")
    )
    assert cowork_routing.hook_output(payload, configured) == {}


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

        def unexpected(*args, **kwargs):
            pytest.fail("Unchanged prompt and compaction hooks must not authenticate or validate")

        prompt.setattr(cowork_routing, "get_databricks_token", unexpected)
        prompt.setattr(route_validation, "validate", unexpected)
        events = (
            {"hook_event_name": "UserPromptSubmit"},
            {"hook_event_name": "SessionStart", "source": "compact"},
        )
        for event in events * 3:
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


@pytest.mark.parametrize("auth_helper", ["get_databricks_token", "ensure_pat_bearer"])
def test_failed_on_authentication_leaves_routing_off(
    configured, tmp_path, monkeypatch, auth_helper
):
    configured["use_pat"] = auth_helper == "ensure_pat_bearer"
    path = tmp_path / "routing.json"
    path.write_text(json.dumps(configured))
    control = {"hook_event_name": "NativeControl", "session_id": "session"}
    assert (
        cowork_routing.run_hook({**control, "action": "off"}, path, WORKSPACE)["enabled"] is False
    )
    # Authentication is external; keep the hook and persisted controls real.
    monkeypatch.setattr(cowork_routing, "ensure_pat_bearer", lambda *args: None)

    def unavailable(*args):
        raise RuntimeError("credentials unavailable")

    with monkeypatch.context() as failed:
        failed.setattr(cowork_routing, auth_helper, unavailable)
        assert cowork_routing.run_hook({**control, "action": "on"}, path, WORKSPACE) == {}
        status = cowork_routing.run_hook(control, path, WORKSPACE)
        assert status["enabled"] is False
        assert json.loads(Path(status["controls_path"]).read_text()) == {
            cowork_routing.ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0"
        }
        failed.setattr(
            cowork_routing,
            auth_helper,
            lambda *args: pytest.fail("Failed on must leave child routing disabled"),
        )
        assert cowork_routing.run_hook(spawn(), path, WORKSPACE) == {}
    assert cowork_routing.run_hook({**control, "action": "on"}, path, WORKSPACE)["enabled"] is True


def test_explicit_off_wins_during_on_validation(configured, monkeypatch):
    control = {"hook_event_name": "NativeControl", "session_id": "session"}

    def validate(*args, **kwargs):
        assert (
            cowork_routing.hook_output({**control, "action": "off"}, configured)["enabled"] is False
        )
        return {"routing_disabled": False}

    monkeypatch.setattr(route_validation, "validate", validate)
    result = cowork_routing.hook_output({**control, "action": "on"}, configured)
    assert result["enabled"] is False
    assert cowork_routing.hook_output(control, configured)["enabled"] is False


def _real_transport_config(configured, monkeypatch, url):
    """Point the hook at a loopback router whose stall outlasts a shrunk validation deadline."""
    monkeypatch.setattr(route_validation, "VALIDATION_TIMEOUT_SECONDS", 0.2)
    for name in (
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    ):
        monkeypatch.delenv(name, raising=False)
    # The enabled preference is saved per workspace, so move it to the loopback one.
    state.save_state({**state.load_state(), "workspace": url})
    return {**configured, "workspace": url}


@pytest.mark.real_validation_transport
def test_session_start_retries_a_transient_validation_timeout(
    configured, monkeypatch, stallable_router
):
    requests, url, stalls = stallable_router
    # The body trickles past the shrunk deadline without tripping the socket timeout.
    stalls["validations"] = [0.05]
    config = _real_transport_config(configured, monkeypatch, url)
    session = {"hook_event_name": "SessionStart", "session_id": "session"}
    start = cowork_routing.hook_output(session, config)
    assert "Smart Routing is enabled" in start["hookSpecificOutput"]["additionalContext"]
    assert cowork_routing.hook_output(spawn(), config)["model"] == SONNET
    verdict_path = cowork_routing._validation_path(config, session)
    verdict = config_io.read_json_safe(verdict_path)
    assert verdict == {"routing_disabled": False, "routing_inputs_key": verdict_path.stem}
    assert len([path for path in requests if path.endswith("routes:validate")]) == 2
    assert [row["selected_model"] for row in session_log.read_decisions("cowork", "session")] == [
        SONNET
    ]


def _spawn_validation_diagnostics(
    verdict_path, started, returned, workers_checked, cached_at_return, events
):
    verdict = config_io.read_json_safe(verdict_path)
    reasons = {
        route_validation.TIMED_OUT_FAILURE_REASON: "timeout",
        route_validation.CHECK_FAILED_REASON: "check_failed",
        route_validation.UNREACHABLE_FAILURE_REASON: "unreachable",
        route_validation.UNEXPECTED_RESPONSE_FAILURE_REASON: "unexpected_response",
    }
    reason = verdict.get("validation_failure_reason")
    category = reasons.get(reason, "other") if isinstance(reason, str) else "none"
    if isinstance(reason, str) and reason.startswith(
        route_validation.HTTP_ERROR_FAILURE_REASON.split("{status}")[0]
    ):
        category = "http_error"
    if verdict.get("routing_disabled") is False:
        category = "supported"
    elif verdict.get("routing_disabled") is True and category == "none":
        category = "unsupported_or_other"

    # CI identity and runtime versions are in this shard's unit-lifecycle.jsonl artifact.
    return json.dumps(
        {
            "test": "cowork_spawn_validation_timeout",
            "unavailable": ["job_url", "request_id"],
            "hook_return_ms": round((returned - started) * 1000),
            "workers_checked_ms": round((workers_checked - started) * 1000),
            "cache_at_hook_return": cached_at_return,
            "verdict_category": category,
            "validation_events_ms": [
                [name, round((timestamp - started) * 1000)]
                for name, timestamp in events[:10]
                if name in {"request_received", "response_ended"}
            ],
        },
        sort_keys=True,
    )


def _safe_spawn_validation_diagnostics(*args):
    try:
        return _spawn_validation_diagnostics(*args)
    except Exception:
        return '{"diagnostics": "unavailable"}'


def test_spawn_validation_diagnostics_are_bounded_and_private(tmp_path):
    verdict = tmp_path / "verdict.json"
    verdict.write_text(
        json.dumps({"routing_disabled": True, "validation_failure_reason": "secret"})
    )
    detail = _spawn_validation_diagnostics(
        verdict, 10, 10.2, 10.3, False, [("request_received", 10.1), ("secret", 10.2)]
    )
    parsed = json.loads(detail)
    assert parsed["verdict_category"] == "other"
    assert parsed["cache_at_hook_return"] is False
    assert parsed["unavailable"] == ["job_url", "request_id"]
    assert parsed["validation_events_ms"] == [["request_received", 100]]
    assert "secret" not in detail
    events = [("request_received", 10.1)] * 11
    event_detail = json.loads(_spawn_validation_diagnostics(verdict, 10, 10.2, 10.3, False, events))
    assert len(event_detail["validation_events_ms"]) == 10
    failed = _safe_spawn_validation_diagnostics(
        verdict, 10, 10.2, 10.3, False, [("request_received", None)]
    )
    assert json.loads(failed) == {"diagnostics": "unavailable"}
    verdict.write_text(json.dumps({"routing_disabled": False}))
    assert (
        json.loads(_spawn_validation_diagnostics(verdict, 10, 10.2, 10.3, True, []))[
            "verdict_category"
        ]
        == "supported"
    )
    verdict.write_text(
        json.dumps(
            {
                "routing_disabled": True,
                "validation_failure_reason": route_validation.TIMED_OUT_FAILURE_REASON,
            }
        )
    )
    assert (
        json.loads(_spawn_validation_diagnostics(verdict, 10, 10.2, 10.3, False, []))[
            "verdict_category"
        ]
        == "timeout"
    )


@pytest.mark.real_validation_transport
def test_spawn_validation_timeout_is_not_retried(
    configured, monkeypatch, stallable_router, metrics_recorder
):
    requests, url, stalls = stallable_router
    # Only SessionStart's hook budget covers a second deadline, so a spawn gives up after one.
    # Each validate response trickles for seconds, so only the spawn budget ends the wait.
    stalls["validations"] = [0.2, 0.2]
    config = _real_transport_config(configured, monkeypatch, url)
    # The spawn validates with the budget it has left, so a shortened budget stands in here.
    # It leaves auth and worker startup ample time on a busy runner, so validation starts,
    # and stays strictly below the validation deadline.
    monkeypatch.setattr(cowork_routing, "ROUTE_TIMEOUT_SECONDS", 1.0)
    existing_threads = set(threading.enumerate())
    started = time.monotonic()
    output = cowork_routing.hook_output(spawn(), config)
    returned = time.monotonic()
    verdict_path = cowork_routing._validation_path(config, spawn())
    cached_at_return = verdict_path.exists()
    assert "timed out" in output["systemMessage"]
    assert "model" not in output
    # The deadline worker can outlive the hook; wait for it before checking for a retry.
    for worker in set(threading.enumerate()) - existing_threads:
        if worker.name == "ug-route-deadline":
            worker.join(timeout=5)
            assert not worker.is_alive()
    workers_checked = time.monotonic()
    assert not [
        labels
        for _, labels in metric_observations(metrics_recorder, routing.metrics.HTTP_RETRY_COUNT)
        if labels.get("api_operation") == "routes_validate"
    ]
    # The budget ran out during the one validation attempt, not before it began.
    received = [t for event, t in stalls["validation_events"] if event == "request_received"]
    assert len(received) == 1 and received[0] < returned, stalls["validation_events"]
    assert len([path for path in requests if path.endswith("routes:validate")]) == 1
    # A check the budget cut short caches no verdict, so no later spawn is disabled by it.
    assert not verdict_path.exists(), _safe_spawn_validation_diagnostics(
        verdict_path,
        started,
        returned,
        workers_checked,
        cached_at_return,
        stalls["validation_events"],
    )


def test_cowork_logs_list_and_detail_remain_readable_after_off(configured, monkeypatch, tmp_path):
    assignment = (
        "Read report.txt and return its value. "
        + "Preserve all arithmetic context. " * 12
        + "\nFinally, explain why multiplication precedes addition."
    )
    payload = spawn()
    payload["tool_input"]["prompt"] = assignment
    opener, _ = transport(body=canonical_selection(SONNET, "claude-sonnet-4-6"))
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
    assert "system.ai." not in listing.output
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
    # Candidates name their service id even when the selection has a canonical name.
    assert "- system.ai.claude-sonnet-4-6  (selected)" in detail.output
    assert "| Rationale |" in detail.output
    empty = runner.invoke(
        cli.app, [*args[:3], "--session", "other-session", "--format", "markdown"]
    )
    assert empty.exit_code == 0, empty.output
    assert "No routed subagents" in empty.output


def test_cowork_smart_routing_without_action_shows_examples_without_loading_state(monkeypatch):
    monkeypatch.setattr(cli, "load_state", lambda: pytest.fail("help must not load state"))
    for args in (["cowork-smart-routing"], ["cowork-smart-routing", "--help"]):
        result = CliRunner().invoke(cli.app, args)
        assert result.exit_code == 0, result.output
        for action in ("on", "off", "status"):
            assert f"ug cowork-smart-routing {action}" in result.output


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
    with monkeypatch.context() as rejected:

        def unexpected(*args, **kwargs):
            pytest.fail("Unchanged rejected candidates must not authenticate or validate")

        rejected.setattr(cowork_routing, "get_databricks_token", unexpected)
        rejected.setattr(route_validation, "validate", unexpected)
        rejected.setattr(route_validation, "_http_post_json", unexpected)
        assert cowork_routing.hook_output(spawn(), configured) == {}
        assert cowork_routing.hook_output(spawn(tool_use_id="another-child"), configured) == {}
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
    with monkeypatch.context() as retry:
        retry.setattr(cowork_routing, "get_databricks_token", lambda *a: "token")
        retry.setattr(
            route_validation, "_http_post_json", lambda *a, **k: ({"is_supported": True}, None)
        )
        assert (
            cowork_routing.hook_output(
                {**startup, "hook_event_name": "NativeControl", "action": "on"}, configured
            )["enabled"]
            is True
        )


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


def test_routed_effort_is_not_claimed_by_cowork_records(configured, monkeypatch):
    # Cowork rewrites only the spawn model, never the effort, so even an
    # effort the router returned is never recorded.
    opener, _requests = transport(
        body={
            "route_selection": [
                {
                    "route_option": {"model": SONNET, "harness": "claude"},
                    "params": {"reasoning_effort": "max"},
                }
            ],
            "rationale": "Selected for the task.",
        }
    )
    with patch.object(routing.urllib.request, "urlopen", opener):
        result = cowork_routing.hook_output(spawn(), configured)
    assert result["model"] == SONNET
    [record] = session_log.read_decisions("cowork", "session")
    assert "effort" not in record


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
    [record] = session_log.read_decisions("cowork", "session")
    assert record["selected_model"] == alias
    assert record["display_model"] == "Team Sonnet"
    assert (
        next(candidate for candidate in record["candidates"] if candidate["model"] == alias)[
            "display_model"
        ]
        == "Team Sonnet"
    )
    overview = session_log.render_table([record], markdown=True)
    detail = session_log.render_detail(record, markdown=True)
    assert "| Team Sonnet |" in overview
    assert "| Selected Model | Team Sonnet |" in detail
    assert "- system.ai.claude-sonnet-4-6  (selected)" in detail
    assert alias not in overview + detail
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


def test_canonical_model_replaces_the_profile_label_in_the_display_and_logs(configured):
    saved = state.load_state()
    profile = {
        "inferenceModels": [{"name": SONNET, "labelOverride": "Team Sonnet"}, {"name": HAIKU}]
    }
    config = cowork_routing.configuration(saved, profile)
    opener, _ = transport(body=canonical_selection(SONNET, "claude-sonnet-4-6"))
    with patch.object(routing.urllib.request, "urlopen", opener):
        result = cowork_routing.hook_output(spawn(), config)
    assert result["model"] == SONNET
    assert result["display_model"] == "claude-sonnet-4-6"
    [record] = session_log.read_decisions("cowork", "session")
    assert record["selected_model"] == SONNET
    assert record["canonical_model"] == "claude-sonnet-4-6"
    detail = session_log.render_detail(record, markdown=True)
    assert "| Selected Model | claude-sonnet-4-6 |" in detail
    assert "| Model Source | system.ai.claude-sonnet-4-6 |" in detail
    assert "- system.ai.claude-sonnet-4-6  (selected)" in detail
    assert "Team Sonnet" not in session_log.render_table([record], markdown=True)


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
        "-P",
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


def test_windows_hooks_use_bash_quoting(configured, tmp_path, monkeypatch):
    monkeypatch.setattr(cowork_routing.sys, "executable", r"C:\a\_temp\runtime\python.exe")
    cowork_routing.write_plugin(tmp_path, configured, None)
    generated = json.loads((tmp_path / "hooks/hooks.json").read_text())
    argv = shlex.split(generated["hooks"]["SessionStart"][0]["hooks"][0]["command"])
    assert argv[:4] == ["C:/a/_temp/runtime/python.exe", "-P", "-m", "ucode.cli"]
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
    status = runner.invoke(cli.app, ["smart-router", "status"])
    assert "Cowork: on (managed default)" in status.output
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


def test_empty_routing_inventory_disables_routing(configured):
    profile = {"inferenceModels": [{"name": ""}, {"label": "not a model"}]}
    with pytest.raises(RuntimeError, match="Cowork routing needs at least one model"):
        cowork_routing.configuration(state.load_state(), profile)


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


def test_hook_cli_outputs_only_json_on_invalid_input(tmp_path):
    result = CliRunner().invoke(
        cli.app,
        ["cowork-router-hook", "--host", WORKSPACE, "--config", str(tmp_path / "missing")],
        input="{}",
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {}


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


@pytest.mark.parametrize(
    ("base_url", "link"),
    [
        (
            "https://savings.example/",
            "\n\nFull session breakdown (updates within 5m): https://savings.example/sessions/session",
        ),
        ("0", ""),
        ("http://savings.example", ""),
    ],
)
def test_desktop_usage_adds_the_session_link_only_for_an_https_base(
    configured, tmp_path, monkeypatch, base_url, link
):
    monkeypatch.setenv(SMART_ROUTER_USAGE_BASE_URL_ENV_VAR, base_url)
    saved = {
        "workspace": WORKSPACE,
        "profile": "chosen",
        cowork_routing.ENABLED_STATE_KEY: True,
    }
    config = cowork_routing.configuration(
        saved, {"inferenceModels": [{"name": HAIKU}, {"name": SONNET}]}
    )
    config_path = tmp_path / "cowork-routing.json"
    config_path.write_text(json.dumps({**configured, **config}))
    output = cowork_routing.run_hook(
        {
            "hook_event_name": "NativeUsage",
            "action": "report",
            "session_id": "session",
            "snapshot": {"version": 1, "session_id": "session", "entries": []},
        },
        config_path,
        WORKSPACE,
    )
    assert output == {"text": cowork_routing.NO_COMPLETED_REQUESTS + link}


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


@pytest.mark.parametrize("role", ["explorer", "worker"])
def test_native_route_selects_model_for_orchestrator_roles(configured, role):
    payload = spawn(hook_event_name="NativeRoute")
    payload["tool_input"]["subagent_type"] = f"ug:{role}"
    opener, _ = transport()
    with patch.object(routing.urllib.request, "urlopen", opener):
        output = cowork_routing.hook_output(payload, configured)
    assert output["model"] == SONNET


@pytest.mark.parametrize("elapsed", [9, 11])
def test_cowork_spawn_budget_is_ten_seconds(configured, monkeypatch, elapsed):
    base = cowork_routing.time.monotonic()
    clock = [base]
    fake_clock = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(cowork_routing, "time", fake_clock)
    monkeypatch.setattr(routing, "time", fake_clock)
    monkeypatch.setattr(cowork_routing, "_validated", lambda *args: True)

    def auth(*args):
        clock[0] = base + elapsed
        return "token"

    monkeypatch.setattr(cowork_routing, "get_databricks_token", auth)
    calls = []

    def select(*args, **kwargs):
        calls.append(kwargs["timeout"])
        return routing.RoutingDecision(model=SONNET, rationale="pick"), None

    monkeypatch.setattr(routing, "select_route", select)
    output = cowork_routing.hook_output(spawn(), configured)
    if elapsed == 9:
        assert output["model"] == SONNET
        assert calls and 0 < calls[0] <= 1
    else:
        assert not calls
        assert "timed out" in output["systemMessage"]


@pytest.mark.parametrize(
    ("lands_late", "expected"),
    [(False, "could not be reached"), (True, "timed out")],
)
def test_cowork_reports_a_reason_only_if_it_settles_before_the_deadline(
    configured, monkeypatch, lands_late, expected
):
    base = cowork_routing.time.monotonic()
    clock = [base]
    monkeypatch.setattr(cowork_routing, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(cowork_routing, "_validated", lambda *args: True)
    monkeypatch.setattr(routing, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def select(*args, **kwargs):
        if lands_late:
            clock[0] = base + cowork_routing.ROUTE_TIMEOUT_SECONDS + 1
        return None, "router request failed: reset"

    monkeypatch.setattr(routing, "select_route", select)
    output = cowork_routing.hook_output(spawn(), configured)
    assert expected in output["systemMessage"]
    assert ("timed out" in output["systemMessage"]) is lands_late


def test_configure_surfaces_the_resolver_refusal_once_after_the_plugin_installs(
    configured, monkeypatch, tmp_path, capsys
):
    if os.name == "nt":
        pytest.skip("This case checks POSIX ownership permissions")
    from ucode.smart_routing import attachment_context

    def resolver_directory(name, mode):
        directory = tmp_path / name
        directory.mkdir(mode=0o700)
        (directory / "resolver.py").write_text("def routing_context(*args): return None")
        (directory / "resolver.py").chmod(mode)
        return directory

    # The configure shell's resolver is trusted and already checked; Desktop's is the default one.
    monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(resolver_directory("shell", 0o600)))
    monkeypatch.setattr(
        attachment_context, "DEFAULT_RESOLVER_DIR", resolver_directory("desktop", 0o666)
    )
    monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v3")
    assert attachment_context.check_resolver_trust_once(AGENT_CLAUDE) is True
    account = tmp_path / "account"
    account.mkdir()
    monkeypatch.setattr(cowork, "discover_cowork_root", lambda: account)
    monkeypatch.setattr(cowork, "_workspace_skill_records", lambda *a: [])
    installs = []
    monkeypatch.setattr(cowork, "_install_plugin", lambda *a: installs.append(a))

    # Nothing installs without a Cowork sessions root, so no notice is spent.
    monkeypatch.setattr(cowork, "_cowork_sessions_root_exists", lambda: False)
    assert not cowork.configure_cowork(state.load_state(), [])
    assert capsys.readouterr().err == ""
    monkeypatch.setattr(cowork, "_cowork_sessions_root_exists", lambda: True)
    # A saved opt-out keeps every hook from sending a payload, so it draws no notice either.
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT", "0")
    assert cowork.configure_cowork(state.load_state(), [])
    assert capsys.readouterr().err == ""
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT", "1")  # A true value clears it.
    assert cowork.configure_cowork(state.load_state(), [])
    assert "not in use" in capsys.readouterr().err
    assert installs
    # The surfaces keep separate markers: a trusted shell check does not clear Desktop's,
    # and Desktop's warning does not mute a later refused shell resolver.
    assert attachment_context.check_resolver_trust_once(AGENT_CLAUDE) is True
    assert cowork.configure_cowork(state.load_state(), [])
    assert capsys.readouterr().err == ""
    (tmp_path / "shell" / "resolver.py").chmod(0o666)
    assert attachment_context.check_resolver_trust_once(AGENT_CLAUDE) is False
    assert "chmod go-w" in capsys.readouterr().err


def test_compaction_restores_the_startup_routing_note_within_claudes_context_cap(configured):
    session = {"hook_event_name": "SessionStart", "session_id": "session"}
    startup = cowork_routing.hook_output(session, configured)["hookSpecificOutput"]
    assert startup["additionalContext"] == cowork_routing.ROUTING_CONTEXT
    compacted = cowork_routing.hook_output({**session, "source": "compact"}, configured)
    text = compacted["hookSpecificOutput"]["additionalContext"]
    assert "Smart Router Orchestrator is on" in text
    assert text.endswith(cowork_routing.ROUTING_CONTEXT)
    assert len(text) <= orchestrator.CLAUDE_ADDITIONAL_CONTEXT_LIMIT
    prompt = cowork_routing.hook_output(
        {**session, "hook_event_name": "UserPromptSubmit", "prompt": "Fix it"}, configured
    )
    assert cowork_routing.ROUTING_CONTEXT not in prompt["hookSpecificOutput"]["additionalContext"]


def _oversized_skill(tmp_path, monkeypatch):
    skill = tmp_path / "oversized" / "smart-router-orchestrator"
    (skill / "agents").mkdir(parents=True)
    oversized = "# Orchestration\n\nSpawn ug-smart-router:worker.\n" + "Delegate it.\n" * 800
    (skill / "SKILL.claude.md").write_text(oversized, encoding="utf-8")
    monkeypatch.setattr(orchestrator, "skill_directory", lambda: skill)
    return skill


def _compacted_context(configured, plugin_root=None):
    session = {"hook_event_name": "SessionStart", "session_id": "session"}
    cowork_routing.hook_output(session, configured)
    compacted = cowork_routing.hook_output(
        {**session, "source": "compact"}, configured, plugin_root=plugin_root
    )
    return compacted["hookSpecificOutput"]["additionalContext"]


def test_an_over_cap_workflow_reaches_cowork_as_a_pointer_to_its_skill(
    configured, monkeypatch, tmp_path
):
    skill = _oversized_skill(tmp_path, monkeypatch)
    plugin = tmp_path / "plugin"
    cowork_routing.write_plugin(plugin, configured, None)
    text = _compacted_context(configured, plugin)
    assert len(text) <= orchestrator.CLAUDE_ADDITIONAL_CONTEXT_LIMIT
    # The VM loads the plugin's ug:-rewritten copy; it cannot read the host install path.
    assert "Load the `ug:orchestrator-workflow` skill" in text
    assert str(skill / "SKILL.claude.md") not in text
    assert cowork_routing.ORCHESTRATOR_NOTE in text
    assert orchestrator.CLAUDE_AGENT_DESCRIPTION in text
    assert "Spawn ug:worker" not in text


def test_plugin_ships_the_orchestrator_skill_with_cowork_role_names(
    configured, monkeypatch, tmp_path
):
    _oversized_skill(tmp_path, monkeypatch)
    plugin = tmp_path / "plugin"
    cowork_routing.write_plugin(plugin, configured, None)
    shipped = (plugin / "skills/orchestrator-workflow/SKILL.md").read_text(encoding="utf-8")
    assert "Spawn ug:worker" in shipped
    assert "ug-smart-router:" not in shipped


def _hook_context(payload, plugin):
    output = cowork_routing.run_hook(payload, plugin / cowork_routing.CONFIG_FILENAME, WORKSPACE)
    return output["hookSpecificOutput"]["additionalContext"]


def test_an_over_cap_cowork_hook_refreshes_the_stale_plugin_skill_it_points_at(
    configured, monkeypatch, tmp_path
):
    # After an upgrade without a reconfigure, the copy from configure time no longer matches.
    skill = _oversized_skill(tmp_path, monkeypatch)
    plugin = tmp_path / "plugin"
    cowork_routing.write_plugin(plugin, configured, None)
    copy = plugin / "skills/orchestrator-workflow/SKILL.md"
    copy.write_text("Spawn ug:old.\n", encoding="utf-8")
    session = {"hook_event_name": "SessionStart", "session_id": "session"}
    _hook_context(session, plugin)
    text = _hook_context({**session, "source": "compact"}, plugin)
    assert "Load the `ug:orchestrator-workflow` skill" in text
    assert str(skill / "SKILL.claude.md") not in text
    assert "Spawn ug:worker" in copy.read_text(encoding="utf-8")


def test_a_missing_plugin_skill_is_written_for_the_next_session(
    configured, monkeypatch, tmp_path, caplog
):
    # Skills are listed at session start, so this session cannot load a copy written now.
    _oversized_skill(tmp_path, monkeypatch)
    plugin = tmp_path / "plugin"
    cowork_routing.write_plugin(plugin, configured, None)
    (copy := plugin / "skills/orchestrator-workflow/SKILL.md").unlink()
    session = {"hook_event_name": "SessionStart", "session_id": "session"}
    _hook_context(session, plugin)
    for _ in range(2):
        text = _hook_context({**session, "source": "compact"}, plugin)
        assert "Load the `ug:orchestrator-workflow` skill" not in text
        assert "Spawn ug:worker" in text
    assert "Spawn ug:worker" in copy.read_text(encoding="utf-8")
    _hook_context(following := {**session, "session_id": "following"}, plugin)
    assert "Load the `ug:orchestrator-workflow` skill" in _hook_context(
        {**following, "source": "compact"}, plugin
    )
    # A skill directory that cannot be created logs once per session, not on every prompt.
    copy.unlink()
    copy.parent.rmdir()
    copy.parent.write_text("not a directory", encoding="utf-8")
    _hook_context(third := {**session, "session_id": "third"}, plugin)
    with caplog.at_level("ERROR", logger=cowork_routing.__name__):
        [_hook_context({**third, "source": "compact"}, plugin) for _ in range(2)]
    assert len([r for r in caplog.records if r.name == cowork_routing.__name__]) == 1


def test_an_unwritable_plugin_keeps_pointing_at_its_stale_skill(configured, monkeypatch, tmp_path):
    # The MDM org plugin is root-owned, so the hook cannot refresh it.
    _oversized_skill(tmp_path, monkeypatch)
    plugin = tmp_path / "plugin"
    cowork_routing.write_plugin(plugin, configured, None)
    copy = plugin / "skills/orchestrator-workflow/SKILL.md"
    copy.write_text("Spawn ug:old.\n", encoding="utf-8")
    monkeypatch.setattr(cowork_routing.os, "access", lambda *args: False)
    text = _compacted_context(configured, plugin)
    assert "Load the `ug:orchestrator-workflow` skill" in text
    assert copy.read_text(encoding="utf-8") == "Spawn ug:old.\n"


def test_a_plugin_without_a_skill_it_cannot_write_gets_the_full_context(
    configured, monkeypatch, tmp_path, caplog
):
    _oversized_skill(tmp_path, monkeypatch)
    plugin = tmp_path / "plugin"
    plugin.write_text("not a directory", encoding="utf-8")
    with caplog.at_level("ERROR", logger=cowork_routing.__name__):
        text = _compacted_context(configured, plugin)
    assert "Load the `ug:orchestrator-workflow` skill" not in text
    assert "Spawn ug:worker" in text
    assert cowork_routing.ORCHESTRATOR_NOTE in text
    assert any(r.levelname == "ERROR" and r.name == cowork_routing.__name__ for r in caplog.records)


def test_plugin_workflow_skill_cannot_trigger_on_its_own(configured, tmp_path):
    # Every Cowork session lists plugin skills, including ones with routing off.
    cowork_routing.write_plugin(tmp_path, configured, None)
    shipped = (tmp_path / "skills/orchestrator-workflow/SKILL.md").read_text(encoding="utf-8")
    frontmatter = shipped.split("---\n")[1]
    assert "user-invocable: false" in frontmatter
    assert "Use by default" not in frontmatter
    # Users type /smart-router on|off; no other skill may share that prefix.
    assert [p.name for p in (tmp_path / "skills").glob("smart-router*")] == ["smart-router"]


def test_unified_smart_router_controls_cowork(cowork_cli):
    runner, root, _ = cowork_cli
    enabled = runner.invoke(cli.app, ["smart-router", "enable", "--all"])
    assert enabled.exit_code == 0, enabled.output
    assert "Not yet supported" in enabled.output and "codex" in enabled.output
    assert state.load_state()[cowork_routing.ENABLED_STATE_KEY] is True
    assert (root / cowork_routing.CONFIG_FILENAME).is_file()
    status = runner.invoke(cli.app, ["smart-router", "status"])
    assert status.exit_code == 0, status.output
    assert "Claude Desktop Cowork: on" in status.output
    assert "Codex CLI: not yet supported" in status.output
    disabled = runner.invoke(cli.app, ["smart-router", "disable", "--all"])
    assert disabled.exit_code == 0, disabled.output
    assert "Not yet supported" not in disabled.output
    assert state.load_state()[cowork_routing.ENABLED_STATE_KEY] is False
    assert not (root / cowork_routing.CONFIG_FILENAME).exists()


def test_unified_smart_router_rejects_unsupported_or_invalid_selections(cowork_cli):
    from rich.text import Text

    runner, root, _ = cowork_cli
    for args, reason in (
        (["--agents", "cowork,codex"], "codex"),
        (["--agents", "cowork,unknown"], "unknown"),
        (["--agents", "cowork", "--all"], "--all"),
        (["--agents", ""], "target"),
        (["--agents", "cowork,"], "target"),
    ):
        result = runner.invoke(cli.app, ["smart-router", "enable", *args])
        assert result.exit_code == 2 and reason in Text.from_ansi(result.output).plain.lower(), (
            result.output
        )
        assert state.load_state()[cowork_routing.ENABLED_STATE_KEY] is False
        assert not (root / cowork_routing.CONFIG_FILENAME).exists()


def test_unified_smart_router_interactive_applies_only_changes(cowork_cli, monkeypatch):
    from ucode.smart_routing import controls

    runner, root, _ = cowork_cli
    monkeypatch.setattr(controls, "has_terminal", lambda: True)
    monkeypatch.setattr("ucode.ui.prompt_for_multi_selection", lambda *args, **kwargs: ["cowork"])
    enabled = runner.invoke(cli.app, ["smart-router"])
    assert enabled.exit_code == 0, enabled.output
    assert (root / cowork_routing.CONFIG_FILENAME).is_file()
    with monkeypatch.context() as unchanged:
        unchanged.setattr(
            cowork, "configure_cowork", lambda *a, **kw: pytest.fail("unexpected refresh")
        )
        assert runner.invoke(cli.app, ["smart-router"]).exit_code == 0
    monkeypatch.setattr("ucode.ui.prompt_for_multi_selection", lambda *args, **kwargs: None)
    cancelled = runner.invoke(cli.app, ["smart-router"])
    assert cancelled.exit_code == 0, cancelled.output
    assert state.load_state()[cowork_routing.ENABLED_STATE_KEY] is True
    monkeypatch.setattr("ucode.ui.prompt_for_multi_selection", lambda *args, **kwargs: [])
    disabled = runner.invoke(cli.app, ["smart-router"])
    assert disabled.exit_code == 0, disabled.output
    assert state.load_state()[cowork_routing.ENABLED_STATE_KEY] is False


@pytest.mark.parametrize("command", [["smart-router"], ["smart-router", "enable"]])
def test_unified_smart_router_picker_aborts_when_the_workspace_changes(
    cowork_cli, monkeypatch, command
):
    from ucode.smart_routing import controls

    runner, root, _ = cowork_cli
    monkeypatch.setattr(controls, "has_terminal", lambda: True)
    shown = state.load_state()

    def switch_workspace(*args, **kwargs):
        # Another terminal selects a different workspace while this picker is open.
        other = state.load_state()
        other["workspace"] = "https://other.example.com"
        other["workspace_id"] = "other-id"
        state.save_state(other)
        return ["cowork"]

    monkeypatch.setattr("ucode.ui.prompt_for_multi_selection", switch_workspace)
    monkeypatch.setattr(
        cowork, "configure_cowork", lambda *a, **kw: pytest.fail("refreshed another workspace")
    )
    result = runner.invoke(cli.app, command)
    assert result.exit_code == 1, result.output
    assert "workspace changed" in result.output
    after = state.load_state()
    assert after["workspace"].startswith("https://other.example.com")
    assert after[cowork_routing.ENABLED_STATE_KEY] is shown[cowork_routing.ENABLED_STATE_KEY]
    assert not (root / cowork_routing.CONFIG_FILENAME).exists()


def test_unified_smart_router_disable_all_is_a_noop_without_cowork(cowork_cli, monkeypatch):
    runner, root, _ = cowork_cli
    saved = state.load_state()
    saved.pop("profile", None)
    state.save_state(saved)
    before = state.load_state()
    assert before[cowork_routing.ENABLED_STATE_KEY] is False
    with monkeypatch.context() as untouched:
        untouched.setattr(cowork, "configure_cowork", lambda *a, **kw: pytest.fail("unexpected"))
        result = runner.invoke(cli.app, ["smart-router", "disable", "--all"])
    assert result.exit_code == 0, result.output
    assert "already off" in result.output
    assert "profile" not in result.output
    assert state.load_state() == before
    assert not (root / cowork_routing.CONFIG_FILENAME).exists()
    # Naming Cowork, or picking it, is the same no-op when it is already off.
    named = runner.invoke(cli.app, ["smart-router", "disable", "--agents", "cowork"])
    assert named.exit_code == 0, named.output
    assert "already off" in named.output
    assert "profile" not in named.output
    from ucode.smart_routing import controls

    monkeypatch.setattr(controls, "has_terminal", lambda: True)
    monkeypatch.setattr("ucode.ui.prompt_for_multi_selection", lambda *a, **kw: ["cowork"])
    picked = runner.invoke(cli.app, ["smart-router", "disable"])
    assert picked.exit_code == 0, picked.output
    assert "already off" in picked.output
    assert state.load_state() == before
    assert not (root / cowork_routing.CONFIG_FILENAME).exists()


def test_unified_smart_router_empty_picker_says_nothing_changed(cowork_cli, monkeypatch):
    from ucode.smart_routing import controls

    runner, _, _ = cowork_cli
    saved = state.load_state()
    monkeypatch.setattr(controls, "has_terminal", lambda: True)
    monkeypatch.setattr("ucode.ui.prompt_for_multi_selection", lambda *a, **kw: [])
    monkeypatch.setattr(cowork, "configure_cowork", lambda *a, **kw: pytest.fail("unexpected"))
    result = runner.invoke(cli.app, ["smart-router", "enable"])
    assert result.exit_code == 0, result.output
    assert "Nothing changed" in result.output
    assert state.load_state() == saved


@pytest.mark.parametrize("keep", [True, False], ids=["kept", "unchecked"])
def test_unified_smart_router_picker_managed_default_cowork(cowork_cli, monkeypatch, keep):
    from ucode.smart_routing import controls

    runner, root, _ = cowork_cli
    saved = state.load_state()
    saved.pop(cowork_routing.ENABLED_STATE_KEY)
    state.save_state(saved)
    managed_config.save_managed_state(
        WORKSPACE,
        {
            "enabled_agents": [
                {
                    "agent": "CODING_AGENT_CLAUDE_CODE",
                    "config": {"smart_routing": {"enabled": True}},
                }
            ]
        },
    )
    assert (
        "Cowork: on (managed default)" in runner.invoke(cli.app, ["smart-router", "status"]).output
    )
    assert cowork.configure_cowork(state.load_state(), [])
    shown = {}

    def pick(prompt, options, preselected=None):
        shown["preselected"] = preselected
        return ["cowork"] if keep else []

    monkeypatch.setattr(controls, "has_terminal", lambda: True)
    monkeypatch.setattr("ucode.ui.prompt_for_multi_selection", pick)
    result = runner.invoke(cli.app, ["smart-router"])
    assert result.exit_code == 0, result.output
    assert shown["preselected"] == {"cowork"}
    assert "Unchecking it saves an override" in result.output
    after = state.load_state()
    if keep:
        # Keeping the managed default checked saves no preference.
        assert cowork_routing.ENABLED_STATE_KEY not in after
    else:
        assert after[cowork_routing.ENABLED_STATE_KEY] is False
        assert not (root / cowork_routing.CONFIG_FILENAME).exists()
        status = runner.invoke(cli.app, ["smart-router", "status"])
        assert "Cowork: off (preference)" in status.output


def test_smart_router_noninteractive_help():
    result = CliRunner().invoke(cli.app, ["smart-router"])
    assert result.exit_code == 0, result.output
    assert "demo" in result.output and "status" in result.output


@pytest.mark.parametrize(("stdin_tty", "stdout_tty"), [(True, False), (False, True)])
def test_smart_router_prints_help_without_a_full_terminal(monkeypatch, stdin_tty, stdout_tty):
    # `ug smart-router | cat` has a keyboard but no screen, so it must not open the picker.
    from types import SimpleNamespace

    from ucode.smart_routing import controls

    monkeypatch.setattr(
        controls,
        "sys",
        SimpleNamespace(
            stdin=SimpleNamespace(isatty=lambda: stdin_tty),
            stdout=SimpleNamespace(isatty=lambda: stdout_tty),
        ),
    )
    assert not controls.has_terminal()
    monkeypatch.setattr(
        "ucode.ui.prompt_for_multi_selection", lambda *a, **kw: pytest.fail("picker opened")
    )
    result = CliRunner().invoke(cli.app, ["smart-router"])
    assert result.exit_code == 0, result.output
    assert "status" in result.output
