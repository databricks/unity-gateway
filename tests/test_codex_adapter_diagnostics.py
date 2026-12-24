"""Operational adapter records have a fixed, bounded metadata-only contract."""

import asyncio
import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.test_codex_desktop_controls import ROOT, call, result, start, turn
from tests.test_codex_desktop_controls import controller as controller
from ucode.agents.desktop import codex_app_server as desktop
from ucode.agents.desktop import codex_diagnostics as diagnostics

SECRET = "private-diagnostic-sentinel-xyz"
PRIVATE_PATH = "/Users/private-account/secret-workspace/private-file.txt"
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
            row.get("method") == "initialize" and row["experimental_api"] is True for row in rows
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
        assert any(row.get("error_kind") == "io" for row in rows)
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
    stream = io.StringIO(captured.err)
    rows = records(stream)
    assert rows[0]["event"] == "entry"
    assert rows[0]["app_server_index"] == rows[0]["command_index"] == 2
    assert rows[1]["event"] == "dispatch" and rows[1]["mode"] == "passthrough"
    assert SECRET not in captured.err
    assert str(tmp_path) not in captured.err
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
    rows = records(io.StringIO(captured.err))
    assert rows[0]["app_server_index"] == rows[0]["command_index"] == 2
    assert rows[1]["event"] == "dispatch" and rows[1]["mode"] == "session"
    assert rows[-1]["event"] == "error" and rows[-1]["error_kind"] == "runtime"
    assert captured.out == ""
    assert SECRET not in captured.err
    assert str(tmp_path) not in captured.err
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
