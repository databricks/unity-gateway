"""Operational adapter records have a fixed, bounded metadata-only contract."""

import asyncio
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
