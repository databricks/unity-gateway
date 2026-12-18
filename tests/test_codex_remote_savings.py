from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
import time
import tomllib
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import InvalidStatus

from tests.conftest import metric_observations
from ucode import cli, gateway_proxy, metrics
from ucode.agents import codex
from ucode.constants import (
    ENABLE_SMART_ROUTING_ENV_VAR,
    ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR,
    ENABLE_SUBAGENT_ROUTING_ENV_VAR,
)
from ucode.os_compatibility import subprocess_cross_os
from ucode.smart_routing import (
    codex_interposer,
    codex_remote,
    codex_savings,
    codex_statusline,
    pricing,
    savings,
    session_env,
    v2,
)
from ucode.workspace import workspace_key

WS = "https://example.databricks.com"


@pytest.fixture
def remote_session(tmp_path, monkeypatch, request):
    if os.name == "nt":
        pytest.skip("Local app-server savings attachment uses POSIX-owned directories")
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SAVINGS", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    monkeypatch.setattr(session_env.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(codex_remote, "APP_DIR", tmp_path / "ug")
    monkeypatch.setattr(v2, "APP_DIR", tmp_path / "ug")
    directory = session_env.codex_app_server_session_directory()
    controls = session_env.start_session({}, directory=directory)
    writes = session_env.SessionFileWrites()
    try:
        with v2._codex_savings_launch(
            {"workspace": WS, **getattr(request, "param", {})},
            controls,
            "token",
            ["system.ai.gpt-6-sol"],
            interactive=False,
            prompt_route_launch=False,
            file_writes=writes,
        ):
            response = {"result": {"config": codex_statusline.launch_config(controls)}}
            yield controls, response
    finally:
        writes.close()


def test_remote_arguments_preserve_native_resume_and_prompt():
    result = codex_remote.attachment(
        [
            "resume",
            "thread",
            "--remote=ws://127.0.0.1:1234",
            "--remote-auth-token-env",
            "TOKEN",
            "--",
            "--remote",
            "prompt",
        ]
    )
    assert result == codex_remote.Attachment(
        "ws://127.0.0.1:1234", "TOKEN", ["resume", "thread", "--", "--remote", "prompt"]
    )


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--", "--remote", "ws://127.0.0.1:1234"],
        ["--remote"],
        ["--remote", "ws://example.com:1234"],
        ["--remote", "wss://127.0.0.1:1234"],
        ["--remote", "ws://user:password@127.0.0.1:1234"],
        ["--remote", "unix:///tmp/native.sock"],
        ["--remote", "ws://127.0.0.1:1234", "--remote", "ws://127.0.0.1:1235"],
    ],
)
def test_unsupported_remote_arguments_keep_native_behavior(args):
    assert codex_remote.attachment(args) is None


@pytest.mark.parametrize(
    ("remote_session", "workspace"),
    [({}, WS), ({"workspace_id": "123"}, workspace_key(WS, "123"))],
    indirect=["remote_session"],
    ids=["single-workspace", "shared-host"],
)
def test_discovery_reads_only_own_live_workspace_publication(remote_session, workspace):
    controls, response = remote_session
    session = codex_remote._session(response, workspace)
    assert session is not None and session.controls == controls
    assert codex_remote._session(response, "https://other.databricks.com") is None
    assert codex_remote._session(response, workspace_key(WS, "456")) is None
    environment = {session_env.SESSION_ENV_VAR: str(controls)}
    session_env.set_session_environment(
        {
            ENABLE_SMART_ROUTING_ENV_VAR: "0",
            ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
            ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "1",
        },
        env=environment,
    )
    assert codex_remote._session(response, workspace) is None
    session_env.set_session_environment(
        {ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1", ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "1"},
        env=environment,
    )
    session = codex_remote._session(response, workspace)
    assert session is not None and session.controls == controls
    controls.write_text(json.dumps({"ENABLE_SMART_ROUTING_SAVINGS": "0"}))
    assert codex_remote._session(response, workspace) is None


@pytest.mark.parametrize(
    "damage",
    [
        "path",
        "directory_permissions",
        "directory_symlink",
        "config_symlink",
        "config_hardlink",
        "config_fifo",
        "oversized_config",
        "dead_owner",
        "usage_path",
    ],
)
def test_unsafe_remote_publications_do_not_start_collectors(
    remote_session, tmp_path, monkeypatch, request, damage
):
    controls, response = remote_session
    assert codex_remote._session(response, WS) is not None
    if damage == "path":
        foreign_root = tmp_path / "foreign"
        foreign_root.mkdir(mode=0o700)
        foreign = foreign_root / controls.parent.name
        shutil.copytree(controls.parent, foreign)
        provider = response["result"]["config"]["mcp_servers"][codex_statusline.SERVER_NAME]
        provider["env"][session_env.SESSION_ENV_VAR] = str(foreign / "env.json")
        # The copied publication is valid in its own root. Only its location
        # should prevent the normal discovery path from accepting it.
        with monkeypatch.context() as patch:
            patch.setattr(session_env, "codex_app_server_root", lambda **_kwargs: foreign_root)
            session = codex_remote._session(response, WS)
            assert session is not None and session.controls == foreign / "env.json"
    elif damage == "directory_permissions":
        controls.parent.chmod(0o755)
    elif damage == "directory_symlink":
        original = controls.parent
        moved = original.with_name("other")
        original.rename(moved)
        original.symlink_to(moved, target_is_directory=True)
    elif damage == "config_symlink":
        path = codex_savings.config_path(controls)
        moved = tmp_path / "foreign.json"
        path.rename(moved)
        path.symlink_to(moved)
    elif damage == "config_hardlink":
        os.link(codex_savings.config_path(controls), tmp_path / "linked-config.json")
    elif damage == "config_fifo":
        path = codex_savings.config_path(controls)
        content = path.read_bytes()
        path.unlink()
        os.mkfifo(path)
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        request.addfinalizer(lambda: os.close(fd))
        # Valid buffered JSON makes this fail if the regular-file guard is removed.
        os.write(fd, content)
    elif damage == "oversized_config":
        path = codex_savings.config_path(controls)
        content = path.read_text()
        path.write_text(content + " " * 65536)
    elif damage == "dead_owner":
        monkeypatch.setattr(session_env, "process_alive", lambda _pid: False)
    else:
        path = codex_savings.config_path(controls)
        config = json.loads(path.read_text())
        config["usage_directory"] = str(tmp_path / "foreign")
        path.write_text(json.dumps(config))
    try:
        result = codex_remote._session(response, WS)
    except (OSError, ValueError):
        result = None
    assert result is None


@asynccontextmanager
async def _remote_app_server(response):
    """Serve only the native messages used by the component scenarios below."""
    requests = []
    threads = []
    usage = {
        "inputTokens": 1_000_000,
        "cachedInputTokens": 0,
        "cacheWriteInputTokens": 0,
        "outputTokens": 100_000,
        "reasoningOutputTokens": 0,
        "totalTokens": 1_100_000,
    }

    async def handle(client):
        assert client.request.headers["Authorization"] == "Bearer test-token"
        async for raw in client:
            message = json.loads(raw)
            requests.append(message["method"])
            if message["method"] == "initialize":
                await client.send(json.dumps({"id": message["id"], "result": {}}))
            elif message["method"] == "config/read":
                await client.send(json.dumps({"method": "thread/status/changed", "params": {}}))
                await client.send(json.dumps({"id": message["id"], **response}))
            elif message["method"] == "thread/start":
                assert message["params"]["experimentalRawEvents"] is True
                threads.append({"id": "root"})
                await client.send(
                    json.dumps(
                        {
                            "id": message["id"],
                            "result": {"thread": threads[0], "model": "gpt-6-sol"},
                        }
                    )
                )
            elif message["method"] == "thread/resume":
                assert message["params"]["threadId"] == "root"
                await client.send(
                    json.dumps(
                        {
                            "id": message["id"],
                            "result": {"thread": threads[0], "model": "gpt-6-sol"},
                        }
                    )
                )
            elif message["method"] == "turn/start":
                await client.send(
                    json.dumps({"id": message["id"], "result": {"turn": {"id": "main"}}})
                )
                activity = {
                    "threadId": "root",
                    "item": {
                        "type": "subAgentActivity",
                        "kind": "started",
                        "id": "spawn",
                        "agentThreadId": "child",
                        "model": "gpt-6-luna",
                    },
                }
                events = [
                    ("turn/started", {"threadId": "root", "turn": {"id": "main"}}),
                    (
                        "thread/started",
                        {
                            "thread": {
                                "id": "child",
                                "parentThreadId": "root",
                                "model": "gpt-6-luna",
                            }
                        },
                    ),
                    ("item/started", activity),
                    ("item/completed", activity),
                ]
                for thread, turn in (("child", "child-turn"), ("root", "main")):
                    if thread == "child":
                        events.append(("turn/started", {"threadId": thread, "turn": {"id": turn}}))
                    events.extend(
                        [
                            (
                                "rawResponse/completed",
                                {
                                    "threadId": thread,
                                    "turnId": turn,
                                    "responseId": turn,
                                    "usage": usage,
                                },
                            ),
                            (
                                "turn/completed",
                                {
                                    "threadId": thread,
                                    "turn": {"id": turn, "status": "completed"},
                                },
                            ),
                        ]
                    )
                for method, params in events:
                    await client.send(json.dumps({"method": method, "params": params}))
            elif message["method"] == "thread/list":
                await client.send(json.dumps({"id": message["id"], "result": {"data": threads}}))

    async with serve(handle, "127.0.0.1", 0) as server:
        remote = codex_remote.Attachment(
            f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}", None, []
        )
        yield remote, requests


def test_discovery_uses_native_authenticated_config_read(remote_session):
    controls, response = remote_session
    response["result"]["config"]["features"] = {
        "hooks": True,
        "multi_agent_v2": {"non_code_mode_only": False},
        "network_proxy": None,
    }

    async def run():
        async with _remote_app_server(response) as (remote, requests):
            session = await codex_remote._discover(remote, "test-token", WS)
            assert session is not None and session.controls == controls
            features = {}
            for value in session.tui_args[1::2]:
                features.update(tomllib.loads(value).get("features", {}))
            assert features["hooks"] is True
            assert features["multi_agent_v2"]["non_code_mode_only"] is False
            assert features["tui_extensions_statusline"] is True
            assert "network_proxy" not in features
            assert requests == ["initialize", "initialized", "config/read"]

    asyncio.run(run())


def test_remote_accounting_survives_reconnect_and_cold_resume(remote_session):
    controls, response = remote_session
    config = json.loads(codex_savings.config_path(controls).read_text())
    prices = Path(config["price_cache"])
    pricing.write_price_cache(
        prices,
        {
            "gpt-6-sol": pricing.ModelPrice(input=Decimal(10), output=Decimal(20)),
            "gpt-6-luna": pricing.ModelPrice(input=Decimal(1), output=Decimal(2)),
        },
    )
    codex_savings.record_spawn(
        {"session_id": "root", "agent_id": "root", "tool_use_id": "spawn"},
        {"hookSpecificOutput": {"updatedInput": {"model": "gpt-6-luna"}}},
        {session_env.SESSION_ENV_VAR: str(controls)},
    )

    async def run():
        async with _remote_app_server(response) as (remote, _requests):
            session = await codex_remote._discover(remote, "test-token", WS)
            assert session is not None and session.controls == controls
            port, stop = codex_interposer.start_interposer_thread(
                "127.0.0.1", remote.url, session_controls=session.controls, ws_token="test-token"
            )
            headers = {"Authorization": "Bearer test-token"}
            try:
                async with (
                    asyncio.timeout(5),
                    connect(f"ws://127.0.0.1:{port}", additional_headers=headers) as terminal,
                ):
                    await terminal.send(
                        json.dumps({"id": 3, "method": "thread/start", "params": {}})
                    )
                    assert json.loads(await terminal.recv())["result"]["thread"]["id"] == "root"
                    await terminal.send(
                        json.dumps(
                            {
                                "id": 4,
                                "method": "turn/start",
                                "params": {"threadId": "root", "input": []},
                            }
                        )
                    )
                    async for raw in terminal:
                        event = json.loads(raw)
                        if (
                            event.get("method") == "turn/completed"
                            and event["params"]["threadId"] == "root"
                        ):
                            break
                    footer = codex_savings.footer_path(controls)
                    while not footer.exists() or not json.loads(footer.read_text()).get("savings"):
                        await asyncio.sleep(0.01)
                    assert json.loads(footer.read_text())["savings"] == {
                        "saved": True,
                        "amount": "$10.80",
                        "percent": "45%",
                    }
                    (document,) = Path(config["usage_directory"]).glob("*.json")
                    report = savings.usage_summary(
                        json.loads(document.read_text()), price_cache=prices
                    )
                    assert Decimal(report["usage"]["actual"]) == Decimal("13.2")
                    assert Decimal(report["usage"]["baseline"]) == Decimal("24")
                    entries = json.loads(document.read_text())["entries"]
            finally:
                await asyncio.to_thread(stop)
            # Disconnecting and stopping the local adapter leaves the original
            # app-server's session available to the next authenticated client.
            async with connect(remote.url, additional_headers=headers) as terminal:
                await terminal.send(json.dumps({"id": 5, "method": "thread/list", "params": {}}))
                assert json.loads(await terminal.recv())["result"]["data"] == [{"id": "root"}]

            # A new terminal discovers the same publication and starts its own
            # collector. A cold resume preserves history but cannot verify all usage.
            resumed = await codex_remote._discover(remote, "test-token", WS)
            assert resumed is not None and resumed.controls == controls
            port, stop = codex_interposer.start_interposer_thread(
                "127.0.0.1", remote.url, session_controls=resumed.controls, ws_token="test-token"
            )
            try:
                async with (
                    asyncio.timeout(5),
                    connect(f"ws://127.0.0.1:{port}", additional_headers=headers) as terminal,
                ):
                    await terminal.send(
                        json.dumps(
                            {"id": 6, "method": "thread/resume", "params": {"threadId": "root"}}
                        )
                    )
                    assert json.loads(await terminal.recv())["result"]["thread"]["id"] == "root"
                    while json.loads(footer.read_text()).get("savings") is not None:
                        await asyncio.sleep(0.01)
                    assert json.loads(document.read_text())["entries"] == entries
                    report = savings.usage_summary(
                        json.loads(document.read_text()), price_cache=prices
                    )
                    assert Decimal(report["usage"]["actual"]) == Decimal("13.2")
                    assert Decimal(report["usage"]["baseline"]) == Decimal("24")
            finally:
                await asyncio.to_thread(stop)

    asyncio.run(run())


@pytest.mark.parametrize("upstream_token", [None, "server-token"])
def test_remote_attachment_keeps_server_auth_separate(remote_session, monkeypatch, upstream_token):
    _, response = remote_session
    handshakes = []

    def authorize(connection, request):
        supplied = request.headers.get("Authorization")
        handshakes.append(supplied)
        expected = f"Bearer {upstream_token}" if upstream_token else None
        if supplied != expected:
            return connection.respond(401, "Unexpected server credentials")
        return None

    async def handle(client):
        async for raw in client:
            message = json.loads(raw)
            if "id" not in message:
                continue
            result = response if message["method"] == "config/read" else {"result": {}}
            await client.send(json.dumps({"id": message["id"], **result}))

    def terminal(argv, *, env):
        async def exchange():
            uri = argv[argv.index("--remote") + 1]
            rejected_headers = [{}]
            if upstream_token:
                rejected_headers.append({"Authorization": f"Bearer {upstream_token}"})
            for headers in rejected_headers:
                with pytest.raises(InvalidStatus) as error:
                    async with connect(uri, additional_headers=headers):
                        pytest.fail("The local attachment accepted a client without its own token")
                assert error.value.response.status_code == 401
            headers = {"Authorization": f"Bearer {env[v2.CODEX_INTERPOSER_TOKEN_ENV_VAR]}"}
            async with asyncio.timeout(3), connect(uri, additional_headers=headers) as client:
                await client.send(json.dumps({"id": 9, "method": "thread/list", "params": {}}))
                assert json.loads(await client.recv()) == {"id": 9, "result": {}}

        asyncio.run(exchange())
        return SimpleNamespace(wait=lambda: 0)

    monkeypatch.setattr(subprocess_cross_os, "popen", terminal)
    monkeypatch.setattr(codex_remote, "start_attachment_price_refresh", lambda *_args: None)
    if upstream_token:
        monkeypatch.setenv("UG_TEST_REMOTE_TOKEN", upstream_token)

    async def run():
        async with serve(handle, "127.0.0.1", 0, process_request=authorize) as server:
            args = ["--remote", f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"]
            if upstream_token:
                args += ["--remote-auth-token-env", "UG_TEST_REMOTE_TOKEN"]
            with pytest.raises(SystemExit) as exit_status:
                await asyncio.to_thread(codex_remote.launch, {"workspace": WS}, ["codex"], args)
            assert exit_status.value.code == 0

    asyncio.run(run())
    assert len(handshakes) >= 2
    assert set(handshakes) == {f"Bearer {upstream_token}" if upstream_token else None}


def test_remote_terminal_uses_existing_collector_and_preserves_exit(remote_session, monkeypatch):
    controls, _ = remote_session
    calls = []
    models = ["system.ai.gpt-6-sol", "system.ai.gpt-6-luna"]
    state = {"workspace": WS}
    refresh = Mock()

    async def discover(*_args):
        return codex_remote.Session(controls, ["--config", "features.hooks=true"], models)

    def interposer(_host, upstream, **kwargs):
        calls.append(("attach", upstream, kwargs["session_controls"]))
        return 4321, lambda: calls.append(("stop",))

    def terminal(argv, *, env):
        calls.append(("terminal", argv))
        assert env[v2.CODEX_INTERPOSER_TOKEN_ENV_VAR]
        return SimpleNamespace(wait=lambda: 7)

    monkeypatch.setattr(codex_remote, "_discover", discover)
    monkeypatch.setattr(codex_remote, "start_attachment_price_refresh", refresh)
    monkeypatch.setattr(codex_remote.codex_interposer, "start_interposer_thread", interposer)
    monkeypatch.setattr(subprocess_cross_os, "popen", terminal)
    with pytest.raises(SystemExit, match="7"):
        codex_remote.launch(
            state,
            ["codex", "-c", 'model="gpt-6-sol"'],
            ["--remote", "ws://127.0.0.1:1234", "--", "a prompt"],
        )
    assert calls[0] == ("attach", "ws://127.0.0.1:1234", controls)
    argv = calls[1][1]
    assert argv[argv.index("--remote") + 1] == "ws://127.0.0.1:4321"
    assert argv[:3] == ["codex", "-c", 'model="gpt-6-sol"']
    assert "features.hooks=true" in argv
    assert argv[-2:] == ["--", "a prompt"]
    assert calls[-1] == ("stop",)
    assert controls.is_file()
    refresh.assert_called_once()
    assert refresh.call_args.args[:2] == (state, models)


def test_unavailable_savings_preserves_native_launch(monkeypatch):
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SAVINGS", "1")
    observed = []

    async def discover(*_args):
        return None

    monkeypatch.setattr(codex_remote, "_discover", discover)
    monkeypatch.setattr(codex, "exec_or_spawn", observed.append)
    args = ["--remote", "ws://127.0.0.1:1234"]
    codex._run_codex(
        {"workspace": WS}, ["codex"], args, otel_tracing=False, workspace=WS, relay=None
    )
    assert observed == [["codex", *args]]


def test_interposer_start_failure_preserves_native_launch(
    remote_session, monkeypatch, metrics_recorder
):
    controls, _ = remote_session
    observed = []
    warning = Mock()

    async def discover(*_args):
        return codex_remote.Session(controls, [])

    monkeypatch.setattr(codex_remote, "_discover", discover)
    monkeypatch.setattr(
        codex_remote.codex_interposer,
        "start_interposer_thread",
        Mock(side_effect=OSError("bind failed")),
    )
    monkeypatch.setattr(codex_remote, "print_warning_err", warning)
    monkeypatch.setattr(codex, "exec_or_spawn", observed.append)
    args = ["--remote", "ws://127.0.0.1:1234", "--", "a prompt"]

    codex._run_codex(
        {"workspace": WS}, ["codex"], args, otel_tracing=False, workspace=WS, relay=None
    )

    warning.assert_called_once()
    assert observed == [["codex", *args]]
    [(count, labels)] = metric_observations(metrics_recorder, metrics.UG_CLI_ERROR)
    assert count == 1
    assert labels["operation"] == metrics.SAVINGS_SETUP_OPERATION
    assert labels["continued_with_fallback"] is True


@pytest.mark.parametrize(
    "enabled,tracing,args",
    [
        (False, False, ["--remote", "ws://127.0.0.1:1234"]),
        (False, True, ["--remote", "ws://127.0.0.1:1234"]),
        (True, False, ["--remote", "ws://127.0.0.1:1234"]),
        (True, True, ["--remote", "ws://127.0.0.1:1234"]),
        (True, False, ["resume", "thread", "--remote=ws://127.0.0.1:1234"]),
        (True, True, ["resume", "thread", "--remote=ws://127.0.0.1:1234"]),
    ],
)
def test_cli_remote_attachment_keeps_savings_opt_in(tmp_path, monkeypatch, enabled, tracing, args):
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv(ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
    monkeypatch.setenv(ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR, "1" if enabled else "0")
    attachments = []

    async def discover(*args):
        attachments.append(args)
        return codex_remote.Session(tmp_path / "env.json", [])

    monkeypatch.setattr(codex_remote, "_discover", discover)
    stop = Mock()
    monkeypatch.setattr(
        codex_remote.codex_interposer,
        "start_interposer_thread",
        lambda *_args, **_kwargs: (4321, stop),
    )
    monkeypatch.setattr(codex, "exec_or_spawn", lambda _args: None)
    server, cache, client = Mock(), Mock(), Mock()
    server.server_address = ("127.0.0.1", 54321)
    monkeypatch.setattr(gateway_proxy, "start_otel_proxy", lambda *_args: (server, cache, client))
    terminal = Mock(return_value=SimpleNamespace(wait=lambda: 0))
    monkeypatch.setattr(codex.subprocess_cross_os, "popen", terminal)
    context = SimpleNamespace(args=args, meta={})
    eligible = enabled and hasattr(os, "getuid")
    with cli._disable_smart_routing_for_subcommand("codex", context):
        assert not v2.smart_routing_enabled(None, default=False, agent="codex")
        if tracing or eligible:
            with pytest.raises(SystemExit) as exit_status:
                codex._run_codex(
                    {"workspace": WS},
                    ["codex"],
                    args,
                    otel_tracing=tracing,
                    workspace=WS,
                    relay=None,
                )
            assert exit_status.value.code == 0
        else:
            codex._run_codex(
                {"workspace": WS}, ["codex"], args, otel_tracing=False, workspace=WS, relay=None
            )
        if tracing:
            cache.stop.assert_called_once_with()
            server.shutdown.assert_called_once_with()
            client.close.assert_called_once_with()
    assert bool(attachments) is eligible
    if eligible:
        stop.assert_called_once_with()
    if tracing and eligible:
        assert any("http://127.0.0.1:54321/v1/traces" in arg for arg in terminal.call_args.args[0])
    assert os.environ[ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR] == ("1" if enabled else "0")


@pytest.mark.skipif(os.name == "nt", reason="Local savings attachment is POSIX-only")
def test_stalled_optional_discovery_does_not_hold_native_launch(monkeypatch):
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SAVINGS", "1")
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    async def discover(*_args):
        entered.set()
        try:
            assert release.wait(10)
            return None
        finally:
            finished.set()

    monkeypatch.setattr(codex_remote, "_discover", discover)
    monkeypatch.setattr(
        codex_remote.codex_interposer,
        "start_interposer_thread",
        lambda *_args, **_kwargs: pytest.fail("late collector"),
    )
    try:
        started = time.monotonic()
        codex_remote.launch({"workspace": WS}, ["codex"], ["--remote", "ws://127.0.0.1:1234"])
        elapsed = time.monotonic() - started
        assert elapsed < 1.5, f"Optional savings discovery delayed native launch for {elapsed:.3f}s"
        assert entered.is_set() and not finished.is_set()
    finally:
        release.set()
        assert finished.wait(2)
