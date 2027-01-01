"""Tests for `ug agents` commands and self-managed-agent state helpers."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

import ucode.cli as cli_mod
from tests.conftest import (
    CLAUDE_ONLY_CODING_AGENT_CONFIG,
    CUSTOM_OAUTH_PROFILE,
    custom_oauth_launch_state,
    install_reauth_recovery_cli,
    loopback_json_server,
)
from ucode.cli import app
from ucode.state import (
    SELF_MANAGED_AGENTS_KEY,
    add_self_managed_agent,
    is_self_managed,
    remove_self_managed_agent,
    self_managed_agents,
)

runner = CliRunner()

WORKSPACE = "https://example.databricks.com"
BASE_STATE = {"workspace": WORKSPACE, "managed_configs": {}, "available_tools": ["claude"]}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_state_writes(monkeypatch):
    """Prevent tests from touching the real state file."""
    # Import and patch the by-value alias before mocking its source so both undo to real functions.
    for target in (
        "ucode.agents.desktop.codex_routing.save_state",
        "ucode.state.save_state",
        "ucode.cli.save_state",
        "ucode.agents.save_state",
    ):
        monkeypatch.setattr(target, MagicMock())


@pytest.mark.flaky(reruns=0)
@pytest.mark.parametrize(
    "node",
    [
        "tests/test_agents_commands.py::TestConfigureSharedStateWorkspaceIsolation::"
        "test_destination_does_not_inherit_source_list",
        "tests/test_cli.py::TestConfigureSharedStateUsePat::test_ai_tools_off_by_default_no_flag",
    ],
    ids=["agents", "cli"],
)
def test_state_write_fixtures_restore_cold_desktop_alias(tmp_path, node):
    environment = dict(os.environ)
    for key in ("UG_TEST_SHARD", "UG_TEST_SHARD_REPORT", "UG_QUARANTINE_FILE", "PYTEST_ADDOPTS"):
        environment.pop(key, None)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json,pytest,sys; "
            "code=pytest.main(['-n','0','--reruns','0','-q','--tb=no',sys.argv[1]]); "
            "from ucode.agents.desktop import codex_routing; "
            "from ucode import state; from unittest.mock import NonCallableMock; "
            "print('STATE_ALIAS_RESULT='+json.dumps({'pytest_exit':int(code),"
            "'restored':codex_routing.save_state is state.save_state,"
            "'mock':isinstance(codex_routing.save_state,NonCallableMock)})); "
            "raise SystemExit(code)",
            node,
        ],
        cwd=Path(__file__).resolve().parent.parent,
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    summaries = [
        json.loads(line.removeprefix("STATE_ALIAS_RESULT="))
        for line in result.stdout.splitlines()
        if line.startswith("STATE_ALIAS_RESULT=")
    ]
    assert {"exit": result.returncode, "summaries": summaries} == {
        "exit": 0,
        "summaries": [{"pytest_exit": 0, "restored": True, "mock": False}],
    }


# ---------------------------------------------------------------------------
# State helpers
# ---------------------------------------------------------------------------


class TestSelfManagedAgentsHelpers:
    def test_empty_when_key_absent(self):
        assert self_managed_agents({}) == []

    def test_returns_list_copy(self):
        state = {SELF_MANAGED_AGENTS_KEY: ["opencode"]}
        result = self_managed_agents(state)
        result.append("gemini")
        assert state[SELF_MANAGED_AGENTS_KEY] == ["opencode"]

    def test_is_self_managed_false_when_absent(self):
        assert not is_self_managed({}, "opencode")

    def test_is_self_managed_true_when_present(self):
        state = {SELF_MANAGED_AGENTS_KEY: ["opencode"]}
        assert is_self_managed(state, "opencode")

    def test_add_appends_tool(self):
        state: dict = {}
        add_self_managed_agent(state, "opencode")
        assert state[SELF_MANAGED_AGENTS_KEY] == ["opencode"]

    def test_add_is_idempotent(self):
        state = {SELF_MANAGED_AGENTS_KEY: ["opencode"]}
        add_self_managed_agent(state, "opencode")
        assert state[SELF_MANAGED_AGENTS_KEY] == ["opencode"]

    def test_remove_drops_tool(self):
        state = {SELF_MANAGED_AGENTS_KEY: ["opencode", "gemini"]}
        remove_self_managed_agent(state, "opencode")
        assert state[SELF_MANAGED_AGENTS_KEY] == ["gemini"]

    def test_remove_drops_key_when_list_becomes_empty(self):
        state = {SELF_MANAGED_AGENTS_KEY: ["opencode"]}
        remove_self_managed_agent(state, "opencode")
        assert SELF_MANAGED_AGENTS_KEY not in state

    def test_remove_is_noop_when_absent(self):
        state: dict = {}
        remove_self_managed_agent(state, "opencode")
        assert state == {}

    def test_self_managed_survives_state_mutation(self):
        """add/remove mutate the dict in place so the caller's save_state sees the change."""
        state: dict = {"workspace": WORKSPACE}
        add_self_managed_agent(state, "opencode")
        assert is_self_managed(state, "opencode")
        remove_self_managed_agent(state, "opencode")
        assert not is_self_managed(state, "opencode")
        assert SELF_MANAGED_AGENTS_KEY not in state


# ---------------------------------------------------------------------------
# `ug agents add`
# ---------------------------------------------------------------------------


class TestAgentsAdd:
    @staticmethod
    def _run(args, *, managed=None, state=None):
        state = dict(BASE_STATE) if state is None else state
        with (
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli._fetch_managed_config", return_value=(managed, False)),
            patch("ucode.cli.managed_write_session"),
            patch("ucode.cli._setup_single_agent") as setup_spy,
            patch("ucode.cli.add_self_managed_agent", wraps=add_self_managed_agent) as add_spy,
            patch("ucode.cli.save_state") as save_spy,
        ):
            result = runner.invoke(app, ["agents", "add", *args])
        return result, setup_spy, add_spy, save_spy

    def test_sets_up_and_records(self):
        managed = {"enabled_agents": {"claude": {}}}
        result, setup_spy, add_spy, save_spy = self._run(["opencode"], managed=managed)
        assert result.exit_code == 0, result.output
        assert setup_spy.called  # runs the agent setup flow at add time
        assert setup_spy.call_args.kwargs["apply_managed"] is False  # standalone, not admin config
        assert add_spy.called
        assert save_spy.called
        assert "self-managed" in result.output.lower() or "Added" in result.output

    def test_idempotent_when_already_self_managed(self):
        state = {**BASE_STATE, SELF_MANAGED_AGENTS_KEY: ["opencode"]}
        managed = {"enabled_agents": {"claude": {}}}
        result, setup_spy, add_spy, _ = self._run(["opencode"], managed=managed, state=state)
        assert result.exit_code == 0
        assert not setup_spy.called  # no reconfigure flow yet
        assert not add_spy.called
        assert "already" in result.output

    def test_noop_when_admin_managed(self):
        managed = {"enabled_agents": {"opencode": {}}}
        result, setup_spy, add_spy, _ = self._run(["opencode"], managed=managed)
        assert result.exit_code == 0
        assert not setup_spy.called
        assert not add_spy.called
        assert "admin" in result.output.lower()

    def test_sets_up_and_records_when_no_managed_config(self):
        result, setup_spy, add_spy, save_spy = self._run(["opencode"], managed=None)
        assert result.exit_code == 0
        assert setup_spy.called
        assert add_spy.called
        assert save_spy.called

    def test_unknown_agent_exits_1(self):
        result, *_ = self._run(["notanagent"])
        assert result.exit_code == 1
        assert "Unknown agent" in result.output

    def test_antigravity_can_be_self_managed(self):
        # The managed config has no Antigravity agent, so self-managed is its only path.
        managed = {"enabled_agents": {"claude": {}}}
        result, setup_spy, add_spy, _ = self._run(["antigravity"], managed=managed)
        assert result.exit_code == 0, result.output
        assert setup_spy.called
        assert add_spy.called

    def test_no_workspace_exits_1(self):
        result, setup_spy, *_ = self._run(["opencode"], state={})
        assert result.exit_code == 1
        assert "ug configure" in result.output
        assert not setup_spy.called

    def test_all_valid_agent_names_accepted(self):
        managed = {"enabled_agents": {"claude": {}}}
        for tool in ("codex", "gemini", "copilot", "pi", "opencode"):
            result, setup_spy, add_spy, _ = self._run([tool], managed=managed)
            assert result.exit_code == 0, f"{tool}: {result.output}"
            assert setup_spy.called
            assert add_spy.called


# ---------------------------------------------------------------------------
# `ug agents remove`
# ---------------------------------------------------------------------------


class TestAgentsRemove:
    @staticmethod
    def _run(args, *, managed=None, state=None):
        state = dict(BASE_STATE) if state is None else state
        with (
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli._fetch_managed_config", return_value=(managed, False)),
            patch("ucode.cli.remove_self_managed_agent", wraps=remove_self_managed_agent) as rm_spy,
            patch("ucode.cli.save_state") as save_spy,
        ):
            result = runner.invoke(app, ["agents", "remove", *args])
        return result, rm_spy, save_spy

    def test_removes_existing_self_managed_agent(self):
        state = {**BASE_STATE, SELF_MANAGED_AGENTS_KEY: ["opencode"]}
        managed = {"enabled_agents": {"claude": {}}}
        result, rm_spy, save_spy = self._run(["opencode"], managed=managed, state=state)
        assert result.exit_code == 0, result.output
        assert rm_spy.called
        assert save_spy.called
        assert "Removed" in result.output

    def test_noop_when_not_in_list(self):
        managed = {"enabled_agents": {"claude": {}}}
        result, rm_spy, save_spy = self._run(["opencode"], managed=managed)
        assert result.exit_code == 0
        assert not rm_spy.called
        assert not save_spy.called
        assert "not in" in result.output.lower()

    def test_error_when_admin_managed(self):
        managed = {"enabled_agents": {"opencode": {}}}
        result, rm_spy, save_spy = self._run(["opencode"], managed=managed)
        assert result.exit_code == 1
        assert not rm_spy.called
        assert not save_spy.called
        assert "admin" in result.output.lower()

    def test_unknown_agent_exits_1(self):
        result, _, _ = self._run(["notanagent"])
        assert result.exit_code == 1

    def test_no_workspace_exits_1(self):
        result, _, _ = self._run(["opencode"], state={})
        assert result.exit_code == 1


# ---------------------------------------------------------------------------
# `ug agents list`
# ---------------------------------------------------------------------------


class TestAgentsList:
    @staticmethod
    def _run(*, managed=None, state=None):
        state = dict(BASE_STATE) if state is None else state
        with (
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli._fetch_managed_config", return_value=(managed, False)),
        ):
            result = runner.invoke(app, ["agents", "list"])
        return result

    def test_shows_agent_table(self):
        managed = {"enabled_agents": {"claude": {}}}
        result = self._run(managed=managed)
        assert result.exit_code == 0, result.output
        assert "Claude Code" in result.output

    def test_labels_admin_managed(self):
        managed = {"enabled_agents": {"claude": {}}}
        result = self._run(managed=managed)
        assert "admin-managed" in result.output

    def test_labels_self_managed(self):
        state = {**BASE_STATE, SELF_MANAGED_AGENTS_KEY: ["opencode"]}
        managed = {"enabled_agents": {"claude": {}}}
        result = self._run(managed=managed, state=state)
        assert "self-managed" in result.output
        assert "OpenCode" in result.output

    def test_omits_agents_the_managed_config_does_not_enable(self):
        # In a managed workspace, an agent that is neither admin-enabled nor self-managed is hidden
        # (no "not enabled" row); `ug agents add` surfaces it.
        state = {**BASE_STATE, SELF_MANAGED_AGENTS_KEY: ["opencode"]}
        managed = {"enabled_agents": {"claude": {}}}
        result = self._run(managed=managed, state=state)
        assert result.exit_code == 0, result.output
        assert "not enabled" not in result.output
        assert "Claude Code" in result.output  # admin-managed, shown
        assert "OpenCode" in result.output  # self-managed, shown
        assert "Gemini" not in result.output  # neither, omitted

    def test_self_managed_agent_disappears_after_removal(self):
        managed = {"enabled_agents": {"claude": {}}}
        with_opencode = self._run(
            managed=managed, state={**BASE_STATE, SELF_MANAGED_AGENTS_KEY: ["opencode"]}
        )
        assert "OpenCode" in with_opencode.output
        without_opencode = self._run(managed=managed, state=dict(BASE_STATE))
        assert "OpenCode" not in without_opencode.output

    def test_no_managed_config_shows_only_self_managed(self):
        # Same shape as a managed workspace: no "available" rows, only agents set up as self-managed.
        state = {**BASE_STATE, SELF_MANAGED_AGENTS_KEY: ["codex"]}
        result = self._run(managed=None, state=state)
        assert result.exit_code == 0, result.output
        assert "No managed config" in result.output
        assert "available" not in result.output.lower()
        assert "Codex" in result.output and "self-managed" in result.output
        assert "OpenCode" not in result.output

    def test_no_managed_config_and_nothing_set_up(self):
        result = self._run(managed=None)
        assert result.exit_code == 0, result.output
        assert "No agents set up" in result.output
        assert "ug agents add" in result.output

    def test_no_workspace_exits_1(self):
        result = self._run(state={})
        assert result.exit_code == 1


# ---------------------------------------------------------------------------
# `ug agents` policy reads
# ---------------------------------------------------------------------------


class TestAgentsPolicyReadReauthenticates:
    """The subcommands decide what the workspace governs, so their policy read recovers an
    expired session like bare `ug` instead of reporting a workspace with no policy."""

    @pytest.mark.parametrize(
        ("argv", "self_managed"),
        [
            (["agents", "add", "opencode"], False),
            (["agents", "remove", "opencode"], True),
            (["agents", "list"], True),
        ],
        ids=["add", "remove", "list"],
    )
    def test_the_read_re_signs_in_an_expired_session(
        self, tmp_path, monkeypatch, argv, self_managed
    ):
        monkeypatch.setenv("UG_SKIP_OS_SETTINGS", "1")
        log, signed_in = install_reauth_recovery_cli(monkeypatch, tmp_path)
        with loopback_json_server(
            monkeypatch, {"coding_agent_configs": [CLAUDE_ONLY_CODING_AGENT_CONFIG]}
        ) as (workspace, requests):
            state = {**BASE_STATE, **custom_oauth_launch_state(workspace)}
            if self_managed:
                state[SELF_MANAGED_AGENTS_KEY] = ["opencode"]
            with (
                patch("ucode.cli.load_state", return_value=state),
                patch("ucode.cli.managed_write_session"),
                patch("ucode.cli._setup_single_agent"),
            ):
                result = runner.invoke(app, argv)

        assert result.exit_code == 0, result.output
        assert signed_in.exists()
        assert f"auth login --host {workspace} --profile {CUSTOM_OAUTH_PROFILE} --no-browser" in (
            log.read_text().splitlines()
        )
        assert [authorization for _, authorization in requests] == ["Bearer reauthorized-token"]


# ---------------------------------------------------------------------------
# Launch gate: _reject_disabled_agent
# ---------------------------------------------------------------------------


class TestRejectDisabledAgentHint:
    """The error now tells the developer how to add the agent self-managed."""

    @staticmethod
    def _reject(managed, tool):
        cli_mod._reject_disabled_agent(managed, tool)

    def test_hint_in_error_message(self):
        managed = {"enabled_agents": {"claude": {}}}
        with pytest.raises(RuntimeError, match="ug agents add opencode"):
            self._reject(managed, "opencode")

    def test_admin_enabled_tool_not_blocked(self):
        self._reject({"enabled_agents": {"claude": {}}}, "claude")

    def test_no_managed_config_not_blocked(self):
        self._reject(None, "opencode")


# ---------------------------------------------------------------------------
# Launch gate: self-managed tools bypass the gate and run unmanaged
# ---------------------------------------------------------------------------


class TestSelfManagedLaunchGate:
    """A self-managed tool passes the gate and gets managed=None so no admin settings apply."""

    MANAGED_WITH_CLAUDE = {"enabled_agents": {"claude": {}}}

    @staticmethod
    def _run_launch(tool, *, state, managed_return):
        with (
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.apply_pat_environment"),
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli._migrate_legacy_smart_routing", return_value=state),
            patch("ucode.cli._fetch_managed_config", return_value=(managed_return, False)),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch("ucode.cli.configure_tool", return_value=state),
            patch("ucode.cli.launch_agent"),
            patch("ucode.cli._fetch_budget_recommendation", return_value=None),
            patch("ucode.cli.resolve_state", return_value=state) as resolve_state_spy,
            patch("ucode.cli.resolve_launch_model", return_value=(state, None)),
        ):
            result = runner.invoke(app, [tool])
        return result, resolve_state_spy

    def test_self_managed_tool_is_allowed(self):
        state = {
            "workspace": WORKSPACE,
            "base_urls": {"opencode": f"{WORKSPACE}/ai-gateway/opencode"},
            "managed_configs": {},
            "available_tools": ["opencode"],
            SELF_MANAGED_AGENTS_KEY: ["opencode"],
        }
        result, resolve_spy = self._run_launch(
            "opencode", state=state, managed_return=self.MANAGED_WITH_CLAUDE
        )
        assert result.exit_code == 0, result.output
        assert "doesn't enable" not in result.output
        # Self-managed: managed config nulled, so resolve_state never called.
        resolve_spy.assert_not_called()

    def test_self_managed_launch_prints_self_managed_note(self):
        state = {
            "workspace": WORKSPACE,
            "base_urls": {"opencode": f"{WORKSPACE}/ai-gateway/opencode"},
            "managed_configs": {},
            "available_tools": ["opencode"],
            SELF_MANAGED_AGENTS_KEY: ["opencode"],
        }
        result, _ = self._run_launch(
            "opencode", state=state, managed_return=self.MANAGED_WITH_CLAUDE
        )
        assert result.exit_code == 0, result.output
        assert "self-managed" in result.output
        assert "No managed coding agent config found" not in result.output

    def test_non_self_managed_still_blocked(self):
        state = {
            "workspace": WORKSPACE,
            "base_urls": {},
            "managed_configs": {},
            "available_tools": ["opencode"],
        }
        result, _ = self._run_launch(
            "opencode", state=state, managed_return=self.MANAGED_WITH_CLAUDE
        )
        assert result.exit_code == 1
        assert "doesn't enable" in result.output

    def test_admin_enabled_agent_applies_managed_config(self):
        """Admin-enabled tool: managed config is applied even if the developer also added it."""
        state = {
            "workspace": WORKSPACE,
            "base_urls": {"claude": f"{WORKSPACE}/ai-gateway/anthropic"},
            "managed_configs": {},
            "available_tools": ["claude"],
            "claude_models": {"sonnet": "databricks-claude-sonnet-4"},
            SELF_MANAGED_AGENTS_KEY: ["claude"],
        }
        managed_with_claude = {"enabled_agents": {"claude": {}}}
        result, resolve_spy = self._run_launch(
            "claude", state=state, managed_return=managed_with_claude
        )
        assert result.exit_code == 0, result.output
        # resolve_state called proves managed config was applied.
        resolve_spy.assert_called_once()


class TestConfigureSharedStateWorkspaceIsolation:
    """The self-managed opt-in stays scoped to its own workspace across configures."""

    @staticmethod
    def _configure(monkeypatch, *, source_list, dest_list):
        source = "https://a.databricks.com"
        dest = "https://b.databricks.com"
        monkeypatch.setattr(
            "ucode.cli.load_state",
            lambda: {"workspace": source, SELF_MANAGED_AGENTS_KEY: list(source_list)},
        )
        # workspace_self_managed_agents reads the destination workspace's own persisted list.
        monkeypatch.setattr("ucode.cli.workspace_self_managed_agents", lambda ws: list(dest_list))
        monkeypatch.setattr("ucode.cli.normalize_workspace_url", lambda ws: ws)
        monkeypatch.setattr("ucode.cli.build_shared_base_urls", lambda ws: {})
        monkeypatch.setattr("ucode.cli.find_profile_name_for_host", lambda ws: None)
        monkeypatch.setattr("ucode.cli.purge_cross_workspace_mcp_residue", lambda *a, **kw: None)
        monkeypatch.setattr("ucode.cli.save_state", lambda s: None)
        # skip_preflight returns right after the base state is assembled — no login/discovery.
        return cli_mod.configure_shared_state(dest, skip_preflight=True)

    def test_destination_does_not_inherit_source_list(self, monkeypatch):
        state = self._configure(monkeypatch, source_list=["opencode"], dest_list=[])
        assert self_managed_agents(state) == []

    def test_destination_keeps_its_own_list(self, monkeypatch):
        state = self._configure(monkeypatch, source_list=["opencode"], dest_list=["copilot"])
        assert self_managed_agents(state) == ["copilot"]


class TestUnmanagedConfigureRecordsSelfManaged:
    """With no managed agent list, agents set up by `ug configure` are recorded as self-managed."""

    @staticmethod
    def _patch_common(monkeypatch, state, managed):
        monkeypatch.setattr(cli_mod, "_configure_shared_workspace_states", lambda *a, **k: [state])
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda s, **k: (managed, False))
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda s, t: True)
        monkeypatch.setattr(cli_mod, "_configure_managed_mcp_servers", lambda m: [])
        monkeypatch.setattr(cli_mod, "_configure_managed_skills", lambda m: None)
        monkeypatch.setattr(cli_mod, "install_databricks_ai_tools_for_agents", lambda *a, **k: None)

    def test_agents_flag_records_configured_agents(self, monkeypatch):
        state = dict(BASE_STATE)
        self._patch_common(monkeypatch, state, None)
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda s, tools, **k: {**s, "last_configured_tools": list(tools)},
        )
        with patch("ucode.cli.managed_write_session"):
            cli_mod.configure_workspace_command(
                selected_tools=["codex", "opencode"], workspaces=[(WORKSPACE, None)]
            )
        saved = cli_mod.save_state.call_args.args[0]
        assert self_managed_agents(saved) == ["codex", "opencode"]

    def test_failed_agent_not_recorded(self, monkeypatch):
        state = dict(BASE_STATE)
        self._patch_common(monkeypatch, state, None)
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda s, tools, **k: {**s, "last_configured_tools": ["codex"]},
        )
        with patch("ucode.cli.managed_write_session"):
            cli_mod.configure_workspace_command(
                selected_tools=["codex", "opencode"], workspaces=[(WORKSPACE, None)]
            )
        saved = cli_mod.save_state.call_args.args[0]
        assert self_managed_agents(saved) == ["codex"]

    def test_single_agent_recorded_without_managed_config(self, monkeypatch):
        state = dict(BASE_STATE)
        self._patch_common(monkeypatch, state, None)
        monkeypatch.setattr(cli_mod, "configure_single_tool", lambda t, s, **k: s)
        with patch("ucode.cli.managed_write_session"):
            cli_mod.configure_workspace_command(tool="opencode", workspaces=[(WORKSPACE, None)])
        assert is_self_managed(state, "opencode")

    def test_single_agent_not_recorded_with_managed_config(self, monkeypatch):
        state = dict(BASE_STATE)
        self._patch_common(monkeypatch, state, {"enabled_agents": {"claude": {}}})
        monkeypatch.setattr(cli_mod, "configure_single_tool", lambda t, s, **k: s)
        with patch("ucode.cli.managed_write_session"):
            cli_mod.configure_workspace_command(tool="opencode", workspaces=[(WORKSPACE, None)])
        assert not is_self_managed(state, "opencode")

    def test_managed_configure_records_nothing(self, monkeypatch):
        state = dict(BASE_STATE)
        self._patch_common(monkeypatch, state, {"enabled_agents": {"claude": {}}})
        monkeypatch.setattr(cli_mod, "resolve_state", lambda m, s, t: s)
        monkeypatch.setattr(cli_mod, "managed_provider_service", lambda m, t: None)
        monkeypatch.setattr(cli_mod, "managed_unity_catalog_location", lambda m, t: None)
        monkeypatch.setattr(cli_mod, "_summarize_managed_config", lambda *a: None)
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda s, tools, **k: {**s, "last_configured_tools": list(tools)},
        )
        with patch("ucode.cli.managed_write_session"):
            cli_mod.configure_workspace_command(workspaces=[(WORKSPACE, None)])
        assert not self_managed_agents(state)


class TestBlockedLaunchSkipsInstall:
    """A launch the managed config blocks is refused before the agent is installed or configured."""

    @staticmethod
    def _run(state, managed, *, cli_installed=True):
        with (
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.apply_pat_environment"),
            patch("ucode.cli.databricks_cli_installed", return_value=cli_installed),
            patch("ucode.cli.external_bearer_configured", return_value=False),
            patch("ucode.cli._fetch_managed_config", return_value=(managed, False)) as fetch,
            patch("ucode.cli.ensure_bootstrap_dependencies") as bootstrap,
            patch("ucode.cli._auto_configure_tool") as auto_configure,
        ):
            result = runner.invoke(app, ["pi"])
        return result, fetch, bootstrap, auto_configure

    def test_blocked_agent_rejected_before_install(self):
        state = {**BASE_STATE, "available_tools": ["claude"]}
        result, _, bootstrap, auto_configure = self._run(state, {"enabled_agents": {"claude": {}}})
        assert result.exit_code == 1, result.output
        assert "ug agents add pi" in result.output
        bootstrap.assert_not_called()  # pi is never downloaded
        auto_configure.assert_not_called()

    def test_self_managed_agent_still_installs(self):
        state = {**BASE_STATE, "available_tools": ["claude"], SELF_MANAGED_AGENTS_KEY: ["pi"]}
        _, _, bootstrap, _ = self._run(state, {"enabled_agents": {"claude": {}}})
        bootstrap.assert_called_once()

    def test_no_early_read_without_cli_or_bearer(self):
        # Credentials can't be read yet, so the early check is skipped and setup proceeds.
        state = {**BASE_STATE, "available_tools": ["claude"]}
        _, _, bootstrap, _ = self._run(
            state, {"enabled_agents": {"claude": {}}}, cli_installed=False
        )
        bootstrap.assert_called_once()
