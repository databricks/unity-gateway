"""Tests for the command that routes a Codex app-server's first prompt."""

from __future__ import annotations

import json
import urllib.error
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from ucode import cli, config_io
from ucode.constants import SMART_ROUTING_ENV_KEYS
from ucode.smart_routing import codex_routing, session_env

WS = "https://example.databricks.com"
PROMPT = "Fix the flaky scheduler test\n" + "x" * 5000
MODELS = ["system.ai.gpt-5-6-luna", "system.ai.gpt-5-6-sol"]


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
    args = ["smart-router-route", "--host", WS]
    for model in MODELS:
        args += ["--model", model]
    return CliRunner().invoke(cli.app, args, input=prompt)


def test_prints_the_routed_codex_model(session_controls, monkeypatch):
    requests = []

    def fake_urlopen(request, timeout):
        requests.append((json.loads(request.data), request.headers["Authorization"], timeout))
        return _Response(
            {
                "route_selection": [
                    {"route_option": {"model": "system.ai.gpt-5-6-sol", "harness": "codex"}}
                ],
                "rationale": "Needs the strongest coding model.",
            }
        )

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
    assert timeout == codex_routing.REQUEST_TIMEOUT_S
    log = (config_io.APP_DIR / "codex-first-prompt-route.log").read_text()
    assert "[ROUTE] selected 'gpt-5.6-sol'" in log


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


def test_keeps_the_model_of_a_session_whose_routing_was_turned_off(session_controls, monkeypatch):
    session_controls.write_text(json.dumps(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")))
    token = Mock(side_effect=AssertionError("routing is off, so no token is needed"))
    monkeypatch.setattr(cli, "_router_hook_token", token)
    monkeypatch.setattr(
        codex_routing.urllib.request,
        "urlopen",
        Mock(side_effect=AssertionError("routing is off, so the router isn't asked")),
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
