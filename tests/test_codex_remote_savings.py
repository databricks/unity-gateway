from __future__ import annotations

import asyncio
import json
import os
import threading
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from websockets.asyncio.server import serve

from ucode import cli
from ucode.agents import codex
from ucode.constants import (
    ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR,
    ENABLE_SUBAGENT_ROUTING_ENV_VAR,
)
from ucode.smart_routing import (
    codex_remote,
    codex_savings,
    codex_statusline,
    pricing,
    savings,
    session_env,
    v2,
)

WS = "https://example.databricks.com"


@pytest.mark.parametrize("show_savings", [False, True])
def test_external_app_server_prepares_optional_collector(tmp_path, monkeypatch, show_savings):
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SAVINGS", "1" if show_savings else "0")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    monkeypatch.setattr(v2, "APP_DIR", tmp_path / "ug")
    monkeypatch.setattr(v2, "_refresh_savings_prices", lambda *_args, **_kwargs: None)
    controls = tmp_path / "launch" / "env.json"
    controls.parent.mkdir()
    controls.write_text("{}")
    writes = session_env.SessionFileWrites()
    with v2._codex_savings_launch(
        {"workspace": "https://example.databricks.com"},
        controls,
        "token",
        ["system.ai.gpt-6-sol"],
        interactive=False,
        file_writes=writes,
    ):
        collector = codex_savings.start(controls, lambda _: None)
        try:
            assert (collector is not None) is show_savings
            if show_savings:
                config = json.loads(codex_savings.config_path(controls).read_text())
                assert config["workspace"] == "https://example.databricks.com"
                assert (controls.parent / "savings-spawns").is_dir()
        finally:
            if collector is not None:
                collector.stop()
            writes.close()


@pytest.fixture
def remote_session(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("Local app-server savings attachment uses POSIX-owned directories")
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SAVINGS", "1")
    monkeypatch.setattr(session_env.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(codex_remote, "APP_DIR", tmp_path / "ug")
    directory = session_env.codex_app_server_session_directory()
    controls = session_env.start_session({}, directory=directory)
    config = {
        "workspace": WS,
        "first_prompt": False,
        "usage_directory": str(savings.usage_directory(tmp_path / "ug", WS, agent="codex")),
        "price_cache": str(pricing.price_cache_path(tmp_path / "ug" / "price-cache", WS)),
    }
    codex_savings.config_path(controls).write_text(json.dumps(config))
    response = {"result": {"config": codex_statusline.launch_config(controls)}}
    return controls, response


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


def test_discovery_reads_only_own_live_workspace_publication(remote_session):
    controls, response = remote_session
    assert codex_remote._controls(response, WS) == controls
    assert codex_remote._controls(response, "https://other.databricks.com") is None
    controls.write_text(json.dumps({"ENABLE_SMART_ROUTING_SAVINGS": "0"}))
    assert codex_remote._controls(response, WS) is None


@pytest.mark.parametrize(
    "damage",
    [
        "path",
        "directory_permissions",
        "directory_symlink",
        "config_symlink",
        "dead_owner",
        "usage_path",
    ],
)
def test_unsafe_remote_publications_do_not_start_collectors(
    remote_session, tmp_path, monkeypatch, damage
):
    controls, response = remote_session
    if damage == "path":
        provider = response["result"]["config"]["mcp_servers"][codex_statusline.SERVER_NAME]
        provider["env"][session_env.SESSION_ENV_VAR] = str(tmp_path / "foreign" / "env.json")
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
    elif damage == "dead_owner":
        monkeypatch.setattr(session_env, "_process_alive", lambda _pid: False)
    else:
        path = codex_savings.config_path(controls)
        config = json.loads(path.read_text())
        config["usage_directory"] = str(tmp_path / "foreign")
        path.write_text(json.dumps(config))
    try:
        result = codex_remote._controls(response, WS)
    except OSError:
        result = None
    assert result is None


def test_discovery_uses_native_authenticated_config_read(remote_session):
    controls, response = remote_session
    response["result"]["config"]["features"] = {
        "hooks": True,
        "multi_agent_v2": {"non_code_mode_only": False},
        "network_proxy": None,
    }
    requests = []

    async def run():
        async def server(client):
            assert client.request.headers["Authorization"] == "Bearer test-token"
            async for raw in client:
                message = json.loads(raw)
                requests.append(message["method"])
                if message["method"] == "initialize":
                    await client.send(json.dumps({"id": message["id"], "result": {}}))
                elif message["method"] == "config/read":
                    await client.send(json.dumps({"method": "thread/status/changed", "params": {}}))
                    await client.send(json.dumps({"id": message["id"], **response}))

        async with serve(server, "127.0.0.1", 0) as server:
            remote = codex_remote.Attachment(
                f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}", None, []
            )
            session = await codex_remote._discover(remote, "test-token", WS)
            assert session is not None and session.controls == controls
            features = {}
            for value in session.tui_args[1::2]:
                features.update(tomllib.loads(value).get("features", {}))
            assert features["hooks"] is True
            assert features["multi_agent_v2"]["non_code_mode_only"] is False
            assert features["tui_extensions_statusline"] is True
            assert "network_proxy" not in features

    asyncio.run(run())
    assert requests == ["initialize", "initialized", "config/read"]


@pytest.mark.parametrize("scope", [None, "global", "user"])
def test_remote_terminal_uses_existing_collector_and_preserves_exit(
    remote_session, monkeypatch, scope
):
    controls, _ = remote_session
    calls = []

    async def discover(*_args):
        return codex_remote.Session(controls, ["--config", "features.hooks=true"])

    def interposer(_host, upstream, **kwargs):
        calls.append(("attach", upstream, kwargs["session_controls"]))
        return 4321, lambda: calls.append(("stop",))

    def terminal(argv, *, env):
        calls.append(("terminal", argv))
        assert env[v2.CODEX_INTERPOSER_TOKEN_ENV_VAR]
        return SimpleNamespace(wait=lambda: 7)

    monkeypatch.setattr(codex_remote, "_discover", discover)
    monkeypatch.setattr(codex_remote.codex_interposer, "start_interposer_thread", interposer)
    monkeypatch.setattr(codex_remote.subprocess_cross_os, "popen", terminal)
    with pytest.raises(SystemExit, match="7"):
        codex_remote.launch(
            {"workspace": WS, "config_scope": scope},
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


@pytest.mark.parametrize("disabled", [False, True])
def test_unavailable_or_disabled_savings_preserve_native_launch(monkeypatch, disabled):
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SAVINGS", "0" if disabled else "1")
    observed = []

    async def discover(*_args):
        assert not disabled
        return None

    monkeypatch.setattr(codex_remote, "_discover", discover)
    monkeypatch.setattr(codex, "exec_or_spawn", observed.append)
    args = ["--remote", "ws://127.0.0.1:1234"]
    codex._run_codex(
        {"workspace": WS}, ["codex"], args, otel_tracing=False, workspace=WS, relay=None
    )
    assert observed == [["codex", *args]]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "args",
    [
        ["--remote", "ws://127.0.0.1:1234"],
        ["resume", "thread", "--remote=ws://127.0.0.1:1234"],
    ],
)
def test_cli_remote_attachment_keeps_savings_opt_in(monkeypatch, enabled, args):
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv(ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
    monkeypatch.setenv(ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR, "1" if enabled else "0")
    attachments = []
    monkeypatch.setattr(codex_remote, "launch", lambda *_args: attachments.append(_args))
    monkeypatch.setattr(codex, "exec_or_spawn", lambda _args: None)
    context = SimpleNamespace(args=args, meta={})
    with cli._disable_smart_routing_for_subcommand("codex", context):
        assert not v2.smart_routing_enabled(None, default=False, agent="codex")
        codex._run_codex(
            {"workspace": WS}, ["codex"], args, otel_tracing=False, workspace=WS, relay=None
        )
    assert bool(attachments) is enabled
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
            return Path("unused")
        finally:
            finished.set()

    monkeypatch.setattr(codex_remote, "_discover", discover)
    monkeypatch.setattr(
        codex_remote.codex_interposer,
        "start_interposer_thread",
        lambda *_args, **_kwargs: pytest.fail("late collector"),
    )
    try:
        codex_remote.launch({"workspace": WS}, ["codex"], ["--remote", "ws://127.0.0.1:1234"])
        assert entered.is_set() and not finished.is_set()
    finally:
        release.set()
        assert finished.wait(2)
