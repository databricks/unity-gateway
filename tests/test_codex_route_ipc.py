"""Bounded route-only IPC used by protected Codex hooks."""

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from ucode.constants import ENABLE_SMART_ROUTING_ENV_VAR, ENABLE_SUBAGENT_ROUTING_ENV_VAR
from ucode.os_compatibility import subprocess_cross_os
from ucode.smart_routing import (
    codex_route_ipc,
    codex_routing,
    prompt_route,
    routing,
    session_env,
)

HOST = "https://example.databricks.com"
BEARER = "launch-context-bearer-must-not-cross-ipc"
HAS_UNIX_SOCKETS = os.name != "nt" and hasattr(socket, "AF_UNIX")


@pytest.fixture
def unix_ipc(monkeypatch):
    if not HAS_UNIX_SOCKETS:
        pytest.skip("requires POSIX Unix sockets")
    monkeypatch.setattr(codex_route_ipc, "is_supported", lambda: True)


def _launch(*, prompt_route_launch=False):
    return {
        "protocol": 1,
        "pid": os.getpid(),
        "host": HOST,
        "profile": "isaac-profile",
        "use_pat": False,
        "provider": "fixed-provider",
        "models": ["model-a", "model-b"],
        "prompt_route_launch": prompt_route_launch,
    }


def _request(capability, *, purpose="subagent", models=None):
    return {
        "protocol": codex_route_ipc._PROTOCOL,
        "capability": capability,
        "purpose": purpose,
        "task": "bounded route task",
        "models": models or ["model-a"],
        "session_id": "session-1",
        "agent_id": "agent-1",
        "attachment_context": None,
    }


def test_route_ipc_pins_auth_route_and_launch_models_and_returns_no_bearer(
    tmp_path, monkeypatch, unix_ipc
):
    monkeypatch.setattr(codex_route_ipc, "tempfile", SimpleNamespace(gettempdir=lambda: "/tmp"))
    monkeypatch.setenv("DATABRICKS_BEARER_COMMAND", "/ordinary-user/auth-provider")
    monkeypatch.setenv("PATH", "/ordinary-user/bin")
    auth_calls = []
    route_calls = []

    def get_token(host, profile, use_pat, deadline, **kwargs):
        auth_calls.append(
            (
                host,
                profile,
                use_pat,
                os.environ.get("DATABRICKS_BEARER_COMMAND"),
                os.environ["PATH"],
            )
        )
        return BEARER

    def select(host, token, task, models, **kwargs):
        route_calls.append((host, token, task, models, kwargs["provider"]))
        return routing.RoutingDecision(model="model-a", rationale="safe model"), None

    monkeypatch.setattr(prompt_route, "router_hook_token", get_token)
    monkeypatch.setattr(codex_routing, "request_routing_decision", select)
    monkeypatch.setattr(routing, "configured_policy_version", lambda: None)
    monkeypatch.setattr(
        session_env,
        "effective_environment",
        lambda **_kwargs: {ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1"},
    )
    server = codex_route_ipc.CodexRouteDecisionServer(_launch()).start()
    try:
        configuration = json.loads(server.environment_value)
        assert set(configuration) == {"socket", "capability"}
        assert server.directory.stat().st_mode & 0o777 == 0o700
        assert server.socket_path.stat().st_mode & 0o777 == 0o600

        decision, reason = codex_route_ipc.request_route_decision(
            configuration,
            purpose="subagent",
            task="bounded route task",
            models=["model-a"],
            session_id="session-1",
            agent_id="agent-1",
        )

        assert reason is None
        assert decision == routing.RoutingDecision(model="model-a", rationale="safe model")
        assert auth_calls == [
            (HOST, "isaac-profile", False, "/ordinary-user/auth-provider", "/ordinary-user/bin")
        ]
        assert route_calls == [(HOST, BEARER, "bounded route task", ["model-a"], "fixed-provider")]
        assert BEARER not in json.dumps(decision.__dict__)
        response = server._handle(_request(server.capability))
        assert BEARER not in json.dumps(response)
    finally:
        server.stop()

    assert not server.directory.exists()


def test_route_ipc_keeps_concurrent_expired_auth_requests_isolated(tmp_path, monkeypatch, unix_ipc):
    monkeypatch.setattr(codex_route_ipc, "tempfile", SimpleNamespace(gettempdir=lambda: "/tmp"))
    monkeypatch.setenv("OAUTH_TOKEN", "expired-launch-token")
    monkeypatch.setenv("DATABRICKS_BEARER_COMMAND", "/ordinary-user/auth-provider")
    monkeypatch.setenv("PATH", "/ordinary-user/bin")
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.setattr(prompt_route, "_oauth_token_is_fresh", lambda _token: False)
    monkeypatch.setattr(
        session_env,
        "effective_environment",
        lambda **_kwargs: {ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1"},
    )
    refreshes = []
    selections = []
    refresh_barrier = threading.Barrier(2)
    refresh_lock = threading.Lock()

    def refresh(host, profile, *, force_refresh, deadline):
        with refresh_lock:
            token = f"refreshed-token-{len(refreshes)}"
            refreshes.append(
                (
                    host,
                    profile,
                    force_refresh,
                    os.environ["DATABRICKS_BEARER_COMMAND"],
                    os.environ["PATH"],
                )
            )
        refresh_barrier.wait(timeout=2)
        return token

    def select(host, token, task, models, **kwargs):
        selections.append((host, token, task, tuple(models), kwargs["provider"]))
        return routing.RoutingDecision(model=models[0], rationale=task), None

    monkeypatch.setattr(prompt_route, "_refresh_token_child", refresh)
    monkeypatch.setattr(codex_routing, "request_routing_decision", select)
    monkeypatch.setattr(routing, "configured_policy_version", lambda: None)
    server = codex_route_ipc.CodexRouteDecisionServer(_launch()).start()
    configuration = json.loads(server.environment_value)

    def request(task, model):
        return codex_route_ipc.request_route_decision(
            configuration,
            purpose="subagent",
            task=task,
            models=[model],
            session_id=f"session-{task}",
            agent_id=f"agent-{task}",
        )

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(
                executor.map(
                    lambda args: request(*args),
                    [("task-a", "model-a"), ("task-b", "model-b")],
                )
            )
        assert [decision.model for decision, _reason in results] == ["model-a", "model-b"]
        assert all(reason is None for _decision, reason in results)
        assert refreshes == [
            (HOST, "isaac-profile", True, "/ordinary-user/auth-provider", "/ordinary-user/bin"),
            (HOST, "isaac-profile", True, "/ordinary-user/auth-provider", "/ordinary-user/bin"),
        ]
        assert {(task, models[0]) for _host, _token, task, models, _provider in selections} == {
            ("task-a", "model-a"),
            ("task-b", "model-b"),
        }
    finally:
        server.stop()


@pytest.mark.parametrize("field", ["host", "headers", "bearer_command", "path", "arguments"])
def test_route_ipc_rejects_caller_supplied_auth_or_routing_controls(field):
    request = _request("capability")
    request[field] = "caller-controlled"
    with pytest.raises(ValueError, match="invalid Codex route request"):
        codex_route_ipc._validate_request(
            request, capability="capability", launch_models=["model-a", "model-b"]
        )


def test_route_ipc_cannot_enable_prompt_routing_disabled_by_launch(tmp_path, monkeypatch, unix_ipc):
    monkeypatch.setattr(codex_route_ipc, "tempfile", SimpleNamespace(gettempdir=lambda: "/tmp"))
    server = codex_route_ipc.CodexRouteDecisionServer(_launch(prompt_route_launch=False)).start()
    monkeypatch.setattr(
        server,
        "_select",
        lambda _request: pytest.fail("disabled prompt route must not reach the router"),
    )
    try:
        result = server._handle(_request(server.capability, purpose="prompt"))
        assert result == {
            "protocol": codex_route_ipc._PROTOCOL,
            "decision": None,
            "reason": None,
        }
    finally:
        server.stop()


def test_route_ipc_honors_explicit_subagent_disable_before_auth(tmp_path, monkeypatch, unix_ipc):
    monkeypatch.setattr(
        codex_route_ipc,
        "tempfile",
        SimpleNamespace(gettempdir=lambda: "/tmp"),
    )
    monkeypatch.setattr(
        session_env,
        "effective_environment",
        lambda **_kwargs: {
            ENABLE_SMART_ROUTING_ENV_VAR: "0",
            ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
        },
    )
    monkeypatch.setattr(
        prompt_route,
        "router_hook_token",
        lambda *_args, **_kwargs: pytest.fail("disabled routing must not fetch auth"),
    )
    server = codex_route_ipc.CodexRouteDecisionServer(_launch()).start()
    try:
        assert server._handle(_request(server.capability)) == {
            "protocol": codex_route_ipc._PROTOCOL,
            "decision": None,
            "reason": None,
        }
    finally:
        server.stop()


def test_route_ipc_preserves_http_denial_without_returning_raw_error_text(
    tmp_path, monkeypatch, unix_ipc
):
    monkeypatch.setattr(codex_route_ipc, "tempfile", SimpleNamespace(gettempdir=lambda: "/tmp"))
    server = codex_route_ipc.CodexRouteDecisionServer(_launch()).start()
    monkeypatch.setattr(
        server,
        "_select",
        lambda _request: (None, f"router returned HTTP 403: {BEARER}"),
    )
    try:
        configuration = json.loads(server.environment_value)
        decision, reason = codex_route_ipc.request_route_decision(
            configuration,
            purpose="subagent",
            task="bounded route task",
            models=["model-a"],
        )
        assert decision is None
        assert reason == "router returned HTTP 403"
        assert BEARER not in json.dumps(server._handle(_request(server.capability)))
    finally:
        server.stop()


def test_route_ipc_environment_discards_caller_value_and_restores_it(monkeypatch):
    monkeypatch.setenv(codex_route_ipc.ROUTE_IPC_ENV, '{"socket":"/caller/socket"}')

    with codex_route_ipc.managed_route_ipc_environment(None):
        assert codex_route_ipc.ROUTE_IPC_ENV not in os.environ

    assert os.environ[codex_route_ipc.ROUTE_IPC_ENV] == '{"socket":"/caller/socket"}'


@pytest.mark.parametrize(
    ("uid", "euid", "gid", "egid", "expected"),
    [
        (0, 0, 0, 0, False),
        (1000, 1000, 1000, 1000, True),
        (1000, 0, 1000, 1000, False),
        (1000, 1000, 1000, 0, False),
    ],
)
def test_route_ipc_requires_unprivileged_matching_identity(
    monkeypatch, uid, euid, gid, egid, expected
):
    monkeypatch.setattr(
        codex_route_ipc,
        "os",
        SimpleNamespace(
            name="posix",
            getuid=lambda: uid,
            geteuid=lambda: euid,
            getgid=lambda: gid,
            getegid=lambda: egid,
        ),
    )
    monkeypatch.setattr(codex_route_ipc, "socket", SimpleNamespace(AF_UNIX=1))

    assert codex_route_ipc.is_supported() is expected


@pytest.mark.skipif(not HAS_UNIX_SOCKETS, reason="requires POSIX Unix sockets")
@pytest.mark.parametrize(
    ("termination_signal", "expected_exit", "start_child"),
    [
        (signal.SIGTERM, 128 + signal.SIGTERM, False),
        (signal.SIGTERM, 128 + signal.SIGTERM, True),
        (signal.SIGINT, 128 + signal.SIGINT, True),
    ],
)
def test_parent_signal_stops_waited_child_and_cleans_private_route_ipc(
    tmp_path, termination_signal, expected_exit, start_child
):
    child_pid_path = tmp_path / "child.pid"
    script = f"""
import os, socket, sys, time
from pathlib import Path
from ucode import launcher
from ucode.smart_routing import codex_route_ipc

root = Path(sys.argv[1])
codex_route_ipc.is_supported = lambda: hasattr(socket, "AF_UNIX")
codex_route_ipc.tempfile.tempdir = "/tmp"
server = codex_route_ipc.CodexRouteDecisionServer({{
    "protocol": 1, "pid": os.getpid(), "host": "https://example.databricks.com",
    "profile": "profile", "use_pat": False, "provider": None,
    "models": ["model-a"], "prompt_route_launch": False,
}}).start()
(root / "socket-path").write_text(str(server.socket_path))
while not (root / "start-child").exists():
    time.sleep(0.01)
child_code = (
    "import os,time; from pathlib import Path; "
    f"Path({str(child_pid_path)!r}).write_text(str(os.getpid())); time.sleep(60)"
)
with codex_route_ipc.managed_route_ipc_environment(server):
    launcher.exec_or_spawn([sys.executable, "-c", child_code], wait_for_exit=True)
"""
    parent = subprocess_cross_os.popen(
        [sys.executable, "-c", script, str(tmp_path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    child_pid = None
    try:
        deadline = time.monotonic() + 10
        socket_marker = tmp_path / "socket-path"
        while time.monotonic() < deadline and parent.poll() is None and not socket_marker.exists():
            time.sleep(0.02)
        assert parent.poll() is None, parent.stderr.read().decode(errors="replace")
        socket_path = Path(socket_marker.read_text())
        if start_child:
            (tmp_path / "start-child").touch()
            deadline = time.monotonic() + 10
            while (
                time.monotonic() < deadline
                and parent.poll() is None
                and not child_pid_path.exists()
            ):
                time.sleep(0.02)
            assert parent.poll() is None, parent.stderr.read().decode(errors="replace")
            child_pid = int(child_pid_path.read_text())

        if termination_signal == signal.SIGINT:
            os.killpg(parent.pid, signal.SIGINT)
        else:
            parent.send_signal(termination_signal)
        assert parent.wait(timeout=10) == expected_exit
        assert not socket_path.exists()
        assert not socket_path.parent.exists()
        if child_pid is None:
            assert not child_pid_path.exists()
        else:
            with pytest.raises(ProcessLookupError):
                os.kill(child_pid, 0)
    finally:
        if parent.poll() is None:
            parent.send_signal(signal.SIGTERM)
            parent.wait(timeout=10)
        if child_pid is not None:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
