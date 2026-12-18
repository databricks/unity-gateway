"""The Claude prompt route bounds total latency and discards late decisions."""

import json
import sys
import threading
import time

import pytest
from typer.testing import CliRunner

from ucode import cli, metrics
from ucode.constants import AGENT_CLAUDE
from ucode.smart_routing import deadline as routing_deadline
from ucode.smart_routing import prompt_route, routing, v2

if sys.platform != "win32":
    from ucode.smart_routing import claude_hooks, claude_pty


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


@pytest.fixture
def misses(monkeypatch):
    recorded = []
    monkeypatch.setattr(
        metrics, "failure", lambda operation, error, **labels: recorded.append((operation, labels))
    )
    return recorded


@pytest.fixture
def release():
    event = threading.Event()
    yield event
    event.set()


@pytest.mark.parametrize("stalled_stage", ["auth", "selection"])
def test_stalled_auth_or_router_is_abandoned_at_the_budget(
    monkeypatch, misses, release, stalled_stage
):
    monkeypatch.setattr(prompt_route, "CLAUDE_PROMPT_ROUTE_BUDGET_S", 0.05)
    selections = []

    def token(*args, **kwargs):
        if stalled_stage == "auth":
            release.wait(5)
        return "token"

    def select(*args, **kwargs):
        selections.append(True)
        release.wait(5)
        return routing.RoutingDecision(model="late", rationale=""), None

    monkeypatch.setattr(prompt_route, "router_hook_token", token)
    monkeypatch.setattr(
        "ucode.smart_routing.attachment_context.routing_payload", lambda *a, **k: None
    )
    monkeypatch.setattr(v2, "request_claude_routing_decision", select)
    assert _call() is None
    assert bool(selections) is (stalled_stage == "selection")
    assert misses == [
        (
            metrics.ROUTING_DECISION_OPERATION,
            {"continued_with_fallback": True, "routing_trigger": "first_prompt"},
        )
    ]


def test_print_mode_stalled_router_returns_fallback_within_budget(monkeypatch, misses, release):
    monkeypatch.setattr(prompt_route, "CLAUDE_PROMPT_ROUTE_BUDGET_S", 0.05)
    monkeypatch.setattr(v2, "routing_payload_within", lambda timeout, *a, **k: (None, timeout))

    def select(*args, **kwargs):
        release.wait(2)
        return routing.RoutingDecision(model="late", rationale=""), None

    monkeypatch.setattr(v2, "request_claude_routing_decision", select)
    catalog = v2.AnthropicModelCatalog(model_ids=["model"], model_id_to_display_name={})
    start = time.monotonic()
    result = v2._route_print_mode_prompt(
        {"workspace": "https://routing.invalid"}, "token", "hello", catalog, str
    )
    assert result is None
    assert misses == [
        (
            metrics.ROUTING_DECISION_OPERATION,
            {"continued_with_fallback": True, "routing_trigger": "first_prompt"},
        )
    ]
    assert time.monotonic() - start < 1


@pytest.mark.skipif(sys.platform == "win32", reason="Claude PTY routing is POSIX-only")
def test_first_prompt_hook_uses_ten_second_budget(monkeypatch):
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    client = MagicMock()
    client.makefile.return_value.__enter__.return_value.readline.return_value = (
        b'{"action":"allow"}'
    )
    monkeypatch.setattr(claude_pty, "time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(
        claude_pty, "socket", SimpleNamespace(AF_UNIX=1, SOCK_STREAM=1, socket=lambda *_: client)
    )
    result = CliRunner().invoke(
        cli.app,
        ["claude-router-hook", "route-first-prompt", "--socket", "/tmp/test.sock"],
        input=json.dumps({"prompt": "hello"}),
    )
    assert result.exit_code == 0, result.output
    assert json.loads(client.sendall.call_args.args[0])["deadline"] == 110.0
    client.settimeout.assert_called_with(10.0)


def _ask(path, deadline, prompt="hello"):
    import socket

    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(2)
        client.connect(str(path))
        request = {"method": "route_first_prompt", "prompt": prompt, "deadline": deadline}
        client.sendall((json.dumps(request) + "\n").encode())
        return json.loads(client.makefile("rb").readline())


@pytest.mark.skipif(sys.platform == "win32", reason="Claude PTY routing is POSIX-only")
@pytest.mark.parametrize("initially_expired", [True, False])
def test_socket_never_blocks_or_replays_after_deadline(
    tmp_path, misses, release, initially_expired
):
    path = tmp_path / "hold.sock"
    ready, stop = threading.Event(), threading.Event()
    blocked = []
    calls = []

    def route(*args):
        calls.append(True)
        release.wait(5)
        return claude_pty.FirstPromptRoute(model="sonnet", display_model="sonnet", rationale="")

    thread = claude_pty.serve_first_prompt_socket(
        path, route, lambda *args: blocked.append(args), stop, ready=ready
    )
    assert ready.wait(2)
    try:
        deadline = time.monotonic() + (
            -1 if initially_expired else claude_pty.FIRST_PROMPT_REPLY_MARGIN_S + 0.2
        )
        assert _ask(path, deadline)["action"] == "allow"
        # The stalled router no longer holds the serve thread: the next request is answered.
        assert _ask(path, time.monotonic() + 5)["action"] == "allow"
        assert claude_hooks.held_prompt_record(path).read_text() == claude_hooks.HOLD_FAILED
        assert not blocked
        assert bool(calls) is not initially_expired
        assert bool(misses) is not initially_expired
    finally:
        release.set()
        stop.set()
        thread.join(2)


@pytest.mark.skipif(sys.platform == "win32", reason="Claude PTY routing is POSIX-only")
@pytest.mark.parametrize("prompt", ["/help", "", "  "])
def test_expired_non_routable_prompt_does_not_consume_attempt(tmp_path, prompt):
    path = tmp_path / "hold.sock"
    ready, stop = threading.Event(), threading.Event()
    blocked = []
    thread = claude_pty.serve_first_prompt_socket(
        path,
        lambda *_args: claude_pty.FirstPromptRoute(
            model="sonnet", display_model="sonnet", rationale=""
        ),
        lambda *args: blocked.append(args),
        stop,
        ready=ready,
    )
    assert ready.wait(2)
    try:
        assert _ask(path, time.monotonic() - 1, prompt)["action"] == "allow"
        assert _ask(path, time.monotonic() + 5)["action"] == "block"
        assert _ask(path, time.monotonic() + 5)["action"] == "allow"
        assert blocked == [("hello", "sonnet")]
    finally:
        stop.set()
        thread.join(2)


@pytest.mark.skipif(sys.platform == "win32", reason="Claude PTY routing is POSIX-only")
def test_socket_passes_reply_cutoff_to_router(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(claude_pty, "time", SimpleNamespace(monotonic=lambda: 95.0))
    path = tmp_path / "hold.sock"
    ready, stop = threading.Event(), threading.Event()
    deadlines = []

    def route(_prompt, _session_id, deadline):
        deadlines.append(deadline)
        return claude_pty.FirstPromptRoute(model="sonnet", display_model="sonnet", rationale="")

    thread = claude_pty.serve_first_prompt_socket(
        path, route, lambda *_args: None, stop, ready=ready
    )
    assert ready.wait(2)
    try:
        assert _ask(path, 100.0)["action"] == "block"
        assert deadlines == [99.9]
    finally:
        stop.set()
        thread.join(2)


def test_pty_route_selection_timeout_uses_remaining_deadline(monkeypatch):
    from types import SimpleNamespace

    now = [95.0]
    monkeypatch.setattr(v2, "time", SimpleNamespace(monotonic=lambda: now[0]))
    timeouts = []

    def attachments(timeout, *args, **kwargs):
        now[0] = 96.0
        return None, timeout

    def select(*args, **kwargs):
        timeouts.append(kwargs["timeout"])
        return routing.RoutingDecision(model="model", rationale=""), None

    monkeypatch.setattr(v2, "routing_payload_within", attachments)
    monkeypatch.setattr(v2, "request_claude_routing_decision", select)
    result = v2._route_claude_prompt(
        {"workspace": "https://routing.invalid"}, "token", "hello", ["model"], deadline=100.0
    )
    assert result.model == "model"
    assert timeouts == [4.0]


def test_pty_route_skips_selection_when_attachments_exhaust_deadline(monkeypatch):
    from types import SimpleNamespace

    now = [95.0]
    monkeypatch.setattr(v2, "time", SimpleNamespace(monotonic=lambda: now[0]))
    selections = []

    def attachments(timeout, *args, **kwargs):
        now[0] = 100.0
        return None, timeout

    monkeypatch.setattr(v2, "routing_payload_within", attachments)
    monkeypatch.setattr(v2, "request_claude_routing_decision", lambda *a, **k: selections.append(1))
    with pytest.raises(RuntimeError, match="deadline expired"):
        v2._route_claude_prompt(
            {"workspace": "https://routing.invalid"}, "token", "hello", ["model"], deadline=100.0
        )
    assert not selections


@pytest.mark.skipif(sys.platform == "win32", reason="Claude PTY routing is POSIX-only")
def test_socket_discards_pick_inside_reply_margin(tmp_path, monkeypatch):
    from types import SimpleNamespace

    now = [99.0]
    monkeypatch.setattr(claude_pty, "time", SimpleNamespace(monotonic=lambda: now[0]))
    path = tmp_path / "hold.sock"
    ready, stop = threading.Event(), threading.Event()
    blocked = []

    def route(*args):
        now[0] = 99.95
        return claude_pty.FirstPromptRoute(model="sonnet", display_model="sonnet", rationale="")

    thread = claude_pty.serve_first_prompt_socket(
        path, route, lambda *args: blocked.append(args), stop, ready=ready
    )
    assert ready.wait(2)
    try:
        assert _ask(path, 100.0)["action"] == "allow"
        assert _ask(path, 101.0)["action"] == "allow"
        assert claude_hooks.held_prompt_record(path).read_text() == claude_hooks.HOLD_FAILED
        assert not blocked
    finally:
        stop.set()
        thread.join(2)


def test_short_budget_still_allows_fast_credential_refresh(monkeypatch):
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.delenv("OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(prompt_route, "_refresh_token_child", lambda *a, **k: "fresh")
    deadline = time.monotonic() + 1
    host = "https://routing.invalid"
    short = prompt_route.router_hook_token(host, None, False, deadline, allow_short_refresh=True)
    default = prompt_route.router_hook_token(host, None, False, deadline)
    assert short == "fresh"
    assert default is None


@pytest.mark.parametrize("selection_started", [True, False])
def test_deadline_miss_is_recorded_once(misses, release, selection_started):
    def call():
        if selection_started:
            assert routing_deadline.miss_owner.get().begin_selection()
        release.wait(5)

    assert (
        routing_deadline.run_with_deadline(call, time.monotonic() + 0.05, message="missed") is None
    )
    # The boundary reports the miss once, whether or not a selection had started.
    assert len(misses) == 1


def test_worker_ended_by_a_base_exception_fails_open():
    def call():
        raise SystemExit(1)

    assert routing_deadline.run_with_deadline(call, time.monotonic() + 5, message=None) is None


def test_hook_budget_keeps_a_margin_before_the_native_cutoff():
    """The reply is written before the native cutoff, so the hook's budget stops one margin
    early; a cutoff already past leaves no budget at all."""
    import time

    from ucode.smart_routing import prompt_route

    now_ms = time.time() * 1000
    ahead = prompt_route.hook_budget_s({"_routing_cutoff_epoch_ms": now_ms + 5000}, default_s=10.0)
    assert 4.0 < ahead <= 4.5 + 0.1
    assert (
        prompt_route.hook_budget_s({"_routing_cutoff_epoch_ms": now_ms - 1000}, default_s=10.0)
        == 0.0
    )
    assert prompt_route.hook_budget_s({}, default_s=10.0) == 10.0
