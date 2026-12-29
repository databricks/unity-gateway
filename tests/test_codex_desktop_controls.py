"""Desktop stdio controls and turn attribution, with controlled gateway verdicts."""

import asyncio
import copy
import json
import os
import queue
import threading
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from ucode import cli
from ucode.agents.desktop import codex_app_server as desktop
from ucode.agents.desktop import codex_routing
from ucode.smart_routing import routing, session_env, session_log

ROOT = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"


@pytest.fixture
def controller(tmp_path, monkeypatch):
    state = {"workspace": "https://example.com", codex_routing.ENABLED_STATE_KEY: True}
    settings = {"model_provider": "Databricks", "model": "parent-model"}
    monkeypatch.setattr(codex_routing, "_desktop_state", lambda: copy.deepcopy(state))
    monkeypatch.setattr(desktop.managed_config, "load_managed_state", lambda _: {})
    monkeypatch.setattr(
        codex_routing, "_configuration", lambda *a, **k: (copy.deepcopy(settings), ["child"], False)
    )
    root = tmp_path / "controls"
    root.mkdir(mode=0o700)
    result = desktop.DesktopControls(root, state, {}, settings, ["child"])
    monkeypatch.setattr(result, "validate", Mock(return_value={"routing_disabled": False}))
    monkeypatch.setattr(desktop, "router_hook_token_with_deadline", Mock(return_value="test-token"))
    return result


async def start(controller, cwd, thread_id=ROOT, *, params=None):
    request = {
        "id": f"start-{thread_id}",
        "method": "thread/start",
        "params": {"cwd": str(cwd), **(params or {})},
    }
    await controller.before_client(request)
    await controller.observe(
        {
            "id": request["id"],
            "result": {"thread": {"id": thread_id}, "modelProvider": "Databricks", "cwd": str(cwd)},
        }
    )
    return request


async def turn(controller, text, *, thread_id=ROOT, turn_id="turn"):
    request = {
        "id": f"request-{turn_id}",
        "method": "turn/start",
        "params": {"threadId": thread_id, "input": [{"type": "text", "text": text}]},
    }
    await controller.before_client(request)
    await controller.observe({"id": request["id"], "result": {"turn": {"id": turn_id}}})
    return request


async def call(controller, action, *, thread_id=ROOT, turn_id="turn", **arguments):
    response = await controller.tool_call(
        {
            "id": "tool-call",
            "method": "item/tool/call",
            "params": {
                "threadId": thread_id,
                "turnId": turn_id,
                "tool": "ug_smart_router",
                "arguments": {"action": action, **arguments},
            },
        }
    )
    assert response is not None
    return response["result"]


def result(response):
    assert response["success"], response
    return json.loads(response["contentItems"][0]["text"])


def test_desktop_controls_preserve_selected_preset_routing_flags(controller, tmp_path, monkeypatch):
    from ucode.smart_routing import config

    preset = config.SUBAGENT_ORCH_V0_CLAUDE_ONLY
    monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, preset)
    root = tmp_path / "desktop-controls"
    root.mkdir(mode=0o700)
    selected = desktop.DesktopControls(
        root, controller.state, controller.policy, controller.settings, controller.models
    )
    assert selected.revision == preset
    assert selected.environment[desktop.ENABLE_SUBAGENT_ROUTING_ENV_VAR] == "0"


def test_startup_validation_does_not_block_native_events_or_first_turn(controller, tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def validate():
        entered.set()
        if not release.wait(timeout=5):
            raise TimeoutError("test validation was not released")
        return {"routing_disabled": False}

    controller.validate = validate

    async def run():
        try:
            await asyncio.wait_for(start(controller, tmp_path), timeout=1)
            assert await asyncio.to_thread(entered.wait, 1)
            await asyncio.wait_for(
                controller.observe({"method": "native/notification", "params": {}}),
                timeout=1,
            )
            first_turn = asyncio.create_task(turn(controller, "work"))
            await asyncio.sleep(0)
            assert not first_turn.done()
            release.set()
            await asyncio.wait_for(first_turn, timeout=2)
        finally:
            release.set()

    asyncio.run(run())


def test_on_off_on_freezes_command_turn_and_preserves_parent(controller, tmp_path):
    async def run():
        request = await start(controller, tmp_path)
        assert request["params"].get("model") is None
        initial_settings = copy.deepcopy(controller.settings)
        launch_baseline = copy.deepcopy(controller.environment)
        for index, (action, before, after) in enumerate(
            [("off", "on", "off"), ("on", "off", "on"), ("off", "on", "off"), ("on", "off", "on")]
        ):
            turn_id = str(index)
            command = await turn(controller, f"$smart-router {action}", turn_id=turn_id)
            patch = copy.deepcopy(command["params"]["responsesapiClientMetadataPatch"])
            assert patch == {"smart_router_state": before}
            result(await call(controller, action, turn_id=turn_id))
            assert command["params"]["responsesapiClientMetadataPatch"] == patch
            followup = await turn(controller, "do more work", turn_id=f"next-{index}")
            assert (
                followup["params"]["responsesapiClientMetadataPatch"]["smart_router_state"] == after
            )
            assert followup["params"].get("model") is None
        assert controller.settings == initial_settings
        assert controller.environment == launch_baseline

    asyncio.run(run())


def test_threads_and_unchanged_settings_are_isolated(controller, tmp_path):
    async def run():
        await start(controller, tmp_path)
        await start(controller, tmp_path, OTHER)
        await turn(controller, "$smart-router off")
        result(await call(controller, "off"))
        path = desktop.thread_controls(controller.root, ROOT)
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        await turn(controller, "$smart-router off", turn_id="again")
        assert "already off" in result(await call(controller, "off", turn_id="again"))["message"]
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        assert session_env.session_routing_enabled(desktop.thread_controls(controller.root, OTHER))
        assert not session_env.session_routing_enabled(path)

    asyncio.run(run())


@pytest.mark.parametrize(
    "text",
    [
        "turn Smart Router off",
        '"$smart-router off"',
        "`$smart-router off`",
        "$smart-router off because slow",
        "/smart-router off",
    ],
)
def test_off_requires_exact_unquoted_desktop_command(controller, tmp_path, text):
    async def run():
        await start(controller, tmp_path)
        await turn(controller, text)
        response = await call(controller, "off")
        assert response["success"] is False
        assert session_env.session_routing_enabled(desktop.thread_controls(controller.root, ROOT))

    asyncio.run(run())


def test_status_reads_failed_validation_without_revalidating_or_writing(controller, tmp_path):
    async def run():
        await start(controller, tmp_path)
        await turn(controller, "$smart-router off")
        result(await call(controller, "off"))
        controller.validate.return_value = {
            "routing_disabled": True,
            "warning": "models unsupported",
        }
        await turn(controller, "$smart-router on", turn_id="on")
        assert "off" in result(await call(controller, "on", turn_id="on"))["message"]
        path = desktop.thread_controls(controller.root, ROOT)
        before = {file.name: file.read_bytes() for file in path.parent.iterdir()}
        validations = controller.validate.call_count
        status = result(await call(controller, "status", turn_id="on"))
        assert status["enabled"] is False
        assert status["validation"]["routing_disabled"] is True
        assert controller.validate.call_count == validations
        assert {file.name: file.read_bytes() for file in path.parent.iterdir()} == before

    asyncio.run(run())


def test_startup_validation_failure_stamps_off(controller, tmp_path):
    async def run():
        controller.validate.return_value = {"routing_disabled": True}
        await start(controller, tmp_path)
        request = await turn(controller, "work")
        assert request["params"]["responsesapiClientMetadataPatch"]["smart_router_state"] == "off"
        assert result(await call(controller, "status"))["enabled"] is False

    asyncio.run(run())


def test_desktop_logs_bind_each_root_and_survive_off(controller, tmp_path, monkeypatch):
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "sessions")

    async def run():
        request = await start(controller, tmp_path)
        tool = next(
            tool for tool in request["params"]["dynamicTools"] if tool["name"] == "ug_smart_router"
        )
        assert "logs" in tool["inputSchema"]["properties"]["action"]["enum"]
        await start(controller, tmp_path, OTHER)
        assert result(await call(controller, "logs"))["report"] == session_log.render_table([])
        for thread_id, prompt in [(ROOT, "current chat task"), (OTHER, "other chat task")]:
            session_log.append_decision(
                "codex",
                {"session_id": thread_id},
                prompt,
                routing.RoutingDecision(
                    "custom.model", "Recorded `reason` $5.", (("custom.model", "codex"),), "stable"
                ),
                "parent",
                routing_ms=1234,
            )
        [record] = session_log.read_history("codex", ROOT)
        [foreign] = session_log.read_history("codex", OTHER)
        await turn(controller, "$smart-router off")
        result(await call(controller, "off"))
        path = desktop.thread_controls(controller.root, ROOT)
        controls_before = path.read_bytes()
        history_before = {file.name: file.read_bytes() for file in session_log.LOG_DIR.iterdir()}
        controller.validate.reset_mock()
        desktop.router_hook_token_with_deadline.reset_mock()
        report = result(await call(controller, "logs"))["report"]
        assert "current chat task" in report and "other chat task" not in report
        detail = result(await call(controller, "logs", decision=record["decision_id"][:8]))[
            "report"
        ]
        assert "Recorded `reason` $5." in detail
        missing = await call(controller, "logs", decision=foreign["decision_id"])
        assert missing["success"] is False
        assert missing["contentItems"][0]["text"] == "decision not found"
        other_report = result(await call(controller, "logs", thread_id=OTHER))["report"]
        assert "other chat task" in other_report and "current chat task" not in other_report
        controller.validate.assert_not_called()
        desktop.router_hook_token_with_deadline.assert_not_called()
        assert path.read_bytes() == controls_before
        assert {
            file.name: file.read_bytes() for file in session_log.LOG_DIR.iterdir()
        } == history_before
        assert not session_env.session_routing_enabled(path)

    asyncio.run(run())


def test_foreign_dynamic_tool_and_permissions_survive(controller, tmp_path):
    async def run():
        tool = {"name": "foreign_tool", "inputSchema": {"type": "object"}}
        request = await start(
            controller,
            tmp_path,
            params={
                "dynamicTools": [tool],
                "approvalPolicy": "on-request",
                "sandbox": "workspace-write",
                "model": "chosen-parent-model",
            },
        )
        assert request["params"]["dynamicTools"][0] == tool
        assert request["params"]["dynamicTools"][1]["name"] == "ug_smart_router"
        assert request["params"]["approvalPolicy"] == "on-request"
        assert request["params"]["sandbox"] == "workspace-write"
        assert request["params"]["model"] == "chosen-parent-model"

    asyncio.run(run())


def test_foreign_router_tool_is_not_claimed(controller, tmp_path):
    async def run():
        await start(controller, tmp_path, params={"dynamicTools": [{"name": "ug_smart_router"}]})
        assert ROOT not in controller.threads
        response = await controller.tool_call(
            {
                "id": 2,
                "method": "item/tool/call",
                "params": {
                    "threadId": ROOT,
                    "turnId": "turn",
                    "tool": "ug_smart_router",
                    "arguments": {"action": "off"},
                },
            }
        )
        assert response is None
        request = await turn(controller, "work")
        assert "responsesapiClientMetadataPatch" not in request["params"]

    asyncio.run(run())


def test_unknown_thread_has_actionable_error_without_state_mutation(controller):
    async def run():
        before = list(controller.root.iterdir())
        with pytest.raises(ValueError, match="session context is unavailable"):
            await turn(controller, "$smart-router on")
        assert list(controller.root.iterdir()) == before

    asyncio.run(run())


@pytest.mark.parametrize(
    "thread_id", ["../other", "", "not-a-thread", ROOT.upper().replace("0001", "ABCD")]
)
def test_thread_paths_never_guess_or_escape(tmp_path, thread_id):
    with pytest.raises(ValueError, match="thread ID"):
        desktop.thread_controls(tmp_path, thread_id)


def test_workspace_change_rejects_commands_without_mutation(controller, tmp_path):
    async def run():
        await start(controller, tmp_path)
        path = desktop.thread_controls(controller.root, ROOT)
        before = path.read_bytes()
        controller.state = {**controller.state, "workspace": "https://other.example.com"}
        response = await call(controller, "on")
        assert response["success"] is False
        assert "workspace changed" in response["contentItems"][0]["text"]
        assert path.read_bytes() == before

    asyncio.run(run())


def test_inherited_static_metadata_cannot_override_turn_state(controller, tmp_path):
    async def run():
        controller.settings["responses_api_metadata"] = {
            "default_model": "default",
        }
        request = await start(
            controller,
            tmp_path,
            params={
                "config": {
                    "responses_api_metadata.smart_router_state": "off",
                    "responses_api_metadata": {
                        "smart_router_recipe_name": "foreign",
                        "product": "kept",
                    },
                }
            },
        )
        metadata = request["params"]["config"]["responses_api_metadata"]
        assert metadata == {
            "default_model": "default",
            "product": "kept",
            "smart_router_recipe_name": controller.recipe,
        }
        assert "responses_api_metadata.smart_router_state" not in request["params"]["config"]
        request = await turn(controller, "work")
        assert request["params"]["responsesapiClientMetadataPatch"]["smart_router_state"] == "on"

    asyncio.run(run())


def test_static_state_in_native_settings_fails_before_mutation(controller, tmp_path):
    async def run():
        controller.settings["responses_api_metadata"] = {"smart_router_state": "off"}
        with pytest.raises(ValueError, match="static.*smart_router_state"):
            await start(controller, tmp_path)
        assert list(controller.root.iterdir()) == []

    asyncio.run(run())


def test_children_bind_native_parent_and_descendants_follow_latest_root(controller, tmp_path):
    child = "00000000-0000-4000-8000-000000000003"
    grandchild = "00000000-0000-4000-8000-000000000004"

    async def run():
        await start(controller, tmp_path)
        await start(controller, tmp_path, OTHER)
        for thread_id, parent in [(child, ROOT), (grandchild, child)]:
            await controller.observe(
                {
                    "method": "thread/started",
                    "params": {
                        "thread": {
                            "id": thread_id,
                            "source": {"subAgent": {"thread_spawn": {"parent_thread_id": parent}}},
                        }
                    },
                }
            )
        root_controls = desktop.thread_controls(controller.root, ROOT)
        assert desktop.controls_for_thread(controller.root, grandchild) == root_controls
        earlier = await turn(controller, "work")
        await turn(controller, "$smart-router off")
        result(await call(controller, "off"))
        assert not session_env.session_routing_enabled(
            desktop.controls_for_thread(controller.root, grandchild)
        )
        assert session_env.session_routing_enabled(desktop.thread_controls(controller.root, OTHER))
        assert earlier["params"]["responsesapiClientMetadataPatch"]["smart_router_state"] == "on"
        assert (
            await controller.tool_call(
                {
                    "id": 9,
                    "method": "item/tool/call",
                    "params": {
                        "threadId": child,
                        "turnId": "t",
                        "tool": "ug_smart_router",
                        "arguments": {"action": "on"},
                    },
                }
            )
            is None
        )

    asyncio.run(run())


def test_resume_keeps_explicit_state_in_same_server(controller, tmp_path):
    async def run():
        await start(controller, tmp_path)
        await turn(controller, "$smart-router off")
        result(await call(controller, "off"))
        request = {
            "id": "resume",
            "method": "thread/resume",
            "params": {"threadId": ROOT},
        }
        await controller.before_client(request)
        await controller.observe(
            {
                "id": "resume",
                "result": {
                    "thread": {"id": ROOT},
                    "modelProvider": "Databricks",
                    "cwd": str(tmp_path),
                },
            }
        )
        assert not result(await call(controller, "status"))["enabled"]

    asyncio.run(run())


def test_unknown_resume_passes_through_without_claiming_native_tools(controller, tmp_path):
    async def run():
        request = {
            "id": "resume",
            "method": "thread/resume",
            "params": {
                "threadId": ROOT,
                "cwd": str(tmp_path),
                "dynamicTools": [{"name": "ug_smart_router"}],
            },
        }
        original = copy.deepcopy(request)
        await controller.before_client(request)
        assert request == original
        assert ROOT in controller.foreign
        assert not list(controller.root.iterdir())

    asyncio.run(run())


def test_project_override_starts_an_unmanaged_desktop_chat(controller, tmp_path):
    async def run():
        project = tmp_path / "workspace"
        project.mkdir()
        settings = project / ".codex"
        settings.mkdir()
        (settings / "config.toml").write_text('model_provider = "foreign"\n')
        request = {
            "id": "project-start",
            "method": "thread/start",
            "params": {
                "cwd": str(project),
                "dynamicTools": [{"name": "ug_smart_router"}],
            },
        }
        original = copy.deepcopy(request)
        await controller.before_client(request)
        assert request == original
        assert "project-start" in controller.foreign_pending

        await controller.observe(
            {
                "id": "project-start",
                "result": {
                    "thread": {"id": ROOT},
                    "modelProvider": "Databricks",
                    "cwd": str(project),
                },
            }
        )
        assert ROOT in controller.foreign
        assert ROOT not in controller.threads
        assert not list(controller.root.iterdir())
        followup = {
            "id": "project-turn",
            "method": "turn/start",
            "params": {"threadId": ROOT, "input": []},
        }
        original_followup = copy.deepcopy(followup)
        await controller.before_client(followup)
        assert followup == original_followup

    asyncio.run(run())


def test_fork_inherits_selected_state_and_remains_independent(controller, tmp_path):
    async def run():
        await start(controller, tmp_path)
        await turn(controller, "$smart-router off")
        result(await call(controller, "off"))
        request = {
            "id": "fork",
            "method": "thread/fork",
            "params": {"threadId": ROOT, "cwd": str(tmp_path)},
        }
        await controller.before_client(request)
        await controller.observe(
            {
                "id": "fork",
                "result": {
                    "thread": {"id": OTHER},
                    "modelProvider": "Databricks",
                    "cwd": str(tmp_path),
                },
            }
        )
        assert not result(await call(controller, "status", thread_id=OTHER))["enabled"]
        result(await call(controller, "on"))
        assert not result(await call(controller, "status", thread_id=OTHER))["enabled"]

    asyncio.run(run())


@pytest.mark.parametrize("method", ["thread/start", "thread/resume", "thread/fork"])
@pytest.mark.parametrize("routing_enabled", [False, True])
def test_owned_thread_requests_enable_named_native_children_without_changing_settings(
    controller, tmp_path, method, routing_enabled
):
    async def run():
        home = codex_routing._home()
        home.mkdir(parents=True, exist_ok=True)
        files = {home / "config.toml": 'model = "saved-parent"\n', home / "hooks.json": "{}\n"}
        for path, text in files.items():
            path.write_text(text)
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files}
        await start(controller, tmp_path)
        if not routing_enabled:
            await turn(controller, "$smart-router off")
            result(await call(controller, "off"))
        settings = copy.deepcopy(controller.settings)
        request = {
            "id": "owned-thread",
            "method": method,
            "params": {
                "cwd": str(tmp_path),
                "model": "selected-parent",
                "approvalPolicy": "on-request",
                "sandbox": "workspace-write",
                "config": {
                    "model_reasoning_effort": "high",
                    "responses_api_metadata": {"product": "retained"},
                },
            },
        }
        if method != "thread/start":
            request["params"]["threadId"] = ROOT
        original = copy.deepcopy(request)
        await controller.before_client(request)
        overrides = request["params"]["config"]
        assert overrides["features.multi_agent_v2.enabled"] is True
        assert overrides["features.multi_agent_v2.non_code_mode_only"] is False
        assert overrides["model_reasoning_effort"] == "high"
        assert overrides["responses_api_metadata"] == {
            "product": "retained",
            "smart_router_recipe_name": controller.recipe,
        }
        assert {
            key: value
            for key, value in request["params"].items()
            if key not in {"config", "dynamicTools"}
        } == {key: value for key, value in original["params"].items() if key != "config"}
        response_id = ROOT if method == "thread/resume" else OTHER
        await controller.observe(
            {
                "id": request["id"],
                "result": {
                    "thread": {"id": response_id},
                    "cwd": str(tmp_path),
                    "modelProvider": "Databricks",
                },
            }
        )
        assert result(await call(controller, "status"))["enabled"] is routing_enabled
        if method == "thread/fork":
            assert (
                result(await call(controller, "status", thread_id=OTHER))["enabled"]
                is routing_enabled
            )
        assert controller.settings == settings
        assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files} == before

    asyncio.run(run())


@pytest.mark.parametrize("method", ["thread/start", "thread/resume", "thread/fork"])
def test_caller_owned_thread_keeps_native_backend_and_overrides(controller, tmp_path, method):
    async def run():
        request = {
            "id": "caller-owned",
            "method": method,
            "params": {
                "threadId": ROOT,
                "cwd": str(tmp_path),
                "model": "caller-model",
                "approvalPolicy": "on-request",
                "sandbox": "workspace-write",
                "dynamicTools": [{"name": "ug_smart_router", "inputSchema": {}}],
                "config": {"features.multi_agent_v2.enabled": False, "caller_preference": True},
            },
        }
        before = copy.deepcopy(request)
        await controller.before_client(request)
        assert request == before

    asyncio.run(run())


def test_stdio_bridge_intercepts_native_controls_and_drains_on_native_exit(controller, tmp_path):
    streams = []
    reader_threads = []

    def pipe():
        read_fd, write_fd = os.pipe()
        read, write = os.fdopen(read_fd, "rb", buffering=0), os.fdopen(write_fd, "wb", buffering=0)
        streams.extend((read, write))
        return read, write

    client_input, gui_write = pipe()
    gui_read, client_output = pipe()
    native_read, upstream_input = pipe()
    upstream_output, native_write = pipe()

    def inbox(stream):
        messages = queue.Queue()

        def read():
            try:
                while raw := stream.readline():
                    messages.put(json.loads(raw))
            except (OSError, ValueError):
                pass

        reader = threading.Thread(target=read, daemon=True)
        reader_threads.append(reader)
        reader.start()
        return messages

    gui, native = inbox(gui_read), inbox(native_read)
    completion = queue.Queue()

    def run():
        try:
            asyncio.run(
                desktop.bridge(
                    client_input, client_output, upstream_input, upstream_output, controller
                )
            )
            completion.put(None)
        except BaseException as exc:
            completion.put(exc)

    bridge_thread = threading.Thread(target=run, daemon=True)
    bridge_thread.start()

    def send(stream, message):
        stream.write(json.dumps(message).encode() + b"\n")

    try:
        send(gui_write, {"id": 1, "method": "thread/start", "params": {"cwd": str(tmp_path)}})
        started = native.get(timeout=5)
        assert started["params"]["dynamicTools"][-1]["name"] == "ug_smart_router"
        send(
            native_write,
            {
                "id": 1,
                "result": {
                    "thread": {"id": ROOT},
                    "modelProvider": "Databricks",
                    "cwd": str(tmp_path),
                },
            },
        )
        assert gui.get(timeout=5)["id"] == 1
        send(
            gui_write,
            {
                "id": 2,
                "method": "turn/start",
                "params": {
                    "threadId": ROOT,
                    "input": [{"type": "text", "text": "$smart-router off"}],
                },
            },
        )
        command = native.get(timeout=5)
        assert command["params"]["responsesapiClientMetadataPatch"] == {"smart_router_state": "on"}
        send(native_write, {"id": 2, "result": {"turn": {"id": "command"}}})
        assert gui.get(timeout=5)["id"] == 2
        send(
            native_write,
            {
                "id": "control",
                "method": "item/tool/call",
                "params": {
                    "threadId": ROOT,
                    "turnId": "command",
                    "tool": "ug_smart_router",
                    "arguments": {"action": "off"},
                },
            },
        )
        reply = native.get(timeout=5)
        assert reply["id"] == "control"
        assert "off" in result(reply["result"])["message"]
        send(
            gui_write,
            {
                "id": 3,
                "method": "turn/start",
                "params": {"threadId": ROOT, "input": [{"type": "text", "text": "work"}]},
            },
        )
        followup = native.get(timeout=5)
        assert followup["params"]["responsesapiClientMetadataPatch"] == {
            "smart_router_state": "off"
        }
        assert "model" not in followup["params"]
        native_write.close()
        assert completion.get(timeout=5) is None
        bridge_thread.join(timeout=5)
        assert not bridge_thread.is_alive()
    finally:
        for writer in (gui_write, client_output, upstream_input, native_write):
            writer.close()
        bridge_thread.join(timeout=5)
        for reader in reader_threads:
            reader.join(timeout=5)
        assert not bridge_thread.is_alive()
        assert all(not reader.is_alive() for reader in reader_threads)
        for stream in streams:
            stream.close()


@pytest.mark.parametrize(
    "argv,expected",
    [
        (["--version"], False),
        (["exec-server"], False),
        (["app-server", "generate-json-schema"], False),
        (["app-server", "--print-startup-config"], False),
        (["app-server", "--listen", "ws://localhost:1234"], False),
        (["app-server", "--stdio"], True),
        (["app-server", "--listen", "stdio://"], True),
        (["-c", "features.code_mode_host=true", "app-server"], True),
        (["--config=features.code_mode_host=true", "app-server", "--stdio"], True),
        (["-cfeatures.code_mode_host=true", "app-server", "--listen", "stdio://"], True),
        (["--enable", "code_mode_host", "-c", 'notice="--help"', "app-server"], True),
        (["-c", "generate-json-schema", "app-server"], True),
        (["-c", "features.code_mode_host=true", "app-server", "generate-json-schema"], False),
        (["-c", "features.code_mode_host=true", "app-server", "--print-startup-config"], False),
        (["-c", "features.code_mode_host=true", "app-server", "--listen", "ws://localhost"], False),
        (["-c", "app-server"], False),
        (["--config=app-server", "exec"], False),
        (["--unknown-option", "app-server"], False),
        (["--", "app-server"], False),
    ],
)
def test_only_stdio_session_invocations_are_intercepted(argv, expected):
    assert desktop.is_session_server(argv) is expected


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_public_launch_uses_installed_adapter_and_scoped_environment(
    tmp_path, monkeypatch, platform
):
    suffix = ".exe" if platform == "win32" else ""
    adapter = tmp_path / f"ug-codex-desktop{suffix}"
    app, native = tmp_path / "Codex app", tmp_path / "native codex"
    for path in (adapter, app, native):
        path.touch()
    monkeypatch.setattr(desktop.sys, "platform", platform)
    monkeypatch.setattr(desktop.sysconfig, "get_path", lambda _: str(tmp_path))
    monkeypatch.setattr(desktop, "verify_runtime", Mock())
    monkeypatch.setattr(
        codex_routing, "_desktop_state", lambda: {"workspace": "https://example.com"}
    )
    monkeypatch.setattr(desktop.managed_config, "load_managed_state", lambda _: {})
    monkeypatch.setattr(codex_routing, "_configuration", lambda *a, **k: ({}, [], False))
    configure_hook = Mock()
    monkeypatch.setattr(codex_routing, "configure_session_hook", configure_hook)
    monkeypatch.setattr(desktop, "install_skill", Mock())
    before = dict(os.environ)
    launched = []
    monkeypatch.setattr(
        desktop.launcher,
        "spawn_detached",
        lambda argv, *, env: launched.append((argv, dict(env))),
    )
    response = CliRunner().invoke(
        cli.app, ["chatgpt-desktop", "--app", str(app), "--native-cli", str(native)]
    )
    assert response.exit_code == 0, response.output
    assert launched[0][0] == [str(app)]
    assert launched[0][1]["CODEX_CLI_PATH"] == str(adapter)
    assert launched[0][1][desktop.NATIVE_CLI_ENV] == str(native)
    configure_hook.assert_called_once_with(
        {"workspace": "https://example.com"}, managed=False, native_cli=native
    )
    assert dict(os.environ) == before


def test_public_launch_uses_native_runtime_when_configuration_blocks_controls(
    tmp_path, monkeypatch
):
    app, native = tmp_path / "Codex app", tmp_path / "native codex"
    app.touch()
    native.touch()
    adapter = tmp_path / "ug-codex-desktop"
    adapter.touch()
    monkeypatch.setattr(desktop.sys, "platform", "darwin")
    monkeypatch.setattr(desktop.sysconfig, "get_path", lambda _: str(tmp_path))
    monkeypatch.setattr(desktop, "verify_runtime", Mock())
    monkeypatch.setattr(
        codex_routing,
        "_desktop_state",
        lambda: {"workspace": "https://example.com"},
    )
    monkeypatch.setattr(desktop.managed_config, "load_managed_state", lambda _: {})
    monkeypatch.setattr(
        codex_routing,
        "_configuration",
        Mock(side_effect=RuntimeError("Codex hooks are disabled.")),
    )
    configure_hook, install = Mock(), Mock()
    monkeypatch.setattr(codex_routing, "configure_session_hook", configure_hook)
    monkeypatch.setattr(desktop, "install_skill", install)
    launched = []
    monkeypatch.setattr(
        desktop.launcher,
        "spawn_detached",
        lambda argv, *, env: launched.append((argv, dict(env))),
    )

    desktop.launch(app, native)

    assert launched[0][0] == [str(app)]
    assert launched[0][1]["CODEX_CLI_PATH"] == str(native)
    assert launched[0][1][desktop.NATIVE_CLI_ENV] == str(native)
    configure_hook.assert_not_called()
    install.assert_not_called()


def test_windows_wsl_and_incompatible_launch_fail_actionably(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop.sys, "platform", "linux")
    with pytest.raises(RuntimeError, match="WSL is unsupported"):
        desktop.launch(tmp_path / "app", tmp_path / "native")
