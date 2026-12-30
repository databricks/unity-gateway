"""Native metadata attribution at main-turn and subagent-spawn boundaries."""

import asyncio
import copy
import json
import threading
from concurrent.futures import Future
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest
from typer.testing import CliRunner

from ucode import cli
from ucode.constants import SMART_ROUTING_ENV_KEYS
from ucode.smart_routing import codex_interposer, session_env, session_log
from ucode.smart_routing.codex_auto import AUTO_MODEL
from ucode.smart_routing.codex_metadata import (
    ROUTING_STATE_KEY,
    RoutingMetadata,
    stamp_spawn,
)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("name", ["reviewer", "reviewer__sr_on", "reviewer__sr_on__sr_off"])
def test_spawn_stamp_preserves_routed_model_and_opaque_input(enabled, name):
    payload = {
        "tool_input": {"task_name": name, "message": {"encrypted": "opaque"}, "fork_turns": "all"}
    }
    output = {
        "systemMessage": "routing notice",
        "hookSpecificOutput": {"updatedInput": {"model": "gpt-6-sol"}},
    }
    before = copy.deepcopy((payload, output))
    stamped = stamp_spawn(payload, enabled, output)
    assert stamped["systemMessage"] == "routing notice"
    hook = stamped["hookSpecificOutput"]
    assert hook["permissionDecision"] == "allow"
    assert hook["updatedInput"] == {
        "task_name": f"reviewer__sr_{'on' if enabled else 'off'}",
        "message": {"encrypted": "opaque"},
        "fork_turns": "all",
        "model": "gpt-6-sol",
    }
    assert (payload, output) == before


@pytest.mark.parametrize("mode", ["routed", "disabled", "no-token", "no-route"])
def test_real_hook_stamps_latest_state_and_records_routing_outcome(tmp_path, monkeypatch, mode):
    enabled = mode != "disabled"
    controls = tmp_path / "controls.json"
    controls.write_text(json.dumps({} if enabled else dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")))
    target = codex_interposer.codex_savings
    target.config_path(controls).write_text("{}")
    (tmp_path / "savings-spawns").mkdir()
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    token = Mock(return_value=None if mode == "no-token" else "existing-token")
    route = Mock(
        return_value={
            "hookSpecificOutput": {"updatedInput": {"model": "gpt-6-luna"}},
        }
        if mode == "routed"
        else None
    )
    monkeypatch.setattr(cli, "_router_hook_token", token)
    monkeypatch.setattr("ucode.smart_routing.codex_routing.route_pre_tool_use", route)
    result = CliRunner().invoke(
        cli.app,
        ["codex-router-hook", "route-subagent", "--host", "https://example.com"],
        input=json.dumps(
            {
                "tool_name": "collaboration.spawn_agent",
                "session_id": "root",
                "agent_id": "child",
                "tool_use_id": "nested-spawn",
                "tool_input": {"task_name": "nested", "message": "work"},
            }
        ),
    )
    assert result.exit_code == 0, result.output
    updated = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]
    assert updated == {
        "task_name": f"nested__sr_{'on' if enabled else 'off'}",
        "message": "work",
        **({"model": "gpt-6-luna"} if mode == "routed" else {}),
    }
    receipts = list((tmp_path / "savings-spawns").glob("*.json"))
    assert len(receipts) == 1
    assert json.loads(receipts[0].read_text()) == {
        "thread": "child",
        "call": "nested-spawn",
        "routed": mode == "routed",
        "model": "gpt-6-luna" if mode == "routed" else None,
    }
    assert token.call_count == int(enabled)
    assert route.call_count == int(mode in ("routed", "no-route"))


@pytest.mark.parametrize("failure", ["transient", "permission", "invalid", "missing"])
def test_hook_controls_failure_never_stamps_inherited_launch_state(tmp_path, monkeypatch, failure):
    controls = tmp_path / "controls.json"
    disabled = dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")
    controls.write_text(json.dumps(disabled))
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setattr(session_env, "CONTROLS_READ_RETRY_SECONDS", 0)
    errors = {
        "transient": [PermissionError("controls locked"), disabled],
        "permission": PermissionError("controls locked"),
        "invalid": ValueError("invalid controls"),
        "missing": FileNotFoundError("controls missing"),
    }
    read = Mock(side_effect=errors[failure])
    monkeypatch.setattr(session_env, "_read", read)
    token = Mock(side_effect=AssertionError("Unknown or off controls must not route"))
    monkeypatch.setattr(cli, "_router_hook_token", token)
    result = CliRunner().invoke(
        cli.app,
        ["codex-router-hook", "route-subagent", "--host", "https://example.com"],
        input=json.dumps(
            {
                "tool_name": "collaboration.spawn_agent",
                "tool_input": {"task_name": "nested", "message": "work"},
            }
        ),
    )
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    if failure == "transient":
        updated = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]
        assert updated == {"task_name": "nested__sr_off", "message": "work"}
    else:
        assert result.stdout == ""
    attempts = {"transient": 2, "permission": session_env.CONTROLS_READ_ATTEMPTS}
    assert read.call_count == attempts.get(failure, 1)
    token.assert_not_called()


class Wire:
    def __init__(self):
        self.messages = []

    async def send(self, raw):
        message = json.loads(raw)
        self.messages.append(message)


def controller(tmp_path):
    controls = tmp_path / "controls.json"
    controls.write_text("{}")
    tui = Wire()
    metadata = RoutingMetadata(controls, lambda _: None)
    return metadata, tui, controls


@pytest.mark.parametrize("entrypoint", ["read", "turn"])
def test_controls_read_retries_denial_and_uses_latest_state(tmp_path, monkeypatch, entrypoint):
    async def run():
        metadata, tui, _ = controller(tmp_path)
        read = Mock(
            side_effect=[
                PermissionError("controls locked"),
                dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"),
            ]
        )
        monkeypatch.setattr(session_env, "_read", read)
        message = {"id": "input", "method": "turn/start", "params": {"threadId": "main"}}

        if entrypoint == "turn":
            forwarded = await asyncio.wait_for(metadata.before_tui(message), 2)
            assert forwarded["params"]["responsesapiClientMetadataPatch"] == {
                ROUTING_STATE_KEY: "off"
            }
        else:
            assert await asyncio.wait_for(metadata.enabled(), 2) is False
        assert read.call_count == 2
        assert tui.messages == []

    asyncio.run(run())


@pytest.mark.parametrize(
    ("validation", "logged"),
    [
        (
            {
                "routing_disabled": True,
                "router_name": "stable",
                "available_route_options": [{"model": "gpt-5", "harness": "codex"}],
            },
            1,
        ),
        ({"routing_disabled": False}, 0),
        ({"routing_disabled": True, "router_name": "stable", "logged": True}, 0),
    ],
    ids=["unsupported", "supported", "toggle-already-logged"],
)
def test_route_validation_is_logged_once_for_the_root_thread(tmp_path, validation, logged):
    async def run():
        metadata, _, _ = controller(tmp_path)
        turn = {"id": "input", "method": "turn/start", "params": {"threadId": "root"}}
        # The first prompt can precede the startup check's result file.
        await asyncio.wait_for(metadata.before_tui(copy.deepcopy(turn)), 2)
        session_env.validation_result_path(metadata.controls).write_text(json.dumps(validation))
        for _ in range(2):
            await asyncio.wait_for(metadata.before_tui(copy.deepcopy(turn)), 2)

    asyncio.run(run())
    records = session_log.read_records("codex", "root", session_log.ROUTE_VALIDATION_TYPE)
    assert [(r["harness"], r["session_id"], r["router_name"]) for r in records] == (
        [("codex", "root", "stable")] if logged else []
    )


class StreamingWire(Wire):
    def __init__(self):
        super().__init__()
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()
        self.read_finished = asyncio.Event()
        self.closed = False

    async def send(self, raw):
        await super().send(raw)
        self.outgoing.put_nowait(json.loads(raw))

    async def __aiter__(self):
        try:
            while (message := await self.incoming.get()) is not None:
                yield json.dumps(message)
        finally:
            self.read_finished.set()


@pytest.fixture
def running_interposer(tmp_path, monkeypatch):
    @asynccontextmanager
    async def run(
        *,
        controls_text="{}",
        log=lambda _: None,
        auto_picker=False,
        validate_model_list=None,
        savings=False,
        startup_verdict=None,
        launch=None,
    ):
        controls = tmp_path / "controls.json"
        if controls_text is not None:
            controls.write_text(controls_text)
        if savings:
            codex_interposer.codex_savings.config_path(controls).write_text(
                json.dumps(
                    {
                        "usage_directory": str(tmp_path / "usage"),
                        "price_cache": str(tmp_path / "prices.json"),
                        "first_prompt": False,
                    }
                )
            )
        upstream, tui = StreamingWire(), StreamingWire()

        @asynccontextmanager
        async def connect(*args, **kwargs):
            try:
                yield upstream
            finally:
                upstream.closed = True

        monkeypatch.setattr(codex_interposer, "connect", connect)
        task = asyncio.create_task(
            codex_interposer._handle_tui(
                tui,
                "ws://localhost",
                None,
                log,
                session_controls=controls,
                auto_picker=auto_picker,
                validate_model_list=validate_model_list,
                startup_verdict=startup_verdict,
                launch=launch,
            )
        )
        try:
            for thread in ({"id": "main"}, {"id": "child", "parentThreadId": "main"}):
                message = {"result": {"thread": thread}}
                upstream.incoming.put_nowait(message)
                assert await asyncio.wait_for(tui.outgoing.get(), 2) == message
            yield task, upstream, tui, controls
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    return run


@pytest.mark.parametrize("savings,stall", [(False, None), (True, "controls"), (True, "accounting")])
@pytest.mark.parametrize("native_raw", [False, True])
def test_native_usage_opt_in_and_forwarding_survive_stalled_accounting(
    running_interposer, monkeypatch, savings, native_raw, stall
):
    entered, release = threading.Event(), threading.Event()
    target = codex_interposer.codex_savings
    owner, name = (target, "_read") if stall == "controls" else (target.Accounting, "engine")
    original = getattr(owner, name)

    def stalled(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    if savings:
        monkeypatch.setattr(owner, name, stalled)

    async def run():
        async with running_interposer(savings=savings) as (task, upstream, tui, _):
            try:
                if savings:
                    assert await asyncio.to_thread(entered.wait, 2)
                tui.incoming.put_nowait(
                    {
                        "id": "start",
                        "method": "thread/start",
                        "params": {
                            "model": "gpt-6-astra",
                            "experimentalRawEvents": native_raw,
                        },
                    }
                )
                forwarded = await asyncio.wait_for(upstream.outgoing.get(), 2)
                assert forwarded["params"]["experimentalRawEvents"] is (savings or native_raw)
                approval = {
                    "id": "start",
                    "method": "item/commandExecution/requestApproval",
                    "params": {"threadId": "main", "turnId": "t", "itemId": "command"},
                }
                upstream.incoming.put_nowait(approval)
                assert await asyncio.wait_for(tui.outgoing.get(), 2) == approval
                opened = {"id": "start", "result": {"thread": {"id": "main"}}}
                upstream.incoming.put_nowait(opened)
                assert await asyncio.wait_for(tui.outgoing.get(), 2) == opened
                response = {
                    "method": "rawResponse/completed",
                    "params": {"threadId": "main", "turnId": "t", "responseId": "r", "usage": None},
                }
                ordinary = {"method": "item/agentMessage/delta", "params": {"delta": "native text"}}
                upstream.incoming.put_nowait(response)
                upstream.incoming.put_nowait(ordinary)
                if native_raw or not savings:
                    assert await asyncio.wait_for(tui.outgoing.get(), 2) == response
                assert await asyncio.wait_for(tui.outgoing.get(), 2) == ordinary
                assert not task.done()
            finally:
                release.set()

    asyncio.run(run())


def test_auto_savings_prices_real_models_before_presentation(
    running_interposer, tmp_path, monkeypatch
):
    from decimal import Decimal

    from ucode.smart_routing import codex_savings
    from ucode.smart_routing.pricing import ModelPrice, write_price_cache
    from ucode.smart_routing.session_env import SESSION_ENV_VAR

    release = threading.Event()
    original_engine = codex_savings.Accounting.engine

    def delayed_engine(*args, **kwargs):
        assert release.wait(5)
        return original_engine(*args, **kwargs)

    monkeypatch.setattr(codex_savings.Accounting, "engine", delayed_engine)

    async def run():
        async with running_interposer(auto_picker=True, savings=True) as (
            _,
            upstream,
            tui,
            controls,
        ):
            main, cheap = "gpt-6-astra", "gpt-6-luna"
            write_price_cache(
                tmp_path / "prices.json",
                {
                    main: ModelPrice(
                        input=Decimal(10),
                        output=Decimal(20),
                        cache_read=Decimal(5),
                        cache_write_5m=Decimal("12.5"),
                    ),
                    cheap: ModelPrice(
                        input=Decimal(1),
                        output=Decimal(2),
                        cache_read=Decimal("0.5"),
                        cache_write_5m=Decimal("1.25"),
                    ),
                },
            )
            await list_models(upstream, tui, "models")
            root = await start_thread(upstream, tui, {"model": main})
            # Native settings updates also show Auto, without changing the billed model.
            upstream.incoming.put_nowait(
                {
                    "method": "thread/settings/updated",
                    "params": {"threadId": root, "threadSettings": {"model": main}},
                }
            )
            shown = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert shown["params"]["threadSettings"]["model"] == AUTO_MODEL
            release.set()
            (controls.parent / "savings-spawns").mkdir()
            codex_savings.record_spawn(
                {"agent_id": root, "tool_use_id": "spawn"},
                {"hookSpecificOutput": {"updatedInput": {"model": cheap}}},
                {SESSION_ENV_VAR: str(controls)},
            )
            messages = [
                {
                    "method": "thread/started",
                    "params": {
                        "thread": {"id": "priced-child", "parentThreadId": root, "model": cheap}
                    },
                },
                {
                    "method": "item/completed",
                    "params": {
                        "threadId": root,
                        "item": {
                            "id": "spawn",
                            "type": "subAgentActivity",
                            "kind": "started",
                            "agentThreadId": "priced-child",
                            "model": cheap,
                        },
                    },
                },
            ]
            for thread in (root, "priced-child"):
                messages.extend(
                    [
                        {
                            "method": "turn/started",
                            "params": {"threadId": thread, "turn": {"id": "t"}},
                        },
                        {
                            "method": "rawResponse/completed",
                            "params": {
                                "threadId": thread,
                                "turnId": "t",
                                "responseId": "response",
                                "usage": {
                                    "inputTokens": 1000,
                                    "cachedInputTokens": 100,
                                    "cacheWriteInputTokens": 400,
                                    "outputTokens": 100,
                                    "reasoningOutputTokens": 20,
                                },
                            },
                        },
                        {
                            "method": "turn/completed",
                            "params": {
                                "threadId": thread,
                                "turn": {"id": "t", "status": "completed"},
                            },
                        },
                    ]
                )
            for message in messages:
                upstream.incoming.put_nowait(message)
            sentinel = {"method": "ping"}
            upstream.incoming.put_nowait(sentinel)
            while await asyncio.wait_for(tui.outgoing.get(), 2) != sentinel:
                pass
            # A skill command is itself a new turn. Its unfinished tokens must
            # not prevent a report of the completed task, or enter that report.
            before = controls.read_bytes()
            upstream.incoming.put_nowait(
                {"method": "turn/started", "params": {"threadId": root, "turn": {"id": "usage"}}}
            )
            task_response = next(
                message
                for message in messages
                if message["method"] == "rawResponse/completed"
                and message["params"]["threadId"] == root
            )
            command_response = {
                **task_response,
                "params": {**task_response["params"], "turnId": "usage", "responseId": "command"},
            }
            upstream.incoming.put_nowait(command_response)
            request = native_tool_request(root, "usage")
            request["params"]["turnId"] = "usage"
            upstream.incoming.put_nowait(request)
            response = await asyncio.wait_for(upstream.outgoing.get(), 5)
            assert response["id"] == request["id"]
            assert response["result"]["success"] is True
            report = json.loads(response["result"]["contentItems"][0]["text"])["report"]
            assert "Actual estimated cost: $0.0138" in " ".join(report.split())
            assert "Baseline estimated cost: $0.0250" in " ".join(report.split())
            assert "Est. saved: $0.01 (45%)" in report
            assert main in report and cheap in report and AUTO_MODEL not in report
            assert "current command excluded" in report
            assert controls.read_bytes() == before
            assert json.loads(codex_savings.footer_path(controls).read_text())["savings"] is None
            upstream.incoming.put_nowait(
                {
                    "method": "turn/completed",
                    "params": {"threadId": root, "turn": {"id": "usage", "status": "completed"}},
                }
            )
            upstream.incoming.put_nowait(sentinel)
            while await asyncio.wait_for(tui.outgoing.get(), 2) != sentinel:
                pass
        # Closing the connection drains the collector before inspecting its output.
        (ledger,) = (tmp_path / "usage").glob("*.json")
        document = json.loads(ledger.read_text())
        assert document["incomplete_usage"] is False
        assert document["pending_steps"] == 0
        assert {entry["baseline"] for entry in document["entries"]} == {main}
        assert {entry["served"] for entry in document["entries"]} == {main, cheap}
        assert {
            entry["served"]: entry["usage"]["cache_creation_input_tokens"]
            for entry in document["entries"]
        } == {main: 800, cheap: 400}
        assert (
            json.loads(codex_savings.footer_path(controls).read_text())["savings"]["saved"] is True
        )

    try:
        asyncio.run(run())
    finally:
        release.set()


@pytest.mark.parametrize("params", [{}, {"params": None}, {"params": []}])
def test_savings_preserves_invalid_start_requests_for_native_errors(running_interposer, params):
    async def run():
        async with running_interposer(savings=True) as (task, upstream, tui, _):
            request = {"id": "start", "method": "thread/start", **params}
            tui.incoming.put_nowait(request)
            assert await asyncio.wait_for(upstream.outgoing.get(), 2) == request
            error = {"id": "start", "error": {"code": -32602, "message": "Invalid params"}}
            upstream.incoming.put_nowait(error)
            assert await asyncio.wait_for(tui.outgoing.get(), 2) == error
            assert not task.done()

    asyncio.run(run())


def test_controls_recovery_gates_main_input_and_preserves_forwarding(
    running_interposer, monkeypatch
):
    async def run():
        async with running_interposer() as (task, upstream, tui, controls):
            retry_started = asyncio.Event()
            release_read = threading.Event()
            loop = asyncio.get_running_loop()
            original_read = session_env._read
            attempts = 0

            def read(path):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise PermissionError("controls locked")
                if attempts == 2:
                    loop.call_soon_threadsafe(retry_started.set)
                    if not release_read.wait(5):
                        raise TimeoutError("test did not release the controls read")
                return original_read(path)

            monkeypatch.setattr(session_env, "_read", read)
            try:
                user_input = {
                    "id": "input",
                    "method": "turn/start",
                    "params": {"threadId": "main", "input": [{"type": "text", "text": "work"}]},
                }
                steering = {
                    "id": "steer",
                    "method": "turn/steer",
                    "params": {"threadId": "main", "input": [{"type": "text", "text": "wait"}]},
                }
                approval = {"id": "approval", "result": {"decision": "accept"}}
                child_interrupt = {
                    "id": "stop-child",
                    "method": "turn/interrupt",
                    "params": {"threadId": "child", "turnId": "child-turn"},
                }
                main_interrupt = {
                    "id": "escape",
                    "method": "turn/interrupt",
                    "params": {"threadId": "main", "turnId": "main-turn"},
                }
                for message in (user_input, steering, approval, child_interrupt, main_interrupt):
                    tui.incoming.put_nowait(message)
                await asyncio.wait_for(retry_started.wait(), 2)
                for expected in (approval, child_interrupt, main_interrupt):
                    assert await asyncio.wait_for(upstream.outgoing.get(), 2) == expected
                assert upstream.messages == [approval, child_interrupt, main_interrupt]
                child_update = {"method": "turn/started", "params": {"threadId": "child"}}
                upstream.incoming.put_nowait(child_update)
                assert await asyncio.wait_for(tui.outgoing.get(), 2) == child_update

                controls.write_text(json.dumps(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")))
                release_read.set()
                forwarded = await asyncio.wait_for(upstream.outgoing.get(), 2)
                assert forwarded == {
                    **user_input,
                    "params": {
                        **user_input["params"],
                        "responsesapiClientMetadataPatch": {ROUTING_STATE_KEY: "off"},
                    },
                }
                assert await asyncio.wait_for(upstream.outgoing.get(), 2) == steering
                assert all(message.get("method") != "error" for message in tui.messages)
                tui.incoming.put_nowait(None)
                await asyncio.wait_for(task, 2)
                assert upstream.closed
                assert upstream.read_finished.is_set() and tui.read_finished.is_set()
            finally:
                release_read.set()

    asyncio.run(run())


@pytest.mark.parametrize("controls_text", [None, "{invalid"])
def test_bad_controls_do_not_prevent_connection(running_interposer, controls_text):
    async def run():
        async with running_interposer(controls_text=controls_text) as (task, upstream, tui, _):
            initialize = {"id": "init", "method": "initialize", "params": {"clientInfo": {}}}
            tui.incoming.put_nowait(initialize)
            forwarded = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert forwarded["params"]["capabilities"] == {"experimentalApi": True}
            assert not task.done()
            assert not upstream.closed
            assert all(message.get("method") != "error" for message in tui.messages)
            tui.incoming.put_nowait(None)
            await asyncio.wait_for(task, 2)

    asyncio.run(run())


@pytest.mark.parametrize(
    "error",
    [
        PermissionError("controls locked"),
        ValueError("invalid controls"),
        FileNotFoundError("missing"),
    ],
    ids=["permission", "invalid", "missing"],
)
def test_controls_failure_is_silent_and_recovers_on_next_turn(
    running_interposer, monkeypatch, error
):
    async def run():
        logs = []
        async with running_interposer(log=logs.append) as (task, upstream, tui, controls):
            read = Mock(side_effect=error)
            message = {
                "id": "input",
                "method": "turn/start",
                "params": {
                    "threadId": "main",
                    "responsesapiClientMetadataPatch": {"other": "kept"},
                },
            }
            with monkeypatch.context() as denied:
                denied.setattr(session_env, "_read", read)
                tui.incoming.put_nowait(message)
                assert await asyncio.wait_for(upstream.outgoing.get(), 2) == message
            attempts = (
                session_env.CONTROLS_READ_ATTEMPTS if isinstance(error, PermissionError) else 1
            )
            assert read.call_count == attempts
            assert not task.done()
            assert not upstream.closed
            assert any(str(controls) in line and str(error) in line for line in logs)

            controls.write_text(json.dumps(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")))
            next_turn = {"id": "next", "method": "turn/start", "params": {"threadId": "main"}}
            tui.incoming.put_nowait(next_turn)
            forwarded = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert forwarded["params"]["responsesapiClientMetadataPatch"] == {
                ROUTING_STATE_KEY: "off"
            }
            assert upstream.messages == [message, forwarded]
            assert all(message.get("method") != "error" for message in tui.messages)
            tui.incoming.put_nowait(None)
            await asyncio.wait_for(task, 2)
            assert upstream.closed
            assert upstream.read_finished.is_set() and tui.read_finished.is_set()

    asyncio.run(run())


@pytest.mark.parametrize("existing_patch", [None, {"other": "kept"}])
def test_turn_metadata_preserves_other_fields_and_does_not_modify_child_input(
    tmp_path, existing_patch
):
    async def run():
        metadata, _, controls = controller(tmp_path)
        metadata.children.add("child")
        for enabled in (True, False, True):
            controls.write_text(
                json.dumps({} if enabled else dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"))
            )
            message = {
                "id": "start",
                "method": "turn/start",
                "params": {
                    "threadId": "main",
                    "input": [{"type": "text", "text": "work"}],
                    "model": "chosen",
                    "responsesapiClientMetadata": {"caller": "kept"},
                    "responsesapiClientMetadataPatch": existing_patch,
                },
            }
            forwarded = await metadata.before_tui(copy.deepcopy(message))
            expected = copy.deepcopy(message)
            expected["params"]["responsesapiClientMetadataPatch"] = {
                **(existing_patch or {}),
                ROUTING_STATE_KEY: "on" if enabled else "off",
            }
            assert forwarded == expected
            child = {
                "id": "child-start",
                "method": "turn/start",
                "params": {"threadId": "child", "input": []},
            }
            assert await metadata.before_tui(copy.deepcopy(child)) == child

    asyncio.run(run())


def test_toggle_finishes_normally_and_next_turn_uses_latest_state(running_interposer):
    async def run():
        async with running_interposer() as (task, upstream, tui, controls):
            start = {"id": "toggle", "method": "turn/start", "params": {"threadId": "main"}}
            tui.incoming.put_nowait(start)
            first = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert first["params"]["responsesapiClientMetadataPatch"] == {ROUTING_STATE_KEY: "on"}
            started = {
                "method": "turn/started",
                "params": {"threadId": "main", "turn": {"id": "toggle-turn"}},
            }
            upstream.incoming.put_nowait(started)
            assert await asyncio.wait_for(tui.outgoing.get(), 2) == started

            controls.write_text(json.dumps(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")))
            confirmation = {
                "method": "item/agentMessage/delta",
                "params": {"threadId": "main", "delta": "Smart Router is off."},
            }
            completed = {
                "method": "turn/completed",
                "params": {"threadId": "main", "turn": {"id": "toggle-turn"}},
            }
            for message in (confirmation, completed):
                upstream.incoming.put_nowait(message)
                assert await asyncio.wait_for(tui.outgoing.get(), 2) == message
            assert upstream.messages == [first]

            next_turn = {"id": "next", "method": "turn/start", "params": {"threadId": "main"}}
            tui.incoming.put_nowait(next_turn)
            second = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert second["params"]["responsesapiClientMetadataPatch"] == {ROUTING_STATE_KEY: "off"}
            assert upstream.messages == [first, second]
            tui.incoming.put_nowait(None)
            await asyncio.wait_for(task, 2)

    asyncio.run(run())


def test_child_navigation_does_not_change_child_attribution(tmp_path):
    metadata, _, _ = controller(tmp_path)
    metadata.observe({"id": 1, "result": {"thread": {"id": "main", "source": "cli"}}})
    metadata.observe(
        {
            "id": 2,
            "result": {
                "thread": {
                    "id": "child",
                    "source": {"subAgent": {"thread_spawn": {"parent_thread_id": "main"}}},
                }
            },
        }
    )
    assert metadata.children == {"child"}


async def register_native_router(upstream, tui, method="thread/start", params=None):
    thread_id = "1cbd36a0-177f-4df1-a5c2-5495a86a04a7"
    tui.incoming.put_nowait({"id": "native-start", "method": method, "params": params or {}})
    request = await asyncio.wait_for(upstream.outgoing.get(), 2)
    if method == "thread/start":
        assert request["params"]["dynamicTools"][0]["name"] == "ug_smart_router"
    reply = {"id": "native-start", "result": {"thread": {"id": thread_id}}}
    upstream.incoming.put_nowait(reply)
    assert await asyncio.wait_for(tui.outgoing.get(), 2) == reply
    tui.incoming.put_nowait(
        {
            "id": "off-command",
            "method": "turn/start",
            "params": {
                "threadId": thread_id,
                "input": [
                    {"type": "text", "text": "$smart-router off"},
                    {
                        "type": "skill",
                        "name": "smart-router",
                        "path": "/skills/smart-router/SKILL.md",
                    },
                ],
            },
        }
    )
    assert (await asyncio.wait_for(upstream.outgoing.get(), 2))["method"] == "turn/start"
    started = {"id": "off-command", "result": {"turn": {"id": "turn"}}}
    upstream.incoming.put_nowait(started)
    assert await asyncio.wait_for(tui.outgoing.get(), 2) == started
    return thread_id


def native_tool_request(thread_id, action="off"):
    return {
        "id": "native-call",
        "method": "item/tool/call",
        "params": {
            "threadId": thread_id,
            "turnId": "turn",
            "callId": "call",
            "tool": "ug_smart_router",
            "arguments": {"action": action},
        },
    }


def test_native_tool_is_serviced_by_host_and_other_requests_forward(
    running_interposer, monkeypatch
):
    monkeypatch.setenv("ISAAC_SMART_ROUTER_FEEDBACK", "0")

    async def run():
        async with running_interposer() as (task, upstream, tui, controls):
            thread_id = await register_native_router(upstream, tui)
            request = native_tool_request(thread_id)
            upstream.incoming.put_nowait(request)
            response = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert response["id"] == request["id"]
            assert response["result"]["success"] is True
            assert "Smart Router is off" in response["result"]["contentItems"][0]["text"]
            assert json.loads(controls.read_text()) == dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")
            upstream.incoming.put_nowait(native_tool_request("child", "on"))
            rejected = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert rejected["result"]["success"] is False
            assert "only to this session's root" in rejected["result"]["contentItems"][0]["text"]
            assert json.loads(controls.read_text()) == dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")
            foreign = native_tool_request(thread_id)
            foreign["params"]["tool"] = "another_tool"
            upstream.incoming.put_nowait(foreign)
            assert await asyncio.wait_for(tui.outgoing.get(), 2) == foreign
            assert request not in tui.messages
            assert not task.done()

    asyncio.run(run())


@pytest.mark.parametrize("method", ["thread/start", "thread/resume", "thread/fork"])
def test_native_launch_preserves_controls_policy_input_and_turn_metadata(
    running_interposer, monkeypatch, method
):
    from ucode.smart_routing import feedback
    from ucode.smart_routing.codex_launch import CodexLaunch

    monkeypatch.setenv("ISAAC_SMART_ROUTER_FEEDBACK", "1")
    monkeypatch.setenv("ROUTER_POLICIES_VERSION", "v1")
    # Keep automatic feedback upload outside this in-memory protocol test.
    observation = Mock(return_value=None)
    monkeypatch.setattr(feedback, "queue_routing_off_observation", observation)

    async def run():
        launch = CodexLaunch.parse(["--no-daemon", "--approve-for-me", "resume", "saved"])
        async with running_interposer(launch=launch) as (_, upstream, tui, controls):
            native_params = (
                {
                    "sandbox": "workspace-write",
                    "approvalPolicy": "on-request",
                    "approvalsReviewer": "auto_review",
                }
                if method == "thread/start"
                else {}
            )
            thread_id = await register_native_router(upstream, tui, method, native_params)
            startup = next(m for m in upstream.messages if m.get("method") == method)
            assert startup["params"]["sandbox"] == "workspace-write"
            assert startup["params"]["approvalPolicy"] == "on-request"
            assert startup["params"]["approvalsReviewer"] == "auto_review"
            assert session_env.read_latest_user_instruction(controls) == "$smart-router off"
            turn = next(m for m in upstream.messages if m.get("method") == "turn/start")
            assert turn["params"]["responsesapiClientMetadataPatch"][ROUTING_STATE_KEY] == "on"
            upstream.incoming.put_nowait(native_tool_request(thread_id))
            response = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert response["result"]["success"] is True
            assert json.loads(controls.read_text()) == dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")
            assert observation.call_count == 1
            tui.incoming.put_nowait(
                {
                    "id": "next",
                    "method": "turn/start",
                    "params": {
                        "threadId": thread_id,
                        "input": [{"type": "text", "text": "New sample task"}],
                    },
                }
            )
            followup = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert followup["params"]["responsesapiClientMetadataPatch"][ROUTING_STATE_KEY] == "off"
            assert session_env.read_latest_user_instruction(controls) == "New sample task"

    asyncio.run(run())


def test_directory_launch_forwards_confirmed_root_inputs_through_interposer(
    running_interposer, tmp_path
):
    from ucode.smart_routing.codex_launch import CodexLaunch

    async def run():
        launch = CodexLaunch.parse(["--add-dir", "extra dir", "--sandbox", "read-only"])
        async with running_interposer(launch=launch) as (_, upstream, tui, _):
            tui.incoming.put_nowait(
                {
                    "id": "new",
                    "method": "thread/start",
                    "params": {"cwd": str(tmp_path), "sandbox": "read-only"},
                }
            )
            config = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert config["method"] == "config/read"
            upstream.incoming.put_nowait(
                {
                    "id": config["id"],
                    "result": {
                        "config": {
                            "sandbox_workspace_write": {
                                "writable_roots": [str(tmp_path / "configured")]
                            }
                        }
                    },
                }
            )
            startup = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert startup["id"] == "new"
            assert startup["params"]["sandbox"] == "read-only"
            assert startup["params"]["runtimeWorkspaceRoots"] == [
                str(tmp_path),
                str(tmp_path / "configured"),
                str(tmp_path / "extra dir"),
            ]
            assert startup["params"]["dynamicTools"][0]["name"] == "ug_smart_router"
            assert all(m.get("id") != config["id"] for m in tui.messages)

    asyncio.run(run())


def test_resume_launch_retains_validation_log_and_warning_lifecycle(
    running_interposer, monkeypatch, tmp_path
):
    from ucode.smart_routing.codex_launch import CodexLaunch

    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "validation-logs")

    async def run():
        launch = CodexLaunch.parse(["--no-daemon", "resume", "saved", "--sandbox", "read-only"])
        async with running_interposer(launch=launch) as (_, upstream, tui, controls):
            session_env.validation_result_path(controls).write_text(
                json.dumps(
                    {"routing_disabled": True, "validation_failed": True, "router_name": "stable"}
                )
            )
            thread_id = await register_native_router(upstream, tui, "thread/resume")
            dismissed = session_env.validation_dismissed_path(controls)
            assert not dismissed.exists()
            for method in ("turn/started", "turn/completed"):
                message = {
                    "method": method,
                    "params": {"threadId": thread_id, "turn": {"id": "turn"}},
                }
                upstream.incoming.put_nowait(message)
                assert await asyncio.wait_for(tui.outgoing.get(), 2) == message
            assert dismissed.exists()
            records = session_log.read_records(
                "codex", thread_id, session_log.ROUTE_VALIDATION_TYPE
            )
            assert len(records) == 1 and records[0]["validation_failed"] is True

    asyncio.run(run())


@pytest.mark.parametrize("method", ["thread/start", "thread/resume"])
def test_caller_owned_smart_router_calls_and_replies_forward(
    running_interposer, monkeypatch, method
):
    monkeypatch.setenv("ISAAC_SMART_ROUTER_FEEDBACK", "0")

    async def run():
        async with running_interposer() as (task, upstream, tui, controls):
            caller_thread = "2cbd36a0-177f-4df1-a5c2-5495a86a04a7"
            tool = {
                "type": "function",
                "name": "ug_smart_router",
                "description": "Caller-owned routing control",
                "inputSchema": {"type": "object", "properties": {"action": {"type": "string"}}},
            }
            params = {"dynamicTools": [tool]}
            if method == "thread/resume":
                params["threadId"] = caller_thread
            request = {"id": "caller-start", "method": method, "params": params}
            tui.incoming.put_nowait(request)
            assert await asyncio.wait_for(upstream.outgoing.get(), 2) == request
            bound = {"id": "caller-start", "result": {"thread": {"id": caller_thread}}}
            upstream.incoming.put_nowait(bound)
            assert await asyncio.wait_for(tui.outgoing.get(), 2) == bound

            async def caller_handles_tool():
                before = controls.read_text()
                call = native_tool_request(caller_thread, "on")
                call["id"] = "caller-call"
                upstream.incoming.put_nowait(call)
                assert await asyncio.wait_for(tui.outgoing.get(), 2) == call
                reply = {
                    "id": "caller-call",
                    "result": {
                        "success": True,
                        "contentItems": [{"type": "inputText", "text": "Caller handled routing"}],
                    },
                }
                tui.incoming.put_nowait(reply)
                assert await asyncio.wait_for(upstream.outgoing.get(), 2) == reply
                assert controls.read_text() == before

            await caller_handles_tool()
            for tools in (None, []):
                resume = {
                    "id": "caller-resume",
                    "method": "thread/resume",
                    "params": {"threadId": caller_thread},
                }
                if tools is not None:
                    resume["params"]["dynamicTools"] = tools
                tui.incoming.put_nowait(resume)
                assert await asyncio.wait_for(upstream.outgoing.get(), 2) == resume
                resumed = {"id": resume["id"], "result": {"thread": {"id": caller_thread}}}
                upstream.incoming.put_nowait(resumed)
                assert await asyncio.wait_for(tui.outgoing.get(), 2) == resumed
                await caller_handles_tool()
            thread_id = await register_native_router(upstream, tui)
            upstream.incoming.put_nowait(native_tool_request(thread_id))
            response = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert response["result"]["success"] is True
            assert json.loads(controls.read_text()) == dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")
            await caller_handles_tool()
            caller_thread = thread_id
            request = {
                "id": "caller-takes-over",
                "method": "thread/resume",
                "params": {"threadId": caller_thread, "dynamicTools": [tool]},
            }
            tui.incoming.put_nowait(request)
            assert await asyncio.wait_for(upstream.outgoing.get(), 2) == request
            bound = {"id": request["id"], "result": {"thread": {"id": caller_thread}}}
            upstream.incoming.put_nowait(bound)
            assert await asyncio.wait_for(tui.outgoing.get(), 2) == bound
            await caller_handles_tool()
            assert not task.done()

    asyncio.run(run())


@pytest.mark.parametrize(
    "method,params",
    [
        ("item/tool/call", {"tool": "ug_smart_router", "threadId": "root"}),
        ("item/tool/call", {"tool": "ug_smart_router", "turnId": "turn"}),
        (
            "item/tool/call",
            {"tool": "ug_smart_router", "threadId": {}, "turnId": "turn"},
        ),
        (
            "item/tool/call",
            {"tool": "ug_smart_router", "threadId": "root", "turnId": []},
        ),
        ("turn/completed", None),
        ("turn/completed", {"threadId": "root", "turn": None}),
        ("turn/completed", {"threadId": "root", "turn": []}),
        ("turn/completed", {"threadId": {}, "turn": {"id": "turn"}}),
        ("turn/completed", {"threadId": "root", "turn": {"id": []}}),
        ("turn/interrupt", None),
        ("turn/interrupt", []),
        ("turn/interrupt", {"threadId": {}, "turnId": "turn"}),
        ("turn/interrupt", {"threadId": "root", "turnId": []}),
    ],
)
def test_malformed_feedback_frames_preserve_relay_and_subsequent_toggle(
    running_interposer, monkeypatch, method, params
):
    monkeypatch.setenv("ISAAC_SMART_ROUTER_FEEDBACK", "0")

    async def run():
        async with running_interposer() as (task, upstream, tui, controls):
            thread_id = await register_native_router(upstream, tui)
            malformed = {"id": "malformed", "method": method, "params": params}
            source, destination = (tui, upstream) if method == "turn/interrupt" else (upstream, tui)
            source.incoming.put_nowait(malformed)
            assert await asyncio.wait_for(destination.outgoing.get(), 2) == malformed
            assert json.loads(controls.read_text()) == {}

            upstream.incoming.put_nowait(native_tool_request(thread_id))
            reply = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert reply["id"] == "native-call"
            assert reply["result"]["success"]
            assert json.loads(controls.read_text()) == dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")
            completed = {
                "method": "turn/completed",
                "params": {"threadId": thread_id, "turn": {"id": "turn"}},
            }
            upstream.incoming.put_nowait(completed)
            assert await asyncio.wait_for(tui.outgoing.get(), 2) == completed
            ping = {"id": "after-malformed", "method": "ping"}
            tui.incoming.put_nowait(ping)
            assert await asyncio.wait_for(upstream.outgoing.get(), 2) == ping
            assert not task.done()

    asyncio.run(run())


def test_native_tool_preparation_does_not_block_interrupts_or_other_frames(
    running_interposer, monkeypatch
):
    started, release = threading.Event(), threading.Event()

    def execute(self, params):
        started.set()
        if not release.wait(5):
            raise RuntimeError("test did not release preparation")
        return {"message": "preparation finished"}

    monkeypatch.setattr(codex_interposer.CodexSmartRouter, "execute", execute)

    async def run():
        async with running_interposer() as (_, upstream, tui, _):
            thread_id = await register_native_router(upstream, tui)
            upstream.incoming.put_nowait(native_tool_request(thread_id))
            try:
                assert await asyncio.to_thread(started.wait, 2)
                interrupt = {
                    "id": "interrupt",
                    "method": "turn/interrupt",
                    "params": {"threadId": thread_id, "turnId": "turn"},
                }
                tui.incoming.put_nowait(interrupt)
                assert await asyncio.wait_for(upstream.outgoing.get(), 2) == interrupt
                notice = {"method": "turn/completed", "params": {"threadId": thread_id}}
                upstream.incoming.put_nowait(notice)
                assert await asyncio.wait_for(tui.outgoing.get(), 2) == notice
            finally:
                release.set()
            reply = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert reply["result"]["success"] is True

    asyncio.run(run())


def test_overlapping_pending_deliveries_keep_each_process_during_backpressure(
    running_interposer, monkeypatch
):
    from ucode.smart_routing import feedback

    monkeypatch.setenv("ISAAC_SMART_ROUTER_FEEDBACK", "1")
    monkeypatch.delenv("ISAAC_LAUNCH_MODE", raising=False)
    # Exercise the real picker and router while controlling only the external uploads.
    monkeypatch.setattr(feedback, "prepare_codex_feedback", Mock(return_value=None))
    processes, monitored, report_ids = [], [], []

    def submit(report_id, _env, **_kwargs):
        process = object()
        processes.append(process)
        report_ids.append(report_id)
        return process

    async def wait_for_feedback(process):
        monitored.append(process)
        return True

    monkeypatch.setattr(feedback, "submit_codex_feedback", submit)
    monkeypatch.setattr(feedback, "wait_for_feedback", wait_for_feedback)

    async def run():
        blocked, release = asyncio.Queue(), asyncio.Event()
        send = StreamingWire.send

        async def backpressure(wire, raw):
            message = json.loads(raw)
            if message.get("method") == "warning":
                blocked.put_nowait(message)
                await release.wait()
            await send(wire, raw)

        monkeypatch.setattr(StreamingWire, "send", backpressure)
        async with running_interposer(auto_picker=True) as (_, upstream, tui, controls):
            thread_id, _ = await register_auto_picker(upstream, tui)
            main = "gpt-one"
            try:
                for index in range(2):
                    if index:
                        upstream.incoming.put_nowait(native_tool_request(thread_id, "on"))
                        assert (await asyncio.wait_for(upstream.outgoing.get(), 2))["result"][
                            "success"
                        ]
                        assert json.loads(controls.read_text()) == {}
                    prompt = await open_auto_selection(
                        upstream, tui, thread_id, "gpt-two", "high", main=main
                    )
                    await answer_auto_prompt(
                        upstream,
                        tui,
                        prompt,
                        ["Provide a reason", "user_note: I want a fixed manual model."],
                    )
                    await ack_picker_requests(upstream, 2)
                    updated = await asyncio.wait_for(tui.outgoing.get(), 2)
                    assert updated["params"]["threadSettings"]["model"] == "gpt-two"
                    assert json.loads(controls.read_text()) == dict.fromkeys(
                        SMART_ROUTING_ENV_KEYS, "0"
                    )
                    notice = await asyncio.wait_for(blocked.get(), 2)
                    assert report_ids[index] in notice["params"]["message"]
                    main = "gpt-two"
            finally:
                release.set()
            notices = [await asyncio.wait_for(tui.outgoing.get(), 2) for _ in range(2)]
            assert all(item["method"] == "warning" for item in notices)
            assert len(set(report_ids)) == 2
            for report_id in report_ids:
                assert sum(report_id in item["params"]["message"] for item in notices) == 1
            assert len(monitored) == 2
            assert set(monitored) == set(processes)
            assert upstream.outgoing.empty(), "delivery must not start a model or shell request"

    asyncio.run(run())


def test_turn_completed_prunes_feedback_turn_state(running_interposer, monkeypatch):
    inputs = []

    real_input = codex_interposer.CodexFeedbackInput

    class SpyInput(real_input):
        def __init__(self, send):
            super().__init__(send)
            inputs.append(self)

    monkeypatch.setattr(codex_interposer, "CodexFeedbackInput", SpyInput)

    async def run():
        async with running_interposer() as (_, upstream, tui, _):
            thread_id = await register_native_router(upstream, tui)
            upstream.incoming.put_nowait(native_tool_request(thread_id, action="cancel"))
            response = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert response["id"] == "native-call"
            assert response["result"]["success"]
            interrupt = {
                "id": "interrupt",
                "method": "turn/interrupt",
                "params": {"threadId": thread_id, "turnId": "turn"},
            }
            tui.incoming.put_nowait(interrupt)
            assert await asyncio.wait_for(upstream.outgoing.get(), 2) == interrupt
            feedback_input = inputs[0]
            assert feedback_input.canceled_turns == {(thread_id, "turn")}
            for _ in range(2):
                completed = {
                    "method": "turn/completed",
                    "params": {"threadId": thread_id, "turn": {"id": "turn"}},
                }
                upstream.incoming.put_nowait(completed)
                assert await asyncio.wait_for(tui.outgoing.get(), 2) == completed
            assert feedback_input.canceled_turns == set(), (
                "a second completed turn must not re-mark the pruned turn as canceled"
            )

    asyncio.run(run())


@pytest.mark.parametrize(
    "ending",
    [
        "cancel",
        "interrupt",
        "completed",
        "disconnect",
        "error",
        "invalid_choice",
        "short",
    ],
)
def test_native_selector_replies_stay_local_and_cancel_cleanly(
    running_interposer, monkeypatch, ending
):
    from ucode.smart_routing import feedback

    monkeypatch.setenv("ISAAC_SMART_ROUTER_FEEDBACK", "1")
    monkeypatch.delenv("ISAAC_LAUNCH_MODE", raising=False)
    # Only transcript inspection and upload are outside this in-memory wire test.
    monkeypatch.setattr(feedback, "prepare_codex_feedback", Mock(return_value=None))
    submit = Mock()
    monkeypatch.setattr(feedback, "submit_codex_feedback", submit)
    delivery = AsyncMock()
    monkeypatch.setattr(feedback, "wait_for_feedback", delivery)
    invalid_answers = {
        "invalid_choice": ["unknown"],
        "short": ["Provide a reason", "user_note:   slow   "],
    }

    async def run():
        async with running_interposer(auto_picker=True) as (task, upstream, tui, controls):
            thread_id, _ = await register_auto_picker(upstream, tui)
            prompt = await open_auto_selection(upstream, tui, thread_id, "gpt-two", "high")
            assert prompt["method"] == "item/tool/requestUserInput"
            assert prompt["params"]["threadId"] == thread_id
            question = prompt["params"]["questions"][0]
            assert [option["label"] for option in question["options"]] == [
                "Provide a reason",
                "Cancel",
            ]
            approval = {"id": "unrelated-approval", "result": {"decision": "accept"}}
            tui.incoming.put_nowait(approval)
            assert await asyncio.wait_for(upstream.outgoing.get(), 2) == approval
            if ending == "disconnect":
                tui.incoming.put_nowait(None)
                await asyncio.wait_for(task, 2)
                submit.assert_not_called()
                delivery.assert_not_called()
                assert json.loads(controls.read_text()) == {}
                assert upstream.outgoing.empty()
                return
            if ending == "interrupt":
                message = {
                    "id": "escape",
                    "method": "turn/interrupt",
                    "params": {"threadId": thread_id, "turnId": "turn"},
                }
                tui.incoming.put_nowait(message)
                assert await asyncio.wait_for(upstream.outgoing.get(), 2) == message
            elif ending == "completed":
                message = {
                    "method": "turn/completed",
                    "params": {"threadId": thread_id, "turn": {"id": "turn"}},
                }
                upstream.incoming.put_nowait(message)
                assert await asyncio.wait_for(tui.outgoing.get(), 2) == message
                # Finishing an inference turn must not dismiss the model picker.
                assert tui.outgoing.empty()
            if ending != "interrupt":
                result = {
                    "answers": {
                        question["id"]: {"answers": invalid_answers.get(ending, ["Cancel"])}
                    }
                }
                reply = (
                    {"id": prompt["id"], "result": result}
                    if ending != "error"
                    else {"id": prompt["id"], "error": {"code": -32601, "message": "unsupported"}}
                )
                tui.incoming.put_nowait(reply)
            resolved = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert resolved == {
                "method": "serverRequest/resolved",
                "params": {"threadId": thread_id, "requestId": prompt["id"]},
            }
            if ending == "error" or ending in invalid_answers:
                rollback = await asyncio.wait_for(upstream.outgoing.get(), 2)
                assert rollback["params"] == {
                    "threadId": thread_id,
                    "model": "gpt-one",
                    "effort": "medium",
                }
                upstream.incoming.put_nowait({"id": rollback["id"], "result": {}})
                warning = await asyncio.wait_for(tui.outgoing.get(), 2)
                assert warning["method"] == "warning"
                expected = (
                    "feedback prompt"
                    if ending == "error"
                    else "Reason too short (4/16 characters)"
                    if ending == "short"
                    else "Invalid feedback"
                )
                assert expected in warning["params"]["message"]
            updated = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert updated["method"] == "thread/settings/updated"
            assert updated["params"]["threadSettings"]["model"] == AUTO_MODEL
            assert updated["params"]["threadSettings"]["effort"] == "medium"
            submit.assert_not_called()
            delivery.assert_not_called()
            assert json.loads(controls.read_text()) == {}
            tui.incoming.put_nowait({"id": prompt["id"], "result": {"answers": {}}})
            sentinel = {"id": "after-stale", "method": "ping"}
            tui.incoming.put_nowait(sentinel)
            assert await asyncio.wait_for(upstream.outgoing.get(), 2) == sentinel
            assert upstream.outgoing.empty()
            assert tui.outgoing.empty(), "a rejected reason must not reopen the prompt"
            if ending == "short":
                retry = await open_auto_selection(upstream, tui, thread_id, "gpt-two", "high")
                await answer_auto_prompt(upstream, tui, retry, ["Cancel"])
                updated = await asyncio.wait_for(tui.outgoing.get(), 2)
                assert updated["params"]["threadSettings"]["model"] == AUTO_MODEL
                submit.assert_not_called()
                assert json.loads(controls.read_text()) == {}

    asyncio.run(run())


async def register_auto_picker(upstream, tui, *, base_effort="medium", real_effort=None):
    from ucode.smart_routing.codex_auto import AUTO_MODEL

    tui.incoming.put_nowait({"id": "models", "method": "model/list", "params": {}})
    assert (await asyncio.wait_for(upstream.outgoing.get(), 2))["method"] == "model/list"
    rows = catalog_rows(base_effort)
    upstream.incoming.put_nowait({"id": "models", "result": {"data": rows}})
    catalog = await asyncio.wait_for(tui.outgoing.get(), 2)
    assert [row["model"] for row in catalog["result"]["data"]] == [AUTO_MODEL, "gpt-one", "gpt-two"]
    auto_row = catalog["result"]["data"][0]
    assert (auto_row["supportedReasoningEfforts"], auto_row["defaultReasoningEffort"]) == (
        [],
        "medium",
    )
    thread_id = "1cbd36a0-177f-4df1-a5c2-5495a86a04a7"
    tui.incoming.put_nowait({"id": "auto-start", "method": "thread/start", "params": {}})
    assert (await asyncio.wait_for(upstream.outgoing.get(), 2))["params"]["dynamicTools"]
    upstream.incoming.put_nowait(
        {
            "id": "auto-start",
            "result": {
                "thread": {"id": thread_id},
                "model": "gpt-one",
                "reasoningEffort": "medium",
            },
        }
    )
    assert (await asyncio.wait_for(tui.outgoing.get(), 2))["result"]["model"] == AUTO_MODEL
    settings = dict.fromkeys(
        ("approvalPolicy", "approvalsReviewer", "cwd", "modelProvider", "sandboxPolicy"), None
    )
    settings.update(model="gpt-one", effort="medium", collaborationMode={"mode": "default"})
    upstream.incoming.put_nowait(
        {
            "method": "thread/settings/updated",
            "params": {"threadId": thread_id, "threadSettings": settings},
        }
    )
    assert (await asyncio.wait_for(tui.outgoing.get(), 2))["params"]["threadSettings"][
        "model"
    ] == AUTO_MODEL
    if real_effort is not None:
        settings["effort"] = real_effort
        await notify_thread_settings(upstream, tui, thread_id, settings)
    return thread_id, settings


async def open_auto_selection(upstream, tui, thread_id, model, effort=None, main="gpt-one"):
    message = {
        "id": "pick",
        "method": "thread/settings/update",
        "params": {"threadId": thread_id, "model": model, "effort": effort},
    }
    tui.incoming.put_nowait(message)
    forwarded = await asyncio.wait_for(upstream.outgoing.get(), 2)
    assert forwarded["params"] == {"threadId": thread_id, "model": main}
    upstream.incoming.put_nowait({"id": "pick", "result": {}})
    assert await asyncio.wait_for(tui.outgoing.get(), 2) == {"id": "pick", "result": {}}
    prompt = await asyncio.wait_for(tui.outgoing.get(), 2)
    assert prompt["method"] == "item/tool/requestUserInput"
    return prompt


async def answer_auto_prompt(upstream, tui, prompt, answers):
    question = prompt["params"]["questions"][0]
    tui.incoming.put_nowait(
        {"id": prompt["id"], "result": {"answers": {question["id"]: {"answers": answers}}}}
    )
    assert await asyncio.wait_for(tui.outgoing.get(), 2) == {
        "method": "serverRequest/resolved",
        "params": {"threadId": prompt["params"]["threadId"], "requestId": prompt["id"]},
    }
    assert not any(message.get("id") == prompt["id"] for message in upstream.messages), (
        "native question replies must stay local"
    )


async def notify_thread_settings(upstream, tui, thread_id, settings):
    """Feed an app-server settings notification through and return its TUI relay."""
    upstream.incoming.put_nowait(
        {
            "method": "thread/settings/updated",
            "params": {"threadId": thread_id, "threadSettings": settings},
        }
    )
    return await asyncio.wait_for(tui.outgoing.get(), 2)


async def reselect_auto_with_placeholder(
    upstream, tui, thread_id, settings, *, notification_before_save=True, before_save=None
):
    """Reselect Auto; returns the forwarded native defaults batchWrite.

    The placeholder must never reach Codex: the forwarded effort is the real one.
    """
    from ucode.smart_routing.codex_auto import AUTO_MODEL, PLACEHOLDER_EFFORT

    tui.incoming.put_nowait(
        {
            "id": "native-effort",
            "method": "thread/settings/update",
            "params": {
                "threadId": thread_id,
                "model": None,
                "effort": PLACEHOLDER_EFFORT,
                "collaborationMode": {
                    "mode": "default",
                    "settings": {"model": AUTO_MODEL, "reasoning_effort": PLACEHOLDER_EFFORT},
                },
            },
        }
    )
    forwarded = await asyncio.wait_for(upstream.outgoing.get(), 2)
    assert forwarded["params"]["collaborationMode"]["settings"]["model"] == "gpt-one"
    # The placeholder is rewritten to the real effort (or dropped when unset) before
    # forwarding; Codex applies the collaboration mode in preference to the top level.
    assert forwarded["params"].get("effort") == settings["effort"]
    mode_settings = forwarded["params"]["collaborationMode"]["settings"]
    assert mode_settings.get("reasoning_effort") == settings["effort"]
    notification = {
        "method": "thread/settings/updated",
        "params": {
            "threadId": thread_id,
            "threadSettings": {**settings, "effort": settings["effort"]},
        },
    }
    if notification_before_save:
        upstream.incoming.put_nowait(notification)
        await asyncio.wait_for(tui.outgoing.get(), 2)
    upstream.incoming.put_nowait({"id": "native-effort", "result": {}})
    assert (await asyncio.wait_for(tui.outgoing.get(), 2))["id"] == "native-effort"
    if before_save is not None:
        await before_save()
    tui.incoming.put_nowait(
        {
            "id": "native-save",
            "method": "config/batchWrite",
            "params": {
                "edits": [
                    {"keyPath": "model", "value": AUTO_MODEL},
                    {"keyPath": "model_reasoning_effort", "value": PLACEHOLDER_EFFORT},
                ]
            },
        }
    )
    saved = await asyncio.wait_for(upstream.outgoing.get(), 2)
    if not notification_before_save:
        # The applied settings can also reach us only after the save has been sent.
        upstream.incoming.put_nowait(notification)
        await asyncio.wait_for(tui.outgoing.get(), 2)
    return saved


def test_auto_catalog_never_uses_advanced_effort(running_interposer):
    async def run():
        async with running_interposer(auto_picker=True) as (_, upstream, tui, _):
            # A max base default must not leak into the synthetic Auto row and reopen
            # the native effort popup; the helper asserts the Auto row's empty effort
            # list and non-advanced default on this max-default catalog.
            await register_auto_picker(upstream, tui, base_effort="max")

    asyncio.run(run())


@pytest.mark.parametrize("turn_id", [None, "previous-turn"])
def test_auto_picker_interrupt_restores_input_and_can_reopen(running_interposer, turn_id):
    from ucode.smart_routing.codex_auto import AUTO_MODEL

    async def run():
        async with running_interposer(auto_picker=True) as (task, upstream, tui, controls):
            thread_id, _ = await register_auto_picker(upstream, tui)
            for _ in range(2):
                prompt = await open_auto_selection(upstream, tui, thread_id, AUTO_MODEL)
                interrupt = {
                    "id": "escape",
                    "method": "turn/interrupt",
                    "params": {"threadId": thread_id, "turnId": turn_id},
                }
                tui.incoming.put_nowait(interrupt)
                assert await asyncio.wait_for(upstream.outgoing.get(), 2) == interrupt
                assert (await asyncio.wait_for(tui.outgoing.get(), 2))[
                    "method"
                ] == "serverRequest/resolved"
                assert (await asyncio.wait_for(tui.outgoing.get(), 2))[
                    "method"
                ] == "thread/settings/updated"
                tui.incoming.put_nowait({"id": prompt["id"], "result": {"answers": {}}})
                tui.incoming.put_nowait(
                    {
                        "id": "next",
                        "method": "turn/start",
                        "params": {
                            "threadId": thread_id,
                            "model": AUTO_MODEL,
                            "collaborationMode": {"settings": {"model": AUTO_MODEL}},
                        },
                    }
                )
                forwarded = await asyncio.wait_for(upstream.outgoing.get(), 2)
                assert forwarded["method"] == "turn/start"
                assert forwarded["params"]["model"] == "gpt-one"
                assert forwarded["params"]["collaborationMode"]["settings"]["model"] == "gpt-one"
                assert json.loads(controls.read_text()) == {}
            assert not task.done()

    asyncio.run(run())


def test_auto_mode_switch_preserves_collaboration_and_config_opens_picker(running_interposer):
    from ucode.smart_routing.codex_auto import AUTO_MODEL

    async def run():
        async with running_interposer(auto_picker=True) as (_, upstream, tui, _):
            thread_id, _ = await register_auto_picker(upstream, tui)
            mode = {"mode": "plan", "settings": {"model": AUTO_MODEL, "reasoning_effort": "high"}}
            tui.incoming.put_nowait(
                {
                    "id": "mode",
                    "method": "thread/settings/update",
                    "params": {"threadId": thread_id, "collaborationMode": mode},
                }
            )
            forwarded = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert forwarded["params"] == {
                "threadId": thread_id,
                "collaborationMode": {
                    **mode,
                    "settings": {"model": "gpt-one", "reasoning_effort": "high"},
                },
            }
            upstream.incoming.put_nowait({"id": "mode", "result": {}})
            assert await asyncio.wait_for(tui.outgoing.get(), 2) == {"id": "mode", "result": {}}
            tui.incoming.put_nowait(
                {
                    "id": "save",
                    "method": "config/value/write",
                    "params": {"keyPath": "model", "value": AUTO_MODEL},
                }
            )
            assert (await asyncio.wait_for(upstream.outgoing.get(), 2))["params"][
                "value"
            ] == "gpt-one"
            upstream.incoming.put_nowait({"id": "save", "result": {}})
            assert (await asyncio.wait_for(tui.outgoing.get(), 2))["id"] == "save"
            prompt = await asyncio.wait_for(tui.outgoing.get(), 2)
            await answer_auto_prompt(upstream, tui, prompt, [])
            assert (await asyncio.wait_for(tui.outgoing.get(), 2))[
                "method"
            ] == "thread/settings/updated"

    asyncio.run(run())


@pytest.mark.parametrize("explicit_model", [False, True])
@pytest.mark.parametrize("current_effort", [None, "medium"])
def test_auto_session_effort_update_does_not_open_picker(
    running_interposer, current_effort, explicit_model
):
    from ucode.smart_routing.codex_auto import AUTO_MODEL

    async def run():
        async with running_interposer(auto_picker=True) as (_, upstream, tui, _):
            thread_id, settings = await register_auto_picker(upstream, tui)
            settings["effort"] = current_effort
            await notify_thread_settings(upstream, tui, thread_id, settings)
            # The TUI emits the update with an explicit null model; both shapes are
            # treated the same and a real effort choice is never stripped.
            update_params = {
                "threadId": thread_id,
                **({"model": None} if explicit_model else {}),
                "effort": "high",
                "collaborationMode": {
                    "mode": "default",
                    "settings": {"model": AUTO_MODEL, "reasoning_effort": "high"},
                },
            }
            tui.incoming.put_nowait(
                {"id": "effort", "method": "thread/settings/update", "params": update_params}
            )
            forwarded = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert forwarded["params"] == {
                "threadId": thread_id,
                **({"model": None} if explicit_model else {}),
                "effort": "high",
                "collaborationMode": {
                    "mode": "default",
                    "settings": {"model": "gpt-one", "reasoning_effort": "high"},
                },
            }
            upstream.incoming.put_nowait({"id": "effort", "result": {}})
            assert (await asyncio.wait_for(tui.outgoing.get(), 2))["id"] == "effort"
            tui.incoming.put_nowait(
                {
                    "id": "save-effort",
                    "method": "config/value/write",
                    "params": {"keyPath": "model_reasoning_effort", "value": "high"},
                }
            )
            assert (await asyncio.wait_for(upstream.outgoing.get(), 2))["params"]["value"] == "high"
            upstream.incoming.put_nowait({"id": "save-effort", "result": {}})
            assert (await asyncio.wait_for(tui.outgoing.get(), 2))["id"] == "save-effort"
            assert tui.outgoing.empty()
            settings["effort"] = "high"
            await notify_thread_settings(upstream, tui, thread_id, settings)
            tui.incoming.put_nowait(
                {
                    "id": "select-auto",
                    "method": "config/value/write",
                    "params": {"keyPath": "model", "value": AUTO_MODEL},
                }
            )
            assert (await asyncio.wait_for(upstream.outgoing.get(), 2))["params"][
                "value"
            ] == "gpt-one"
            upstream.incoming.put_nowait({"id": "select-auto", "result": {}})
            assert (await asyncio.wait_for(tui.outgoing.get(), 2))["id"] == "select-auto"
            prompt = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert prompt["params"]["questions"][0]["id"] == "auto_main_model"
            assert upstream.outgoing.empty()
            await answer_auto_prompt(upstream, tui, prompt, [])
            updated = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert updated["params"]["threadSettings"]["effort"] == "high"

    asyncio.run(run())


@pytest.mark.parametrize("notification_before_save", [False, True])
@pytest.mark.parametrize("real_effort", [None, "high"])
def test_reselect_auto_cancel_keeps_real_effort(
    running_interposer, real_effort, notification_before_save
):
    async def run():
        async with running_interposer(auto_picker=True) as (_, upstream, tui, _):
            thread_id, settings = await register_auto_picker(upstream, tui)
            settings["effort"] = real_effort
            await notify_thread_settings(upstream, tui, thread_id, settings)
            saved = await reselect_auto_with_placeholder(
                upstream,
                tui,
                thread_id,
                settings,
                notification_before_save=notification_before_save,
            )
            assert {edit["keyPath"]: edit["value"] for edit in saved["params"]["edits"]} == {
                "model": "gpt-one",
                "model_reasoning_effort": real_effort,
            }
            upstream.incoming.put_nowait({"id": saved["id"], "result": {}})
            assert (await asyncio.wait_for(tui.outgoing.get(), 2))["id"] == "native-save"
            prompt = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert prompt["params"]["questions"][0]["id"] == "auto_main_model"
            await answer_auto_prompt(upstream, tui, prompt, [])
            updated = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert updated["params"]["threadSettings"]["effort"] == real_effort
            assert upstream.outgoing.empty()

    asyncio.run(run())


def test_reselect_auto_capture_survives_intervening_request(running_interposer):
    async def run():
        async with running_interposer(auto_picker=True) as (_, upstream, tui, _):
            thread_id, settings = await register_auto_picker(upstream, tui, real_effort="high")

            async def send_ping():
                # An unrelated request between the placeholder update and the save
                # must not disturb the rewrite: the save still carries the real effort.
                ping = {"id": "other", "method": "ping", "params": {}}
                tui.incoming.put_nowait(ping)
                assert await asyncio.wait_for(upstream.outgoing.get(), 2) == ping

            saved = await reselect_auto_with_placeholder(
                upstream, tui, thread_id, settings, before_save=send_ping
            )
            assert {edit["keyPath"]: edit["value"] for edit in saved["params"]["edits"]} == {
                "model": "gpt-one",
                "model_reasoning_effort": "high",
            }

    asyncio.run(run())


def test_reselect_auto_controls_read_failure_warns(running_interposer):
    async def run():
        async with running_interposer(auto_picker=True) as (_, upstream, tui, controls):
            thread_id, settings = await register_auto_picker(upstream, tui, real_effort="high")
            saved = await reselect_auto_with_placeholder(upstream, tui, thread_id, settings)
            controls.unlink()
            upstream.incoming.put_nowait({"id": saved["id"], "result": {}})
            assert (await asyncio.wait_for(tui.outgoing.get(), 2))["id"] == "native-save"
            # The failure only warns: the real effort is already on the thread and
            # stays reported, and no routing rollback or restore is attempted.
            warning = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert warning["method"] == "warning"
            updated = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert updated["params"]["threadSettings"]["effort"] == "high"
            assert upstream.outgoing.empty()

    asyncio.run(run())


@pytest.mark.parametrize("real_effort,chosen", [(None, "medium"), ("high", "high")])
def test_reselect_auto_confirmation_saves_real_effort(running_interposer, real_effort, chosen):
    async def run():
        async with running_interposer(auto_picker=True) as (_, upstream, tui, _):
            thread_id, settings = await register_auto_picker(upstream, tui)
            settings["effort"] = real_effort
            await notify_thread_settings(upstream, tui, thread_id, settings)
            saved = await reselect_auto_with_placeholder(upstream, tui, thread_id, settings)
            assert {edit["keyPath"]: edit["value"] for edit in saved["params"]["edits"]} == {
                "model": "gpt-one",
                "model_reasoning_effort": real_effort,
            }
            upstream.incoming.put_nowait({"id": saved["id"], "result": {}})
            assert (await asyncio.wait_for(tui.outgoing.get(), 2))["id"] == "native-save"
            prompt = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert prompt["params"]["questions"][0]["id"] == "auto_main_model"
            await answer_auto_prompt(upstream, tui, prompt, ["gpt-one"])
            prompt = await asyncio.wait_for(tui.outgoing.get(), 2)
            question = prompt["params"]["questions"][0]
            # The prefill is the real effort; an unset one falls back to the row default
            # and completing the flow makes the user's pick an explicit choice.
            assert (question["id"], question["options"][0]["label"]) == ("auto_effort", chosen)
            await answer_auto_prompt(upstream, tui, prompt, [chosen])
            update = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert update["params"] == {"threadId": thread_id, "model": "gpt-one", "effort": chosen}
            upstream.incoming.put_nowait({"id": update["id"], "result": {}})
            request = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert {edit["keyPath"]: edit["value"] for edit in request["params"]["edits"]} == {
                "model": "gpt-one",
                "model_reasoning_effort": chosen,
            }
            upstream.incoming.put_nowait({"id": request["id"], "result": {}})
            updated = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert updated["params"]["threadSettings"]["effort"] == chosen
            assert upstream.outgoing.empty()

    asyncio.run(run())


def test_reselect_auto_failed_save_keeps_real_effort(running_interposer):
    from ucode.smart_routing.codex_auto import AUTO_MODEL

    async def run():
        async with running_interposer(auto_picker=True) as (_, upstream, tui, _):
            # The placeholder never landed, so a failed save needs no undo: the real
            # effort stays on the thread and the picker gate reopens.
            thread_id, settings = await register_auto_picker(upstream, tui, real_effort="high")
            saved = await reselect_auto_with_placeholder(upstream, tui, thread_id, settings)
            upstream.incoming.put_nowait({"id": saved["id"], "error": {"code": -32602}})
            assert (await asyncio.wait_for(tui.outgoing.get(), 2))["id"] == "native-save"
            assert upstream.outgoing.empty()
            prompt = await open_auto_selection(upstream, tui, thread_id, AUTO_MODEL)
            await answer_auto_prompt(upstream, tui, prompt, [])
            updated = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert updated["params"]["threadSettings"]["effort"] == "high"
            assert upstream.outgoing.empty()

    asyncio.run(run())


def test_reselect_auto_lone_model_save_keeps_real_effort(running_interposer):
    from ucode.smart_routing.codex_auto import AUTO_MODEL, PLACEHOLDER_EFFORT

    async def run():
        async with running_interposer(auto_picker=True) as (_, upstream, tui, _):
            thread_id, settings = await register_auto_picker(upstream, tui, real_effort="high")
            tui.incoming.put_nowait(
                {
                    "id": "native-effort",
                    "method": "thread/settings/update",
                    "params": {
                        "threadId": thread_id,
                        "model": None,
                        "effort": PLACEHOLDER_EFFORT,
                        "collaborationMode": {
                            "mode": "default",
                            "settings": {
                                "model": AUTO_MODEL,
                                "reasoning_effort": PLACEHOLDER_EFFORT,
                            },
                        },
                    },
                }
            )
            forwarded = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert forwarded["params"].get("effort") == "high"
            upstream.incoming.put_nowait({"id": "native-effort", "result": {}})
            assert (await asyncio.wait_for(tui.outgoing.get(), 2))["id"] == "native-effort"
            await notify_thread_settings(upstream, tui, thread_id, settings)
            # A save without an effort edit must not touch the saved default.
            tui.incoming.put_nowait(
                {
                    "id": "native-save",
                    "method": "config/batchWrite",
                    "params": {"edits": [{"keyPath": "model", "value": AUTO_MODEL}]},
                }
            )
            saved = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert saved["params"]["edits"] == [{"keyPath": "model", "value": "gpt-one"}]
            upstream.incoming.put_nowait({"id": saved["id"], "result": {}})
            assert (await asyncio.wait_for(tui.outgoing.get(), 2))["id"] == "native-save"
            prompt = await asyncio.wait_for(tui.outgoing.get(), 2)
            await answer_auto_prompt(upstream, tui, prompt, [])
            updated = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert updated["params"]["threadSettings"]["effort"] == "high"
            assert upstream.outgoing.empty()

    asyncio.run(run())


def test_auto_selection_ignores_synthetic_effort(running_interposer):
    from ucode.smart_routing.codex_auto import AUTO_MODEL

    async def run():
        async with running_interposer(auto_picker=True) as (_, upstream, tui, _):
            thread_id, settings = await register_auto_picker(upstream, tui, real_effort="high")
            prompt = await open_auto_selection(upstream, tui, thread_id, AUTO_MODEL, "medium")
            assert prompt["params"]["questions"][0]["id"] == "auto_main_model"
            await answer_auto_prompt(upstream, tui, prompt, ["gpt-two"])
            prompt = await asyncio.wait_for(tui.outgoing.get(), 2)
            question = prompt["params"]["questions"][0]
            assert question["id"] == "auto_effort"
            assert question["options"][0]["label"] == "high"
            await answer_auto_prompt(upstream, tui, prompt, [])
            updated = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert updated["params"]["threadSettings"]["effort"] == "high"
            assert upstream.outgoing.empty()

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["save", "reject", "cancel", "unsupported"])
def test_auto_effort_selection_applies_and_saves_or_rolls_back(running_interposer, ending):
    reject = ending == "reject"
    from ucode.smart_routing.codex_auto import AUTO_MODEL

    validate = Mock(return_value={"routing_disabled": True}) if ending == "unsupported" else None

    async def run():
        async with running_interposer(auto_picker=True, validate_model_list=validate) as (
            _,
            upstream,
            tui,
            controls,
        ):
            thread_id, _ = await register_auto_picker(upstream, tui)
            prompt = await open_auto_selection(upstream, tui, thread_id, AUTO_MODEL)
            await answer_auto_prompt(upstream, tui, prompt, ["gpt-two"])
            prompt = await asyncio.wait_for(tui.outgoing.get(), 2)
            question = prompt["params"]["questions"][0]
            assert question["id"] == "auto_effort"
            assert [option["label"] for option in question["options"]] == ["medium", "low", "high"]
            await answer_auto_prompt(upstream, tui, prompt, [] if ending == "cancel" else ["high"])
            if ending == "cancel":
                updated = await asyncio.wait_for(tui.outgoing.get(), 2)
                assert updated["params"]["threadSettings"]["effort"] == "medium"
                assert json.loads(controls.read_text()) == {}
                assert upstream.outgoing.empty()
                return
            if ending == "unsupported":
                assert (await asyncio.wait_for(tui.outgoing.get(), 2))["method"] == "warning"
                updated = await asyncio.wait_for(tui.outgoing.get(), 2)
                assert updated["params"]["threadSettings"]["model"] == "gpt-one"
                assert json.loads(controls.read_text()) == dict.fromkeys(
                    SMART_ROUTING_ENV_KEYS, "0"
                )
                assert upstream.outgoing.empty()
                validate.assert_called_once_with()
                return
            update = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert update["params"] == {"threadId": thread_id, "model": "gpt-two", "effort": "high"}
            upstream.incoming.put_nowait(
                {"id": update["id"], **({"error": {"code": -32602}} if reject else {"result": {}})}
            )
            request = await asyncio.wait_for(upstream.outgoing.get(), 2)
            if reject:
                assert request["params"] == {
                    "threadId": thread_id,
                    "model": "gpt-one",
                    "effort": "medium",
                }
            else:
                assert request["method"] == "config/batchWrite"
                assert {edit["keyPath"]: edit["value"] for edit in request["params"]["edits"]} == {
                    "model": "gpt-two",
                    "model_reasoning_effort": "high",
                }
            upstream.incoming.put_nowait({"id": request["id"], "result": {}})
            if reject:
                assert (await asyncio.wait_for(tui.outgoing.get(), 2))["method"] == "warning"
            updated = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert updated["params"]["threadSettings"]["model"] == AUTO_MODEL
            assert updated["params"]["threadSettings"]["effort"] == ("medium" if reject else "high")
            assert json.loads(controls.read_text()) == {}

    asyncio.run(run())


@pytest.mark.parametrize(
    "outcome,entry",
    [("submitted", "inline"), ("unconfirmed", "text"), ("error", "inline")],
)
def test_auto_manual_selection_feedback_preserves_effort_and_monitors_delivery(
    running_interposer, monkeypatch, outcome, entry
):
    from ucode.smart_routing import feedback

    monkeypatch.setenv("ISAAC_SMART_ROUTER_FEEDBACK", "1")
    monkeypatch.delenv("ISAAC_LAUNCH_MODE", raising=False)
    # Keep transcript inspection and network upload outside this in-memory wire test.
    monkeypatch.setattr(feedback, "prepare_codex_feedback", Mock(return_value=None))
    process = object()
    submit = Mock(return_value=process)
    monkeypatch.setattr(feedback, "submit_codex_feedback", submit)

    async def run():
        checked, release = asyncio.Event(), asyncio.Event()

        async def wait_for_feedback(upload):
            assert upload is process
            checked.set()
            await release.wait()
            if outcome == "error":
                raise OSError("status unavailable")
            return outcome == "submitted"

        delivery = AsyncMock(side_effect=wait_for_feedback)
        monkeypatch.setattr(feedback, "wait_for_feedback", delivery)
        async with running_interposer(auto_picker=True) as (_, upstream, tui, controls):
            thread_id, _ = await register_auto_picker(upstream, tui)
            prompt = await open_auto_selection(upstream, tui, thread_id, "gpt-two", "high")
            assert prompt["params"]["questions"][0]["id"] == "smart_router_feedback"
            if entry == "text":
                await answer_auto_prompt(upstream, tui, prompt, ["Provide a reason"])
                prompt = await asyncio.wait_for(tui.outgoing.get(), 2)
                assert prompt["params"]["questions"][0]["options"] is None
            await answer_auto_prompt(
                upstream,
                tui,
                prompt,
                (["Provide a reason"] if entry == "inline" else [])
                + ["user_note: I want a fixed manual model."],
            )
            update = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert update["params"] == {"threadId": thread_id, "model": "gpt-two", "effort": "high"}
            upstream.incoming.put_nowait({"id": update["id"], "result": {}})
            saved = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert {edit["keyPath"]: edit["value"] for edit in saved["params"]["edits"]} == {
                "model": "gpt-two",
                "model_reasoning_effort": "high",
            }
            upstream.incoming.put_nowait({"id": saved["id"], "result": {}})
            updated = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert updated["method"] == "thread/settings/updated"
            assert updated["params"]["threadSettings"]["model"] == "gpt-two"
            assert updated["params"]["threadSettings"]["effort"] == "high"
            assert json.loads(controls.read_text()) == dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")
            await asyncio.wait_for(checked.wait(), 2)
            assert tui.outgoing.empty(), "the model switch must finish before the upload"
            release.set()
            notice = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert notice["method"] == "warning"
            assert notice["params"]["threadId"] == thread_id
            assert ("unconfirmed" if outcome == "error" else outcome) in notice["params"]["message"]
            assert submit.call_args.args[0] in notice["params"]["message"]
            delivery.assert_awaited_once_with(process)
            assert upstream.outgoing.empty(), "delivery must not start a model or shell request"

    asyncio.run(run())


LATE_UNSUPPORTED = {"routing_disabled": True, "validation_ms": 120}
LATE_FAILED = {"routing_disabled": True, "validation_failed": True, "validation_ms": 90}
PASSED = {"routing_disabled": False}
ZEROS = dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")


def finish_startup_check(startup, controls, verdict):
    """Mirror the startup thread: turn routing off before publishing a disabled verdict."""
    if verdict["routing_disabled"]:
        controls.write_text(json.dumps(ZEROS))
    startup.set_result(verdict)


async def pick_auto(upstream, tui, thread_id, main="gpt-one"):
    prompt = await open_auto_selection(upstream, tui, thread_id, AUTO_MODEL, main=main)
    await answer_auto_prompt(upstream, tui, prompt, ["gpt-two"])
    prompt = await asyncio.wait_for(tui.outgoing.get(), 2)
    await answer_auto_prompt(upstream, tui, prompt, ["high"])
    update = await asyncio.wait_for(upstream.outgoing.get(), 2)
    upstream.incoming.put_nowait({"id": update["id"], "result": {}})
    saved = await asyncio.wait_for(upstream.outgoing.get(), 2)
    upstream.incoming.put_nowait({"id": saved["id"], "result": {}})
    return await asyncio.wait_for(tui.outgoing.get(), 2)


def catalog_rows(base_effort="medium"):
    return [
        {
            "id": model,
            "model": model,
            "displayName": model,
            "defaultReasoningEffort": base_effort,
            "supportedReasoningEfforts": [
                {"reasoningEffort": effort, "description": effort}
                for effort in ("low", "medium", "high")
            ],
        }
        for model in ("gpt-one", "gpt-two")
    ]


async def list_models(upstream, tui, request_id):
    tui.incoming.put_nowait({"id": request_id, "method": "model/list", "params": {}})
    assert (await asyncio.wait_for(upstream.outgoing.get(), 2))["method"] == "model/list"
    upstream.incoming.put_nowait({"id": request_id, "result": {"data": catalog_rows()}})
    catalog = await asyncio.wait_for(tui.outgoing.get(), 2)
    return [row["model"] for row in catalog["result"]["data"]]


async def ack_picker_requests(upstream, count):
    for _ in range(count):
        request = await asyncio.wait_for(upstream.outgoing.get(), 2)
        assert str(request["id"]).startswith("ug-auto-")
        upstream.incoming.put_nowait({"id": request["id"], "result": {}})


async def start_thread(upstream, tui, result_extra):
    tui.incoming.put_nowait({"id": "auto-start", "method": "thread/start", "params": {}})
    assert (await asyncio.wait_for(upstream.outgoing.get(), 2))["params"]["dynamicTools"]
    thread_id = "1cbd36a0-177f-4df1-a5c2-5495a86a04a7"
    upstream.incoming.put_nowait(
        {
            "id": "auto-start",
            "result": {
                "thread": {"id": thread_id},
                "model": "gpt-one",
                "reasoningEffort": "medium",
                **result_extra,
            },
        }
    )
    assert (await asyncio.wait_for(tui.outgoing.get(), 2))["result"]["model"] == AUTO_MODEL
    return thread_id


def blocked_recheck(verdict):
    """A validate call that holds the recheck in flight until the test releases it."""
    release, called, finished = threading.Event(), threading.Event(), threading.Event()

    def validate():
        called.set()
        release.wait(2)
        finished.set()
        return verdict

    return Mock(side_effect=validate), release, called, finished


# Captured from the live TUI: a same-model re-pick sends the model as null, with the current model in the collaboration settings.
SAME_MODEL_PICK = {
    "method": "thread/settings/update",
    "params": {
        "threadId": "THREAD",
        "model": None,
        "effort": "low",
        "collaborationMode": {
            "mode": "default",
            "settings": {
                "model": "gpt-one",
                "reasoning_effort": "low",
                "developer_instructions": None,
            },
        },
    },
}
SAME_MODEL_BATCH = {
    "method": "config/batchWrite",
    "params": {
        "edits": [
            {"keyPath": "model", "value": "gpt-one", "mergeStrategy": "replace"},
            {"keyPath": "model_reasoning_effort", "value": "low", "mergeStrategy": "replace"},
        ]
    },
}
# Captured from the live TUI: a change of effort alone, with the model still null.
EFFORT_ONLY_UPDATE = {
    "method": "thread/settings/update",
    "params": {
        "threadId": "THREAD",
        "model": None,
        "effort": "medium",
        "collaborationMode": {
            "mode": "default",
            "settings": {
                "model": "gpt-one",
                "reasoning_effort": "medium",
                "developer_instructions": "# Collaboration Mode: Default",
            },
        },
    },
}
# A collaboration-mode change (plan) with no effort and no model.
MODE_ONLY_UPDATE = {
    "method": "thread/settings/update",
    "params": {
        "threadId": "THREAD",
        "model": None,
        "collaborationMode": {
            "mode": "plan",
            "settings": {"model": "gpt-one", "reasoning_effort": None},
        },
    },
}
STALE_AUTO_PICKS = {
    "settings_update": {
        "method": "thread/settings/update",
        "params": {"model": AUTO_MODEL, "effort": None},
    },
    "batch_write": {
        "method": "config/batchWrite",
        "params": {
            "edits": [{"keyPath": "model", "value": AUTO_MODEL, "mergeStrategy": "replace"}]
        },
    },
}
# The thread/start response shape from the generated protocol schema: no collaborationMode, and sandbox instead of sandboxPolicy.
THREAD_START_RESULT = {
    "approvalPolicy": "never",
    "approvalsReviewer": "user",
    "cwd": "/workspace",
    "modelProvider": "databricks",
    "sandbox": {"type": "workspaceWrite"},
}


@pytest.mark.parametrize("pick", list(STALE_AUTO_PICKS))
def test_stale_auto_pick_after_unsupported_verdict_is_rejected_not_forwarded(
    running_interposer, pick
):
    startup = Future()
    validate = Mock(return_value=LATE_UNSUPPORTED)

    async def run():
        async with running_interposer(
            auto_picker=True, validate_model_list=validate, startup_verdict=startup
        ) as (_, upstream, tui, controls):
            thread_id, _ = await register_auto_picker(upstream, tui)
            finish_startup_check(startup, controls, LATE_UNSUPPORTED)
            await asyncio.wait_for(tui.outgoing.get(), 2)
            stale = json.loads(json.dumps(STALE_AUTO_PICKS[pick]))
            stale["params"]["threadId"] = thread_id
            tui.incoming.put_nowait({"id": "pick", **stale})
            reply = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert reply["id"] == "pick"
            assert reply["error"]["code"] == -32600
            assert reply["error"]["message"].startswith("Auto is unavailable")
            assert upstream.outgoing.empty()
            assert json.loads(controls.read_text()) == ZEROS
            validate.assert_not_called()

    asyncio.run(run())


def test_late_startup_refusal_turns_routing_off_and_resyncs_tui(running_interposer):
    startup = Future()

    async def run():
        async with running_interposer(auto_picker=True, startup_verdict=startup) as (
            _,
            upstream,
            tui,
            controls,
        ):
            await register_auto_picker(upstream, tui)
            finish_startup_check(startup, controls, LATE_UNSUPPORTED)
            updated = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert updated["method"] == "thread/settings/updated"
            assert updated["params"]["threadSettings"]["model"] == "gpt-one"
            assert json.loads(controls.read_text()) == ZEROS

    asyncio.run(run())


def test_auto_pick_with_saved_supported_verdict_skips_validation(running_interposer):
    startup = Future()
    startup.set_result(PASSED)
    validate = Mock(return_value=PASSED)

    async def run():
        async with running_interposer(
            auto_picker=True, validate_model_list=validate, startup_verdict=startup
        ) as (_, upstream, tui, controls):
            thread_id, _ = await register_auto_picker(upstream, tui)
            updated = await pick_auto(upstream, tui, thread_id)
            assert updated["params"]["threadSettings"]["model"] == AUTO_MODEL
            assert json.loads(controls.read_text()) == {}
            validate.assert_not_called()

    asyncio.run(run())


def test_auto_pick_during_pending_check_routes_without_second_check(running_interposer):
    startup = Future()
    validate = Mock(return_value=PASSED)

    async def run():
        async with running_interposer(
            auto_picker=True, validate_model_list=validate, startup_verdict=startup
        ) as (_, upstream, tui, controls):
            thread_id, _ = await register_auto_picker(upstream, tui)
            updated = await pick_auto(upstream, tui, thread_id)
            assert updated["params"]["threadSettings"]["model"] == AUTO_MODEL
            assert json.loads(controls.read_text()) == {}
            validate.assert_not_called()
            finish_startup_check(startup, controls, LATE_UNSUPPORTED)
            resynced = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert resynced["params"]["threadSettings"]["model"] == "gpt-two"
            assert json.loads(controls.read_text()) == ZEROS
            validate.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("verdict", "listed"),
    [(LATE_FAILED, True), (LATE_UNSUPPORTED, False)],
    ids=["failed", "unsupported"],
)
def test_auto_row_is_listed_unless_the_verdict_is_unsupported(running_interposer, verdict, listed):
    startup = Future()

    async def run():
        async with running_interposer(auto_picker=True, startup_verdict=startup) as (
            _,
            upstream,
            tui,
            controls,
        ):
            await register_auto_picker(upstream, tui)
            finish_startup_check(startup, controls, verdict)
            await asyncio.wait_for(tui.outgoing.get(), 2)
            models = await list_models(upstream, tui, "relist")
            assert (AUTO_MODEL in models) is listed
            assert models[-2:] == ["gpt-one", "gpt-two"]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("recheck", "verdict"), [("passed", PASSED), ("unsupported", LATE_UNSUPPORTED)]
)
def test_auto_pick_after_failed_check_routes_now_and_rechecks_in_background(
    running_interposer, recheck, verdict
):
    startup = Future()
    validate_mock, release, called, finished = blocked_recheck(verdict)

    async def run():
        async with running_interposer(
            auto_picker=True, validate_model_list=validate_mock, startup_verdict=startup
        ) as (_, upstream, tui, controls):
            thread_id, _ = await register_auto_picker(upstream, tui)
            finish_startup_check(startup, controls, LATE_FAILED)
            await asyncio.wait_for(tui.outgoing.get(), 2)
            updated = await pick_auto(upstream, tui, thread_id)
            assert updated["params"]["threadSettings"]["model"] == AUTO_MODEL
            assert json.loads(controls.read_text()) == {}
            assert await asyncio.to_thread(called.wait, 2)
            assert not finished.is_set()
            release.set()
            assert await asyncio.to_thread(finished.wait, 2)
            validate_mock.assert_called_once_with()
            if verdict["routing_disabled"]:
                rechecked = await asyncio.wait_for(tui.outgoing.get(), 2)
                assert rechecked["params"]["threadSettings"]["model"] == "gpt-two"
                assert json.loads(controls.read_text()) == ZEROS

    asyncio.run(run())


def test_recheck_routing_off_survives_a_tui_disconnect(running_interposer):
    startup = Future()
    validate_mock, release, called, finished = blocked_recheck(LATE_UNSUPPORTED)

    async def run():
        async with running_interposer(
            auto_picker=True, validate_model_list=validate_mock, startup_verdict=startup
        ) as (task, upstream, tui, controls):
            thread_id, _ = await register_auto_picker(upstream, tui)
            finish_startup_check(startup, controls, LATE_FAILED)
            await asyncio.wait_for(tui.outgoing.get(), 2)
            await pick_auto(upstream, tui, thread_id)
            assert await asyncio.to_thread(called.wait, 2)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            release.set()
            assert await asyncio.to_thread(finished.wait, 2)
            for _ in range(40):
                if json.loads(controls.read_text()) == ZEROS:
                    break
                await asyncio.sleep(0.05)
            assert json.loads(controls.read_text()) == ZEROS

    asyncio.run(run())


def test_second_auto_pick_during_a_recheck_does_not_start_another_check(running_interposer):
    startup = Future()
    validate_mock, release, called, finished = blocked_recheck(PASSED)

    async def run():
        async with running_interposer(
            auto_picker=True, validate_model_list=validate_mock, startup_verdict=startup
        ) as (_, upstream, tui, controls):
            thread_id, _ = await register_auto_picker(upstream, tui)
            finish_startup_check(startup, controls, LATE_FAILED)
            await asyncio.wait_for(tui.outgoing.get(), 2)
            await pick_auto(upstream, tui, thread_id)
            assert await asyncio.to_thread(called.wait, 2)
            await pick_auto(upstream, tui, thread_id, main="gpt-two")
            assert json.loads(controls.read_text()) == {}
            validate_mock.assert_called_once_with()
            release.set()
            assert await asyncio.to_thread(finished.wait, 2)

    asyncio.run(run())


def test_same_model_repick_clears_the_error_and_resyncs(running_interposer):
    startup = Future()

    async def run():
        async with running_interposer(auto_picker=True, startup_verdict=startup) as (
            _,
            upstream,
            tui,
            controls,
        ):
            thread_id, _ = await register_auto_picker(upstream, tui)
            finish_startup_check(startup, controls, LATE_UNSUPPORTED)
            session_env.validation_result_path(controls).write_text(json.dumps(LATE_UNSUPPORTED))
            await asyncio.wait_for(tui.outgoing.get(), 2)
            update = {
                "id": "same",
                **json.loads(json.dumps(SAME_MODEL_PICK).replace("THREAD", thread_id)),
            }
            tui.incoming.put_nowait(update)
            assert (await asyncio.wait_for(upstream.outgoing.get(), 2))["id"] == "same"
            upstream.incoming.put_nowait({"id": "same", "result": {}})
            await asyncio.wait_for(tui.outgoing.get(), 2)
            tui.incoming.put_nowait({"id": "batch", **SAME_MODEL_BATCH})
            assert (await asyncio.wait_for(upstream.outgoing.get(), 2))["id"] == "batch"
            upstream.incoming.put_nowait({"id": "batch", "result": {}})
            await ack_picker_requests(upstream, 2)
            message = await asyncio.wait_for(tui.outgoing.get(), 2)
            while message.get("method") != "thread/settings/updated":
                message = await asyncio.wait_for(tui.outgoing.get(), 2)
            assert message["params"]["threadSettings"]["model"] == "gpt-one"
            assert not session_env.validation_result_path(controls).exists()
            assert json.loads(controls.read_text()) == ZEROS

    asyncio.run(run())


@pytest.mark.parametrize(
    ("update", "routing_on"),
    [(EFFORT_ONLY_UPDATE, True), (MODE_ONLY_UPDATE, False)],
    ids=["effort_only_routing_on", "mode_only_routing_off"],
)
def test_update_without_a_model_is_not_a_pick(running_interposer, update, routing_on):
    startup = Future()
    if routing_on:
        startup.set_result(PASSED)

    async def run():
        async with running_interposer(auto_picker=True, startup_verdict=startup) as (
            _,
            upstream,
            tui,
            controls,
        ):
            thread_id, _ = await register_auto_picker(upstream, tui)
            if not routing_on:
                finish_startup_check(startup, controls, LATE_UNSUPPORTED)
                await asyncio.wait_for(tui.outgoing.get(), 2)
                session_env.validation_result_path(controls).write_text(
                    json.dumps(LATE_UNSUPPORTED)
                )
            request = {
                "id": "update",
                **json.loads(json.dumps(update).replace("THREAD", thread_id)),
            }
            tui.incoming.put_nowait(request)
            assert (await asyncio.wait_for(upstream.outgoing.get(), 2)) == request
            upstream.incoming.put_nowait({"id": "update", "result": {}})
            assert await asyncio.wait_for(tui.outgoing.get(), 2) == {"id": "update", "result": {}}
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(upstream.outgoing.get(), 0.3)
            assert session_env.validation_result_path(controls).exists() is not routing_on
            assert json.loads(controls.read_text()) == ({} if routing_on else ZEROS)

    asyncio.run(run())


def test_non_string_collaboration_model_is_forwarded_without_ending_the_session(
    running_interposer,
):
    startup = Future()
    startup.set_result(PASSED)

    async def run():
        async with running_interposer(auto_picker=True, startup_verdict=startup) as (
            _,
            upstream,
            tui,
            controls,
        ):
            thread_id, _ = await register_auto_picker(upstream, tui)
            tui.incoming.put_nowait(
                {
                    "id": "odd",
                    "method": "thread/settings/update",
                    "params": {
                        "threadId": thread_id,
                        "model": None,
                        "effort": "low",
                        "collaborationMode": {"settings": {"model": ["gpt-one"]}},
                    },
                }
            )
            forwarded = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert forwarded["id"] == "odd"
            assert json.loads(controls.read_text()) == {}

    asyncio.run(run())


@pytest.mark.parametrize(
    ("result", "expected_mode"),
    [
        (THREAD_START_RESULT, "default"),
        (
            {
                **THREAD_START_RESULT,
                "collaborationMode": {"mode": "plan", "settings": {"model": "gpt-one"}},
            },
            "plan",
        ),
        ({k: v for k, v in THREAD_START_RESULT.items() if k != "approvalsReviewer"}, None),
    ],
    ids=["thread_start_shape", "server_collaboration_mode", "approvals_reviewer_missing"],
)
def test_late_verdict_before_any_settings_update_resyncs_from_thread_start(
    running_interposer, caplog, result, expected_mode
):
    startup = Future()

    async def run():
        async with running_interposer(auto_picker=True, startup_verdict=startup) as (
            _,
            upstream,
            tui,
            controls,
        ):
            await start_thread(upstream, tui, result)
            finish_startup_check(startup, controls, LATE_UNSUPPORTED)
            if expected_mode is None:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(tui.outgoing.get(), 0.5)
                assert "approvalsReviewer" in caplog.text
                return
            updated = await asyncio.wait_for(tui.outgoing.get(), 2)
            settings = updated["params"]["threadSettings"]
            assert updated["method"] == "thread/settings/updated"
            assert settings["model"] == "gpt-one"
            assert settings["sandboxPolicy"] == THREAD_START_RESULT["sandbox"]
            assert settings["collaborationMode"]["mode"] == expected_mode

    asyncio.run(run())


UNSUPPORTED_WARNING = {"routing_disabled": True, "validation_ms": 120}


def _prompt(metadata, turn_id):
    async def send():
        await asyncio.wait_for(
            metadata.before_tui(
                {"id": turn_id, "method": "turn/start", "params": {"threadId": "root"}}
            ),
            2,
        )
        metadata.observe(
            {"method": "turn/started", "params": {"threadId": "root", "turn": {"id": turn_id}}}
        )

    asyncio.run(send())


def _complete(metadata, turn_id):
    metadata.observe(
        {"method": "turn/completed", "params": {"threadId": "root", "turn": {"id": turn_id}}}
    )


def test_warning_hides_when_the_prompt_sent_while_it_showed_completes(tmp_path):
    metadata, _, _ = controller(tmp_path)
    session_env.validation_result_path(metadata.controls).write_text(
        json.dumps(UNSUPPORTED_WARNING)
    )
    _prompt(metadata, "first")
    _complete(metadata, "first")
    assert session_env.validation_dismissed_path(metadata.controls).exists()


def test_warning_stays_through_a_turn_already_running_when_it_arrives(tmp_path):
    metadata, _, _ = controller(tmp_path)
    dismissed = session_env.validation_dismissed_path(metadata.controls)
    _prompt(metadata, "first")
    session_env.validation_result_path(metadata.controls).write_text(
        json.dumps(UNSUPPORTED_WARNING)
    )
    _complete(metadata, "first")
    assert not dismissed.exists()
    _prompt(metadata, "second")
    _complete(metadata, "second")
    assert dismissed.exists()


def test_initial_and_followup_turns_keep_policy_input_and_per_turn_state(
    running_interposer, monkeypatch
):
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setenv("ROUTER_POLICIES_VERSION", "router-policies-v1")

    async def run():
        async with running_interposer() as (_, upstream, tui, controls):
            for index, instruction in enumerate(
                ("initial argv prompt", "follow-up user instruction")
            ):
                tui.incoming.put_nowait(
                    {
                        "id": index,
                        "method": "turn/start",
                        "params": {
                            "threadId": "main",
                            "input": [{"type": "text", "text": instruction}],
                        },
                    }
                )
                forwarded = await asyncio.wait_for(upstream.outgoing.get(), 2)
                assert (
                    forwarded["params"]["responsesapiClientMetadataPatch"]["smart_router_state"]
                    == "on"
                )
                assert session_env.read_latest_user_instruction(controls) == instruction

    asyncio.run(run())


def test_native_skill_off_remains_available_with_feedback_required(running_interposer, monkeypatch):
    monkeypatch.setenv("ISAAC_SMART_ROUTER_FEEDBACK", "1")
    monkeypatch.setenv("ISAAC_FEEDBACK_SAMPLING_DISABLED", "1")
    monkeypatch.delenv("ISAAC_LAUNCH_MODE", raising=False)

    async def run():
        async with running_interposer() as (_, upstream, tui, controls):
            thread_id = await register_native_router(upstream, tui)
            upstream.incoming.put_nowait(native_tool_request(thread_id))
            response = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert response["result"]["success"] is True
            assert "Smart Router is off" in response["result"]["contentItems"][0]["text"]
            assert json.loads(controls.read_text()) == dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")
            tui.incoming.put_nowait(
                {
                    "id": "after-off",
                    "method": "turn/start",
                    "params": {
                        "threadId": thread_id,
                        "input": [{"type": "text", "text": "follow-up after off"}],
                    },
                }
            )
            forwarded = await asyncio.wait_for(upstream.outgoing.get(), 2)
            assert (
                forwarded["params"]["responsesapiClientMetadataPatch"]["smart_router_state"]
                == "off"
            )

    asyncio.run(run())
