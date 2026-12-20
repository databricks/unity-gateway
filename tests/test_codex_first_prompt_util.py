"""Tests for the command that routes a Codex app-server's first prompt."""

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
from unittest.mock import Mock

import pytest
from databricks.sdk import oauth
from typer.testing import CliRunner

from ucode import cli, custom_oauth, state
from ucode.constants import SMART_ROUTING_ENV_KEYS
from ucode.smart_routing import codex_first_prompt_util, codex_routing, session_env

WS = "https://example.databricks.com"
PROMPT = "Fix the flaky scheduler test\n" + "x" * 5000
MODELS = ["system.ai.gpt-5-6-luna", "system.ai.gpt-5-6-sol"]
ROUTER_PICK = {
    "route_selection": [{"route_option": {"model": "system.ai.gpt-5-6-sol", "harness": "codex"}}],
    "rationale": "Needs the strongest coding model.",
}


class _Response:
    def __init__(self, payload: dict):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


@pytest.fixture
def session_controls(tmp_path, monkeypatch):
    """A session whose launch routes the first prompt, with no session overrides yet."""
    controls = tmp_path / "controls.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "0")
    return controls


def _route(prompt: str = PROMPT):
    args = ["smart-router-first-prompt-route", "--host", WS]
    for model in MODELS:
        args += ["--model", model]
    return CliRunner().invoke(cli.app, args, input=prompt)


def test_prints_the_routed_codex_model(session_controls, monkeypatch):
    requests = []

    def fake_urlopen(request, timeout):
        requests.append((json.loads(request.data), request.headers["Authorization"], timeout))
        return _Response(ROUTER_PICK)

    monkeypatch.setattr(cli, "_router_hook_token", lambda host, profile, use_pat: "token")
    monkeypatch.setattr(codex_routing.urllib.request, "urlopen", fake_urlopen)

    result = _route()

    assert result.exit_code == 0, result.output
    # Codex's own slug for the router's pick, as the terminal interposer switches to.
    assert result.stdout == "gpt-5.6-sol\n"
    [(body, authorization, timeout)] = requests
    assert body["task"] == {"prompt": PROMPT}
    assert body["route_options"] == [{"model": model, "harness": "codex"} for model in MODELS]
    assert authorization == "Bearer token"
    assert 0 < timeout <= codex_routing.REQUEST_TIMEOUT_S


def test_signs_in_through_the_databricks_cli_like_its_launch(tmp_path, monkeypatch):
    state.save_state(
        {
            "workspace": WS,
            "custom_oauth": {
                "client_id": "launcher-app",
                "redirect_url": "http://localhost:8020",
                "scopes": ["offline_access", "all-apis"],
                "profile": "launcher-login",
            },
        }
    )
    routing_file = tmp_path / "routing.json"
    launch_env = {
        "ENABLE_SMART_ROUTING_V2": "1",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0",
        custom_oauth.CUSTOM_OAUTH_CLI_ENV_VAR: "1",
    }
    monkeypatch.setenv(codex_first_prompt_util.ROUTING_FILE_ENV_VAR, str(routing_file))
    for key, value in launch_env.items():
        monkeypatch.setenv(key, value)
    codex_first_prompt_util.write_routing_file({"workspace": WS}, MODELS)
    routing = json.loads(routing_file.read_text())
    # The client runs the command without the launch's environment or token.
    for key in [*launch_env, "OAUTH_TOKEN", "DATABRICKS_BEARER"]:
        monkeypatch.delenv(key, raising=False)
    cli_logins = []
    authorizations = []

    def databricks_cli_token(workspace, profile, *, force_refresh):
        cli_logins.append((profile, force_refresh))
        return "cli-token"

    def fake_urlopen(request, timeout):
        authorizations.append(request.headers["Authorization"])
        return _Response(ROUTER_PICK)

    monkeypatch.setattr(custom_oauth, "get_databricks_token", databricks_cli_token)
    monkeypatch.setattr(
        oauth,
        "get_workspace_endpoints",
        Mock(side_effect=AssertionError("the SDK sign-in waits on a browser")),
    )
    monkeypatch.setattr(codex_routing.urllib.request, "urlopen", fake_urlopen)

    command = routing["command"]
    args = command[command.index(codex_first_prompt_util.ROUTE_COMMAND) :]
    result = CliRunner().invoke(cli.app, args, input=PROMPT, env=routing["env"])

    assert result.exit_code == 0, result.output
    assert result.stdout == "gpt-5.6-sol\n"
    # No stale launch token to replace, so the CLI's cached token isn't skipped.
    assert cli_logins == [("launcher-login", False)]
    assert authorizations == ["Bearer cli-token"]


@pytest.mark.parametrize(
    "failure",
    [urllib.error.URLError("timed out"), urllib.error.HTTPError(WS, 503, "busy", {}, None)],
    ids=["unreachable", "server-error"],
)
def test_prints_nothing_when_the_router_fails(session_controls, monkeypatch, failure):
    def fake_urlopen(request, timeout):
        raise failure

    monkeypatch.setattr(cli, "_router_hook_token", lambda host, profile, use_pat: "token")
    monkeypatch.setattr(codex_routing.urllib.request, "urlopen", fake_urlopen)

    result = _route()

    assert result.exit_code == 0, result.output
    assert result.stdout == ""


@pytest.mark.parametrize(
    "controls",
    [json.dumps(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")), "{not json"],
    ids=["turned-off", "unreadable"],
)
def test_keeps_the_model_unless_the_session_controls_allow_routing(
    session_controls, monkeypatch, controls
):
    session_controls.write_text(controls)
    token = Mock(side_effect=AssertionError("routing may be off, so no token is needed"))
    monkeypatch.setattr(cli, "_router_hook_token", token)
    monkeypatch.setattr(
        codex_routing.urllib.request,
        "urlopen",
        Mock(side_effect=AssertionError("routing may be off, so the router isn't asked")),
    )

    result = _route()

    assert result.exit_code == 0, result.output
    assert result.stdout == ""


def test_prints_nothing_without_a_workspace_token(session_controls, monkeypatch):
    monkeypatch.setattr(cli, "_router_hook_token", lambda host, profile, use_pat: None)
    monkeypatch.setattr(
        codex_routing.urllib.request,
        "urlopen",
        Mock(side_effect=AssertionError("no token, so the router isn't asked")),
    )

    result = _route()

    assert result.exit_code == 0, result.output
    assert result.stdout == ""


def test_an_unwritable_routing_file_only_warns(tmp_path, monkeypatch):
    warnings = []
    monkeypatch.setattr(codex_first_prompt_util, "print_warning_err", warnings.append)
    # A directory, which the file can't replace.
    monkeypatch.setenv(codex_first_prompt_util.ROUTING_FILE_ENV_VAR, str(tmp_path))
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "0")

    codex_first_prompt_util.write_routing_file({"workspace": WS}, MODELS)

    [warning] = warnings
    assert str(tmp_path) in warning


def test_the_routing_file_carries_the_attachment_opt_out(tmp_path, monkeypatch):
    routing_file = tmp_path / "routing.json"
    monkeypatch.setenv(codex_first_prompt_util.ROUTING_FILE_ENV_VAR, str(routing_file))
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "0")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT", "0")
    codex_first_prompt_util.write_routing_file({"workspace": WS}, MODELS)
    routing = json.loads(routing_file.read_text())
    assert routing["env"]["ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT"] == "0"


def test_the_written_command_runs_in_its_own_process(tmp_path, monkeypatch):
    routing_file = tmp_path / "routing.json"
    monkeypatch.setenv(codex_first_prompt_util.ROUTING_FILE_ENV_VAR, str(routing_file))
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "0")
    codex_first_prompt_util.write_routing_file({"workspace": WS}, MODELS)
    routing = json.loads(routing_file.read_text())
    home = tmp_path / "home"
    (home / ".ucode").mkdir(parents=True)
    # A client may run it from a checkout that holds another `ucode` package.
    checkout = tmp_path / "checkout"
    (checkout / "ucode").mkdir(parents=True)
    (checkout / "ucode" / "__init__.py").write_text("raise SystemExit('checkout ucode ran')\n")

    result = subprocess.run(
        routing["command"],
        input="",
        cwd=checkout,
        env={
            **os.environ,
            **routing["env"],
            "HOME": str(home),
            "USERPROFILE": str(home),
            # Keeps the test from starting a telemetry exporter.
            "UG_ENABLE_METRICS_EXPORT": "0",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    # A command that never ran also exits 0 with no output; only the route writes this log.
    assert (home / ".ucode" / "codex-first-prompt-route.log").read_text()


def test_write_routing_file_skips_when_model_is_pinned(tmp_path, monkeypatch):
    routing_file = tmp_path / "routing.json"
    monkeypatch.setenv(codex_first_prompt_util.ROUTING_FILE_ENV_VAR, str(routing_file))
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "0")

    codex_first_prompt_util.write_routing_file({"workspace": WS}, MODELS, pinned=True)

    assert not routing_file.exists()
    assert codex_first_prompt_util.ROUTING_FILE_ENV_VAR not in os.environ
