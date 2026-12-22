"""Tests for `ug configure --preserve-sessions` across global, bare, user, and Windows paths."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

import ucode.agents as agents_mod
import ucode.cli as cli_mod
import ucode.config_io as config_io_mod
import ucode.databricks as databricks_mod
import ucode.managed_config as managed_config_mod
import ucode.managed_files as managed_files_mod
import ucode.published_agent_config as machine
import ucode.skills as skills_mod
import ucode.skills_download as skills_download_mod
from tests.test_claude_header_mod import _managed_env
from ucode.agents import claude, codex

WS = "https://example.cloud.databricks.com"
UG = "/usr/local/bin/ug"


def _flat(text: str) -> str:
    return "".join(text.split())


def _raw_config(*, claude_config: dict | None = None, codex_config: dict | None = None) -> dict:
    agents = []
    if claude_config is not None:
        agents.append({"agent": "CODING_AGENT_CLAUDE_CODE", "config": dict(claude_config)})
    if codex_config is not None:
        agents.append({"agent": "CODING_AGENT_CODEX", "config": dict(codex_config)})
    return {"default_agent": "CODING_AGENT_CLAUDE_CODE", "enabled_agents": agents}


@pytest.fixture
def published_env(monkeypatch, tmp_path):
    """Isolated Linux environment for `ug configure --global --preserve-sessions` managed runs."""
    from ucode.agents.desktop import setup as desktop_setup

    for module, name in (
        (config_io_mod, "_dry_run"),
        (claude, "_explicit_configure"),
        (codex, "_explicit_configure"),
    ):
        monkeypatch.setattr(module, name, getattr(module, name))
    for module in (managed_files_mod, managed_config_mod, cli_mod, claude, codex):
        monkeypatch.setattr(module, "current_os", lambda: managed_files_mod.OS.LINUX)
    monkeypatch.setattr(databricks_mod, "ug_binary", lambda: UG)
    monkeypatch.setattr(claude, "agent_version", lambda *_a, **_k: "2.1.300")
    monkeypatch.setattr(codex, "agent_version", lambda *_a, **_k: "0.177.4")
    monkeypatch.setattr(machine, "agent_version", lambda *_a, **_k: "0.177.4")
    monkeypatch.setattr(claude, "managed_settings_path", lambda: tmp_path / "claude" / "ms.json")
    monkeypatch.setattr(claude, "_managed_settings_path", lambda: tmp_path / "claude" / "ms.json")
    monkeypatch.setattr(
        claude, "claude_header_mod_root", lambda: tmp_path / "claude" / "ucode-plugins"
    )
    monkeypatch.setattr(
        claude, "CLAUDE_USER_SETTINGS_PATH", tmp_path / "home" / ".claude" / "settings.json"
    )
    monkeypatch.setattr(
        managed_files_mod, "CODEX_SYSTEM_REQUIREMENTS_PATH", tmp_path / "codex" / "req.toml"
    )
    monkeypatch.setattr(
        managed_files_mod, "CODEX_SYSTEM_CONFIG_PATH", tmp_path / "codex" / "config.toml"
    )
    monkeypatch.setattr(machine, "CODEX_MANAGED_CONFIG_PATH", tmp_path / "codex" / "mc.toml")
    monkeypatch.setattr(
        managed_files_mod, "UNITY_GATEWAY_MANAGED_SETTINGS_PATH", tmp_path / "ug" / "ms.json"
    )
    monkeypatch.setattr(
        managed_files_mod,
        "PUBLISHED_AGENT_CONFIG_MARKER_PATH",
        tmp_path / "ug" / "agents-state.json",
    )

    written: dict[Path, str | None] = {}

    def fake_reconcile(files, *, display):
        for path, text in files.items():
            written[path] = text
            if text is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")

    monkeypatch.setattr(machine, "reconcile_privileged_files", fake_reconcile)
    monkeypatch.setattr(claude, "reconcile_privileged_files", fake_reconcile)
    monkeypatch.setattr(machine, "save_managed_state", lambda *a, **k: None)
    monkeypatch.setattr(machine, "has_machine_privileges", lambda: True)
    monkeypatch.setattr(machine, "get_databricks_token", lambda host, profile: "token")
    monkeypatch.setattr(machine, "fetch_databricks_token_without_reauth", lambda *_: "token")
    monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
    monkeypatch.setattr(cli_mod, "install_tool_binary", lambda tool, **kw: True)
    monkeypatch.setattr(desktop_setup, "configure_claude_desktop", lambda state, **_k: None)
    monkeypatch.setattr(desktop_setup, "revert_claude_desktop_mdm", lambda: None)
    return written


def _invoke_global(*args: str):
    return CliRunner().invoke(cli_mod.app, ["configure", "--global", "--workspace", WS, *args])


class TestPublishedGlobalPreserveSessions:
    @pytest.mark.parametrize(
        "codex_config",
        [
            {"smart_routing": {"enabled": True}},
            {
                "agent_native_config": {
                    "codex": {
                        "requirements": {
                            "hooks": {
                                "SessionStart": [
                                    {"hooks": [{"type": "command", "command": "/admin/hook"}]}
                                ]
                            }
                        }
                    }
                }
            },
        ],
        ids=["workspace-routing", "native-hooks"],
    )
    def test_global_codex_hooks_require_administrator(
        self, monkeypatch, published_env, codex_config
    ):
        monkeypatch.setattr(cli_mod.system_cross_os, "is_admin", lambda: False)
        raw = _raw_config(codex_config=codex_config)
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))

        result = _invoke_global("--agents", "codex")

        assert result.exit_code == machine.EXIT_PRIVILEGES, result.output
        assert "Managed Codex hooks require" in result.output
        assert not managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.exists()

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_routing_hooks_are_deferred(self, monkeypatch, published_env, dry_run):
        from ucode.smart_routing import codex_admin

        monkeypatch.setattr(
            codex_admin, "_runtime", lambda: ("/opt/ug/bin/python", "/usr/bin/databricks")
        )
        monkeypatch.setattr(cli_mod.system_cross_os, "is_admin", lambda: True)
        raw = _raw_config(codex_config={"smart_routing": {"enabled": True}})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        args = ["--agents", "codex", "--preserve-sessions"]
        if dry_run:
            args.append("--dry-run")
        result = _invoke_global(*args)
        assert result.exit_code == 0, result.output
        assert not managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.exists()
        assert "skip" in result.output.lower()

    def test_skips_gated_files_with_pending_changes_and_updates_safe_files(
        self, monkeypatch, published_env
    ):
        req = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        cfg = managed_files_mod.CODEX_SYSTEM_CONFIG_PATH
        req.parent.mkdir(parents=True)
        original_req = 'model_provider = "Databricks"\n# existing\n'
        req.write_text(original_req, encoding="utf-8")

        raw = _raw_config(
            claude_config={},
            codex_config={"default_models": {"default_model": "system.ai.gpt-6-1-sol"}},
        )
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))

        result = _invoke_global("--preserve-sessions")

        assert result.exit_code == 0, result.output
        assert req.read_text(encoding="utf-8") == original_req
        assert req not in published_env
        assert not claude.managed_settings_path().exists()
        assert not claude.claude_header_mod_root().exists()
        # Non-breaking Codex config.toml still updates.
        assert cfg.exists()
        assert "skipped" in result.output.lower()
        assert str(req) in _flat(result.output)
        assert str(claude.managed_settings_path()) in _flat(result.output)
        marker = json.loads(
            published_env[managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH] or "{}"
        )
        # Existing requirements.toml stays recorded for future revert; uncreated Claude files do not.
        assert str(req) in marker["agents"]["codex"]["paths"]
        assert marker["agents"]["claude"]["paths"] == []
        assert not managed_files_mod.preserve_sessions()

    def test_couples_requirements_create_legacy_lock_and_referenced_catalog(
        self, monkeypatch, published_env
    ):
        req = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        legacy = machine.CODEX_MANAGED_CONFIG_PATH
        catalog = machine.codex_machine_catalog_path()
        legacy.parent.mkdir(parents=True)
        catalog.write_text('{"models": []}\n', encoding="utf-8")
        legacy_text = f'model_provider = "Databricks"\nmodel_catalog_json = "{catalog}"\n'
        legacy.write_text(legacy_text, encoding="utf-8")

        raw = _raw_config(codex_config={})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))

        result = _invoke_global("--agents", "codex", "--preserve-sessions")

        assert result.exit_code == 0, result.output
        assert not req.exists()
        assert legacy.read_text(encoding="utf-8") == legacy_text
        assert catalog.exists()
        assert str(req) in _flat(result.output)
        marker = json.loads(
            published_env[managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH] or "{}"
        )
        assert str(req) not in marker["agents"]["codex"]["paths"]

    def test_workspace_switch_keeps_marker_and_saved_policy_when_deferred(
        self, monkeypatch, published_env
    ):
        old_ws = "https://old.cloud.databricks.com"
        req = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        req.parent.mkdir(parents=True)
        req.write_text('model_provider = "Databricks"\n', encoding="utf-8")
        previous = {"workspace": old_ws, "agents": {"codex": {"paths": [str(req)]}}}
        monkeypatch.setattr(machine, "published_agent_config_marker", lambda: previous)
        monkeypatch.setattr(
            machine, "get_managed_config", lambda host, token: (_raw_config(codex_config={}), None)
        )
        saved: list[tuple] = []
        monkeypatch.setattr(machine, "save_managed_state", lambda *a, **k: saved.append((a, k)))

        result = _invoke_global("--agents", "codex", "--preserve-sessions")

        assert result.exit_code == 0, result.output
        assert saved == []
        assert managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH not in published_env
        assert old_ws in result.output

    def test_keeps_dropped_agent_paths_in_marker(self, monkeypatch, published_env):
        req = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        req.parent.mkdir(parents=True)
        req.write_text('model_provider = "Databricks"\n', encoding="utf-8")
        previous = {"workspace": WS, "agents": {"codex": {"paths": [str(req)]}}}
        monkeypatch.setattr(machine, "published_agent_config_marker", lambda: previous)
        monkeypatch.setattr(
            machine, "get_managed_config", lambda host, token: (_raw_config(claude_config={}), None)
        )

        result = _invoke_global("--preserve-sessions")

        assert result.exit_code == 0, result.output
        assert req.exists()
        marker = json.loads(
            published_env[managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH] or "{}"
        )
        assert marker["agents"]["codex"]["paths"] == [str(req)]

    def test_unchanged_files_do_not_warn(self, monkeypatch, published_env):
        raw = _raw_config(claude_config={}, codex_config={})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))

        # Populate files normally without --preserve-sessions.
        first = _invoke_global()
        assert first.exit_code == 0, first.output
        assert managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.exists()
        assert claude.managed_settings_path().exists()

        # Re-run with --preserve-sessions when everything is already up to date -> silent.
        second = _invoke_global("--preserve-sessions")
        assert second.exit_code == 0, second.output
        assert "skipped" not in second.output.lower()
        assert "pending changes" not in second.output.lower()

    def test_dry_run_previews_skip_and_writes_nothing(self, monkeypatch, published_env):
        raw = _raw_config(codex_config={})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))

        result = _invoke_global("--agents", "codex", "--preserve-sessions", "--dry-run")

        assert result.exit_code == 0, result.output
        assert published_env == {}
        assert "Would skip" in result.output


class TestMergeAndUserPreserveSessions:
    def test_claude_merge_skips_managed_settings_and_mods_atomically(
        self, tmp_path, monkeypatch, capsys
    ):
        managed_path, mod_root, writes = _managed_env(tmp_path, monkeypatch)
        managed_files_mod.request_explicit_managed_writes()
        claude.request_explicit_configure(True)
        managed_files_mod.set_preserve_sessions(True)

        claude.write_tool_config(
            {"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4"
        )

        assert writes == []
        assert not managed_path.exists()
        assert not mod_root.exists()
        out = _flat(capsys.readouterr().out)
        assert "Skipped" in out
        assert str(managed_path) in out

    def test_claude_merge_is_silent_when_unchanged(self, tmp_path, monkeypatch, capsys):
        _managed_env(tmp_path, monkeypatch)
        managed_files_mod.request_explicit_managed_writes()
        claude.request_explicit_configure(True)
        claude.write_tool_config(
            {"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4"
        )
        capsys.readouterr()

        managed_files_mod.set_preserve_sessions(True)
        claude.write_tool_config(
            {"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4"
        )

        assert "Skipped" not in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("os_kind", "filename"),
        [
            (managed_files_mod.OS.LINUX, "managed_config.toml"),
            (managed_files_mod.OS.WINDOWS, "requirements.toml"),
        ],
        ids=["linux-managed-config", "windows-requirements"],
    )
    def test_codex_merge_skips_on_changes_and_silent_when_unchanged(
        self, tmp_path, monkeypatch, capsys, os_kind, filename
    ):
        target = tmp_path / filename
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: target)
        monkeypatch.setattr(codex, "current_os", lambda: os_kind)
        monkeypatch.setattr(managed_files_mod, "current_os", lambda: os_kind)
        monkeypatch.setattr(managed_files_mod, "managed_files_supported", lambda: True)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda **kw: True)
        monkeypatch.setattr(managed_files_mod, "managed_writes_allowed", lambda **kw: True)
        monkeypatch.setattr(managed_files_mod, "MANAGED_BACKUP_DIR", tmp_path / "backups")
        monkeypatch.setattr(
            managed_files_mod,
            "MANAGED_BACKUP_MANIFEST_PATH",
            tmp_path / "backups" / "manifest.json",
        )
        monkeypatch.setattr(
            managed_files_mod,
            "_privileged_replace",
            lambda p, text: (p.parent.mkdir(parents=True, exist_ok=True), p.write_text(text)),
        )
        monkeypatch.setattr(codex, "_explicit_configure", True)
        managed_files_mod.request_explicit_managed_writes()

        def compose(existing: dict) -> dict:
            return {
                **existing,
                "model_provider": "Databricks",
                "model_providers": {
                    "Databricks": {
                        "name": "Databricks Unity Gateway",
                        "base_url": f"{WS}/ai-gateway/codex/v1",
                        "wire_api": "responses",
                    }
                },
            }

        state: dict = {"workspace": WS}
        managed_files_mod.set_preserve_sessions(True)

        wrote = codex._reconcile_managed_config(state, compose)

        assert wrote is False
        assert not target.exists()
        assert str(target) in _flat(capsys.readouterr().out)

        managed_files_mod.set_preserve_sessions(False)
        assert codex._reconcile_managed_config(state, compose) is True
        assert target.exists()
        capsys.readouterr()

        managed_files_mod.set_preserve_sessions(True)
        assert codex._reconcile_managed_config(state, compose) is False
        assert "Skipped" not in capsys.readouterr().out

    def test_claude_and_codex_managed_mcp_defer_without_deleting_user_mcps(
        self, tmp_path, monkeypatch, capsys
    ):
        from ucode import mcp as mcp_mod

        claude_path = tmp_path / "claude" / "managed-settings.json"
        claude_path.parent.mkdir(parents=True)
        claude_path.write_text("{}", encoding="utf-8")
        claude_json = tmp_path / "home" / ".claude.json"
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: claude_path)
        monkeypatch.setattr(claude, "claude_code_config_path", lambda: claude_json)
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda **kw: True)
        monkeypatch.setattr(claude, "managed_settings_skipped", lambda: False)

        codex_path = tmp_path / "codex" / "managed_config.toml"
        codex_path.parent.mkdir(parents=True)
        codex_path.write_text('model_provider = "Databricks"\n', encoding="utf-8")
        user_codex = tmp_path / "user-codex.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: codex_path)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda **kw: True)
        monkeypatch.setattr(codex, "managed_settings_skipped", lambda: False)
        monkeypatch.setattr(codex, "user_mcp_config_path", lambda: user_codex)

        managed_files_mod.set_preserve_sessions(True)

        assert claude.reconcile_managed_mcp({}, {"slack": {"type": "http", "url": WS}}) is False
        assert json.loads(claude_path.read_text(encoding="utf-8")) == {}
        assert not claude_json.exists()
        assert codex.reconcile_managed_mcp({}, {"slack": {"url": WS}}) is False
        assert "mcp_servers" not in codex_path.read_text(encoding="utf-8")
        assert not user_codex.exists()
        out = _flat(capsys.readouterr().out)
        assert str(claude_path) in out
        assert str(codex_path) in out

        # Orchestration keeps existing Codex user MCPs intact and retains pending delivery ledger.
        user_codex.write_text('[mcp_servers.slack]\nurl = "https://old"\n', encoding="utf-8")
        saved_states: list[dict] = []
        pending_deliveries: list[tuple] = []
        completed_deliveries: list[tuple] = []
        server = {
            "name": "slack",
            "url": f"{WS}/api/2.0/mcp/external/slack",
            "clients": ["codex"],
        }
        state: dict = {
            "workspace": WS,
            "available_tools": ["codex"],
            "managed_mcp_servers": [server],
        }
        monkeypatch.setattr(mcp_mod, "load_state", lambda: state)
        monkeypatch.setattr(mcp_mod, "save_state", lambda s: saved_states.append(dict(s)))
        monkeypatch.setattr(mcp_mod, "available_mcp_clients", lambda: ["codex"])
        monkeypatch.setattr(mcp_mod, "configured_mcp_clients", lambda _s, _a: ["codex"])
        monkeypatch.setattr(mcp_mod, "setup_mcp_clients", lambda *a, **k: (WS, None, ["codex"]))
        monkeypatch.setattr(mcp_mod, "_resolve_managed_mcp_servers", lambda *a, **k: [server])
        monkeypatch.setattr(
            mcp_mod, "_managed_connection_login_requirements", lambda *a, **k: set()
        )
        monkeypatch.setattr(mcp_mod, "load_user_mcp_delivery", lambda: (WS, [server]))
        monkeypatch.setattr(mcp_mod, "user_mcp_delivery_pending", lambda: False)
        monkeypatch.setattr(
            mcp_mod,
            "save_pending_user_mcp_delivery",
            lambda *a, **k: pending_deliveries.append((a, k)),
        )
        monkeypatch.setattr(
            mcp_mod,
            "save_user_mcp_delivery",
            lambda *a, **k: completed_deliveries.append((a, k)),
        )
        monkeypatch.setattr(codex, "managed_mcp_uses_managed_file", lambda: True)
        monkeypatch.setattr(mcp_mod, "oauth_client_available", lambda *a, **k: False)
        monkeypatch.setattr(mcp_mod, "workspace_supports_cimd", lambda *a, **k: False)
        monkeypatch.setattr(
            mcp_mod,
            "_batch_remove_stale_servers",
            lambda rem, **_k: (
                rem["codex"] and pytest.fail("must not delete user MCP when managed write deferred")
            ),
        )

        managed_files_mod.set_preserve_sessions(True)
        mcp_mod.reconcile_managed_mcp_servers(
            {"mcp_servers": {"servers": ["system.ai.slack"]}},
            {"codex"},
        )
        assert "slack" in user_codex.read_text(encoding="utf-8")
        assert pending_deliveries
        assert completed_deliveries == []

    def test_claude_user_mcp_deferral_retains_pending_ledger(self, tmp_path, monkeypatch):
        from ucode import mcp as mcp_mod

        claude_json = tmp_path / ".claude.json"
        claude_json.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
        monkeypatch.setattr(claude, "claude_code_config_path", lambda: claude_json)
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)

        server = {
            "name": "slack",
            "url": f"{WS}/api/2.0/mcp/external/slack",
            "clients": ["claude"],
        }
        state: dict = {
            "workspace": WS,
            "available_tools": ["claude"],
            "managed_mcp_servers": [],
        }
        completed_deliveries: list[tuple] = []
        monkeypatch.setattr(mcp_mod, "load_state", lambda: state)
        monkeypatch.setattr(mcp_mod, "save_state", lambda s: state.update(s))
        monkeypatch.setattr(mcp_mod, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp_mod, "configured_mcp_clients", lambda _s, _a: ["claude"])
        monkeypatch.setattr(mcp_mod, "setup_mcp_clients", lambda *a, **k: (WS, None, ["claude"]))
        monkeypatch.setattr(mcp_mod, "_resolve_managed_mcp_servers", lambda *a, **k: [server])
        monkeypatch.setattr(
            mcp_mod, "_managed_connection_login_requirements", lambda *a, **k: set()
        )
        monkeypatch.setattr(mcp_mod, "load_user_mcp_delivery", lambda: (WS, []))
        monkeypatch.setattr(mcp_mod, "user_mcp_delivery_pending", lambda: False)
        monkeypatch.setattr(mcp_mod, "save_pending_user_mcp_delivery", lambda *a, **k: None)
        monkeypatch.setattr(
            mcp_mod,
            "save_user_mcp_delivery",
            lambda *a, **k: completed_deliveries.append((a, k)),
        )
        monkeypatch.setattr(claude, "managed_mcp_uses_managed_file", lambda *a, **k: False)
        monkeypatch.setattr(mcp_mod, "oauth_client_available", lambda *a, **k: False)
        monkeypatch.setattr(mcp_mod, "workspace_supports_cimd", lambda *a, **k: False)

        managed_files_mod.set_preserve_sessions(True)
        mcp_mod.reconcile_managed_mcp_servers(
            {"mcp_servers": {"servers": ["system.ai.slack"]}},
            {"claude"},
        )
        # Ledger did not advance past the deferred write.
        assert state["managed_mcp_servers"] == []
        assert completed_deliveries == []
        assert json.loads(claude_json.read_text(encoding="utf-8")) == {"mcpServers": {}}

    def test_claude_user_files_and_skills_defer_only_on_changes(
        self, tmp_path, monkeypatch, capsys
    ):
        home = tmp_path / "home"
        home.mkdir()
        claude_json = home / ".claude.json"
        claude_json.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
        user_settings = home / ".claude" / "settings.json"
        user_settings.parent.mkdir(parents=True)
        user_settings.write_text(
            json.dumps({"model": "ug-auto-old", "modelOverrides": {"ug-auto-old": "sonnet"}}),
            encoding="utf-8",
        )
        ucode_settings = home / ".claude" / "ucode-settings.json"
        ucode_settings.write_text(
            json.dumps({"modelOverrides": {"ug-auto-old": "sonnet"}}), encoding="utf-8"
        )
        monkeypatch.setattr(claude, "claude_code_config_path", lambda: claude_json)
        monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", user_settings)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", ucode_settings)
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

        managed_files_mod.set_preserve_sessions(True)

        removed = claude.write_user_mcp_servers({"slack": {"type": "http", "url": WS}}, set())
        assert removed == set()
        assert json.loads(claude_json.read_text(encoding="utf-8")) == {"mcpServers": {}}

        claude.cleanup_auto_configuration()
        assert "ug-auto-old" in user_settings.read_text(encoding="utf-8")
        # ucode-settings.json is skipped together with settings.json so aliases stay consistent.
        assert "ug-auto-old" in ucode_settings.read_text(encoding="utf-8")

        dest = skills_mod.install_skill(skills_mod.SMART_ROUTER_SKILL, "claude", home=home)
        assert not dest.exists()

        ref = skills_download_mod.SkillRef(
            catalog="main",
            schema="default",
            securable_name="demo",
            bundle_name="demo",
        )
        monkeypatch.setattr(skills_download_mod, "load_state", lambda: {"workspace": WS})
        monkeypatch.setattr(skills_download_mod, "get_databricks_token", lambda *a, **k: "tok")
        monkeypatch.setattr(
            skills_download_mod,
            "_resolve_managed_skills",
            lambda *a, **k: ([ref], {"main.default.demo"}),
        )
        monkeypatch.setattr(skills_download_mod, "records_for_scope", lambda *a, **k: [])
        monkeypatch.setattr(
            skills_download_mod,
            "skill_dir_roots",
            lambda _p: [home / ".claude" / "skills", home / ".agents" / "skills"],
        )
        monkeypatch.setattr(
            skills_download_mod,
            "_fetch_bundles_and_write",
            lambda *a, **k: pytest.fail("should not download skills under --preserve-sessions"),
        )
        written_skills, removed_skills = skills_download_mod.reconcile_managed_skills(
            {"skills": {"names": ["main.default.demo"]}}
        )
        assert (written_skills, removed_skills) == ([], [])

        out = _flat(capsys.readouterr().out)
        assert str(claude_json) in out
        assert str(user_settings) in out
        assert str(dest) in out

        # No-op ~/.claude.json write (including removing absent names when mcpServers is absent) stays silent.
        claude_json.write_text("{}", encoding="utf-8")
        managed_files_mod.set_preserve_sessions(True)
        claude.write_user_mcp_servers({}, {"absent"})
        assert "Skipped" not in capsys.readouterr().out

    def test_same_bundle_name_skill_fqn_replacement_reinstalls_in_normal_mode(
        self, tmp_path, monkeypatch
    ):
        home = tmp_path / "home"
        claude_dir = home / ".claude" / "skills" / "demo"
        agents_dir = home / ".agents" / "skills" / "demo"
        claude_dir.mkdir(parents=True)
        agents_dir.mkdir(parents=True)
        (claude_dir / "SKILL.md").write_text("old", encoding="utf-8")
        (agents_dir / "SKILL.md").write_text("old", encoding="utf-8")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

        new_ref = skills_download_mod.SkillRef(
            catalog="main",
            schema="new_schema",
            securable_name="demo",
            bundle_name="demo",
        )
        stale_record = {
            "fqn": "main.old_schema.demo",
            "bundle_name": "demo",
            "dirs": [str(claude_dir), str(agents_dir)],
        }
        fetched: list[list[str]] = []

        def fake_remove(records):
            for rec in records:
                for directory in rec["dirs"]:
                    for child in Path(directory).iterdir():
                        child.unlink()
                    Path(directory).rmdir()

        def fake_fetch(ws, tok, missing_refs, roots, *, label):
            fetched.append([r.fqn for r in missing_refs])
            return missing_refs

        monkeypatch.setattr(skills_download_mod, "load_state", lambda: {"workspace": WS})
        monkeypatch.setattr(skills_download_mod, "get_databricks_token", lambda *a, **k: "tok")
        monkeypatch.setattr(
            skills_download_mod,
            "_resolve_managed_skills",
            lambda *a, **k: ([new_ref], {"main.new_schema.demo"}),
        )
        monkeypatch.setattr(
            skills_download_mod, "records_for_scope", lambda *a, **k: [stale_record]
        )
        monkeypatch.setattr(skills_download_mod, "remove_downloads", fake_remove)
        monkeypatch.setattr(skills_download_mod, "_fetch_bundles_and_write", fake_fetch)
        monkeypatch.setattr(skills_download_mod, "record_downloads", lambda *a, **k: None)
        monkeypatch.setattr(
            skills_download_mod, "report_skill_usage_in_background", lambda *a, **k: None
        )
        monkeypatch.setattr(
            skills_download_mod,
            "skill_dir_roots",
            lambda _p: [home / ".claude" / "skills", home / ".agents" / "skills"],
        )

        written, removed = skills_download_mod.reconcile_managed_skills(
            {"skills": {"names": ["main.new_schema.demo"]}}
        )
        assert removed == ["demo"]
        assert written == ["demo"]
        assert fetched == [["main.new_schema.demo"]]

    def test_codex_relay_returns_blocker_when_lock_withdrawal_is_deferred(
        self, tmp_path, monkeypatch
    ):
        managed_path = tmp_path / "managed_config.toml"
        managed_path.write_text('model_provider = "Databricks"\n', encoding="utf-8")
        monkeypatch.setattr(codex, "current_os", lambda: managed_files_mod.OS.LINUX)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setattr(codex, "managed_settings_skipped", lambda: False)
        monkeypatch.setattr(codex, "withdraw_ug_managed_paths", lambda *a, **k: True)
        monkeypatch.setattr(
            managed_files_mod, "CODEX_SYSTEM_REQUIREMENTS_PATH", tmp_path / "missing-req.toml"
        )
        managed_files_mod.set_preserve_sessions(True)

        blocker = codex._prepare_managed_relay(managed_path, {"workspace": WS})
        assert blocker == (managed_path, ["model_provider"])

    def test_binary_upgrade_and_downgrade_defer_under_preserve_sessions(self, monkeypatch, capsys):
        monkeypatch.setattr(
            agents_mod,
            "_update_installed_tool_binary",
            lambda *a, **k: pytest.fail(
                "should not upgrade or downgrade under --preserve-sessions"
            ),
        )
        monkeypatch.setattr(
            agents_mod,
            "_too_new_downgrade",
            lambda tool: ("0.999.0", "0.177.4") if tool == "codex" else None,
        )
        managed_files_mod.set_preserve_sessions(True)

        agents_mod.ensure_minimum_version("codex", lambda: "Codex is too old")
        assert agents_mod._maybe_downgrade_too_new_tool("codex") is True
        agents_mod.ensure_minimum_version("claude", lambda: "Claude is too old")

        out = capsys.readouterr().out
        assert "Codex binary upgrade" in out
        assert "Codex binary downgrade" in out
        assert "Claude Code binary upgrade" in out

    @pytest.mark.parametrize(
        "scope_args",
        [[], ["--global"], ["--user"]],
        ids=["bare", "global", "user"],
    )
    def test_cli_configure_preserve_sessions_across_all_three_scopes(self, monkeypatch, scope_args):
        seen_preserve: list[bool] = []
        seen_scope: list[str] = []
        seen_machine_only: list[bool] = []

        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        monkeypatch.setattr(cli_mod, "save_requested_mdm_os", lambda: None)
        monkeypatch.setattr(cli_mod, "save_config_scope", lambda scope: seen_scope.append(scope))
        monkeypatch.setattr(claude, "cleanup_auto_configuration", lambda: None)
        monkeypatch.setattr(cli_mod, "_configure_global_from_agent_config", lambda **kw: None)

        def fake_configure(*args, **kwargs):
            seen_preserve.append(managed_files_mod.preserve_sessions())
            seen_machine_only.append(managed_files_mod.machine_wide_only())
            return 0

        monkeypatch.setattr(cli_mod, "configure_workspace_command", fake_configure)

        result = CliRunner().invoke(
            cli_mod.app,
            [
                "configure",
                *scope_args,
                "--preserve-sessions",
                "--workspace",
                WS,
                "--agents",
                "claude",
            ],
        )

        assert result.exit_code == 0, result.output
        assert seen_preserve == [True]
        expected_scope = "user" if "--user" in scope_args else "global"
        assert seen_scope == [expected_scope]
        assert seen_machine_only == ["--global" in scope_args]
        assert managed_files_mod.preserve_sessions() is False

    def test_codex_native_requirements_passthrough_defers(self, tmp_path, monkeypatch, capsys):
        req = tmp_path / "codex" / "requirements.toml"
        cfg = tmp_path / "codex" / "config.toml"
        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.LINUX)
        monkeypatch.setattr(managed_files_mod, "managed_files_supported", lambda: True)
        monkeypatch.setattr(managed_files_mod, "managed_settings_skipped", lambda: False)
        monkeypatch.setattr(managed_files_mod, "managed_writes_allowed", lambda **kw: True)
        monkeypatch.setattr(managed_files_mod, "CODEX_SYSTEM_REQUIREMENTS_PATH", req)
        monkeypatch.setattr(managed_files_mod, "CODEX_SYSTEM_CONFIG_PATH", cfg)
        monkeypatch.setattr(managed_files_mod, "MANAGED_BACKUP_DIR", tmp_path / "backups")
        monkeypatch.setattr(
            managed_files_mod,
            "MANAGED_BACKUP_MANIFEST_PATH",
            tmp_path / "backups" / "manifest.json",
        )
        monkeypatch.setattr(
            managed_files_mod,
            "_privileged_replace",
            lambda p, text: (p.parent.mkdir(parents=True, exist_ok=True), p.write_text(text)),
        )
        monkeypatch.setattr(
            machine,
            "_compose_codex_native",
            lambda _state: ({"features": {"hooks": True}}, {"model": "system.ai.gpt-6-1-sol"}),
        )
        managed_files_mod.request_explicit_managed_writes()
        managed_files_mod.set_preserve_sessions(True)

        wrote = machine.reconcile_codex_native_config({"workspace": WS}, announce=False)

        assert not req.exists()
        assert cfg.exists() and wrote is True
        assert str(req) in _flat(capsys.readouterr().out)
