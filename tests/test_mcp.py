"""Tests for MCP server registration."""

from __future__ import annotations

import json
import re
import subprocess
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ucode import managed_files, mcp
from ucode.agents import claude

WS = "https://example.databricks.com"
CLAUDE_STATE = {"workspace": WS, "available_tools": ["claude"]}
ALL_MCP_CLIENTS = ["claude", "codex", "gemini", "opencode", "copilot"]


@pytest.fixture(autouse=True)
def _healthy_mcp_service_connections(monkeypatch):
    # Adding an mcp-service GETs its connection status; keep that lookup off the network.
    monkeypatch.setattr(
        mcp,
        "mcp_service_connection_problem",
        lambda *a, **k: mcp.McpConnectionCheck(None, None),
    )


class TestMcpChangeSummary:
    def test_added_and_removed_with_clients(self):
        summary = mcp._mcp_change_summary(["a", "b"], ["c"], ["claude", "codex"])
        assert summary == "Added 2, removed 1 MCP servers across Claude Code, Codex"

    def test_single_add_uses_singular_noun(self):
        summary = mcp._mcp_change_summary(["a"], [], ["claude"])
        assert summary == "Added 1 MCP server across Claude Code"

    def test_only_removed(self):
        summary = mcp._mcp_change_summary([], ["a"], ["claude"])
        assert summary == "Removed 1 MCP server across Claude Code"

    def test_no_changes_falls_back_to_saved(self):
        assert mcp._mcp_change_summary([], [], ["claude"]) == "Saved"


def test_mcp_only_client_is_available_without_model_configuration():
    state = {"workspace": WS, "mcp_clients": ["claude"]}
    assert mcp.configured_mcp_clients(state, ["claude", "codex"]) == ["claude"]


def test_restore_workspace_mcp_servers_uses_saved_name_and_destination_url(monkeypatch):
    workspace = "https://second.cloud.databricks.com"
    selected = {
        "name": "system-ai-github",
        "url": f"{workspace}/ai-gateway/mcp-services/system.ai.github",
        "clients": ["claude"],
    }
    writes = []
    monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
    monkeypatch.setattr(mcp, "managed_mcp_server_names", lambda state, agents: set())
    monkeypatch.setattr(
        mcp,
        "apply_mcp_server_changes",
        lambda original, working, clients, ws, profile, **kwargs: writes.append(
            (original, working, clients, ws, profile, kwargs)
        ),
    )

    mcp.restore_workspace_mcp_servers(
        {"workspace": workspace, "profile": "B", "mcp_servers": [selected]},
        {"claude", "codex"},
    )

    assert writes == [
        (
            [],
            [selected],
            ["claude"],
            workspace,
            "B",
            {"use_pat": False, "batch_agents": frozenset({"claude"})},
        )
    ]


# The proxy argv every client registers as a stdio command. The leading element
# is the resolved `ug` binary path, so tests assert the tail (the stable part).
GH_URL = f"{WS}/api/2.0/mcp/external/github"
# A connection-backed Unity Gateway MCP service (3-part FQN) — the URL form that
# registers as direct HTTP for supported CIMD clients.
AIGW_MCP_URL = f"{WS}/ai-gateway/mcp-services/system.ai.github"
PROXY_TAIL = ["mcp-proxy", "--url", GH_URL, "--host", WS, "--profile", "p"]


def _unwrap(text: str) -> str:
    """Collapse rich's line-wrapping so assertions match regardless of terminal width."""
    return " ".join(text.split())


def _proxy_argv() -> list[str]:
    from ucode.databricks import build_mcp_proxy_argv

    return build_mcp_proxy_argv(GH_URL, WS, "p")


class TestBuildMcpProxyArgv:
    def test_argv_is_ug_mcp_proxy_command(self, monkeypatch):
        monkeypatch.setattr("ucode.databricks.shutil.which", lambda command: f"/tools/{command}")
        argv = _proxy_argv()
        # First element is the resolved ug binary; the rest is stable.
        assert argv[1:] == PROXY_TAIL
        assert argv[0] == "/tools/ug"

    def test_use_pat_appends_flag_and_profile_optional(self):
        from ucode.databricks import build_mcp_proxy_argv

        with_pat = build_mcp_proxy_argv(GH_URL, WS, "p", use_pat=True)
        assert with_pat[-1] == "--use-pat"
        no_profile = build_mcp_proxy_argv(GH_URL, WS, None)
        assert "--profile" not in no_profile


class TestConfigOnlyMcpClients:
    @pytest.mark.parametrize("client", ["claude", "codex", "gemini", "genie"])
    def test_detects_existing_config_without_cli(self, tmp_path, monkeypatch, client):
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: None)
        if client == "claude":
            path = tmp_path / ".claude.json"
            monkeypatch.setattr(mcp.claude, "claude_code_config_path", lambda: path)
        elif client == "gemini":
            path = tmp_path / "settings.json"
            monkeypatch.setattr(mcp.gemini, "GEMINI_SETTINGS_PATH", path)
        elif client == "genie":
            path = tmp_path / "genie-config.toml"
            monkeypatch.setattr(mcp.genie, "config_path", lambda: path)
        else:
            path = tmp_path / "config.toml"
            monkeypatch.setattr(mcp.codex, "user_mcp_config_path", lambda: path)
        path.write_text("{}" if client in ("claude", "gemini") else "")

        assert client in mcp.available_mcp_clients()
        assert client in mcp.configured_mcp_clients(
            {"available_tools": [client]}, mcp.available_mcp_clients()
        )

        path.unlink()
        assert client not in mcp.available_mcp_clients()

    @pytest.mark.parametrize("client", ["claude", "codex", "gemini"])
    def test_config_only_registration_creates_file_and_reports_no_live_health(
        self, tmp_path, monkeypatch, client
    ):
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: None)
        monkeypatch.setattr(mcp, "_oauth_http_client", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "_native_oauth_http_entry", lambda *a, **kw: None)
        monkeypatch.setattr(mcp.claude, "read_managed_mcp_urls", lambda *_a: {})
        monkeypatch.setattr(mcp.codex, "read_managed_mcp_urls", lambda *_a: {})
        monkeypatch.setattr(mcp.subprocess_cross_os, "run", lambda *a, **kw: pytest.fail("CLI ran"))
        monkeypatch.setattr(mcp, "_run_mcp_list", lambda selected: None)
        if client == "claude":
            path = tmp_path / ".claude.json"
            monkeypatch.setattr(mcp.claude, "claude_code_config_path", lambda: path)
        elif client == "gemini":
            path = tmp_path / "settings.json"
            monkeypatch.setattr(mcp.gemini, "GEMINI_SETTINGS_PATH", path)
        else:
            path = tmp_path / "config.toml"
            monkeypatch.setattr(mcp.codex, "user_mcp_config_path", lambda: path)

        assert mcp.configure_client_mcp_server(client, "github", GH_URL, WS, "p") == []
        assert path.exists()
        status = mcp.query_live_mcp_status(client)
        assert status["github"] == (
            mcp.LIVE_UNKNOWN if client in ("claude", "gemini") else mcp.LIVE_ENABLED
        )
        if client == "codex":
            path.write_text(path.read_text() + "enabled = false\n")
            assert mcp.query_live_mcp_status(client)["github"] == mcp.LIVE_DISABLED
        assert mcp.remove_client_mcp_server(client, "github") == [mcp.MCP_USER_SCOPE]
        assert "github" not in mcp.query_live_mcp_status(client)

    @pytest.mark.parametrize(
        ("client", "invalid"),
        [
            ("claude", "[]"),
            ("codex", 'command = "x'),
            ("gemini", "{"),
            ("gemini", "[]"),
        ],
    )
    @pytest.mark.parametrize("action", ["add", "remove"])
    def test_invalid_config_without_cli_reports_error_and_preserves_file(
        self, tmp_path, monkeypatch, client, invalid, action
    ):
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: None)
        monkeypatch.setattr(mcp, "_oauth_http_client", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            mcp.subprocess_cross_os, "run", lambda *args, **kwargs: pytest.fail("CLI ran")
        )
        path = tmp_path / {"claude": ".claude.json", "gemini": "settings.json"}.get(
            client, "config.toml"
        )
        if client == "claude":
            monkeypatch.setattr(mcp.claude, "claude_code_config_path", lambda: path)
        elif client == "gemini":
            monkeypatch.setattr(mcp.gemini, "GEMINI_SETTINGS_PATH", path)
        else:
            monkeypatch.setattr(mcp.codex, "user_mcp_config_path", lambda: path)
        path.write_text(invalid)

        with pytest.raises(RuntimeError, match=rf"{re.escape(str(path))} is invalid"):
            if action == "add":
                mcp.configure_client_mcp_server(client, "github", GH_URL, WS, "p")
            else:
                mcp.remove_client_mcp_server(client, "github")

        assert path.read_text() == invalid

    @pytest.mark.parametrize("action", ["add", "remove"])
    def test_gemini_settings_directory_without_cli_reports_error(
        self, tmp_path, monkeypatch, action
    ):
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: None)
        monkeypatch.setattr(mcp, "_oauth_http_client", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            mcp.subprocess_cross_os, "run", lambda *args, **kwargs: pytest.fail("CLI ran")
        )
        path = tmp_path / "settings.json"
        path.mkdir()
        monkeypatch.setattr(mcp.gemini, "GEMINI_SETTINGS_PATH", path)

        with pytest.raises(RuntimeError, match=rf"{re.escape(str(path))} is invalid"):
            if action == "add":
                mcp.configure_client_mcp_server("gemini", "github", GH_URL, WS, "p")
            else:
                mcp.remove_client_mcp_server("gemini", "github")

        assert path.is_dir() and not list(path.iterdir())

    def test_gemini_batched_writes_without_cli_refuse_invalid_settings(self, tmp_path, monkeypatch):
        # The managed batch path writes Gemini through write_user_mcp_servers directly, so it
        # fails like Claude's and Codex's: the add raises, a fail-closed removal reports it.
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: None)
        monkeypatch.setattr(mcp, "_oauth_http_client", lambda *args, **kwargs: None)
        path = tmp_path / "settings.json"
        path.write_text("{")
        monkeypatch.setattr(mcp.gemini, "GEMINI_SETTINGS_PATH", path)
        server = {"name": "github", "url": GH_URL, "clients": ["gemini"]}

        with pytest.raises(RuntimeError, match=rf"{re.escape(str(path))} is invalid"):
            mcp.apply_mcp_server_changes(
                [], [server], ["gemini"], WS, "p", batch_agents=frozenset({"gemini"})
            )
        with pytest.raises(RuntimeError, match=rf"Gemini CLI: .*{re.escape(str(path))} is invalid"):
            mcp._batch_remove_stale_servers({"gemini": {"github"}}, fail_closed=True)

        assert path.read_text() == "{"

    def test_config_only_genie_reports_its_own_servers(self, tmp_path, monkeypatch):
        # Genie's config is TOML like Codex's, so without its CLI the status must read Genie's
        # own file — not fall through to Codex's.
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: None)
        config = tmp_path / "genie-config.toml"
        monkeypatch.setattr(mcp.genie, "config_path", lambda: config)
        config.write_text('[mcp_servers.genie-own]\ncommand = "x"\n')

        assert mcp.query_live_mcp_status("genie") == {"genie-own": mcp.LIVE_UNKNOWN}

    def test_saved_client_without_cli_or_config_needs_explicit_selection(self, monkeypatch):
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: [])
        state = {"workspace": WS, "mcp_clients": ["codex"]}

        assert mcp.configured_mcp_clients(state, []) == []
        with pytest.raises(RuntimeError, match="No supported MCP clients are available"):
            mcp.setup_mcp_clients(state, "MCP servers", require_auth=False, purge_foreign=False)

        _, _, clients = mcp.setup_mcp_clients(
            state, "MCP servers", agents={"codex"}, require_auth=False, purge_foreign=False
        )
        assert clients == ["codex"]

    def test_explicit_agents_filter_does_not_warn_about_unrequested_tools(self, monkeypatch):
        warnings: list[str] = []
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex", "cursor"])
        monkeypatch.setattr(mcp, "print_warning", warnings.append)
        state = {"workspace": WS, "available_tools": ["claude", "codex"]}

        _, _, clients = mcp.setup_mcp_clients(
            state,
            "Add MCP Servers",
            agents={"cursor"},
            require_auth=False,
            purge_foreign=False,
        )

        assert clients == ["cursor"]
        assert warnings == []

    def test_inferred_scope_warns_only_for_uninstalled_configured_tools(self, monkeypatch):
        warnings: list[str] = []
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "copilot"])
        monkeypatch.setattr(mcp, "print_warning", warnings.append)
        state = {"workspace": WS, "available_tools": ["claude", "codex", "copilot"]}

        _, _, clients = mcp.setup_mcp_clients(
            state,
            "Add MCP Servers",
            agents={"claude"},
            require_auth=False,
            purge_foreign=False,
            warn_missing_clients=True,
        )

        assert clients == ["claude"]
        assert len(warnings) == 1
        assert "Codex" in warnings[0]
        assert "Copilot" not in warnings[0]


class TestAddCodexMcpServer:
    def test_registers_stdio_proxy_command(self, monkeypatch):
        calls: list[dict] = []

        def fake_run(args, **kwargs):
            calls.append({"args": args, "kwargs": kwargs})
            return MagicMock(returncode=0)

        monkeypatch.setattr(mcp.subprocess, "run", fake_run)

        mcp.add_codex_mcp_server("github", _proxy_argv())

        args = calls[0]["args"]
        assert args[:4] == ["codex", "mcp", "add", "github"]
        assert args[4] == "--"
        assert args[5:] == _proxy_argv()


_ADD_MCP_SERVER_HELPERS = {
    "claude": lambda: claude.add_claude_mcp_server("exa", _proxy_argv()),
    "claude-http": lambda: claude.add_claude_http_mcp_server("exa", GH_URL),
    "codex": lambda: mcp.add_codex_mcp_server("exa", _proxy_argv()),
    "gemini": lambda: mcp.add_gemini_mcp_server("exa", _proxy_argv()),
}


@pytest.mark.parametrize("add", _ADD_MCP_SERVER_HELPERS.values(), ids=_ADD_MCP_SERVER_HELPERS)
@pytest.mark.parametrize("stream", ["stderr", "stdout"])
def test_add_mcp_server_failure_includes_the_agent_cli_error(monkeypatch, add, stream):
    cli_error = "MCP server exa already exists in user config"

    def fail(args, **kwargs):
        output = {"stderr": "", "stdout": ""}
        output[stream] = f"\x1b[31mError: {cli_error}\x1b[0m\n"
        raise subprocess.CalledProcessError(
            1, args, output=output["stdout"], stderr=output["stderr"]
        )

    monkeypatch.setattr(mcp.subprocess, "run", fail)

    with pytest.raises(RuntimeError, match="Failed to add") as raised:
        add()

    assert cli_error in str(raised.value)
    assert "\x1b" not in str(raised.value)


@pytest.mark.parametrize("add", _ADD_MCP_SERVER_HELPERS.values(), ids=_ADD_MCP_SERVER_HELPERS)
def test_silent_add_mcp_server_failure_reports_the_exit_code(monkeypatch, add):
    def fail(args, **kwargs):
        raise subprocess.CalledProcessError(3, args, output="", stderr="\n")

    monkeypatch.setattr(mcp.subprocess, "run", fail)

    with pytest.raises(RuntimeError, match="Failed to add") as raised:
        add()

    assert "code 3" in str(raised.value)


_TIMEOUT_SECRET = "timeout-secret-sentinel"
_MCP_SERVER_CLI_HELPERS = {
    **_ADD_MCP_SERVER_HELPERS,
    "claude-add-json": lambda: claude.add_claude_mcp_server(
        "exa", {"command": "x", "env": {"API_KEY": _TIMEOUT_SECRET}}
    ),
    "claude-always-load": lambda: claude.add_claude_mcp_server(
        "exa", _proxy_argv(), always_load=True
    ),
    **{
        f"claude-remove-{scope}": lambda scope=scope: claude.remove_claude_mcp_server("exa", scope)
        for scope in mcp.MCP_CLEANUP_SCOPES
    },
    "codex-remove": lambda: mcp.remove_codex_mcp_server("exa"),
    "gemini-remove": lambda: mcp.remove_gemini_mcp_server("exa"),
}


@pytest.mark.parametrize("call", _MCP_SERVER_CLI_HELPERS.values(), ids=_MCP_SERVER_CLI_HELPERS)
def test_agent_cli_timeout_is_reported_as_an_error(monkeypatch, call):
    def hang(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(mcp.subprocess, "run", hang)

    with pytest.raises(RuntimeError, match="Timed out") as raised:
        call()

    assert "'exa'" in str(raised.value)
    assert "mcp-proxy" not in str(raised.value)
    assert GH_URL not in str(raised.value)
    assert _TIMEOUT_SECRET not in str(raised.value)


_MISSING_CLI_HELPERS = {
    "claude-add": _MCP_SERVER_CLI_HELPERS["claude"],
    "claude-add-json": _MCP_SERVER_CLI_HELPERS["claude-add-json"],
    "claude-http-add": _MCP_SERVER_CLI_HELPERS["claude-http"],
    "codex-add": _MCP_SERVER_CLI_HELPERS["codex"],
    "codex-remove": _MCP_SERVER_CLI_HELPERS["codex-remove"],
    "gemini-add": _MCP_SERVER_CLI_HELPERS["gemini"],
    "gemini-remove": _MCP_SERVER_CLI_HELPERS["gemini-remove"],
    **{
        f"claude-remove-{scope}": _MCP_SERVER_CLI_HELPERS[f"claude-remove-{scope}"]
        for scope in mcp.MCP_CLEANUP_SCOPES
    },
}


@pytest.mark.parametrize("call", _MISSING_CLI_HELPERS.values(), ids=_MISSING_CLI_HELPERS)
def test_missing_agent_cli_is_reported_as_an_error(monkeypatch, call):
    def missing(args, **kwargs):
        raise FileNotFoundError(args[0])

    monkeypatch.setattr(mcp.subprocess, "run", missing)
    # The helper's own which() check must classify the binary as missing, whatever the host.
    monkeypatch.setattr(mcp.shutil, "which", lambda _binary: None)

    with pytest.raises(RuntimeError, match="was not found") as raised:
        call()

    assert "'exa'" in str(raised.value)


def test_long_add_mcp_server_failure_output_is_bounded(monkeypatch):
    def fail(args, **kwargs):
        raise subprocess.CalledProcessError(1, args, output="", stderr="x" * 5000)

    monkeypatch.setattr(mcp.subprocess, "run", fail)

    with pytest.raises(RuntimeError, match="Failed to add") as raised:
        mcp.add_codex_mcp_server("exa", _proxy_argv())

    assert "xxxx" in str(raised.value)
    assert len(str(raised.value)) < 700


def test_add_mcp_server_failure_prefers_the_agent_cli_stderr(monkeypatch):
    def fail(args, **kwargs):
        raise subprocess.CalledProcessError(
            1, args, output="Adding server exa", stderr="Error: invalid server name"
        )

    monkeypatch.setattr(mcp.subprocess, "run", fail)

    with pytest.raises(RuntimeError, match="invalid server name") as raised:
        claude.add_claude_mcp_server("exa", _proxy_argv())

    assert "Adding server exa" not in str(raised.value)


class TestAddGeminiMcpServer:
    def test_registers_stdio_proxy_command(self, monkeypatch):
        calls: list[dict] = []

        def fake_run(args, **kwargs):
            calls.append({"args": args, "kwargs": kwargs})
            return MagicMock(returncode=0)

        monkeypatch.setattr(mcp.subprocess, "run", fake_run)

        mcp.add_gemini_mcp_server("github", _proxy_argv())

        call = calls[0]
        args = call["args"]
        assert args[:4] == ["gemini", "mcp", "add", "github"]
        # command + args, then the transport/scope flags.
        assert args[4 : 4 + len(_proxy_argv())] == _proxy_argv()
        assert args[-4:] == ["--type", "stdio", "--scope", "user"]
        # GEMINI_CLI_HOME must point at the launcher's home so `gemini mcp add`
        # writes the same settings.json the ucode session reads from.
        assert call["kwargs"]["env"]["GEMINI_CLI_HOME"] == str(mcp.gemini.GEMINI_HOME_DIR)


class TestCursorMcpClient:
    def test_cursor_registered_as_mcp_only_client(self):
        assert "cursor" in mcp.MCP_CLIENTS
        assert mcp.MCP_CLIENTS["cursor"]["binary"] == "cursor-agent"
        assert "cursor" in mcp.MCP_ONLY_CLIENTS

    def test_configure_dispatches_proxy_argv_to_cursor_writer(self, monkeypatch):
        calls: list[tuple[str, list[str]]] = []
        monkeypatch.setattr(
            mcp.cursor,
            "write_mcp_server_config",
            lambda name, argv: calls.append((name, argv)) or False,
        )

        removed_scopes = mcp.configure_client_mcp_server("cursor", "github", GH_URL, WS, "p")

        assert removed_scopes == []
        assert calls == [("github", _proxy_argv())]

    def test_configure_reports_user_scope_on_replace(self, monkeypatch):
        monkeypatch.setattr(mcp.cursor, "write_mcp_server_config", lambda name, argv: True)
        assert mcp.configure_client_mcp_server("cursor", "github", GH_URL, WS, "p") == [
            mcp.MCP_USER_SCOPE
        ]

    def test_remove_dispatches_to_cursor_remover(self, monkeypatch):
        calls: list[str] = []
        monkeypatch.setattr(
            mcp.cursor, "remove_mcp_server_config", lambda name: calls.append(name) or True
        )
        assert mcp.remove_client_mcp_server("cursor", "github-mcp") == [mcp.MCP_USER_SCOPE]
        assert calls == ["github-mcp"]

    def test_eligible_when_installed_even_without_configured_tools(self):
        # Cursor is MCP-only: it never appears in available_tools, so eligibility
        # rests on the binary being installed (MCP_ONLY_CLIENTS).
        clients = mcp.configured_mcp_clients({"available_tools": ["claude"]}, ["claude", "cursor"])
        assert "cursor" in clients

    def test_skipped_when_binary_not_installed(self):
        clients = mcp.configured_mcp_clients({"available_tools": ["claude"]}, ["claude"])
        assert "cursor" not in clients


class TestKiloMcpClient:
    def test_kilo_registered_in_mcp_clients(self):
        assert "kilo" in mcp.MCP_CLIENTS
        assert mcp.MCP_CLIENTS["kilo"]["binary"] == "kilo"
        assert mcp.MCP_CLIENTS["kilo"]["list_command"] == "kilo mcp list"

    def test_kilo_in_client_modules(self):
        assert mcp._MCP_CLIENT_MODULES["kilo"] is mcp.kilo

    def test_kilo_cli_env_pins_xdg_config_home(self):
        # `kilo mcp list` must read ug's isolated config dir, so the env ug runs it
        # with pins XDG_CONFIG_HOME to the same dir kilo.build_runtime_env uses.
        env = mcp._kilo_cli_env()
        assert env["XDG_CONFIG_HOME"] == str(mcp.kilo.KILO_XDG_CONFIG_HOME)

    def test_parses_kilo_tree_mcp_list_output(self):
        # Kilo prints `●  <glyph> <name> <status>` rows with indented `│` detail lines
        # (the proxy command, which must NOT be parsed as a server).
        output = (
            "┌  MCP Servers\n"
            "│\n"
            "●  ✗ system-ai-atlassian failed\n"
            "│      Failed to get tools\n"
            "│      /path/ug mcp-proxy --url https://ws/ai-gateway/.../system.ai.atlassian\n"
            "│\n"
            "●  ✓ system-ai-dbsql connected\n"
            "│      /path/ug mcp-proxy --url https://ws/ai-gateway/.../system.ai.dbsql\n"
            "└  2 server(s)\n"
        )
        assert mcp.parse_mcp_list_output("kilo", output) == {
            "system-ai-atlassian": mcp.LIVE_FAILED,
            "system-ai-dbsql": mcp.LIVE_CONNECTED,
        }

    def test_kilo_empty_listing_parses_to_no_servers(self):
        assert mcp.parse_mcp_list_output("kilo", "▲  No MCP servers configured") == {}

    def test_parses_antigravity_mcp_list_table(self):
        # Captured from agy 1.4.9: an upper-case header and an enabled/disabled state column.
        output = (
            "NAME  TYPE   STATUS    COMMAND/URL\n"
            "s1    stdio  disabled  /bin/echo x\n"
            "s2    stdio  enabled   /path/ug mcp-proxy --url https://ws/x\n"
        )
        assert mcp.parse_mcp_list_output("antigravity", output) == {
            "s1": mcp.LIVE_DISABLED,
            "s2": mcp.LIVE_ENABLED,
        }

    def test_antigravity_empty_listing_parses_to_no_servers(self):
        assert mcp.parse_mcp_list_output("antigravity", "No MCP servers configured.") == {}

    def test_antigravity_registers_stdio_proxy_in_its_mcp_config(self, monkeypatch):
        monkeypatch.setattr(
            mcp,
            "build_mcp_proxy_argv",
            lambda url, ws, profile, use_pat=False: ["/ug", "mcp-proxy", url],
        )

        mcp.configure_client_mcp_server(
            "antigravity", "system-ai-dbsql", "https://ws/sql", "https://ws"
        )

        servers = json.loads(mcp.antigravity.AGY_MCP_CONFIG_PATH.read_text())["mcpServers"]
        assert servers["system-ai-dbsql"] == {
            "command": "/ug",
            "args": ["mcp-proxy", "https://ws/sql"],
            "disabled": False,
        }
        assert mcp.remove_client_mcp_server("antigravity", "system-ai-dbsql") == ["user"]

    def test_run_mcp_list_passes_xdg_env_for_kilo(self, monkeypatch):
        # Regression: without the pinned XDG_CONFIG_HOME, `kilo mcp list` reads the
        # user's default ~/.config/kilo and reports ug's servers as missing.
        captured: dict = {}

        class _Result:
            stdout = ""
            stderr = ""

        def _fake_run(argv, **kwargs):
            captured["argv"] = argv
            captured["env"] = kwargs.get("env")
            return _Result()

        monkeypatch.setattr(mcp.subprocess_cross_os, "run", _fake_run)
        mcp._run_mcp_list("kilo")

        assert captured["argv"] == ["kilo", "mcp", "list"]
        assert captured["env"] is not None
        assert captured["env"]["XDG_CONFIG_HOME"] == str(mcp.kilo.KILO_XDG_CONFIG_HOME)

    def test_configure_dispatches_proxy_argv_to_kilo_writer(self, monkeypatch):
        calls: list[tuple[str, list[str]]] = []
        monkeypatch.setattr(
            mcp.kilo,
            "write_mcp_server_config",
            lambda name, argv: calls.append((name, argv)) or False,
        )

        removed_scopes = mcp.configure_client_mcp_server("kilo", "github", GH_URL, WS, "p")

        assert removed_scopes == []
        assert calls == [("github", _proxy_argv())]

    def test_configure_reports_user_scope_on_replace(self, monkeypatch):
        monkeypatch.setattr(mcp.kilo, "write_mcp_server_config", lambda name, argv: True)
        assert mcp.configure_client_mcp_server("kilo", "github", GH_URL, WS, "p") == [
            mcp.MCP_USER_SCOPE
        ]

    def test_remove_dispatches_to_kilo_remover(self, monkeypatch):
        calls: list[str] = []
        monkeypatch.setattr(
            mcp.kilo, "remove_mcp_server_config", lambda name: calls.append(name) or True
        )
        assert mcp.remove_client_mcp_server("kilo", "github-mcp") == [mcp.MCP_USER_SCOPE]
        assert calls == ["github-mcp"]

    def test_managed_entry_builds_via_kilo_module(self):
        argv = mcp.build_mcp_proxy_argv(GH_URL, WS, None, use_pat=False)
        assert mcp._managed_mcp_entry(
            "kilo", GH_URL, WS, None, use_pat=False, always_load=False, http_client=None
        ) == mcp.kilo.build_mcp_server_entry(argv)


class TestConfigureClientMcpServer:
    def test_claude_uses_pinned_client_when_cimd_is_advertised(self, monkeypatch):
        monkeypatch.setattr(mcp, "workspace_supports_cimd", lambda ws: True)
        monkeypatch.setattr(mcp, "oauth_client_available", lambda ws, client_id: True)
        assert mcp._oauth_http_client("claude", WS, use_pat=False) == mcp.CLAUDE_CODE_CIMD_CLIENT_ID
        monkeypatch.setattr(mcp, "workspace_supports_cimd", lambda ws: False)
        assert mcp._oauth_http_client("claude", WS, use_pat=False) is None

    def test_configures_copilot_with_proxy_argv(self, monkeypatch):
        calls: list[tuple[str, list[str]]] = []

        monkeypatch.setattr(
            mcp.copilot,
            "write_mcp_server_config",
            lambda name, argv: calls.append((name, argv)) or False,
        )

        removed_scopes = mcp.configure_client_mcp_server("copilot", "github", GH_URL, WS, "p")

        assert removed_scopes == []
        # Copilot receives the proxy argv, not a URL/bearer entry.
        assert calls == [("github", _proxy_argv())]

    def _capture_claude(self, monkeypatch, *, claude_code_available: bool):
        http_calls: list[tuple[str, str]] = []
        proxy_calls: list[tuple[str, list[str]]] = []
        # These tests exercise CLI registration; CI need not have Claude on PATH.
        monkeypatch.setattr(mcp, "_mcp_cli_available", lambda client: True)
        monkeypatch.setattr(mcp, "workspace_supports_cimd", lambda ws: claude_code_available)
        monkeypatch.setattr(
            mcp, "oauth_client_available", lambda ws, client_id: claude_code_available
        )
        monkeypatch.setattr(mcp, "get_databricks_token", lambda *a, **k: "token")
        monkeypatch.setattr(mcp, "mcp_service_needs_connection_login", lambda *a, **k: True)
        monkeypatch.setattr(claude, "remove_claude_mcp_server", lambda name, scope: False)
        monkeypatch.setattr(
            claude,
            "add_claude_http_mcp_server",
            lambda name, url, **kw: http_calls.append((name, url)),
        )
        monkeypatch.setattr(
            claude,
            "add_claude_mcp_server",
            lambda name, argv, scope=mcp.MCP_USER_SCOPE, **kw: proxy_calls.append((name, argv)),
        )
        return http_calls, proxy_calls

    def test_claude_aigw_service_registers_http_when_client_available(self, monkeypatch):
        http_calls, proxy_calls = self._capture_claude(monkeypatch, claude_code_available=True)
        mcp.configure_client_mcp_server("claude", "github", AIGW_MCP_URL, WS, "p")
        assert http_calls == [("github", AIGW_MCP_URL)]
        assert proxy_calls == []

    def test_claude_no_login_service_uses_proxy(self, monkeypatch):
        # A no-login mcp-service (e.g. web_search: no backing connection) must NOT get the native
        # HTTP+OAuth entry even when claude-code is available -- it uses the stdio proxy, so it is
        # never forced into a connection-login OAuth flow it can't complete (AIGTWY-4856).
        http_calls, proxy_calls = self._capture_claude(monkeypatch, claude_code_available=True)
        monkeypatch.setattr(mcp, "mcp_service_needs_connection_login", lambda *a, **k: False)
        url = f"{WS}/ai-gateway/mcp-services/system.ai.web_search"
        mcp.configure_client_mcp_server("claude", "web_search", url, WS, "p")
        assert http_calls == []
        assert len(proxy_calls) == 1

    def test_claude_aigw_service_falls_back_to_proxy_without_client(self, monkeypatch):
        http_calls, proxy_calls = self._capture_claude(monkeypatch, claude_code_available=False)
        mcp.configure_client_mcp_server("claude", "github", AIGW_MCP_URL, WS, "p")
        assert http_calls == []
        assert proxy_calls == [
            ("github", mcp.build_mcp_proxy_argv(AIGW_MCP_URL, WS, "p"))
        ]  # the stdio proxy uses the selected Databricks CLI profile

    def test_claude_non_aigw_url_keeps_proxy(self, monkeypatch):
        # External/genie/vector-search/functions MCPs have no per-user connection login.
        http_calls, proxy_calls = self._capture_claude(monkeypatch, claude_code_available=True)
        mcp.configure_client_mcp_server("claude", "github", GH_URL, WS, "p")
        assert http_calls == []
        assert len(proxy_calls) == 1

    def test_claude_aigw_service_with_pat_keeps_proxy(self, monkeypatch):
        # PAT auth has no interactive OAuth, so it can't use the HTTP login path.
        http_calls, proxy_calls = self._capture_claude(monkeypatch, claude_code_available=True)
        mcp.configure_client_mcp_server("claude", "github", AIGW_MCP_URL, WS, "p", use_pat=True)
        assert http_calls == []
        assert len(proxy_calls) == 1

    @pytest.mark.parametrize(
        ("client", "expected_id"),
        [
            ("codex", mcp.CODEX_CIMD_CLIENT_ID),
            ("cursor", mcp.CURSOR_CIMD_CLIENT_ID),
        ],
    )
    def test_codex_and_cursor_pin_native_cimd_for_connection_services(
        self, monkeypatch, client, expected_id
    ):
        monkeypatch.setattr(mcp, "workspace_supports_cimd", lambda ws: True)
        monkeypatch.setattr(mcp.cursor, "supports_cimd", lambda: True)
        monkeypatch.setattr(mcp, "oauth_client_available", lambda ws, client_id: True)
        monkeypatch.setattr(mcp, "get_databricks_token", lambda *a, **k: "token")
        monkeypatch.setattr(mcp, "mcp_service_needs_connection_login", lambda *a, **k: True)
        written = []
        monkeypatch.setattr(
            mcp.codex,
            "write_user_mcp_servers",
            lambda add, remove: written.append((add, remove)) or set(),
        )
        monkeypatch.setattr(
            mcp.cursor,
            "write_http_mcp_server_config",
            lambda name, url, client_id: written.append((name, url, client_id)) or False,
        )

        assert mcp._oauth_http_client(client, WS, use_pat=False) == expected_id
        mcp.configure_client_mcp_server(client, "github", AIGW_MCP_URL, WS, "p")
        if client == "codex":
            assert written == [
                (
                    {"github": mcp.codex.managed_mcp_http_entry(AIGW_MCP_URL, expected_id)},
                    {"github"},
                )
            ]
        else:
            assert written == [("github", AIGW_MCP_URL, expected_id)]

    @pytest.mark.parametrize("client", ["codex", "cursor"])
    def test_native_cimd_requires_workspace_support(self, monkeypatch, client):
        monkeypatch.setattr(mcp, "workspace_supports_cimd", lambda ws: False)
        monkeypatch.setattr(mcp.cursor, "supports_cimd", lambda: True)
        assert mcp._oauth_http_client(client, WS, use_pat=False) is None

    def test_old_cursor_uses_proxy(self, monkeypatch):
        monkeypatch.setattr(mcp, "workspace_supports_cimd", lambda ws: True)
        monkeypatch.setattr(mcp.cursor, "supports_cimd", lambda: False)
        assert mcp._oauth_http_client("cursor", WS, use_pat=False) is None

    @pytest.mark.parametrize("client", ["codex", "cursor"])
    def test_missing_published_client_uses_proxy(self, monkeypatch, client):
        monkeypatch.setattr(mcp, "workspace_supports_cimd", lambda ws: True)
        monkeypatch.setattr(mcp.cursor, "supports_cimd", lambda: True)
        monkeypatch.setattr(mcp, "oauth_client_available", lambda ws, client_id: False)
        assert mcp._oauth_http_client(client, WS, use_pat=False) is None

    def test_gemini_keeps_proxy(self, monkeypatch):
        proxy_calls: list[tuple[str, list[str]]] = []
        monkeypatch.setattr(mcp.shutil, "which", lambda _binary: "/usr/bin/gemini")
        monkeypatch.setattr(
            mcp, "add_gemini_mcp_server", lambda name, argv: proxy_calls.append((name, argv))
        )
        monkeypatch.setattr(mcp, "remove_gemini_mcp_server", lambda name: False)
        mcp.configure_client_mcp_server("gemini", "github", AIGW_MCP_URL, WS, "p")
        assert len(proxy_calls) == 1


class TestMcpPicker:
    def test_prompt_uses_scrolling_checkbox_selector(self, monkeypatch):
        checkbox_calls: list[dict] = []

        class FakePrompt:
            def ask(self):
                return [f"{mcp.MCP_ADD_PREFIX}external:github-mcp"]

        def fake_checkbox(*args, **kwargs):
            checkbox_calls.append({"args": args, "kwargs": kwargs})
            return FakePrompt()

        monkeypatch.setattr(mcp, "scrolling_checkbox", fake_checkbox)

        assert mcp.prompt_for_mcp_server_choices(["github-mcp"], [], [], []) == [
            f"{mcp.MCP_ADD_PREFIX}external:github-mcp"
        ]

        assert checkbox_calls
        choices = checkbox_calls[0]["kwargs"]["choices"]
        choice_text = [choice.title for choice in choices]
        assert "External connections" not in choice_text
        assert "Databricks managed services" not in choice_text
        assert "Custom servers" not in choice_text
        assert choice_text == ["Connection: github-mcp"]
        assert "Databricks SQL" not in choice_text
        assert "Built-in AI tools" not in choice_text
        assert checkbox_calls[0]["kwargs"]["instruction"] == (
            "(space toggle, ^A all, enter save, type filter, pgup/pgdn details)"
        )

    def test_prompt_returns_none_when_cancelled(self, monkeypatch):
        class FakePrompt:
            def ask(self):
                return None

        monkeypatch.setattr(mcp, "scrolling_checkbox", lambda *args, **kwargs: FakePrompt())

        assert mcp.prompt_for_mcp_server_choices(["github-mcp"], [], [], []) is None

    def test_picker_marks_configured_servers(self):
        choices = mcp.build_mcp_picker_choices(
            ["github-mcp"],
            [],
            [],
            [{"name": "github-mcp", "url": f"{WS}/api/2.0/mcp/external/github-mcp"}],
        )
        choices_by_title = {choice.title: choice for choice in choices}
        assert choices_by_title["Connection: github-mcp"].checked is True
        # Databricks SQL is not promoted as an up-front picker entry.
        assert "Databricks SQL" not in choices_by_title

    def test_additive_picker_hides_configured_servers(self):
        """In `ucode mcp add` an already-configured server has nothing to add, so it's hidden
        entirely — the picker lists only servers you can add."""
        choices = mcp.build_mcp_picker_choices(
            ["github-mcp", "slack-mcp"],
            [],
            [],
            [{"name": "github-mcp", "url": f"{WS}/api/2.0/mcp/external/github-mcp"}],
            additive=True,
        )
        choices_by_title = {choice.title: choice for choice in choices}
        # The already-configured server is gone; only the addable one remains.
        assert "Connection: github-mcp" not in choices_by_title
        assert choices_by_title["Connection: slack-mcp"].disabled is None

    def test_removal_picker_lists_configured_servers_with_their_clients(self, monkeypatch):
        checkbox_calls: list[dict] = []

        class FakePrompt:
            def ask(self):
                return ["system-ai-github"]

        def fake_checkbox(*args, **kwargs):
            checkbox_calls.append(kwargs)
            return FakePrompt()

        monkeypatch.setattr(mcp, "scrolling_checkbox", fake_checkbox)

        result = mcp._prompt_for_mcp_removal(
            [
                {"name": "system-ai-github", "url": f"{WS}/x", "clients": ["claude", "codex"]},
                {"name": "", "url": f"{WS}/y", "clients": ["claude"]},  # unnamed: skipped
            ]
        )

        assert result == ["system-ai-github"]
        choices = checkbox_calls[0]["choices"]
        # The unnamed server is skipped; the named one shows the tools it's on.
        assert [c.title for c in choices] == ["system-ai-github (Claude Code, Codex)"]
        assert [c.value for c in choices] == ["system-ai-github"]
        assert all(c.checked is False for c in choices)

    def test_picker_is_empty_when_nothing_discovered_or_configured(self):
        # Databricks SQL is no longer a hardcoded fallback entry, so with nothing to
        # show the picker is empty (the caller prints the "nothing selected" hint).
        assert mcp.build_mcp_picker_choices([], [], [], []) == []

    def test_picker_lists_discovered_genie_spaces(self):
        choices = mcp.build_mcp_picker_choices(
            ["github-mcp"],
            [
                {
                    "name": "databricks-genie-space-1",
                    "title": "First Space",
                    "url": f"{WS}/api/2.0/mcp/genie/space-1",
                }
            ],
            [],
            [],
        )

        choices_by_title = {choice.title: choice for choice in choices}
        assert choices_by_title["Genie: First Space"].value == (
            f"{mcp.MCP_ADD_PREFIX}genie-space:space-1"
        )

    def test_discovers_apps_as_mcp_servers(self):
        assert mcp.app_mcp_servers(
            [
                {
                    "name": "mcp-my-app",
                    "url": "https://mcp-my-app.example.databricksapps.com",
                },
                {
                    "name": "regular-app",
                    "url": "https://regular-app.example.databricksapps.com",
                },
                {"name": "missing-url"},
            ]
        ) == [
            {
                "name": "databricks-app-mcp-my-app",
                "title": "mcp-my-app",
                "url": "https://mcp-my-app.example.databricksapps.com/mcp",
            }
        ]

    def test_picker_lists_discovered_app_mcps(self):
        choices = mcp.build_mcp_picker_choices(
            ["github-mcp"],
            [],
            [
                {
                    "name": "databricks-app-mcp-my-app",
                    "title": "mcp-my-app",
                    "url": "https://mcp-my-app.example.databricksapps.com/mcp",
                }
            ],
            [],
        )

        choices_by_title = {choice.title: choice for choice in choices}
        assert choices_by_title["App: mcp-my-app"].value == f"{mcp.MCP_ADD_PREFIX}app:mcp-my-app"

    def test_picker_keeps_saved_legacy_servers_for_removal(self):
        choices = mcp.build_mcp_picker_choices(
            [],
            [],
            [],
            [
                {
                    "name": "databricks-vector-search-main-search-docs",
                    "url": f"{WS}/api/2.0/mcp/vector-search/main/search/docs",
                }
            ],
        )

        choices_by_title = {choice.title: choice for choice in choices}
        assert choices_by_title["databricks-vector-search-main-search-docs"].checked is True


def _patch_mcp_choices(monkeypatch, *values: str, categories: set[str] | None = None) -> None:
    # `categories` is accepted for backward compatibility with callers that used to widen the
    # (now-removed) source-selection step; it no longer affects anything since the picker searches
    # only MCP services.
    del categories
    monkeypatch.setattr(
        mcp,
        "prompt_for_mcp_server_choices",
        lambda *args, **kwargs: list(values),
    )
    # Stub the always-on discoveries so configure_mcp_command tests don't hit
    # real APIs. Individual tests override these after calling the helper.
    monkeypatch.setattr(
        mcp, "discover_mcp_service_names", lambda workspace, profile=None, **kwargs: []
    )
    monkeypatch.setattr(
        mcp,
        "discover_all_mcp_service_names",
        lambda workspace, profile=None, **kwargs: ([], None),
    )


class TestApplyMcpServerChanges:
    def _server(self, name, clients):
        return {"name": name, "url": f"{WS}/api/2.0/mcp/external/{name}", "clients": clients}

    def test_adds_across_clients_serial_within_client(self, monkeypatch):
        # Record (client, name) for every add. Each client's ops must stay in
        # order even though clients run concurrently.
        recorded: list[tuple[str, str]] = []
        lock = threading.Lock()

        def fake_configure(client, name, url, *a, **kw):
            with lock:
                recorded.append((client, name))
            return []

        monkeypatch.setattr(mcp, "configure_client_mcp_server", fake_configure)

        working = [
            self._server("a", ["claude", "codex"]),
            self._server("b", ["claude", "codex"]),
            self._server("c", ["claude", "codex"]),
        ]

        changed = mcp.apply_mcp_server_changes([], working, ["claude", "codex"], WS)

        assert changed is True
        # 3 servers x 2 clients = 6 operations.
        assert len(recorded) == 6
        # Within each client, the server order is preserved.
        assert [n for c, n in recorded if c == "claude"] == ["a", "b", "c"]
        assert [n for c, n in recorded if c == "codex"] == ["a", "b", "c"]

    def test_removes_servers_dropped_from_working_set(self, monkeypatch):
        removed: list[tuple[str, str]] = []
        monkeypatch.setattr(
            mcp,
            "remove_client_mcp_server",
            lambda client, name: removed.append((client, name)) or [],
        )
        monkeypatch.setattr(mcp, "configure_client_mcp_server", lambda *a, **k: [])

        original = [self._server("gone", ["claude"])]

        changed = mcp.apply_mcp_server_changes(original, [], ["claude"], WS)

        assert changed is True
        assert removed == [("claude", "gone")]

    def test_a_missing_client_cli_writes_its_mcp_config_directly(
        self, monkeypatch, tmp_path, capsys
    ):
        # Gemini, like Claude and Codex, reads its user MCP file directly: a machine without
        # the CLI — a provisioning run before the agents are installed — registers and removes
        # servers through the file writer, with no CLI, no skip, and nothing left to retry.
        from ucode.agents import gemini

        settings = tmp_path / "settings.json"
        monkeypatch.setattr(gemini, "GEMINI_SETTINGS_PATH", settings)
        monkeypatch.setattr(mcp.shutil, "which", lambda _binary: None)

        def missing_cli(args, **kwargs):
            raise FileNotFoundError(args[0])

        monkeypatch.setattr(mcp.subprocess_cross_os, "run", missing_cli)

        slack = self._server("slack", ["gemini"])
        changed = mcp.apply_mcp_server_changes([], [slack], ["gemini"], WS)

        assert changed is True
        entry = json.loads(settings.read_text(encoding="utf-8"))["mcpServers"]["slack"]
        assert entry["command"].endswith("ug")
        assert slack["url"] in entry["args"]
        out = " ".join(capsys.readouterr().out.split())
        assert "`gemini` was not found" not in out

        # A later run removes it the same way, with the CLI still missing.
        changed = mcp.apply_mcp_server_changes([slack], [], ["gemini"], WS)

        assert changed is True
        assert "slack" not in json.loads(settings.read_text(encoding="utf-8")).get("mcpServers", {})

    def test_an_unlaunchable_client_cli_blocks_instead_of_skipping(self, monkeypatch, tmp_path):
        # A CLI that resolves but cannot launch is a real failure: the run stops before any
        # state is saved, so the next run retries the registration instead of recording it.
        from ucode.agents import gemini

        settings = tmp_path / "settings.json"
        monkeypatch.setattr(gemini, "GEMINI_SETTINGS_PATH", settings)
        monkeypatch.setattr(mcp.shutil, "which", lambda _binary: "/usr/bin/gemini")

        def broken_launch(args, **kwargs):
            raise FileNotFoundError(args[0])

        monkeypatch.setattr(mcp.subprocess_cross_os, "run", broken_launch)

        with pytest.raises(RuntimeError, match="could not be launched") as raised:
            mcp.apply_mcp_server_changes([], [self._server("slack", ["gemini"])], ["gemini"], WS)

        assert "`gemini` was not found" not in str(raised.value)
        assert not settings.exists()

    def test_same_name_client_change_only_updates_selected_clients(self, monkeypatch):
        writes = {"claude": [], "codex": []}
        monkeypatch.setattr(mcp, "_oauth_http_client", lambda *args, **kwargs: None)
        for client in writes:
            monkeypatch.setattr(
                getattr(mcp, client),
                "write_user_mcp_servers",
                lambda adds, removes, c=client: writes[c].append((adds, removes)),
            )

        changed = mcp.apply_mcp_server_changes(
            [self._server("shared", ["claude", "codex"])],
            [self._server("shared", ["claude"])],
            ["claude", "codex"],
            WS,
            batch_agents=frozenset({"claude", "codex"}),
        )

        assert changed
        assert set(writes["claude"][0][0]) == {"shared"}
        assert writes["codex"] == [({}, {"shared"})]

    def test_no_ops_returns_false_without_spinner(self, monkeypatch):
        # Identical original/working, so nothing to do.
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda *a, **k: pytest.fail("should not configure"),
        )
        servers = [self._server("a", ["claude"])]

        assert mcp.apply_mcp_server_changes(servers, servers, ["claude"], WS) is False

    @pytest.mark.parametrize("client", ["codex", "cursor"])
    def test_repeated_add_migrates_existing_proxy_to_native_cimd(
        self, tmp_path, monkeypatch, client
    ):
        url = AIGW_MCP_URL
        name = "system-ai-github"
        if client == "codex":
            monkeypatch.setattr(mcp.codex, "user_mcp_config_path", lambda: tmp_path / "config.toml")
            mcp.codex.write_user_mcp_servers(
                {name: mcp.codex.managed_mcp_entry(mcp.build_mcp_proxy_argv(url, WS, "p"))},
                set(),
            )
        else:
            monkeypatch.setattr(mcp.cursor, "CURSOR_MCP_CONFIG_PATH", tmp_path / "mcp.json")
            monkeypatch.setattr(mcp.cursor, "supports_cimd", lambda: True)
            mcp.cursor.write_mcp_server_config(name, mcp.build_mcp_proxy_argv(url, WS, "p"))
        monkeypatch.setattr(mcp, "workspace_supports_cimd", lambda ws: True)
        monkeypatch.setattr(mcp, "oauth_client_available", lambda ws, client_id: True)
        monkeypatch.setattr(mcp, "get_databricks_token", lambda *a, **k: "token")
        monkeypatch.setattr(mcp, "mcp_service_needs_connection_login", lambda *a, **k: True)
        server = {"name": name, "url": url, "clients": [client]}

        assert mcp.apply_mcp_server_changes([server], [server], [client], WS, "p") is True
        expected_id = mcp.PINNED_CIMD_CLIENT_IDS[client]
        assert mcp._needs_native_cimd_rewrite(client, name, url, expected_id) is False
        assert mcp.apply_mcp_server_changes([server], [server], [client], WS, "p") is False

    def test_repeated_add_pins_existing_claude_http_client_id(self, tmp_path, monkeypatch):
        name = "system-ai-github"
        config_path = tmp_path / ".claude.json"
        config_path.write_text(
            json.dumps({"mcpServers": {name: {"type": "http", "url": AIGW_MCP_URL}}}),
            encoding="utf-8",
        )
        monkeypatch.setattr(mcp.claude, "claude_code_config_path", lambda: config_path)
        monkeypatch.setattr(mcp, "workspace_supports_cimd", lambda ws: True)
        monkeypatch.setattr(mcp, "oauth_client_available", lambda ws, client_id: True)
        monkeypatch.setattr(mcp, "get_databricks_token", lambda *a, **k: "token")
        monkeypatch.setattr(mcp, "mcp_service_needs_connection_login", lambda *a, **k: True)
        server = {"name": name, "url": AIGW_MCP_URL, "clients": ["claude"]}

        assert (
            mcp.apply_mcp_server_changes(
                [server], [server], ["claude"], WS, "p", batch_agents=frozenset({"claude"})
            )
            is True
        )
        entry = json.loads(config_path.read_text(encoding="utf-8"))["mcpServers"][name]
        assert entry == mcp.claude.managed_mcp_entry(AIGW_MCP_URL)
        assert (
            mcp.apply_mcp_server_changes(
                [server], [server], ["claude"], WS, "p", batch_agents=frozenset({"claude"})
            )
            is False
        )

    def test_batch_agents_collapse_to_one_write_each(self, monkeypatch):
        # With batch_agents, each listed agent (any client, not just claude/codex) gets ONE file
        # write for the whole diff instead of a subprocess/write per server; unlisted clients keep
        # the per-server path.
        writes: dict[str, list[tuple[dict, set]]] = {"claude": [], "codex": [], "gemini": []}
        per_server: list[tuple[str, str]] = []
        for agent_name in writes:
            monkeypatch.setattr(
                getattr(mcp, agent_name),
                "write_user_mcp_servers",
                lambda a, r, _n=agent_name: writes[_n].append((a, r)),
            )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda c, n, *a, **k: per_server.append((c, n)) or [],
        )
        working = [
            self._server("a", ["claude", "codex", "gemini", "cursor"]),
            self._server("b", ["claude", "codex", "gemini", "cursor"]),
        ]

        mcp.apply_mcp_server_changes(
            [],
            working,
            ["claude", "codex", "gemini", "cursor"],
            WS,
            batch_agents=frozenset({"claude", "codex", "gemini"}),
        )

        # One batched write per batched agent (claude/codex AND gemini), carrying both servers.
        for agent_name in writes:
            assert len(writes[agent_name]) == 1 and set(writes[agent_name][0][0]) == {"a", "b"}
        # cursor is not in batch_agents, so it keeps the per-server path.
        assert sorted(per_server) == [("cursor", "a"), ("cursor", "b")]

    def test_without_batch_agents_everything_stays_per_server(self, monkeypatch):
        monkeypatch.setattr(
            mcp.claude, "write_user_mcp_servers", lambda a, r: pytest.fail("must not batch")
        )
        per_server: list[tuple[str, str]] = []
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda c, n, *a, **k: per_server.append((c, n)) or [],
        )

        mcp.apply_mcp_server_changes([], [self._server("a", ["claude"])], ["claude"], WS)

        assert per_server == [("claude", "a")]

    def test_batch_uses_http_entry_when_oauth_available(self, monkeypatch):
        # Batch case with CIMD metadata: the connection-backed mcp-services URL
        # must resolve to Claude's native HTTP+OAuth entry, not the stdio proxy. This is the branch
        # the flat "oauth False" batch test never exercised.
        writes: list[tuple[dict, set]] = []
        monkeypatch.setattr(
            mcp.claude, "write_user_mcp_servers", lambda a, r: writes.append((a, r))
        )
        monkeypatch.setattr(mcp, "workspace_supports_cimd", lambda ws: True)
        monkeypatch.setattr(mcp, "oauth_client_available", lambda ws, client_id: True)
        monkeypatch.setattr(mcp, "get_databricks_token", lambda *a, **k: "token")
        monkeypatch.setattr(mcp, "mcp_service_needs_connection_login", lambda *a, **k: True)
        url = f"{WS}/ai-gateway/mcp-services/system.ai.github"
        working = [{"name": "system-ai-github", "url": url, "clients": ["claude"]}]

        mcp.apply_mcp_server_changes(
            [], working, ["claude"], WS, batch_agents=frozenset({"claude"})
        )

        add, _ = writes[0]
        assert add["system-ai-github"] == mcp.claude.managed_mcp_entry(url)
        assert add["system-ai-github"]["type"] == "http" and add["system-ai-github"]["url"] == url


class TestManagedMcpEntry:
    """`_managed_mcp_entry` builds the exact on-disk entry each agent's CLI/config would write.

    Locks in the Claude HTTP+OAuth and `alwaysLoad` shapes (verified against the real CLI) so a
    future CLI change that desyncs them fails a test instead of silently."""

    MCP_URL = f"{WS}/ai-gateway/mcp-services/system.ai.github"

    def _argv(self):
        return mcp.build_mcp_proxy_argv(self.MCP_URL, WS, None, use_pat=False)

    def test_claude_stdio_when_no_http_client(self):
        e = mcp._managed_mcp_entry(
            "claude", self.MCP_URL, WS, None, use_pat=False, always_load=False, http_client=None
        )
        assert e["type"] == "stdio"
        assert e == mcp.claude.user_stdio_mcp_entry(self._argv())

    def test_claude_http_when_http_client_and_mcp_services_url(self, monkeypatch):
        monkeypatch.setattr(mcp, "get_databricks_token", lambda *a, **k: "token")
        monkeypatch.setattr(mcp, "mcp_service_needs_connection_login", lambda *a, **k: True)
        e = mcp._managed_mcp_entry(
            "claude",
            self.MCP_URL,
            WS,
            None,
            use_pat=False,
            always_load=False,
            http_client=mcp.CLAUDE_CODE_CIMD_CLIENT_ID,
        )
        assert e == mcp.claude.managed_mcp_entry(self.MCP_URL)
        assert e["type"] == "http" and e["url"] == self.MCP_URL

    def test_claude_stdio_when_http_client_but_non_mcp_services_url(self):
        # http_client set, but a non-connection URL still uses the stdio proxy.
        url = f"{WS}/api/2.0/mcp/vector-search/main.docs"
        e = mcp._managed_mcp_entry(
            "claude",
            url,
            WS,
            None,
            use_pat=False,
            always_load=False,
            http_client=mcp.CLAUDE_CODE_CIMD_CLIENT_ID,
        )
        assert e["type"] == "stdio"

    def test_claude_stdio_when_no_login_mcp_service(self, monkeypatch):
        # A no-login mcp-service (web_search) uses the proxy even with an http_client, so it works
        # without a connection-login OAuth prompt (AIGTWY-4856).
        monkeypatch.setattr(mcp, "get_databricks_token", lambda *a, **k: "token")
        monkeypatch.setattr(mcp, "mcp_service_needs_connection_login", lambda *a, **k: False)
        url = f"{WS}/ai-gateway/mcp-services/system.ai.web_search"
        e = mcp._managed_mcp_entry(
            "claude",
            url,
            WS,
            None,
            use_pat=False,
            always_load=False,
            http_client=mcp.CLAUDE_CODE_CIMD_CLIENT_ID,
        )
        assert e["type"] == "stdio"

    def test_prefetched_login_result_preserves_native_and_proxy_entries(self, monkeypatch):
        monkeypatch.setattr(
            mcp,
            "mcp_service_needs_connection_login",
            lambda *a: pytest.fail("configure must reuse the prefetched result"),
        )
        for required, expected_type in ((True, "http"), (False, "stdio")):
            entry = mcp._managed_mcp_entry(
                "claude",
                self.MCP_URL,
                WS,
                None,
                use_pat=False,
                always_load=False,
                http_client=mcp.CLAUDE_CODE_CIMD_CLIENT_ID,
                login_required={self.MCP_URL: required},
            )
            assert entry["type"] == expected_type

    def test_claude_always_load_stdio_entry(self):
        e = mcp._managed_mcp_entry(
            "claude", self.MCP_URL, WS, None, use_pat=False, always_load=True, http_client=None
        )
        assert e.get("alwaysLoad") is True and e["type"] == "stdio"
        assert e == mcp.claude.user_stdio_mcp_entry(self._argv(), always_load=True)

    def test_other_agents_use_stdio_proxy_entry(self):
        argv = self._argv()
        assert mcp._managed_mcp_entry(
            "codex", self.MCP_URL, WS, None, use_pat=False, always_load=False, http_client=None
        ) == mcp.codex.managed_mcp_entry(argv)
        assert mcp._managed_mcp_entry(
            "gemini", self.MCP_URL, WS, None, use_pat=False, always_load=False, http_client=None
        ) == mcp.gemini.build_mcp_server_entry(argv)
        assert mcp._managed_mcp_entry(
            "opencode", self.MCP_URL, WS, None, use_pat=False, always_load=False, http_client=None
        ) == mcp.opencode.build_mcp_server_entry(argv)

    @pytest.mark.parametrize(
        ("client", "client_id"),
        [("codex", mcp.CODEX_CIMD_CLIENT_ID), ("cursor", mcp.CURSOR_CIMD_CLIENT_ID)],
    )
    def test_codex_and_cursor_batched_entries_use_native_cimd(self, monkeypatch, client, client_id):
        monkeypatch.setattr(mcp, "get_databricks_token", lambda *a, **k: "token")
        monkeypatch.setattr(mcp, "mcp_service_needs_connection_login", lambda *a, **k: True)
        entry = mcp._managed_mcp_entry(
            client, self.MCP_URL, WS, None, use_pat=False, always_load=False, http_client=client_id
        )
        expected = (
            mcp.codex.managed_mcp_http_entry(self.MCP_URL, client_id)
            if client == "codex"
            else mcp.cursor.build_http_mcp_server_entry(self.MCP_URL, client_id)
        )
        assert entry == expected

    def test_codex_os_managed_entry_uses_native_cimd(self, monkeypatch):
        monkeypatch.setattr(mcp, "workspace_supports_cimd", lambda ws: True)
        monkeypatch.setattr(mcp, "oauth_client_available", lambda ws, client_id: True)
        monkeypatch.setattr(mcp, "get_databricks_token", lambda *a, **k: "token")
        monkeypatch.setattr(mcp, "mcp_service_needs_connection_login", lambda *a, **k: True)
        servers = [{"name": "system-ai-github", "url": self.MCP_URL, "clients": ["codex"]}]
        assert mcp._agent_managed_file_entries("codex", servers, WS, None, False) == {
            "system-ai-github": mcp.codex.managed_mcp_http_entry(
                self.MCP_URL, mcp.CODEX_CIMD_CLIENT_ID
            )
        }


def test_managed_connection_login_lookup_is_bounded_and_deduplicated(monkeypatch):
    names = [f"system.ai.service{i}" for i in range(17)]
    urls = [mcp.build_mcp_service_url(WS, name) for name in names]
    servers = [{"url": url} for url in [*urls, urls[0], f"{WS}/api/2.0/mcp/sql"]]
    monkeypatch.setattr(mcp, "get_databricks_token", lambda *a: "token")
    calls: list[str] = []
    lock = threading.Lock()
    first_wave = threading.Barrier(4, timeout=5)
    active = peak = 0

    def lookup(workspace, token, name):
        nonlocal active, peak
        with lock:
            calls.append(name)
            active += 1
            peak = max(peak, active)
            first_four = len(calls) <= 4
        if first_four:
            first_wave.wait()
        with lock:
            active -= 1
        return name != names[0]

    monkeypatch.setattr(mcp, "mcp_service_needs_connection_login", lookup)
    results = mcp._managed_connection_login_requirements(
        servers, WS, "profile", {"claude": mcp.CLAUDE_CODE_CIMD_CLIENT_ID}
    )
    assert set(calls) == set(names)
    assert len(calls) == 17
    assert peak == 4
    assert results == {url: name != names[0] for url, name in zip(urls, names, strict=True)}


def test_managed_connection_login_lookup_skips_when_native_oauth_is_unavailable(monkeypatch):
    monkeypatch.setattr(
        mcp, "get_databricks_token", lambda *a: pytest.fail("no token fetch without CIMD")
    )
    assert (
        mcp._managed_connection_login_requirements(
            [{"url": mcp.build_mcp_service_url(WS, "system.ai.github")}],
            WS,
            "profile",
            {"claude": None},
        )
        == {}
    )


class TestApplySkillsMcpChanges:
    def _entry(self, by_client):
        return mcp._build_skills_entry(WS, by_client, list(by_client))

    def test_divergent_scopes_configure_each_client_in_one_batch(self, monkeypatch):
        configured: list[tuple[str, str, object]] = []
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: (
                configured.append((client, url, kw.get("always_load"))) or []
            ),
        )
        batches: list[list[str]] = []
        run = mcp._run_client_work
        monkeypatch.setattr(
            mcp, "_run_client_work", lambda work: batches.append(sorted(work)) or run(work)
        )

        working = self._entry({"claude": ["a.b"], "codex": ["c.d"]})
        changed = mcp.apply_skills_mcp_changes(None, working, ["claude", "codex"], WS)

        assert changed is True
        assert batches == [["claude", "codex"]]
        urls = {client: url for client, url, _ in configured}
        assert urls["claude"] == mcp.build_skills_mcp_url(WS, ["a.b"])
        assert urls["codex"] == mcp.build_skills_mcp_url(WS, ["c.d"])
        assert all(always_load is True for *_, always_load in configured)

    def test_skips_clients_whose_scope_is_unchanged(self, monkeypatch):
        configured: list[str] = []
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, *a, **kw: configured.append(client) or [],
        )
        original = self._entry({"claude": ["a.b"], "codex": ["c.d"]})
        working = self._entry({"claude": ["a.b"], "codex": ["c.d", "e.f"]})

        changed = mcp.apply_skills_mcp_changes(original, working, ["claude", "codex"], WS)

        assert changed is True
        assert configured == ["codex"]


class TestConfigureMcpCommand:
    def test_skips_existing_server_state_by_name(self, monkeypatch):
        saved_states: list[dict] = []
        monkeypatch.setattr(
            mcp,
            "load_state",
            lambda: {
                "workspace": WS,
                "available_tools": ["claude"],
                "mcp_servers": [
                    {
                        "name": "github",
                        "url": f"{WS}/old",
                        "client_id": "old-client-id",
                        "client_secret": "old-client-secret",
                    }
                ],
            },
        )
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(monkeypatch, "github")
        monkeypatch.setattr(claude, "remove_claude_mcp_server", lambda name, scope: False)
        monkeypatch.setattr(claude, "add_claude_mcp_server", lambda name, entry, scope: None)
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0

        assert saved_states == []

    def test_registers_discovered_external_server(self, monkeypatch):
        saved_states: list[dict] = []
        configured: list[tuple[str, str, str, dict]] = []

        monkeypatch.setattr(
            mcp,
            "load_state",
            lambda: {"workspace": WS, "available_tools": ALL_MCP_CLIENTS},
        )
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(
            mcp,
            "available_mcp_clients",
            lambda: ALL_MCP_CLIENTS,
        )
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(monkeypatch, f"{mcp.MCP_ADD_PREFIX}external:github-mcp")

        def fake_configure_client_mcp_server(client, name, url, *a, **kw):
            configured.append((client, name, url))
            return []

        monkeypatch.setattr(mcp, "configure_client_mcp_server", fake_configure_client_mcp_server)
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0

        assert sorted(configured) == sorted(
            [
                ("claude", "github-mcp", f"{WS}/api/2.0/mcp/external/github-mcp"),
                ("codex", "github-mcp", f"{WS}/api/2.0/mcp/external/github-mcp"),
                ("gemini", "github-mcp", f"{WS}/api/2.0/mcp/external/github-mcp"),
                ("opencode", "github-mcp", f"{WS}/api/2.0/mcp/external/github-mcp"),
                ("copilot", "github-mcp", f"{WS}/api/2.0/mcp/external/github-mcp"),
            ]
        )
        assert saved_states[-1]["mcp_servers"] == [
            {
                "name": "github-mcp",
                "url": f"{WS}/api/2.0/mcp/external/github-mcp",
                "auth": "proxy",
                "clients": ["claude", "codex", "gemini", "opencode", "copilot"],
            }
        ]

    def test_registers_discovered_genie_space_server(self, monkeypatch):
        saved_states: list[dict] = []
        configured: list[tuple[str, str, str, dict]] = []

        monkeypatch.setattr(mcp, "load_state", lambda: {**CLAUDE_STATE})
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(
            monkeypatch, f"{mcp.MCP_ADD_PREFIX}genie-space:space-123", categories={"genie"}
        )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0

        assert configured == [
            (
                "claude",
                "databricks-genie-space-123",
                f"{WS}/api/2.0/mcp/genie/space-123",
            )
        ]
        assert saved_states[-1]["mcp_servers"] == [
            {
                "name": "databricks-genie-space-123",
                "url": f"{WS}/api/2.0/mcp/genie/space-123",
                "auth": "proxy",
                "clients": ["claude"],
            }
        ]

    def test_registers_discovered_vector_search_server(self, monkeypatch):
        saved_states: list[dict] = []
        configured: list[tuple[str, str, str, dict]] = []

        monkeypatch.setattr(mcp, "load_state", lambda: {**CLAUDE_STATE})
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(
            monkeypatch,
            f"{mcp.MCP_ADD_PREFIX}{mcp.VECTOR_SEARCH_SELECTION_PREFIX}main.search",
            categories={"vector-search"},
        )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0

        assert configured == [
            (
                "claude",
                "databricks-vector-search-main-search",
                f"{WS}/api/2.0/mcp/vector-search/main/search",
            )
        ]
        assert saved_states[-1]["mcp_servers"] == [
            {
                "name": "databricks-vector-search-main-search",
                "url": f"{WS}/api/2.0/mcp/vector-search/main/search",
                "auth": "proxy",
                "clients": ["claude"],
            }
        ]

    def test_registers_discovered_uc_functions_server(self, monkeypatch):
        saved_states: list[dict] = []
        configured: list[tuple[str, str, str, dict]] = []

        monkeypatch.setattr(mcp, "load_state", lambda: {**CLAUDE_STATE})
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(
            monkeypatch,
            f"{mcp.MCP_ADD_PREFIX}{mcp.UC_FUNCTIONS_SELECTION_PREFIX}analytics.tools",
            categories={"uc-functions"},
        )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0

        assert configured == [
            (
                "claude",
                "databricks-functions-analytics-tools",
                f"{WS}/api/2.0/mcp/functions/analytics/tools",
            )
        ]
        assert saved_states[-1]["mcp_servers"] == [
            {
                "name": "databricks-functions-analytics-tools",
                "url": f"{WS}/api/2.0/mcp/functions/analytics/tools",
                "auth": "proxy",
                "clients": ["claude"],
            }
        ]

    def test_workspace_wide_walk_streams_services_into_picker(self, monkeypatch):
        """The workspace-wide walk no longer blocks the picker: it runs via the picker's
        background loader and streams each schema's services in as add-choices."""
        walk_calls: list[str] = []

        def fake_walk(
            workspace,
            profile=None,
            on_progress=None,
            on_services=None,
            cancel_event=None,
            metadata=None,
        ):
            walk_calls.append(workspace)
            if on_services is not None:
                on_services(["mycat.myschema.weather"])
            return ["mycat.myschema.weather"], None

        monkeypatch.setattr(mcp, "discover_all_mcp_service_names", fake_walk)

        loader = mcp._mcp_services_background_loader(WS, None, set(), additive=True)
        appended: list = []
        loader(appended.extend, threading.Event())

        assert walk_calls == [WS]
        assert [c.value for c in appended] == [
            f"{mcp.MCP_ADD_PREFIX}{mcp.MCP_SERVICE_SELECTION_PREFIX}mycat.myschema.weather"
        ]

    def test_workspace_wide_walk_shows_timeout_after_partial_results(self, monkeypatch):
        def fake_walk(workspace, profile=None, *, on_services, **kwargs):
            on_services(["main.tools.linear"])
            return ["main.tools.linear"], "deadline exceeded while listing MCP services"

        monkeypatch.setattr(mcp, "discover_all_mcp_service_names", fake_walk)
        appended: list = []
        message = mcp._mcp_services_background_loader(WS, None, set(), additive=True)(
            appended.extend, threading.Event()
        )

        assert [choice.value for choice in appended] == [
            f"{mcp.MCP_ADD_PREFIX}{mcp.MCP_SERVICE_SELECTION_PREFIX}main.tools.linear"
        ]
        assert message is not None
        assert "Timed out after 30s" in message
        assert "ug mcp add --names" in message

    def test_workspace_wide_walk_reports_incomplete_listing(self, monkeypatch):
        monkeypatch.setattr(
            mcp,
            "discover_all_mcp_service_names",
            lambda *args, **kwargs: ([], "HTTP 503 Service Unavailable"),
        )
        message = mcp._mcp_services_background_loader(WS, None, set(), additive=True)(
            lambda choices: None, threading.Event()
        )

        assert message is not None
        assert "Discovery stopped before the full list loaded" in message
        assert "ug mcp add --names" in message

    def test_mcp_service_choice_known_vs_unknown(self):
        # Unregistered -> an add-choice; already-registered -> a removable toggle in replace
        # mode, and read-only under `mcp add` since there is nothing to add.
        add = mcp._mcp_service_choice("mycat.sch.weather", set(), additive=False)
        assert (
            add.value == f"{mcp.MCP_ADD_PREFIX}{mcp.MCP_SERVICE_SELECTION_PREFIX}mycat.sch.weather"
        )
        toggle = mcp._mcp_service_choice("mycat.sch.weather", {"mycat-sch-weather"}, additive=False)
        assert toggle.value == "mycat-sch-weather" and toggle.checked
        readonly = mcp._mcp_service_choice(
            "mycat.sch.weather", {"mycat-sch-weather"}, additive=True
        )
        assert readonly.disabled == "Already configured"
        assert readonly.checked is False
        assert readonly.status == "✓ Configured"

    def test_skips_slow_walks_unless_source_selected(self, monkeypatch):
        """Vector Search and UC functions walk the workspace and are OFF by
        default on the search-sources screen, so their discovery must not run
        unless the user selects them. Genie is a fast default and may run."""
        called: list[str] = []

        monkeypatch.setattr(mcp, "load_state", lambda: {**CLAUDE_STATE})
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        # Default sources only (no vector-search / uc-functions). Set the
        # trackers AFTER `_patch_mcp_choices` since it stubs the same discoveries.
        _patch_mcp_choices(monkeypatch)

        def track(name):
            def _discover(workspace, profile=None, on_progress=None):
                called.append(name)
                return []

            return _discover

        monkeypatch.setattr(mcp, "save_state", lambda state: None)

        assert mcp.configure_mcp_command() == 0
        assert called == []

    def test_hints_when_no_selections_and_no_existing_servers(self, monkeypatch, capsys):
        saved_states: list[dict] = []

        monkeypatch.setattr(mcp, "load_state", lambda: {**CLAUDE_STATE})
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(monkeypatch)
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0

        output = capsys.readouterr().out
        assert "No MCP servers selected" in output
        assert "space to toggle" in output
        assert saved_states == []

    def test_preserves_skills_connection_and_hides_it_from_picker(self, monkeypatch):
        """The picker manages mcp-services only; a skills connection is kept out
        of the choices and never removed. Selecting an mcp-service saves both."""
        saved_states: list[dict] = []
        picker_servers: list[list[dict]] = []
        removed: list[tuple[str, str]] = []
        skills_entry = {
            "name": mcp.SKILLS_MCP_SERVER_NAME,
            "kind": mcp.SKILLS_MCP_KIND,
            "skill_locations": ["main.default"],
            "url": f"{WS}/ai-gateway/skills/?schema=main.default",
            "auth": "env:OAUTH_TOKEN",
            "clients": ["claude"],
        }

        monkeypatch.setattr(
            mcp, "load_state", lambda: {**CLAUDE_STATE, "mcp_servers": [skills_entry]}
        )
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        monkeypatch.setattr(
            mcp, "discover_mcp_service_names", lambda workspace, profile=None, **kwargs: []
        )
        monkeypatch.setattr(
            mcp,
            "prompt_for_mcp_server_choices",
            lambda ext, genie, app, servers, *a, **kw: (
                picker_servers.append(servers) or [f"{mcp.MCP_ADD_PREFIX}{mcp.SQL_MCP_VALUE}"]
            ),
        )
        monkeypatch.setattr(mcp, "configure_client_mcp_server", lambda *a, **kw: [])
        monkeypatch.setattr(
            mcp,
            "remove_client_mcp_server",
            lambda client, name: removed.append((client, name)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0

        assert picker_servers == [[]]
        assert removed == []
        assert skills_entry in saved_states[-1]["mcp_servers"]

    def test_drops_stale_foreign_workspace_mcp_entries(self, monkeypatch, capsys):
        saved_states: list[dict] = []
        writes: list[tuple[dict, set]] = []
        other_ws = "https://other-workspace.cloud.databricks.com"
        stale_entry = {
            "name": "databricks-genie-foreign",
            "url": f"{other_ws}/api/2.0/mcp/genie/foreign",
            "auth": "proxy",
            "clients": ["claude", "codex"],
        }
        kept_entry = {
            "name": "databricks-sql",
            "url": f"{WS}/api/2.0/mcp/sql",
            "auth": "proxy",
            "clients": ["claude"],
        }

        monkeypatch.setattr(
            mcp,
            "load_state",
            lambda: {
                "workspace": WS,
                "available_tools": ["claude"],
                "mcp_servers": [stale_entry, kept_entry],
            },
        )
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(monkeypatch, "databricks-sql")
        monkeypatch.setattr(
            mcp.claude, "write_user_mcp_servers", lambda a, r: writes.append((a, r))
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0

        output = capsys.readouterr().out
        assert "Dropping 1 stale MCP entry" in output
        assert "databricks-genie-foreign" in output
        # One batched user-scope removal for claude (codex is on the entry but isn't installed).
        assert writes == [({}, {"databricks-genie-foreign"})]
        assert saved_states, "expected sanitized state to be persisted"
        assert saved_states[0]["mcp_servers"] == [kept_entry]

    def test_removes_orphan_mcp_entries_from_other_workspace_buckets(self, monkeypatch, capsys):
        saved_states: list[dict] = []
        writes: list[tuple[dict, set]] = []
        other_ws = "https://other-workspace.cloud.databricks.com"
        current_entry = {
            "name": "databricks-sql",
            "url": f"{WS}/api/2.0/mcp/sql",
            "auth": "proxy",
            "clients": ["claude"],
        }
        orphan_entry = {
            "name": "orphan-mcp",
            "url": f"{other_ws}/api/2.0/mcp/external/orphan-mcp",
            "auth": "proxy",
            "clients": ["claude", "codex"],
        }

        monkeypatch.setattr(
            mcp,
            "load_state",
            lambda: {
                "workspace": WS,
                "available_tools": ["claude"],
                "mcp_servers": [current_entry],
            },
        )
        monkeypatch.setattr(
            mcp,
            "load_full_state",
            lambda: {
                "current_workspace": WS,
                "workspaces": {
                    WS: {"mcp_servers": [current_entry]},
                    other_ws: {"mcp_servers": [orphan_entry]},
                },
            },
        )
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(monkeypatch, "databricks-sql")
        # The batched writer reports the names it actually removed; the orphan was present.
        monkeypatch.setattr(
            mcp.claude,
            "write_user_mcp_servers",
            lambda a, r: (writes.append((a, r)), set(r))[1],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0

        output = capsys.readouterr().out
        assert "left over from previously-configured workspaces" in output
        assert "orphan-mcp" in output
        # One batched user-scope removal for claude (codex was on the entry but isn't installed).
        assert writes == [({}, {"orphan-mcp"})]

    def test_skips_orphan_warning_when_no_leftover_entries(self, monkeypatch, capsys):
        """No leftover entries tracked in other workspaces -> no removal and no warning. A prior
        switch clears the other buckets, so later same-workspace runs land here instead of
        re-purging (and re-printing) the same already-removed servers every time."""
        writes: list[tuple[dict, set]] = []
        other_ws = "https://other-workspace.cloud.databricks.com"

        monkeypatch.setattr(
            mcp,
            "load_state",
            lambda: {"workspace": WS, "available_tools": ["claude"]},
        )
        monkeypatch.setattr(
            mcp,
            "load_full_state",
            lambda: {
                "current_workspace": WS,
                "workspaces": {WS: {}, other_ws: {"mcp_servers": []}},
            },
        )
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(monkeypatch)
        monkeypatch.setattr(
            mcp.claude, "write_user_mcp_servers", lambda a, r: writes.append((a, r))
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: None)

        assert mcp.configure_mcp_command() == 0

        output = capsys.readouterr().out
        assert "left over from previously-configured workspaces" not in output
        assert writes == []

    def test_warns_when_app_selection_is_no_longer_discoverable(self, monkeypatch, capsys):
        saved_states: list[dict] = []
        configured: list[tuple[str, str, str, dict]] = []

        monkeypatch.setattr(mcp, "load_state", lambda: {**CLAUDE_STATE})
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(monkeypatch, f"{mcp.MCP_ADD_PREFIX}app:mcp-vanished")
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0

        output = capsys.readouterr().out
        assert "Skipped MCP selection `app:mcp-vanished`" in output
        assert "mcp-vanished" in output
        assert configured == []

    def test_warns_for_unrecognized_selection_prefix(self, monkeypatch, capsys):
        saved_states: list[dict] = []
        configured: list[tuple[str, str, str, dict]] = []

        monkeypatch.setattr(mcp, "load_state", lambda: {**CLAUDE_STATE})
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(monkeypatch, f"{mcp.MCP_ADD_PREFIX}bogus:value")
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0

        output = capsys.readouterr().out
        assert "Skipped MCP selection `bogus:value`" in output
        assert "unrecognized" in output
        assert configured == []

    def test_continues_when_mcp_service_discovery_fails(self, monkeypatch, capsys):
        # A failure discovering the fast `system.ai` list is best-effort: it's skipped with a
        # warning and configure still proceeds (the picker opens; the walk streams in behind it).
        saved_states: list[dict] = []
        configured: list[tuple[str, str, str, dict]] = []

        monkeypatch.setattr(mcp, "load_state", lambda: {**CLAUDE_STATE})
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        _patch_mcp_choices(monkeypatch, f"{mcp.MCP_ADD_PREFIX}managed:sql")
        # Override after _patch_mcp_choices (which also stubs this) so the failure sticks.
        monkeypatch.setattr(
            mcp,
            "discover_mcp_service_names",
            lambda workspace, profile=None, **kwargs: (_ for _ in ()).throw(
                RuntimeError("permission denied")
            ),
        )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0

        output = capsys.readouterr().out
        assert "Skipped MCP services" in output
        assert configured[0][1] == "databricks-sql"
        assert saved_states[-1]["mcp_servers"][0]["name"] == "databricks-sql"

    def test_forwards_profile_to_discovery(self, monkeypatch):
        saved_states: list[dict] = []
        seen_profiles: dict[str, str | None] = {}

        monkeypatch.setattr(
            mcp,
            "load_state",
            lambda: {**CLAUDE_STATE, "profile": "my-profile"},
        )
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])

        def fake_services(workspace, profile=None, **kwargs):
            seen_profiles["mcp-services"] = profile
            return []

        _patch_mcp_choices(monkeypatch)
        # Override after _patch_mcp_choices (which also stubs this) to capture the profile.
        monkeypatch.setattr(mcp, "discover_mcp_service_names", fake_services)
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0
        assert seen_profiles == {"mcp-services": "my-profile"}

    def test_configures_only_ucode_configured_clients(self, monkeypatch, capsys):
        saved_states: list[dict] = []
        configured: list[tuple[str, str, str, dict]] = []
        monkeypatch.setattr(
            mcp,
            "load_state",
            lambda: {"workspace": WS, "available_tools": ["claude", "codex"]},
        )
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ALL_MCP_CLIENTS)
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(monkeypatch, f"{mcp.MCP_ADD_PREFIX}managed:sql")
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0

        output = capsys.readouterr().out
        assert "Configuring for: Claude Code, Codex" in output
        assert [call[0] for call in configured] == ["claude", "codex"]
        assert saved_states[-1]["mcp_servers"] == [
            {
                "name": "databricks-sql",
                "url": f"{WS}/api/2.0/mcp/sql",
                "auth": "proxy",
                "clients": ["claude", "codex"],
            }
        ]

    def test_registers_databricks_sql_server(self, monkeypatch):
        saved_states: list[dict] = []
        configured: list[tuple[str, str, str, dict]] = []
        monkeypatch.setattr(mcp, "load_state", lambda: {**CLAUDE_STATE})
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(monkeypatch, f"{mcp.MCP_ADD_PREFIX}managed:sql")
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0

        assert configured == [
            (
                "claude",
                "databricks-sql",
                f"{WS}/api/2.0/mcp/sql",
            )
        ]
        assert saved_states[-1]["mcp_servers"] == [
            {
                "name": "databricks-sql",
                "url": f"{WS}/api/2.0/mcp/sql",
                "auth": "proxy",
                "clients": ["claude"],
            }
        ]

    def test_removes_saved_server(self, monkeypatch):
        state = {
            "workspace": WS,
            "available_tools": ["claude"],
            "mcp_servers": [
                {
                    "name": "github-mcp",
                    "url": f"{WS}/api/2.0/mcp/external/github-mcp",
                    "auth": "proxy",
                    "clients": ["claude"],
                }
            ],
        }
        saved_states: list[dict] = []
        removed: list[tuple[str, str]] = []

        monkeypatch.setattr(mcp, "load_state", lambda: state)
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(monkeypatch)
        monkeypatch.setattr(
            mcp,
            "remove_client_mcp_server",
            lambda client, name: removed.append((client, name)) or ["user"],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command() == 0

        assert removed == [("claude", "github-mcp")]
        assert saved_states[-1]["mcp_servers"] == []


def _stub_location_base(monkeypatch, state):
    """Shared scaffolding for --location tests: no installed agents missing,
    auth no-ops, no cross-workspace residue."""
    monkeypatch.setattr(mcp, "load_state", lambda: state)
    monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
    monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
    monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
    monkeypatch.setattr(mcp, "purge_cross_workspace_mcp_residue", lambda state, workspace: None)
    monkeypatch.setattr(mcp, "get_databricks_token", lambda workspace, profile=None: "token")


class TestConfigureMcpFromLocation:
    @pytest.mark.parametrize("scope", ["empty", "local", "project", "user", "invalid"])
    def test_initial_pat_selection_preserves_scope_cleanup(self, monkeypatch, tmp_path, scope):
        _stub_location_base(monkeypatch, {**CLAUDE_STATE, "use_pat": True})
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        workspace = tmp_path / "repo"
        workspace.mkdir()
        monkeypatch.chdir(workspace)
        path = tmp_path / ".claude.json"
        config = {"unrelated": True}
        if scope == "local":
            config["projects"] = {str(workspace): {"mcpServers": {"system-ai-example": {}}}}
        elif scope == "project":
            (tmp_path / ".mcp.json").write_text('{"mcpServers":{"system-ai-example":{}}}')
        elif scope == "user":
            config["mcpServers"] = {"existing": {}}
        path.write_text(json.dumps(config) if scope != "invalid" else "{")
        names = {"system.ai.example", "system.ai.other"}
        monkeypatch.setattr(
            mcp, "list_mcp_services", lambda workspace, token, parent: (sorted(names), None)
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: None)
        configured = []
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, *a, **kw: configured.append(name),
        )
        assert mcp.configure_mcp_command(services=names) == 0
        expected = {"system-ai-example", "system-ai-other"}
        if scope == "empty":
            saved = json.loads(path.read_text())
            assert saved["unrelated"] is True
            assert set(saved["mcpServers"]) == expected
            assert not configured
        else:
            assert set(configured) == expected

    def test_rejects_malformed_location(self, monkeypatch):
        _stub_location_base(monkeypatch, {**CLAUDE_STATE})
        monkeypatch.setattr(mcp, "list_mcp_services", lambda *a, **kw: ([], None))

        for bad in ("system", "system.ai.extra", ".ai", "system.", ""):
            try:
                mcp.configure_mcp_command(location=bad)
            except RuntimeError as exc:
                assert "--location" in str(exc)
            else:
                raise AssertionError(f"expected RuntimeError for `{bad}`")

    def test_invalid_location_raises_with_clear_message(self, monkeypatch):
        _stub_location_base(monkeypatch, {**CLAUDE_STATE})
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda workspace, token, parent: ([], "HTTP 404 Not Found: NOT_FOUND"),
        )
        try:
            mcp.configure_mcp_command(location="nope.nope")
        except RuntimeError as exc:
            assert "Invalid location" in str(exc)
            assert "nope.nope" in str(exc)
        else:
            raise AssertionError("expected RuntimeError")

    def test_other_listing_failure_surfaces_reason(self, monkeypatch):
        _stub_location_base(monkeypatch, {**CLAUDE_STATE})
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda workspace, token, parent: ([], "HTTP 500 Server Error"),
        )
        try:
            mcp.configure_mcp_command(location="system.ai")
        except RuntimeError as exc:
            assert "HTTP 500" in str(exc)
        else:
            raise AssertionError("expected RuntimeError")

    def test_rate_limited_raises_typed_error(self, monkeypatch):
        # A 429 raises the distinct McpServiceListingRateLimited (not a generic RuntimeError) so the
        # managed path can skip gracefully without breaking `ug configure`.
        _stub_location_base(monkeypatch, {**CLAUDE_STATE})
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda workspace, token, parent: ([], "HTTP 429 Too Many Requests"),
        )
        try:
            mcp.configure_mcp_command(location="system.ai")
        except mcp.McpServiceListingRateLimited as exc:
            assert "system.ai" in str(exc) and "429" in str(exc)
        else:
            raise AssertionError("expected McpServiceListingRateLimited")

    def test_registers_every_discovered_service(self, monkeypatch):
        saved_states: list[dict] = []
        configured: list[tuple[str, str, str, dict]] = []
        seen: dict[str, str] = {}
        picker_called: list[bool] = []
        _stub_location_base(monkeypatch, {**CLAUDE_STATE})

        def fake_list(workspace, token, parent):
            seen["parent"] = parent
            return ["system.ai.github", "system.ai.slack"], None

        monkeypatch.setattr(mcp, "list_mcp_services", fake_list)
        monkeypatch.setattr(
            mcp,
            "prompt_for_mcp_server_choices",
            lambda *a, **kw: picker_called.append(True) or [],
        )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command(location="system.ai") == 0

        assert seen == {"parent": "system.ai"}
        assert picker_called == []
        assert [c[1] for c in configured] == ["system-ai-github", "system-ai-slack"]
        assert configured[0][2] == f"{WS}/ai-gateway/mcp-services/system.ai.github"
        assert saved_states[-1]["mcp_servers"] == [
            {
                "name": "system-ai-github",
                "url": f"{WS}/ai-gateway/mcp-services/system.ai.github",
                "auth": "proxy",
                "clients": ["claude"],
            },
            {
                "name": "system-ai-slack",
                "url": f"{WS}/ai-gateway/mcp-services/system.ai.slack",
                "auth": "proxy",
                "clients": ["claude"],
            },
        ]

    def test_replaces_servers_outside_location(self, monkeypatch):
        saved_states: list[dict] = []
        configured: list[tuple[str, str, str, dict]] = []
        removed: list[tuple[str, str]] = []
        outside_entry = {
            "name": "databricks-sql",
            "url": f"{WS}/api/2.0/mcp/sql",
            "auth": "proxy",
            "clients": ["claude"],
        }
        _stub_location_base(
            monkeypatch,
            {**CLAUDE_STATE, "mcp_servers": [outside_entry]},
        )
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda workspace, token, parent: (["system.ai.github"], None),
        )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(
            mcp,
            "remove_client_mcp_server",
            lambda client, name: removed.append((client, name)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command(location="system.ai") == 0

        assert removed == [("claude", "databricks-sql")]
        assert [c[1] for c in configured] == ["system-ai-github"]
        assert saved_states[-1]["mcp_servers"] == [
            {
                "name": "system-ai-github",
                "url": f"{WS}/ai-gateway/mcp-services/system.ai.github",
                "auth": "proxy",
                "clients": ["claude"],
            },
        ]

    def test_preserves_skills_connection(self, monkeypatch):
        """A skills connection is owned by the `ug skills` commands, so a replace-mode
        `--location` run must leave it registered rather than treating it as a removal."""
        saved_states: list[dict] = []
        removed: list[tuple[str, str]] = []
        skills_entry = {
            "name": mcp.SKILLS_MCP_SERVER_NAME,
            "kind": mcp.SKILLS_MCP_KIND,
            "skill_locations": ["main.default"],
            "url": f"{WS}/ai-gateway/skills/?schema=main.default",
            "auth": "env:OAUTH_TOKEN",
            "clients": ["claude"],
        }
        _stub_location_base(
            monkeypatch,
            {**CLAUDE_STATE, "mcp_servers": [skills_entry]},
        )
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda workspace, token, parent: (["system.ai.github"], None),
        )
        monkeypatch.setattr(mcp, "configure_client_mcp_server", lambda *a, **kw: [])
        monkeypatch.setattr(
            mcp,
            "remove_client_mcp_server",
            lambda client, name: removed.append((client, name)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command(location="system.ai") == 0

        assert removed == []
        assert _find_skills(saved_states[-1]["mcp_servers"]) == [skills_entry]

    def test_existing_entry_gets_reconfigured_for_newly_added_clients(self, monkeypatch):
        """An entry registered before a second agent was configured should
        get registered for that agent on the next --location run."""
        saved_states: list[dict] = []
        configured: list[tuple[str, str, str, dict]] = []
        existing = {
            "name": "system-ai-github",
            "url": f"{WS}/ai-gateway/mcp-services/system.ai.github",
            "auth": "proxy",
            "clients": ["claude"],
        }
        _stub_location_base(
            monkeypatch,
            {
                "workspace": WS,
                "available_tools": ["claude", "codex"],
                "mcp_servers": [existing],
            },
        )
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda workspace, token, parent: (["system.ai.github"], None),
        )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command(location="system.ai") == 0

        assert [c[0] for c in configured] == ["claude", "codex"]
        assert saved_states[-1]["mcp_servers"] == [
            {
                "name": "system-ai-github",
                "url": f"{WS}/ai-gateway/mcp-services/system.ai.github",
                "auth": "proxy",
                "clients": ["claude", "codex"],
            }
        ]


class TestAddWarnsAboutBrokenConnections:
    """`ucode mcp add` still registers a service whose connection is broken, but says so."""

    def _run(self, monkeypatch, problems, *, existing=(), **kwargs):
        checked: list[str] = []
        registered: list[str] = []
        warnings: list[str] = []
        notes: list[str] = []
        saved: list[dict] = []

        def fake_problem(workspace, token, full_name):
            checked.append(full_name)
            return mcp.McpConnectionCheck(*problems.get(full_name, (None, None)))

        _stub_location_base(
            monkeypatch,
            {
                **CLAUDE_STATE,
                "mcp_servers": [
                    {
                        "name": name.replace(".", "-"),
                        "url": f"{WS}/ai-gateway/mcp-services/{name}",
                        "auth": "proxy",
                        "clients": ["claude"],
                    }
                    for name in existing
                ],
            },
        )
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda *a, **kw: (["main.tools.broken", "main.tools.linear"], None),
        )
        monkeypatch.setattr(mcp, "mcp_service_connection_problem", fake_problem)
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, *a, **kw: registered.append(name) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved.append(state.copy()))
        monkeypatch.setattr(mcp, "print_warning", warnings.append)
        monkeypatch.setattr(mcp, "print_note", notes.append)

        assert mcp.add_mcp_command(**kwargs) == 0
        return checked, registered, warnings, notes, saved

    def test_warns_for_broken_connection_and_still_registers(self, monkeypatch):
        checked, registered, warnings, _notes, saved = self._run(
            monkeypatch,
            {"main.tools.broken": ("its connection was deleted", None)},
            location="main.tools",
        )

        assert sorted(checked) == ["main.tools.broken", "main.tools.linear"]
        assert sorted(registered) == ["main-tools-broken", "main-tools-linear"]
        assert [s["name"] for s in saved[-1]["mcp_servers"]] == [
            "main-tools-broken",
            "main-tools-linear",
        ]
        assert len(warnings) == 1
        assert "main.tools.broken" in warnings[0] and "deleted" in warnings[0]

    def test_names_selection_checks_only_the_named_service(self, monkeypatch):
        checked, registered, warnings, _notes, _saved = self._run(
            monkeypatch,
            {"main.tools.broken": ("its connection is FAILED", None)},
            services={"main.tools.broken"},
        )

        assert checked == ["main.tools.broken"]
        assert registered == ["main-tools-broken"]
        assert len(warnings) == 1 and "FAILED" in warnings[0]

    def test_healthy_connections_print_no_warning(self, monkeypatch):
        checked, registered, warnings, notes, _saved = self._run(
            monkeypatch, {}, location="main.tools"
        )

        assert sorted(checked) == ["main.tools.broken", "main.tools.linear"]
        assert sorted(registered) == ["main-tools-broken", "main-tools-linear"]
        assert warnings == []
        assert not any("connection status" in note for note in notes)

    def test_already_registered_services_are_not_rechecked(self, monkeypatch):
        checked, _registered, warnings, _notes, _saved = self._run(
            monkeypatch,
            {"main.tools.broken": ("its connection was deleted", None)},
            existing=("main.tools.broken",),
            location="main.tools",
        )

        assert checked == ["main.tools.linear"]
        assert warnings == []

    @pytest.mark.parametrize("append", [True, False])
    def test_picker_checks_only_newly_selected_services(self, monkeypatch, append):
        checked: list[str] = []
        warnings: list[str] = []
        saved: list[dict] = []
        existing = {
            "name": "system-ai-github",
            "url": f"{WS}/ai-gateway/mcp-services/system.ai.github",
            "auth": "proxy",
            "clients": ["claude"],
        }
        _stub_location_base(monkeypatch, {**CLAUDE_STATE, "mcp_servers": [existing]})
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(
            monkeypatch,
            "system-ai-github",
            f"{mcp.MCP_ADD_PREFIX}{mcp.MCP_SERVICE_SELECTION_PREFIX}main.tools.broken",
        )

        def fake_problem(workspace, token, full_name):
            checked.append(full_name)
            return mcp.McpConnectionCheck("its connection was deleted", None)

        monkeypatch.setattr(mcp, "mcp_service_connection_problem", fake_problem)
        monkeypatch.setattr(mcp, "configure_client_mcp_server", lambda *a, **kw: [])
        monkeypatch.setattr(mcp, "remove_client_mcp_server", lambda *a, **kw: [])
        monkeypatch.setattr(mcp, "save_state", lambda state: saved.append(state.copy()))
        monkeypatch.setattr(mcp, "print_warning", warnings.append)

        assert mcp.configure_mcp_command(append=append) == 0

        assert checked == ["main.tools.broken"]
        assert {s["name"] for s in saved[-1]["mcp_servers"]} == {
            "system-ai-github",
            "main-tools-broken",
        }
        assert len(warnings) == 1 and "main.tools.broken" in warnings[0]

    def test_token_failure_still_registers_with_a_note(self, monkeypatch):
        checked: list[str] = []
        notes: list[str] = []
        saved: list[dict] = []
        _stub_location_base(monkeypatch, {**CLAUDE_STATE, "mcp_servers": []})
        monkeypatch.setattr(mcp, "discover_app_mcp_servers", lambda workspace, profile=None: [])
        _patch_mcp_choices(
            monkeypatch,
            f"{mcp.MCP_ADD_PREFIX}{mcp.MCP_SERVICE_SELECTION_PREFIX}main.tools.linear",
        )

        def no_token(workspace, profile=None):
            raise RuntimeError("not logged in")

        monkeypatch.setattr(mcp, "get_databricks_token", no_token)
        monkeypatch.setattr(
            mcp,
            "mcp_service_connection_problem",
            lambda workspace, token, name: (
                checked.append(name) or mcp.McpConnectionCheck(None, None)
            ),
        )
        monkeypatch.setattr(mcp, "configure_client_mcp_server", lambda *a, **kw: [])
        monkeypatch.setattr(mcp, "save_state", lambda state: saved.append(state.copy()))
        monkeypatch.setattr(mcp, "print_note", notes.append)

        assert mcp.configure_mcp_command(append=True) == 0

        assert checked == []
        assert [s["name"] for s in saved[-1]["mcp_servers"]] == ["main-tools-linear"]
        assert any("connection status" in note and "main.tools.linear" in note for note in notes)

    def test_status_lookup_failure_still_registers(self, monkeypatch):
        checked, registered, warnings, notes, _saved = self._run(
            monkeypatch,
            {"main.tools.broken": (None, "HTTP 500 Server Error")},
            location="main.tools",
        )

        assert sorted(checked) == ["main.tools.broken", "main.tools.linear"]
        assert sorted(registered) == ["main-tools-broken", "main-tools-linear"]
        assert warnings == []
        assert any("connection status" in note and "main.tools.broken" in note for note in notes)


class TestAddMcpCommand:
    """`ucode mcp add` (append) registers new servers without removing existing ones."""

    def test_add_uses_original_server_name(self, monkeypatch):
        saved: list[dict] = []
        registered: list[str] = []
        _stub_location_base(monkeypatch, {**CLAUDE_STATE, "mcp_servers": []})
        monkeypatch.setattr(mcp, "list_mcp_services", lambda *a, **kw: (["system.ai.github"], None))
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, *a, **kw: registered.append(name) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved.append(state.copy()))

        assert mcp.add_mcp_command(location="system.ai", agents={"claude"}) == 0
        expected = "system-ai-github"
        assert registered == [expected]
        assert saved[-1]["mcp_servers"][0]["name"] == expected

    def test_keeps_servers_outside_location(self, monkeypatch):
        """Unlike a replace-mode `--location` run, `mcp add --location` preserves any
        server outside the location instead of removing it."""
        saved_states: list[dict] = []
        configured: list[tuple[str, str, str]] = []
        removed: list[tuple[str, str]] = []
        outside_entry = {
            "name": "databricks-sql",
            "url": f"{WS}/api/2.0/mcp/sql",
            "auth": "proxy",
            "clients": ["claude"],
        }
        _stub_location_base(
            monkeypatch,
            {**CLAUDE_STATE, "mcp_servers": [outside_entry]},
        )
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda workspace, token, parent: (["system.ai.github"], None),
        )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(
            mcp,
            "remove_client_mcp_server",
            lambda client, name: removed.append((client, name)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.add_mcp_command(location="system.ai") == 0

        # Nothing is removed; the new service is added and the outside one kept.
        assert removed == []
        assert [c[1] for c in configured] == ["system-ai-github"]
        assert saved_states[-1]["mcp_servers"] == [
            {
                "name": "system-ai-github",
                "url": f"{WS}/ai-gateway/mcp-services/system.ai.github",
                "auth": "proxy",
                "clients": ["claude"],
            },
            outside_entry,
        ]

    def test_services_subset_keeps_others_in_location(self, monkeypatch):
        """`mcp add --names` registers the named subset while leaving other
        already-registered services in the same schema untouched."""
        saved_states: list[dict] = []
        removed: list[tuple[str, str]] = []
        existing = {
            "name": "system-ai-slack",
            "url": f"{WS}/ai-gateway/mcp-services/system.ai.slack",
            "auth": "proxy",
            "clients": ["claude"],
        }
        _stub_location_base(
            monkeypatch,
            {**CLAUDE_STATE, "mcp_servers": [existing]},
        )
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda workspace, token, parent: (["system.ai.github", "system.ai.slack"], None),
        )
        monkeypatch.setattr(mcp, "configure_client_mcp_server", lambda *a, **kw: [])
        monkeypatch.setattr(
            mcp,
            "remove_client_mcp_server",
            lambda client, name: removed.append((client, name)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.add_mcp_command(location="system.ai", services={"github"}) == 0

        assert removed == []
        names = [s["name"] for s in saved_states[-1]["mcp_servers"]]
        assert names == ["system-ai-github", "system-ai-slack"]

    def test_empty_services_is_a_noop(self, monkeypatch):
        """`mcp add --names ""` has nothing to add, so it's a no-op that never
        reaches configuration (and doesn't need --location the way a subset does)."""
        called: list[bool] = []
        monkeypatch.setattr(mcp, "load_state", lambda: called.append(True) or {})

        assert mcp.add_mcp_command(services=set()) == 0
        assert called == []

    def test_agents_scopes_registration_to_named_agent(self, monkeypatch):
        """With two agents configured, `agents={"claude"}` registers the server for
        claude only and records only claude on the saved entry."""
        saved_states: list[dict] = []
        configured: list[tuple[str, str]] = []
        _stub_location_base(
            monkeypatch,
            {"workspace": WS, "available_tools": ["claude", "codex"], "mcp_servers": []},
        )
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(
            mcp, "list_mcp_services", lambda workspace, token, parent: (["system.ai.github"], None)
        )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.add_mcp_command(location="system.ai", agents={"claude"}) == 0

        assert configured == [("claude", "system-ai-github")]
        assert saved_states[-1]["mcp_servers"][0]["clients"] == ["claude"]

    EXA_URL = f"{WS}/ai-gateway/mcp-services/system.ai.exa"

    def _exa(self, clients):
        return {"name": "system-ai-exa", "url": self.EXA_URL, "auth": "proxy", "clients": clients}

    def _config_only_agents(self, monkeypatch, tmp_path, state, clients):
        """Agents without their CLIs on PATH, so registration writes the real user config under
        `CODEX_HOME` / `CLAUDE_CONFIG_DIR` in ``tmp_path``; the proxy (not native OAuth) is used."""
        _stub_location_base(monkeypatch, state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: list(clients))
        monkeypatch.setattr(
            mcp.shutil, "which", lambda binary: None if binary in clients else f"/tools/{binary}"
        )
        monkeypatch.setattr(mcp, "_oauth_http_client", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "save_state", lambda saved: None)
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
        (tmp_path / "codex-home").mkdir()
        (tmp_path / "claude-home").mkdir()
        monkeypatch.setattr(
            mcp, "list_mcp_services", lambda *a, **kw: (["system.ai.exa", "system.ai.slack"], None)
        )

    def _codex_servers(self) -> dict:
        import tomllib

        return tomllib.loads(mcp.codex.user_mcp_config_path().read_text()).get("mcp_servers", {})

    def test_explicit_readd_restores_missing_codex_entry(self, tmp_path, monkeypatch):
        """Something outside ug rewrote Codex's config without ug's server while ug state still
        lists it; re-running `ug mcp add` for that server puts the entry back."""
        self._config_only_agents(
            monkeypatch,
            tmp_path,
            {"workspace": WS, "available_tools": ["codex"], "mcp_servers": [self._exa(["codex"])]},
            ["codex"],
        )
        config = mcp.codex.user_mcp_config_path()
        config.write_text('model_provider = "databricks"\n')

        assert mcp.add_mcp_command(location="system.ai", services={"exa"}, agents={"codex"}) == 0

        argv = mcp.build_mcp_proxy_argv(self.EXA_URL, WS, None)
        assert self._codex_servers()["system-ai-exa"]["command"] == argv[0]
        assert self._codex_servers()["system-ai-exa"]["args"] == argv[1:]
        assert 'model_provider = "databricks"' in config.read_text()

    def test_explicit_readd_replaces_stale_claude_command(self, tmp_path, monkeypatch):
        """An entry that points at a removed ug executable is rewritten to the current one."""
        self._config_only_agents(
            monkeypatch,
            tmp_path,
            {
                "workspace": WS,
                "available_tools": ["claude"],
                "mcp_servers": [self._exa(["claude"])],
            },
            ["claude"],
        )
        config = claude.claude_code_config_path()
        stale = {"type": "stdio", "command": "/removed/venv/bin/ug", "args": ["mcp-proxy"]}
        mine = {"type": "stdio", "command": "my-tool", "args": []}
        config.write_text(json.dumps({"mcpServers": {"system-ai-exa": stale, "mine": mine}}))

        assert mcp.add_mcp_command(location="system.ai", services={"exa"}) == 0

        servers = json.loads(config.read_text())["mcpServers"]
        argv = mcp.build_mcp_proxy_argv(self.EXA_URL, WS, None)
        assert servers["system-ai-exa"] == claude.user_stdio_mcp_entry(argv)
        assert servers["mine"] == mine

    def test_explicit_readd_only_reapplies_selected_names_and_agents(self, monkeypatch):
        slack = {
            "name": "system-ai-slack",
            "url": f"{WS}/ai-gateway/mcp-services/system.ai.slack",
            "auth": "proxy",
            "clients": ["claude", "codex"],
        }
        skills = {
            "name": mcp.SKILLS_MCP_SERVER_NAME,
            "kind": mcp.SKILLS_MCP_KIND,
            "url": f"{WS}/ai-gateway/skills/?schema=main.default",
            "auth": "env:OAUTH_TOKEN",
            "clients": ["claude", "codex"],
        }
        state = {
            "workspace": WS,
            "available_tools": ["claude", "codex"],
            "mcp_servers": [self._exa(["claude", "codex"]), slack, skills],
        }
        _stub_location_base(monkeypatch, state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(
            mcp, "list_mcp_services", lambda *a, **kw: (["system.ai.exa", "system.ai.slack"], None)
        )
        configured: list[tuple[str, str]] = []
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, *a, **kw: configured.append((client, name)) or [],
        )
        monkeypatch.setattr(
            mcp, "remove_client_mcp_server", lambda *a, **kw: pytest.fail("removed a server")
        )
        monkeypatch.setattr(mcp, "save_state", lambda saved: None)

        assert mcp.add_mcp_command(location="system.ai", services={"exa"}, agents={"codex"}) == 0

        assert configured == [("codex", "system-ai-exa")]

    def test_v2_explicit_readd_repairs_existing_registration(self, monkeypatch):
        url = f"{WS}/api/2.0/mcp/functions/main/tools"
        saved = {"name": "main-tools", "url": url, "auth": "proxy", "clients": ["claude"]}
        _stub_location_base(monkeypatch, {**CLAUDE_STATE, "mcp_servers": [saved]})
        monkeypatch.setattr(mcp, "_resolve_mcp_selection", lambda *a, **kw: ("main-tools", url))
        configured: list[tuple[str, str]] = []
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, *a, **kw: configured.append((client, name)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda saved_state: None)

        assert mcp.add_mcp_command(services={"uc-functions:main.tools"}) == 0

        assert configured == [("claude", "main-tools")]

    def test_explicit_readd_keeps_managed_entries_excluded(self, monkeypatch):
        _stub_location_base(monkeypatch, {**CLAUDE_STATE, "mcp_servers": [self._exa(["claude"])]})
        monkeypatch.setattr(mcp, "list_mcp_services", lambda *a, **kw: (["system.ai.exa"], None))
        monkeypatch.setattr(
            mcp, "managed_mcp_server_names", lambda state, clients: {"system-ai-exa"}
        )
        monkeypatch.setattr(
            mcp, "configure_client_mcp_server", lambda *a, **kw: pytest.fail("reapplied")
        )
        monkeypatch.setattr(mcp, "save_state", lambda saved: None)

        assert mcp.add_mcp_command(location="system.ai", services={"exa"}) == 0

    def test_explicit_readd_registration_failure_propagates(self, monkeypatch):
        _stub_location_base(monkeypatch, {**CLAUDE_STATE, "mcp_servers": [self._exa(["claude"])]})
        monkeypatch.setattr(mcp, "list_mcp_services", lambda *a, **kw: (["system.ai.exa"], None))

        def fail(*a, **kw):
            raise RuntimeError("claude mcp add failed")

        monkeypatch.setattr(mcp, "configure_client_mcp_server", fail)
        saved: list[dict] = []
        monkeypatch.setattr(mcp, "save_state", lambda state: saved.append(state))

        with pytest.raises(RuntimeError, match="claude mcp add failed"):
            mcp.add_mcp_command(location="system.ai", services={"exa"})
        assert saved == []

    def test_replace_mode_configure_still_skips_unchanged_servers(self, monkeypatch):
        """Only an explicit additive `mcp add` re-applies; configure keeps its no-op shortcut."""
        _stub_location_base(monkeypatch, {**CLAUDE_STATE, "mcp_servers": [self._exa(["claude"])]})
        monkeypatch.setattr(mcp, "list_mcp_services", lambda *a, **kw: (["system.ai.exa"], None))
        monkeypatch.setattr(
            mcp, "configure_client_mcp_server", lambda *a, **kw: pytest.fail("reapplied")
        )
        monkeypatch.setattr(mcp, "save_state", lambda saved: pytest.fail("saved"))

        assert mcp.configure_mcp_command(location="system.ai") == 0

    def test_agents_not_configured_raises(self, monkeypatch):
        """`--agents` naming an agent that isn't configured for MCP is a clear error
        (the CLI sets agents up first, so this guards the library entry point)."""
        _stub_location_base(monkeypatch, {**CLAUDE_STATE, "mcp_servers": []})
        monkeypatch.setattr(
            mcp, "list_mcp_services", lambda workspace, token, parent: (["system.ai.github"], None)
        )
        try:
            mcp.add_mcp_command(location="system.ai", agents={"gemini"})
        except RuntimeError as exc:
            assert "gemini" in str(exc)
            assert "not configured" in str(exc)
        else:
            raise AssertionError("expected RuntimeError for an unconfigured agent")


class TestRemoveMcpCommand:
    """`ucode mcp remove` interactively unregisters configured MCP servers."""

    GITHUB = {
        "name": "system-ai-github",
        "url": f"{WS}/ai-gateway/mcp-services/system.ai.github",
        "auth": "proxy",
        "clients": ["claude"],
    }
    SQL = {
        "name": "databricks-sql",
        "url": f"{WS}/api/2.0/mcp/sql",
        "auth": "proxy",
        "clients": ["claude"],
    }

    def test_removes_only_selected_servers(self, monkeypatch):
        saved_states: list[dict] = []
        removed: list[tuple[str, str]] = []
        _stub_location_base(
            monkeypatch,
            {**CLAUDE_STATE, "mcp_servers": [self.GITHUB, self.SQL]},
        )
        monkeypatch.setattr(mcp, "_prompt_for_mcp_removal", lambda servers: ["system-ai-github"])
        monkeypatch.setattr(
            mcp,
            "remove_client_mcp_server",
            lambda client, name: removed.append((client, name)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.remove_mcp_command() == 0

        assert removed == [("claude", "system-ai-github")]
        assert [s["name"] for s in saved_states[-1]["mcp_servers"]] == ["databricks-sql"]

    def test_cancel_makes_no_changes(self, monkeypatch):
        saved_states: list[dict] = []
        _stub_location_base(monkeypatch, {**CLAUDE_STATE, "mcp_servers": [self.SQL]})
        monkeypatch.setattr(mcp, "_prompt_for_mcp_removal", lambda servers: None)
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state))

        assert mcp.remove_mcp_command() == 0
        assert saved_states == []

    def test_skills_connection_is_not_offered(self, monkeypatch):
        offered: dict[str, list[str]] = {}
        skills = {
            "name": mcp.SKILLS_MCP_SERVER_NAME,
            "kind": mcp.SKILLS_MCP_KIND,
            "url": f"{WS}/ai-gateway/skills/?schema=main.default",
            "auth": "env:OAUTH_TOKEN",
            "clients": ["claude"],
        }
        _stub_location_base(
            monkeypatch,
            {**CLAUDE_STATE, "mcp_servers": [skills, self.GITHUB]},
        )

        def fake_prompt(servers):
            offered["names"] = [s["name"] for s in servers]
            return []

        monkeypatch.setattr(mcp, "_prompt_for_mcp_removal", fake_prompt)

        assert mcp.remove_mcp_command() == 0
        # The skills connection is owned by the `ug skills` commands, so it's never a
        # removal candidate; only the real MCP server is offered.
        assert offered["names"] == ["system-ai-github"]

    def test_no_configured_servers_skips_the_picker(self, monkeypatch):
        prompted: list[bool] = []
        _stub_location_base(monkeypatch, {**CLAUDE_STATE, "mcp_servers": []})
        monkeypatch.setattr(
            mcp, "_prompt_for_mcp_removal", lambda servers: prompted.append(True) or []
        )

        assert mcp.remove_mcp_command() == 0
        assert prompted == []

    def test_agents_scopes_removal_to_named_agent(self, monkeypatch):
        """`--agents claude` unregisters the server from claude only; a server that
        was also on codex is kept there with claude stripped from its clients."""
        saved_states: list[dict] = []
        removed: list[tuple[str, str]] = []
        both = {
            "name": "system-ai-github",
            "url": f"{WS}/ai-gateway/mcp-services/system.ai.github",
            "auth": "proxy",
            "clients": ["claude", "codex"],
        }
        _stub_location_base(
            monkeypatch,
            {"workspace": WS, "available_tools": ["claude", "codex"], "mcp_servers": [both]},
        )
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(mcp, "_prompt_for_mcp_removal", lambda servers: ["system-ai-github"])
        monkeypatch.setattr(
            mcp,
            "remove_client_mcp_server",
            lambda client, name: removed.append((client, name)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.remove_mcp_command(agents={"claude"}) == 0

        # Only claude is unregistered; the state entry survives on codex.
        assert removed == [("claude", "system-ai-github")]
        assert saved_states[-1]["mcp_servers"] == [{**both, "clients": ["codex"]}]

    def test_agents_only_offers_servers_on_that_agent(self, monkeypatch):
        prompted: list[bool] = []
        codex_only = {
            "name": "system-ai-github",
            "url": f"{WS}/ai-gateway/mcp-services/system.ai.github",
            "auth": "proxy",
            "clients": ["codex"],
        }
        _stub_location_base(
            monkeypatch,
            {"workspace": WS, "available_tools": ["claude", "codex"], "mcp_servers": [codex_only]},
        )
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(
            mcp, "_prompt_for_mcp_removal", lambda servers: prompted.append(True) or []
        )

        # Nothing is registered on claude, so `--agents claude` has nothing to offer.
        assert mcp.remove_mcp_command(agents={"claude"}) == 0
        assert prompted == []


class TestConfigureMcpServicesSubset:
    """`--location <schema> --names a,b,...` configures exactly the named subset."""

    def test_configures_only_the_requested_subset(self, monkeypatch):
        configured: list[tuple[str, str, str, dict]] = []
        saved_states: list[dict] = []
        _stub_location_base(monkeypatch, {**CLAUDE_STATE})
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda workspace, token, parent: (
                ["system.ai.github", "system.ai.slack", "system.ai.gmail"],
                None,
            ),
        )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert (
            mcp.configure_mcp_command(
                location="system.ai", services={"system.ai.github", "system.ai.gmail"}
            )
            == 0
        )

        # slack is dropped; only the two requested services are configured.
        assert sorted(c[1] for c in configured) == ["system-ai-github", "system-ai-gmail"]
        assert sorted(s["name"] for s in saved_states[-1]["mcp_servers"]) == [
            "system-ai-github",
            "system-ai-gmail",
        ]

    def test_matches_bare_short_names(self, monkeypatch):
        configured: list[tuple[str, str, str, dict]] = []
        _stub_location_base(monkeypatch, {**CLAUDE_STATE})
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda workspace, token, parent: (["system.ai.github", "system.ai.slack"], None),
        )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: None)

        assert mcp.configure_mcp_command(location="system.ai", services={"github"}) == 0

        assert [c[1] for c in configured] == ["system-ai-github"]

    def test_unknown_requested_service_warns_and_skips(self, monkeypatch):
        configured: list[tuple[str, str, str, dict]] = []
        warnings: list[str] = []
        _stub_location_base(monkeypatch, {**CLAUDE_STATE})
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda workspace, token, parent: (["system.ai.github"], None),
        )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: None)
        monkeypatch.setattr(mcp, "print_warning", lambda msg: warnings.append(msg))

        assert (
            mcp.configure_mcp_command(
                location="system.ai", services={"system.ai.github", "system.ai.ghost"}
            )
            == 0
        )

        # The known service is still configured; the unknown one is reported, not fatal.
        assert [c[1] for c in configured] == ["system-ai-github"]
        assert any("system.ai.ghost" in w for w in warnings)

    def test_empty_services_removes_everything(self, monkeypatch):
        existing = {
            "name": "system-ai-github",
            "url": f"{WS}/ai-gateway/mcp-services/system.ai.github",
            "auth": "proxy",
            "clients": ["claude"],
        }
        configured: list[tuple[str, str, str, dict]] = []
        removed: list[tuple[str, str]] = []
        saved_states: list[dict] = []
        _stub_location_base(monkeypatch, {**CLAUDE_STATE, "mcp_servers": [existing]})
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda workspace, token, parent: (["system.ai.github"], None),
        )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(
            mcp,
            "remove_client_mcp_server",
            lambda client, name: removed.append((client, name)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command(location="system.ai", services=set()) == 0

        assert configured == []
        assert removed == [("claude", "system-ai-github")]
        assert saved_states[-1]["mcp_servers"] == []

    def test_adds_and_removes_to_match_new_selection(self, monkeypatch):
        # The live case teammates want mid-session: started with github+slack,
        # then the user deselects slack and selects gmail.
        github = {
            "name": "system-ai-github",
            "url": f"{WS}/ai-gateway/mcp-services/system.ai.github",
            "auth": "proxy",
            "clients": ["claude"],
        }
        slack = {
            "name": "system-ai-slack",
            "url": f"{WS}/ai-gateway/mcp-services/system.ai.slack",
            "auth": "proxy",
            "clients": ["claude"],
        }
        configured: list[tuple[str, str, str, dict]] = []
        removed: list[tuple[str, str]] = []
        saved_states: list[dict] = []
        _stub_location_base(monkeypatch, {**CLAUDE_STATE, "mcp_servers": [github, slack]})
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda workspace, token, parent: (
                ["system.ai.github", "system.ai.slack", "system.ai.gmail"],
                None,
            ),
        )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(
            mcp,
            "remove_client_mcp_server",
            lambda client, name: removed.append((client, name)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert (
            mcp.configure_mcp_command(
                location="system.ai", services={"system.ai.github", "system.ai.gmail"}
            )
            == 0
        )

        # slack removed, gmail added, github untouched (entry unchanged).
        assert removed == [("claude", "system-ai-slack")]
        assert [c[1] for c in configured] == ["system-ai-gmail"]
        assert sorted(s["name"] for s in saved_states[-1]["mcp_servers"]) == [
            "system-ai-github",
            "system-ai-gmail",
        ]

    def test_full_names_without_location_derive_the_schema(self, monkeypatch):
        configured: list[tuple[str, str, str, dict]] = []
        seen: dict[str, str] = {}
        _stub_location_base(monkeypatch, {**CLAUDE_STATE})

        def fake_list(workspace, token, parent):
            seen["parent"] = parent
            return ["system.ai.github", "system.ai.slack"], None

        monkeypatch.setattr(mcp, "list_mcp_services", fake_list)
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: None)

        # No --location: the `<catalog>.<schema>` is derived from the full names.
        assert mcp.configure_mcp_command(services={"system.ai.github", "system.ai.slack"}) == 0

        assert seen == {"parent": "system.ai"}
        assert sorted(c[1] for c in configured) == ["system-ai-github", "system-ai-slack"]

    def test_short_name_without_location_raises(self):
        try:
            mcp.configure_mcp_command(services={"github"})
        except RuntimeError as exc:
            assert "--location" in str(exc)
        else:
            raise AssertionError("expected RuntimeError for a bare short name without --location")

    def test_full_names_spanning_multiple_schemas_without_location_raises(self):
        try:
            mcp.configure_mcp_command(services={"system.ai.github", "other.cat.thing"})
        except RuntimeError as exc:
            assert "--location" in str(exc)
        else:
            raise AssertionError(
                "expected RuntimeError for multi-schema services without --location"
            )


def _find_skills(servers):
    return [s for s in servers if s.get("kind") == mcp.SKILLS_MCP_KIND]


def _by_client(clients, locations):
    return {client: list(locations) for client in clients}


class TestResolveSkillsMcpServers:
    def test_builds_single_canonical_entry(self):
        servers = mcp._resolve_skills_mcp_servers(
            WS, ["claude"], _by_client(["claude"], ["main.default"]), []
        )
        assert _find_skills(servers) == servers
        entry = servers[0]
        assert entry["name"] == mcp.SKILLS_MCP_SERVER_NAME
        assert entry["kind"] == mcp.SKILLS_MCP_KIND
        assert entry["skill_locations"] == ["main.default"]
        assert entry["url"] == f"{WS}/ai-gateway/skills/?schema=main.default"
        assert entry["auth"] == "proxy"
        assert entry["clients"] == ["claude"]

    def test_keeps_other_entries_and_rebuilds_to_one_skills_entry(self):
        service_entry = {
            "name": "system-ai-github",
            "url": f"{WS}/ai-gateway/mcp-services/system.ai.github",
            "auth": "env:OAUTH_TOKEN",
            "clients": ["claude"],
        }
        stale_skills = {
            "name": mcp.SKILLS_MCP_SERVER_NAME,
            "kind": mcp.SKILLS_MCP_KIND,
            "skill_locations": ["old.one"],
            "url": f"{WS}/ai-gateway/skills/?schema=old.one",
            "auth": "env:OAUTH_TOKEN",
            "clients": ["codex"],
        }
        servers = mcp._resolve_skills_mcp_servers(
            WS, ["claude"], _by_client(["claude"], ["a.b"]), [service_entry, stale_skills]
        )
        assert service_entry in servers
        skills = _find_skills(servers)
        assert len(skills) == 1
        # Prior skills clients merge with the newly-configured ones (order-stable).
        assert skills[0]["clients"] == ["codex", "claude"]

    def test_drops_entry_matching_skills_server_name_even_without_kind(self):
        old_named = {
            "name": mcp.SKILLS_MCP_SERVER_NAME,
            "url": f"{WS}/ai-gateway/skills/",
            "clients": ["claude"],
        }
        servers = mcp._resolve_skills_mcp_servers(
            WS, ["claude"], _by_client(["claude"], ["a.b"]), [old_named]
        )
        assert len(servers) == 1
        assert servers[0]["kind"] == mcp.SKILLS_MCP_KIND

    def test_url_derives_from_locations_not_stale_url(self):
        stale = {
            "name": mcp.SKILLS_MCP_SERVER_NAME,
            "kind": mcp.SKILLS_MCP_KIND,
            "skill_locations": ["old.one"],
            "url": f"{WS}/ai-gateway/skills/?schema=stale.value",
            "clients": ["claude"],
        }
        servers = mcp._resolve_skills_mcp_servers(
            WS, ["claude"], _by_client(["claude"], ["new.two"]), [stale]
        )
        assert servers[0]["url"] == f"{WS}/ai-gateway/skills/?schema=new.two"

    def test_empty_locations_yields_bare_route(self):
        servers = mcp._resolve_skills_mcp_servers(WS, ["claude"], [], [])
        assert servers[0]["skill_locations"] == []
        assert servers[0]["url"] == f"{WS}/ai-gateway/skills/"


def _skills_state(mcp_servers=None):
    state = {"workspace": WS, "available_tools": ["claude"]}
    if mcp_servers is not None:
        state["mcp_servers"] = mcp_servers
    return state


class TestSkillMcpLocations:
    def test_reads_locations_off_skills_entry(self):
        state = _skills_state(
            mcp._resolve_skills_mcp_servers(
                WS, ["claude"], _by_client(["claude"], ["A.a", "B.b"]), []
            )
        )
        assert mcp._skill_mcp_locations(state) == ["A.a", "B.b"]

    def test_empty_when_no_skills_entry(self):
        assert mcp._skill_mcp_locations(_skills_state([])) == []
        assert mcp._skill_mcp_locations(_skills_state()) == []

    def test_ignores_malformed_default_locations(self):
        entry = {"kind": mcp.SKILLS_MCP_KIND, "skill_locations": "not-a-list"}
        state = _skills_state([entry])

        assert mcp._skill_mcp_locations(state) == []
        assert mcp.skill_locations_for_client(entry, "claude") == []

    def test_per_client_scopes_are_independent(self):
        entry = mcp._build_skills_entry(
            WS,
            {"claude": ["common.schema", "claude.only"], "codex": ["common.schema"]},
            ["claude", "codex"],
        )

        assert mcp.skill_locations_for_client(entry, "claude") == [
            "common.schema",
            "claude.only",
        ]
        assert mcp.skill_locations_for_client(entry, "codex") == ["common.schema"]

    def test_legacy_flat_scope_mirrors_to_every_client(self):
        entry = {
            "kind": mcp.SKILLS_MCP_KIND,
            "skill_locations": ["a.b", "c.d"],
            "clients": ["claude", "codex"],
        }

        assert mcp.skill_locations_for_client(entry, "claude") == ["a.b", "c.d"]
        assert mcp.skill_locations_for_client(entry, "codex") == ["a.b", "c.d"]


class TestUnionLocations:
    def test_appends_new_after_existing(self):
        assert mcp._union_locations(["a.b"], ["c.d"]) == ["a.b", "c.d"]

    def test_drops_locations_already_present(self):
        assert mcp._union_locations(["a.b", "c.d"], ["c.d", "e.f"]) == ["a.b", "c.d", "e.f"]

    def test_empty_base_returns_new(self):
        assert mcp._union_locations([], ["a.b", "c.d"]) == ["a.b", "c.d"]

    def test_drops_duplicate_new_locations(self):
        assert mcp._union_locations(["a.b"], ["c.d", "c.d"]) == ["a.b", "c.d"]


class TestAddSkillsCommand:
    """`ucode skills add --via mcp` unions schemas into the connection scope (additive),
    keeping any already configured."""

    def test_unions_into_existing_scope(self, monkeypatch):
        state = _skills_state(
            mcp._resolve_skills_mcp_servers(WS, ["claude"], _by_client(["claude"], ["A.a"]), [])
        )
        _stub_location_base(monkeypatch, state)
        monkeypatch.setattr(mcp, "configure_client_mcp_server", lambda *a, **kw: [])
        monkeypatch.setattr(mcp, "save_state", lambda s: None)

        assert mcp.add_skills_command(["B.b"]) == 0

        assert _find_skills(state["mcp_servers"])[0]["skill_locations"] == ["A.a", "B.b"]

    def test_existing_schema_leaves_scope_unchanged(self, monkeypatch):
        state = _skills_state(
            mcp._resolve_skills_mcp_servers(
                WS, ["claude"], _by_client(["claude"], ["A.a", "B.b"]), []
            )
        )
        _stub_location_base(monkeypatch, state)
        monkeypatch.setattr(mcp, "configure_client_mcp_server", lambda *a, **kw: [])
        monkeypatch.setattr(mcp, "save_state", lambda s: None)

        assert mcp.add_skills_command(["A.a"]) == 0

        assert _find_skills(state["mcp_servers"])[0]["skill_locations"] == ["A.a", "B.b"]

    def test_registers_scope_from_empty_state(self, monkeypatch):
        state = _skills_state()
        _stub_location_base(monkeypatch, state)
        monkeypatch.setattr(mcp, "configure_client_mcp_server", lambda *a, **kw: [])
        monkeypatch.setattr(mcp, "save_state", lambda s: None)

        assert mcp.add_skills_command(["A.a"]) == 0

        assert _find_skills(state["mcp_servers"])[0]["skill_locations"] == ["A.a"]

    def test_agents_updates_only_selected_client_scope(self, monkeypatch):
        configured: list[tuple[str, str]] = []
        prior = mcp._resolve_skills_mcp_servers(
            WS, ["claude", "codex"], _by_client(["claude", "codex"], ["A.a"]), []
        )
        state = {"workspace": WS, "available_tools": ["claude", "codex"], "mcp_servers": prior}
        _stub_location_base(monkeypatch, state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda s: None)

        assert mcp.add_skills_command(["B.b"], agents={"claude"}) == 0

        entry = _find_skills(state["mcp_servers"])[0]
        assert mcp.skill_locations_for_client(entry, "claude") == ["A.a", "B.b"]
        assert mcp.skill_locations_for_client(entry, "codex") == ["A.a"]
        assert configured == [("claude", f"{WS}/ai-gateway/skills/?schema=A.a&schema=B.b")]

    def test_global_addition_reaches_every_client_and_keeps_divergence(self, monkeypatch):
        prior = mcp._resolve_skills_mcp_servers(
            WS, ["claude", "codex"], {"claude": ["A.a", "B.b"], "codex": ["A.a"]}, []
        )
        state = {"workspace": WS, "available_tools": ["claude", "codex"], "mcp_servers": prior}
        _stub_location_base(monkeypatch, state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(mcp, "configure_client_mcp_server", lambda *a, **kw: [])
        monkeypatch.setattr(mcp, "save_state", lambda s: None)

        assert mcp.add_skills_command(["C.c"]) == 0

        entry = _find_skills(state["mcp_servers"])[0]
        assert mcp.skill_locations_for_client(entry, "claude") == ["A.a", "B.b", "C.c"]
        assert mcp.skill_locations_for_client(entry, "codex") == ["A.a", "C.c"]

    def test_agents_add_matching_existing_scope_is_a_noop(self, monkeypatch):
        configured: list[tuple[str, str]] = []
        prior = mcp._resolve_skills_mcp_servers(
            WS, ["claude", "codex"], _by_client(["claude", "codex"], ["A.a"]), []
        )
        state = {"workspace": WS, "available_tools": ["claude", "codex"], "mcp_servers": prior}
        _stub_location_base(monkeypatch, state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda s: None)

        assert mcp.add_skills_command(["A.a"], agents={"claude"}) == 0

        entry = _find_skills(state["mcp_servers"])[0]
        assert mcp.skill_locations_for_client(entry, "claude") == ["A.a"]
        assert configured == []


class TestConfiguredSkillLocations:
    def test_unions_locations_across_targeted_clients(self):
        state = _skills_state(
            mcp._resolve_skills_mcp_servers(
                WS, ["claude", "codex"], {"claude": ["A.a", "B.b"], "codex": ["C.c"]}, []
            )
        )
        assert mcp.configured_skill_locations(state, ["claude", "codex"]) == {"A.a", "B.b", "C.c"}
        assert mcp.configured_skill_locations(state, ["claude"]) == {"A.a", "B.b"}

    def test_empty_when_nothing_configured(self):
        assert mcp.configured_skill_locations(_skills_state(), ["claude"]) == set()


class _FakePrompt:
    def __init__(self, result):
        self._result = result

    def ask(self):
        return self._result


def _skill_ref(securable, *, catalog="main", schema="default"):
    from ucode.skills_api import SkillRef

    return SkillRef(catalog=catalog, schema=schema, securable_name=securable, bundle_name=securable)


class TestSkillSchemaPicker:
    def test_choice_value_is_location_and_shows_count(self):
        choice = mcp._skill_schema_choice("main.default", 3, in_scope=False)
        assert choice.value == "main.default"
        assert "3 skills" in choice.title
        assert "already in skill MCP" not in choice.title

    def test_choice_singular_count_and_in_scope_flag(self):
        choice = mcp._skill_schema_choice("ml.prod", 1, in_scope=True)
        assert "1 skill" in choice.title and "1 skills" not in choice.title
        assert "already in skill MCP" in choice.title

    def test_background_loader_streams_one_row_per_schema(self, monkeypatch):
        def fake_list_all(ws, tok, *, on_skills=None, **kwargs):
            on_skills([_skill_ref("triage"), _skill_ref("pii")])
            on_skills([_skill_ref("scoring", catalog="ml", schema="prod")])
            return [], None

        monkeypatch.setattr(mcp, "list_all_skills", fake_list_all)
        appended = []

        message = mcp._skill_schema_background_loader(WS, "token", {"ml.prod"})(
            appended.extend, threading.Event()
        )

        assert message is None
        assert [c.value for c in appended] == ["main.default", "ml.prod"]
        assert "2 skills" in appended[0].title and "already in skill MCP" not in appended[0].title
        assert "already in skill MCP" in appended[1].title

    def test_background_loader_reports_timeout_message(self, monkeypatch):
        def fake_list_all(ws, tok, *, on_skills=None, **kwargs):
            on_skills([_skill_ref("triage")])
            on_skills([_skill_ref("scoring", catalog="ml", schema="prod")])
            return (
                [_skill_ref("triage"), _skill_ref("scoring", catalog="ml", schema="prod")],
                mcp._SKILLS_WALK_TIMEOUT_REASON,
            )

        monkeypatch.setattr(mcp, "list_all_skills", fake_list_all)

        message = mcp._skill_schema_background_loader(WS, "token", set())(
            lambda choices: None, threading.Event()
        )

        assert message == "⚠️ Timed out after 30s, found 2 skill schemas"

    def test_prompt_returns_selected_locations(self, monkeypatch):
        loader = lambda append: None  # noqa: E731
        captured = {}

        def fake_checkbox(message, *, choices, instruction, style, background_loader, **kwargs):
            captured.update(background_loader=background_loader, **kwargs)
            return _FakePrompt(["main.default", "ml.prod"])

        monkeypatch.setattr(mcp, "scrolling_checkbox", fake_checkbox)

        assert mcp.prompt_for_skill_schema_choices(loader) == ["main.default", "ml.prod"]
        assert captured["loading_noun"] == "skill schemas"
        assert captured["background_loader"] is loader

    def test_prompt_returns_none_on_cancel(self, monkeypatch):
        monkeypatch.setattr(mcp, "scrolling_checkbox", lambda *a, **k: _FakePrompt(None))
        assert mcp.prompt_for_skill_schema_choices(lambda append: None) is None


class TestConfigureSkillsMcpPickerCommand:
    def _stub(self, monkeypatch, locations):
        calls: dict[str, object] = {}
        monkeypatch.setattr(mcp, "load_state", lambda: {"state": True})
        monkeypatch.setattr(
            mcp,
            "setup_mcp_clients",
            lambda state, section, agents=None: (WS, "profile", ["claude"]),
        )
        monkeypatch.setattr(mcp, "get_databricks_token", lambda ws, profile=None: "token")
        monkeypatch.setattr(mcp, "configured_skill_locations", lambda state, clients: {"A.a"})
        monkeypatch.setattr(
            mcp, "_skill_schema_background_loader", lambda ws, token, in_scope: "loader"
        )
        monkeypatch.setattr(mcp, "prompt_for_skill_schema_choices", lambda loader: locations)

        def fake_add(state, ws, profile, clients, locs):
            calls["added"] = (ws, profile, clients, locs)

        monkeypatch.setattr(mcp, "add_skill_locations_to_mcp", fake_add)
        return calls

    def test_adds_selected_locations(self, monkeypatch):
        calls = self._stub(monkeypatch, ["main.default", "ml.prod"])
        assert mcp.configure_skills_mcp_picker_command() == 0
        assert calls["added"] == (WS, "profile", ["claude"], ["main.default", "ml.prod"])

    def test_cancel_adds_nothing(self, monkeypatch):
        calls = self._stub(monkeypatch, None)
        assert mcp.configure_skills_mcp_picker_command() == 0
        assert "added" not in calls

    def test_empty_selection_adds_nothing(self, monkeypatch):
        calls = self._stub(monkeypatch, [])
        assert mcp.configure_skills_mcp_picker_command() == 0
        assert "added" not in calls


class TestRemoveSkillsCommand:
    def _state(self, by_client=None):
        by_client = by_client or _by_client(["claude", "codex"], ["A.a", "B.b"])
        return {
            "workspace": WS,
            "available_tools": ["claude", "codex"],
            "mcp_servers": mcp._resolve_skills_mcp_servers(WS, list(by_client), by_client, []),
        }

    def _stub(self, monkeypatch, state, selection):
        configured: list[tuple[str, str]] = []
        _stub_location_base(monkeypatch, state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(mcp, "_prompt_for_skill_removal", lambda scopes: selection)
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda s: None)
        return configured

    def test_removes_selected_schema_from_every_client(self, monkeypatch):
        state = self._state()
        configured = self._stub(monkeypatch, state, ["A.a"])

        assert mcp.remove_skills_command() == 0

        entry = _find_skills(state["mcp_servers"])[0]
        assert mcp.skill_locations_for_client(entry, "claude") == ["B.b"]
        assert mcp.skill_locations_for_client(entry, "codex") == ["B.b"]
        assert sorted(configured) == [
            ("claude", f"{WS}/ai-gateway/skills/?schema=B.b"),
            ("codex", f"{WS}/ai-gateway/skills/?schema=B.b"),
        ]

    def test_removing_all_schemas_keeps_schemaless_connection(self, monkeypatch):
        state = self._state()
        configured = self._stub(monkeypatch, state, ["A.a", "B.b"])

        assert mcp.remove_skills_command() == 0

        entry = _find_skills(state["mcp_servers"])[0]
        assert entry["skill_locations"] == []
        assert sorted(configured) == [
            ("claude", f"{WS}/ai-gateway/skills/"),
            ("codex", f"{WS}/ai-gateway/skills/"),
        ]

    def test_nothing_configured_is_a_noop(self, monkeypatch):
        state = {
            "workspace": WS,
            "available_tools": ["claude", "codex"],
            "mcp_servers": mcp._resolve_skills_mcp_servers(WS, ["claude", "codex"], {}, []),
        }
        captured: dict[str, bool] = {}
        _stub_location_base(monkeypatch, state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(
            mcp, "_prompt_for_skill_removal", lambda scopes: captured.setdefault("called", True)
        )

        assert mcp.remove_skills_command() == 0
        assert "called" not in captured

    def test_offers_each_client_scope_to_the_picker(self, monkeypatch):
        state = self._state({"claude": ["A.a", "B.b"], "codex": ["A.a"]})
        captured: dict[str, dict[str, list[str]]] = {}
        _stub_location_base(monkeypatch, state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(
            mcp,
            "_prompt_for_skill_removal",
            lambda scopes: captured.setdefault("scopes", scopes) and None,
        )

        assert mcp.remove_skills_command() == 0
        assert captured["scopes"] == {"claude": ["A.a", "B.b"], "codex": ["A.a"]}

    def test_agent_scope_removes_from_only_named_client(self, monkeypatch):
        # The headline fix: add-all then remove --agents claude drops the schema for claude only.
        state = self._state()
        configured = self._stub(monkeypatch, state, ["A.a"])

        assert mcp.remove_skills_command(agents={"claude"}) == 0

        entry = _find_skills(state["mcp_servers"])[0]
        assert mcp.skill_locations_for_client(entry, "claude") == ["B.b"]
        assert mcp.skill_locations_for_client(entry, "codex") == ["A.a", "B.b"]
        assert configured == [("claude", f"{WS}/ai-gateway/skills/?schema=B.b")]

    def test_agent_scope_offers_only_named_clients_scope(self, monkeypatch):
        state = self._state({"claude": ["A.a", "B.b"], "codex": ["A.a"]})
        captured: dict[str, dict[str, list[str]]] = {}
        _stub_location_base(monkeypatch, state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(
            mcp,
            "_prompt_for_skill_removal",
            lambda scopes: captured.setdefault("scopes", scopes) and None,
        )

        assert mcp.remove_skills_command(agents={"claude"}) == 0
        assert captured["scopes"] == {"claude": ["A.a", "B.b"]}

    def test_agent_scope_with_empty_scope_is_a_noop(self, monkeypatch):
        state = self._state({"claude": ["A.a"], "codex": []})
        captured: dict[str, bool] = {}
        _stub_location_base(monkeypatch, state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(
            mcp, "_prompt_for_skill_removal", lambda scopes: captured.setdefault("called", True)
        )

        assert mcp.remove_skills_command(agents={"codex"}) == 0
        assert "called" not in captured


class TestRemoveSkillsLocationsCommand:
    """`ug skills remove --via mcp --location`: non-interactive schema removal from the skills scope."""

    def _state(self, by_client=None):
        by_client = by_client or _by_client(["claude", "codex"], ["A.a", "B.b"])
        return {
            "workspace": WS,
            "available_tools": ["claude", "codex"],
            "mcp_servers": mcp._resolve_skills_mcp_servers(WS, list(by_client), by_client, []),
        }

    def _stub(self, monkeypatch, state):
        configured: list[tuple[str, str]] = []
        _stub_location_base(monkeypatch, state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda s: None)
        return configured

    def test_removes_named_schema_from_every_client(self, monkeypatch):
        state = self._state()
        configured = self._stub(monkeypatch, state)

        assert mcp.remove_skills_locations_command(["A.a"]) == 0

        entry = _find_skills(state["mcp_servers"])[0]
        assert mcp.skill_locations_for_client(entry, "claude") == ["B.b"]
        assert mcp.skill_locations_for_client(entry, "codex") == ["B.b"]
        assert sorted(configured) == [
            ("claude", f"{WS}/ai-gateway/skills/?schema=B.b"),
            ("codex", f"{WS}/ai-gateway/skills/?schema=B.b"),
        ]

    def test_schema_not_in_scope_is_a_noop(self, monkeypatch):
        state = self._state()
        configured = self._stub(monkeypatch, state)

        assert mcp.remove_skills_locations_command(["Z.z"]) == 0

        entry = _find_skills(state["mcp_servers"])[0]
        assert mcp.skill_locations_for_client(entry, "claude") == ["A.a", "B.b"]
        assert configured == []

    def test_agents_removes_from_only_named_client(self, monkeypatch):
        state = self._state()
        configured = self._stub(monkeypatch, state)

        assert mcp.remove_skills_locations_command(["A.a"], agents={"claude"}) == 0

        entry = _find_skills(state["mcp_servers"])[0]
        assert mcp.skill_locations_for_client(entry, "claude") == ["B.b"]
        assert mcp.skill_locations_for_client(entry, "codex") == ["A.a", "B.b"]
        assert configured == [("claude", f"{WS}/ai-gateway/skills/?schema=B.b")]

    def test_removing_all_schemas_keeps_schemaless_connection(self, monkeypatch):
        state = self._state()
        configured = self._stub(monkeypatch, state)

        assert mcp.remove_skills_locations_command(["A.a", "B.b"]) == 0

        entry = _find_skills(state["mcp_servers"])[0]
        assert entry["skill_locations"] == []
        assert sorted(configured) == [
            ("claude", f"{WS}/ai-gateway/skills/"),
            ("codex", f"{WS}/ai-gateway/skills/"),
        ]


class TestRegisterSchemalessSkillsConnection:
    def _stub(self, monkeypatch):
        saved_states: list[dict] = []
        monkeypatch.setattr(mcp, "configure_client_mcp_server", lambda *a, **kw: [])
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))
        return saved_states

    def test_registers_bare_route_when_none_exists(self, monkeypatch):
        saved_states = self._stub(monkeypatch)
        state = _skills_state([])

        mcp.register_schemaless_skills_connection(state, WS, None, ["claude"])

        skills = _find_skills(saved_states[-1]["mcp_servers"])
        assert len(skills) == 1
        assert skills[0]["skill_locations"] == []
        assert skills[0]["url"] == f"{WS}/ai-gateway/skills/"

    def test_preserves_prior_mcp_location_set(self, monkeypatch):
        self._stub(monkeypatch)
        prior = mcp._resolve_skills_mcp_servers(
            WS, ["claude"], _by_client(["claude"], ["X.x", "Y.y"]), []
        )
        state = _skills_state(prior)

        mcp.register_schemaless_skills_connection(state, WS, None, ["claude"])

        assert _find_skills(state["mcp_servers"])[0]["skill_locations"] == ["X.x", "Y.y"]

    def test_download_path_suppresses_summary(self, monkeypatch, capsys):
        self._stub(monkeypatch)
        state = _skills_state([])

        mcp.register_schemaless_skills_connection(state, WS, None, ["claude"], print_summary=False)

        assert _unwrap(capsys.readouterr().out) == ""


class TestConfigureBareSkillsMcpCommand:
    def _stub(self, monkeypatch, state):
        _stub_location_base(monkeypatch, state)
        saved_states: list[dict] = []
        configured: list[str] = []
        monkeypatch.setattr(
            mcp, "configure_client_mcp_server", lambda client, *a, **kw: configured.append(client)
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))
        return saved_states, configured

    def test_first_run_registers_bare_route_and_reports_first_time(self, monkeypatch, capsys):
        saved_states, configured = self._stub(monkeypatch, _skills_state())

        assert mcp.configure_bare_skills_mcp_command() is True

        skills = _find_skills(saved_states[-1]["mcp_servers"])
        assert len(skills) == 1
        assert skills[0]["skill_locations"] == []
        assert configured == ["claude"]
        # Only the first run prints: the setup header plus the connection summary.
        out = _unwrap(capsys.readouterr().out)
        assert "Configuring for: Claude Code" in out
        assert "Skills MCP registered" in out

    def test_existing_connection_reregisters_and_reports_not_first_time(self, monkeypatch, capsys):
        prior = mcp._resolve_skills_mcp_servers(WS, ["claude"], _by_client(["claude"], []), [])
        _, configured = self._stub(monkeypatch, _skills_state(prior))

        assert mcp.configure_bare_skills_mcp_command() is False

        # A repeat run re-registers silently: no client re-touched, and no output at all
        # (neither the setup header nor the connection summary).
        assert configured == []
        assert _unwrap(capsys.readouterr().out) == ""


class TestSkillsToolsDescription:
    def test_bare_route_names_utility_tools_only(self):
        assert mcp._skills_tools_description([]) == "UC skill utility tools"

    def test_scoped_names_utility_plus_skills_tools(self):
        assert mcp._skills_tools_description(["main.default"]) == (
            "UC skill utility tools + skills tools in schema main.default"
        )

    def test_multiple_schemas_joined_with_and(self):
        assert mcp._skills_tools_description(["a.b", "c.d", "e.f"]) == (
            "UC skill utility tools + skills tools in schema a.b, c.d and e.f"
        )


class TestAgentsShareOneScope:
    def test_true_when_scopes_match(self):
        assert mcp.agents_share_one_scope({"claude": ["a.b"], "codex": ["a.b"]}) is True

    def test_false_when_scopes_diverge(self):
        assert mcp.agents_share_one_scope({"claude": ["a.b"], "codex": ["c.d"]}) is False

    def test_true_with_no_configured_clients(self):
        assert mcp.agents_share_one_scope({}) is True


class TestPrintSkillsSummary:
    def _entry(self, locations):
        clients = ["claude", "codex"]
        return mcp._resolve_skills_mcp_servers(WS, clients, _by_client(clients, locations), [])[0]

    def test_reports_scoped_connection(self, capsys):
        mcp._print_skills_summary(self._entry(["main.default"]))
        assert _unwrap(capsys.readouterr().out) == (
            "✔ Skills MCP registered "
            "Server: databricks-skill-registry "
            f"URL: {WS}/ai-gateway/skills/?schema=main.default "
            "Configured: Claude Code, Codex "
            "Tools: UC skill utility tools + skills tools in schema main.default "
            "• Run `ug <agent>` to use the skills MCP. For existing sessions, "
            "restart the agent for the skills to take effect."
        )

    def test_reports_schemaless_connection(self, capsys):
        mcp._print_skills_summary(self._entry([]))
        assert _unwrap(capsys.readouterr().out) == (
            "✔ Skills MCP registered "
            "Server: databricks-skill-registry "
            f"URL: {WS}/ai-gateway/skills/ "
            "Configured: Claude Code, Codex "
            "Tools: UC skill utility tools "
            "• Run `ug <agent>` to use the skills MCP. For existing sessions, "
            "restart the agent for the skills to take effect."
        )


class TestRevertMcpConfigs:
    def test_revert_removes_delivery_from_prior_workspace(self, tmp_path, monkeypatch):
        from ucode import state as state_mod

        server = {"name": "prior-tool", "url": f"{WS}/mcp", "clients": ["claude"]}
        state_mod.save_user_mcp_delivery(WS, [server])
        path = tmp_path / "claude.json"
        path.write_text(json.dumps({"mcpServers": {"prior-tool": {"command": "ug"}}}))
        monkeypatch.setattr(mcp.claude, "CLAUDE_CODE_CONFIG_PATH", path)

        result = mcp.revert_mcp_configs({"workspace": "https://other.example.com"})

        assert not result.cleanup_failed
        assert result.removed.get("claude")
        assert json.loads(path.read_text())["mcpServers"] == {}

    def test_revert_keeps_prior_workspace_delivery_if_cleanup_fails(self, monkeypatch):
        from ucode import state as state_mod

        server = {"name": "prior-tool", "url": f"{WS}/mcp", "clients": ["claude"]}
        state_mod.save_user_mcp_delivery(WS, [server])
        monkeypatch.setattr(
            mcp,
            "_batch_remove_stale_servers",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("locked")),
        )

        result = mcp.revert_mcp_configs({"workspace": "https://other.example.com"})

        assert result.cleanup_failed
        assert state_mod.load_user_mcp_delivery() == (WS, [server])

    def test_revert_removes_entries_from_pending_partial_delivery(self, tmp_path, monkeypatch):
        from ucode import state as state_mod

        server = {"name": "partial-tool", "url": f"{WS}/mcp", "clients": ["claude"]}
        state_mod.save_pending_user_mcp_delivery(WS, [server])
        path = tmp_path / "claude.json"
        path.write_text(json.dumps({"mcpServers": {"partial-tool": {"command": "ug"}}}))
        monkeypatch.setattr(mcp.claude, "CLAUDE_CODE_CONFIG_PATH", path)

        result = mcp.revert_mcp_configs({"workspace": WS})

        assert not result.cleanup_failed
        assert result.removed.get("claude")
        assert json.loads(path.read_text())["mcpServers"] == {}

    def test_revert_retains_pending_record_when_cleanup_fails(self, monkeypatch):
        from ucode import state as state_mod

        server = {"name": "partial-tool", "url": f"{WS}/mcp", "clients": ["claude"]}
        state_mod.save_pending_user_mcp_delivery(WS, [server])
        monkeypatch.setattr(
            mcp,
            "_batch_remove_stale_servers",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("locked")),
        )

        result = mcp.revert_mcp_configs({"workspace": WS})

        assert result.cleanup_failed
        assert state_mod.load_user_mcp_delivery() == (WS, [server])

    def test_revert_reports_failed_cleanup_once(self, monkeypatch, capsys):
        from ucode import state as state_mod

        server = {"name": "partial-tool", "url": f"{WS}/mcp", "clients": ["claude"]}
        state_mod.save_pending_user_mcp_delivery(WS, [server])

        def locked(_add, _remove):
            raise RuntimeError("Claude config is locked")

        monkeypatch.setattr(mcp.claude, "write_user_mcp_servers", locked)

        result = mcp.revert_mcp_configs({"workspace": WS})

        assert result.cleanup_failed
        assert _unwrap(capsys.readouterr().out).count("Claude config is locked") == 1

    def test_removes_cli_registered_servers_from_every_client(self, monkeypatch):
        removed: list[tuple[str, str]] = []

        monkeypatch.setattr(
            mcp,
            "remove_client_mcp_server",
            lambda client, name: removed.append((client, name)) or ["user"],
        )

        result = mcp.revert_mcp_configs(
            {
                "mcp_servers": [
                    {
                        "name": "github-mcp",
                        "clients": ["claude", "codex", "gemini", "opencode", "copilot"],
                    }
                ]
            }
        )

        assert removed == [
            ("claude", "github-mcp"),
            ("codex", "github-mcp"),
            ("gemini", "github-mcp"),
            ("opencode", "github-mcp"),
            ("copilot", "github-mcp"),
        ]
        assert result.removed == {
            "claude": True,
            "codex": True,
            "gemini": True,
            "opencode": True,
            "copilot": True,
        }

    def test_one_agents_failed_removal_does_not_stop_the_others(self, monkeypatch, capsys):
        removed: list[tuple[str, str]] = []

        def remove(client, name):
            if client == "copilot":
                raise RuntimeError("Failed to remove MCP server via copilot CLI.")
            removed.append((client, name))
            return ["user"]

        monkeypatch.setattr(mcp, "remove_client_mcp_server", remove)

        result = mcp.revert_mcp_configs(
            {"mcp_servers": [{"name": "svc", "clients": ["copilot", "claude", "codex"]}]}
        )

        assert removed == [("claude", "svc"), ("codex", "svc")]
        assert result.removed == {"claude": True, "codex": True}
        assert (
            "Could not remove MCP server `svc` from GitHub Copilot (CLI, VS Code and app)"
            in _unwrap(capsys.readouterr().out)
        )

    def test_removes_copilot_servers_from_its_user_config_and_the_legacy_side_file(self):
        user_config = mcp.copilot.copilot_mcp_config_path()
        user_config.parent.mkdir(parents=True, exist_ok=True)
        user_config.write_text(
            json.dumps({"mcpServers": {"github-mcp": {"type": "local"}, "mine": {"x": 1}}})
        )
        legacy = mcp.copilot.LEGACY_MCP_CONFIG_PATH
        legacy.write_text(json.dumps({"mcpServers": {"stale-ug": {"type": "local"}}}))

        result = mcp.revert_mcp_configs(
            {"mcp_servers": [{"name": "github-mcp", "clients": ["copilot"]}]}
        )

        assert result.removed == {"copilot": True}
        assert json.loads(user_config.read_text())["mcpServers"] == {"mine": {"x": 1}}
        assert not legacy.exists()

    def test_commented_copilot_config_without_its_cli_does_not_stop_the_revert(
        self, monkeypatch, capsys
    ):
        user_config = mcp.copilot.copilot_mcp_config_path()
        user_config.parent.mkdir(parents=True, exist_ok=True)
        jsonc = '{\n  // mine\n  "mcpServers": {"svc": {"type": "local"}}\n}\n'
        user_config.write_text(jsonc, encoding="utf-8")
        removed: list[tuple[str, str]] = []
        real_remove = mcp.remove_client_mcp_server

        def remove(client, name):
            if client == "copilot":
                return real_remove(client, name)
            removed.append((client, name))
            return ["user"]

        monkeypatch.setattr(mcp, "remove_client_mcp_server", remove)

        result = mcp.revert_mcp_configs(
            {"mcp_servers": [{"name": "svc", "clients": ["copilot", "claude"]}]}
        )

        assert removed == [("claude", "svc")]
        assert result.removed == {"claude": True}
        assert user_config.read_text(encoding="utf-8") == jsonc
        assert "Remove the comments" in _unwrap(capsys.readouterr().out)

    def test_removes_skills_registry_across_its_clients(self, monkeypatch):
        removed: list[tuple[str, str]] = []
        monkeypatch.setattr(
            mcp,
            "remove_client_mcp_server",
            lambda client, name: removed.append((client, name)) or ["user"],
        )

        skills_entry = mcp._resolve_skills_mcp_servers(
            WS, ["claude", "codex"], _by_client(["claude", "codex"], ["a.b"]), []
        )[0]
        mcp.revert_mcp_configs({"mcp_servers": [skills_entry]})

        assert removed == [
            ("claude", mcp.SKILLS_MCP_SERVER_NAME),
            ("codex", mcp.SKILLS_MCP_SERVER_NAME),
        ]


class TestPurgeCrossWorkspaceSkillsEntry:
    @staticmethod
    def _capture_batched_writes(monkeypatch, clients, *, returns="all"):
        """Stub ``write_user_mcp_servers`` on each client module, recording ``(add, remove)`` and
        returning the names it "removed" so the caller reports only real removals: ``"all"`` = every
        requested name was present, ``"none"`` = the entries were already gone."""
        writes: dict[str, list[tuple[dict, set]]] = {c: [] for c in clients}

        def make(client):
            def _write(add, remove):
                writes[client].append((add, remove))
                return set(remove) if returns == "all" else set()

            return _write

        for client in clients:
            monkeypatch.setattr(getattr(mcp, client), "write_user_mcp_servers", make(client))
        return writes

    def test_global_flag_leaves_cross_workspace_residue(self, monkeypatch):
        # `ug configure --global` writes no per-user MCP registrations, removals included.
        foreign = {"name": "old", "url": "https://other.databricks.com/x", "clients": ["claude"]}
        state = {"workspace": WS, "mcp_servers": [foreign]}
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        writes = self._capture_batched_writes(monkeypatch, ["claude", "codex"])
        monkeypatch.setattr(mcp, "save_state", lambda s: pytest.fail("must not rewrite the record"))
        managed_files.set_machine_wide_only(True)

        mcp.purge_cross_workspace_mcp_residue(state, WS)

        assert all(calls == [] for calls in writes.values())
        assert state["mcp_servers"] == [foreign]

    def test_workspace_switch_removes_residue_once_per_client(self, monkeypatch):
        from ucode import state as state_mod

        monkeypatch.setattr(state_mod, "APP_DIR", state_mod.STATE_PATH.parent)
        monkeypatch.setattr(state_mod, "build_agent_state", lambda state: {})
        foreign = "https://other.databricks.com"
        skills_entry = mcp._resolve_skills_mcp_servers(
            foreign, ["claude", "codex"], _by_client(["claude", "codex"], ["a.b"]), []
        )[0]
        state_mod.save_state({"workspace": foreign, "mcp_servers": [skills_entry]})
        # configure_shared_state carries the previous workspace's entries into
        # the new bucket before invoking cleanup.
        state = state_mod.load_state()
        state["workspace"] = WS
        state["mcp_servers"] = [skills_entry]
        state_mod.save_state(state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        writes = self._capture_batched_writes(monkeypatch, ["claude", "codex"])

        mcp.purge_cross_workspace_mcp_residue(state, WS)

        # One batched user-scope removal per installed client (deduped across the foreign-host copy
        # and the previous workspace's record), instead of a CLI/config removal per (client, scope).
        for client in writes:
            assert writes[client] == [({}, {mcp.SKILLS_MCP_SERVER_NAME})]
        full = state_mod.load_full_state()
        # The copied entry is gone from the current bucket, and the previous workspace's own bucket
        # is preserved so switching back to it still recognizes the configured server.
        assert full["workspaces"][WS]["mcp_servers"] == []
        assert full["workspaces"][foreign]["mcp_servers"] == [skills_entry]

    def test_reports_residue_removed_from_other_workspace(self, monkeypatch, capsys):
        from ucode import state as state_mod

        monkeypatch.setattr(state_mod, "APP_DIR", state_mod.STATE_PATH.parent)
        monkeypatch.setattr(state_mod, "build_agent_state", lambda state: {})
        other = "https://other.databricks.com"
        entry = {"name": "databricks-sql", "url": f"{other}/api/2.0/mcp/sql", "clients": ["claude"]}
        state_mod.save_state({"workspace": other, "mcp_servers": [entry]})
        state = {"workspace": WS, "mcp_servers": []}
        state_mod.save_state(state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        writes = self._capture_batched_writes(monkeypatch, ["claude"])

        mcp.purge_cross_workspace_mcp_residue(state, WS)

        assert writes["claude"] == [({}, {"databricks-sql"})]
        out = _unwrap(capsys.readouterr().out)
        assert (
            "Removed 1 MCP entry left over from previously-configured workspaces: databricks-sql"
            in out
        )
        # The other workspace's bucket record is preserved for a later switch back.
        assert state_mod.load_full_state()["workspaces"][other]["mcp_servers"] == [entry]

    def test_repeat_run_silent_when_entries_already_removed(self, monkeypatch, capsys):
        from ucode import state as state_mod

        monkeypatch.setattr(state_mod, "APP_DIR", state_mod.STATE_PATH.parent)
        monkeypatch.setattr(state_mod, "build_agent_state", lambda state: {})
        other = "https://other.databricks.com"
        entry = {"name": "databricks-sql", "url": f"{other}/api/2.0/mcp/sql", "clients": ["claude"]}
        state_mod.save_state({"workspace": other, "mcp_servers": [entry]})
        state = {"workspace": WS, "mcp_servers": []}
        state_mod.save_state(state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        # The entry is already gone from Claude's config, so the batched write removes nothing.
        writes = self._capture_batched_writes(monkeypatch, ["claude"], returns="none")

        mcp.purge_cross_workspace_mcp_residue(state, WS)

        # The removal is still attempted (cheap), but nothing was actually removed, so there is no
        # warning to repeat on every run and the previous workspace's bucket stays intact.
        assert writes["claude"] == [({}, {"databricks-sql"})]
        assert "left over from previously-configured workspaces" not in _unwrap(
            capsys.readouterr().out
        )
        assert state_mod.load_full_state()["workspaces"][other]["mcp_servers"] == [entry]

    def test_skips_names_the_current_workspace_manages(self, monkeypatch, capsys):
        from ucode import state as state_mod

        monkeypatch.setattr(state_mod, "APP_DIR", state_mod.STATE_PATH.parent)
        monkeypatch.setattr(state_mod, "build_agent_state", lambda state: {})
        other = "https://other.databricks.com"
        shared = {"name": "system-ai-github", "url": f"{other}/x", "clients": ["claude"]}
        state_mod.save_state({"workspace": other, "mcp_servers": [shared]})
        # The current workspace registers the same-named server through its managed set (the
        # `system.ai` default lives in `managed_mcp_servers`).
        state = {
            "workspace": WS,
            "mcp_servers": [],
            "managed_mcp_servers": [{"name": "system-ai-github", "clients": ["claude"]}],
        }
        state_mod.save_state(state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        writes = self._capture_batched_writes(monkeypatch, ["claude"])

        mcp.purge_cross_workspace_mcp_residue(state, WS)

        # system-ai-github is the current workspace's own managed server, so it must NOT be treated
        # as cross-workspace residue — purging it would delete the live entry the reconcile just
        # added (keyed by name), churning and re-warning on every `configure`.
        assert writes["claude"] == []
        assert "left over from previously-configured workspaces" not in _unwrap(
            capsys.readouterr().out
        )

    def test_same_name_in_destination_only_protects_its_selected_client(self, monkeypatch):
        from ucode import state as state_mod

        monkeypatch.setattr(state_mod, "APP_DIR", state_mod.STATE_PATH.parent)
        monkeypatch.setattr(state_mod, "build_agent_state", lambda state: {})
        other = "https://other.databricks.com"
        old = {"name": "shared", "url": f"{other}/mcp", "clients": ["claude", "codex"]}
        selected = {"name": "shared", "url": f"{WS}/mcp", "clients": ["codex"]}
        state_mod.save_state({"workspace": other, "mcp_servers": [old]})
        state = {"workspace": WS, "mcp_servers": [selected]}
        state_mod.save_state(state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        writes = self._capture_batched_writes(monkeypatch, ["claude", "codex"])

        mcp.purge_cross_workspace_mcp_residue(state, WS)

        assert writes["claude"] == [({}, {"shared"})]
        assert writes["codex"] == []
        assert state_mod.load_state()["mcp_servers"] == [selected]

    @pytest.mark.parametrize(
        "failure",
        [RuntimeError("config is locked"), OSError("no such file"), None],
        ids=["runtime", "os", "timeout"],
    )
    def test_removal_failure_warns_and_continues(self, monkeypatch, capsys, failure):
        from ucode import state as state_mod

        monkeypatch.setattr(state_mod, "APP_DIR", state_mod.STATE_PATH.parent)
        monkeypatch.setattr(state_mod, "build_agent_state", lambda state: {})
        foreign = "https://other.databricks.com"
        skills_entry = mcp._resolve_skills_mcp_servers(
            foreign, ["claude", "codex"], _by_client(["claude", "codex"], ["a.b"]), []
        )[0]
        state = {"workspace": WS, "mcp_servers": [skills_entry]}
        state_mod.save_state(state)
        codex_writes: list[tuple[dict, set]] = []

        def claude_write(add, remove):
            raise mcp.subprocess.TimeoutExpired(["claude"], 5) if failure is None else failure

        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(mcp.claude, "write_user_mcp_servers", claude_write)
        monkeypatch.setattr(
            mcp.codex,
            "write_user_mcp_servers",
            lambda a, r: (codex_writes.append((a, r)), set(r))[1],
        )

        mcp.purge_cross_workspace_mcp_residue(state, WS)

        output = _unwrap(capsys.readouterr().out)
        # A client whose batched write fails is warned about; the others still complete.
        assert output.count("Failed to remove stale MCP entries from Claude Code") == 1
        assert codex_writes == [({}, {mcp.SKILLS_MCP_SERVER_NAME})]
        assert state_mod.load_state()["mcp_servers"] == []

    def test_drops_foreign_workspace_skills_entry(self, monkeypatch):
        saved_states: list[dict] = []
        foreign = "https://other.databricks.com"
        skills_entry = mcp._resolve_skills_mcp_servers(
            foreign, ["claude"], _by_client(["claude"], ["a.b"]), []
        )[0]
        # The skills URL carries a `?schema=` query; its host must still parse.
        assert mcp._mcp_entry_url_host(skills_entry) == "other.databricks.com"
        state = {"mcp_servers": [skills_entry]}

        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "load_full_state", lambda: {})
        writes = self._capture_batched_writes(monkeypatch, ["claude"])
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        mcp.purge_cross_workspace_mcp_residue(state, WS)

        assert writes["claude"] == [({}, {mcp.SKILLS_MCP_SERVER_NAME})]
        assert state["mcp_servers"] == []


class TestResolveManagedMcpServers:
    @pytest.fixture(autouse=True)
    def _no_real_token_lookup(self, monkeypatch):
        monkeypatch.setattr(mcp, "get_databricks_token", lambda *a, **k: "tok")

    def test_location_registers_the_whole_schema(self, monkeypatch):
        captured: dict = {}

        def fake_loc(ws, profile, clients, location, original, services=None):
            captured.update(location=location, services=services, original=original)
            return [{"name": "system-ai-a", "url": "u", "auth": "proxy", "clients": clients}]

        monkeypatch.setattr(mcp, "_resolve_location_mcp_servers", fake_loc)
        out = mcp._resolve_managed_mcp_servers(
            {"unity_catalog_location": "system.ai"}, WS, None, ["claude"]
        )
        assert captured["location"] == "system.ai"
        # No `services` narrowing (whole schema) and no `original_servers` (managed set is separate).
        assert captured["services"] is None
        assert captured["original"] == []
        assert [s["name"] for s in out] == ["system-ai-a"]

    def test_names_build_entries_directly_without_discovery(self, monkeypatch):
        # Explicit FQNs register without a ListMcpServices round-trip: the proxy URL is
        # deterministic from the name, so `ug configure` skips discovery (and the Atlas load a
        # per-schema listing would drive at scale).
        monkeypatch.setattr(
            mcp,
            "_resolve_location_mcp_servers",
            lambda *a, **k: pytest.fail("must not discover for explicit FQN names"),
        )
        out = mcp._resolve_managed_mcp_servers(
            {"names": ["system.ai.github", "system.ai.jira", "main.tools.foo"]},
            WS,
            None,
            ["claude", "codex"],
        )
        by_name = {s["name"]: s for s in out}
        assert set(by_name) == {"system-ai-github", "system-ai-jira", "main-tools-foo"}
        github = by_name["system-ai-github"]
        assert github["url"] == mcp.build_mcp_service_url(WS, "system.ai.github")
        assert github["auth"] == "proxy"
        assert github["clients"] == ["claude", "codex"]

    def test_duplicate_names_collapse_to_one_entry(self, monkeypatch):
        monkeypatch.setattr(
            mcp,
            "_resolve_location_mcp_servers",
            lambda *a, **k: pytest.fail("must not discover for explicit FQN names"),
        )
        out = mcp._resolve_managed_mcp_servers(
            {"names": ["system.ai.github", "system.ai.github"]}, WS, None, ["claude"]
        )
        assert [s["name"] for s in out] == ["system-ai-github"]

    def test_malformed_names_are_skipped_with_a_warning(self, monkeypatch):
        # A bare (`github`) or over-qualified (`a.b.c.d`) name isn't a full FQN and can't be
        # located under a single `<catalog>.<schema>`. Skip it with a warning rather than failing,
        # so one admin typo never blocks the developer from the valid entries.
        warned: list[str] = []
        monkeypatch.setattr(mcp, "print_warning", lambda msg: warned.append(msg))
        monkeypatch.setattr(
            mcp,
            "_resolve_location_mcp_servers",
            lambda ws, profile, clients, location, original, services=None: [
                {"name": n.replace(".", "-"), "url": "u", "auth": "proxy", "clients": clients}
                for n in sorted(services)
            ],
        )
        out = mcp._resolve_managed_mcp_servers(
            {"names": ["github", "a.b.c.d", "system.ai.slack"]}, WS, None, ["claude"]
        )
        assert {s["name"] for s in out} == {"system-ai-slack"}
        assert warned and "github" in warned[0] and "a.b.c.d" in warned[0]

    def test_all_malformed_names_returns_empty_without_discovery(self, monkeypatch):
        monkeypatch.setattr(mcp, "print_warning", lambda msg: None)
        monkeypatch.setattr(
            mcp,
            "_resolve_location_mcp_servers",
            lambda *a, **k: pytest.fail("must not discover when every name is malformed"),
        )
        assert (
            mcp._resolve_managed_mcp_servers({"names": ["github", "a.b.c.d"]}, WS, None, ["c"])
            == []
        )

    def test_empty_selector_returns_empty(self):
        assert mcp._resolve_managed_mcp_servers({}, WS, None, ["claude"]) == []

    @staticmethod
    def _fake_schema_listing(listings: dict[str, list[str]], discovered: list[str]):
        """A `_resolve_location_mcp_servers` stand-in that serves fixed per-schema listings."""

        def fake_loc(ws, profile, clients, location, original, services=None, **kwargs):
            assert original == [] and services is None
            # `sources` discovery must not accept a partial listing.
            assert kwargs.get("strict_listing") is True
            discovered.append(location)
            return [
                {"name": n.replace(".", "-"), "url": "u", "auth": "proxy", "clients": clients}
                for n in listings[location]
            ]

        return fake_loc

    def test_sources_register_every_listed_schema(self, monkeypatch):
        # The common case: keep `system.ai` and add a team schema in one managed config.
        discovered: list[str] = []
        monkeypatch.setattr(
            mcp,
            "_resolve_location_mcp_servers",
            self._fake_schema_listing(
                {"system.ai": ["system.ai.github"], "main.exa": ["main.exa.search"]}, discovered
            ),
        )
        out = mcp._resolve_managed_mcp_servers(
            {"sources": ["system.ai.*", "main.exa.*"]}, WS, None, ["claude"]
        )
        assert sorted(discovered) == ["main.exa", "system.ai"]
        assert {s["name"] for s in out} == {"system-ai-github", "main-exa-search"}

    def test_sources_mix_a_schema_with_a_single_named_service(self, monkeypatch):
        # Exact names in `sources` build directly; only the `.*` pattern drives discovery.
        discovered: list[str] = []
        monkeypatch.setattr(
            mcp,
            "_resolve_location_mcp_servers",
            self._fake_schema_listing({"system.ai": ["system.ai.github"]}, discovered),
        )
        out = mcp._resolve_managed_mcp_servers(
            {"sources": ["system.ai.*", "main.tools.foo"]}, WS, None, ["claude", "codex"]
        )
        assert discovered == ["system.ai"]
        by_name = {s["name"]: s for s in out}
        assert set(by_name) == {"system-ai-github", "main-tools-foo"}
        assert by_name["main-tools-foo"]["url"] == mcp.build_mcp_service_url(WS, "main.tools.foo")
        assert by_name["main-tools-foo"]["clients"] == ["claude", "codex"]

    def test_sources_register_a_service_once_when_a_pattern_also_covers_it(self, monkeypatch):
        discovered: list[str] = []
        monkeypatch.setattr(
            mcp,
            "_resolve_location_mcp_servers",
            self._fake_schema_listing({"system.ai": ["system.ai.github"]}, discovered),
        )
        out = mcp._resolve_managed_mcp_servers(
            {"sources": ["system.ai.*", "system.ai.github", "system.ai.*"]}, WS, None, ["claude"]
        )
        assert [s["name"] for s in out] == ["system-ai-github"]
        assert discovered == ["system.ai"]

    def test_sources_skip_malformed_entries_with_a_warning(self, monkeypatch):
        warned: list[str] = []
        monkeypatch.setattr(mcp, "print_warning", lambda msg: warned.append(msg))
        monkeypatch.setattr(
            mcp,
            "_resolve_location_mcp_servers",
            lambda *a, **k: pytest.fail("no valid schema pattern to discover"),
        )
        bad = ["system.*", "a.b.c.d", "*", "main.tools.c*", "a.*.*", "a. b.c", "a .b.*"]
        out = mcp._resolve_managed_mcp_servers(
            {"sources": [*bad, "system.ai.slack"]}, WS, None, ["claude"]
        )
        assert [s["name"] for s in out] == ["system-ai-slack"]
        assert len(warned) == 1 and all(entry in warned[0] for entry in bad)

    def test_sources_skip_a_schema_the_listing_api_reports_missing(self, monkeypatch):
        # Goes through the real location resolver: the listing API's HTTP 404 for one schema must be
        # skipped while the other schema and the exact name register, and the token is used as given.
        warned: list[str] = []
        listed: list[tuple[str, str]] = []
        monkeypatch.setattr(mcp, "print_warning", lambda msg: warned.append(msg))
        monkeypatch.setattr(
            mcp,
            "get_databricks_token",
            lambda *a, **k: pytest.fail("must use the caller's token"),
        )

        def fake_list(workspace, token, parent, **kwargs):
            assert kwargs.get("strict") is True
            listed.append((parent, token))
            if parent == "main.typo":
                return [], "HTTP 404 Not Found: NOT_FOUND"
            return ["system.ai.github"], None

        monkeypatch.setattr(mcp, "list_mcp_services", fake_list)
        out = mcp._resolve_managed_mcp_servers(
            {"sources": ["system.ai.*", "main.typo.*", "main.tools.foo"]},
            WS,
            None,
            ["claude"],
            token="tok",
        )
        assert sorted(listed) == [("main.typo", "tok"), ("system.ai", "tok")]
        assert {s["name"] for s in out} == {"system-ai-github", "main-tools-foo"}
        assert len(warned) == 1 and "main.typo" in warned[0]

    @staticmethod
    def _two_page_listing_that_fails_on_page_two(monkeypatch):
        """Serve `system.ai` as page 1 (`system.ai.github`) then fail page 2 with HTTP 500."""
        import ucode.databricks as db_mod

        def fake_get(url, token, timeout=30, **kwargs):
            if "page_token" in url:
                return None, "HTTP 500 Internal Server Error"
            return {"mcp_services": [{"name": "system.ai.github"}], "next_page_token": "p2"}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

    def test_sources_fail_on_a_later_page_error_instead_of_registering_a_partial_set(
        self, monkeypatch
    ):
        # A first page followed by a failed page is an incomplete listing; registering it would
        # unregister the servers on the unseen pages, so the resolve fails and nothing changes.
        self._two_page_listing_that_fails_on_page_two(monkeypatch)
        with pytest.raises(RuntimeError, match="HTTP 500"):
            mcp._resolve_managed_mcp_servers(
                {"sources": ["system.ai.*"]}, WS, None, ["claude"], token="tok"
            )

    def test_sources_fail_when_a_later_page_returns_404(self, monkeypatch):
        # A 404 on page 2 is an incomplete listing, not a missing schema, so the schema's servers
        # must not be dropped.
        import ucode.databricks as db_mod

        def fake_get(url, token, timeout=30, **kwargs):
            if "page_token" in url:
                return None, "HTTP 404 Not Found: NOT_FOUND"
            return {"mcp_services": [{"name": "system.ai.github"}], "next_page_token": "p2"}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        with pytest.raises(RuntimeError, match="incomplete listing") as excinfo:
            mcp._resolve_managed_mcp_servers(
                {"sources": ["system.ai.*"]}, WS, None, ["claude"], token="tok"
            )
        assert not isinstance(excinfo.value, mcp.McpLocationNotFound)

    def test_sources_fail_when_every_schema_is_missing(self, monkeypatch):
        # With nothing left to register, a missing schema fails like a missing single location, so
        # reconcile keeps the servers already registered instead of removing them all.
        monkeypatch.setattr(mcp, "print_warning", lambda msg: None)
        monkeypatch.setattr(
            mcp, "list_mcp_services", lambda *a, **k: ([], "HTTP 404 Not Found: NOT_FOUND")
        )
        with pytest.raises(mcp.McpLocationNotFound):
            mcp._resolve_managed_mcp_servers(
                {"sources": ["main.typo.*", "main.gone.*"]}, WS, None, ["claude"], token="tok"
            )

    def test_sources_treat_a_later_page_rate_limit_as_rate_limited(self, monkeypatch):
        # A later-page 429 keeps the rate-limit handling (skip this run quietly), not a generic error.
        import ucode.databricks as db_mod

        def fake_get(url, token, timeout=30, **kwargs):
            if "page_token" in url:
                return None, "HTTP 429 Too Many Requests"
            return {"mcp_services": [{"name": "system.ai.github"}], "next_page_token": "p2"}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        with pytest.raises(mcp.McpServiceListingRateLimited):
            mcp._resolve_managed_mcp_servers(
                {"sources": ["system.ai.*"]}, WS, None, ["claude"], token="tok"
            )

    def test_names_warn_when_two_services_share_an_entry_name(self, monkeypatch):
        warned: list[str] = []
        monkeypatch.setattr(mcp, "print_warning", lambda msg: warned.append(msg))
        out = mcp._resolve_managed_mcp_servers(
            {"names": ["main.a-b.c", "main.a.b-c"]}, WS, None, ["claude"]
        )
        assert [s["url"] for s in out] == [mcp.build_mcp_service_url(WS, "main.a-b.c")]
        assert len(warned) == 1 and "main.a.b-c" in warned[0]

    def test_sources_warn_when_two_services_share_an_entry_name(self, monkeypatch):
        warned: list[str] = []
        monkeypatch.setattr(mcp, "print_warning", lambda msg: warned.append(msg))
        monkeypatch.setattr(
            mcp,
            "_resolve_location_mcp_servers",
            lambda *a, **k: pytest.fail("exact names need no discovery"),
        )
        out = mcp._resolve_managed_mcp_servers(
            {"sources": ["main.a-b.c", "main.a.b-c"]}, WS, None, ["claude"]
        )
        assert [s["url"] for s in out] == [mcp.build_mcp_service_url(WS, "main.a-b.c")]
        assert len(warned) == 1 and "main-a-b-c" in warned[0]

    # The deprecated single location keeps the lenient paging it always had: on a failed later
    # page it registers the pages it got. Only `sources` requires a complete listing.
    def test_location_keeps_its_lenient_paging(self, monkeypatch):
        self._two_page_listing_that_fails_on_page_two(monkeypatch)
        out = mcp._resolve_managed_mcp_servers(
            {"unity_catalog_location": "system.ai"}, WS, None, ["claude"], token="tok"
        )
        assert [s["name"] for s in out] == ["system-ai-github"]

    def test_sources_propagate_other_discovery_failures(self, monkeypatch):
        # Only a missing schema is skipped; any other failure must not yield a partial set.
        def fake_loc(ws, profile, clients, location, original, services=None, **kwargs):
            raise RuntimeError(f"Failed to list MCP services at `{location}`: HTTP 500")

        monkeypatch.setattr(mcp, "_resolve_location_mcp_servers", fake_loc)
        with pytest.raises(RuntimeError, match="HTTP 500"):
            mcp._resolve_managed_mcp_servers(
                {"sources": ["system.ai.*", "main.tools.foo"]}, WS, None, ["claude"]
            )

    def test_sources_take_precedence_over_a_location(self, monkeypatch):
        discovered: list[str] = []
        monkeypatch.setattr(
            mcp,
            "_resolve_location_mcp_servers",
            self._fake_schema_listing({"main.exa": ["main.exa.search"]}, discovered),
        )
        out = mcp._resolve_managed_mcp_servers(
            {"sources": ["main.exa.*"], "unity_catalog_location": "system.ai"},
            WS,
            None,
            ["claude"],
        )
        assert discovered == ["main.exa"]
        assert [s["name"] for s in out] == ["main-exa-search"]

    def test_sources_propagate_a_rate_limited_schema(self, monkeypatch):
        # A partial result would unregister the rate-limited schema's servers, so the whole resolve
        # fails the same way a single location does and the caller skips MCP setup this run.
        def fake_loc(ws, profile, clients, location, original, services=None, **kwargs):
            if location == "main.exa":
                raise mcp.McpServiceListingRateLimited(location)
            return [{"name": "system-ai-github", "url": "u", "auth": "proxy", "clients": clients}]

        monkeypatch.setattr(mcp, "_resolve_location_mcp_servers", fake_loc)
        with pytest.raises(mcp.McpServiceListingRateLimited):
            mcp._resolve_managed_mcp_servers(
                {"sources": ["system.ai.*", "main.exa.*"]}, WS, None, ["claude"]
            )


class TestReconcileManagedMcpServers:
    def test_other_agent_launch_ignores_codex_machine_conflict(self, tmp_path, monkeypatch):
        from ucode import state as state_mod

        old, current = "https://old.example.com", "https://current.example.com"
        name = "system-ai-github"
        path = tmp_path / "claude.json"
        monkeypatch.setattr(mcp.claude, "CLAUDE_CODE_CONFIG_PATH", path)
        monkeypatch.setattr(mcp, "load_state", lambda: {"workspace": current, "profile": None})
        monkeypatch.setattr(mcp, "save_state", lambda state: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(mcp, "configured_mcp_clients", lambda *args: ["claude", "codex"])
        monkeypatch.setattr(
            mcp,
            "setup_mcp_clients",
            lambda *args, **kwargs: (current, None, ["claude", "codex"]),
        )
        monkeypatch.setattr(
            mcp,
            "_resolve_managed_mcp_servers",
            lambda *args: [{"name": name, "url": f"{current}/mcp", "clients": ["claude", "codex"]}],
        )
        monkeypatch.setattr(mcp, "_oauth_http_client", lambda *args, **kwargs: None)
        monkeypatch.setattr(mcp, "_managed_connection_login_requirements", lambda *args: {})
        monkeypatch.setattr(mcp, "published_agent_config_used", lambda: False)
        monkeypatch.setattr(mcp, "machine_wide_only", lambda: False)
        monkeypatch.setattr(
            mcp.codex,
            "read_managed_mcp_urls",
            lambda workspace=None: {name: f"{old}/mcp"} if workspace is None else {},
        )
        codex_writes = []
        monkeypatch.setattr(
            mcp.codex,
            "write_user_mcp_servers",
            lambda *args: codex_writes.append(args),
        )

        mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": [name]}},
            {"claude", "codex"},
            user_only=True,
            launch_agent="claude",
        )
        assert name in json.loads(path.read_text())["mcpServers"]
        assert codex_writes == []
        assert state_mod.user_mcp_delivery_pending()
        with pytest.raises(mcp.ManagedMcpNativeConflict, match="Run `ug configure`"):
            mcp.reconcile_managed_mcp_servers(
                {"mcp_servers": {"names": [name]}},
                {"claude", "codex"},
                user_only=True,
                launch_agent="codex",
            )

    def test_partial_user_write_is_removed_on_workspace_switch(self, tmp_path, monkeypatch):
        from ucode import state as state_mod

        old, new = "https://old.example.com", "https://new.example.com"
        path = tmp_path / "claude.json"
        monkeypatch.setattr(mcp.claude, "CLAUDE_CODE_CONFIG_PATH", path)
        monkeypatch.setattr(mcp, "load_state", lambda: {"workspace": old, "profile": None})
        monkeypatch.setattr(mcp, "save_state", lambda state: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(mcp, "configured_mcp_clients", lambda *args: ["claude", "codex"])
        monkeypatch.setattr(
            mcp,
            "setup_mcp_clients",
            lambda *args, **kwargs: (old, None, ["claude", "codex"]),
        )
        monkeypatch.setattr(
            mcp,
            "_resolve_managed_mcp_servers",
            lambda *args: [
                {"name": "old-tool", "url": f"{old}/mcp", "clients": ["claude", "codex"]}
            ],
        )
        monkeypatch.setattr(mcp, "_oauth_http_client", lambda *args, **kwargs: None)
        monkeypatch.setattr(mcp, "_managed_connection_login_requirements", lambda *args: {})
        monkeypatch.setattr(mcp, "published_agent_config_used", lambda: False)
        monkeypatch.setattr(mcp, "machine_wide_only", lambda: False)
        monkeypatch.setattr(mcp.codex, "read_managed_mcp_urls", lambda *args: {})

        def codex_write(adds, removes):
            if adds:
                raise OSError("Codex write failed")
            return removes

        monkeypatch.setattr(mcp.codex, "write_user_mcp_servers", codex_write)
        with pytest.raises(OSError, match="Codex write failed"):
            mcp.reconcile_managed_mcp_servers(
                {"mcp_servers": {"names": ["old-tool"]}},
                {"claude", "codex"},
                user_only=True,
            )

        assert "old-tool" in json.loads(path.read_text())["mcpServers"]
        assert state_mod.user_mcp_delivery_pending()
        assert state_mod.load_user_mcp_delivery().workspace == old
        mcp.clear_previous_workspace_user_mcp_servers({"workspace": new})
        assert json.loads(path.read_text())["mcpServers"] == {}
        assert state_mod.load_user_mcp_delivery() == (new, [])
        assert not state_mod.user_mcp_delivery_pending()

    def test_failed_switch_retains_source_workspace_for_launch_cleanup(self, tmp_path, monkeypatch):
        from ucode import state as state_mod

        old, new = "https://old.example.com", "https://new.example.com"
        old_server = {"name": "old-tool", "url": f"{old}/mcp", "clients": ["claude"]}
        new_server = {"name": "new-tool", "url": f"{new}/mcp", "clients": ["claude"]}
        state_mod.save_user_mcp_delivery(old, [old_server])
        path = tmp_path / "claude.json"
        path.write_text(json.dumps({"mcpServers": {"old-tool": {"command": "ug"}}}))
        monkeypatch.setattr(mcp.claude, "CLAUDE_CODE_CONFIG_PATH", path)
        monkeypatch.setattr(mcp, "load_state", lambda: {"workspace": new, "profile": None})
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "configured_mcp_clients", lambda *args: ["claude"])
        monkeypatch.setattr(
            mcp, "setup_mcp_clients", lambda *args, **kwargs: (new, None, ["claude"])
        )
        monkeypatch.setattr(mcp, "_resolve_managed_mcp_servers", lambda *args: [new_server])
        monkeypatch.setattr(mcp, "_oauth_http_client", lambda *args, **kwargs: None)
        monkeypatch.setattr(mcp, "_managed_connection_login_requirements", lambda *args: {})
        monkeypatch.setattr(mcp, "published_agent_config_used", lambda: False)
        monkeypatch.setattr(mcp, "machine_wide_only", lambda: False)
        monkeypatch.setattr(mcp.claude, "reconcile_managed_mcp", lambda *args, **kwargs: False)
        apply = mcp.apply_mcp_server_changes
        monkeypatch.setattr(
            mcp,
            "apply_mcp_server_changes",
            lambda *args, **kwargs: (_ for _ in ()).throw(OSError("write failed")),
        )
        with pytest.raises(OSError, match="write failed"):
            mcp.reconcile_managed_mcp_servers({"mcp_servers": {"names": ["new-tool"]}}, {"claude"})
        assert state_mod.load_user_mcp_delivery().workspace == old
        assert state_mod.user_mcp_delivery_pending()

        monkeypatch.setattr(mcp, "apply_mcp_server_changes", apply)
        mcp.clear_previous_workspace_user_mcp_servers({"workspace": new})
        assert json.loads(path.read_text())["mcpServers"] == {}
        assert state_mod.load_user_mcp_delivery() == (new, [])

    def test_pending_switch_cleanup_when_returning_to_source(self, tmp_path, monkeypatch):
        from ucode import state as state_mod

        old, new = "https://old.example.com", "https://new.example.com"
        servers = [
            {"name": "old-tool", "url": f"{old}/mcp", "clients": ["claude"]},
            {"name": "new-tool", "url": f"{new}/mcp", "clients": ["claude"]},
        ]
        state_mod.save_pending_user_mcp_delivery(old, servers, target=new)
        path = tmp_path / "claude.json"
        path.write_text(
            json.dumps(
                {"mcpServers": {name: {"command": "ug"} for name in ("old-tool", "new-tool")}}
            )
        )
        monkeypatch.setattr(mcp.claude, "CLAUDE_CODE_CONFIG_PATH", path)

        mcp.clear_previous_workspace_user_mcp_servers({"workspace": old})

        assert json.loads(path.read_text())["mcpServers"] == {}
        assert state_mod.load_user_mcp_delivery() == (old, [])
        assert not state_mod.user_mcp_delivery_pending()

    def test_pending_same_workspace_reapplies_after_partial_write(self, monkeypatch):
        from ucode import state as state_mod

        server = {"name": "tool", "url": f"{WS}/mcp", "clients": ["claude"]}
        state_mod.save_pending_user_mcp_delivery(WS, [server])
        monkeypatch.setattr(mcp, "load_state", lambda: {"workspace": WS, "profile": None})
        monkeypatch.setattr(mcp, "save_state", lambda state: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "configured_mcp_clients", lambda *args: ["claude"])
        monkeypatch.setattr(
            mcp, "setup_mcp_clients", lambda *args, **kwargs: (WS, None, ["claude"])
        )
        monkeypatch.setattr(mcp, "_resolve_managed_mcp_servers", lambda *args: [server])
        monkeypatch.setattr(mcp, "_oauth_http_client", lambda *args, **kwargs: None)
        monkeypatch.setattr(mcp, "_managed_connection_login_requirements", lambda *args: {})
        monkeypatch.setattr(mcp, "published_agent_config_used", lambda: False)
        monkeypatch.setattr(mcp, "machine_wide_only", lambda: False)
        applied = []
        monkeypatch.setattr(
            mcp,
            "apply_mcp_server_changes",
            lambda *args, **kwargs: applied.append(kwargs["force_reapply"]),
        )

        mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["tool"]}}, {"claude"}, user_only=True
        )

        assert applied == [True]
        assert state_mod.load_user_mcp_delivery() == (WS, [server])
        assert not state_mod.user_mcp_delivery_pending()

    def test_cross_workspace_launch_removes_user_entries_without_discovery(
        self, tmp_path, monkeypatch
    ):
        old, new = "https://old.example.com", "https://new.example.com"
        path = tmp_path / "claude.json"
        path.write_text(json.dumps({"mcpServers": {"old-tool": {"command": "ug"}}}))
        previous = [{"name": "old-tool", "url": f"{old}/mcp", "clients": ["claude"]}]
        delivery = [(old, previous)]
        monkeypatch.setattr(mcp.claude, "CLAUDE_CODE_CONFIG_PATH", path)
        monkeypatch.setattr(mcp, "load_user_mcp_delivery", lambda: delivery[0])
        monkeypatch.setattr(
            mcp,
            "save_user_mcp_delivery",
            lambda workspace, servers: delivery.__setitem__(0, (workspace, servers)),
        )

        mcp.clear_previous_workspace_user_mcp_servers({"workspace": new})

        assert json.loads(path.read_text())["mcpServers"] == {}
        assert delivery[0] == (new, [])

    def test_cross_workspace_cleanup_failure_keeps_delivery_for_retry(self, monkeypatch):
        old, new = "https://old.example.com", "https://new.example.com"
        previous = [{"name": "old-tool", "url": f"{old}/mcp", "clients": ["claude"]}]
        monkeypatch.setattr(mcp, "load_user_mcp_delivery", lambda: (old, previous))
        monkeypatch.setattr(
            mcp,
            "apply_mcp_server_changes",
            lambda *args, **kwargs: (_ for _ in ()).throw(OSError("write denied")),
        )
        monkeypatch.setattr(
            mcp,
            "save_user_mcp_delivery",
            lambda *args: pytest.fail("failed cleanup must retain the old delivery marker"),
        )

        with pytest.raises(OSError, match="write denied"):
            mcp.clear_previous_workspace_user_mcp_servers({"workspace": new})

    def test_cross_workspace_cleanup_restores_destination_name_for_other_agent(self, monkeypatch):
        old, new = "https://old.example.com", "https://new.example.com"
        previous = [{"name": "shared", "url": f"{old}/mcp", "clients": ["claude"]}]
        selected = {"name": "shared", "url": f"{new}/mcp", "clients": ["codex"]}
        writes = []
        delivery = []
        monkeypatch.setattr(mcp, "load_user_mcp_delivery", lambda: (old, previous))
        monkeypatch.setattr(
            mcp,
            "apply_mcp_server_changes",
            lambda before, after, *a, **kw: writes.append((before, after)),
        )
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(mcp, "managed_mcp_server_names", lambda *a: set())
        monkeypatch.setattr(
            mcp,
            "save_user_mcp_delivery",
            lambda workspace, servers: delivery.append((workspace, servers)),
        )

        mcp.clear_previous_workspace_user_mcp_servers({"workspace": new, "mcp_servers": [selected]})

        assert writes == [(previous, []), ([], [selected])]
        assert delivery == [(new, [])]

    def test_user_scope_tracks_shared_delivery_across_workspace_switches(
        self, tmp_path, monkeypatch
    ):
        import copy

        a = "https://a.example.com"
        b = "https://b.example.com"
        states = {
            a: {"workspace": a, "profile": None, "managed_mcp_servers": []},
            b: {"workspace": b, "profile": None, "managed_mcp_servers": []},
        }
        active = [a]
        delivery: list[tuple[str | None, list[dict]]] = [(None, [])]
        path = tmp_path / "claude.json"
        monkeypatch.setattr(mcp.claude, "CLAUDE_CODE_CONFIG_PATH", path)
        monkeypatch.setattr(mcp, "load_state", lambda: states[active[0]])
        monkeypatch.setattr(mcp, "save_state", lambda state: None)
        monkeypatch.setattr(mcp, "load_user_mcp_delivery", lambda: delivery[0])
        monkeypatch.setattr(
            mcp,
            "save_user_mcp_delivery",
            lambda workspace, servers: delivery.__setitem__(0, (workspace, copy.deepcopy(servers))),
        )
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "configured_mcp_clients", lambda *args: ["claude"])
        monkeypatch.setattr(
            mcp,
            "setup_mcp_clients",
            lambda state, *args, **kwargs: (state["workspace"], None, ["claude"]),
        )
        monkeypatch.setattr(mcp, "_oauth_http_client", lambda *args, **kwargs: None)
        monkeypatch.setattr(mcp, "_managed_connection_login_requirements", lambda *args: {})
        monkeypatch.setattr(mcp.claude, "read_managed_mcp_urls", lambda *args: {})
        monkeypatch.setattr(mcp, "published_agent_config_used", lambda: False)
        monkeypatch.setattr(mcp, "machine_wide_only", lambda: False)

        def resolve(selector, workspace, profile, clients):
            return [
                {"name": "shared", "url": "https://shared.example.com/mcp", "clients": clients},
                {
                    "name": "a-only" if workspace == a else "b-only",
                    "url": f"{workspace}/mcp/unique",
                    "clients": clients,
                },
            ]

        monkeypatch.setattr(mcp, "_resolve_managed_mcp_servers", resolve)
        for workspace, other in ((a, "b-only"), (b, "a-only"), (a, "b-only")):
            active[0] = workspace
            mcp.reconcile_managed_mcp_servers(
                {"mcp_servers": {"names": ["shared"]}}, {"claude"}, user_only=True
            )
            servers = json.loads(path.read_text())["mcpServers"]
            assert set(servers) == {"shared", "a-only" if workspace == a else "b-only"}
            assert workspace in str(servers["shared"])
            assert other not in servers
            assert delivery[0][0] == workspace

        project_file = tmp_path / ".mcp.json"
        project_file.write_text(
            json.dumps({"mcpServers": {"shared": {"url": "https://project/mcp"}}})
        )
        monkeypatch.chdir(tmp_path)
        active[0] = b
        mcp.reconcile_managed_mcp_servers({}, set(), user_only=True)
        assert json.loads(path.read_text())["mcpServers"] == {}
        assert json.loads(project_file.read_text())["mcpServers"]["shared"] == {
            "url": "https://project/mcp"
        }
        assert delivery[0] == (b, [])

    def _wire(self, monkeypatch, *, state, configured, resolved, applied, saved, setup_calls):
        monkeypatch.setattr(mcp, "load_state", lambda: state)
        monkeypatch.setattr(mcp, "save_state", lambda s: saved.update(s))
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(mcp, "configured_mcp_clients", lambda s, installed: list(configured))

        def fake_setup(s, section, **kw):
            setup_calls.append(kw.get("agents"))
            return WS, None, sorted(kw.get("agents"))

        monkeypatch.setattr(mcp, "setup_mcp_clients", fake_setup)
        monkeypatch.setattr(
            mcp,
            "_resolve_managed_mcp_servers",
            lambda selector, ws, profile, clients: [dict(s, clients=clients) for s in resolved],
        )
        monkeypatch.setattr(
            mcp,
            "apply_mcp_server_changes",
            lambda prev, working, clients, ws, profile, **kw: applied.update(
                prev=prev, working=working, clients=clients
            ),
        )

    def test_missing_delivery_record_reapplies_saved_user_entries(self, monkeypatch):
        server = {"name": "tool", "url": f"{WS}/mcp", "clients": ["claude"]}
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": [server]}
        applied: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude"],
            resolved=[server],
            applied=applied,
            saved={},
            setup_calls=[],
        )
        monkeypatch.setattr(mcp, "load_user_mcp_delivery", lambda: (None, []))
        monkeypatch.setattr(
            mcp,
            "apply_mcp_server_changes",
            lambda *args, **kwargs: applied.update(force_reapply=kwargs["force_reapply"]),
        )

        mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.github"]}},
            {"claude"},
            user_only=True,
            launch_agent="claude",
        )

        assert applied["force_reapply"] is True

    def test_configure_keeps_pending_record_when_cleanup_fails(self, monkeypatch, capsys):
        previous = {"name": "tool", "url": f"{WS}/mcp", "clients": ["claude"]}
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": [previous]}
        applied: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude", "codex"],
            resolved=[previous],
            applied=applied,
            saved={},
            setup_calls=[],
        )
        pending = []
        completed = []
        monkeypatch.setattr(mcp, "load_user_mcp_delivery", lambda: (WS, [previous]))
        monkeypatch.setattr(mcp, "published_agent_config_used", lambda: True)
        monkeypatch.setattr(mcp.claude, "managed_mcp_uses_managed_file", lambda *a, **kw: True)
        monkeypatch.setattr(mcp.codex, "managed_mcp_uses_managed_file", lambda: False)
        monkeypatch.setattr(
            mcp,
            "_agent_managed_file_entries",
            lambda *a, **kw: {"tool": {"url": previous["url"]}},
        )
        monkeypatch.setattr(mcp.claude, "reconcile_managed_mcp", lambda *a, **kw: True)
        monkeypatch.setattr(mcp.codex, "reconcile_managed_mcp", lambda *a, **kw: False)
        monkeypatch.setattr(
            mcp.claude, "read_managed_mcp_urls", lambda *a: {"tool": previous["url"]}
        )
        monkeypatch.setattr(mcp.codex, "read_managed_mcp_urls", lambda *a: {})
        monkeypatch.setattr(
            mcp,
            "save_pending_user_mcp_delivery",
            lambda *a, **kw: pending.append((a, kw)),
        )
        monkeypatch.setattr(mcp, "save_user_mcp_delivery", lambda *a: completed.append(a))
        monkeypatch.setattr(
            mcp,
            "_batch_remove_stale_servers",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("Claude config locked")),
        )

        mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.github"]}}, {"claude", "codex"}
        )

        assert applied["working"] == [dict(previous, clients=["codex"])]
        assert pending and not completed
        assert "Claude config locked" in _unwrap(capsys.readouterr().out)

    def test_failed_cleanup_names_every_client(self, monkeypatch):
        monkeypatch.setattr(
            mcp.claude,
            "write_user_mcp_servers",
            lambda *a: (_ for _ in ()).throw(RuntimeError("Claude config locked")),
        )
        monkeypatch.setattr(
            mcp.codex,
            "write_user_mcp_servers",
            lambda *a: (_ for _ in ()).throw(RuntimeError("Codex config locked")),
        )

        with pytest.raises(RuntimeError) as excinfo:
            mcp._batch_remove_stale_servers(
                {"claude": {"tool"}, "codex": {"tool"}}, fail_closed=True
            )

        assert "Claude Code: Claude config locked" in str(excinfo.value)
        assert "Codex: Codex config locked" in str(excinfo.value)

    def test_registers_for_enabled_mcp_clients(self, monkeypatch):
        # Both selector shapes reach reconcile the same way (resolution is unit-tested separately),
        # so a `names` config drives registration for every enabled MCP-client agent.
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": []}
        applied: dict = {}
        saved: dict = {}
        setup_calls: list = []
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude", "codex"],
            resolved=[{"name": "system-ai-github", "url": "u", "auth": "proxy"}],
            applied=applied,
            saved=saved,
            setup_calls=setup_calls,
        )
        out = mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.github"]}}, {"claude", "codex"}
        )
        assert setup_calls == [{"claude", "codex"}]
        assert [s["name"] for s in out] == ["system-ai-github"]
        assert out[0]["clients"] == ["claude", "codex"]
        assert applied["prev"] == [] and applied["working"] == out
        assert saved["managed_mcp_servers"] == out

    @pytest.mark.parametrize("same_url", [True, False])
    def test_first_launch_registers_only_entries_missing_from_machine_file(
        self, monkeypatch, same_url
    ):
        native_url = f"{WS}/ai-gateway/mcp-services/system.ai.github"
        static_url = f"{WS}/ai-gateway/mcp-services/system.ai.web_search"
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": []}
        applied: dict = {}
        saved: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude"],
            resolved=[
                {"name": "system-ai-github", "url": native_url},
                {"name": "system-ai-web_search", "url": static_url},
            ],
            applied=applied,
            saved=saved,
            setup_calls=[],
        )
        monkeypatch.setattr(mcp, "published_agent_config_used", lambda: False)
        monkeypatch.setattr(mcp, "_oauth_http_client", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            mcp.claude,
            "read_managed_mcp_urls",
            lambda *_a: {"system-ai-github": native_url if same_url else f"{WS}/other"},
        )
        monkeypatch.setattr(
            mcp.claude,
            "reconcile_managed_mcp",
            lambda *args, **kwargs: pytest.fail("first launch must not write machine settings"),
        )
        result = mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.github", "system.ai.web_search"]}},
            {"claude"},
            user_only=True,
        )
        assert len(result) == 2
        expected = ["system-ai-github", "system-ai-web_search"]
        assert [entry["name"] for entry in applied["working"]] == expected
        assert [entry["name"] for entry in saved["managed_mcp_servers"]] == expected

    @pytest.mark.parametrize("client", ["claude", "codex"])
    @pytest.mark.parametrize("published", [True, False], ids=["published_config", "first_launch"])
    @pytest.mark.parametrize("same_url", [True, False])
    def test_user_fallback_moves_to_managed_file_only_for_matching_url(
        self, monkeypatch, same_url, published, client
    ):
        url = f"{WS}/ai-gateway/mcp-services/system.ai.github"
        previous = {"name": "system-ai-github", "url": url, "clients": [client]}
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": [previous]}
        applied: dict = {}
        saved: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=[client],
            resolved=[{"name": "system-ai-github", "url": url}],
            applied=applied,
            saved=saved,
            setup_calls=[],
        )
        monkeypatch.setattr(mcp, "published_agent_config_used", lambda: published)
        module = getattr(mcp, client)
        monkeypatch.setattr(module, "managed_mcp_uses_managed_file", lambda *a, **kw: False)
        monkeypatch.setattr(module, "reconcile_managed_mcp", lambda *a, **kw: False)
        monkeypatch.setattr(
            module,
            "read_managed_mcp_urls",
            lambda *_a: {"system-ai-github": url if same_url else f"{WS}/other"},
        )
        removed: list[tuple[dict, set[str]]] = []
        monkeypatch.setattr(
            module, "write_user_mcp_servers", lambda add, names: removed.append((add, names))
        )
        monkeypatch.setattr(
            mcp,
            "remove_client_mcp_server",
            lambda *args: pytest.fail("managed cleanup must not remove project MCP entries"),
        )

        if client == "codex" and not published and not same_url:
            with pytest.raises(mcp.ManagedMcpNativeConflict, match="Run `ug configure`"):
                mcp.reconcile_managed_mcp_servers(
                    {"mcp_servers": {"names": ["system.ai.github"]}},
                    {client},
                    user_only=True,
                )
            assert removed == []
            return
        mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.github"]}},
            {client},
            user_only=not published,
        )

        delivered_by_published_file = published and same_url
        assert removed == ([({}, {"system-ai-github"})] if delivered_by_published_file else [])
        expected = [] if delivered_by_published_file else [previous]
        assert applied["working"] == expected
        assert saved["managed_mcp_servers"] == expected

    def test_unpublished_claude_machine_entry_does_not_suppress_first_launch(self, monkeypatch):
        url = f"{WS}/ai-gateway/mcp-services/system.ai.github"
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": []}
        applied: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude"],
            resolved=[{"name": "system-ai-github", "url": url}],
            applied=applied,
            saved={},
            setup_calls=[],
        )
        monkeypatch.setattr(mcp, "published_agent_config_used", lambda: False)
        monkeypatch.setattr(
            mcp.claude, "read_managed_mcp_urls", lambda *_a: {"system-ai-github": url}
        )
        monkeypatch.setattr(
            mcp.claude,
            "reconcile_managed_mcp",
            lambda *_a, **_kw: pytest.fail("launch writes machine file"),
        )

        mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.github"]}}, {"claude"}, user_only=True
        )

        assert applied["working"] == [
            {"name": "system-ai-github", "url": url, "clients": ["claude"]}
        ]

    def test_codex_system_config_suppresses_duplicate_user_registration_on_published_configure(
        self, monkeypatch, tmp_path
    ):
        gh_url = f"{WS}/ai-gateway/mcp-services/system.ai.github"
        ws_url = f"{WS}/api/2.0/mcp/functions/system/ai"
        sys_cfg = tmp_path / "config.toml"
        sys_cfg.write_text(
            f'[mcp_servers."system-ai-github"]\nurl = "{gh_url}"\n'
            '[mcp_servers."system-ai-web_search"]\ncommand = "/opt/ug"\n'
            f'args = ["mcp-proxy", "--url", "{ws_url}", "--host", "{WS}"]\n',
            encoding="utf-8",
        )
        state = {"workspace": WS, "profile": None, "use_pat": True, "managed_mcp_servers": []}
        applied: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=["codex"],
            resolved=[
                {"name": "system-ai-github", "url": gh_url},
                {"name": "system-ai-web_search", "url": ws_url},
            ],
            applied=applied,
            saved={},
            setup_calls=[],
        )
        monkeypatch.setattr(mcp, "published_agent_config_used", lambda: True)
        monkeypatch.setattr(
            mcp.codex,
            "published_agent_config_marker",
            lambda: {
                "agents": {"codex": {"mcp_servers": ["system-ai-github", "system-ai-web_search"]}}
            },
        )
        monkeypatch.setattr(mcp.codex, "codex_system_config_path", lambda: sys_cfg)
        monkeypatch.setattr(mcp.codex, "codex_managed_config_path", lambda: None)

        mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.github", "system.ai.web_search"]}},
            {"codex"},
        )

        assert applied["working"] == []

    def test_codex_machine_entry_for_another_workspace_blocks_user_fallback(self, monkeypatch):
        url = f"{WS}/ai-gateway/mcp-services/system.ai.github"
        previous = {"name": "system-ai-github", "url": url, "clients": ["codex"]}
        state = {
            "workspace": WS,
            "workspace_id": "222",
            "profile": None,
            "managed_mcp_servers": [previous],
        }
        applied: dict = {}
        saved: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=["codex"],
            resolved=[{"name": "system-ai-github", "url": url}],
            applied=applied,
            saved=saved,
            setup_calls=[],
        )
        monkeypatch.setattr(mcp.claude, "read_managed_mcp_urls", lambda *_a: {})
        monkeypatch.setattr(
            mcp.codex,
            "codex_managed_config_path",
            lambda: Path("/etc/codex/managed_config.toml"),
        )
        monkeypatch.setattr(
            mcp.codex,
            "read_managed_file",
            lambda _path: (
                '[mcp_servers."system-ai-github"]\ncommand = "/opt/ug"\n'
                f'args = ["mcp-proxy", "--url", "{url}", "--host", "{WS}", '
                '"--workspace-id", "111"]\n'
            ),
        )
        removed = []
        monkeypatch.setattr(
            mcp.codex,
            "write_user_mcp_servers",
            lambda add, names: removed.append((add, names)) or set(names),
        )

        with pytest.raises(mcp.ManagedMcpNativeConflict, match="Run `ug configure`"):
            mcp.reconcile_managed_mcp_servers(
                {"mcp_servers": {"names": ["system.ai.github"]}}, {"codex"}, user_only=True
            )

        assert removed == []
        assert applied == {}
        assert saved == {}

    def test_codex_native_entry_from_other_workspace_blocks_proxy_collision(self, monkeypatch):
        current_url = f"{WS}{mcp.AIGW_MCP_SERVICES_SEGMENT}github"
        old_url = f"https://old.example.com{mcp.AIGW_MCP_SERVICES_SEGMENT}github"
        applied: dict = {}
        self._wire(
            monkeypatch,
            state={"workspace": WS, "profile": None, "managed_mcp_servers": []},
            configured=["codex"],
            resolved=[{"name": "system-ai-github", "url": current_url}],
            applied=applied,
            saved={},
            setup_calls=[],
        )
        monkeypatch.setattr(
            mcp.codex,
            "read_managed_mcp_urls",
            lambda workspace=None: {"system-ai-github": old_url} if workspace is None else {},
        )

        with pytest.raises(mcp.ManagedMcpNativeConflict, match="Run `ug configure`"):
            mcp.reconcile_managed_mcp_servers(
                {"mcp_servers": {"names": ["system.ai.github"]}}, {"codex"}, user_only=True
            )
        assert applied == {}

    def test_published_codex_conflict_directs_admin_to_mdm(self, monkeypatch):
        current_url = f"{WS}{mcp.AIGW_MCP_SERVICES_SEGMENT}github"
        old_url = f"https://old.example.com{mcp.AIGW_MCP_SERVICES_SEGMENT}github"
        self._wire(
            monkeypatch,
            state={"workspace": WS, "profile": None, "managed_mcp_servers": []},
            configured=["codex"],
            resolved=[{"name": "system-ai-github", "url": current_url}],
            applied={},
            saved={},
            setup_calls=[],
        )
        monkeypatch.setattr(mcp, "published_agent_config_used", lambda: True)
        monkeypatch.setattr(
            mcp.codex,
            "read_managed_mcp_urls",
            lambda workspace=None: {"system-ai-github": old_url} if workspace is None else {},
        )

        with pytest.raises(mcp.ManagedMcpNativeConflict, match="update the published MDM policy"):
            mcp.reconcile_managed_mcp_servers(
                {"mcp_servers": {"names": ["system.ai.github"]}}, {"codex"}, user_only=True
            )

    def test_global_flag_skips_user_scope_fallback(self, monkeypatch, capsys):
        # `ug configure --global` writes no per-user MCP registrations: a server that no managed file
        # delivers is reported, and the saved fallback list stays as the last run left it.
        previous = [{"name": "old", "url": "u", "auth": "proxy", "clients": ["claude"]}]
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": list(previous)}
        applied: dict = {}
        saved: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude", "codex"],
            resolved=[{"name": "system-ai-github", "url": "u", "auth": "proxy"}],
            applied=applied,
            saved=saved,
            setup_calls=[],
        )
        monkeypatch.setattr(
            mcp, "remove_client_mcp_server", lambda *a: pytest.fail("must not touch user scope")
        )
        managed_files.set_machine_wide_only(True)

        out = mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.github"]}}, {"claude", "codex"}
        )

        assert [s["name"] for s in out] == ["system-ai-github"]
        assert applied == {}
        assert "managed_mcp_servers" not in saved
        assert state["managed_mcp_servers"] == previous
        assert "system-ai-github" in " ".join(capsys.readouterr().out.split())

    def test_location_config_registers(self, monkeypatch):
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": []}
        applied: dict = {}
        saved: dict = {}
        setup_calls: list = []
        seen_selector: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude"],
            resolved=[{"name": "system-ai-a", "url": "u", "auth": "proxy"}],
            applied=applied,
            saved=saved,
            setup_calls=setup_calls,
        )
        monkeypatch.setattr(
            mcp,
            "_resolve_managed_mcp_servers",
            lambda selector, ws, profile, clients: (
                seen_selector.update(selector)
                or [dict(s, clients=clients) for s in [{"name": "system-ai-a", "url": "u"}]]
            ),
        )
        out = mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"unity_catalog_location": "system.ai"}}, {"claude"}
        )
        assert seen_selector == {"unity_catalog_location": "system.ai"}
        assert [s["name"] for s in out] == ["system-ai-a"]

    def test_reconcile_removes_servers_the_admin_dropped(self, monkeypatch):
        # A config that no longer lists any MCP server clears the previously-registered managed set.
        previous = [{"name": "old", "url": "u", "auth": "proxy", "clients": ["claude"]}]
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": list(previous)}
        applied: dict = {}
        saved: dict = {}
        setup_calls: list = []
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude"],
            resolved=[],
            applied=applied,
            saved=saved,
            setup_calls=setup_calls,
        )
        out = mcp.reconcile_managed_mcp_servers({}, {"claude"})
        assert out == []
        assert applied["prev"] == previous and applied["working"] == []
        assert saved["managed_mcp_servers"] == []

    def test_no_selector_and_no_previous_is_a_noop(self, monkeypatch):
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": []}
        monkeypatch.setattr(mcp, "load_state", lambda: state)
        monkeypatch.setattr(mcp, "save_state", lambda s: pytest.fail("must not persist on a no-op"))
        monkeypatch.setattr(
            mcp,
            "apply_mcp_server_changes",
            lambda *a, **k: pytest.fail("must not apply on a no-op"),
        )
        monkeypatch.setattr(
            mcp, "setup_mcp_clients", lambda *a, **k: pytest.fail("must not set up MCP on a no-op")
        )
        assert mcp.reconcile_managed_mcp_servers({}, {"claude"}) == []

    def test_removes_previous_when_no_mcp_client_installed(self, monkeypatch):
        # No enabled MCP client is installed+configured, so there is nothing to register, but a
        # server a prior configure registered is still unregistered (removal needs no auth/setup).
        previous = [{"name": "old", "url": "u", "auth": "proxy", "clients": ["claude"]}]
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": list(previous)}
        applied: dict = {}
        saved: dict = {}
        monkeypatch.setattr(mcp, "load_state", lambda: state)
        monkeypatch.setattr(mcp, "save_state", lambda s: saved.update(s))
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: [])
        monkeypatch.setattr(mcp, "configured_mcp_clients", lambda s, installed: [])
        monkeypatch.setattr(
            mcp, "setup_mcp_clients", lambda *a, **k: pytest.fail("no setup without a client")
        )
        monkeypatch.setattr(
            mcp,
            "apply_mcp_server_changes",
            lambda prev, working, clients, ws, profile, **kw: applied.update(
                prev=prev, working=working, clients=clients
            ),
        )
        out = mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.github"]}}, {"claude"}
        )
        assert out == []
        assert applied["prev"] == previous and applied["working"] == []
        assert applied["clients"] == []
        assert saved["managed_mcp_servers"] == []

    def _wire_managed_file(
        self,
        monkeypatch,
        *,
        claude_eligible,
        codex_eligible,
        captured,
        claude_delivered=True,
        codex_delivered=True,
        published=False,
    ):
        monkeypatch.setattr(mcp, "published_agent_config_used", lambda: published)
        monkeypatch.setattr(mcp.claude, "read_managed_mcp_urls", lambda *_a: {})
        monkeypatch.setattr(mcp.codex, "read_managed_mcp_urls", lambda *_a: {})
        monkeypatch.setattr(
            mcp.claude, "managed_mcp_uses_managed_file", lambda ws, *, use_pat: claude_eligible
        )
        monkeypatch.setattr(mcp.codex, "managed_mcp_uses_managed_file", lambda: codex_eligible)
        monkeypatch.setattr(mcp, "workspace_supports_cimd", lambda ws: True)
        monkeypatch.setattr(mcp, "oauth_client_available", lambda ws, client_id: True)
        monkeypatch.setattr(mcp, "get_databricks_token", lambda *a, **k: "token")
        monkeypatch.setattr(mcp, "mcp_service_needs_connection_login", lambda *a, **k: True)

        def claude_reconcile(state, servers, *, also_registered=()):
            captured["claude"] = servers
            captured["claude_also_registered"] = sorted(also_registered)
            return claude_delivered

        def codex_reconcile(state, servers):
            captured["codex"] = servers
            return codex_delivered

        monkeypatch.setattr(mcp.claude, "reconcile_managed_mcp", claude_reconcile)
        monkeypatch.setattr(mcp.codex, "reconcile_managed_mcp", codex_reconcile)

    @pytest.mark.parametrize("explicit", [True, False], ids=["configure", "other-run"])
    def test_denied_managed_file_write_fails_only_configure(self, monkeypatch, explicit):
        # `ug configure` must leave the machine-wide file correct, as for agent settings; other
        # runs warn and fall back to user scope.
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": []}
        applied: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=["codex"],
            resolved=[{"name": "system-ai-github", "url": "u", "auth": "proxy"}],
            applied=applied,
            saved={},
            setup_calls=[],
        )
        self._wire_managed_file(
            monkeypatch, claude_eligible=False, codex_eligible=True, captured={}
        )

        def denied(state, servers):
            raise managed_files.ManagedFileWriteUnavailable("sudo: a password is required")

        monkeypatch.setattr(mcp.codex, "reconcile_managed_mcp", denied)
        if explicit:
            managed_files.request_explicit_managed_writes()

        selector = {"mcp_servers": {"names": ["system.ai.github"]}}
        if explicit:
            with pytest.raises(managed_files.ManagedFileWriteUnavailable):
                mcp.reconcile_managed_mcp_servers(selector, {"codex"})
        else:
            mcp.reconcile_managed_mcp_servers(selector, {"codex"})
            assert [server["name"] for server in applied["working"]] == ["system-ai-github"]

    def test_eligible_agents_use_managed_file_not_user_scope(self, monkeypatch):
        # A qualifying claude/codex gets its resolved servers written to the OS-managed file and is
        # left out of the user-scope registration entirely.
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": []}
        applied: dict = {}
        saved: dict = {}
        setup_calls: list = []
        captured: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude", "codex"],
            resolved=[
                {
                    "name": "system-ai-github",
                    "url": f"https://host{mcp.AIGW_MCP_SERVICES_SEGMENT}github",
                }
            ],
            applied=applied,
            saved=saved,
            setup_calls=setup_calls,
        )
        self._wire_managed_file(
            monkeypatch,
            claude_eligible=True,
            codex_eligible=True,
            captured=captured,
            published=True,
        )
        lookups = []
        monkeypatch.setattr(
            mcp,
            "mcp_service_needs_connection_login",
            lambda workspace, token, name: lookups.append(name) or True,
        )
        out = mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.github"]}}, {"claude", "codex"}
        )
        assert "system-ai-github" in captured["claude"]
        assert "system-ai-github" in captured["codex"]
        assert lookups == ["github"]
        assert applied["working"] == []
        assert saved["managed_mcp_servers"] == []
        assert [s["name"] for s in out] == ["system-ai-github"]

    def test_regular_configure_keeps_claude_in_user_scope(self, monkeypatch):
        # A writable OS file is not enough: Claude does not consume managedMcpServers without a
        # published policy. Codex can still receive its native entry on the same configure run.
        url = f"https://host{mcp.AIGW_MCP_SERVICES_SEGMENT}github"
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": []}
        applied: dict = {}
        saved: dict = {}
        captured: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude", "codex"],
            resolved=[{"name": "system-ai-github", "url": url}],
            applied=applied,
            saved=saved,
            setup_calls=[],
        )
        self._wire_managed_file(
            monkeypatch, claude_eligible=True, codex_eligible=True, captured=captured
        )

        mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.github"]}}, {"claude", "codex"}
        )

        assert captured["claude"] == {}
        assert "system-ai-github" in captured["codex"]
        assert applied["working"] == [
            {"name": "system-ai-github", "url": url, "clients": ["claude"]}
        ]
        assert saved["managed_mcp_servers"] == applied["working"]

    def test_claude_non_mcp_services_url_falls_back_while_mcp_services_goes_native(
        self, monkeypatch
    ):
        # Claude's managed file only takes native mcp-services entries; any other URL falls back to
        # the user-scope proxy (matching configure_client_mcp_server). Codex proxies both.
        github_url = f"https://host{mcp.AIGW_MCP_SERVICES_SEGMENT}github"
        custom_url = "https://apps.example/custom/mcp"
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": []}
        applied: dict = {}
        saved: dict = {}
        setup_calls: list = []
        captured: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude", "codex"],
            resolved=[
                {"name": "system-ai-github", "url": github_url},
                {"name": "custom", "url": custom_url},
            ],
            applied=applied,
            saved=saved,
            setup_calls=setup_calls,
        )
        self._wire_managed_file(
            monkeypatch,
            claude_eligible=True,
            codex_eligible=True,
            captured=captured,
            published=True,
        )
        mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.github", "system.ai.custom"]}},
            {"claude", "codex"},
        )
        # Only the mcp-services server reaches Claude's managed file; Codex proxies both.
        assert set(captured["claude"]) == {"system-ai-github"}
        assert set(captured["codex"]) == {"system-ai-github", "custom"}
        # The non-mcp-services server stays on the user-scope proxy for Claude only.
        assert [s["name"] for s in applied["working"]] == ["custom"]
        assert applied["working"][0]["clients"] == ["claude"]
        assert applied["clients"] == ["claude"]
        assert [s["name"] for s in saved["managed_mcp_servers"]] == ["custom"]

    def test_pat_claude_falls_back_codex_uses_managed_file(self, monkeypatch):
        # Claude can't use the managed file (PAT/old/no-OAuth), so its servers stay at user scope
        # while Codex still writes the managed file.
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": []}
        applied: dict = {}
        saved: dict = {}
        setup_calls: list = []
        captured: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude", "codex"],
            resolved=[{"name": "sg", "url": "u"}],
            applied=applied,
            saved=saved,
            setup_calls=setup_calls,
        )
        self._wire_managed_file(
            monkeypatch, claude_eligible=False, codex_eligible=True, captured=captured
        )
        mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.github"]}}, {"claude", "codex"}
        )
        assert captured["claude"] == {}
        # The user-scope fallback is still a server ug registers, so a Claude allowlist must admit it.
        assert captured["claude_also_registered"] == ["sg"]
        assert "sg" in captured["codex"]
        assert applied["working"] == [{"name": "sg", "url": "u", "clients": ["claude"]}]
        assert saved["managed_mcp_servers"] == [{"name": "sg", "url": "u", "clients": ["claude"]}]

    def test_failed_managed_write_falls_back_to_user_scope(self, monkeypatch):
        # An eligible agent whose managed-file write fails must keep the server at user scope, not
        # drop it (removed from user scope but never written).
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": []}
        applied: dict = {}
        saved: dict = {}
        setup_calls: list = []
        captured: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude"],
            resolved=[{"name": "sg", "url": "u"}],
            applied=applied,
            saved=saved,
            setup_calls=setup_calls,
        )
        self._wire_managed_file(
            monkeypatch,
            claude_eligible=True,
            codex_eligible=False,
            captured=captured,
            claude_delivered=False,
            published=True,
        )
        mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.github"]}}, {"claude"}
        )
        assert applied["working"] == [{"name": "sg", "url": "u", "clients": ["claude"]}]
        assert saved["managed_mcp_servers"] == [{"name": "sg", "url": "u", "clients": ["claude"]}]

    def test_migration_removes_prior_user_scope_for_managed_file_agents(self, monkeypatch):
        # Servers a prior configure registered at user scope for an agent now on the managed file are
        # unregistered from that agent.
        sg_url = f"https://host{mcp.AIGW_MCP_SERVICES_SEGMENT}sg"
        previous = [{"name": "sg", "url": sg_url, "clients": ["claude", "codex"]}]
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": list(previous)}
        applied: dict = {}
        saved: dict = {}
        setup_calls: list = []
        captured: dict = {}
        removed: list[tuple[str, dict, set[str]]] = []
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude", "codex"],
            resolved=[{"name": "sg", "url": sg_url}],
            applied=applied,
            saved=saved,
            setup_calls=setup_calls,
        )
        self._wire_managed_file(
            monkeypatch,
            claude_eligible=True,
            codex_eligible=True,
            captured=captured,
            published=True,
        )
        for client in ("claude", "codex"):
            monkeypatch.setattr(
                getattr(mcp, client),
                "write_user_mcp_servers",
                lambda add, names, c=client: removed.append((c, add, names)) or set(names),
            )
        monkeypatch.setattr(
            mcp,
            "remove_client_mcp_server",
            lambda *args: pytest.fail("managed migration must not remove project MCP entries"),
        )
        mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.github"]}}, {"claude", "codex"}
        )
        assert ("claude", {}, {"sg"}) in removed
        assert ("codex", {}, {"sg"}) in removed

    def test_migration_preserves_a_developer_owned_same_name_server(self, monkeypatch):
        # A server the developer also added themselves shares the one user-scope entry, so migrating
        # the managed copy to the managed file must not delete the developer's registration.
        previous = [{"name": "shared", "url": "u", "clients": ["claude"]}]
        state = {
            "workspace": WS,
            "profile": None,
            "managed_mcp_servers": list(previous),
            "mcp_servers": [{"name": "shared", "url": "u", "clients": ["claude"]}],
        }
        applied: dict = {}
        saved: dict = {}
        setup_calls: list = []
        captured: dict = {}
        removed: list = []
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude"],
            resolved=[{"name": "shared", "url": "u"}],
            applied=applied,
            saved=saved,
            setup_calls=setup_calls,
        )
        self._wire_managed_file(
            monkeypatch,
            claude_eligible=True,
            codex_eligible=False,
            captured=captured,
            published=True,
        )
        monkeypatch.setattr(
            mcp.claude,
            "write_user_mcp_servers",
            lambda add, names: removed.append((add, names)) or set(names),
        )
        mcp.reconcile_managed_mcp_servers(
            {"mcp_servers": {"names": ["system.ai.shared"]}}, {"claude"}
        )
        assert removed == []

    def test_switch_to_unmanaged_clears_managed_files(self, monkeypatch):
        # A switch to an unmanaged workspace clears both managed files even when the fallback state is
        # already empty (the managed files, not state, hold the prior workspace's entries).
        state = {"workspace": WS, "profile": None, "managed_mcp_servers": []}
        applied: dict = {}
        saved: dict = {}
        setup_calls: list = []
        captured: dict = {}
        self._wire(
            monkeypatch,
            state=state,
            configured=["claude", "codex"],
            resolved=[],
            applied=applied,
            saved=saved,
            setup_calls=setup_calls,
        )
        self._wire_managed_file(
            monkeypatch, claude_eligible=False, codex_eligible=False, captured=captured
        )
        mcp.reconcile_managed_mcp_servers({}, set())
        assert captured["claude"] == {}
        assert captured["codex"] == {}
        assert setup_calls == []


class TestIsAppMcpServer:
    def test_app_host_is_an_app(self):
        assert mcp._is_app_mcp_server({"url": "https://myapp-1.databricksapps.com/mcp"}) is True

    def test_workspace_relative_shapes_are_not_apps(self):
        for url in (
            f"{WS}/api/2.0/mcp/sql",
            f"{WS}/api/2.0/mcp/external/jira",
            f"{WS}/api/2.0/mcp/genie/01ef",
            f"{WS}/api/2.0/mcp/vector-search/main/default",
            f"{WS}/api/2.0/mcp/functions/main/default",
            f"{WS}/ai-gateway/mcp-services/system.ai.dbsql",
        ):
            assert mcp._is_app_mcp_server({"url": url}) is False

    def test_non_string_url_is_not_an_app(self):
        assert mcp._is_app_mcp_server({}) is False


class TestV2McpSelectors:
    def test_is_v2_mcp_selector_recognizes_prefixes(self):
        assert mcp._is_v2_mcp_selector("vector-search:main.docs")
        assert mcp._is_v2_mcp_selector("uc-functions:main.tools")
        assert mcp._is_v2_mcp_selector("external:my-conn")
        assert mcp._is_v2_mcp_selector("genie-space:123")
        assert mcp._is_v2_mcp_selector("app:my-app")

    def test_is_v2_mcp_selector_rejects_mcp_service_names(self):
        assert not mcp._is_v2_mcp_selector("system.ai.github")
        assert not mcp._is_v2_mcp_selector("github")

    def _base_mocks(self, monkeypatch):
        monkeypatch.setattr(mcp, "load_state", lambda: {**CLAUDE_STATE})
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "get_databricks_token", lambda workspace, profile=None: "tok")

    def test_non_interactive_vector_search_add(self, monkeypatch):
        saved_states: list[dict] = []
        configured: list[tuple[str, str, str]] = []
        self._base_mocks(monkeypatch)
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append((client, name, url)) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.configure_mcp_command(services={"vector-search:main.docs"}) == 0

        assert configured == [
            (
                "claude",
                "databricks-vector-search-main-docs",
                f"{WS}/api/2.0/mcp/vector-search/main/docs",
            )
        ]
        assert saved_states[-1]["mcp_servers"] == [
            {
                "name": "databricks-vector-search-main-docs",
                "url": f"{WS}/api/2.0/mcp/vector-search/main/docs",
                "auth": "proxy",
                "clients": ["claude"],
            }
        ]

    @pytest.mark.parametrize("append", [True, False])
    def test_v2_selector_preserves_other_registered_agents(self, monkeypatch, append):
        url = f"{WS}/api/2.0/mcp/genie/x"
        original = {"name": "genie-x", "url": url, "auth": "proxy", "clients": ["claude"]}
        state = {"workspace": WS, "mcp_servers": [original]}
        removed: list[tuple[str, str]] = []
        saved: list[dict] = []
        monkeypatch.setattr(mcp, "load_state", lambda: state)
        monkeypatch.setattr(mcp, "setup_mcp_clients", lambda *a, **kw: (WS, None, ["codex"]))
        monkeypatch.setattr(mcp, "managed_mcp_server_names", lambda *a: set())
        monkeypatch.setattr(mcp, "_resolve_mcp_selection", lambda *a, **kw: ("genie-x", url))
        monkeypatch.setattr(mcp, "_oauth_http_client", lambda *a, **kw: None)
        monkeypatch.setattr(mcp, "save_state", lambda value: saved.append(value.copy()))
        monkeypatch.setattr(
            mcp, "remove_client_mcp_server", lambda client, name: removed.append((client, name))
        )
        monkeypatch.setattr(mcp, "configure_client_mcp_server", lambda *a, **kw: [])

        assert (
            mcp._configure_v2_mcp_selectors(["genie-space:x"], append=append, agents={"codex"}) == 0
        )

        assert removed == []
        assert saved[-1]["mcp_servers"][0]["clients"] == ["claude", "codex"]

    def test_app_add_permission_failure_is_actionable(self, monkeypatch):
        self._base_mocks(monkeypatch)

        def deny(workspace, profile=None):
            raise mcp.PermissionDeniedError("Not authorized to list Databricks apps.")

        monkeypatch.setattr(mcp, "discover_app_mcp_servers", deny)
        monkeypatch.setattr(mcp, "save_state", lambda state: pytest.fail("must not save"))

        with pytest.raises(RuntimeError, match="workspace access"):
            mcp.configure_mcp_command(services={"app:my-app"})

    def test_v2_selector_cannot_combine_with_location(self, monkeypatch):
        monkeypatch.setattr(mcp, "load_state", lambda: pytest.fail("must not reach load_state"))
        with pytest.raises(RuntimeError, match="can't be combined"):
            mcp.configure_mcp_command(location="system.ai", services={"vector-search:main.docs"})

    def test_v2_selector_cannot_combine_with_plain_service(self, monkeypatch):
        monkeypatch.setattr(mcp, "load_state", lambda: pytest.fail("must not reach load_state"))
        with pytest.raises(RuntimeError, match="can't be combined"):
            mcp.configure_mcp_command(services={"vector-search:main.docs", "system.ai.github"})


class TestSingleSourceSkipsPrompt:
    def test_no_source_prompt_opens_picker_directly(self, monkeypatch):
        # There's a single source (MCP services), so there's no "choose sources" step: the picker
        # opens directly with a background loader and without back-navigation.
        assert not hasattr(mcp, "prompt_for_mcp_search_sources")

        monkeypatch.setattr(mcp, "load_state", lambda: {**CLAUDE_STATE})
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda workspace, profile=None: None)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(
            mcp, "discover_mcp_service_names", lambda workspace, profile=None, **kwargs: []
        )
        monkeypatch.setattr(
            mcp,
            "discover_all_mcp_service_names",
            lambda workspace, profile=None, **kwargs: ([], None),
        )
        captured: dict = {}

        def fake_choices(*args, **kwargs):
            captured["background_loader"] = kwargs.get("background_loader")
            captured["allow_back"] = kwargs.get("allow_back")
            return []

        monkeypatch.setattr(mcp, "prompt_for_mcp_server_choices", fake_choices)
        monkeypatch.setattr(mcp, "save_state", lambda state: None)

        assert mcp.configure_mcp_command() == 0
        assert captured["background_loader"] is not None  # walk streams in behind the picker
        assert captured["allow_back"] is None  # back-nav no longer requested


class TestManagedServersAreNotReAdded:
    """`ug mcp add` must say so, and not duplicate, when managed config already provides a server."""

    def _stub_managed_files(self, monkeypatch, claude_urls=None, codex_urls=None):
        monkeypatch.setattr(
            mcp.claude, "read_managed_mcp_urls", lambda *_a: dict(claude_urls or {})
        )
        monkeypatch.setattr(mcp.codex, "read_managed_mcp_urls", lambda *_a: dict(codex_urls or {}))

    def test_enumeration_merges_state_and_managed_files_scoped_by_agent(self, monkeypatch):
        self._stub_managed_files(
            monkeypatch, claude_urls={"from-file": "u1"}, codex_urls={"codex-only": "u2"}
        )
        state = {"managed_mcp_servers": [{"name": "from-state", "url": "u", "clients": ["claude"]}]}

        assert mcp.managed_mcp_server_names(state, {"claude"}) == {"from-state", "from-file"}
        assert mcp.managed_mcp_server_names(state, {"codex"}) == {"codex-only"}
        assert mcp.managed_mcp_server_names(state) == {"from-state", "from-file", "codex-only"}

    @pytest.mark.parametrize("additive", [True, False])
    def test_managed_service_is_read_only_in_the_picker(self, additive):
        # Managed services remain inspectable but cannot be added or removed.
        choice = mcp._mcp_service_choice(
            "system.ai.github", {"system-ai-github"}, additive, {"system-ai-github"}
        )
        assert choice.disabled == "Managed by workspace"
        assert choice.checked is False
        assert choice.status == "✓ Managed"

    def test_unmanaged_service_is_still_offered_as_an_add(self):
        choice = mcp._mcp_service_choice("system.ai.other", set(), True, {"system-ai-github"})
        assert choice is not None
        assert choice.disabled is None
        assert choice.value.startswith(mcp.MCP_ADD_PREFIX)

    def test_add_picker_shows_status_but_only_unconfigured_services_are_addable(self):
        # Status is visible for every service; configured and managed rows are read-only.
        choices = mcp.build_mcp_picker_choices(
            [],
            [],
            [],
            [{"name": "system-ai-slack", "url": f"{WS}/ai-gateway/mcp-services/system.ai.slack"}],
            available_mcp_service_names=[
                "system.ai.github",
                "system.ai.slack",
                "system.ai.web_search",
            ],
            additive=True,
            managed_names={"system-ai-github"},
        )
        titles = [c.title for c in choices]
        assert titles == [
            "system.ai.github",
            "system.ai.slack",
            "system.ai.web_search",
        ]
        assert [c.status for c in choices] == ["✓ Managed", "✓ Configured", "✗ Not configured"]
        assert [bool(c.disabled) for c in choices] == [True, True, False]
        assert all(not c.checked for c in choices)

    def test_replace_picker_keeps_managed_read_only_and_own_as_toggle(self):
        # Replace mode keeps managed rows read-only and ug's own rows removable.
        choices = mcp.build_mcp_picker_choices(
            [],
            [],
            [],
            [{"name": "system-ai-slack", "url": f"{WS}/ai-gateway/mcp-services/system.ai.slack"}],
            available_mcp_service_names=["system.ai.github", "system.ai.slack"],
            additive=False,
            managed_names={"system-ai-github"},
        )
        by_title = {c.title: c for c in choices}
        assert by_title["system.ai.github"].disabled == "Managed by workspace"
        assert by_title["system.ai.github"].checked is False
        assert by_title["system.ai.slack"].checked is True  # own: removable toggle

    def test_drop_managed_servers_reports_what_it_skipped(self, capsys):
        servers = [
            {"name": "system-ai-github", "url": "a", "clients": ["claude"]},
            {"name": "system-ai-web-search", "url": "b", "clients": ["claude"]},
        ]
        kept = mcp._drop_managed_servers(servers, {"system-ai-github"})

        assert [s["name"] for s in kept] == ["system-ai-web-search"]
        out = capsys.readouterr().out
        assert "managed configuration" in out
        assert "system-ai-github" in out

    def test_location_add_skips_an_already_managed_service(self, monkeypatch, capsys):
        # The reported case: adding a service managed config already provides used to report a
        # successful add and write a duplicate user-scope registration shadowing the managed one.
        configured: list[str] = []
        saved_states: list[dict] = []
        _stub_location_base(monkeypatch, {**CLAUDE_STATE})
        self._stub_managed_files(monkeypatch, claude_urls={"system-ai-github": "managed-url"})
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda *a, **kw: (["system.ai.github", "system.ai.slack"], None),
        )
        monkeypatch.setattr(
            mcp,
            "configure_client_mcp_server",
            lambda client, name, url, *a, **kw: configured.append(name) or [],
        )
        monkeypatch.setattr(mcp, "save_state", lambda state: saved_states.append(state.copy()))

        assert mcp.add_mcp_command(location="system.ai") == 0

        # Only the unmanaged service is registered, and the skip is reported rather than silent.
        assert configured == ["system-ai-slack"]
        assert [s["name"] for s in saved_states[-1]["mcp_servers"]] == ["system-ai-slack"]
        out = capsys.readouterr().out
        assert "system-ai-github" in out
        assert "managed configuration" in out


class TestDiscoverySkipsPermissionErrors:
    def test_discover_mcp_source_skips_permission_denied_quietly(self, monkeypatch, capsys):
        def boom():
            raise mcp.PermissionDeniedError("no workspace access")

        assert mcp._discover_mcp_source("Databricks apps", boom) == []
        out = capsys.readouterr().out
        assert "Skipped Databricks apps" in out

    def test_discover_mcp_source_warns_on_other_errors(self, monkeypatch, capsys):
        def boom():
            raise RuntimeError("network down")

        assert mcp._discover_mcp_source("Genie spaces", boom) == []
        out = capsys.readouterr().out
        assert "network down" in out

    def test_discover_mcp_source_reraises_invalid_token(self):
        # A rejected token is a blocker, not a skippable source: it must propagate
        # (AIGTWY-4843) instead of being swallowed like a permission/transient error.
        def boom():
            raise mcp.AuthTokenError("token rejected")

        with pytest.raises(mcp.AuthTokenError, match="token rejected"):
            mcp._discover_mcp_source("MCP services", boom)

    def test_discover_mcp_service_names_raises_on_invalid_token(self, monkeypatch):
        # An invalid/expired PAT 403s with an "Invalid access token" body; the reason
        # was previously discarded, so `ug mcp add` silently discovered nothing.
        monkeypatch.setattr(mcp, "get_databricks_token", lambda workspace, profile=None: "pat")
        monkeypatch.setattr(
            mcp,
            "list_mcp_services",
            lambda workspace, token: ([], "HTTP 403 Forbidden: Invalid access token."),
        )
        with pytest.raises(mcp.AuthTokenError, match="expired or invalid"):
            mcp.discover_mcp_service_names(WS)


# Real-shaped `claude mcp list` output: `<name>: <cmd|url …> - <glyph> <status>`, health-probed.
CLAUDE_MCP_LIST = """Checking MCP server health…

github: dbexec repo run mcp start-single github - ✔ Connected
databricks: python3.10 /home/u/mcp/databricks_deploy.pex - ✘ Failed to connect — CONNECTION_CLOSED: Connection closed
approval-demo: https://host.databricksapps.com/mcp (HTTP) - ✘ Failed to connect — ENOTFOUND: getaddrinfo
web_search: /home/u/.cache/ucode mcp web-search - ✔ Connected
"""

# Real-shaped `codex mcp list` table: columns separated by 2+ spaces; Status is enabled/disabled.
CODEX_MCP_LIST = """Name             Command     Args                                 Env  Cwd  Status    Auth
accounts-admin   python3.10  /home/u/mcp/accounts_deploy.pex      -    -    enabled   Unsupported
chrome-devtools  npx         https://host/chrome.tgz --headless   -    -    disabled  Unsupported
github           dbexec      repo run mcp start-single github     -    -    enabled   Unsupported
"""


class TestParseMcpListOutput:
    def test_parses_claude_health_output(self):
        assert mcp.parse_mcp_list_output("claude", CLAUDE_MCP_LIST) == {
            "github": mcp.LIVE_CONNECTED,
            "databricks": mcp.LIVE_FAILED,
            "approval-demo": mcp.LIVE_FAILED,
            "web_search": mcp.LIVE_CONNECTED,
        }

    def test_claude_header_line_is_not_a_server(self):
        # The "Checking MCP server health…" header must not become a bogus entry.
        assert "Checking" not in mcp.parse_mcp_list_output("claude", CLAUDE_MCP_LIST)

    @pytest.mark.parametrize(
        "failure_detail",
        ["HTTP 404 Not Found", "sh: 1: my-bin: not found", 'no server named "x"'],
    )
    def test_one_servers_failure_detail_does_not_discard_the_listing(self, failure_detail):
        # One broken server must not hide the healthy ones, even when its failure detail
        # contains a phrase that also marks a "no servers configured" listing.
        output = (
            CLAUDE_MCP_LIST
            + f"broken: https://h/mcp (HTTP) - ✘ Failed to connect — {failure_detail}\n"
        )
        parsed = mcp.parse_mcp_list_output("claude", output)
        assert parsed["github"] == mcp.LIVE_CONNECTED
        assert parsed["web_search"] == mcp.LIVE_CONNECTED
        assert parsed["broken"] == mcp.LIVE_FAILED

    def test_no_servers_message_still_reads_as_empty(self):
        # A real "no servers" listing must still come back empty, including for codex, whose
        # table parser would otherwise read the message itself as a server name.
        for client in ("claude", "gemini", "codex"):
            assert mcp.parse_mcp_list_output(client, "No MCP servers configured.") == {}

    def test_parses_codex_enabled_disabled_table(self):
        assert mcp.parse_mcp_list_output("codex", CODEX_MCP_LIST) == {
            "accounts-admin": mcp.LIVE_ENABLED,
            "chrome-devtools": mcp.LIVE_DISABLED,
            "github": mcp.LIVE_ENABLED,
        }

    def test_parses_copilot_json_listing(self):
        output = json.dumps(
            {
                "mcpServers": {
                    "system-ai-github": {"type": "local", "source": "user", "enabled": True},
                    "paused": {"type": "local", "source": "user", "enabled": False},
                }
            }
        )
        assert mcp.parse_mcp_list_output("copilot", output) == {
            "system-ai-github": mcp.LIVE_ENABLED,
            "paused": mcp.LIVE_DISABLED,
        }

    def test_copilot_listing_followed_by_stderr_still_parses(self):
        output = json.dumps({"mcpServers": {"svc": {"enabled": True}}}) + "\nwarning: slow start\n"
        assert mcp.parse_mcp_list_output("copilot", output) == {"svc": mcp.LIVE_ENABLED}

    def test_unreadable_copilot_listing_returns_no_servers(self):
        assert mcp.parse_mcp_list_output("copilot", "error: something broke") == {}

    def test_empty_listing_returns_no_servers(self):
        assert mcp.parse_mcp_list_output("gemini", "No MCP servers configured.") == {}

    def test_colonless_glyph_shape_is_parsed_best_effort(self):
        parsed = mcp.parse_mcp_list_output(
            "gemini", "🟢 alpha - Ready (3 tools)\n🔴 beta - Disconnected\n"
        )
        assert parsed == {"alpha": mcp.LIVE_CONNECTED, "beta": mcp.LIVE_FAILED}

    def test_gemini_disabled_row_uses_server_name_without_status_symbol(self):
        # Gemini 0.44.1 prefixes disabled servers with ○ in untrusted folders.
        output = "Configured MCP servers:\n\n○ ug-audit: /missing (stdio) - Disabled\n"
        assert mcp.parse_mcp_list_output("gemini", output) == {"ug-audit": mcp.LIVE_DISABLED}

    def test_opencode_tree_rows_report_health_without_parsing_details(self):
        # OpenCode 1.18.31 uses the same tree layout as Kilo.
        output = (
            "┌  MCP Servers\n│\n●  ✗ ug-audit failed\n"
            "│      ENOENT: no such file or directory\n│      /missing\n└  1 server(s)\n"
        )
        assert mcp.parse_mcp_list_output("opencode", output) == {"ug-audit": mcp.LIVE_FAILED}

    def test_opencode_status_reads_the_config_ug_writes(self, monkeypatch):
        captured: dict = {}

        class _Result:
            stdout = "●  ✗ ug-audit failed\n"
            stderr = ""

        def _fake_run(argv, **kwargs):
            captured["argv"] = argv
            captured["env"] = kwargs.get("env")
            return _Result()

        monkeypatch.setattr(mcp.subprocess_cross_os, "run", _fake_run)
        assert mcp.query_live_mcp_status("opencode") == {"ug-audit": mcp.LIVE_FAILED}
        assert captured["argv"] == ["opencode", "mcp", "list"]
        assert captured["env"]["XDG_CONFIG_HOME"] == str(mcp.opencode.OPENCODE_XDG_CONFIG_HOME)

    def test_cursor_unapproved_server_is_not_reported_missing(self):
        output = "Loading MCPs…\nug-audit: not loaded (needs approval)\n"
        assert mcp.parse_mcp_list_output("cursor", output) == {"ug-audit": mcp.LIVE_NEEDS_APPROVAL}

    def test_ansi_progress_escapes_are_stripped_before_parsing(self, monkeypatch):
        # cursor-agent redraws progress with ANSI escapes that must not leak into server names.
        class _Result:
            stdout = "\x1b[2K\x1b[1A\x1b[Ggithub: cmd - ✔ Connected\n"
            stderr = ""

        monkeypatch.setattr(mcp.subprocess, "run", lambda *a, **k: _Result())
        assert mcp.query_live_mcp_status("cursor") == {"github": mcp.LIVE_CONNECTED}

    def test_health_glyph_wins_over_keyword_in_command(self):
        # A healthy server whose name/command contains "error" must not be misread as failed:
        # the ✔ glyph is authoritative.
        out = "error-mcp: /opt/error-runner start - ✔ Connected\n"
        assert mcp.parse_mcp_list_output("claude", out) == {"error-mcp": mcp.LIVE_CONNECTED}

    def test_keyword_fallback_used_when_no_glyph(self):
        assert mcp.parse_mcp_list_output("claude", "foo: bar - Failed to connect\n") == {
            "foo": mcp.LIVE_FAILED
        }

    def test_needs_authentication_is_its_own_state_not_unknown(self):
        # Claude prints an unauthenticated HTTP OAuth server as "! Needs authentication" (no ✔/✘
        # glyph, no fail/connected keyword). It must map to needs-auth, not the opaque `unknown`,
        # so `ug mcp list` tells the developer to sign in.
        out = (
            "system-ai-github: https://ws/ai-gateway/mcp-services/system.ai.github (HTTP) "
            "- ! Needs authentication\n"
        )
        assert mcp.parse_mcp_list_output("claude", out) == {"system-ai-github": mcp.LIVE_NEEDS_AUTH}

    def test_authentication_failure_glyph_stays_failed(self):
        # A hard ✘ failure whose message happens to mention authentication is still a failure.
        out = "svc: https://ws/x (HTTP) - ✘ Failed to connect — 401 authentication error\n"
        assert mcp.parse_mcp_list_output("claude", out) == {"svc": mcp.LIVE_FAILED}


class TestConfiguredMcpServersByName:
    """The shared enumeration used by both `ug mcp list` and `ug status`."""

    @pytest.fixture(autouse=True)
    def _no_managed_files(self, monkeypatch):
        # Default: no OS-managed-file servers, so state-only cases are deterministic.
        monkeypatch.setattr(mcp.claude, "read_managed_mcp_urls", lambda *_a: {})
        monkeypatch.setattr(mcp.codex, "read_managed_mcp_urls", lambda *_a: {})

    def _state(self):
        return {
            "mcp_servers": [
                {"name": "system-ai-github", "url": "u1", "clients": ["claude", "codex"]},
                {
                    "name": mcp.SKILLS_MCP_SERVER_NAME,
                    "kind": mcp.SKILLS_MCP_KIND,
                    "clients": ["claude"],
                },
            ],
            "managed_mcp_servers": [
                {"name": "system-ai-github", "url": "u1", "clients": ["cursor"]},
                {"name": "databricks-genie-abc", "url": "u2", "clients": ["claude"]},
            ],
        }

    def test_merges_by_name_and_unions_clients(self):
        by_name = mcp.configured_mcp_servers_by_name(self._state())
        assert set(by_name) == {"system-ai-github", "databricks-genie-abc"}
        gh = by_name["system-ai-github"]
        # Developer + workspace-managed entries unioned; managed flag sticks.
        assert gh["clients"] == ["claude", "codex", "cursor"]
        assert gh["managed"] is True

    def test_excludes_skills_connection(self):
        assert mcp.SKILLS_MCP_SERVER_NAME not in mcp.configured_mcp_servers_by_name(self._state())

    def test_agents_scope_drops_servers_with_no_in_scope_agent(self):
        by_name = mcp.configured_mcp_servers_by_name(self._state(), agents={"cursor"})
        # Only the github service has a cursor client; genie (claude-only) is dropped.
        assert set(by_name) == {"system-ai-github"}
        assert by_name["system-ai-github"]["clients"] == ["cursor"]

    def test_includes_servers_delivered_via_os_managed_files(self, monkeypatch):
        # Managed servers written to the agents' OS-managed files (Claude/Codex) live in those
        # files, not state, so `ug status`/`ug mcp list` must still see them via the managed-file read.
        url = f"{WS}/ai-gateway/mcp-services/system.ai.slack"
        monkeypatch.setattr(
            mcp.claude, "read_managed_mcp_urls", lambda *_a: {"system-ai-slack": url}
        )
        monkeypatch.setattr(
            mcp.codex, "read_managed_mcp_urls", lambda *_a: {"system-ai-slack": url}
        )
        by_name = mcp.configured_mcp_servers_by_name({"mcp_servers": [], "managed_mcp_servers": []})
        assert "system-ai-slack" in by_name
        entry = by_name["system-ai-slack"]
        # Delivered to both agents' managed files → unioned, flagged managed, URL preserved.
        assert entry["clients"] == ["claude", "codex"]
        assert entry["managed"] is True
        assert entry["server"]["url"] == url

    def test_managed_file_read_respects_agents_scope(self, monkeypatch):
        url = f"{WS}/ai-gateway/mcp-services/system.ai.slack"
        monkeypatch.setattr(
            mcp.claude, "read_managed_mcp_urls", lambda *_a: {"system-ai-slack": url}
        )
        monkeypatch.setattr(
            mcp.codex, "read_managed_mcp_urls", lambda *_a: {"system-ai-slack": url}
        )
        by_name = mcp.configured_mcp_servers_by_name(
            {"mcp_servers": [], "managed_mcp_servers": []}, agents={"codex"}
        )
        assert by_name["system-ai-slack"]["clients"] == ["codex"]


class TestListMcpCommand:
    def _state(self):
        # A developer-added Unity Gateway service on claude+codex, a workspace-managed one, and a
        # skills connection (which must be reported in its own section, never as a plain server).
        return {
            "workspace": WS,
            "available_tools": ["claude", "codex"],
            "mcp_servers": [
                {
                    "name": "system-ai-github",
                    "url": f"{WS}/ai-gateway/mcp-services/system.ai.github",
                    "auth": "proxy",
                    "clients": ["claude", "codex"],
                },
                {
                    "name": mcp.SKILLS_MCP_SERVER_NAME,
                    "kind": mcp.SKILLS_MCP_KIND,
                    "url": f"{WS}/ai-gateway/skills/",
                    "auth": "proxy",
                    "clients": ["claude"],
                },
            ],
            "managed_mcp_servers": [
                {
                    "name": "databricks-genie-abc",
                    "url": f"{WS}/api/2.0/mcp/genie/abc",
                    "auth": "proxy",
                    "clients": ["claude"],
                }
            ],
        }

    def _patch(self, monkeypatch, *, installed=("claude", "codex"), live=None, managed_files=None):
        live = live or {}
        managed_files = managed_files or {}
        monkeypatch.setattr(mcp, "load_state", lambda: self._state())
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: list(installed))
        monkeypatch.setattr(mcp, "query_live_mcp_status", lambda client: live.get(client, {}))
        # Keep the OS-managed-file readers hermetic: they read machine-global /etc files otherwise.
        monkeypatch.setattr(
            mcp.claude, "read_managed_mcp_urls", lambda *_a: managed_files.get("claude", {})
        )
        monkeypatch.setattr(
            mcp.codex, "read_managed_mcp_urls", lambda *_a: managed_files.get("codex", {})
        )

    def test_reports_configured_servers_as_a_table(self, monkeypatch, capsys):
        self._patch(
            monkeypatch,
            live={
                "claude": {
                    "system-ai-github": mcp.LIVE_CONNECTED,
                    "databricks-genie-abc": mcp.LIVE_FAILED,
                    "databricks-skill-registry": mcp.LIVE_CONNECTED,
                },
                "codex": {"system-ai-github": mcp.LIVE_ENABLED},
            },
        )

        assert mcp.list_mcp_command() == 0

        out = _unwrap(capsys.readouterr().out)
        # One table with NAME/LOCATION/AGENTS/STATUS columns.
        assert "NAME" in out and "LOCATION" in out and "AGENTS" in out and "STATUS" in out
        assert "system-ai-github" in out
        assert "claude, codex" in out
        # connected (claude) + enabled (codex) collapse to a single healthy token, not a split.
        assert "connected" in out
        assert "claude:connected" not in out
        # The workspace-managed server is tagged, and its failed status shows.
        assert "databricks-genie-abc" in out
        assert "(managed)" in out
        assert "failed" in out
        # The skills connection is NOT listed here — it's reported by the skill commands.
        assert "databricks-skill-registry" not in out

    def test_tags_servers_from_the_os_managed_files(self, monkeypatch, capsys):
        # Managed servers delivered through the OS-managed files (not ug state) are read back and
        # tagged (managed), unioning their agents with any user-scope registration of the same name.
        self._patch(
            monkeypatch,
            managed_files={
                "claude": {"system-ai-slack": f"{WS}/ai-gateway/mcp-services/system.ai.slack"},
                "codex": {"system-ai-slack": f"{WS}/ai-gateway/mcp-services/system.ai.slack"},
            },
            live={
                "claude": {"system-ai-slack": mcp.LIVE_CONNECTED},
                "codex": {"system-ai-slack": mcp.LIVE_ENABLED},
            },
        )

        assert mcp.list_mcp_command() == 0

        out = _unwrap(capsys.readouterr().out)
        assert "system-ai-slack" in out
        assert "(managed)" in out
        assert "claude, codex" in out

    def test_marks_server_missing_when_absent_from_agent_listing(self, monkeypatch, capsys):
        # Agents list nothing, so servers ug configured show STATUS "missing".
        self._patch(monkeypatch, live={"claude": {}, "codex": {}})
        assert mcp.list_mcp_command() == 0
        assert "missing" in _unwrap(capsys.readouterr().out)

    def test_needs_sign_in_status_and_hint(self, monkeypatch, capsys):
        # Claude reachable but unauthenticated (HTTP OAuth) => "needs sign-in", not "unknown",
        # and the footer explains how to authenticate.
        self._patch(
            monkeypatch,
            live={
                "claude": {"system-ai-github": mcp.LIVE_NEEDS_AUTH},
                "codex": {"system-ai-github": mcp.LIVE_ENABLED},
            },
        )
        assert mcp.list_mcp_command() == 0
        out = _unwrap(capsys.readouterr().out)
        assert "needs sign-in" in out
        assert "unknown" not in out
        # claude (needs sign-in) and codex (enabled) disagree, so the cell splits per-agent.
        assert "claude:needs sign-in" in out
        assert "one-time connection login" in out

    def test_agent_not_installed_is_flagged(self, monkeypatch, capsys):
        # Only claude installed; codex diverges to "not installed" in the split status cell.
        self._patch(monkeypatch, installed=("claude",), live={"claude": {}})
        assert mcp.list_mcp_command() == 0
        assert "not installed" in _unwrap(capsys.readouterr().out)

    def test_summarizes_other_servers_as_a_count(self, monkeypatch, capsys):
        # Servers ug didn't configure are counted per agent, not dumped by name.
        self._patch(
            monkeypatch,
            live={"claude": {"some-other-mcp": mcp.LIVE_CONNECTED}, "codex": {}},
        )
        assert mcp.list_mcp_command() == 0
        out = _unwrap(capsys.readouterr().out)
        assert "Other MCP servers not configured by ug" in out
        assert "claude: 1" in out
        assert "some-other-mcp" not in out

    def test_agents_scope_limits_report(self, monkeypatch, capsys):
        self._patch(
            monkeypatch,
            live={
                "claude": {"system-ai-github": mcp.LIVE_CONNECTED},
                "codex": {"system-ai-github": mcp.LIVE_ENABLED},
            },
        )
        assert mcp.list_mcp_command(agents={"claude"}) == 0
        out = _unwrap(capsys.readouterr().out)
        # Only claude appears in the AGENTS column and the other-servers count.
        assert "claude" in out
        assert "codex" not in out

    def test_codex_caveat_shown_only_when_codex_reported(self, monkeypatch, capsys):
        # With Codex in scope the note carries its enabled/disabled caveat.
        self._patch(monkeypatch, live={"claude": {}, "codex": {}})
        assert mcp.list_mcp_command() == 0
        assert "Codex reports enabled/disabled" in _unwrap(capsys.readouterr().out)

    def test_config_only_status_note_does_not_claim_live_probe(self, monkeypatch, capsys):
        self._patch(monkeypatch, installed=("claude", "codex"))
        monkeypatch.setattr(mcp.shutil, "which", lambda binary: None)
        monkeypatch.setattr(mcp, "_config_only_mcp_client", lambda client: True)
        assert mcp.list_mcp_command() == 0
        out = _unwrap(capsys.readouterr().out)
        assert "config-only status is from config, not live health" in out
        assert "Codex reports enabled/disabled" not in out

    def test_caveat_names_codex_and_copilot_when_both_reported(self, monkeypatch, capsys):
        self._patch(
            monkeypatch, installed=("claude", "codex", "copilot"), live={"codex": {}, "copilot": {}}
        )
        assert mcp.list_mcp_command() == 0
        assert "Codex and GitHub Copilot CLI report enabled/disabled" in _unwrap(
            capsys.readouterr().out
        )

    def test_codex_caveat_omitted_when_scoped_out(self, monkeypatch, capsys):
        # Scoping Codex out drops the Codex clause from the note.
        self._patch(monkeypatch, live={"claude": {}, "codex": {}})
        assert mcp.list_mcp_command(agents={"claude"}) == 0
        assert "Codex reports enabled/disabled" not in _unwrap(capsys.readouterr().out)

    def test_unknown_agent_raises(self, monkeypatch):
        self._patch(monkeypatch)
        with pytest.raises(RuntimeError, match="Unknown agent"):
            mcp.list_mcp_command(agents={"bogus"})

    def test_no_configured_servers_still_succeeds(self, monkeypatch, capsys):
        monkeypatch.setattr(mcp, "load_state", lambda: {"workspace": WS, "available_tools": []})
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: [])
        monkeypatch.setattr(mcp, "query_live_mcp_status", lambda client: {})
        assert mcp.list_mcp_command() == 0
        out = _unwrap(capsys.readouterr().out)
        assert "No MCP servers are configured by ug" in out
        assert "No supported MCP clients are installed" in out


def test_setup_mcp_clients_user_messages_name_ug_not_ucode(monkeypatch, capsys):
    """User-facing hints must say `ug`; `ucode` is only the internal package name."""
    monkeypatch.setattr(mcp, "purge_cross_workspace_mcp_residue", lambda *a, **k: None)
    monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
    monkeypatch.setattr(mcp, "configured_mcp_clients", lambda state, installed: ["claude"])

    state = {
        "workspace": "https://example.cloud.databricks.com",
        "available_tools": ["claude", "codex"],
    }
    mcp.setup_mcp_clients(state, "Add MCP Servers", require_auth=False)
    out = _unwrap(capsys.readouterr().out)
    assert "Codex is configured in ug but not installed" in out
    assert "ucode" not in out

    with pytest.raises(RuntimeError, match="`ug configure --agents codex`"):
        mcp.setup_mcp_clients(state, "Add MCP Servers", require_auth=False, agents={"codex"})
    with pytest.raises(RuntimeError, match="Run `ug configure` first"):
        mcp.setup_mcp_clients({}, "Add MCP Servers")


def test_setup_mcp_clients_names_vs_code_for_copilot(monkeypatch, capsys):
    """VS Code reads the MCP file ug writes for Copilot CLI, so registering names both."""
    monkeypatch.setattr(mcp, "purge_cross_workspace_mcp_residue", lambda *a, **k: None)
    monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude", "copilot"])
    monkeypatch.setattr(
        mcp, "configured_mcp_clients", lambda state, installed: ["claude", "copilot"]
    )

    mcp.setup_mcp_clients(
        {"workspace": WS}, "Managed MCP Servers", require_auth=False, action_note="Registering for"
    )

    assert "Registering for: Claude Code, GitHub Copilot (CLI, VS Code and app)" in _unwrap(
        capsys.readouterr().out
    )


class TestSameHostWorkspaceSwitch:
    def test_entries_from_another_workspace_on_the_same_host_are_foreign(self):
        from ucode.mcp import _partition_mcp_entries_by_workspace

        entries = [{"name": "a", "url": "https://acme.cloud.databricks.com/api/2.0/mcp/x"}]
        assert _partition_mcp_entries_by_workspace(
            entries, "https://acme.cloud.databricks.com"
        ) == (
            entries,
            [],
        )
        assert _partition_mcp_entries_by_workspace(
            entries, "https://acme.cloud.databricks.com", same_host_switch=True
        ) == ([], entries)
