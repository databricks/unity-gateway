"""Operational adapter records have a fixed, bounded metadata-only contract."""

import asyncio
import copy
import io
import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.test_codex_desktop_controls import ROOT, call, result, start, turn
from tests.test_codex_desktop_controls import controller as controller
from tests.test_codex_desktop_controls_recovery import Bridge
from ucode.agents.desktop import codex_app_server as desktop
from ucode.agents.desktop import codex_diagnostics as diagnostics

SECRET = "private-diagnostic-sentinel-xyz"
PRIVATE_PATH = "/Users/private-account/secret-workspace/private-file.txt"
PREFIX_LINE = 'UG_CODEX_DESKTOP_ADAPTER {"event":"entry","sequence":1}\n'
SAFE_FIELDS = {
    "event",
    "sequence",
    "argument_count",
    "app_server_index",
    "command_index",
    "known_config_flag",
    "known_enable_flag",
    "known_disable_flag",
    "known_stdio_flag",
    "known_listen_flag",
    "known_startup_config_flag",
    "known_help_flag",
    "known_version_flag",
    "experimental_api",
    "success",
    "mode",
    "method",
    "tool_count_before",
    "tool_count_after",
    "ownership",
    "registration",
    "action",
    "error_kind",
    "error_reason",
    "setting",
    "stage",
    "hook_reason",
    "binding_reason",
    "binding_target",
    "pending_count",
    "tracking_complete",
}


def records(stream):
    lines = stream.getvalue().splitlines()
    rows = []
    for line in lines:
        assert line.startswith("UG_CODEX_DESKTOP_ADAPTER ")
        assert len((line + "\n").encode()) <= 2048
        row = json.loads(line.removeprefix("UG_CODEX_DESKTOP_ADAPTER "))
        assert set(row) <= SAFE_FIELDS
        assert {"event", "sequence"} <= set(row)
        assert all(type(value) in (str, int, bool) for value in row.values())
        rows.append(row)
    return rows


def default_log_path():
    return diagnostics.config_io.APP_DIR / "codex-desktop" / f"adapter-{os.getpid()}.log"


def test_default_sink_never_writes_transport_streams(capsys):
    recorder = diagnostics.AdapterDiagnostics()
    recorder.emit("entry", **diagnostics.argument_shape(["app-server", "--stdio"]))
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    rows = records(io.StringIO(default_log_path().read_text()))
    assert rows[0]["event"] == "entry"


def test_argument_shape_records_presence_without_values_paths_or_unknown_flags():
    stream = io.StringIO()
    recorder = diagnostics.AdapterDiagnostics(stream)
    argv = [
        "-c",
        f"api_key={SECRET}",
        f"--private-flag={SECRET}",
        PRIVATE_PATH,
        "app-server",
        "--listen",
        "stdio://",
        "--startup-client-info",
        json.dumps({"token": SECRET}),
    ]
    recorder.emit("entry", **diagnostics.argument_shape(argv))
    row = records(stream)[0]
    assert row["known_config_flag"] is True
    assert row["known_listen_flag"] is True
    assert row["app_server_index"] == 4
    assert row["argument_count"] == len(argv)
    assert SECRET not in stream.getvalue()
    assert PRIVATE_PATH not in stream.getvalue()
    assert "--private-flag" not in stream.getvalue()


@pytest.mark.parametrize(
    "fields",
    [
        {"argv": [SECRET]},
        {"method": SECRET},
        {"action": SECRET},
        {"ownership": {"token": SECRET}},
        {"success": 1},
        {"argument_count": True},
        {"argument_count": 257},
        {"command_index": -2},
        {"error_kind": SECRET},
        {"error_reason": SECRET},
        {"error_reason": {"message": SECRET}},
        {"setting": SECRET},
        {"setting": ["model_provider"]},
        {"stage": SECRET},
        {"hook_reason": SECRET},
        {"stage": {"private": SECRET}},
        {"hook_reason": ["accepted"]},
        {"binding_reason": SECRET},
        {"binding_target": PRIVATE_PATH},
        {"binding_reason": {"private": SECRET}},
        {"binding_target": ["proof"]},
        {"pending_count": True},
        {"pending_count": -1},
        {"pending_count": 17},
        {"tracking_complete": 1},
        {"sequence": 1},
        {"cwd": PRIVATE_PATH},
        {"method": None},
    ],
)
def test_arbitrary_or_mistyped_fields_are_not_emitted(fields):
    stream = io.StringIO()
    recorder = diagnostics.AdapterDiagnostics(stream)
    recorder.emit("client_method", **fields)
    assert stream.getvalue() == ""


def test_process_budget_is_flat_ordered_and_thread_safe():
    stream = io.StringIO()
    recorder = diagnostics.AdapterDiagnostics(stream)
    with ThreadPoolExecutor(max_workers=8) as workers:
        list(
            workers.map(
                lambda _: recorder.emit(
                    "tool_call", action="status", ownership="adapter", success=True
                ),
                range(256),
            )
        )
    rows = records(stream)
    assert len(rows) == 64
    assert [row["sequence"] for row in rows] == list(range(1, 65))
    assert rows[-1] == {"event": "limit", "sequence": 64}


def test_controller_records_registration_and_action_without_request_material(controller, tmp_path):
    async def run():
        stream = io.StringIO()
        controller.diagnostics = diagnostics.AdapterDiagnostics(stream)
        await controller.before_client(
            {
                "id": "init-private",
                "method": "initialize",
                "params": {"clientInfo": {"name": SECRET}, "capabilities": {}},
            }
        )
        await start(
            controller,
            tmp_path,
            params={
                "model": SECRET,
                "dynamicTools": [
                    {"name": SECRET, "inputSchema": {"type": "object", "description": SECRET}}
                ],
            },
        )
        await turn(controller, f"private prompt {SECRET}")
        await controller.before_client(
            {
                "method": SECRET,
                "params": {
                    "headers": {"Authorization": SECRET},
                    "metadata": {"path": PRIVATE_PATH},
                },
            }
        )
        assert result(await call(controller, "status"))["enabled"] is True
        rows = records(stream)
        assert any(
            row["event"] == "client_method"
            and row.get("method") == "initialize"
            and row["experimental_api"] is True
            for row in rows
        )
        assert any(
            row["event"] == "tool_injection"
            and row["tool_count_before"] == 1
            and row["tool_count_after"] == 2
            for row in rows
        )
        assert any(
            row.get("registration") == "ready" and row["ownership"] == "adapter" for row in rows
        )
        assert any(row.get("method") == "other" for row in rows)
        assert any(row.get("action") == "status" and row.get("success") is True for row in rows)
        for forbidden in (
            SECRET,
            PRIVATE_PATH,
            str(tmp_path),
            ROOT,
            "init-private",
            "private prompt",
            "Authorization",
        ):
            assert forbidden not in stream.getvalue()

    asyncio.run(run())


@pytest.mark.parametrize(
    "method",
    [
        "config/read",
        "config/value/write",
        "config/batchWrite",
        "externalAgentConfig/import",
        "plugin/list",
        "plugin/install",
        "plugin/uninstall",
    ],
)
def test_native_config_methods_preserve_requests_and_hide_parameters(controller, method):
    from tests.integration.utils.macos_app import codex_adapter_diagnostics

    async def run():
        stream = io.StringIO()
        controller.diagnostics = diagnostics.AdapterDiagnostics(stream)
        request = {
            "id": SECRET,
            "method": method,
            "params": {"keyPath": PRIVATE_PATH, "value": {"token": SECRET}},
        }
        before = copy.deepcopy(request)
        await controller.before_client(request)
        await controller.before_client(request)
        assert request == before
        rows = codex_adapter_diagnostics(stream.getvalue())
        assert rows["invalid_count"] == 0
        expected = [{"event": "client_method", "sequence": 1, "method": method}]
        if method in SETTINGS_METHODS:
            expected.extend(
                {
                    "event": "settings_activity",
                    "sequence": sequence,
                    "stage": "entry",
                    "method": method,
                    "pending_count": 1,
                    "tracking_complete": sequence == 2,
                }
                for sequence in (2, 3)
            )
        assert rows["records"] == expected
        assert PRIVATE_PATH not in stream.getvalue()
        assert SECRET not in stream.getvalue()

    asyncio.run(run())


SETTINGS_METHODS = (
    "config/value/write",
    "config/batchWrite",
    "externalAgentConfig/import",
    "plugin/install",
    "plugin/uninstall",
)


def settings_records(stream):
    return [row for row in records(stream) if row["event"] == "settings_activity"]


def test_settings_activity_real_pipes_observe_overlapping_native_writes(controller, capsys):
    stream = io.StringIO()
    controller.diagnostics = diagnostics.AdapterDiagnostics(stream)
    bridge = Bridge(controller)
    try:
        initialize = {
            "id": f"{SECRET}-initialize",
            "method": "initialize",
            "params": {"capabilities": {"experimentalApi": True}},
        }
        bridge.send(bridge.gui_write, initialize)
        assert bridge.native.get(timeout=5) == initialize
        requests = [
            {
                "id": f"{SECRET}-{index}",
                "method": method,
                "params": {PRIVATE_PATH: {"token": SECRET, "prompt": SECRET}},
            }
            for index, method in enumerate(SETTINGS_METHODS)
        ]
        for request in requests:
            bridge.send(bridge.gui_write, request)
            assert bridge.native.get(timeout=5) == request
        assert [row["pending_count"] for row in settings_records(stream)] == list(range(6))
        for index, request in enumerate(reversed(requests)):
            response = {"id": request["id"]}
            if index == 1:
                response["error"] = {"code": -1, "message": SECRET, "data": PRIVATE_PATH}
            else:
                response["result"] = {"private": SECRET, "path": PRIVATE_PATH}
            bridge.send(bridge.native_write, response)
            assert bridge.gui.get(timeout=5) == response
        rows = settings_records(stream)
        assert [row["pending_count"] for row in rows] == [*range(6), *range(4, -1, -1)]
        assert [row["method"] for row in rows] == [
            "initialize",
            *SETTINGS_METHODS,
            *reversed(SETTINGS_METHODS),
        ]
        assert [row["stage"] for row in rows] == [*(["entry"] * 6), *(["return"] * 5)]
        assert [row["success"] for row in rows if row["stage"] == "return"] == [
            True,
            False,
            True,
            True,
            True,
        ]
        assert all(row["tracking_complete"] is True for row in rows)
        count = len(rows)
        for message, sender, receiver in (
            (initialize, bridge.gui_write, bridge.native),
            ({"id": f"{SECRET}-unknown", "result": SECRET}, bridge.native_write, bridge.gui),
            ({"id": requests[0]["id"], "result": None}, bridge.native_write, bridge.gui),
        ):
            bridge.send(sender, message)
            assert receiver.get(timeout=5) == message
        assert len(settings_records(stream)) == count
    finally:
        bridge.close()
    assert bridge.completed.get(timeout=5) is None
    assert SECRET not in stream.getvalue()
    assert PRIVATE_PATH not in stream.getvalue()
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize("request_id", [None, True, 1.5, [SECRET], {SECRET: PRIVATE_PATH}])
def test_untrackable_settings_write_stays_incomplete(controller, request_id):
    stream = io.StringIO()
    controller.diagnostics = diagnostics.AdapterDiagnostics(stream)
    bridge = Bridge(controller)
    try:
        request = {"id": request_id, "method": "plugin/install", "params": {SECRET: PRIVATE_PATH}}
        bridge.send(bridge.gui_write, request)
        assert bridge.native.get(timeout=5) == request
        initialize = {
            "id": "init",
            "method": "initialize",
            "params": {"capabilities": {"experimentalApi": True}},
        }
        bridge.send(bridge.gui_write, initialize)
        assert bridge.native.get(timeout=5) == initialize
        rows = settings_records(stream)
        assert len(rows) == 2
        assert all(row["pending_count"] == 0 and not row["tracking_complete"] for row in rows)
        assert SECRET not in stream.getvalue()
        assert PRIVATE_PATH not in stream.getvalue()

    finally:
        bridge.close()
    assert bridge.completed.get(timeout=5) is None


@pytest.mark.parametrize("collision_method", ["plugin/install", "config/read", SECRET])
def test_settings_request_id_collision_never_reports_complete_idle(controller, collision_method):
    stream = io.StringIO()
    controller.diagnostics = diagnostics.AdapterDiagnostics(stream)
    bridge = Bridge(controller)
    try:
        for method in ("config/batchWrite", collision_method):
            request = {"id": SECRET, "method": method, "params": {}}
            bridge.send(bridge.gui_write, request)
            assert bridge.native.get(timeout=5) == request
        response = {"id": SECRET, "result": {"private": PRIVATE_PATH}}
        bridge.send(bridge.native_write, response)
        assert bridge.gui.get(timeout=5) == response
        rows = settings_records(stream)
        assert [row["pending_count"] for row in rows] == [1, 1, 0]
        assert [row["tracking_complete"] for row in rows] == [True, False, False]
        assert rows[1]["method"] == ("other" if collision_method == SECRET else collision_method)
        assert SECRET not in stream.getvalue()
        assert PRIVATE_PATH not in stream.getvalue()

    finally:
        bridge.close()
    assert bridge.completed.get(timeout=5) is None


def test_settings_activity_limit_preserves_sticky_incompleteness(controller):
    stream = io.StringIO()
    controller.diagnostics = diagnostics.AdapterDiagnostics(stream)
    bridge = Bridge(controller)
    try:
        for request_id in range(17):
            request = {"id": request_id, "method": "plugin/install", "params": {}}
            bridge.send(bridge.gui_write, request)
            assert bridge.native.get(timeout=5) == request
        rows = settings_records(stream)
        assert [row["pending_count"] for row in rows] == [*range(1, 17), 16]
        assert all(row["tracking_complete"] for row in rows[:-1])
        assert rows[-1]["tracking_complete"] is False
        assert len(controller.settings_activity.pending) == 16
        for request_id in range(17):
            response = {"id": request_id, "result": None}
            bridge.send(bridge.native_write, response)
            assert bridge.gui.get(timeout=5) == response
        initialize = {
            "id": "init",
            "method": "initialize",
            "params": {"capabilities": {"experimentalApi": True}},
        }
        bridge.send(bridge.gui_write, initialize)
        assert bridge.native.get(timeout=5) == initialize
        rows = settings_records(stream)
        assert len(rows) == 34
        assert rows[-1]["pending_count"] == 0
        assert all(not row["tracking_complete"] for row in rows[16:])
        assert controller.settings_activity.pending == {}

    finally:
        bridge.close()
    assert bridge.completed.get(timeout=5) is None


@pytest.mark.parametrize(
    "response", [{"result": None}, {"error": None}, {"result": {}, "error": None}]
)
def test_settings_response_requires_matching_terminal_message(controller, response):
    async def run():
        stream = io.StringIO()
        controller.diagnostics = diagnostics.AdapterDiagnostics(stream)
        await controller.before_client({"id": 0, "method": "plugin/install", "params": {}})
        for message in (
            {"id": 1, "result": None},
            {"id": False, "result": None},
            {"id": 0},
            {"id": 0, "method": "plugin/list", "params": {}},
        ):
            await controller.observe(message)
            assert len(settings_records(stream)) == 1
        message = {"id": 0, **response}
        before = copy.deepcopy(message)
        await controller.observe(message)
        assert message == before
        row = settings_records(stream)[-1]
        assert row["pending_count"] == 0
        assert row["tracking_complete"] is True
        assert row["success"] is ("result" in response and "error" not in response)

    asyncio.run(run())


def test_settings_activity_uses_existing_private_sink_and_record_budget(controller, capsys):
    async def run():
        await controller.before_client({"id": "init", "method": "initialize", "params": {}})
        first = settings_records(io.StringIO(default_log_path().read_text()))
        assert first[0]["pending_count"] == 0
        assert first[0]["tracking_complete"] is True
        for index in range(100):
            request_id = f"{SECRET}-{index}"
            await controller.before_client(
                {"id": request_id, "method": "plugin/install", "params": {PRIVATE_PATH: SECRET}}
            )
            await controller.observe({"id": request_id, "result": {PRIVATE_PATH: SECRET}})
        text = default_log_path().read_text()
        rows = records(io.StringIO(text))
        assert len(rows) == 64
        assert rows[-1] == {"event": "limit", "sequence": 64}
        assert all(row["tracking_complete"] for row in rows if row["event"] == "settings_activity")
        assert SECRET not in text
        assert PRIVATE_PATH not in text

    asyncio.run(run())
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_registration_error_reports_only_category(controller, tmp_path, monkeypatch):
    async def run():
        stream = io.StringIO()
        controller.diagnostics = diagnostics.AdapterDiagnostics(stream)
        native_replace = Path.replace

        def replace(path, target):
            if Path(target) == desktop.thread_controls(controller.root, ROOT):
                raise OSError(f"{PRIVATE_PATH}: {SECRET}")
            return native_replace(path, target)

        monkeypatch.setattr(Path, "replace", replace)
        await start(controller, tmp_path)
        rows = records(stream)
        assert any(
            row.get("error_kind") == "io" and row.get("error_reason") == "other" for row in rows
        )
        assert any(row.get("registration") == "unavailable" for row in rows)
        assert SECRET not in stream.getvalue()
        assert PRIVATE_PATH not in stream.getvalue()
        assert ROOT not in stream.getvalue()

    asyncio.run(run())


def test_main_reports_prefixed_utility_passthrough(tmp_path, monkeypatch, capsys):
    native = tmp_path / "native-codex"
    native.touch()
    argv = ["-c", f"api_key={SECRET}", "app-server", "generate-json-schema"]
    monkeypatch.setattr(desktop.sys, "argv", ["ug-codex-desktop", *argv])
    monkeypatch.setenv(desktop.NATIVE_CLI_ENV, str(native))
    monkeypatch.setattr(desktop.tls, "apply", Mock())
    launch = Mock()
    monkeypatch.setattr(desktop.launcher, "exec_or_spawn", launch)
    desktop.main()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    text = default_log_path().read_text()
    stream = io.StringIO(text)
    rows = records(stream)
    assert rows[0]["event"] == "entry"
    assert rows[0]["app_server_index"] == rows[0]["command_index"] == 2
    assert rows[1]["event"] == "dispatch" and rows[1]["mode"] == "passthrough"
    assert SECRET not in text
    assert str(tmp_path) not in text
    launch.assert_called_once_with([str(native), *argv])


def test_main_enters_controls_after_global_options(tmp_path, monkeypatch, capsys):
    native = tmp_path / "native-codex"
    native.touch()
    argv = ["-c", f"api_key={SECRET}", "app-server", "--stdio"]
    monkeypatch.setattr(desktop.sys, "argv", ["ug-codex-desktop", *argv])
    monkeypatch.setenv(desktop.NATIVE_CLI_ENV, str(native))
    monkeypatch.setattr(desktop.tls, "apply", Mock())
    monkeypatch.setattr(
        desktop.codex_routing, "_desktop_state", Mock(side_effect=RuntimeError("not configured"))
    )
    launch = Mock()
    monkeypatch.setattr(desktop.launcher, "exec_or_spawn", launch)

    with pytest.raises(SystemExit, match="Desktop session controls could not start"):
        desktop.main()

    captured = capsys.readouterr()
    assert captured.err == ""
    text = default_log_path().read_text()
    rows = records(io.StringIO(text))
    assert rows[0]["app_server_index"] == rows[0]["command_index"] == 2
    assert rows[1]["event"] == "dispatch" and rows[1]["mode"] == "session"
    assert rows[-1]["event"] == "error" and rows[-1]["error_kind"] == "runtime"
    assert rows[-1]["error_reason"] == "other"
    assert captured.out == ""
    assert SECRET not in text
    assert str(tmp_path) not in text
    launch.assert_not_called()


@pytest.mark.parametrize(
    "method",
    [
        "newConversation",
        "resumeConversation",
        "forkConversation",
        "sendUserMessage",
        "sendUserTurn",
    ],
)
def test_known_legacy_method_enum_is_visible_without_payload(controller, method):
    async def run():
        stream = io.StringIO()
        controller.diagnostics = diagnostics.AdapterDiagnostics(stream)
        await controller.before_client({"method": method, "params": {"prompt": SECRET}})
        await controller.before_client({"method": method, "params": {"prompt": SECRET}})
        rows = records(stream)
        assert [row["method"] for row in rows] == [method]
        assert SECRET not in stream.getvalue()

    asyncio.run(run())


def test_closed_diagnostic_sink_never_breaks_controls(controller, tmp_path):
    async def run():
        stream = io.StringIO()
        stream.close()
        controller.diagnostics = diagnostics.AdapterDiagnostics(stream)
        await start(controller, tmp_path)
        assert result(await call(controller, "status"))["enabled"] is True

    asyncio.run(run())


def test_default_file_replaces_old_snapshot_and_stays_private_and_bounded(capsys):
    path = default_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SECRET)
    if os.name != "nt":
        path.parent.chmod(0o777)
        path.chmod(0o666)
    recorder = diagnostics.AdapterDiagnostics()
    recorder.emit("entry", **diagnostics.argument_shape(["app-server", "--stdio", PRIVATE_PATH]))
    first = path.read_text()
    assert [row["sequence"] for row in records(io.StringIO(first))] == [1]
    recorder.emit("dispatch", mode="session")
    second = path.read_text()
    assert second.startswith(first)
    assert [row["sequence"] for row in records(io.StringIO(second))] == [1, 2]
    for _ in range(100):
        recorder.emit("tool_call", action="status", ownership="adapter", success=True)
    text = path.read_text()
    rows = records(io.StringIO(text))
    assert len(rows) == 64
    assert [row["sequence"] for row in rows] == list(range(1, 65))
    assert rows[-1] == {"event": "limit", "sequence": 64}
    assert len(path.read_bytes()) <= 64 * 2048
    for forbidden in (SECRET, PRIVATE_PATH, str(path)):
        assert forbidden not in text
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_default_retention_keeps_sixteen_newest_numeric_regular_logs(capsys):
    path = default_log_path()
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    old = []
    for pid in (pid for pid in range(1, 22) if pid != os.getpid()):
        if len(old) == 20:
            break
        candidate = directory / f"adapter-{pid}.log"
        candidate.write_text(PREFIX_LINE)
        os.utime(candidate, (len(old) + 1, len(old) + 1))
        old.append(candidate)
    foreign = {"adapter-not-a-pid.log", "other.log", "adapter-12.log.bak"}
    for name in foreign:
        (directory / name).write_text(SECRET)
    numeric_directory = directory / "adapter-999999999.log"
    numeric_directory.mkdir()
    diagnostics.AdapterDiagnostics().emit("entry")
    expected = {
        path.name,
        *(candidate.name for candidate in old[-15:]),
        *foreign,
        numeric_directory.name,
    }
    assert {candidate.name for candidate in directory.iterdir()} == expected
    for name in foreign:
        assert (directory / name).read_text() == SECRET
    assert numeric_directory.is_dir()
    assert len(records(io.StringIO(path.read_text()))) == 1
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_injected_stream_never_creates_a_default_file():
    stream = io.StringIO()
    recorder = diagnostics.AdapterDiagnostics(stream)
    recorder.emit("entry")
    assert records(stream)[0]["event"] == "entry"
    assert not default_log_path().exists()


@pytest.mark.parametrize("failure", ["mkdir", "write", "list", "unlink"])
def test_default_storage_failures_never_change_controls_or_emit_stderr(
    controller, tmp_path, monkeypatch, capsys, failure
):
    directory = default_log_path().parent
    controller.diagnostics = diagnostics.AdapterDiagnostics()
    if failure == "mkdir":
        directory.write_text(SECRET)
    elif failure == "write":
        native_write = diagnostics.config_io.atomic_write_text

        def write(path, text):
            if path.parent == directory:
                raise PermissionError(SECRET)
            return native_write(path, text)

        monkeypatch.setattr(diagnostics.config_io, "atomic_write_text", write)
    elif failure == "list":
        native_iterdir = Path.iterdir

        def iterdir(path):
            if path == directory:
                raise OSError(SECRET)
            return native_iterdir(path)

        monkeypatch.setattr(Path, "iterdir", iterdir)
    else:
        directory.mkdir()
        for pid in range(10000, 10020):
            (directory / f"adapter-{pid}.log").write_text(PREFIX_LINE)
        native_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.parent == directory and path.suffix == ".log":
                raise PermissionError(SECRET)
            return native_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)

    async def run():
        await start(controller, tmp_path)
        controls = desktop.thread_controls(controller.root, ROOT)
        before = controls.read_bytes()
        assert result(await call(controller, "status"))["enabled"] is True
        assert controls.read_bytes() == before

    asyncio.run(run())
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize(
    "thread_id,message",
    [
        (None, "Desktop did not supply a valid thread ID; start a new chat."),
        (SECRET, "Desktop did not supply a valid thread ID; start a new chat."),
        (
            "00000000-0000-4000-8000-00000000000A",
            "Desktop did not supply a canonical thread ID; start a new chat.",
        ),
    ],
)
def test_thread_validator_preserves_refusal_with_fixed_reason(tmp_path, thread_id, message):
    root = tmp_path / "controls"
    with pytest.raises(ValueError) as caught:
        desktop.thread_controls(root, thread_id)
    assert str(caught.value) == message
    assert diagnostics.error_reason(caught.value) == "invalid_thread_id"
    assert not root.exists()


def test_missing_thread_controls_and_malformed_binding_have_distinct_safe_reasons(tmp_path):
    with pytest.raises(ValueError) as caught:
        desktop.controls_for_thread(tmp_path, ROOT)
    assert (
        str(caught.value) == "Desktop session context is unavailable; start a new chat through ug."
    )
    assert diagnostics.error_reason(caught.value) == "missing_context"
    binding = desktop.thread_controls(tmp_path, ROOT).with_name("root.json")
    binding.parent.mkdir()
    binding.write_text(SECRET)
    with pytest.raises(ValueError) as caught:
        desktop.controls_for_thread(tmp_path, ROOT)
    assert diagnostics.error_reason(caught.value) == "other"
    binding.write_text(json.dumps({"root": SECRET}))
    with pytest.raises(ValueError) as caught:
        desktop.controls_for_thread(tmp_path, ROOT)
    assert diagnostics.error_reason(caught.value) == "invalid_thread_id"


@pytest.mark.parametrize("cwd", [None, "", "relative-private-workspace"])
def test_missing_workspace_guard_has_fixed_reason(cwd):
    with pytest.raises(ValueError) as caught:
        desktop._check_cwd(cwd)
    assert (
        str(caught.value) == "Desktop did not identify this chat's workspace; reopen the workspace."
    )
    assert diagnostics.error_reason(caught.value) == "cwd_missing"


def test_project_override_guard_has_fixed_reason(tmp_path):
    project = tmp_path / "workspace"
    config = project / ".codex" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'model_provider = "{SECRET}"\n')
    with pytest.raises(ValueError) as caught:
        desktop._check_cwd(str(project))
    assert diagnostics.error_reason(caught.value) == "project_override"
    assert str(caught.value) == (
        "Desktop session controls cannot verify project Codex provider overrides. "
        "Use a workspace without .codex/config.toml or launch through ug codex."
    )


@pytest.mark.parametrize("changed", ["workspace", "policy"])
def test_workspace_binding_guard_has_fixed_reason(controller, monkeypatch, changed):
    if changed == "workspace":
        monkeypatch.setattr(desktop.codex_routing, "_desktop_state", lambda: {"workspace": SECRET})
    else:
        monkeypatch.setattr(
            desktop.managed_config, "load_managed_state", lambda _: {SECRET: SECRET}
        )
    with pytest.raises(ValueError) as caught:
        controller.check_binding()
    assert diagnostics.error_reason(caught.value) == "workspace_changed"
    assert (
        str(caught.value) == "The configured workspace changed. Quit Desktop and relaunch with ug."
    )
    assert controller.pending == controller.threads == {}


@pytest.mark.parametrize(
    "setting",
    [
        "personality",
        "model_verbosity",
        "features",
        "model_provider",
        "model_providers",
        "model_catalog_json",
        "hooks",
        "responses_api_metadata",
        "approval_policy",
        "sandbox_mode",
        "sandbox_workspace_write",
        "permissions",
        "profile",
        "profiles",
        "mcp_servers",
        "history",
        "tui",
        "analytics",
        "check_for_update_on_startup",
        "notify",
        "allow_managed_hooks_only",
        SECRET,
    ],
)
def test_settings_guard_records_only_changed_root_label(controller, monkeypatch, setting, capsys):
    critical = setting in {
        "features",
        "model_provider",
        "model_providers",
        "model_catalog_json",
        "hooks",
        "responses_api_metadata",
        "approval_policy",
        "sandbox_mode",
        "sandbox_workspace_write",
        "permissions",
        "profile",
        "profiles",
        "allow_managed_hooks_only",
    }
    root = setting if critical else "model_providers"
    value = {PRIVATE_PATH: SECRET} if critical else {setting: {PRIVATE_PATH: SECRET}}
    current = {**copy.deepcopy(controller.settings), root: value}
    monkeypatch.setattr(
        desktop.codex_routing, "_configuration", lambda *a, **k: (current, ["child"], False)
    )
    with pytest.raises(ValueError) as caught:
        controller.check_binding()
    assert diagnostics.error_reason(caught.value) == "settings_changed"
    assert str(caught.value) == "Codex settings changed. Quit Desktop and relaunch with ug."
    text = default_log_path().read_text()
    rows = records(io.StringIO(text))
    assert len(rows) == 1
    assert rows[0]["error_reason"] == "settings_changed"
    assert rows[0]["error_kind"] == "value"
    assert rows[0]["setting"] == ("other" if root == "allow_managed_hooks_only" else root)
    assert controller.pending == controller.threads == {}
    for private in (PRIVATE_PATH, SECRET, str(controller.root)):
        assert private not in text
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_settings_changes_preserve_missing_none_and_mutable_preference_semantics(
    controller, monkeypatch
):
    stream = io.StringIO()
    controller.diagnostics = diagnostics.AdapterDiagnostics(stream)
    controller.settings.update({"hooks": None, "personality": SECRET, "permissions": SECRET})
    current = {
        **controller.settings,
        "features": None,
        "permissions": {PRIVATE_PATH: SECRET},
        "model": SECRET,
        "model_reasoning_effort": SECRET,
        "notice": SECRET,
        "projects": {PRIVATE_PATH: SECRET},
        "personality": PRIVATE_PATH,
        "mcp_servers": {SECRET: {"command": PRIVATE_PATH}},
        SECRET: PRIVATE_PATH,
    }
    del current["hooks"]
    monkeypatch.setattr(
        desktop.codex_routing, "_configuration", lambda *a, **k: (current, ["child"], False)
    )
    with pytest.raises(ValueError) as caught:
        controller.check_binding()
    assert diagnostics.error_reason(caught.value) == "settings_changed"
    assert {row["setting"] for row in records(stream)} == {"hooks", "features", "permissions"}
    current["hooks"] = None
    del current["features"]
    current["permissions"] = SECRET
    controller.check_binding()
    assert len(records(stream)) == 3
    assert SECRET not in stream.getvalue()
    assert PRIVATE_PATH not in stream.getvalue()


def test_many_private_setting_changes_obey_existing_process_budget(controller, monkeypatch):
    current = {
        **controller.settings,
        "model_providers": {f"{SECRET}-{index}": PRIVATE_PATH for index in range(100)},
    }
    monkeypatch.setattr(
        desktop.codex_routing, "_configuration", lambda *a, **k: (current, ["child"], False)
    )
    for _ in range(100):
        with pytest.raises(ValueError) as caught:
            controller.check_binding()
        assert diagnostics.error_reason(caught.value) == "settings_changed"
    text = default_log_path().read_text()
    rows = records(io.StringIO(text))
    assert len(rows) == 64
    assert rows[-1] == {"event": "limit", "sequence": 64}
    assert all(row["setting"] == "model_providers" for row in rows[:-1])
    assert SECRET not in text
    assert PRIVATE_PATH not in text


@pytest.mark.parametrize(
    "method,params,metadata,reason",
    [
        ("thread/start", {"cwd": None}, None, "cwd_missing"),
        ("thread/resume", {"threadId": ROOT}, None, "unknown_resume"),
        ("thread/fork", {"threadId": ROOT}, None, "unknown_resume"),
        ("thread/start", {}, {"smart_router_state": SECRET}, "static_state"),
        ("thread/start", {}, {"smart_router_recipe_name": SECRET}, "static_recipe"),
        ("thread/start", {"modelProvider": SECRET}, None, "model_provider"),
        ("thread/start", {"config": {"profile": SECRET}}, None, "request_overrides"),
        ("thread/start", {"config": {"hooks.private": SECRET}}, None, "request_overrides"),
        ("thread/start", {"config": [SECRET]}, None, "request_overrides"),
        (
            "thread/start",
            {"config": {"responses_api_metadata": [SECRET]}},
            None,
            "metadata_type",
        ),
        ("turn/start", {"threadId": ROOT}, None, "missing_context"),
    ],
)
def test_preflight_bridge_records_fixed_reason_without_forwarding_or_mutation(
    controller, tmp_path, method, params, metadata, reason, capsys
):
    if metadata is not None:
        controller.settings["responses_api_metadata"] = metadata
    message = {
        "id": SECRET,
        "method": method,
        "params": {"cwd": str(tmp_path), "private_prompt": PRIVATE_PATH, **params},
    }
    before = copy.deepcopy(message)
    with pytest.raises(ValueError) as caught:
        asyncio.run(controller.before_client(copy.deepcopy(message)))
    assert diagnostics.error_reason(caught.value) == reason
    bridge = Bridge(controller)
    try:
        bridge.send(bridge.gui_write, message)
        response = bridge.gui.get(timeout=5)
        assert response == {"id": SECRET, "error": {"code": -32602, "message": str(caught.value)}}
        assert bridge.native.empty()
        assert controller.pending == controller.threads == {}
        assert list(controller.root.iterdir()) == []
        assert message == before
    finally:
        bridge.close()
    text = default_log_path().read_text()
    rows = records(io.StringIO(text))
    assert rows[-1]["error_kind"] == "value"
    assert rows[-1]["error_reason"] == reason
    for private in (SECRET, PRIVATE_PATH, str(tmp_path)):
        assert private not in text
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize("reason", ["cwd_changed", "model_provider"])
def test_existing_turn_guards_keep_frozen_controls_and_safe_reasons(controller, tmp_path, reason):
    async def run():
        await start(controller, tmp_path)
        controls = desktop.thread_controls(controller.root, ROOT)
        before = controls.read_bytes()
        params = {"threadId": ROOT}
        if reason == "cwd_changed":
            elsewhere = tmp_path / SECRET
            elsewhere.mkdir()
            params["cwd"] = str(elsewhere)
        else:
            params["modelProvider"] = SECRET
        with pytest.raises(ValueError) as caught:
            await controller.before_client({"id": SECRET, "method": "turn/start", "params": params})
        assert diagnostics.error_reason(caught.value) == reason
        assert str(caught.value) == (
            "This chat's workspace changed; start a new chat in that workspace."
            if reason == "cwd_changed"
            else "Desktop session controls require the configured Databricks provider."
        )
        assert controls.read_bytes() == before

    asyncio.run(run())


def test_unknown_error_reason_never_inspects_exception_text():
    class PrivateError(ValueError):
        reason = SECRET

        def __str__(self):
            raise AssertionError("Exception text must not be read")

    exc = PrivateError()
    assert diagnostics.error_kind(exc) == "value"
    assert diagnostics.error_reason(exc) == "other"
    assert (
        diagnostics.error_reason(diagnostics.DesktopControlError(SECRET, PRIVATE_PATH)) == "other"
    )


def test_invalid_native_child_id_reports_reason_without_losing_root(controller, tmp_path):
    async def run():
        await start(controller, tmp_path)
        controls = desktop.thread_controls(controller.root, ROOT)
        before = controls.read_bytes()
        await controller.observe(
            {
                "method": "thread/started",
                "params": {"thread": {"id": SECRET, "parentThreadId": ROOT, "cwd": PRIVATE_PATH}},
            }
        )
        assert set(controller.threads) == {ROOT}
        assert controller.children == {}
        assert controls.read_bytes() == before
        assert result(await call(controller, "status"))["enabled"] is True
        text = default_log_path().read_text()
        rows = records(io.StringIO(text))
        assert any(
            row.get("error_kind") == "value"
            and row.get("error_reason") == "invalid_thread_id"
            and row.get("ownership") == "unknown"
            for row in rows
        )
        for private in (SECRET, PRIVATE_PATH, ROOT, str(tmp_path)):
            assert private not in text

    asyncio.run(run())


def test_owned_binding_proof_is_private_bounded_and_contains_no_plaintext_config(
    controller, tmp_path, monkeypatch, capsys
):
    controller.state["private_credential"] = SECRET
    controller.policy["private_policy"] = {PRIVATE_PATH: SECRET}
    controller.settings["model_providers"] = {
        "Databricks": {"http_headers": {"Authorization": SECRET}, "base_url": PRIVATE_PATH}
    }
    monkeypatch.setattr(
        desktop.managed_config, "load_managed_state", lambda _: copy.deepcopy(controller.policy)
    )
    asyncio.run(start(controller, tmp_path))
    assert ROOT in controller.threads
    controls = desktop.thread_controls(controller.root, ROOT)
    path = controls.with_name(desktop.codex_routing.BINDING_PROOF_FILE)
    raw = path.read_text()
    proof = json.loads(raw)
    assert set(proof) == {"version", "cwd", "models", "digest"}
    assert proof["version"] == 1
    assert proof["cwd"] == str(tmp_path.resolve())
    assert proof["models"] == ["child"]
    assert len(proof["digest"]) == 64
    assert len(raw.encode()) <= 1_048_576
    for forbidden in (
        SECRET,
        PRIVATE_PATH,
        ROOT,
        "Authorization",
        "private_credential",
        "private_policy",
    ):
        assert forbidden not in raw
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(controller.root.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize("models", [["bad model\n"], ["model"] * 1001])
def test_invalid_proof_inventory_cannot_register_an_owned_root(controller, tmp_path, models):
    controller.models = models
    asyncio.run(start(controller, tmp_path))
    assert ROOT not in controller.threads
    assert ROOT in controller.unavailable
    controls = desktop.thread_controls(controller.root, ROOT)
    assert not controls.with_name(desktop.codex_routing.BINDING_PROOF_FILE).exists()


def test_spawn_hook_schema_accepts_only_frozen_categories_and_keeps_default_storage_private(capsys):
    stages = {"entry", "payload", "binding", "preflight", "selection", "return", "error"}
    reasons = {
        "accepted",
        "invalid_payload",
        "invalid_launch",
        "invalid_cli",
        "invalid_binding",
        "invalid_transcript",
        "stale_config",
        "stale_policy",
        "stale_managed",
        "stale_hooks",
        "stale_system",
        "stale_user_config",
        "project_override",
        "disabled",
        "explicit_model",
        "state_changed",
        "policy_changed",
        "settings_changed",
        "models_changed",
        "managed_scope",
        "unsupported_tool",
        "missing_auth",
        "missing_candidates",
        "budget_expired",
        "no_decision",
        "unexpected",
        "other",
    }
    assert diagnostics.ENUM_FIELDS["stage"] == stages
    assert diagnostics.ENUM_FIELDS["hook_reason"] == reasons
    recorder = diagnostics.AdapterDiagnostics()
    for index, reason in enumerate(sorted(reasons)):
        diagnostics.record_spawn_hook(
            recorder, sorted(stages)[index % len(stages)], reason, success=False
        )
    text = default_log_path().read_text()
    rows = records(io.StringIO(text))
    assert len(rows) == len(reasons)
    assert {row["hook_reason"] for row in rows} == reasons
    assert all(row["event"] == "spawn_hook" for row in rows)
    for forbidden in (SECRET, PRIVATE_PATH, str(default_log_path())):
        assert forbidden not in text
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize(
    "error,kind",
    [(ValueError(SECRET), "value"), (OSError(PRIVATE_PATH), "io"), (TimeoutError(SECRET), "io")],
)
def test_spawn_hook_exception_recording_preserves_exception_and_hides_message(error, kind):
    stream = io.StringIO()
    recorder = diagnostics.AdapterDiagnostics(stream)
    with pytest.raises(type(error)) as caught:
        with diagnostics.spawn_hook_errors(recorder, "invalid_binding"):
            raise error
    assert caught.value is error
    rows = records(stream)
    assert rows[0]["error_kind"] == kind
    assert rows[0]["hook_reason"] == (
        "budget_expired" if isinstance(error, TimeoutError) else "invalid_binding"
    )
    assert rows[0]["success"] is False
    assert SECRET not in stream.getvalue()
    assert PRIVATE_PATH not in stream.getvalue()


def test_spawn_hook_stages_share_existing_process_record_limit():
    stream = io.StringIO()
    recorder = diagnostics.AdapterDiagnostics(stream)
    for _ in range(100):
        diagnostics.record_spawn_hook(recorder, "entry", "accepted")
    rows = records(stream)
    assert len(rows) == 64
    assert rows[-1] == {"event": "limit", "sequence": 64}


def test_binding_diagnostic_contract_is_fixed_flat_and_private(capsys):
    reasons = {
        "root_path",
        "path_type",
        "path_permissions",
        "thread_id",
        "parent_size",
        "parent_json",
        "parent_schema",
        "parent_chain",
        "parent_changed",
        "controls_missing",
        "controls_environment",
        "proof_size",
        "proof_json",
        "proof_record_schema",
        "proof_schema",
        "cwd_missing",
        "cwd_changed",
        "project_override",
        "configuration",
        "digest_mismatch",
        "other",
    }
    targets = {"root", "thread", "parent", "controls", "proof"}
    assert diagnostics.ENUM_FIELDS["binding_reason"] == reasons
    assert diagnostics.ENUM_FIELDS["binding_target"] == targets
    recorder = diagnostics.AdapterDiagnostics()
    for reason in sorted(reasons):
        diagnostics.record_spawn_hook(
            recorder,
            "error",
            "invalid_binding",
            success=False,
            error=diagnostics.DesktopBindingError(reason, SECRET),
        )
    for target in sorted(targets):
        diagnostics.record_spawn_hook(
            recorder,
            "error",
            "invalid_binding",
            success=False,
            error=diagnostics.DesktopBindingError("path_type", PRIVATE_PATH, target=target),
        )
    raw = default_log_path().read_text()
    rows = records(io.StringIO(raw))
    assert len(rows) == len(reasons) + len(targets)
    assert {row["binding_reason"] for row in rows} == reasons
    assert {row["binding_target"] for row in rows if "binding_target" in row} == targets
    assert all(row["error_kind"] == "value" for row in rows)
    assert SECRET not in raw
    assert PRIVATE_PATH not in raw
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize(
    "control_reason,binding_reason,target",
    [
        ("invalid_thread_id", "thread_id", None),
        ("missing_context", "controls_missing", "controls"),
        ("cwd_missing", "cwd_missing", None),
        ("project_override", "project_override", None),
        ("workspace_changed", "other", None),
    ],
)
def test_binding_boundary_reuses_existing_control_reasons_without_reading_messages(
    control_reason, binding_reason, target
):
    error = diagnostics.DesktopControlError(control_reason, SECRET)
    assert isinstance(error, ValueError)
    fields = diagnostics.binding_error_fields(error)
    assert fields["binding_reason"] == binding_reason
    assert fields.get("binding_target") == target
    assert SECRET not in json.dumps(fields)


def test_unknown_binding_error_has_no_arbitrary_attributes_or_exception_text():
    class UnknownError(ValueError):
        reason = SECRET
        target = PRIVATE_PATH

        def __str__(self):
            raise AssertionError("exception text must not be read")

    error = UnknownError()
    stream = io.StringIO()
    diagnostics.record_spawn_hook(
        diagnostics.AdapterDiagnostics(stream),
        "error",
        "invalid_binding",
        success=False,
        error=error,
    )
    row = records(stream)[0]
    assert row["binding_reason"] == "other"
    assert "binding_target" not in row
    assert SECRET not in stream.getvalue()
    assert PRIVATE_PATH not in stream.getvalue()
    assert diagnostics.binding_error_fields(
        diagnostics.DesktopBindingError(SECRET, PRIVATE_PATH, target=SECRET)
    ) == {"binding_reason": "other"}


def test_binding_details_preserve_existing_process_budget():
    stream = io.StringIO()
    recorder = diagnostics.AdapterDiagnostics(stream)
    error = diagnostics.DesktopBindingError("path_type", SECRET, target="proof")
    for _ in range(100):
        diagnostics.record_spawn_hook(
            recorder, "error", "invalid_binding", success=False, error=error
        )
    rows = records(stream)
    assert len(rows) == 64
    assert rows[-1] == {"event": "limit", "sequence": 64}
    assert SECRET not in stream.getvalue()
