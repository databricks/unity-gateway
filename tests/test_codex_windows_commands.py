"""Filesystem and OS-boundary checks for the prepared Windows Desktop journey."""

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.integration.utils import windows_app


def native_pe(path, *, machine=0x8664, characteristics=2):
    data = bytearray(152)
    data[:2] = b"MZ"
    data[60:64] = (128).to_bytes(4, "little")
    data[128:132] = b"PE\0\0"
    data[132:134] = machine.to_bytes(2, "little")
    data[150:152] = characteristics.to_bytes(2, "little")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.mark.parametrize("machine", [0x14C, 0x8664, 0xAA64])
def test_bundled_cli_requires_one_native_pe_inside_package(tmp_path, machine):
    expected = native_pe(tmp_path / "installed/app/resources/runtime/codex.exe", machine=machine)
    (tmp_path / "installed/unrelated.exe").write_bytes(b"unrelated")
    assert windows_app.windows_bundled_codex(tmp_path / "installed") == expected


def test_bundled_cli_scans_nested_dependencies_without_losing_ambiguity_checks(tmp_path):
    package = tmp_path / "installed"
    expected = native_pe(package / "runtime/codex.exe")
    nested = package / "app/resources"
    for dependency in "abcde":
        nested = nested / "node_modules" / dependency
    nested = nested / "lib"
    nested.mkdir(parents=True)
    (nested / "package.json").write_text("{}")
    assert windows_app.windows_bundled_codex(package) == expected

    other = native_pe(nested / "codex.exe")
    with pytest.raises(AssertionError, match="exactly one native"):
        windows_app.windows_bundled_codex(package)
    expected.unlink()
    assert windows_app.windows_bundled_codex(package) == other


@pytest.mark.parametrize("invalid", ["missing", "text", "dll", "machine", "ambiguous", "offset"])
def test_bundled_cli_refuses_missing_invalid_or_ambiguous_package(tmp_path, invalid):
    package = tmp_path / "installed"
    package.mkdir()
    candidate = package / "runtime/codex.exe"
    if invalid != "missing":
        native_pe(
            candidate,
            machine=0 if invalid == "machine" else 0x8664,
            characteristics=0x2002 if invalid == "dll" else 2,
        )
    if invalid == "text":
        candidate.write_text("not a native runtime")
    elif invalid == "offset":
        data = bytearray(candidate.read_bytes())
        data[60:64] = (2**31).to_bytes(4, "little")
        candidate.write_bytes(data)
    elif invalid == "ambiguous":
        native_pe(package / "another/codex.exe")
    with pytest.raises(AssertionError, match="exactly one native"):
        windows_app.windows_bundled_codex(package)


def test_bundled_cli_discovery_is_depth_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(windows_app, "BUNDLED_CODEX_ENTRY_LIMIT", 8)
    native_pe(tmp_path.joinpath(*(["nested"] * 13), "codex.exe"))
    with pytest.raises(AssertionError, match="limit"):
        windows_app.windows_bundled_codex(tmp_path)


def test_bundled_cli_refuses_incomplete_or_over_budget_scan(tmp_path, monkeypatch):
    """An unreadable directory needs an OS-boundary replacement; budget checks use real files."""
    scandir = windows_app.os.scandir
    native_pe(tmp_path / "runtime/codex.exe")
    blocked = tmp_path / "unreadable"
    blocked.mkdir()

    def unreadable(path):
        if path == blocked:
            raise PermissionError("unreadable package directory")
        return scandir(path)

    monkeypatch.setattr(windows_app.os, "scandir", unreadable)
    with pytest.raises(PermissionError, match="unreadable package"):
        windows_app.windows_bundled_codex(tmp_path)
    monkeypatch.setattr(windows_app.os, "scandir", scandir)
    blocked.rmdir()
    monkeypatch.setattr(windows_app, "BUNDLED_CODEX_ENTRY_LIMIT", 4)
    for name in "abc":
        (tmp_path / name).touch()
    with pytest.raises(AssertionError, match="limit"):
        windows_app.windows_bundled_codex(tmp_path)


@pytest.mark.parametrize("link_kind", ["file", "directory"])
def test_bundled_cli_never_follows_package_links(tmp_path, monkeypatch, link_kind):
    """Link creation needs Windows privileges; replace only the link-status OS boundary."""
    package = tmp_path / "installed"
    candidate = native_pe(package / ("codex.exe" if link_kind == "file" else "runtime/codex.exe"))
    link = candidate if link_kind == "file" else candidate.parent
    is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda path: path == link or is_symlink(path))
    with pytest.raises(AssertionError, match="exactly one native"):
        windows_app.windows_bundled_codex(package)


def test_gui_selection_matches_only_owned_visible_exact_image(tmp_path):
    expected = tmp_path / "installed/app/ChatGPT.exe"
    images = {
        11: tmp_path / "ug.exe",
        22: expected,
        33: expected,
        44: tmp_path / "foreign/ChatGPT.exe",
    }
    assert windows_app._select_gui_pid(images, {22, 44, 99}, expected) == 22
    assert windows_app._select_gui_pid(images, {44, 99}, expected) is None
    with pytest.raises(AssertionError, match="Multiple owned"):
        windows_app._select_gui_pid(images, {22, 33}, expected)


def test_public_launch_gui_discovery_fails_without_owned_window(tmp_path, monkeypatch):
    """Window/job inventories require Windows APIs; the selection remains real."""
    executable = tmp_path / "app/ChatGPT.exe"
    executable.parent.mkdir()
    executable.touch()
    app = object.__new__(windows_app.WindowsApp)
    app.package_root = tmp_path
    app.executable = str(executable)
    app.proc = SimpleNamespace(poll=lambda: None, pid=11)
    app.job = object()
    monkeypatch.setattr(windows_app, "_job_process_ids", lambda job: [11])
    monkeypatch.setattr(windows_app, "_process_image", lambda pid: tmp_path / "ug.exe")
    monkeypatch.setattr(windows_app, "_visible_window_process_ids", lambda: {22})
    with pytest.raises(AssertionError, match="one owned Desktop GUI"):
        app._wait_for_gui(timeout=0)


@pytest.mark.parametrize(
    "public_launcher, failure", [(False, None), (True, None), (True, "gui"), (True, "uia")]
)
def test_launch_targets_actual_gui_and_preserves_direct_arguments(
    tmp_path, monkeypatch, public_launcher, failure
):
    """Replace native process/window/UIA boundaries, preserving WindowsApp launch orchestration."""
    executable = tmp_path / "app/ChatGPT.exe"
    executable.parent.mkdir()
    executable.touch()
    evidence, launches, uia_starts, stopped = {}, [], [], []
    process = SimpleNamespace(pid=11, returncode=0, poll=lambda: None, stdout=io.StringIO(""))

    class Job:
        def popen(self, args, **options):
            launches.append((args, options))
            return process

        def close(self):
            stopped.append("job")

    class UIA:
        stderr_output = ""
        last_metrics = {}
        last_diagnostics = {}

        def __init__(self, args):
            uia_starts.append(args)
            if failure == "uia":
                raise OSError("UIA launch failed")

        def request(self, *args):
            return ""

        def close(self):
            stopped.append("uia")

    session = SimpleNamespace(
        home=tmp_path / "home",
        artifacts=tmp_path / "artifacts",
        env={},
        record=lambda name, value: evidence.update({name: value}),
        redact=lambda text: text,
    )
    session.home.mkdir()
    session.artifacts.mkdir()
    monkeypatch.setattr(
        windows_app, "_installed_package", lambda package: ("pinned", str(tmp_path))
    )
    monkeypatch.setattr(windows_app, "WindowsJob", Job)
    monkeypatch.setattr(windows_app, "WindowsUIAProcess", UIA)
    monkeypatch.setattr(
        windows_app, "_windows_machine_provisioning", lambda home: {"status": "unobserved"}
    )
    monkeypatch.setattr(windows_app, "stop_process", lambda proc: stopped.append("launcher"))
    monkeypatch.setattr(windows_app, "_job_process_ids", lambda job: [11, 22])

    def process_image(pid):
        if failure == "gui":
            raise OSError("GUI inventory failed")
        return executable if pid == 22 else tmp_path / "ug.exe"

    monkeypatch.setattr(windows_app, "_process_image", process_image)
    monkeypatch.setattr(windows_app, "_visible_window_process_ids", lambda: {22})
    monkeypatch.setattr(windows_app, "os", SimpleNamespace(name="nt", environ={}))
    launcher = [
        str(tmp_path / "ug.exe"),
        "chatgpt-desktop",
        "--native-cli",
        str(tmp_path / "codex.exe"),
        "--app",
    ]
    app = windows_app.WindowsApp(
        session,
        "OpenAI.Codex",
        "app/ChatGPT.exe",
        "commands",
        launcher=launcher if public_launcher else None,
    )
    if failure:
        with pytest.raises(OSError, match="failed"):
            app.__enter__()
        assert not app.reader.is_alive()
        assert process.stdout.closed
    else:
        with app:
            assert app.gui_pid == (22 if public_launcher else 11)
            assert uia_starts[0][-1] == str(app.gui_pid)
    assert launches[0][0] == (
        [*launcher, str(executable)]
        if public_launcher
        else [str(executable), "--force-renderer-accessibility"]
    )
    assert "CODEX_CLI_PATH" not in launches[0][1]["env"]
    assert "UG_CODEX_DESKTOP_NATIVE_CLI" not in launches[0][1]["env"]
    assert stopped == (["launcher", "job"] if failure else ["uia", "launcher", "job"])


def test_adapter_binding_uses_only_job_members_with_session_dispatch(tmp_path, monkeypatch):
    """Job enumeration is native; files and frozen-schema reader remain real."""
    logs = tmp_path / ".ucode/codex-desktop"
    logs.mkdir(parents=True)
    for pid, mode in ((11, "session"), (22, "passthrough"), (99, "session")):
        (logs / f"adapter-{pid}.log").write_text(
            "UG_CODEX_DESKTOP_ADAPTER "
            + json.dumps({"event": "dispatch", "sequence": 1, "mode": mode})
            + "\n"
        )
    app = object.__new__(windows_app.WindowsApp)
    app.session = SimpleNamespace(home=tmp_path, record=lambda *args: None)
    app.name = "commands"
    app.job = object()
    monkeypatch.setattr(windows_app, "_job_process_ids", lambda job: [11, 22])
    assert app.adapter_process_ids() == {11}
    monkeypatch.setattr(windows_app, "_job_process_ids", lambda job: [22])
    with pytest.raises(AssertionError, match="No owned"):
        app.adapter_process_ids()
