"""Tests for the Cursor CLI agent integration (LLM Gateway helper + MCP)."""

from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace

import pytest

from ucode.agents import cursor

WS = "https://example.databricks.com"
# The proxy argv ucode registers for every MCP server (see build_mcp_proxy_argv).
PROXY_ARGV = ["ucode", "mcp-proxy", "--url", f"{WS}/api/2.0/mcp/functions/system/ai"]


class TestMcpServerEntry:
    def test_builds_stdio_command_entry_from_proxy_argv(self):
        entry = cursor.build_mcp_server_entry(PROXY_ARGV)
        # Cursor's stdio schema splits argv into command + args; no token here —
        # the proxy authenticates itself.
        assert entry == {"command": "ucode", "args": PROXY_ARGV[1:]}
        assert "headers" not in entry

    def test_http_entry_pins_cursor_cimd_client(self):
        assert cursor.build_http_mcp_server_entry("https://ws/mcp", "https://cursor.com/id") == {
            "url": "https://ws/mcp",
            "auth": {"CLIENT_ID": "https://cursor.com/id"},
        }

    @pytest.mark.parametrize(
        ("version", "supported"),
        [("2026.01.23-abc", False), ("2026.10.22-abc", True)],
    )
    def test_native_cimd_requires_supported_cursor_build(self, monkeypatch, version, supported):
        monkeypatch.setattr(
            cursor.subprocess_cross_os,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=0, stdout=version),
        )
        assert cursor.supports_cimd() is supported


class TestWriteMcpServerConfig:
    def test_writes_without_clobbering_existing_entries(self, tmp_path, monkeypatch):
        config_file = tmp_path / "mcp.json"
        monkeypatch.setattr(cursor, "CURSOR_MCP_CONFIG_PATH", config_file)
        # A pre-existing Cursor config (e.g. the user's own proxy entry).
        config_file.write_text(
            json.dumps({"mcpServers": {"proxy": {"command": "mcp", "args": ["start"]}}}),
            encoding="utf-8",
        )

        removed = cursor.write_mcp_server_config("databricks-system-ai", PROXY_ARGV)

        written = json.loads(config_file.read_text())
        assert removed is False
        assert written["mcpServers"]["proxy"] == {"command": "mcp", "args": ["start"]}
        assert written["mcpServers"]["databricks-system-ai"] == {
            "command": "ucode",
            "args": PROXY_ARGV[1:],
        }

    def test_creates_config_when_absent(self, tmp_path, monkeypatch):
        config_file = tmp_path / "mcp.json"
        monkeypatch.setattr(cursor, "CURSOR_MCP_CONFIG_PATH", config_file)

        removed = cursor.write_mcp_server_config("databricks-sql", PROXY_ARGV)

        assert removed is False
        assert json.loads(config_file.read_text())["mcpServers"]["databricks-sql"]["command"] == (
            "ucode"
        )

    def test_reports_replaced_entry(self, tmp_path, monkeypatch):
        config_file = tmp_path / "mcp.json"
        monkeypatch.setattr(cursor, "CURSOR_MCP_CONFIG_PATH", config_file)
        config_file.write_text(
            json.dumps({"mcpServers": {"databricks-sql": {"command": "old"}}}),
            encoding="utf-8",
        )

        removed = cursor.write_mcp_server_config("databricks-sql", PROXY_ARGV)

        assert removed is True
        assert (
            json.loads(config_file.read_text())["mcpServers"]["databricks-sql"]["args"]
            == (PROXY_ARGV[1:])
        )


class TestRemoveMcpServerConfig:
    def test_removes_without_clobbering_others(self, tmp_path, monkeypatch):
        config_file = tmp_path / "mcp.json"
        monkeypatch.setattr(cursor, "CURSOR_MCP_CONFIG_PATH", config_file)
        config_file.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "databricks-sql": {"command": "ucode"},
                        "proxy": {"command": "keep"},
                    }
                }
            ),
            encoding="utf-8",
        )

        removed = cursor.remove_mcp_server_config("databricks-sql")

        written = json.loads(config_file.read_text())
        assert removed is True
        assert "databricks-sql" not in written["mcpServers"]
        assert written["mcpServers"]["proxy"] == {"command": "keep"}

    def test_returns_false_when_absent(self, tmp_path, monkeypatch):
        config_file = tmp_path / "mcp.json"
        monkeypatch.setattr(cursor, "CURSOR_MCP_CONFIG_PATH", config_file)
        config_file.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")

        assert cursor.remove_mcp_server_config("databricks-sql") is False


class TestGatewayCliVersionAndHelper:
    @pytest.mark.parametrize(
        ("output", "expected"),
        [
            ("2026.12.14-abc123", (2026, 12, 14)),
            ("2026.12.15-99da7c2\n", (2026, 12, 15)),
            ("not-a-version", None),
            ("", None),
        ],
    )
    def test_parse_cli_version(self, output, expected):
        assert cursor.parse_cli_version(output) == expected

    def test_require_gateway_cli_version_accepts_min_and_newer(self, monkeypatch):
        monkeypatch.setattr(
            cursor.subprocess_cross_os,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=0, stdout="2026.12.14-abc123"),
        )
        assert cursor.require_gateway_cli_version("/usr/local/bin/cursor-agent") == (2026, 12, 14)

    def test_require_gateway_cli_version_rejects_older_build(self, monkeypatch):
        monkeypatch.setattr(
            cursor.subprocess_cross_os,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=0, stdout="2026.12.10-878bda3"),
        )
        with pytest.raises(RuntimeError, match=r"2026\.12\.14"):
            cursor.require_gateway_cli_version("/usr/local/bin/cursor-agent")

    def test_require_gateway_cli_version_rejects_unreadable_version(self, monkeypatch):
        monkeypatch.setattr(
            cursor.subprocess_cross_os,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=1, stdout=""),
        )
        with pytest.raises(RuntimeError, match=r"2026\.12\.14"):
            cursor.require_gateway_cli_version("/usr/local/bin/cursor-agent")

    def test_build_gateway_auth_argv_uses_sys_executable_and_state_cli_profile(self):
        state = {
            "workspace": f"{WS}/",
            "profile": "generic",
            "custom_oauth": {
                "client_id": "cid",
                "redirect_url": "http://localhost:8020",
                "scopes": ["offline_access", "all-apis"],
                "profile": "custom-prof",
            },
        }
        argv = cursor.build_gateway_auth_argv(state)
        assert argv == [
            os.path.abspath(sys.executable),
            "-P",
            "-m",
            "ucode.cli",
            "auth-token",
            "--host",
            WS,
            "--profile",
            "custom-prof",
        ]

    def test_build_gateway_auth_argv_includes_use_pat(self):
        argv = cursor.build_gateway_auth_argv({"workspace": WS, "profile": "p", "use_pat": True})
        assert argv[-3:] == ["--profile", "p", "--use-pat"]

    def test_build_gateway_auth_argv_requires_workspace(self):
        with pytest.raises(RuntimeError, match="ug configure"):
            cursor.build_gateway_auth_argv({})

    def test_write_and_remove_gateway_helper(self, tmp_path):
        path = cursor.write_gateway_helper({"workspace": WS, "profile": "work"}, app_dir=tmp_path)
        assert path.is_file()
        text = path.read_text(encoding="utf-8")
        assert "ucode.cli" in text
        assert "auth-token" in text
        assert WS in text
        assert "work" in text
        assert cursor.remove_gateway_helper(app_dir=tmp_path) is True
        assert not path.exists()
        assert cursor.remove_gateway_helper(app_dir=tmp_path) is False

    def test_render_windows_helper_quotes_arguments(self):
        script = cursor.render_gateway_helper_script(
            [r"C:\Program Files\ug\python.exe", "-m", "ucode.cli", "auth-token", "--host", WS],
            windows=True,
        )
        assert script.startswith("@echo off\r\n")
        assert '"C:\\Program Files\\ug\\python.exe"' in script


class TestLaunch:
    def test_default_launch_keeps_mcp_only_behavior_without_experimental(
        self, tmp_path, monkeypatch
    ):
        execs: list[tuple[list[str], str | None]] = []
        monkeypatch.setattr(cursor, "APP_DIR", tmp_path)
        monkeypatch.delenv(cursor.CURSOR_GATEWAY_HELPER_ENV, raising=False)
        monkeypatch.setattr(
            cursor,
            "exec_or_spawn",
            lambda argv: execs.append((argv, os.environ.get(cursor.CURSOR_GATEWAY_HELPER_ENV))),
        )

        cursor.launch({"workspace": WS}, ["--resume"], binary="/usr/local/bin/cursor-agent")

        assert execs == [(["/usr/local/bin/cursor-agent", "--resume"], None)]
        assert not cursor.gateway_helper_path(tmp_path).exists()

    def test_experimental_sets_gateway_helper_env_and_execs_cursor_agent(
        self, tmp_path, monkeypatch
    ):
        execs: list[tuple[list[str], str | None, str | None]] = []
        monkeypatch.setattr(cursor, "APP_DIR", tmp_path)
        monkeypatch.setattr(
            cursor.subprocess_cross_os,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=0, stdout="2026.12.15-99da7c2"),
        )
        monkeypatch.delenv(cursor.CURSOR_GATEWAY_HELPER_ENV, raising=False)
        monkeypatch.delenv(cursor.CURSOR_GATEWAY_HELPER_TTL_ENV, raising=False)

        def fake_exec(argv):
            execs.append(
                (
                    argv,
                    os.environ.get(cursor.CURSOR_GATEWAY_HELPER_ENV),
                    os.environ.get(cursor.CURSOR_GATEWAY_HELPER_TTL_ENV),
                )
            )

        monkeypatch.setattr(cursor, "exec_or_spawn", fake_exec)

        try:
            cursor.launch(
                {"workspace": WS, "profile": "work"},
                ["--resume"],
                binary="/usr/local/bin/cursor-agent",
                experimental=True,
            )
        finally:
            os.environ.pop(cursor.CURSOR_GATEWAY_HELPER_ENV, None)
            os.environ.pop(cursor.CURSOR_GATEWAY_HELPER_TTL_ENV, None)

        expected_helper = os.fspath(cursor.gateway_helper_path(tmp_path))
        assert execs == [
            (
                ["/usr/local/bin/cursor-agent", "--resume"],
                expected_helper,
                str(cursor.CURSOR_GATEWAY_HELPER_TTL_MS),
            )
        ]

    def test_experimental_rejects_cursor_agent_below_min_version(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cursor, "APP_DIR", tmp_path)
        monkeypatch.setattr(
            cursor.subprocess_cross_os,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=0, stdout="2026.12.04-old"),
        )
        with pytest.raises(RuntimeError, match=r"2026\.12\.14"):
            cursor.launch(
                {"workspace": WS},
                [],
                binary="/usr/local/bin/cursor-agent",
                experimental=True,
            )
        assert not cursor.gateway_helper_path(tmp_path).exists()


class TestConfigureManagedMcpSync:
    @pytest.mark.parametrize("agent_name", ["cursor", "cursor-ide"])
    @pytest.mark.parametrize("scope_flags", [[], ["--user"]])
    def test_configure_cursor_syncs_managed_mcp_servers(
        self, tmp_path, monkeypatch, agent_name, scope_flags
    ):
        from typer.testing import CliRunner

        from ucode import cli as cli_mod

        saved_state = {"workspace": WS, "profile": "work"}
        synced: list[tuple[dict | None, set[str] | None]] = []

        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(
            cli_mod,
            "_configure_shared_workspace_states",
            lambda *a, **k: [dict(saved_state)],
        )
        monkeypatch.setattr(cli_mod, "_restore_mcp_after_workspace_switch", lambda *a, **k: None)
        monkeypatch.setattr(cli_mod, "load_state", lambda: saved_state)
        monkeypatch.setattr(cli_mod, "save_state", lambda st: saved_state.update(st))
        monkeypatch.setattr(
            cli_mod,
            "_refresh_configured_policy",
            lambda *a, **k: (
                {"mcp_servers": {"sources": ["system.ai.web_search"]}},
                "published",
            ),
        )
        monkeypatch.setattr(cli_mod, "refuse_user_scope_over_managed_files", lambda *a, **k: None)
        monkeypatch.setattr(cli_mod, "note_user_scope_over_managed_config", lambda *a, **k: None)
        monkeypatch.setattr(
            cli_mod,
            "_configure_managed_mcp_servers",
            lambda managed, *, extra_agents=None, only_agents=None: (
                synced.append((managed, only_agents if only_agents is not None else extra_agents))
                or []
            ),
        )

        result = CliRunner().invoke(
            cli_mod.app,
            ["configure", "--workspace", WS, *scope_flags, "--agents", agent_name],
        )

        assert result.exit_code == 0, result.output
        assert "cursor" in saved_state.get("mcp_clients", [])
        assert synced == [({"mcp_servers": {"sources": ["system.ai.web_search"]}}, {"cursor"})]

    def test_configure_global_skips_cursor_ide(self, monkeypatch):
        from typer.testing import CliRunner

        from ucode import cli as cli_mod

        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(cli_mod, "_configure_global_from_agent_config", lambda **k: None)
        monkeypatch.setattr(cli_mod, "_require_shared_installation", lambda: None)
        called = False

        def fail_configure(*a, **k):
            nonlocal called
            called = True

        monkeypatch.setattr(cli_mod, "configure_workspace_command", fail_configure)
        monkeypatch.setattr(cli_mod, "_configure_shared_workspace_states", fail_configure)

        result = CliRunner().invoke(
            cli_mod.app,
            ["configure", "--workspace", WS, "--global", "--agents", "cursor-ide"],
        )

        assert result.exit_code == 0, result.output
        assert not called
        assert "cursor-ide" in result.output

    @pytest.mark.parametrize(
        ("machine_only", "installed", "expect_cursor"),
        [
            (False, ["claude", "cursor"], True),
            (False, ["claude"], False),
            (True, ["claude", "cursor"], False),
        ],
        ids=["bare-or-user-with-cursor", "bare-or-user-without-cursor", "global-skips-cursor"],
    )
    def test_configure_managed_mcp_auto_includes_installed_cursor(
        self, monkeypatch, machine_only, installed, expect_cursor
    ):
        from ucode import cli as cli_mod

        seen: dict[str, set[str]] = {}
        monkeypatch.setattr(cli_mod, "load_state", lambda: {"workspace": WS})
        monkeypatch.setattr(cli_mod, "machine_wide_only", lambda: machine_only)
        monkeypatch.setattr(cli_mod, "available_mcp_clients", lambda: list(installed))
        monkeypatch.setattr(
            cli_mod,
            "reconcile_managed_mcp_servers",
            lambda _managed, agents: seen.update(agents=agents) or [],
        )

        cli_mod._configure_managed_mcp_servers(
            {"enabled_agents": {"claude": {}}, "mcp_servers": {"sources": ["system.ai.dbsql"]}}
        )

        expected = {"claude", "cursor"} if expect_cursor else {"claude"}
        assert seen["agents"] == expected

    @pytest.mark.parametrize(
        ("scope_args", "expect_cursor_mcp"),
        [
            ([], True),
            (["--user"], True),
            (["--global"], False),
        ],
        ids=["bare", "user", "global"],
    )
    def test_cursor_only_managed_config_syncs_mcp_by_scope(
        self, monkeypatch, scope_args, expect_cursor_mcp
    ):
        from typer.testing import CliRunner

        from ucode import cli as cli_mod

        managed = {
            "enabled_agents": {"cursor": {}},
            "mcp_servers": {"sources": ["system.ai.web_search"]},
        }
        reconciled_agents: list[set[str]] = []
        skill_calls: list[dict] = []
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(cli_mod, "_require_shared_installation", lambda: None)
        monkeypatch.setattr(cli_mod, "_configure_global_from_agent_config", lambda **_k: None)
        monkeypatch.setattr(cli_mod, "load_state", lambda: {"workspace": WS})
        monkeypatch.setattr(cli_mod, "save_state", lambda _s: None)
        monkeypatch.setattr(cli_mod, "state_workspace_key", lambda _s: WS)
        monkeypatch.setattr(cli_mod, "available_mcp_clients", lambda: ["cursor"])
        monkeypatch.setattr(
            cli_mod, "_configure_shared_workspace_states", lambda *_a, **_k: [{"workspace": WS}]
        )
        monkeypatch.setattr(cli_mod, "_refresh_configured_policy", lambda _s, _p: (managed, None))
        monkeypatch.setattr(cli_mod, "_withdraw_kilo_native_config", lambda: None)
        monkeypatch.setattr(cli_mod, "_withdraw_opencode_native_config", lambda: None)
        monkeypatch.setattr(cli_mod, "refuse_user_scope_over_managed_files", lambda _t: None)
        monkeypatch.setattr(
            cli_mod,
            "reconcile_managed_mcp_servers",
            lambda _m, agents: reconciled_agents.append(set(agents)) or [],
        )
        monkeypatch.setattr(cli_mod, "_configure_managed_skills", lambda m: skill_calls.append(m))
        monkeypatch.setattr(cli_mod, "_restore_mcp_after_workspace_switch", lambda *_a: None)
        monkeypatch.setattr(cli_mod, "note_user_scope_over_managed_config", lambda *_a, **_k: None)

        result = CliRunner().invoke(cli_mod.app, ["configure", "--workspace", WS, *scope_args])
        assert result.exit_code == 0, result.output
        expected_agents = {"cursor"} if expect_cursor_mcp else set()
        assert reconciled_agents == [expected_agents]
        assert skill_calls == [managed]

    def test_cursor_only_managed_config_rejects_provider_and_warns_unavailable_agents(
        self, monkeypatch
    ):
        from ucode import cli as cli_mod

        managed = {
            "enabled_agents": {"cursor": {}},
            "mcp_servers": {"sources": ["system.ai.web_search"]},
        }
        warnings: list[str] = []
        monkeypatch.setattr(cli_mod, "load_state", lambda: {"workspace": WS})
        monkeypatch.setattr(cli_mod, "save_state", lambda _s: None)
        monkeypatch.setattr(cli_mod, "state_workspace_key", lambda _s: WS)
        monkeypatch.setattr(
            cli_mod, "_configure_shared_workspace_states", lambda *_a, **_k: [{"workspace": WS}]
        )
        monkeypatch.setattr(cli_mod, "_refresh_configured_policy", lambda _s, _p: (managed, None))
        monkeypatch.setattr(cli_mod, "_withdraw_kilo_native_config", lambda: None)
        monkeypatch.setattr(cli_mod, "_withdraw_opencode_native_config", lambda: None)
        monkeypatch.setattr(cli_mod, "refuse_user_scope_over_managed_files", lambda _t: None)
        monkeypatch.setattr(cli_mod, "print_warning", warnings.append)
        monkeypatch.setattr(cli_mod, "_configure_managed_mcp_servers", lambda *_a, **_k: [])
        monkeypatch.setattr(cli_mod, "_configure_managed_skills", lambda *_a: False)
        monkeypatch.setattr(cli_mod, "_restore_mcp_after_workspace_switch", lambda *_a: None)
        monkeypatch.setattr(cli_mod, "note_user_scope_over_managed_config", lambda *_a, **_k: None)

        with pytest.raises(RuntimeError, match="provider"):
            cli_mod.configure_workspace_command(
                selected_tools=["claude"],
                workspaces=[(WS, None)],
                provider="main.default.foo",
            )

        rc = cli_mod.configure_workspace_command(
            selected_tools=["claude"],
            workspaces=[(WS, None)],
        )
        assert rc == 0
        assert any("Claude Code" in msg for msg in warnings)


class TestWriteUserMcpServers:
    def test_batched_add_remove_preserves_user_entries(self, tmp_path, monkeypatch):
        path = tmp_path / "mcp.json"
        path.write_text(json.dumps({"mcpServers": {"mine": {"command": "z"}, "gone": {}}}))
        monkeypatch.setattr(cursor, "CURSOR_MCP_CONFIG_PATH", path)

        cursor.write_user_mcp_servers(
            {"svc": cursor.build_mcp_server_entry(["ug", "mcp-proxy", "u"])}, {"gone"}
        )

        servers = json.loads(path.read_text())["mcpServers"]
        assert servers["mine"] == {"command": "z"}  # user's own kept
        assert "gone" not in servers
        assert servers["svc"] == {"command": "ug", "args": ["mcp-proxy", "u"]}


class TestManagedMcpEmptyBatchSkipsOAuthProbe:
    def test_empty_working_servers_does_not_probe_cursor_cimd(self, monkeypatch):
        from ucode import mcp as mcp_mod

        monkeypatch.setattr(
            cursor,
            "supports_cimd",
            lambda: (_ for _ in ()).throw(AssertionError("must not probe cursor when working=[]")),
        )
        monkeypatch.setattr(
            mcp_mod,
            "_oauth_http_client",
            lambda *a, **kw: (_ for _ in ()).throw(
                AssertionError("must not call _oauth_http_client when working=[]")
            ),
        )

        changed = mcp_mod.apply_mcp_server_changes(
            [],
            [],
            ["cursor"],
            WS,
            profile=None,
            batch_agents=frozenset({"cursor"}),
            oauth_clients={},
        )
        assert changed is False

    def test_removal_only_does_not_probe_cursor_cimd(self, tmp_path, monkeypatch):
        from ucode import mcp as mcp_mod

        path = tmp_path / "mcp.json"
        path.write_text(json.dumps({"mcpServers": {"old": {"command": "ug"}, "keep": {"x": 1}}}))
        monkeypatch.setattr(cursor, "CURSOR_MCP_CONFIG_PATH", path)
        monkeypatch.setattr(
            mcp_mod,
            "_oauth_http_client",
            lambda *a, **kw: (_ for _ in ()).throw(
                AssertionError("must not probe OAuth during removal-only reconcile")
            ),
        )

        changed = mcp_mod.apply_mcp_server_changes(
            [{"name": "old", "url": f"{WS}/api/2.0/mcp/old", "clients": ["cursor"]}],
            [],
            ["cursor"],
            WS,
            profile=None,
            batch_agents=frozenset({"cursor"}),
            oauth_clients={},
        )
        assert changed is True
        assert list(json.loads(path.read_text())["mcpServers"]) == ["keep"]

    def test_unrelated_client_working_server_does_not_probe_cursor(self, monkeypatch):
        from ucode import mcp as mcp_mod

        probed: list[str] = []
        monkeypatch.setattr(
            mcp_mod,
            "_oauth_http_client",
            lambda client, *a, **kw: probed.append(client) or None,
        )
        monkeypatch.setattr(
            mcp_mod._MCP_CLIENT_MODULES["claude"],
            "write_user_mcp_servers",
            lambda adds, removes: set(adds) | set(removes),
        )

        changed = mcp_mod.apply_mcp_server_changes(
            [],
            [{"name": "svc", "url": f"{WS}/api/2.0/mcp/svc", "clients": ["claude"]}],
            ["claude", "cursor"],
            WS,
            profile=None,
            batch_agents=frozenset({"claude", "cursor"}),
            oauth_clients={},
        )
        assert changed is True
        assert probed == ["claude"]

    def test_reconcile_empty_managed_config_does_not_probe_cursor(self, tmp_path, monkeypatch):
        from tests.auth_test_helpers import isolate_auth_paths
        from ucode import mcp as mcp_mod

        isolate_auth_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(mcp_mod, "load_state", lambda: {"workspace": WS})
        monkeypatch.setattr(mcp_mod, "load_user_mcp_delivery", lambda: (None, []))
        monkeypatch.setattr(mcp_mod, "user_mcp_delivery_pending", lambda: False)
        monkeypatch.setattr(mcp_mod, "available_mcp_clients", lambda: ["cursor"])
        monkeypatch.setattr(mcp_mod, "ensure_databricks_auth", lambda *_a, **_kw: None)
        monkeypatch.setattr(mcp_mod, "published_agent_config_used", lambda: False)
        monkeypatch.setattr(mcp_mod, "save_pending_user_mcp_delivery", lambda *_a, **_kw: None)
        monkeypatch.setattr(mcp_mod, "save_user_mcp_delivery", lambda *_a, **_kw: None)
        monkeypatch.setattr(mcp_mod, "save_state", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            cursor,
            "supports_cimd",
            lambda: (_ for _ in ()).throw(AssertionError("must not probe cursor with no servers")),
        )

        assert mcp_mod.reconcile_managed_mcp_servers({}, {"cursor"}) == []
