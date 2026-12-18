"""Tests for the Cursor MCP-only agent integration."""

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


class TestLaunch:
    def test_execs_cursor_agent_without_token_wiring(self, monkeypatch):
        # No OAUTH_TOKEN is set: the proxy handles auth, so launch is a thin exec.
        execs: list[list[str]] = []
        monkeypatch.setattr(cursor, "exec_or_spawn", lambda argv: execs.append(argv))

        cursor.launch({"workspace": WS}, ["--resume"])

        assert execs == [["cursor-agent", "--resume"]]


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

    @pytest.mark.parametrize(
        ("invalid", "write"),
        [
            ("[]", lambda: cursor.write_user_mcp_servers({"svc": {"command": "ug"}}, set())),
            ("[]", lambda: cursor.write_user_mcp_servers({}, {"svc"})),
            ("[]", lambda: cursor.write_mcp_server_config("svc", PROXY_ARGV)),
            ("[]", lambda: cursor.write_http_mcp_server_config("svc", "https://ws/mcp", "id")),
            ('{"mcpServers": ', lambda: cursor.write_mcp_server_config("svc", PROXY_ARGV)),
            ("\xff", lambda: cursor.write_mcp_server_config("svc", PROXY_ARGV)),
        ],
        ids=["batch-add", "batch-remove", "stdio", "http", "malformed-json", "invalid-utf8"],
    )
    def test_invalid_config_is_left_untouched(self, tmp_path, monkeypatch, invalid, write):
        path = tmp_path / "mcp.json"
        path.write_bytes(invalid.encode("latin-1"))
        monkeypatch.setattr(cursor, "CURSOR_MCP_CONFIG_PATH", path)

        with pytest.raises(RuntimeError, match="is invalid"):
            write()

        assert path.read_bytes() == invalid.encode("latin-1")

    @pytest.mark.skipif(
        sys.platform == "win32" or getattr(os, "geteuid", lambda: 0)() == 0,
        reason="needs POSIX permissions as a non-root user",
    )
    def test_unreadable_config_is_reported_as_unreadable(self, tmp_path, monkeypatch):
        path = tmp_path / "mcp.json"
        path.write_text("{}")
        path.chmod(0)
        monkeypatch.setattr(cursor, "CURSOR_MCP_CONFIG_PATH", path)

        try:
            with pytest.raises(RuntimeError, match="Could not read Cursor MCP config"):
                cursor.write_user_mcp_servers({"svc": {"command": "ug"}}, set())
        finally:
            path.chmod(0o600)

    @pytest.mark.parametrize("blank", ["", " \n"])
    def test_blank_config_is_treated_as_empty(self, tmp_path, monkeypatch, blank):
        path = tmp_path / "mcp.json"
        path.write_text(blank)
        monkeypatch.setattr(cursor, "CURSOR_MCP_CONFIG_PATH", path)

        assert cursor.write_mcp_server_config("svc", PROXY_ARGV) is False

        assert json.loads(path.read_text())["mcpServers"]["svc"]["command"] == "ucode"
