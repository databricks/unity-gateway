"""The Claude prompt route bounds total latency and discards late decisions."""

import json
import sys
import time

import pytest
from typer.testing import CliRunner

from ucode import cli
from ucode.constants import AGENT_CLAUDE
from ucode.smart_routing import prompt_route, routing, v2

if sys.platform != "win32":
    from ucode.smart_routing import claude_pty


def _call():
    return prompt_route.prompt_route_decision(
        {"prompt": "inspect parser", "session_id": "s1"},
        AGENT_CLAUDE,
        "https://routing.invalid",
        None,
        False,
        ["model"],
        None,
    )


@pytest.mark.parametrize("auth_delay", [0.0, 0.08])
def test_auth_and_noncooperative_router_share_budget(monkeypatch, auth_delay):
    monkeypatch.setattr(prompt_route, "CLAUDE_PROMPT_ROUTE_BUDGET_S", 0.18, raising=False)
    monkeypatch.setattr(
        prompt_route, "_router_hook_token", lambda *a, **k: (time.sleep(auth_delay), "token")[1]
    )
    monkeypatch.setattr(
        "ucode.smart_routing.attachment_context.routing_payload", lambda *a, **k: None
    )

    def slow(*args, **kwargs):
        time.sleep(0.4)
        return routing.RoutingDecision(model="late", rationale=""), None

    monkeypatch.setattr(v2, "request_claude_routing_decision", slow)
    start = time.monotonic()
    assert _call() is None
    assert time.monotonic() - start < 0.32


def test_late_selector_return_is_not_published(monkeypatch):
    monkeypatch.setattr(prompt_route, "CLAUDE_PROMPT_ROUTE_BUDGET_S", 0.1, raising=False)
    monkeypatch.setattr(prompt_route, "_router_hook_token", lambda *a, **k: "token")
    monkeypatch.setattr(
        "ucode.smart_routing.attachment_context.routing_payload", lambda *a, **k: None
    )
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *a, **k: (
            time.sleep(0.2),
            (routing.RoutingDecision(model="late", rationale=""), None),
        )[1],
    )
    assert _call() is None


@pytest.mark.skipif(sys.platform == "win32", reason="Claude PTY routing is POSIX-only")
def test_first_prompt_hook_uses_ten_second_budget(monkeypatch):
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    captured = []
    monkeypatch.setattr(
        claude_pty,
        "request_first_prompt_route",
        lambda path, payload, *, timeout: captured.append(timeout),
    )
    result = CliRunner().invoke(
        cli.app,
        ["claude-router-hook", "route-first-prompt", "--socket", "/tmp/test.sock"],
        input=json.dumps({"prompt": "hello"}),
    )
    assert result.exit_code == 0, result.output
    assert captured == [10.0]


@pytest.mark.skipif(sys.platform == "win32", reason="Claude PTY routing is POSIX-only")
@pytest.mark.parametrize("initially_expired", [True, False])
def test_socket_never_blocks_or_replays_after_deadline(tmp_path, initially_expired):
    import socket
    import threading

    path = tmp_path / "hold.sock"
    ready, stop = threading.Event(), threading.Event()
    blocked = []
    calls = []

    def route(*args):
        calls.append(True)
        time.sleep(0.15)
        return claude_pty.FirstPromptRoute(model="sonnet", display_model="sonnet", rationale="")

    thread = claude_pty.serve_first_prompt_socket(
        path, route, lambda *args: blocked.append(args), stop, ready=ready
    )
    assert ready.wait(2)
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(2)
            client.connect(str(path))
            request = {
                "method": "route_first_prompt",
                "prompt": "hello",
                "deadline": time.monotonic() + (-1 if initially_expired else 0.05),
            }
            client.sendall((json.dumps(request) + "\n").encode())
            response = json.loads(client.makefile("rb").readline())
        assert response["action"] == "allow"
        assert not blocked
        assert bool(calls) is not initially_expired
    finally:
        stop.set()
        thread.join(2)


def test_short_budget_still_allows_fast_credential_refresh(monkeypatch):
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.delenv("OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(prompt_route, "_refresh_token_child", lambda *a, **k: "fresh")
    deadline = time.monotonic() + 1
    assert (
        prompt_route._router_hook_token(
            "https://routing.invalid", None, False, deadline, allow_short_refresh=True
        )
        == "fresh"
    )
    assert prompt_route._router_hook_token("https://routing.invalid", None, False, deadline) is None


def test_auth_cannot_start_selection_after_deadline(monkeypatch):
    import threading

    monkeypatch.setattr(prompt_route, "CLAUDE_PROMPT_ROUTE_BUDGET_S", 0.1)
    finished = threading.Event()
    routed = []

    def slow_auth(*args, **kwargs):
        time.sleep(0.2)
        finished.set()
        return "token"

    monkeypatch.setattr(prompt_route, "_router_hook_token", slow_auth)
    monkeypatch.setattr(v2, "request_claude_routing_decision", lambda *a, **k: routed.append(True))
    started = time.monotonic()
    assert _call() is None
    assert time.monotonic() - started < 0.18
    assert finished.wait(1)
    assert not routed
