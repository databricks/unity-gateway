"""Claude Desktop's user MCP config adapter (no live Desktop or gateway)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from ucode import config_io, mcp
from ucode.agents.desktop import claude_desktop_mcp as desktop


@pytest.fixture(autouse=True)
def installed_launcher(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop, "running_launcher", lambda: str(tmp_path / "ug.exe"))


@pytest.mark.parametrize(
    ("platform", "relative"),
    [
        ("darwin", "Library/Application Support/Claude/claude_desktop_config.json"),
        ("win32", "AppData/Roaming/Claude/claude_desktop_config.json"),
        ("linux", ".config/Claude/claude_desktop_config.json"),
    ],
)
def test_config_path(tmp_path, monkeypatch, platform, relative):
    monkeypatch.delenv("APPDATA", raising=False)
    assert desktop.config_path(home=tmp_path, platform=platform) == tmp_path / relative


def test_windows_config_uses_appdata(tmp_path, monkeypatch):
    roaming = tmp_path / "roaming"
    monkeypatch.setenv("APPDATA", str(roaming))
    assert desktop.config_path(home=tmp_path, platform="win32") == (
        roaming / "Claude" / "claude_desktop_config.json"
    )


@pytest.mark.parametrize("absolute_cli", [True, False])
@pytest.mark.parametrize("path_case", ["normal", "empty-entries", "unset"])
def test_stdio_entry_includes_databricks_cli_in_path(
    tmp_path, monkeypatch, absolute_cli, path_case
):
    cli_dir = str(tmp_path / "cli")
    bin_dir = str(tmp_path / "bin")
    inherited = [bin_dir, cli_dir, bin_dir]
    if path_case == "unset":
        monkeypatch.delenv("PATH", raising=False)
    else:
        if path_case == "empty-entries":
            inherited = ["", bin_dir, "", cli_dir, bin_dir, ""]
        monkeypatch.setenv("PATH", os.pathsep.join(inherited))
    monkeypatch.setattr(
        desktop,
        "databricks_cli_path",
        lambda: str(Path(cli_dir) / "databricks") if absolute_cli else "databricks",
    )
    argv = [str(tmp_path / "ug"), "mcp-proxy", "--profile", "selected"]
    expected = [cli_dir, bin_dir] if absolute_cli else [bin_dir, cli_dir]
    if path_case == "unset":
        expected = [cli_dir] if absolute_cli else []
    assert desktop.build_mcp_server_entry(argv) == {
        "command": str(tmp_path / "ug.exe"),
        "args": argv[1:],
        "env": {"PATH": os.pathsep.join(expected)},
    }


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "Claude" / "claude_desktop_config.json"
    monkeypatch.setattr(desktop, "config_path", lambda: path)
    return path


def test_add_creates_missing_config(config):
    entry = {"command": "/opt/ug", "args": ["mcp-proxy"]}
    assert desktop.write_user_mcp_servers({"ug-server": entry}, set()) == set()
    assert json.loads(config.read_text()) == {"mcpServers": {"ug-server": entry}}


def test_writer_keeps_its_lock_outside_desktop_config_directory(config):
    desktop.write_user_mcp_servers({"ug-server": {"command": "/opt/ug"}}, set())
    assert set(config.parent.iterdir()) == {config}
    assert (config_io.APP_DIR / "claude-desktop-mcp.lock").is_file()


def test_add_and_remove_preserve_other_servers_and_preferences(config):
    config.parent.mkdir()
    original = {
        "mcpServers": {"personal": {"command": "/opt/personal"}},
        "preferences": {"theme": "dark"},
    }
    config.write_text(json.dumps(original))
    entry = {"command": "/opt/ug", "args": ["mcp-proxy"]}
    assert desktop.write_user_mcp_servers({"ug-server": entry}, set()) == set()
    added = json.loads(config.read_text())
    assert added == {
        **original,
        "mcpServers": {**original["mcpServers"], "ug-server": entry},
    }
    assert desktop.write_user_mcp_servers({}, {"ug-server", "absent"}) == {"ug-server"}
    assert json.loads(config.read_text()) == original


def test_remove_missing_config_is_noop(config):
    assert desktop.write_user_mcp_servers({}, {"ug-server"}) == set()
    assert not config.parent.exists()


@pytest.mark.parametrize(
    "contents",
    [
        '{"mcpServers":',
        "[]",
        '{"mcpServers": []}',
        '{"mcpServers": null}',
        '{"preferences": {"value": NaN}}',
        '{"preferences": {"value": Infinity}}',
        '{"preferences": {"value": -Infinity}}',
        '{"preferences": {"value": 1e999}}',
    ],
)
def test_invalid_config_is_not_overwritten(config, contents):
    config.parent.mkdir()
    config.write_text(contents)
    before = config.read_bytes()
    with pytest.raises(RuntimeError, match="[Ff]ix the file"):
        desktop.write_user_mcp_servers({"ug-server": {"command": "/opt/ug"}}, set())
    assert config.read_bytes() == before


def test_unchanged_config_is_not_rewritten(config, monkeypatch):
    config.parent.mkdir()
    entry = {"command": "/opt/ug", "args": ["mcp-proxy"]}
    contents = json.dumps({"mcpServers": {"ug-server": entry}}) + "\n"
    config.write_text(contents)

    def unexpected_write(*args, **kwargs):
        pytest.fail("An unchanged configuration must not be rewritten")

    monkeypatch.setattr(desktop, "atomic_write_text", unexpected_write)
    assert desktop.write_user_mcp_servers({"ug-server": entry}, set()) == set()
    assert desktop.write_user_mcp_servers({}, {"missing"}) == set()
    assert config.read_text() == contents


def test_dry_run_does_not_create_config_or_parent(config, monkeypatch):
    monkeypatch.setattr(config_io, "_dry_run", True)
    desktop.write_user_mcp_servers({"ug-server": {"command": "/opt/ug"}}, set())
    assert not config.parent.exists()


def test_writer_rereads_config_after_lock_acquisition(config, monkeypatch):
    acquire = desktop.acquire_exclusive_file_lock

    def concurrent_update(handle, *, timeout):
        config.write_text('{"preferences": {"theme": "dark"}}')
        acquire(handle, timeout=timeout)

    monkeypatch.setattr(desktop, "acquire_exclusive_file_lock", concurrent_update)
    desktop.write_user_mcp_servers({"ug-server": {"command": "/opt/ug"}}, set())
    assert json.loads(config.read_text())["preferences"] == {"theme": "dark"}


def test_lock_timeout_preserves_config(config, monkeypatch):
    config.parent.mkdir()
    config.write_text('{"preferences": {"theme": "dark"}}')
    before = config.read_bytes()

    def timeout(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(desktop, "acquire_exclusive_file_lock", timeout)
    with pytest.raises(RuntimeError, match="Timed out"):
        desktop.write_user_mcp_servers({"ug-server": {"command": "/opt/ug"}}, set())
    assert config.read_bytes() == before


def test_config_only_status_reports_presence_not_health(config):
    assert not mcp._mcp_cli_available("claude-desktop")
    assert mcp._run_mcp_list("claude-desktop") is None
    assert mcp.query_live_mcp_status("claude-desktop") == {}
    assert (
        mcp._oauth_http_client("claude-desktop", "https://example.databricks.com", use_pat=False)
        is None
    )
    desktop.write_user_mcp_servers({"ug-server": {"command": "/opt/ug"}}, set())
    assert "claude-desktop" in mcp.available_mcp_clients()
    assert mcp.query_live_mcp_status("claude-desktop") == {"ug-server": mcp.LIVE_UNKNOWN}


def test_existing_desktop_config_is_not_automatically_selected(config):
    desktop.write_user_mcp_servers({"personal": {"command": "/opt/personal"}}, set())
    state = {"workspace": "https://example.databricks.com", "available_tools": ["claude"]}
    assert mcp.configured_mcp_clients(state, ["claude", "claude-desktop"]) == ["claude"]


@pytest.mark.parametrize(
    "entry",
    [
        {"command": "/opt/personal", "args": ["mcp-proxy"]},
        {"command": "/opt/ug-helper", "args": ["mcp-proxy"]},
        {"command": "/opt/ug", "args": ["auth-token"]},
        {"command": "/opt/ug", "args": "mcp-proxy"},
        None,
    ],
)
def test_foreign_name_collision_refuses_entire_add(config, entry):
    config.parent.mkdir()
    original = json.dumps({"mcpServers": {"collision": entry}, "preferences": {"theme": "dark"}})
    config.write_text(original)
    with pytest.raises(RuntimeError):
        desktop.write_user_mcp_servers(
            {
                "new": {"command": "/opt/ug", "args": ["mcp-proxy"]},
                "collision": {"command": "/opt/ug", "args": ["mcp-proxy"]},
            },
            {"collision"},
        )
    assert config.read_text() == original


def test_remove_leaves_foreign_entries_and_warns_once(config, monkeypatch):
    config.parent.mkdir()
    kept = {
        "edited": {"command": "/opt/personal", "args": ["mcp-proxy"]},
        "changed-args": {"command": "/opt/ug", "args": ["auth-token"]},
    }
    config.write_text(
        json.dumps({"mcpServers": {**kept, "owned": {"command": "/opt/ug", "args": ["mcp-proxy"]}}})
    )
    warnings = []
    monkeypatch.setattr(desktop, "print_warning", warnings.append)
    assert desktop.write_user_mcp_servers({}, {"owned", *kept}) == {"owned"}
    assert json.loads(config.read_text()) == {"mcpServers": kept}
    assert len(warnings) == 1


@pytest.mark.parametrize("command", ["ug", "ucode", "/opt/UG.EXE", r"C:\tools\UCODE.CMD", "ug.bat"])
def test_remove_recognizes_ug_launcher_names(config, command):
    config.parent.mkdir()
    config.write_text(
        json.dumps({"mcpServers": {"owned": {"command": command, "args": ["mcp-proxy"]}}})
    )
    assert desktop.write_user_mcp_servers({}, {"owned"}) == {"owned"}
    assert json.loads(config.read_text()) == {"mcpServers": {}}


@pytest.mark.parametrize(
    ("platform", "launcher"),
    [
        ("linux", None),
        ("linux", "ug"),
        ("win32", None),
        ("win32", r"C:\tools\ug.cmd"),
        ("win32", r"C:\tools\ug.bat"),
    ],
)
def test_registration_requires_absolute_running_launcher(config, monkeypatch, platform, launcher):
    config.parent.mkdir()
    original = '{"preferences": {"theme": "dark"}}'
    config.write_text(original)
    monkeypatch.setattr(desktop, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(desktop, "running_launcher", lambda: launcher)
    with pytest.raises(RuntimeError):
        mcp.configure_client_mcp_server(
            "claude-desktop",
            "owned",
            "https://example.databricks.com/mcp",
            "https://example.databricks.com",
            "profile",
        )
    assert config.read_text() == original


def test_windows_entry_uses_running_executable(monkeypatch):
    monkeypatch.setattr(desktop, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(desktop, "running_launcher", lambda: r"C:\installed\ug.exe")
    entry = desktop.build_mcp_server_entry([r"C:\shadowed\ug.cmd", "mcp-proxy"])
    assert entry["command"] == r"C:\installed\ug.exe"


def test_writer_accepts_bom_and_writes_utf8_without_bom(config):
    config.parent.mkdir()
    config.write_bytes(b'\xef\xbb\xbf{"preferences": {"theme": "dark"}}')
    desktop.write_user_mcp_servers({"owned": {"command": "/opt/ug", "args": ["mcp-proxy"]}}, set())
    assert not config.read_bytes().startswith(b"\xef\xbb\xbf")
    assert json.loads(config.read_text())["preferences"] == {"theme": "dark"}


@pytest.mark.parametrize("adding", [False, True])
def test_writer_refuses_symlinked_config(config, adding):
    config.parent.mkdir()
    target = config.with_name("original.json")
    original = '{"mcpServers": {"owned": {"command": "/opt/ug", "args": ["mcp-proxy"]}}}'
    target.write_text(original)
    config.symlink_to(target)
    with pytest.raises(RuntimeError):
        desktop.write_user_mcp_servers(
            {"owned": {"command": "/opt/ug", "args": ["mcp-proxy"]}} if adding else {}, {"owned"}
        )
    assert config.is_symlink()
    assert target.read_text() == original


def test_writer_keeps_concurrent_desktop_update(config, monkeypatch):
    config.parent.mkdir()
    config.write_text("{}")
    replacement = '{"preferences": {"theme": "changed in Desktop"}}'
    monkeypatch.setattr(desktop, "print_note", lambda message: config.write_text(replacement))
    with pytest.raises(RuntimeError):
        desktop.write_user_mcp_servers(
            {"owned": {"command": "/opt/ug", "args": ["mcp-proxy"]}}, set()
        )
    assert config.read_text() == replacement


def test_unchanged_desktop_entries_only_refresh_when_explicitly_selected(config):
    workspace = "https://example.databricks.com"
    servers = [
        {"name": name, "url": f"{workspace}/mcp/{name}", "clients": ["claude-desktop"]}
        for name in ("selected", "other")
    ]
    for server in servers:
        mcp.configure_client_mcp_server(
            "claude-desktop", server["name"], server["url"], workspace, "A"
        )
    before = config.read_bytes()
    mcp.apply_mcp_server_changes(servers, servers, ["claude-desktop"], workspace, "B")
    assert config.read_bytes() == before
    mcp.apply_mcp_server_changes(
        servers,
        servers,
        ["claude-desktop"],
        workspace,
        "B",
        reapply_desktop_names=frozenset({"selected"}),
    )
    written = json.loads(config.read_text())["mcpServers"]
    for name, profile in (("selected", "B"), ("other", "A")):
        argv = written[name]["args"]
        assert argv[argv.index("--profile") + 1] == profile
