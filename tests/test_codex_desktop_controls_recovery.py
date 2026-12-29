"""Desktop adapter recovery keeps unrelated native traffic and ownership intact."""

import asyncio
import copy
import json
import os
import queue
import subprocess
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from typer.testing import CliRunner

from tests.test_codex_desktop_controls import (
    OTHER,
    ROOT,
    call,
    result,
    start,
    turn,
)
from tests.test_codex_desktop_controls import (
    controller as controller,
)
from ucode import cli, config_io, databricks
from ucode.agents.desktop import codex_app_server as desktop
from ucode.agents.desktop.codex_routing import _configuration as native_configuration


class Bridge:
    def __init__(self, controls):
        self.streams = []
        self.reader_threads = []
        self.client_input, self.gui_write = self.pipe()
        self.gui_read, self.client_output = self.pipe()
        self.native_read, self.upstream_input = self.pipe()
        self.upstream_output, self.native_write = self.pipe()
        self.gui, self.native = self.inbox(self.gui_read), self.inbox(self.native_read)
        self.completed = queue.Queue()
        self.controls = controls
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def pipe(self):
        read_fd, write_fd = os.pipe()
        read = os.fdopen(read_fd, "rb", buffering=0)
        write = os.fdopen(write_fd, "wb", buffering=0)
        self.streams.extend((read, write))
        return read, write

    def inbox(self, stream):
        messages = queue.Queue()

        def read():
            try:
                while raw := stream.readline():
                    messages.put(json.loads(raw))
            except (OSError, ValueError):
                pass

        reader = threading.Thread(target=read, daemon=True)
        self.reader_threads.append(reader)
        reader.start()
        return messages

    def run(self):
        try:
            asyncio.run(
                desktop.bridge(
                    self.client_input,
                    self.client_output,
                    self.upstream_input,
                    self.upstream_output,
                    self.controls,
                )
            )
            self.completed.put(None)
        except BaseException as exc:
            self.completed.put(exc)

    @staticmethod
    def send(stream, message):
        stream.write(json.dumps(message).encode() + b"\n")

    def close(self):
        for writer in (self.gui_write, self.native_write):
            writer.close()
        self.thread.join(timeout=5)
        assert not self.thread.is_alive()
        for writer in (self.client_output, self.upstream_input):
            writer.close()
        for reader in self.reader_threads:
            reader.join(timeout=5)
        assert all(not reader.is_alive() for reader in self.reader_threads)
        for stream in self.streams:
            stream.close()


def root_response(request_id, cwd, thread_id=OTHER):
    return {
        "id": request_id,
        "result": {
            "thread": {"id": thread_id},
            "modelProvider": "Databricks",
            "cwd": str(cwd),
        },
    }


def test_observer_replace_failure_keeps_stream_and_other_root_usable(
    controller, tmp_path, monkeypatch
):
    asyncio.run(start(controller, tmp_path))
    native_replace = Path.replace

    def replace(path, target):
        if Path(target) == desktop.thread_controls(controller.root, OTHER):
            raise OSError("controls replacement failed")
        return native_replace(path, target)

    monkeypatch.setattr(Path, "replace", replace)
    bridge = Bridge(controller)
    try:
        bridge.send(
            bridge.gui_write,
            {"id": "second", "method": "thread/start", "params": {"cwd": str(tmp_path)}},
        )
        assert bridge.native.get(timeout=5)["id"] == "second"
        response = root_response("second", tmp_path)
        bridge.send(bridge.native_write, response)
        assert bridge.gui.get(timeout=1) == response
        bridge.send(
            bridge.native_write,
            {
                "id": "status",
                "method": "item/tool/call",
                "params": {
                    "threadId": ROOT,
                    "turnId": "status-turn",
                    "tool": "ug_smart_router",
                    "arguments": {"action": "status"},
                },
            },
        )
        assert result(bridge.native.get(timeout=5)["result"])["enabled"] is True
        assert asyncio.run(call(controller, "status", thread_id=OTHER))["success"] is False
        with pytest.raises(ValueError, match="context is unavailable"):
            asyncio.run(turn(controller, "work", thread_id=OTHER))
    finally:
        bridge.close()


def test_validation_control_write_failure_never_exposes_an_enabled_root(
    controller, tmp_path, monkeypatch
):
    async def run():
        controller.validate.return_value = {"routing_disabled": True}
        monkeypatch.setattr(
            desktop.session_env,
            "disable_session_routing",
            Mock(side_effect=RuntimeError("controls unavailable")),
        )
        await start(controller, tmp_path)
        assert ROOT not in controller.threads
        assert (await call(controller, "status"))["success"] is False
        with pytest.raises(ValueError, match="context is unavailable"):
            await turn(controller, "work")

    asyncio.run(run())


@pytest.mark.parametrize("failure", [OSError("binding unavailable"), ValueError("binding invalid")])
def test_child_binding_failure_does_not_drop_native_notification(
    controller, tmp_path, monkeypatch, failure
):
    asyncio.run(start(controller, tmp_path))
    atomic_write = desktop.config_io.atomic_write_json

    def write(path, value, **kwargs):
        if path.name == "root.json":
            raise failure
        return atomic_write(path, value, **kwargs)

    monkeypatch.setattr(desktop.config_io, "atomic_write_json", write)
    bridge = Bridge(controller)
    try:
        notification = {
            "method": "thread/started",
            "params": {"thread": {"id": OTHER, "parentThreadId": ROOT}},
        }
        bridge.send(bridge.native_write, notification)
        assert bridge.gui.get(timeout=1) == notification
        assert ROOT in controller.threads
        assert OTHER not in controller.children
        with pytest.raises(ValueError, match="context is unavailable"):
            desktop.controls_for_thread(controller.root, OTHER)
    finally:
        bridge.close()


def test_unexpected_owned_tool_failure_gets_reply_and_later_calls_still_work(
    controller, tmp_path, monkeypatch
):
    asyncio.run(start(controller, tmp_path))
    router = controller.threads[ROOT].router
    native_call = router.call
    monkeypatch.setattr(router, "call", AsyncMock(side_effect=KeyError("private diagnostic")))
    bridge = Bridge(controller)
    try:
        request = {
            "id": "control",
            "method": "item/tool/call",
            "params": {
                "threadId": ROOT,
                "turnId": "turn",
                "tool": "ug_smart_router",
                "arguments": {"action": "status"},
            },
        }
        bridge.send(bridge.native_write, request)
        response = bridge.native.get(timeout=1)
        assert response["id"] == request["id"]
        assert response["result"]["success"] is False
        assert "private diagnostic" not in json.dumps(response)
        monkeypatch.setattr(router, "call", native_call)
        bridge.send(bridge.native_write, {**request, "id": "retry"})
        assert result(bridge.native.get(timeout=5)["result"])["enabled"] is True
        foreign = {
            **request,
            "id": "foreign",
            "params": {**request["params"], "tool": "foreign_tool"},
        }
        bridge.send(bridge.native_write, foreign)
        assert bridge.gui.get(timeout=5) == foreign
    finally:
        bridge.close()


def test_gui_close_with_slow_native_exit_is_clean(controller, monkeypatch):
    monkeypatch.setattr(desktop, "CLIENT_DRAIN_TIMEOUT_SECONDS", 0.01, raising=False)
    bridge = Bridge(controller)
    try:
        bridge.gui_write.close()
        assert bridge.completed.get(timeout=1) is None
    finally:
        bridge.close()


@pytest.mark.parametrize("outcome", ["start", "resume", "native-error"])
def test_completed_thread_requests_leave_no_provisional_directories(controller, tmp_path, outcome):
    async def run():
        expected = set()
        if outcome == "resume":
            await start(controller, tmp_path)
            expected.add(desktop.thread_controls(controller.root, ROOT).parent)
        request = {
            "id": "request",
            "method": "thread/resume" if outcome == "resume" else "thread/start",
            "params": {"cwd": str(tmp_path)},
        }
        if outcome == "resume":
            request["params"]["threadId"] = ROOT
        await controller.before_client(request)
        if outcome == "native-error":
            response = {"id": "request", "error": {"code": -1, "message": "native thread failed"}}
        else:
            response = root_response("request", tmp_path, ROOT)
            expected.add(desktop.thread_controls(controller.root, ROOT).parent)
        await controller.observe(response)
        assert set(controller.root.iterdir()) == expected

    asyncio.run(run())


def test_native_model_notice_and_project_trust_writes_do_not_break_controls(
    controller, tmp_path, monkeypatch
):
    async def run():
        await start(controller, tmp_path)
        changed = {
            **controller.settings,
            "model": "new-parent",
            "model_reasoning_effort": "high",
            "notice": {"hide_rate_limit_model_nudge": True},
            "projects": {str(tmp_path): {"trust_level": "trusted"}},
        }
        monkeypatch.setattr(
            desktop.codex_routing, "_configuration", lambda *a, **k: (changed, ["child"], False)
        )
        request = await turn(controller, "work")
        assert request["params"]["responsesapiClientMetadataPatch"] == {"smart_router_state": "on"}
        assert result(await call(controller, "status"))["enabled"] is True

    asyncio.run(run())


def test_capability_probe_timeout_is_an_actionable_cli_error(tmp_path, monkeypatch):
    app, native = tmp_path / "Desktop app", tmp_path / "native codex"
    adapter = tmp_path / "ug-codex-desktop"
    for path in (app, native, adapter):
        path.touch()
    monkeypatch.setattr(desktop.sys, "platform", "darwin")
    monkeypatch.setattr(desktop.sysconfig, "get_path", lambda _: str(tmp_path))
    monkeypatch.setattr(
        desktop.subprocess_cross_os,
        "run",
        Mock(side_effect=subprocess.TimeoutExpired([str(native)], 30)),
    )
    launched = Mock()
    monkeypatch.setattr(desktop.launcher, "exec_or_spawn", launched)
    response = CliRunner().invoke(
        cli.app, ["chatgpt-desktop", "--app", str(app), "--native-cli", str(native)]
    )
    assert response.exit_code == 1
    assert "timed out" in response.output.lower()
    assert "traceback" not in response.output.lower()
    launched.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"model_provider": "foreign"},
        {"model_providers": {"Databricks": {"base_url": "https://other.example.com"}}},
        {"hooks": {"PreToolUse": []}},
        {"responses_api_metadata": {"smart_router_state": "off"}},
        {"model_catalog_json": "/other/catalog.json"},
        {"profile": "foreign"},
        {"profiles": {"foreign": {"model_provider": "foreign"}}},
        {"features": {"hooks": False}},
        {"allow_managed_hooks_only": True},
        {"permissions": {"network": {"enabled": True}}},
        {"approval_policy": "never"},
        {"sandbox_mode": "danger-full-access"},
        {"sandbox_workspace_write": {"network_access": True}},
    ],
)
@pytest.mark.parametrize("boundary", ["thread-start", "next-turn"])
def test_native_binding_changes_still_refuse_without_mutation(
    controller, tmp_path, monkeypatch, change, boundary
):
    async def run():
        await start(controller, tmp_path)
        controls = desktop.thread_controls(controller.root, ROOT)
        before = controls.read_bytes()
        directories = set(controller.root.iterdir())
        changed = {**controller.settings, **change}
        monkeypatch.setattr(
            desktop.codex_routing, "_configuration", lambda *a, **k: (changed, ["child"], False)
        )
        with pytest.raises(ValueError, match="settings changed") as caught:
            if boundary == "thread-start":
                await start(controller, tmp_path, OTHER)
            else:
                await turn(controller, "work")
        assert desktop.error_reason(caught.value) == "settings_changed"
        assert (await call(controller, "status"))["success"] is False
        assert controls.read_bytes() == before
        assert set(controller.root.iterdir()) == directories
        assert set(controller.threads) == {ROOT}

    asyncio.run(run())


def test_failed_fork_preparation_cleans_only_its_provisional_directory(controller, tmp_path):
    async def run():
        await start(controller, tmp_path)
        controls = desktop.thread_controls(controller.root, ROOT)
        controls.write_text("invalid controls")
        before = set(controller.root.iterdir())
        with pytest.raises(ValueError):
            await controller.before_client(
                {"id": "fork", "method": "thread/fork", "params": {"threadId": ROOT}}
            )
        assert set(controller.root.iterdir()) == before
        assert controls.read_text() == "invalid controls"

    asyncio.run(run())


def test_invalid_child_id_does_not_break_bridge_or_become_owned(controller, tmp_path):
    asyncio.run(start(controller, tmp_path))
    bridge = Bridge(controller)
    try:
        message = {
            "method": "thread/started",
            "params": {"thread": {"id": "../invalid", "parentThreadId": ROOT}},
        }
        bridge.send(bridge.native_write, message)
        assert bridge.gui.get(timeout=5) == message
        assert "../invalid" not in controller.children
        assert "../invalid" not in controller.unavailable
        assert result(asyncio.run(call(controller, "status")))["enabled"] is True
    finally:
        bridge.close()


def test_unavailable_root_does_not_claim_namespaced_or_unknown_tools(
    controller, tmp_path, monkeypatch
):
    async def run():
        controller.validate.return_value = {"routing_disabled": True}
        monkeypatch.setattr(
            desktop.session_env,
            "disable_session_routing",
            Mock(side_effect=RuntimeError("write failed")),
        )
        await start(controller, tmp_path)
        request = {
            "id": "tool",
            "method": "item/tool/call",
            "params": {
                "threadId": ROOT,
                "turnId": "turn",
                "tool": "ug_smart_router",
                "namespace": "foreign",
                "arguments": {"action": "status"},
            },
        }
        assert await controller.tool_call(request) is None
        request["params"].pop("namespace")
        request["params"]["threadId"] = OTHER
        assert await controller.tool_call(request) is None

    asyncio.run(run())


def test_adapter_configuration_failure_is_actionable_and_never_falls_back(
    controller, tmp_path, monkeypatch
):
    native = tmp_path / "native-codex"
    native.touch()
    monkeypatch.setenv(desktop.NATIVE_CLI_ENV, str(native))
    monkeypatch.setattr(desktop.sys, "argv", ["ug-codex-desktop", "app-server", "--stdio"])
    monkeypatch.setattr(desktop.tls, "apply", Mock())
    monkeypatch.setattr(
        desktop.codex_routing,
        "_configuration",
        Mock(side_effect=RuntimeError("Codex hooks are disabled.")),
    )
    spawned, fallback = Mock(), Mock()
    monkeypatch.setattr(desktop.subprocess_cross_os, "popen", spawned)
    monkeypatch.setattr(desktop.launcher, "exec_or_spawn", fallback)
    with pytest.raises(SystemExit, match="session controls could not start.*hooks are disabled"):
        desktop.main()
    spawned.assert_not_called()
    fallback.assert_not_called()


def test_project_provider_override_added_after_start_is_still_rejected(controller, tmp_path):
    async def run():
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        await start(controller, workspace)
        project = workspace / ".codex"
        project.mkdir()
        (project / "config.toml").write_text('model_provider = "foreign"\n')
        controls = desktop.thread_controls(controller.root, ROOT)
        before = controls.read_bytes()
        with pytest.raises(ValueError, match="project Codex provider overrides"):
            await turn(controller, "work")
        assert controls.read_bytes() == before

    asyncio.run(run())


@pytest.mark.parametrize("change_before", ["thread-start", "next-turn"])
def test_native_notification_mcp_and_unrelated_writes_keep_thread_controls_working(
    controller, tmp_path, monkeypatch, change_before
):
    home = tmp_path / ".codex"
    native = home / "config.toml"
    settings = {
        "model_provider": "Databricks",
        "model": "parent-model",
        "approval_policy": "on-request",
        "sandbox_mode": "workspace-write",
        "model_providers": {
            "Databricks": {
                "base_url": databricks.build_tool_base_url("codex", controller.state["workspace"])
            }
        },
    }
    monkeypatch.setenv("CODEX_HOME", str(home))
    config_io.write_toml_file(native, settings)
    controller.settings = native_configuration(controller.state, {}, resolved_models=["child"])[0]
    original_settings = copy.deepcopy(controller.settings)
    monkeypatch.setattr(desktop.codex_routing, "_configuration", native_configuration)

    async def run():
        if change_before == "next-turn":
            await start(controller, tmp_path)
        changed = {
            **settings,
            "notify": ["native-notification", "private-notification-argument"],
            "mcp_servers": {"native-server": {"command": "private-server-command"}},
            "native_unrelated_preference": {"private-root-key": "private-value"},
            "personality": "friendly",
            "tui": {"notifications": True},
        }
        config_io.write_toml_file(native, changed)
        native_before = (native.read_bytes(), native.stat().st_mtime_ns)
        if change_before == "thread-start":
            request = await start(
                controller,
                tmp_path,
                params={"model": "parent-model", "approvalPolicy": "on-request"},
            )
            assert request["params"]["model"] == "parent-model"
            assert request["params"]["approvalPolicy"] == "on-request"
            assert ROOT in controller.threads
        controls = desktop.thread_controls(controller.root, ROOT)
        before = controls.read_bytes()
        request = await turn(controller, "$smart-router status")
        assert request["params"]["responsesapiClientMetadataPatch"] == {"smart_router_state": "on"}
        assert result(await call(controller, "status"))["enabled"] is True
        assert "model" not in request["params"]
        followup = await turn(controller, "continue work", turn_id="followup")
        assert "model" not in followup["params"]
        assert controls.read_bytes() == before
        assert (native.read_bytes(), native.stat().st_mtime_ns) == native_before
        assert controller.settings == original_settings
        changed["model_providers"]["Databricks"]["base_url"] = "https://foreign.example.com"
        config_io.write_toml_file(native, changed)
        invalid_native = (native.read_bytes(), native.stat().st_mtime_ns)
        with pytest.raises(RuntimeError, match="configure --agents codex"):
            await turn(controller, "work after provider changed", turn_id="invalid-provider")
        assert controls.read_bytes() == before
        assert (native.read_bytes(), native.stat().st_mtime_ns) == invalid_native
        assert controller.settings == original_settings

    asyncio.run(run())


@pytest.mark.parametrize("change", ["workspace", "policy"])
def test_workspace_or_managed_policy_changes_still_refuse_turn_and_status(
    controller, tmp_path, monkeypatch, change
):
    async def run():
        await start(controller, tmp_path)
        controls = desktop.thread_controls(controller.root, ROOT)
        before = controls.read_bytes()
        if change == "workspace":
            changed = {**controller.state, "workspace": "https://other.example.com"}
            monkeypatch.setattr(desktop.codex_routing, "_desktop_state", lambda: changed)
        else:
            monkeypatch.setattr(
                desktop.managed_config,
                "load_managed_state",
                lambda _: {"enabled_agents": {"codex": {"smart_routing": {"enabled": False}}}},
            )
        with pytest.raises(ValueError, match="workspace changed") as caught:
            await turn(controller, "work after binding changed")
        assert desktop.error_reason(caught.value) == "workspace_changed"
        assert (await call(controller, "status"))["success"] is False
        assert controls.read_bytes() == before

    asyncio.run(run())


def test_binding_proof_write_failure_leaves_root_unavailable(controller, tmp_path, monkeypatch):
    native_write = config_io.atomic_write_text

    def write(path, text):
        if path.name == desktop.codex_routing.BINDING_PROOF_FILE:
            raise PermissionError("private binding write failed")
        return native_write(path, text)

    monkeypatch.setattr(config_io, "atomic_write_text", write)
    asyncio.run(start(controller, tmp_path))
    assert ROOT not in controller.threads
    assert ROOT in controller.unavailable
    controls = desktop.thread_controls(controller.root, ROOT)
    assert not controls.with_name(desktop.codex_routing.BINDING_PROOF_FILE).exists()
    assert asyncio.run(call(controller, "status"))["success"] is False


def test_caller_owned_thread_never_receives_a_routing_binding_proof(controller, tmp_path):
    asyncio.run(
        start(
            controller,
            tmp_path,
            params={"dynamicTools": [{"name": "ug_smart_router", "inputSchema": {}}]},
        )
    )
    assert ROOT in controller.foreign
    controls = desktop.thread_controls(controller.root, ROOT)
    assert not controls.with_name(desktop.codex_routing.BINDING_PROOF_FILE).exists()


@pytest.mark.parametrize("failure", ["native-provider", "write", "caller"])
def test_failed_or_caller_owned_resume_revokes_prior_binding_proof(
    controller, tmp_path, monkeypatch, failure
):
    async def run():
        await start(controller, tmp_path)
        controls = desktop.thread_controls(controller.root, ROOT)
        proof = controls.with_name(desktop.codex_routing.BINDING_PROOF_FILE)
        assert proof.is_file()
        before = controls.read_bytes()
        request = {
            "id": "resume",
            "method": "thread/resume",
            "params": {"threadId": ROOT, "cwd": str(tmp_path)},
        }
        if failure == "caller":
            request["params"]["dynamicTools"] = [{"name": "ug_smart_router", "inputSchema": {}}]
        await controller.before_client(request)
        if failure == "write":
            native_write = config_io.atomic_write_text

            def write(path, text):
                if path == proof:
                    raise PermissionError("private proof write failure")
                return native_write(path, text)

            monkeypatch.setattr(config_io, "atomic_write_text", write)
        response = root_response("resume", tmp_path, ROOT)
        if failure == "native-provider":
            response["result"]["modelProvider"] = "foreign"
        await controller.observe(response)
        assert not proof.exists()
        assert controls.read_bytes() == before
        if failure == "caller":
            assert ROOT in controller.foreign
        else:
            assert ROOT in controller.unavailable

    asyncio.run(run())
