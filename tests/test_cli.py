"""Tests for CLI subcommand routing and passthrough args."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import tomllib
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import metadata
from pathlib import Path
from unittest.mock import ANY, MagicMock, call, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from typer import Exit as TyperExit
from typer.testing import CliRunner

import ucode.cli as cli_mod
import ucode.databricks as db_mod
import ucode.managed_config as managed_config_mod
import ucode.managed_files as managed_files
import ucode.metrics as metrics_mod
import ucode.state as state_mod
from tests.conftest import (
    CLAUDE_ONLY_CODING_AGENT_CONFIG,
    CUSTOM_OAUTH_PROFILE,
    custom_oauth_launch_state,
    install_profile_token_cli,
    install_reauth_recovery_cli,
    loopback_json_server,
    metric_observations,
)
from ucode import agents, tls, ui
from ucode.agents import copilot as copilot_agent
from ucode.cli import app
from ucode.codex_config import CODEX_CALLER_OWNS_APP_SERVER_ENV_VAR
from ucode.databricks import GatewayProbe
from ucode.managed_config import ManagedConfigResult, normalize_managed_config, policy_receipt
from ucode.mcp import McpRevertResult
from ucode.smart_routing import config as smart_routing_config
from ucode.smart_routing import orchestrator, session_log
from ucode.smart_routing.claude_hooks import ROUTE_VALIDATION_MOD_EVENT
from ucode.state import save_state as real_save_state

# Captured before the autouse conftest stub replaces it; the installation-location tests restore it.
_REAL_REQUIRE_SHARED = cli_mod._require_shared_installation

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(text: str) -> str:
    """Drop SGR escape sequences so substring assertions match regardless of
    whether the runner forces color rendering (e.g. CI sets FORCE_COLOR=1,
    which makes rich split styled tokens like ``--agents`` with ANSI codes)."""
    return _ANSI_RE.sub("", text)


runner = CliRunner()

TOOLS = ["codex", "claude", "gemini", "opencode"]

MODEL_SERVICE_PROBE = GatewayProbe(True, "reachable, accessible model service returned", True)


def _jwt(expires_at: float) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": expires_at}).encode()).decode()
    return f"header.{payload.rstrip('=')}.signature"


@pytest.fixture(autouse=True)
def no_state_writes(monkeypatch):
    """Prevent any test from writing to the real state file on disk."""
    for target in (
        "ucode.state.save_state",
        "ucode.cli.save_state",
        "ucode.agents.save_state",
        "ucode.agents.codex.save_state",
        "ucode.agents.claude.save_state",
        "ucode.agents.gemini.save_state",
        "ucode.agents.opencode.save_state",
    ):
        monkeypatch.setattr(target, MagicMock())
    monkeypatch.setattr("ucode.agents.claude._managed_settings_path", MagicMock(return_value=None))


def test_state_write_mock_does_not_leak_to_cowork_controls():
    env = dict(os.environ)
    for name in ("UG_TEST_SHARD", "UG_TEST_SHARD_REPORT", "PYTEST_ADDOPTS"):
        env.pop(name, None)
    tests_dir = Path(__file__).resolve().parent
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-n",
            "0",
            "-q",
            f"{__file__}::TestAntigravityAllowAllProviderModel::"
            "test_asks_for_a_start_model_when_the_service_declares_none",
            f"{tests_dir / 'test_cowork_routing.py'}::"
            "test_cli_controls_without_workspace_skills_or_connectors[single-model]",
        ],
        cwd=tests_dir.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture(autouse=True)
def no_gateway_catalog_fetch(monkeypatch):
    """Keep plain Claude launches off real auth and the network; an empty catalog falls back."""
    monkeypatch.setattr(cli_mod, "get_databricks_token", lambda *_args, **_kwargs: "token")
    monkeypatch.setattr(
        agents.claude,
        "fetch_anthropic_gateway_models",
        lambda *_args, **_kwargs: ([{"id": "test-model"}], None),
    )
    # The launch's speculation fetches on a background thread; stub it too so no test
    # shells out to a real `databricks auth token` from there.
    monkeypatch.setattr(
        cli_mod, "fetch_databricks_token_untimed", lambda *_args, **_kwargs: "token"
    )
    monkeypatch.setattr(
        cli_mod,
        "list_anthropic_model_catalog",
        lambda *_args, **_kwargs: db_mod.AnthropicModelCatalog(
            model_ids=[], model_id_to_display_name={}
        ),
    )


MINIMAL_STATE = {
    "workspace": "https://example.databricks.com",
    "base_urls": {
        "codex": "https://example.databricks.com/ai-gateway/codex",
        "claude": "https://example.databricks.com/ai-gateway/anthropic",
        "gemini": "https://example.databricks.com/ai-gateway/gemini",
        "opencode": "https://example.databricks.com/ai-gateway/opencode",
    },
    "claude_models": {"sonnet": "databricks-claude-sonnet-4"},
    "gemini_models": ["gemini-2.0-flash"],
    "codex_models": ["codex-mini"],
    "opencode_models": {"anthropic": ["databricks-claude-sonnet-4"]},
    "managed_configs": {},
    "available_tools": TOOLS,
}


class TestHelp:
    def test_no_args_shows_help(self):
        result = runner.invoke(app, [])
        # no_args_is_help=True exits with code 0 or 2 depending on typer version
        assert result.exit_code in (0, 2)
        assert "Usage:" in result.output

    def test_help_lists_all_agent_subcommands(self):
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        for tool in TOOLS:
            assert tool in result.output

    def test_help_groups_commands_by_workflow(self):
        result = runner.invoke(app, ["--help"])
        # Rich substitutes rounded box corners for square ones on legacy Windows
        # consoles; normalize so the panel lookups below are platform-agnostic.
        output = _strip_ansi(result.output).replace("┌", "╭")

        assert result.exit_code == 0
        panels = {
            name: output.index(f"╭─ {name} ")
            for name in ("Launch", "Setup", "Tools and Skills", "Manage", "Usage")
        }
        assert list(panels.values()) == sorted(panels.values())
        global_options = output.index("╭─ Global Options ")
        assert panels["Usage"] < global_options
        global_options_section = output[global_options:]
        assert "--version, -V" in global_options_section
        assert re.search(r"--workspace (?:TEXT|<str>)\s", global_options_section)

        sections = {
            "Launch": output[panels["Launch"] : panels["Setup"]],
            "Setup": output[panels["Setup"] : panels["Tools and Skills"]],
            "Tools and Skills": output[panels["Tools and Skills"] : panels["Manage"]],
            "Manage": output[panels["Manage"] : panels["Usage"]],
            "Usage": output[panels["Usage"] : global_options],
        }
        for command in ("claude", "codex", "copilot", "cursor", "gemini", "opencode", "kilo", "pi"):
            assert command in sections["Launch"]
        assert "configure" in sections["Setup"]
        for command in ("mcp", "skills"):
            assert command in sections["Tools and Skills"]
        for command in ("export", "revert", "status", "upgrade", "doctor"):
            assert command in sections["Manage"]
        assert "usage" in sections["Usage"]
        for command in (
            "mcp-proxy",
            "auth-token",
            "otel-headers",
            "codex-router-hook",
            "claude-router-hook",
            "smart-router-describe",
            "smart-router-first-prompt-route",
        ):
            assert command not in output

    def test_managed_authoring_commands_are_removed(self):
        # Authoring moved to the Unity Gateway API/UI, so `ug setup` and `ug publish` no longer exist.
        assert runner.invoke(app, ["setup"]).exit_code != 0
        assert runner.invoke(app, ["setup", "mcps"]).exit_code != 0
        assert runner.invoke(app, ["publish"]).exit_code != 0
        # `ug export` (read-only) stays.
        assert runner.invoke(app, ["export", "--help"]).exit_code == 0

    @pytest.mark.parametrize("prog_name", ["ug", "ucode"])
    def test_help_uses_invoked_name_for_alias(self, prog_name):
        result = runner.invoke(app, ["--help"], prog_name=prog_name)
        output = _strip_ansi(result.output)

        assert result.exit_code == 0
        assert f"Usage: {prog_name}" in output
        assert "primary command is `ug`" not in output
        assert "`ucode` remains supported as an alias" not in output
        assert "With no subcommand" not in output

    @pytest.mark.parametrize("tool", TOOLS)
    def test_subcommand_help(self, tool):
        result = runner.invoke(app, [tool, "--help"])
        assert result.exit_code == 0
        assert "Usage:" in result.output
        if tool in {"claude", "codex"}:
            output = _strip_ansi(result.output)
            assert "--model-location" in output
            assert "--parent" not in output

    def test_codex_help_shows_smart_routing_flags(self):
        result = runner.invoke(app, ["codex", "--help"])
        assert result.exit_code == 0, result.output
        flat = re.sub(r"[│╭╮╯╰─\s]+", " ", _strip_ansi(result.output))
        assert "--enable-smart-routing" in flat
        assert "--disable-smart-routing" in flat

    def test_codex_command_list_entry_keeps_short_help(self):
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0, result.output
        output = _strip_ansi(result.output)
        assert "Launch Codex via Databricks." in output
        assert "Claude Code harness" not in output

    @pytest.mark.parametrize(
        ("launch_args", "expected"),
        [
            (["--enable-smart-routing"], True),
            (["--disable-smart-routing"], False),
            ([], None),
            (["--enable-smart-routing", "--disable-smart-routing"], None),
        ],
        ids=["enable", "disable", "neither", "both"],
    )
    def test_codex_smart_routing_flags_combine_into_one_choice(self, launch_args, expected):
        with (
            patch("ucode.cli._toggle_current_smart_routing_session", return_value=False) as toggle,
            patch("ucode.cli._smart_routing_v2_flag", wraps=cli_mod._smart_routing_v2_flag) as flag,
            patch("ucode.cli._launch_tool") as launch,
        ):
            result = runner.invoke(app, ["codex", *launch_args])

        assert result.exit_code == 0, result.output
        assert toggle.call_args.args == (expected, None)
        assert flag.call_args.args == (expected,)
        assert launch.call_args.kwargs["routing_already_chosen"] is (
            expected is not None or smart_routing_config.known_version()
        )

    def test_codex_enable_smart_routing_still_toggles_the_session(self):
        with (
            patch("ucode.cli._toggle_current_smart_routing_session", return_value=True) as toggle,
            patch("ucode.cli._launch_tool") as launch,
        ):
            result = runner.invoke(app, ["codex", "--enable-smart-routing"])

        assert result.exit_code == 0, result.output
        toggle.assert_called_once_with(True, None, agent="codex", feedback_collected=False)
        launch.assert_not_called()

    @pytest.mark.parametrize(("args", "expected"), [([], False), (["--mdm"], True)])
    def test_configure_forwards_mdm_flag(self, monkeypatch, args, expected):
        requests = []
        monkeypatch.setattr(cli_mod, "request_mdm_os", requests.append)

        def stop():
            raise RuntimeError("stop")

        monkeypatch.setattr(cli_mod, "install_databricks_cli", stop)
        runner.invoke(app, ["configure", *args])
        assert requests == [expected, None]

    def test_configure_restores_an_inherited_mdm_os(self, monkeypatch):
        monkeypatch.setenv("MDM_OS", "Mac")
        monkeypatch.setattr(
            cli_mod, "install_databricks_cli", lambda: (_ for _ in ()).throw(RuntimeError("stop"))
        )
        runner.invoke(app, ["configure", "--mdm"])
        assert os.environ["MDM_OS"] == "Mac"

    def test_configure_help_lists_agents_flag(self):
        result = runner.invoke(app, ["configure", "--help"])
        assert result.exit_code == 0
        output = _strip_ansi(result.output)
        # Typer wraps long help text across lines and pads with box-drawing
        # characters; collapse whitespace + box chars before substring-matching.
        flat = re.sub(r"[│╭╮╯╰─\s]+", " ", output)
        assert "--agents" in output
        assert "comma-separated list of agents" in flat
        assert "--workspace" in output
        assert "--skip-installs" in output
        # The deprecated plural aliases are hidden from help.
        assert "--workspaces" not in output
        assert "--profiles" not in output

    def test_usage_help_is_budget_only(self):
        result = runner.invoke(app, ["usage", "--help"])
        output = _strip_ansi(result.output)

        assert result.exit_code == 0
        assert "dollars spent and total budget" in output
        assert "Unity Gateway" in output
        assert "--all" in output
        assert "Show all applicable budget limits." in output
        assert "--warehouse-id" not in output


class TestUsage:
    @pytest.mark.parametrize(
        ("arguments", "show_all"),
        [([], False), (["--all"], True)],
    )
    def test_forwards_all_option(self, monkeypatch, arguments, show_all):
        report = MagicMock(return_value=0)
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(cli_mod, "usage_report", report)

        result = runner.invoke(app, ["usage", *arguments])

        assert result.exit_code == 0, result.output
        report.assert_called_once_with(show_all=show_all)


class TestWeb:
    def test_opens_gateway_page_for_configured_workspace(self, monkeypatch):
        opened = MagicMock(return_value=True)
        monkeypatch.setattr(
            cli_mod, "load_state", lambda: {"workspace": "example.cloud.databricks.com/"}
        )
        monkeypatch.setattr(cli_mod, "open_in_browser", opened)

        result = runner.invoke(app, ["web"])

        assert result.exit_code == 0, result.output
        opened.assert_called_once_with("https://example.cloud.databricks.com/ml/ai-gateway")
        assert "https://example.cloud.databricks.com/ml/ai-gateway" in _strip_ansi(result.output)

    def test_prints_url_when_no_browser_opens(self, monkeypatch):
        monkeypatch.setattr(
            cli_mod, "load_state", lambda: {"workspace": "https://example.cloud.databricks.com"}
        )
        monkeypatch.setattr(cli_mod, "open_in_browser", lambda url: False)

        result = runner.invoke(app, ["web"])

        assert result.exit_code == 0, result.output
        assert "Open the URL above manually" in _strip_ansi(result.output)

    def test_requires_configured_workspace(self, monkeypatch):
        opened = MagicMock()
        monkeypatch.setattr(cli_mod, "load_state", lambda: {})
        monkeypatch.setattr(cli_mod, "open_in_browser", opened)

        result = runner.invoke(app, ["web"])

        assert result.exit_code == 1
        assert "Run `ug configure` first" in _strip_ansi(result.output)
        opened.assert_not_called()


class TestProjectScripts:
    def test_ug_and_ucode_are_equivalent_entry_points(self):
        scripts = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())[
            "project"
        ]["scripts"]

        assert scripts["ug"] == "ucode.entrypoint:main"
        assert scripts["ucode"] == "ucode.entrypoint:main"


class TestUpgrade:
    # What `tls.uv_environment()` hands uv; its contents are covered in test_tls.py.
    _UV_ENV = {"UV_SYSTEM_CERTS": "1"}

    git_url = "git+https://github.com/databricks/unity-gateway"

    @pytest.fixture(autouse=True)
    def _uv_environment(self, monkeypatch):
        monkeypatch.setattr(tls, "uv_environment", lambda: self._UV_ENV)

    @staticmethod
    def _ok() -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, stdout="", stderr="")

    @staticmethod
    def _which(command: str) -> str:
        return f"/tools/{command}"

    @staticmethod
    def _fake_uv():
        """Model uv's shim semantics: installing `unity-gateway` without --force while
        a legacy `ucode` tool still owns the `ug` shim fails with uv's real error."""

        class FakeUv:
            def __init__(self):
                self.calls = []
                self.legacy_present = True

            def __call__(self, command, **kwargs):
                self.calls.append(command)
                if command[:3] == ["uv", "tool", "uninstall"] and command[3] == "ucode":
                    self.legacy_present = False
                    return subprocess.CompletedProcess([], 0, stdout="", stderr="")
                if command[:3] == ["uv", "tool", "run"]:
                    return subprocess.CompletedProcess([], 0, stdout="0.2.3", stderr="")
                if command[:3] == ["uv", "tool", "install"]:
                    if self.legacy_present and "--force" not in command:
                        return subprocess.CompletedProcess(
                            [],
                            2,
                            stdout="",
                            stderr="Install error: executable `ug` already exists",
                        )
                    return subprocess.CompletedProcess([], 0, stdout="", stderr="")
                return subprocess.CompletedProcess([], 0, stdout="", stderr="")

        return FakeUv()

    def test_pypi_upgrade_installs_the_latest_release(self):
        with (
            patch("ucode.cli._installed_cli_distribution", return_value="unity-gateway"),
            patch("ucode.cli.subprocess_cross_os.run", return_value=self._ok()) as run,
        ):
            result = runner.invoke(app, ["upgrade"], prog_name="ug")

        assert result.exit_code == 0, result.output
        run.assert_called_once_with(
            ["uv", "tool", "install", "--reinstall", "unity-gateway"],
            env=self._UV_ENV,
            check=False,
            capture_output=True,
            text=True,
        )
        assert "PyPI (latest release)" in result.output
        assert "unity-gateway upgraded" in result.output

    def test_prefetch_failure_leaves_the_legacy_install_unchanged(self):
        # The requirement is fetched before the legacy tool is touched, so a network,
        # proxy, TLS or missing-release failure can never leave a legacy user without ug.
        failed = subprocess.CompletedProcess([], 7, stdout="", stderr="no route to pypi.org")
        with (
            patch("ucode.cli._installed_cli_distribution", return_value="ucode"),
            patch("ucode.cli.subprocess_cross_os.run", return_value=failed) as run,
        ):
            result = runner.invoke(app, ["upgrade"], prog_name="ug")

        assert result.exit_code == 1
        assert "could not fetch unity-gateway" in result.output
        assert "The existing installation was left unchanged." in result.output
        assert "legacy" not in result.output.split("could not fetch")[0]
        assert run.call_args_list == [
            call(
                ["uv", "tool", "run", "--from", "unity-gateway", "ug", "--version"],
                env=self._UV_ENV,
                check=False,
                capture_output=True,
                text=True,
            )
        ]

    def test_pypi_upgrade_migrates_a_legacy_git_install_in_place(self):
        # The legacy tool owns the ug/ucode shims, so it is uninstalled before the
        # --force --reinstall install takes them over.
        with (
            patch("ucode.cli._installed_cli_distribution", return_value="ucode"),
            patch("ucode.cli.shutil.which", side_effect=self._which),
            patch(
                "ucode.cli.subprocess_cross_os.run",
                side_effect=[self._ok(), self._ok(), self._ok(), self._ok(), self._ok()],
            ) as run,
        ):
            result = runner.invoke(app, ["upgrade"], prog_name="ug")

        assert result.exit_code == 0, result.output
        assert run.call_args_list == [
            call(
                ["uv", "tool", "run", "--from", "unity-gateway", "ug", "--version"],
                env=self._UV_ENV,
                check=False,
                capture_output=True,
                text=True,
            ),
            call(["uv", "tool", "uninstall", "ucode"], check=False, capture_output=True, text=True),
            call(
                ["uv", "tool", "install", "--force", "--reinstall", "unity-gateway"],
                env=self._UV_ENV,
                check=False,
                capture_output=True,
                text=True,
            ),
            call(
                ["/tools/ug", "--help"],
                check=False,
                capture_output=True,
                text=True,
            ),
            call(
                ["/tools/ucode", "--help"],
                check=False,
                capture_output=True,
                text=True,
            ),
        ]
        assert "Migrated to `unity-gateway`" in result.output

    def test_upgrade_over_legacy_install_never_conflicts_on_shims(self):
        # With uv's real semantics modeled, the migration flow uninstalls the legacy
        # tool before installing, so no install without --force ever runs against a
        # legacy-owned shim.
        fake = self._fake_uv()
        with (
            patch("ucode.cli._installed_cli_distribution", return_value="ucode"),
            patch("ucode.cli.shutil.which", side_effect=self._which),
            patch("ucode.cli.subprocess_cross_os.run", side_effect=fake),
        ):
            result = runner.invoke(app, ["upgrade"], prog_name="ug")

        assert result.exit_code == 0, result.output
        assert "already exists" not in result.output
        assert not fake.legacy_present
        assert [
            "uv",
            "tool",
            "install",
            "--force",
            "--reinstall",
            "unity-gateway",
        ] in fake.calls

    def test_pypi_legacy_uninstall_failure_warns_and_still_verifies(self):
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="tool is busy")
        with (
            patch("ucode.cli._installed_cli_distribution", return_value="ucode"),
            patch("ucode.cli.shutil.which", side_effect=self._which),
            patch(
                "ucode.cli.subprocess_cross_os.run",
                side_effect=[self._ok(), failed, self._ok(), self._ok(), self._ok()],
            ) as run,
        ):
            result = runner.invoke(app, ["upgrade"], prog_name="ug")

        assert result.exit_code == 0, result.output
        assert "Removing the legacy `ucode` tool failed" in result.output
        assert "tool is busy" in result.output
        # The stale record must NOT be cleaned with `uv tool uninstall ucode`: that
        # would remove the shims the new install owns.
        assert "Do not run `uv tool uninstall ucode`" in result.output
        assert "Migrated to `unity-gateway`" not in result.output
        assert "unity-gateway upgraded" in result.output
        assert run.call_args_list == [
            call(
                ["uv", "tool", "run", "--from", "unity-gateway", "ug", "--version"],
                env=self._UV_ENV,
                check=False,
                capture_output=True,
                text=True,
            ),
            call(["uv", "tool", "uninstall", "ucode"], check=False, capture_output=True, text=True),
            call(
                ["uv", "tool", "install", "--force", "--reinstall", "unity-gateway"],
                env=self._UV_ENV,
                check=False,
                capture_output=True,
                text=True,
            ),
            call(
                ["/tools/ug", "--help"],
                check=False,
                capture_output=True,
                text=True,
            ),
            call(
                ["/tools/ucode", "--help"],
                check=False,
                capture_output=True,
                text=True,
            ),
        ]

    def test_legacy_install_failure_after_uninstall_has_recovery_note(self):
        failure = subprocess.CompletedProcess([], 7, stdout="", stderr="no route to pypi.org")
        with (
            patch("ucode.cli._installed_cli_distribution", return_value="ucode"),
            patch(
                "ucode.cli.subprocess_cross_os.run",
                side_effect=[self._ok(), self._ok(), failure],
            ),
        ):
            result = runner.invoke(app, ["upgrade"], prog_name="ug")

        assert result.exit_code == 1
        assert "The legacy `ucode` tool was removed." in result.output
        assert "uv tool install --force --reinstall unity-gateway" in re.sub(
            r"\s+", " ", result.output
        )
        assert "left unchanged" not in result.output

    def test_verify_failure_after_migration_is_actionable(self):
        with (
            patch("ucode.cli._installed_cli_distribution", return_value="ucode"),
            patch("ucode.cli.shutil.which", return_value=None),
            patch(
                "ucode.cli.subprocess_cross_os.run",
                side_effect=[self._ok(), self._ok(), self._ok()],
            ),
        ):
            result = runner.invoke(app, ["upgrade"], prog_name="ug")

        assert result.exit_code == 1
        assert "`ug` is not available on PATH" in result.output

    def test_pypi_upgrade_failure_leaves_the_install_unchanged(self):
        failure = subprocess.CompletedProcess([], 7, stdout="", stderr="no route to pypi.org")
        with (
            patch("ucode.cli._installed_cli_distribution", return_value="unity-gateway"),
            patch("ucode.cli.subprocess_cross_os.run", return_value=failure) as run,
        ):
            result = runner.invoke(app, ["upgrade"])

        assert result.exit_code == 1
        run.assert_called_once_with(
            ["uv", "tool", "install", "--reinstall", "unity-gateway"],
            env=self._UV_ENV,
            check=False,
            capture_output=True,
            text=True,
        )
        assert "left unchanged" in result.output
        assert "ERROR 1" not in result.output

    def test_from_git_upgrades_the_installed_distribution_from_git(self):
        with (
            patch("ucode.cli._installed_cli_distribution", return_value="unity-gateway"),
            patch("ucode.cli.subprocess_cross_os.run", return_value=self._ok()) as run,
        ):
            result = runner.invoke(app, ["upgrade", "--from-git"], prog_name="ug")

        assert result.exit_code == 0, result.output
        run.assert_called_once_with(
            ["uv", "tool", "install", "--reinstall", f"unity-gateway @ {self.git_url}"],
            env=self._UV_ENV,
            check=False,
            capture_output=True,
            text=True,
        )
        assert "unity-gateway upgraded" in result.output

    def test_from_git_migrates_a_legacy_install_through_the_shared_flow(self):
        with (
            patch("ucode.cli._installed_cli_distribution", return_value="ucode"),
            patch("ucode.cli.shutil.which", side_effect=self._which),
            patch(
                "ucode.cli.subprocess_cross_os.run",
                side_effect=[self._ok(), self._ok(), self._ok(), self._ok(), self._ok()],
            ) as run,
        ):
            result = runner.invoke(app, ["upgrade", "--from-git"], prog_name="ug")

        assert result.exit_code == 0, result.output
        assert run.call_args_list == [
            call(
                [
                    "uv",
                    "tool",
                    "run",
                    "--from",
                    f"unity-gateway @ {self.git_url}",
                    "ug",
                    "--version",
                ],
                env=self._UV_ENV,
                check=False,
                capture_output=True,
                text=True,
            ),
            call(["uv", "tool", "uninstall", "ucode"], check=False, capture_output=True, text=True),
            call(
                [
                    "uv",
                    "tool",
                    "install",
                    "--force",
                    "--reinstall",
                    f"unity-gateway @ {self.git_url}",
                ],
                env=self._UV_ENV,
                check=False,
                capture_output=True,
                text=True,
            ),
            call(
                ["/tools/ug", "--help"],
                check=False,
                capture_output=True,
                text=True,
            ),
            call(
                ["/tools/ucode", "--help"],
                check=False,
                capture_output=True,
                text=True,
            ),
        ]
        assert "Migrated to `unity-gateway`" in result.output

    def test_from_git_install_failure_leaves_the_install_unchanged(self):
        failure = subprocess.CompletedProcess(
            [], 7, stdout="", stderr="Could not resolve host: github.com"
        )
        with (
            patch("ucode.cli._installed_cli_distribution", return_value="unity-gateway"),
            patch("ucode.cli.subprocess_cross_os.run", return_value=failure) as run,
        ):
            result = runner.invoke(app, ["upgrade", "--from-git"])

        assert result.exit_code == 1
        run.assert_called_once_with(
            ["uv", "tool", "install", "--reinstall", f"unity-gateway @ {self.git_url}"],
            env=self._UV_ENV,
            check=False,
            capture_output=True,
            text=True,
        )
        assert "left unchanged" in result.output

    def test_missing_uv_is_actionable(self):
        with (
            patch("ucode.cli._installed_cli_distribution", return_value="unity-gateway"),
            patch("ucode.cli.subprocess_cross_os.run", side_effect=FileNotFoundError),
        ):
            result = runner.invoke(app, ["upgrade"])

        assert result.exit_code == 1
        assert "uv" in result.output.lower()

    def test_installed_distribution_prefers_unity_gateway(self):
        with patch("ucode.cli.metadata.version", return_value="1.0.0") as package_version:
            from ucode.cli import _installed_cli_distribution

            assert _installed_cli_distribution() == "unity-gateway"

        package_version.assert_called_once_with("unity-gateway")

    def test_installed_distribution_falls_back_to_ucode(self):
        def package_version(distribution_name: str) -> str:
            if distribution_name == "unity-gateway":
                raise metadata.PackageNotFoundError
            return "1.0.0"

        with patch("ucode.cli.metadata.version", side_effect=package_version):
            from ucode.cli import _installed_cli_distribution

            assert _installed_cli_distribution() == "ucode"

    def test_source_checkout_without_metadata_uses_current_distribution(self):
        with patch("ucode.cli.metadata.version", side_effect=metadata.PackageNotFoundError):
            assert cli_mod._installed_cli_distribution() == "unity-gateway"


class TestVersion:
    @pytest.mark.parametrize("flag", ["--version", "-V"])
    def test_prints_version_and_exits(self, flag):
        result = runner.invoke(app, [flag])
        assert result.exit_code == 0
        # Matches the derived version reported by importlib.metadata — either a
        # real string like "0.1.0" / "0.1.0+2.g93986a8" or the "unknown" fallback.
        assert _strip_ansi(result.output).strip() != ""

    def test_matches_telemetry_version(self):
        from ucode.telemetry import ug_version

        result = runner.invoke(app, ["--version"])
        assert result.exit_code == 0
        assert ug_version() in _strip_ansi(result.output)


def _patch_launch(tool: str):
    """Return a context-manager stack that makes _launch_tool a no-op.

    load_state returns MINIMAL_STATE (workspace + tool already configured) so
    the auto-configure path is skipped entirely. configure_shared_state is
    also stubbed to avoid the launch-time refetch hitting the network.
    """
    return [
        patch("ucode.cli.ensure_bootstrap_dependencies"),
        patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
        patch(
            "ucode.cli.ensure_provider_state",
            return_value=MINIMAL_STATE,
        ),
        patch(
            "ucode.cli.configure_shared_state",
            return_value=MINIMAL_STATE,
        ),
        patch(
            "ucode.cli.resolve_launch_model",
            return_value=(MINIMAL_STATE, "databricks-claude-sonnet-4"),
        ),
        patch(
            "ucode.cli.configure_tool",
            return_value=MINIMAL_STATE,
        ),
        patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
        patch("ucode.cli.launch_agent"),
    ]


@contextlib.contextmanager
def _launch_policy_patches(
    managed: dict | None,
    *,
    persisted_provider: str | None = None,
    picker_catalog: db_mod.AnthropicModelCatalog | None = None,
    recommendation: dict | None = None,
):
    launch_state = dict(MINIMAL_STATE)
    picker_catalog = picker_catalog or db_mod.AnthropicModelCatalog(
        model_ids=["main.default.claude-sonnet-5"],
        model_id_to_display_name={"main.default.claude-sonnet-5": "Claude Sonnet 5"},
    )
    with (
        patch("ucode.cli.ensure_bootstrap_dependencies"),
        patch("ucode.cli.load_state", return_value=launch_state),
        patch("ucode.cli.ensure_provider_state", return_value=launch_state),
        patch("ucode.cli._fetch_managed_config", return_value=(managed, False)),
        patch("ucode.cli._fetch_budget_recommendation", return_value=recommendation),
        patch("ucode.cli.get_databricks_token", return_value="token"),
        patch("ucode.cli.get_provider_service", return_value=persisted_provider) as get_provider,
        patch("ucode.cli.configure_shared_state", return_value=launch_state) as shared,
        patch(
            "ucode.cli.resolve_provider_models", return_value=(None, None, False)
        ) as resolve_provider,
        patch("ucode.cli.resolve_gemini_provider_model", return_value=("gemini-2.0-flash", None)),
        patch(
            "ucode.cli.resolve_launch_model",
            wraps=cli_mod.resolve_launch_model,
        ) as resolve_model,
        patch(
            "ucode.cli.list_anthropic_model_catalog", return_value=picker_catalog
        ) as list_catalog,
        patch("ucode.cli.configure_tool", return_value=launch_state) as configure,
        # The auto-configure path reconfigures through the agents' configure_single_tool,
        # which the launch patch above does not cover; without this, copilot launch tests
        # write the real ~/.copilot/ucode.env and race other xdist workers on it.
        patch("ucode.cli.configure_single_tool", return_value=launch_state),
        patch("ucode.cli.launch_agent") as launch,
    ):
        yield {
            "get_provider": get_provider,
            "shared": shared,
            "resolve_provider": resolve_provider,
            "resolve_model": resolve_model,
            "list_catalog": list_catalog,
            "configure": configure,
            "launch": launch,
            "state": launch_state,
        }


ROUTING_ENV_KEYS = (
    *smart_routing_config.SMART_ROUTING_ENV_KEYS,
    smart_routing_config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
)
ROUTING_OFF = {
    **dict.fromkeys(smart_routing_config.SMART_ROUTING_ENV_KEYS, "0"),
    "ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS": None,
}


def _routing_env() -> dict[str, str | None]:
    return {key: os.environ.get(key) for key in ROUTING_ENV_KEYS}


def _version_routing_env(version: str, agent: str) -> dict[str, str | None]:
    """The routing env vars a launch sees after ``version`` is expanded for ``agent``."""
    expanded = smart_routing_config.resolve_environment(
        {smart_routing_config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR: version}, agent=agent
    )
    expanded.pop("ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS", None)
    return {key: expanded.get(key) for key in ROUTING_ENV_KEYS}


def test_bare_launch_preserves_preset_until_agent_selection(monkeypatch):
    monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v0")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "0")

    def select_and_launch_agent(*args, **kwargs):
        assert os.environ["SMART_ROUTER_CONFIG_VERSION"] == "subagent_orch_v0"
        assert os.environ["ENABLE_SMART_ROUTING_SUBAGENT_ONLY"] == "0"

    with patch("ucode.cli._launch_managed_default", side_effect=select_and_launch_agent) as launch:
        result = runner.invoke(app, [])

    assert result.exit_code == 0, result.output
    launch.assert_called_once()


_NOTICE_VISIBILITY_CASES = [
    (smart_routing_config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL, False),
    (smart_routing_config.SUBAGENT_ORCH_V0, True),
]


class TestSubcommandRouting:
    @pytest.mark.parametrize("tool", TOOLS)
    def test_subcommand_calls_correct_tool(self, tool):
        patches = _patch_launch(tool)
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7] as mock_launch,
        ):
            result = runner.invoke(app, [tool])
        assert result.exit_code == 0, result.output
        mock_launch.assert_called_once()
        called_tool = mock_launch.call_args[0][0]
        assert called_tool == tool

    def test_no_agent_flag(self):
        """--agent flag must no longer exist."""
        result = runner.invoke(app, ["--agent", "claude"])
        assert result.exit_code != 0

    def test_workspace_flag_sets_current_workspace(self):
        """--workspace targets that workspace (normalized) before launch."""
        patches = _patch_launch("claude")
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7],
            patch("ucode.cli.set_current_workspace") as mock_set,
        ):
            result = runner.invoke(
                app,
                ["claude", "--workspace", "https://eng-ml-inference.staging.cloud.databricks.com/"],
            )
        assert result.exit_code == 0, result.output
        mock_set.assert_called_once_with("https://eng-ml-inference.staging.cloud.databricks.com")

    def test_no_workspace_flag_leaves_current_workspace(self):
        """Without --workspace, launch never reassigns the current workspace."""
        patches = _patch_launch("claude")
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7],
            patch("ucode.cli.set_current_workspace") as mock_set,
        ):
            result = runner.invoke(app, ["claude"])
        assert result.exit_code == 0, result.output
        mock_set.assert_not_called()

    @pytest.mark.parametrize("tool", ["claude", "codex"])
    @pytest.mark.parametrize(
        ("launch_env", "expected_version"),
        [
            ({}, smart_routing_config.DEFAULT_ENABLED_VERSION),
            (
                {"ENABLE_SMART_ROUTING_V2": "1"},
                smart_routing_config.DEFAULT_ENABLED_VERSION,
            ),
            (
                {"ENABLE_SMART_ROUTING_V2": "0"},
                smart_routing_config.DEFAULT_ENABLED_VERSION,
            ),
            (
                {"ENABLE_SMART_ROUTER_ORCHESTRATOR": "1"},
                smart_routing_config.DEFAULT_ENABLED_VERSION,
            ),
            (
                {"SMART_ROUTER_CONFIG_VERSION": "unknown_version"},
                smart_routing_config.DEFAULT_ENABLED_VERSION,
            ),
            *(
                ({"SMART_ROUTER_CONFIG_VERSION": version}, version)
                for version in (
                    smart_routing_config.FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0,
                    smart_routing_config.SUBAGENT_ONLY_V0,
                    smart_routing_config.SUBAGENT_ORCH_V0,
                    smart_routing_config.SUBAGENT_ORCH_V0_CLAUDE_ONLY,
                    smart_routing_config.SUBAGENT_ORCH_V0,
                )
            ),
        ],
        ids=[
            "unset",
            "v2-on",
            "v2-off",
            "orchestrator-on",
            "unknown-version",
            "first-prompt-version",
            "subagent-only-version",
            "subagent-orch-version",
            "claude-only-version",
            "orch-v0-version",
        ],
    )
    def test_enable_smart_routing_keeps_a_known_version_or_selects_shared_preset(
        self, monkeypatch, tool, launch_env, expected_version
    ):
        for name, value in launch_env.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS", "1")
        env_before = _routing_env()
        observed = []

        with patch(
            "ucode.cli._launch_tool",
            side_effect=lambda *_args, **_kwargs: observed.append(_routing_env()),
        ) as mock_launch:
            result = runner.invoke(app, [tool, "--enable-smart-routing"])

        assert result.exit_code == 0, result.output
        assert observed == [_version_routing_env(expected_version, tool)]
        assert mock_launch.call_args.kwargs["routing_already_chosen"] is True
        assert mock_launch.call_args.args[1].args == []
        assert _routing_env() == env_before

    @pytest.mark.parametrize("tool, subcommand", [("codex", "app"), ("claude", "update")])
    def test_native_subcommand_suppresses_inherited_smart_routing(
        self, monkeypatch, tool, subcommand
    ):
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        observed = []

        with patch(
            "ucode.cli._launch_tool",
            side_effect=lambda *_args, **_kwargs: observed.append(
                os.environ.get(cli_mod.smart_routing_v2.ENABLE_SMART_ROUTING_ENV_VAR)
            ),
        ):
            result = runner.invoke(app, [tool, subcommand])

        assert result.exit_code == 0, result.output
        assert observed == [None]
        assert os.environ[cli_mod.smart_routing_v2.ENABLE_SMART_ROUTING_ENV_VAR] == "1"

    @pytest.mark.parametrize(
        ("launch_args", "routed"),
        [
            (["app-server", "--listen", "ws://127.0.0.1:1"], True),
            (
                [
                    "-c",
                    "developer_instructions=x",
                    "--",
                    "-c",
                    'model="gpt-5-5"',
                    "app-server",
                    "--listen",
                    "ws://127.0.0.1:1",
                ],
                True,
            ),
            (["app-server", "generate-ts", "--out", "ts"], False),
        ],
    )
    def test_codex_app_server_keeps_inherited_smart_routing(self, monkeypatch, launch_args, routed):
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        observed = []

        with patch(
            "ucode.cli._launch_tool",
            side_effect=lambda *_args, **_kwargs: observed.append(
                os.environ.get(cli_mod.smart_routing_v2.ENABLE_SMART_ROUTING_ENV_VAR)
            ),
        ):
            result = runner.invoke(app, ["codex", *launch_args])

        assert result.exit_code == 0, result.output
        assert observed == ["1" if routed else None]

    @pytest.mark.parametrize("marked", [True, False])
    def test_marked_codex_app_server_keeps_inherited_smart_routing(self, monkeypatch, marked):
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        if marked:
            monkeypatch.setenv(CODEX_CALLER_OWNS_APP_SERVER_ENV_VAR, "1")
        observed = []

        with patch(
            "ucode.cli._launch_tool",
            side_effect=lambda *_args, **_kwargs: observed.append(
                os.environ.get(cli_mod.smart_routing_v2.ENABLE_SMART_ROUTING_ENV_VAR)
            ),
        ):
            result = runner.invoke(
                app,
                [
                    "codex",
                    "--dangerously-bypass-hook-trust",
                    "-c",
                    'model="gpt-5-5"',
                    "app-server",
                    "--listen",
                    "ws://127.0.0.1:1",
                ],
            )

        assert result.exit_code == 0, result.output
        assert observed == ["1" if marked else None]

    @pytest.mark.parametrize("tool, subcommand", [("codex", "app"), ("claude", "update")])
    def test_native_subcommand_suppresses_inherited_subagent_routing(
        self, monkeypatch, tool, subcommand
    ):
        monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
        observed = []

        with patch(
            "ucode.cli._launch_tool",
            side_effect=lambda *_args, **_kwargs: observed.append(
                os.environ.get(cli_mod.smart_routing_v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR)
            ),
        ):
            result = runner.invoke(app, [tool, subcommand])

        assert result.exit_code == 0, result.output
        assert observed == [None]
        assert os.environ[cli_mod.smart_routing_v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR] == "1"

    def test_claude_enable_smart_routing_forwards_positional_prompt_to_v2(self):
        captured = []

        def capture(_tool, ctx, **_kwargs):
            captured.append(
                (
                    os.environ.get(cli_mod.smart_routing_v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR),
                    ctx.args,
                )
            )

        with patch("ucode.cli._launch_tool", side_effect=capture):
            result = runner.invoke(
                app, ["claude", "--enable-smart-routing", "--", "fix the parser"]
            )

        assert result.exit_code == 0, result.output
        assert captured == [("1", ["fix the parser"])]

    @pytest.mark.parametrize(
        ("args", "forwarded", "has_separator"),
        [
            (["codex", "--", "fix the parser"], ["fix the parser"], True),
            (["codex", "--"], [], True),
            (["codex", "--", "--help"], ["--help"], False),
            (["codex", "--", "--model=gpt-6.2-astra"], ["--model=gpt-6.2-astra"], False),
            (["claude", "--", "doctor"], ["doctor"], True),
            (
                ["codex", "--model", "gpt-5.6-sol", "--", "fix the parser"],
                ["--model", "gpt-5.6-sol", "fix the parser"],
                False,
            ),
        ],
    )
    def test_agent_records_prompt_separator(self, args, forwarded, has_separator):
        with patch("ucode.cli._launch_tool") as mock_launch:
            result = runner.invoke(app, args)

        assert result.exit_code == 0, result.output
        ctx = mock_launch.call_args.args[1]
        assert ctx.args == forwarded
        assert cli_mod._has_explicit_prompt(ctx) is has_separator

    @pytest.mark.parametrize("tool", ["codex", "claude"])
    @pytest.mark.parametrize(
        ("tool_args", "explicit_prompt", "model", "provider", "codex_expected", "claude_expected"),
        [
            ([], False, None, None, True, True),
            (["fix this"], True, None, None, True, True),
            (["fix this"], False, None, None, True, False),
            (["update"], False, None, None, False, False),
        ],
    )
    def test_agent_smart_routing_launch_policy(
        self, tool, tool_args, explicit_prompt, model, provider, codex_expected, claude_expected
    ):
        options = cli_mod._launch_options(
            tool,
            tool_args,
            smart_routing_enabled=True,
            explicit_prompt=explicit_prompt,
            user_pinned_model=model,
            provider=provider,
        )

        expected = codex_expected if tool == "codex" else claude_expected
        assert options.launch_smart_routing is expected

    @pytest.mark.parametrize(
        ("tool_args", "expected"),
        [
            (["app-server", "--listen", "ws://127.0.0.1:1"], True),
            (["-c", "a=1", "exec", "fix this"], True),
        ],
    )
    def test_codex_app_server_launch_routes(self, tool_args, expected):
        options = cli_mod._launch_options(
            "codex",
            tool_args,
            smart_routing_enabled=True,
            explicit_prompt=False,
            user_pinned_model=None,
            provider=None,
        )

        assert options.launch_smart_routing is expected

    @pytest.mark.parametrize(
        "defaults",
        [["-c", "model=x"], ["-p", "team"], ["--profile=team"], ["-mx"], ["--model", "x"]],
    )
    def test_codex_server_defaults_do_not_pin_client_threads(self, monkeypatch, defaults):
        monkeypatch.delenv(CODEX_CALLER_OWNS_APP_SERVER_ENV_VAR, raising=False)
        monkeypatch.setenv(
            "SMART_ROUTER_CONFIG_VERSION", smart_routing_config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0
        )

        def routed(args):
            return cli_mod._launch_options(
                "codex",
                args,
                smart_routing_enabled=True,
                explicit_prompt=False,
                user_pinned_model=cli_mod.explicit_model_arg_value(args),
                provider=None,
            ).launch_smart_routing

        assert routed([*defaults, "app-server"])
        assert not routed(defaults)
        assert not routed([*defaults, "app-server", "generate-ts"])

    @pytest.mark.parametrize(("tool", "expected"), [("claude", True), ("codex", True)])
    def test_provider_routing_is_supported_for_claude_and_codex(self, tool, expected):
        options = cli_mod._launch_options(
            tool,
            [],
            smart_routing_enabled=True,
            explicit_prompt=False,
            user_pinned_model=None,
            provider="catalog.schema.service",
        )

        assert options.launch_smart_routing is expected

    @pytest.mark.parametrize(
        ("tool", "tool_args", "model"),
        [
            ("claude", ["--model", "fixed"], None),
            ("claude", ["-p", "hi", "--model", "fixed"], None),
            ("claude", [], "fixed"),
            ("codex", [], "fixed"),
        ],
    )
    @pytest.mark.parametrize(
        ("routing_env", "expected"),
        [
            ({"ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1"}, True),
            ({"ENABLE_SMART_ROUTING_V2": "1"}, False),
        ],
        ids=["subagent-only", "first-prompt"],
    )
    def test_explicit_model_keeps_only_subagent_routing(
        self, monkeypatch, tool, tool_args, model, routing_env, expected
    ):
        for name, value in routing_env.items():
            monkeypatch.setenv(name, value)

        options = cli_mod._launch_options(
            tool,
            tool_args,
            smart_routing_enabled=True,
            explicit_prompt=False,
            user_pinned_model=model,
            provider=None,
        )

        assert options.launch_smart_routing is expected

    @pytest.mark.parametrize(
        ("tool_args", "expected"),
        [
            (["--session-id"], True),
            (["--session-id", "--verbose"], True),
            (["--session-id", "session-123"], True),
            (["update"], False),
            (["update", "--session-id"], False),
            (["--model", "fixed"], False),
            (["--session-id", "session-123", "--model", "fixed"], False),
        ],
    )
    def test_claude_options_allow_smart_routing_except_model(
        self, monkeypatch, tool_args, expected
    ):
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        options = cli_mod._launch_options(
            "claude",
            tool_args,
            smart_routing_enabled=True,
            explicit_prompt=False,
            user_pinned_model=None,
            provider=None,
        )

        assert options.launch_smart_routing is expected

    def test_managed_claude_smart_routing_remains_enabled_on_windows(self, monkeypatch):
        monkeypatch.setattr(cli_mod.os, "name", "nt")
        managed = {
            "enabled_agents": {
                "claude": {"smart_routing_enabled": True},
                "codex": {"smart_routing_enabled": True},
            }
        }

        assert cli_mod._managed_smart_routing_enabled(managed, "claude") is True
        assert cli_mod._managed_smart_routing_enabled(managed, "codex") is True

    @pytest.mark.parametrize("tool", ["claude", "codex"])
    @pytest.mark.parametrize(
        ("launch_args", "launch_env", "expected_version", "routed_tools"),
        [
            (
                [],
                {},
                smart_routing_config.DEFAULT_ENABLED_VERSION,
                {"claude", "codex"},
            ),
            (
                [],
                {"ENABLE_SMART_ROUTING_V2": "1"},
                smart_routing_config.DEFAULT_ENABLED_VERSION,
                {"claude", "codex"},
            ),
            (
                [],
                {"ENABLE_SMART_ROUTING_V2": "0"},
                smart_routing_config.DEFAULT_ENABLED_VERSION,
                {"claude", "codex"},
            ),
            (
                [],
                {"ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0"},
                smart_routing_config.DEFAULT_ENABLED_VERSION,
                {"claude", "codex"},
            ),
            (
                [],
                {"ENABLE_SMART_ROUTER_ORCHESTRATOR": "1"},
                smart_routing_config.DEFAULT_ENABLED_VERSION,
                {"claude", "codex"},
            ),
            (
                [],
                {
                    "SMART_ROUTER_CONFIG_VERSION": (
                        smart_routing_config.FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0
                    )
                },
                smart_routing_config.FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0,
                {"claude", "codex"},
            ),
            (
                [],
                {"SMART_ROUTER_CONFIG_VERSION": smart_routing_config.SUBAGENT_ONLY_V0},
                smart_routing_config.SUBAGENT_ONLY_V0,
                {"claude", "codex"},
            ),
            (
                [],
                {"SMART_ROUTER_CONFIG_VERSION": smart_routing_config.SUBAGENT_ORCH_V0_CLAUDE_ONLY},
                smart_routing_config.SUBAGENT_ORCH_V0_CLAUDE_ONLY,
                {"claude"},
            ),
            (
                ["--enable-smart-routing"],
                {"ENABLE_SMART_ROUTING_V2": "1"},
                smart_routing_config.DEFAULT_ENABLED_VERSION,
                {"claude", "codex"},
            ),
            (["--disable-smart-routing"], {}, None, set()),
        ],
        ids=[
            "managed-default",
            "v2-on",
            "v2-off",
            "subagent-only-off",
            "orchestrator-on",
            "first-prompt-version",
            "subagent-only-version",
            "claude-only-version",
            "enable-flag",
            "disable-flag",
        ],
    )
    def test_managed_smart_routing_overrides_env_vars_but_not_the_flag_or_a_version(
        self, monkeypatch, tool, launch_args, launch_env, expected_version, routed_tools
    ):
        monkeypatch.setattr(
            cli_mod.codex_agent, "agent_version", lambda *_args, **_kwargs: "0.171.0"
        )
        for name, value in launch_env.items():
            monkeypatch.setenv(name, value)
        managed = {"enabled_agents": {tool: {"smart_routing_enabled": True}}}
        env_before = _routing_env()
        expected_env = (
            {**dict.fromkeys(ROUTING_ENV_KEYS), **ROUTING_OFF}
            if expected_version is None
            else _version_routing_env(expected_version, tool)
        )
        observed = []

        with _launch_policy_patches(managed) as calls:
            calls["launch"].side_effect = lambda *_args, options, **_kwargs: observed.append(
                (options.launch_smart_routing, _routing_env())
            )
            result = runner.invoke(app, [tool, *launch_args])

        assert result.exit_code == 0, result.output
        assert observed == [(tool in routed_tools, expected_env)]
        assert _routing_env() == env_before

    @pytest.mark.parametrize(
        ("workspace_routing", "version", "routed", "managed_hooks"),
        [
            (True, smart_routing_config.SUBAGENT_ONLY_V0, True, True),
            (False, smart_routing_config.SUBAGENT_ONLY_V0, True, False),
            (True, smart_routing_config.SUBAGENT_ORCH_V0_CLAUDE_ONLY, False, False),
        ],
        ids=["isaac-preset", "no-workspace-opt-in", "ineligible-preset"],
    )
    def test_codex_workspace_hook_approval_preserves_launch_selection(
        self, monkeypatch, workspace_routing, version, routed, managed_hooks
    ):
        from ucode.smart_routing import codex_admin

        monkeypatch.setattr(cli_mod.codex_agent, "agent_version", lambda *_a, **_kw: "0.171.0")
        monkeypatch.setattr(codex_admin, "available", lambda: True)
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", version)
        monkeypatch.setenv("SMART_ROUTER_NAME", "isaac-recipe")
        managed = {"enabled_agents": {"codex": {"smart_routing_enabled": workspace_routing}}}
        observed = []
        with _launch_policy_patches(managed) as calls:
            calls["launch"].side_effect = lambda *_a, options, **_kw: observed.append(
                (
                    options.launch_smart_routing,
                    options.codex_managed_hooks,
                    _routing_env(),
                    os.environ["SMART_ROUTER_NAME"],
                )
            )
            result = runner.invoke(app, ["codex"])

        assert result.exit_code == 0, result.output
        assert observed == [
            (routed, managed_hooks, _version_routing_env(version, "codex"), "isaac-recipe")
        ]

    @pytest.mark.parametrize("selector", ["managed", "preset"])
    @pytest.mark.parametrize(
        ("problem", "reason"),
        [
            ("disabled", "disabled by administrator policy"),
            ("probe timeout", "timed out"),
            ("incomplete", "Invalid managed Codex routing policy"),
        ],
    )
    def test_workspace_codex_starts_without_routing_when_hooks_are_unavailable(
        self, monkeypatch, tmp_path, problem, reason, selector
    ):
        import tomlkit

        from ucode.smart_routing import codex_admin

        codex = cli_mod.codex_agent
        policy = tmp_path / "requirements.toml"
        hooks = codex_admin.hook_groups("/opt/ug/python", "/opt/ug/databricks")
        if problem == "incomplete":
            del hooks["PreToolUse"]
        policy.write_text(
            tomlkit.dumps({"features": {"hooks": problem != "disabled"}, "hooks": hooks})
        )
        monkeypatch.setattr(codex_admin, "policy_path", lambda: policy)
        monkeypatch.setattr(codex_admin, "_protected", lambda _path: None)

        def runtime():
            if problem == "disabled":
                pytest.fail("routing is disabled by policy")
            if problem == "probe timeout":
                raise subprocess.TimeoutExpired("python probe", 30)
            return "/opt/ug/python", "/opt/ug/databricks"

        monkeypatch.setattr(codex_admin, "_runtime", runtime)
        monkeypatch.setattr(codex, "agent_version", lambda *_a, **_kw: "0.171.0")
        monkeypatch.setattr(codex, "_launch_token", lambda *_a, **_kw: "token")
        monkeypatch.setattr(cli_mod.smart_routing_v2, "launch_token", lambda *_a, **_kw: "token")
        monkeypatch.setattr(agents.shutil, "which", lambda binary: f"/tools/{binary}")
        profile = tmp_path / "config.toml"
        profile.write_text('model_provider = "Databricks"\n', encoding="utf-8")
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile)
        monkeypatch.setenv(codex_admin.LAUNCH_ENV, "inherited-session")
        handoffs = []
        monkeypatch.setattr(
            codex,
            "exec_or_spawn",
            lambda argv: handoffs.append((argv, _routing_env(), os.getenv(codex_admin.LAUNCH_ENV))),
        )
        launch = cli_mod.launch_agent
        managed = {"enabled_agents": {"codex": {"smart_routing_enabled": True}}}
        with _launch_policy_patches(managed) as calls:
            calls["launch"].side_effect = launch
            if selector == "preset":
                monkeypatch.setenv(
                    "SMART_ROUTER_CONFIG_VERSION", smart_routing_config.SUBAGENT_ONLY_V0
                )
            result = runner.invoke(app, ["codex"])

        assert result.exit_code == 0, result.output
        output = " ".join(_strip_ansi(result.output).split())
        assert output.count("Running without smart routing.") == 1
        assert reason in output
        [(argv, routing_env, launch_marker)] = handoffs
        assert not any("hooks.PreToolUse=" in arg for arg in argv)
        assert all(routing_env[key] in (None, "0") for key in ROUTING_OFF)
        assert launch_marker is None
        assert os.environ[codex_admin.LAUNCH_ENV] == "inherited-session"

    @pytest.mark.parametrize("bare", [False, True])
    @pytest.mark.parametrize(
        ("version", "legacy_flag", "enabled", "disabled"),
        [
            # No known version: managed routing applies blind orchestration without Auto.
            (None, "1", False, False),
            ("", "1", False, False),
            ("unknown_v99", "1", False, False),
            (smart_routing_config.SUBAGENT_ORCH_V0_CLAUDE_ONLY, "1", False, False),
            (smart_routing_config.SUBAGENT_AUTO_V0_CLAUDE_ONLY, "0", True, False),
            (smart_routing_config.SUBAGENT_AUTO_V0_CLAUDE_ONLY, "1", False, True),
            (smart_routing_config.SUBAGENT_AUTO_V0, "0", True, False),
            (smart_routing_config.SUBAGENT_AUTO_V0, "1", False, True),
        ],
    )
    def test_auto_version_survives_materialization_and_does_not_leak(
        self, monkeypatch, bare, version, legacy_flag, enabled, disabled
    ):
        monkeypatch.setenv("ENABLE_SMART_ROUTER_AUTO_MODE", legacy_flag)
        if version is None:
            monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
        else:
            monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", version)
        managed = {"enabled_agents": {"claude": {"smart_routing_enabled": True}}}
        monkeypatch.setattr("ucode.cli.install_databricks_cli", lambda *a, **k: None)
        monkeypatch.setattr(
            "ucode.cli.refresh_managed_config", lambda state, **kwargs: (managed, False)
        )
        before = _routing_env()
        observed = []
        with _launch_policy_patches(managed) as calls:
            calls["launch"].side_effect = lambda *_args, options, **_kwargs: observed.append(
                options.launch_smart_routing and smart_routing_config.auto_mode_enabled()
            )
            args = [] if bare else ["claude"]
            if disabled:
                args = ["claude", "--disable-smart-routing"]
            result = runner.invoke(app, args)
            assert result.exit_code == 0, result.output
            assert observed == [enabled]
            assert _routing_env() == before
            monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
            result = runner.invoke(app, [] if bare else ["claude"])
            assert result.exit_code == 0, result.output
            # The second launch resolves its own default; nothing carries over from the first.
            assert observed == [enabled, False]
            assert smart_routing_config.selected_version() == ""

    @pytest.mark.parametrize(
        "installed_version", ["0.156.0", "0.164.0", "0.170.0", "0.171.0-alpha.12"]
    )
    @pytest.mark.parametrize(
        "recovery",
        [
            "decline",
            "upgrade",
            "disable",
            "managed-default",
            "managed-upgrade",
            "managed-failed",
            "managed-still-old",
            "managed-eof",
            "managed-auto-failed",
        ],
    )
    def test_codex_routing_upgrade_preserves_managed_fallback(
        self, tmp_path, monkeypatch, installed_version, recovery
    ):
        codex = cli_mod.codex_agent
        version = installed_version
        updates, routed, plain = [], [], []
        profile = tmp_path / "ucode.config.toml"
        profile.write_text('model_provider = "Databricks"\n', encoding="utf-8")
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile)
        monkeypatch.setattr(codex, "agent_version", lambda *_args, **_kwargs: version)
        monkeypatch.setattr(codex, "_launch_token", lambda *_args, **_kwargs: "token")
        monkeypatch.setattr(
            codex, "exec_or_spawn", lambda argv: plain.append((argv, _routing_env()))
        )
        monkeypatch.setenv(
            agents.AUTO_UPGRADE_AGENT_ENV, "1" if recovery == "managed-auto-failed" else "0"
        )
        monkeypatch.setattr(agents.shutil, "which", lambda binary: f"/tools/{binary}")

        def update(argv, **_kwargs):
            nonlocal version
            if argv[-1:] == ["--version"]:
                return subprocess.CompletedProcess(argv, 0, stdout="0.265.0\n", stderr="")
            assert argv == ["codex", "update"]
            updates.append(argv)
            if recovery in {"managed-failed", "managed-eof", "managed-auto-failed"}:
                raise subprocess.CalledProcessError(1, argv)
            if recovery != "managed-still-old":
                version = "0.171.0"
            return subprocess.CompletedProcess(argv, 0)

        def launch_native(*_args, **_kwargs):
            routed.append(version)
            raise SystemExit(0)

        # Keep managed selection, version checks and updater orchestration real;
        # isolate native execution and the external workspace through the existing fixture.
        monkeypatch.setattr(agents.subprocess_cross_os, "run", update)
        monkeypatch.setattr(cli_mod.smart_routing_v2, "launch_codex", launch_native)
        launch = cli_mod.launch_agent
        # An explicit version keeps Codex routed (managed config is then ignored). The
        # managed-default case leaves the selector unset: the shared preset applies.
        if recovery.startswith("managed"):
            monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
        else:
            monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v0")
        managed = {"enabled_agents": {"codex": {"smart_routing_enabled": True}}}
        env_before = _routing_env()
        confirm_upgrade = agents.prompt_yes_no_default

        def answer_upgrade(prompt, *, default):
            if recovery == "managed-eof":
                return confirm_upgrade(prompt, default=default)
            return recovery not in {"decline", "managed-default"}

        with (
            _launch_policy_patches(managed) as calls,
            patch(
                "ucode.agents.prompt_yes_no_default",
                side_effect=answer_upgrade,
            ) as prompt,
        ):
            calls["launch"].side_effect = launch
            args = ["codex", "--disable-smart-routing"] if recovery == "disable" else ["codex"]
            result = runner.invoke(app, args)

        assert result.exit_code == (1 if recovery == "decline" else 0), result.output
        assert routed == (["0.171.0"] if recovery in {"upgrade", "managed-upgrade"} else [])
        managed_fallback = recovery.startswith("managed") and recovery != "managed-upgrade"
        assert bool(plain) == (managed_fallback or recovery == "disable")
        assert updates == (
            [] if recovery in {"decline", "disable", "managed-default"} else [["codex", "update"]]
        )
        assert prompt.call_count == (0 if recovery in {"disable", "managed-auto-failed"} else 1)
        if managed_fallback or recovery == "decline":
            output = " ".join(_strip_ansi(result.output).split())
            assert f"found {installed_version}" in output
            assert "--disable-smart-routing" in output
            assert ("Running without smart routing." in output) is managed_fallback
        if managed_fallback:
            assert {key: plain[0][1][key] for key in ROUTING_OFF} == dict.fromkeys(ROUTING_OFF)
            assert version == installed_version
        assert _routing_env() == env_before

    @pytest.mark.parametrize(
        ("tool", "launch_args", "launch_env", "managed_routing", "warned", "routed"),
        [
            ("codex", ["--enable-smart-routing"], {}, False, False, True),
            ("codex", [], {}, True, False, True),
            (
                "codex",
                ["--enable-smart-routing"],
                {"SMART_ROUTER_CONFIG_VERSION": smart_routing_config.SUBAGENT_ORCH_V0_CLAUDE_ONLY},
                False,
                True,
                False,
            ),
            (
                "codex",
                ["--enable-smart-routing"],
                {"SMART_ROUTER_CONFIG_VERSION": smart_routing_config.SUBAGENT_ORCH_V0},
                False,
                False,
                True,
            ),
            (
                "codex",
                [],
                {"SMART_ROUTER_CONFIG_VERSION": smart_routing_config.SUBAGENT_ORCH_V0},
                True,
                False,
                True,
            ),
            ("codex", [], {}, False, False, False),
            ("codex", ["--disable-smart-routing"], {}, False, False, False),
            ("codex", ["--disable-smart-routing"], {}, True, False, False),
            ("codex", ["--enable-smart-routing", "app"], {}, False, False, False),
            ("codex", ["resume", "--last"], {}, True, False, True),
            ("codex", ["--disable-smart-routing", "resume", "--last"], {}, True, False, False),
            ("codex", ["--", "--add-dir=/work"], {}, True, False, True),
            ("codex", ["--enable-smart-routing", "--", "--add-dir=/work"], {}, False, False, True),
            (
                "codex",
                ["--", "--add-dir=/work"],
                {"ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1"},
                False,
                False,
                True,
            ),
            ("claude", ["--enable-smart-routing"], {}, False, False, True),
            ("claude", [], {}, True, False, True),
        ],
        ids=[
            "codex-enable-flag-default",
            "codex-managed-default",
            "codex-enable-flag-claude-only-version",
            "codex-enable-flag-routing-version",
            "codex-managed-routing-version",
            "codex-no-routing",
            "codex-disable-flag",
            "codex-disable-flag-over-managed",
            "codex-native-subcommand",
            "codex-managed-resume",
            "codex-managed-resume-opt-out",
            "codex-managed-add-dir",
            "codex-enabled-add-dir",
            "codex-legacy-add-dir",
            "claude-enable-flag",
            "claude-managed-default",
        ],
    )
    def test_warns_once_and_launches_unrouted_when_version_leaves_codex_unrouted(
        self, monkeypatch, tool, launch_args, launch_env, managed_routing, warned, routed
    ):
        monkeypatch.setattr(
            cli_mod.codex_agent, "agent_version", lambda *_args, **_kwargs: "0.171.0"
        )
        for name, value in launch_env.items():
            monkeypatch.setenv(name, value)
        managed = (
            {"enabled_agents": {tool: {"smart_routing_enabled": True}}} if managed_routing else None
        )
        warnings: list[str] = []
        notes: list[str] = []
        monkeypatch.setattr(cli_mod, "print_warning", warnings.append)
        monkeypatch.setattr(cli_mod, "print_note", notes.append)
        observed = []

        with _launch_policy_patches(managed) as calls:
            calls["launch"].side_effect = lambda *_args, options, **_kwargs: observed.append(
                options.launch_smart_routing
            )
            result = runner.invoke(app, [tool, *launch_args])

        assert result.exit_code == 0, result.output
        unsupported = (
            "Smart routing is enabled for Codex in this workspace, but it is currently only "
            "supported for Claude Code. Running without smart routing."
            if managed_routing and not launch_args
            else "Smart routing on Codex is currently not supported. Running without smart routing."
        )
        assert [w for w in warnings if "Smart routing" in w] == ([unsupported] if warned else [])
        # An unrouted launch never reaches the routed path that installs skills and hooks.
        assert observed == [routed]
        assert any("one-time hook review" in note for note in notes) is routed

    @pytest.mark.parametrize(
        "tool,model",
        [("claude", "claude-opus-5-5"), ("codex", "gpt-6.2-astra")],
    )
    @pytest.mark.parametrize(
        ("version", "launch_args", "routed"),
        [
            (smart_routing_config.SUBAGENT_ORCH_V0, [], True),
            (None, [], True),
            (smart_routing_config.SUBAGENT_ORCH_V0, ["--disable-smart-routing"], False),
            (None, ["--enable-smart-routing"], True),
            (smart_routing_config.FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0, [], False),
        ],
        ids=["subagent-version", "managed", "disable-flag", "enable-flag", "first-prompt-version"],
    )
    def test_forwarded_model_keeps_subagent_routing(
        self, monkeypatch, tool, model, version, launch_args, routed
    ):
        monkeypatch.setattr(
            cli_mod.codex_agent, "agent_version", lambda *_args, **_kwargs: "0.171.0"
        )
        managed = None
        if version is None:
            if not launch_args:
                managed = {"enabled_agents": {tool: {"smart_routing_enabled": True}}}
        else:
            monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", version)
        observed = []
        with _launch_policy_patches(managed) as calls:
            calls["launch"].side_effect = lambda *_args, options, **_kwargs: observed.append(
                options.launch_smart_routing
            )
            result = runner.invoke(app, [tool, *launch_args, "--", "--model", model])

        assert result.exit_code == 0, result.output
        assert observed == [routed]

    @pytest.mark.parametrize(
        "native_args",
        [
            ["--help"],
            ["-h"],
            ["--version"],
            ["-V"],
            ["--remote", "ws://127.0.0.1:1"],
            ["--remote=ws://127.0.0.1:1"],
            ["--model", "gpt-6.2-astra", "--help"],
            ["resume", "--help"],
            ["fork", "--remote", "ws://127.0.0.1:1"],
            ["--add-dir", "/tmp", "review"],
        ],
    )
    def test_codex_utility_options_do_not_enable_routing(self, monkeypatch, native_args):
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", smart_routing_config.SUBAGENT_ORCH_V0)
        with _launch_policy_patches(None) as calls:
            result = runner.invoke(app, ["codex", "--", *native_args])

        assert result.exit_code == 0, result.output
        assert calls["launch"].call_args.kwargs["options"].launch_smart_routing is False

    @pytest.mark.parametrize("subcommand", ["exec", "review", "app"])
    def test_codex_model_before_subcommand_routes_only_exec(self, monkeypatch, subcommand):
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", smart_routing_config.SUBAGENT_ORCH_V0)
        monkeypatch.setattr(cli_mod.codex_agent, "minimum_version_error", lambda **kw: None)
        with (
            _launch_policy_patches(None) as calls,
            patch("ucode.cli.redirect_output_to_stderr"),
        ):
            result = runner.invoke(app, ["codex", "--", "--model", "gpt-6.2-astra", subcommand])

        assert result.exit_code == 0, result.output
        assert calls["launch"].call_args.kwargs["options"].launch_smart_routing is (
            subcommand == "exec"
        )

    @pytest.mark.parametrize(
        "launch_args",
        [
            ["-c", "developer_instructions=isaac guidance"],
            ["--", "-c", "developer_instructions=isaac guidance"],
            ["--", "--config=developer_instructions=isaac guidance", "--search"],
            ["resume"],
            [
                "--dangerously-bypass-hook-trust",
                "--",
                "-c",
                "developer_instructions=isaac",
                "resume",
                "session-name",
            ],
            ["--", "fork", "--last"],
            ["--", "--add-dir", "/tmp", "--add-dir", "/work"],
        ],
        ids=[
            "isaac-config",
            "forwarded-config",
            "config-and-search",
            "resume",
            "isaac-resume",
            "fork",
            "add-dirs",
        ],
    )
    def test_codex_native_options_keep_subagent_routing(self, monkeypatch, launch_args):
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", smart_routing_config.SUBAGENT_ORCH_V0)
        with _launch_policy_patches(None) as calls:
            result = runner.invoke(app, ["codex", *launch_args])

        assert result.exit_code == 0, result.output
        assert calls["launch"].call_args.kwargs["options"].launch_smart_routing is True

    @pytest.mark.parametrize(
        "version",
        [
            smart_routing_config.SUBAGENT_AUTO_V0,
            smart_routing_config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL,
            smart_routing_config.FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0,
        ],
    )
    @pytest.mark.parametrize("prompt", [[], ["fix this"]])
    def test_codex_worktree_warns_and_keeps_native_unrouted_launch(
        self, monkeypatch, version, prompt
    ):
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", version)
        with _launch_policy_patches(None) as calls:
            result = runner.invoke(app, ["codex", "--", "--worktree", *prompt])

        assert result.exit_code == 0, result.output
        assert calls["launch"].call_args.kwargs["options"].launch_smart_routing is False
        assert "--worktree preparation" in result.output

    def test_bare_launch_keeps_a_known_version_over_managed_smart_routing(self, monkeypatch):
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", smart_routing_config.SUBAGENT_ONLY_V0)
        managed = {"enabled_agents": {"claude": {"smart_routing_enabled": True}}}
        monkeypatch.setattr("ucode.cli.install_databricks_cli", lambda *a, **k: None)
        monkeypatch.setattr(
            "ucode.cli.refresh_managed_config", lambda state, **kwargs: (managed, False)
        )
        observed = []

        with _launch_policy_patches(managed) as calls:
            calls["launch"].side_effect = lambda *_args, **_kwargs: observed.append(_routing_env())
            result = runner.invoke(app, [])

        assert result.exit_code == 0, result.output
        assert observed == [_version_routing_env(smart_routing_config.SUBAGENT_ONLY_V0, "claude")]

    @pytest.mark.parametrize("read_cache_hit", [False, True])
    def test_bare_launch_counts_the_cache_state_of_its_own_read(self, monkeypatch, read_cache_hit):
        # Bare `ug` reads the config, then hands it to _launch_tool; configuring the agent
        # re-reads and flips the read-state global, which must not reach the count.
        managed = {"enabled_agents": {"claude": {}}}
        monkeypatch.setattr("ucode.cli.install_databricks_cli", lambda *a, **k: None)

        def read(_state, **_kwargs):
            monkeypatch.setattr(managed_config_mod, "_last_read_cache_hit", read_cache_hit)
            return (managed, False)

        def reread(_tool, configured, *_args, **_kwargs):
            monkeypatch.setattr(managed_config_mod, "_last_read_cache_hit", not read_cache_hit)
            return configured

        monkeypatch.setattr("ucode.cli.refresh_managed_config", read)
        record = MagicMock()
        monkeypatch.setattr(cli_mod, "_record_managed_config_applied", record)
        with _launch_policy_patches(managed) as calls:
            calls["configure"].side_effect = reread
            result = runner.invoke(app, [])

        assert result.exit_code == 0, result.output
        record.assert_called_once_with("claude", cache_hit=read_cache_hit)

    def test_bare_launch_policy_read_may_reauth(self, tmp_path, monkeypatch):
        # Bare `ug` launches an unsaved policy read that may re-authenticate: the expired
        # session signs in through `auth login --no-browser` and the read carries the fresh
        # token over the wire.
        monkeypatch.setenv("UG_SKIP_OS_SETTINGS", "1")
        log, signed_in = install_reauth_recovery_cli(monkeypatch, tmp_path)
        with loopback_json_server(
            monkeypatch, {"coding_agent_configs": [CLAUDE_ONLY_CODING_AGENT_CONFIG]}
        ) as (workspace, requests):
            monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda *a, **k: None)
            monkeypatch.setattr(
                cli_mod,
                "_launch_workspace_state",
                lambda _workspace: custom_oauth_launch_state(workspace, profile="expired-default"),
            )
            with patch("ucode.cli._launch_tool") as launch:
                result = runner.invoke(app, [])

        assert result.exit_code == 0, result.output
        launch.assert_called_once()
        assert signed_in.exists()
        assert f"auth login --host {workspace} --profile {CUSTOM_OAUTH_PROFILE} --no-browser" in (
            log.read_text().splitlines()
        )
        assert [authorization for _, authorization in requests] == ["Bearer reauthorized-token"]

    def test_warm_custom_oauth_launch_makes_no_default_profile_fetch(self, tmp_path, monkeypatch):
        """A warm custom-OAuth `ug claude` launch: every in-process token fetch authenticates
        with the saved launch profile, so no caller falls back to the credential-less default."""
        monkeypatch.setenv("UG_SKIP_OS_SETTINGS", "1")
        monkeypatch.setenv("ENABLE_CUSTOM_OAUTH_FROM_CLI", "1")
        workspace = "https://ws.example.databricks.com"
        # The profile a `--client-id` configure derives for this workspace and client.
        custom = f"ug-oauth-{urlsplit(workspace).hostname}-isaac"
        log = install_profile_token_cli(monkeypatch, tmp_path, custom)
        real_save_state(
            {
                "workspace": workspace,
                "available_tools": ["claude"],
                "web_search_model": "system.ai.gpt-5",
                "gateway_verified": {
                    "at": time.time() - 60,
                    "profile": None,
                    "auth": "custom_oauth",
                    "custom_oauth": {
                        "client_id": "isaac",
                        "scopes": ["all-apis", "offline_access"],
                        "redirect_url": "http://localhost:8020",
                        "profile": custom,
                    },
                    "version": cli_mod.ug_version(),
                },
                "custom_oauth": {
                    "client_id": "isaac",
                    "redirect_url": "http://localhost:8020",
                    "scopes": ["offline_access", "all-apis"],
                    "profile": custom,
                },
            }
        )
        # The policy a prior launch read and cached per user, so this one replays it offline.
        managed_config_mod._save_user_cache(
            workspace, CLAUDE_ONLY_CODING_AGENT_CONFIG, outcome="published"
        )

        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            # configure_tool registers the web-search MCP server through the `claude` CLI; a
            # registration stub keeps the launch hermetic on runners without Claude Code.
            patch("ucode.agents.claude.add_claude_mcp_server"),
            patch("ucode.agents.claude.remove_claude_mcp_server", return_value=False),
            patch("ucode.cli.launch_agent"),
        ):
            result = runner.invoke(
                app,
                [
                    "claude",
                    "--client-id",
                    "isaac",
                    "--redirect-url",
                    "http://localhost:8020",
                    "--scopes",
                    "offline_access,all-apis",
                ],
            )

        assert result.exit_code == 0, result.output
        token_fetches = [
            line for line in log.read_text().splitlines() if line.startswith("auth token")
        ]
        assert token_fetches, "the warm launch should still authenticate"
        assert all(f"--profile {custom}" in line for line in token_fetches)

    @pytest.mark.parametrize("command", ["antigravity", "agy"])
    def test_antigravity_commands_launch_with_provider_and_model(self, command):
        with patch("ucode.cli._launch_tool") as mock_launch:
            result = runner.invoke(
                app,
                [command, "--provider", "c.s.svc", "--model", "gemini-3.8-flash", "-p", "hi"],
            )

        assert result.exit_code == 0, result.output
        args, kwargs = mock_launch.call_args
        assert args[0] == "antigravity"
        assert args[1].args == ["-p", "hi"]
        assert kwargs["provider"] == "c.s.svc"
        assert kwargs["model"] == "gemini-3.8-flash"

    def test_agy_alias_is_hidden_from_help(self):
        result = runner.invoke(app, ["--help"])

        assert "antigravity" in result.output
        assert " agy " not in result.output

    def test_codex_refresh_is_consumed_by_ucode(self):
        with patch("ucode.cli._launch_tool") as mock_launch:
            result = runner.invoke(app, ["codex", "--refresh"])

        assert result.exit_code == 0, result.output
        assert mock_launch.call_args.kwargs["refresh"] is True

    @pytest.mark.parametrize("smart_routing", ["0", "1"])
    def test_codex_forwarded_model_is_not_printed_in_launch_summary(
        self, monkeypatch, smart_routing
    ):
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", smart_routing)
        state = {
            **MINIMAL_STATE,
            "codex_models": ["system.ai.gpt-5-6-luna"],
        }
        forwarded_args = ["--model", "system.ai.gpt-5-6-sol"]
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch(
                "ucode.cli.resolve_launch_model",
                return_value=(state, "system.ai.gpt-5-6-luna"),
            ),
            patch("ucode.cli.configure_tool", return_value=state),
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent") as mock_launch,
        ):
            result = runner.invoke(
                app,
                ["codex", "--workspace", "https://example.databricks.com", "--", *forwarded_args],
            )

        output = _strip_ansi(result.output)
        assert result.exit_code == 0, result.output
        assert "Smart routing" not in output
        assert "Model:" not in output
        assert "Model: system.ai.gpt-5-6-luna" not in output
        assert mock_launch.call_args.args[2] == forwarded_args

    def test_unmanaged_claude_launch_with_saved_provider_keeps_native_defaults(self):
        with _launch_policy_patches(None, persisted_provider="main.default.anthropic") as calls:
            result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        assert os.environ["ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY"] == "1"
        calls["list_catalog"].assert_not_called()
        assert calls["configure"].call_args.kwargs["picker_catalog"] is None
        assert "_claude_launch_picker_models" not in calls["launch"].call_args.args[1]
        assert "_claude_launch_default_model" not in calls["launch"].call_args.args[1]
        calls["resolve_model"].assert_not_called()
        calls["launch"].assert_called_once()

    def test_unmanaged_claude_launch_lists_gateway_catalog(self):
        with _launch_policy_patches(None) as calls:
            result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        assert os.environ["ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY"] == "1"
        calls["list_catalog"].assert_called_once_with("https://example.databricks.com", "token")
        picker = calls["configure"].call_args.kwargs["picker_catalog"]
        # The saved family default leads; discovered models follow.
        assert picker.model_ids == ["databricks-claude-sonnet-4", "main.default.claude-sonnet-5"]
        launch_state = calls["launch"].call_args.args[1]
        assert "_claude_launch_picker_models" not in launch_state
        assert "_claude_launch_default_model" not in launch_state
        calls["resolve_model"].assert_called_once()

    @pytest.mark.parametrize(
        "version,args,internal_flag,personal_auto",
        [
            (None, [], False, False),
            (None, [], True, False),
            ("unknown", [], False, False),
            (smart_routing_config.SUBAGENT_ONLY_V0, [], False, False),
            (smart_routing_config.SUBAGENT_AUTO_V0_CLAUDE_ONLY, [], False, True),
            (smart_routing_config.SUBAGENT_AUTO_V0, [], False, True),
            (
                smart_routing_config.SUBAGENT_AUTO_V0_CLAUDE_ONLY,
                ["--model", "system.ai.claude-sonnet-5-5"],
                False,
                True,
            ),
            (
                smart_routing_config.SUBAGENT_AUTO_V0_CLAUDE_ONLY,
                ["--disable-smart-routing"],
                False,
                False,
            ),
            (
                smart_routing_config.SUBAGENT_AUTO_V0_CLAUDE_ONLY,
                ["--", "-p", "hello"],
                False,
                False,
            ),
        ],
    )
    def test_personal_auto_does_not_install_a_replacement_picker(
        self, monkeypatch, version, args, internal_flag, personal_auto
    ):
        if version is not None:
            monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", version)
        if internal_flag:
            monkeypatch.setenv("ENABLE_SMART_ROUTER_AUTO_MODE", "1")
            monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
        with (
            _launch_policy_patches(None) as calls,
            patch("ucode.cli.redirect_output_to_stderr"),
        ):
            result = runner.invoke(app, ["claude", *args])

        assert result.exit_code == 0, result.output
        picker = calls["configure"].call_args.kwargs["picker_catalog"]
        assert (picker is None) is personal_auto
        assert calls["list_catalog"].call_count == (0 if personal_auto else 1)
        calls["launch"].assert_called_once()

    def test_personal_auto_launch_keeps_reconfigured_shared_files_alias_free(
        self, tmp_path, monkeypatch
    ):
        from types import SimpleNamespace

        from ucode.agents import claude

        managed_path = tmp_path / "managed-settings.json"
        writes = []

        def write_managed(path, text):
            writes.append(path)
            path.write_text(text)

        monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed_path)
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: True)
        monkeypatch.setattr(managed_files, "managed_writes_allowed", lambda **kw: True)
        monkeypatch.setattr(managed_files, "_sudo_replace", write_managed)
        monkeypatch.setattr(managed_files, "_windows_replace", write_managed)
        monkeypatch.setattr(managed_files.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(claude, "CLAUDE_BACKUP_PATH", tmp_path / "claude.backup")
        monkeypatch.setattr(
            claude, "refresh_managed_config", lambda *a: SimpleNamespace(manifest=None)
        )
        monkeypatch.setattr(claude, "_resolve_web_search_model", lambda state: None)
        monkeypatch.setattr(claude, "save_state", lambda state: None)
        monkeypatch.setattr(claude, "agent_version", lambda binary: "2.1.323")
        with _launch_policy_patches(None) as calls:
            calls["configure"].side_effect = agents.configure_tool
            ordinary = runner.invoke(app, ["claude"])
            assert ordinary.exit_code == 0, ordinary.output
            assert json.loads(managed_path.read_text())["modelPicker"]["replaceBuiltInOptions"]

            monkeypatch.setenv(
                "SMART_ROUTER_CONFIG_VERSION", smart_routing_config.SUBAGENT_AUTO_V0_CLAUDE_ONLY
            )
            monkeypatch.setattr(claude, "_explicit_configure", True)
            claude.write_tool_config(calls["state"], calls["state"]["claude_models"]["sonnet"])
            paths = [managed_path, claude.CLAUDE_SETTINGS_PATH]
            before = [path.read_bytes() for path in paths]
            write_count = len(writes)
            monkeypatch.setattr(claude, "_explicit_configure", False)
            auto = runner.invoke(app, ["claude"])

        assert auto.exit_code == 0, auto.output
        assert len(writes) == write_count
        assert [path.read_bytes() for path in paths] == before
        for path in paths:
            settings = json.loads(path.read_text())
            assert "modelPicker" not in settings
            assert not any(key.startswith("ug-auto") for key in settings.get("modelOverrides", {}))

    def test_unmanaged_claude_launch_falls_back_to_native_discovery(self):
        with _launch_policy_patches(None) as calls:
            calls["list_catalog"].return_value = db_mod.AnthropicModelCatalog(
                model_ids=[], model_id_to_display_name={}, error_msg="HTTP 503"
            )
            result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        assert os.environ["ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY"] == "1"
        assert calls["configure"].call_args.kwargs["picker_catalog"] is None
        assert "_claude_launch_picker_models" not in calls["launch"].call_args.args[1]
        calls["launch"].assert_called_once()

    def test_claude_model_location_replaces_builtin_models(self):
        with _launch_policy_patches(None) as calls:
            result = runner.invoke(app, ["claude", "--model-location", "main.default"])

        assert result.exit_code == 0, result.output
        calls["list_catalog"].assert_called_once_with(
            calls["state"]["workspace"],
            "token",
            parent_schema="main.default",
        )
        assert calls["configure"].call_args.kwargs["parent_schema"] == "main.default"
        assert (
            calls["configure"].call_args.kwargs["picker_catalog"]
            is calls["list_catalog"].return_value
        )
        assert calls["launch"].call_args.args[1]["_claude_launch_picker_models"] == [
            "main.default.claude-sonnet-5"
        ]
        assert calls["launch"].call_args.args[1]["_claude_launch_default_model"] == (
            "main.default.claude-sonnet-5"
        )
        calls["resolve_model"].assert_not_called()
        assert calls["launch"].call_args.args[2] == []
        assert os.environ["ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY"] == "1"

    def test_claude_model_location_preserves_explicit_model(self):
        with _launch_policy_patches(None) as calls:
            result = runner.invoke(
                app,
                [
                    "claude",
                    "--model",
                    "main.default.claude-opus-5",
                    "--model-location",
                    "main.default",
                ],
            )

        assert result.exit_code == 0, result.output
        assert calls["launch"].call_args.kwargs["options"].user_pinned_model == (
            "main.default.claude-opus-5"
        )
        assert "_claude_launch_default_model" not in calls["launch"].call_args.args[1]
        assert "_claude_launch_custom_model" not in calls["launch"].call_args.args[1]
        assert calls["launch"].call_args.args[2] == []

    @pytest.mark.parametrize(
        ("option", "value", "source"),
        [
            ("--model-location", "main.default", "Unity Catalog location main.default"),
            (
                "--provider",
                "main.default.anthropic",
                "Model Provider Service main.default.anthropic",
            ),
        ],
    )
    def test_claude_scoped_catalog_failure_blocks_launch(self, option, value, source):
        catalog = db_mod.AnthropicModelCatalog(
            model_ids=[],
            model_id_to_display_name={},
            error_msg="Unity Gateway returned no Anthropic model ids",
        )
        with _launch_policy_patches(None, picker_catalog=catalog) as calls:
            result = runner.invoke(app, ["claude", option, value])

        assert result.exit_code == 1
        output = " ".join(_strip_ansi(result.output).split())
        assert f"Could not discover Claude models for {source}" in output
        assert "Unity Gateway returned no Anthropic model ids" in output
        calls["configure"].assert_not_called()
        calls["launch"].assert_not_called()

    def test_claude_provider_replaces_builtin_models(self):
        catalog = db_mod.AnthropicModelCatalog(
            model_ids=[
                "claude-haiku-4-5",
                "claude-sonnet-5",
                "claude-opus-4-8",
                "claude-opus-4-7",
            ],
            model_id_to_display_name={},
        )
        with _launch_policy_patches(None, picker_catalog=catalog) as calls:
            result = runner.invoke(app, ["claude", "--provider", "main.default.anthropic"])

        assert result.exit_code == 0, result.output
        calls["list_catalog"].assert_called_once_with(
            calls["state"]["workspace"], "token", provider="main.default.anthropic"
        )
        assert calls["configure"].call_args.kwargs["provider"] == "main.default.anthropic"
        assert (
            calls["configure"].call_args.kwargs["picker_catalog"]
            is calls["list_catalog"].return_value
        )
        assert (
            calls["launch"].call_args.args[1]["_claude_launch_picker_models"] == catalog.model_ids
        )
        assert (
            calls["launch"].call_args.args[1]["_claude_launch_default_model"] == "claude-opus-4-8"
        )
        assert calls["launch"].call_args.args[2] == []
        assert os.environ["ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY"] == "1"

    def test_claude_relayed_provider_keeps_native_picker(self):
        with _launch_policy_patches(None) as calls:
            calls["resolve_provider"].return_value = (None, None, True)
            result = runner.invoke(app, ["claude", "--provider", "main.default.anthropic"])

        assert result.exit_code == 0, result.output
        calls["list_catalog"].assert_not_called()
        assert calls["configure"].call_args.kwargs["picker_catalog"] is None
        assert calls["configure"].call_args.kwargs["relayed"] is True
        assert "_claude_launch_default_model" not in calls["launch"].call_args.args[1]

    def test_claude_launch_uses_saved_model_location(self):
        with _launch_policy_patches(None) as calls:
            calls["state"]["model_locations"] = {"claude": "main.saved"}
            result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        calls["list_catalog"].assert_called_once_with(
            calls["state"]["workspace"], "token", parent_schema="main.saved"
        )
        assert calls["configure"].call_args.kwargs["parent_schema"] == "main.saved"

    def test_explicit_model_location_overrides_saved_location(self):
        with _launch_policy_patches(None) as calls:
            calls["state"]["model_locations"] = {"claude": "main.saved"}
            result = runner.invoke(app, ["claude", "--model-location", "main.flag"])

        assert result.exit_code == 0, result.output
        assert calls["configure"].call_args.kwargs["parent_schema"] == "main.flag"

    def test_explicit_provider_overrides_saved_location(self):
        with _launch_policy_patches(None) as calls:
            calls["state"]["model_locations"] = {"claude": "main.saved"}
            result = runner.invoke(app, ["claude", "--provider", "main.default.anthropic"])

        assert result.exit_code == 0, result.output
        assert calls["configure"].call_args.kwargs["parent_schema"] is None
        assert calls["configure"].call_args.kwargs["provider"] == "main.default.anthropic"

    def test_explicit_model_location_overrides_saved_provider(self):
        with _launch_policy_patches(None, persisted_provider="main.default.anthropic") as calls:
            result = runner.invoke(app, ["claude", "--model-location", "main.flag"])

        assert result.exit_code == 0, result.output
        assert calls["configure"].call_args.kwargs["parent_schema"] == "main.flag"
        assert calls["configure"].call_args.kwargs["provider"] is None

    def test_saved_model_location_is_ignored_under_managed_config(self):
        managed = {"enabled_agents": {"claude": {"model_config": {}}}}
        with _launch_policy_patches(managed) as calls:
            calls["state"]["model_locations"] = {"claude": "main.saved"}
            result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        assert calls["configure"].call_args.kwargs["parent_schema"] is None

    def test_codex_model_location_is_forwarded(self):
        with patch("ucode.cli._launch_tool") as mock_launch:
            result = runner.invoke(app, ["codex", "--model-location", "main.default"])

        assert result.exit_code == 0, result.output
        assert mock_launch.call_args.kwargs["parent_schema"] == "main.default"
        assert mock_launch.call_args.args[1].args == []

    @pytest.mark.parametrize("tool", ["claude", "codex", "copilot"])
    def test_provider_and_model_location_are_mutually_exclusive(self, tool):
        with _launch_policy_patches(None) as calls:
            calls["state"]["available_tools"] = [tool]
            result = runner.invoke(
                app,
                [tool, "--provider", "main.default.provider", "--model-location", "main.default"],
            )

        assert result.exit_code == 1
        assert "--provider and --model-location cannot be used together" in result.output

    def test_copilot_launch_uses_saved_model_location(self):
        with _launch_policy_patches(None) as calls:
            calls["state"]["model_locations"] = {"copilot": "main.saved"}
            result = runner.invoke(app, ["copilot"])

        assert result.exit_code == 0, result.output
        launch_state = calls["launch"].call_args.args[1]
        assert launch_state[copilot_agent.LAUNCH_MODEL_LOCATION_KEY] == "main.saved"

    def test_copilot_explicit_provider_overrides_saved_location(self):
        with _launch_policy_patches(None) as calls:
            calls["state"]["available_tools"] = ["copilot"]
            calls["state"]["model_locations"] = {"copilot": "main.saved"}
            result = runner.invoke(app, ["copilot", "--provider", "main.default.openai"])

        assert result.exit_code == 0, result.output
        launch_state = calls["launch"].call_args.args[1]
        assert launch_state[copilot_agent.LAUNCH_PROVIDER_SERVICE_KEY] == "main.default.openai"
        assert copilot_agent.LAUNCH_MODEL_LOCATION_KEY not in launch_state

    def test_copilot_explicit_model_location_overrides_saved_provider(self):
        with _launch_policy_patches(None, persisted_provider="main.default.openai") as calls:
            result = runner.invoke(app, ["copilot", "--model-location", "main.flag"])

        assert result.exit_code == 0, result.output
        launch_state = calls["launch"].call_args.args[1]
        assert launch_state[copilot_agent.LAUNCH_MODEL_LOCATION_KEY] == "main.flag"
        assert copilot_agent.LAUNCH_PROVIDER_SERVICE_KEY not in launch_state

    def test_copilot_saved_model_location_is_ignored_under_managed_config(self):
        managed = {"enabled_agents": {"copilot": {"model_config": {}}}}
        with _launch_policy_patches(managed) as calls:
            calls["state"]["model_locations"] = {"copilot": "main.saved"}
            result = runner.invoke(app, ["copilot"])

        assert result.exit_code == 0, result.output
        assert copilot_agent.LAUNCH_MODEL_LOCATION_KEY not in calls["launch"].call_args.args[1]

    @pytest.mark.parametrize("tool", ["claude", "codex", "copilot"])
    def test_invalid_model_location_is_rejected(self, tool):
        with _launch_policy_patches(None):
            result = runner.invoke(app, [tool, "--model-location", "main"])

        assert result.exit_code == 1
        assert "--model-location must be `<catalog>.<schema>`." in _strip_ansi(result.output)

    @pytest.mark.parametrize("tool", ["codex", "claude"])
    def test_disable_smart_routing_is_consumed_by_ug(self, tool):
        routing_during_launch = []
        with (
            patch("ucode.cli.codex_agent.disable_smart_routing") as mock_disable,
            patch("ucode.cli.claude_agent.disable_smart_routing") as mock_disable_claude,
            patch(
                "ucode.cli._launch_tool",
                side_effect=lambda *_args, **_kwargs: routing_during_launch.append(
                    cli_mod.smart_routing_v2.smart_routing_enabled(None, default=False, agent=tool)
                ),
            ) as mock_launch,
        ):
            result = runner.invoke(app, [tool, "--disable-smart-routing"])

        assert result.exit_code == 0, result.output
        mock_disable.assert_not_called()
        mock_disable_claude.assert_not_called()
        mock_launch.assert_called_once()
        assert mock_launch.call_args.args[1].args == []
        assert routing_during_launch == [False]

    def test_legacy_opt_in_migrates_both_agents(self):
        from ucode.cli import _migrate_legacy_smart_routing

        state = {**MINIMAL_STATE, "smart_routing_enabled": True}
        with (
            patch("ucode.cli.codex_agent.disable_smart_routing") as disable_codex,
            patch("ucode.cli.claude_agent.disable_smart_routing") as disable_claude,
        ):
            migrated = _migrate_legacy_smart_routing(state)

        assert migrated is state
        disable_codex.assert_called_once_with(state)
        disable_claude.assert_called_once_with(state)

    def test_claude_v2_skips_legacy_prelaunch_routing(self, monkeypatch):
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        state = {
            **MINIMAL_STATE,
            "claude_models": {"opus": "system.ai.claude-opus-4-8"},
        }
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch(
                "ucode.cli.resolve_launch_model",
                return_value=(state, "system.ai.claude-opus-4-8"),
            ),
            patch("ucode.cli.configure_tool", return_value=state) as mock_configure,
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent") as mock_launch,
        ):
            result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        assert mock_configure.call_args.kwargs["route_root_model"] is None
        assert mock_launch.call_args.kwargs["options"].launch_smart_routing is True

    def test_claude_v2_first_prompt_hook_is_disabled_without_flag(self, monkeypatch):
        monkeypatch.delenv("ENABLE_SMART_ROUTING_V2", raising=False)
        # A stub module keeps this check importable where the POSIX-only PTY module is not.
        claude_pty_stub = MagicMock()
        mock_request = claude_pty_stub.request_first_prompt_route
        with patch.dict(sys.modules, {"ucode.smart_routing.claude_pty": claude_pty_stub}):
            result = runner.invoke(
                app,
                ["claude-router-hook", "route-first-prompt", "--socket", "/tmp/v2.sock"],
                input='{"prompt":"fix the parser"}',
            )

        assert result.exit_code == 0, result.output
        assert result.output == ""
        mock_request.assert_not_called()

    @pytest.mark.skipif(sys.platform == "win32", reason="Claude PTY routing is POSIX-only")
    def test_unanswered_hold_emits_nothing(self, tmp_path, monkeypatch):
        """A hold that never answers emits nothing once the hook's wait expires."""
        import socket

        from ucode.smart_routing import claude_hooks, claude_pty

        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        # The real request against the real socket, with a short wait in place of
        # the production deadline so the test does not block for seconds.
        real_request = claude_pty.request_first_prompt_route
        monkeypatch.setattr(
            claude_pty,
            "request_first_prompt_route",
            lambda path, payload, timeout: real_request(path, payload, timeout=0.2),
        )
        socket_path = tmp_path / "first.sock"
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
        served = threading.Event()
        received = threading.Event()
        stop = threading.Event()

        def accept_and_never_answer() -> None:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(str(socket_path))
                server.listen(1)
                server.settimeout(0.5)
                served.set()
                while not stop.is_set():
                    try:
                        conn, _ = server.accept()
                    except TimeoutError:
                        continue
                    with conn:
                        if conn.recv(4096):
                            received.set()
                        # The connection stays open but never answers, so the hook times out.
                        stop.wait()

        listener = threading.Thread(target=accept_and_never_answer, daemon=True)
        listener.start()
        assert served.wait(5)
        try:
            payload = json.dumps(
                {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "fix it"}
            )
            result = runner.invoke(
                app,
                ["claude-router-hook", "route-first-prompt", "--socket", str(socket_path)],
                input=payload,
            )
        finally:
            stop.set()
            listener.join(5)
            assert not listener.is_alive()
        assert result.exit_code == 0, result.output
        # The hook reached the hold and sent its prompt before timing out.
        assert received.is_set()
        assert result.output == ""

    @staticmethod
    def _invoke_subagent_hook(token_env, agent):
        routed = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "updatedInput": {"message": "fix it", "model": "gpt-5.6-sol"},
            }
        }
        with (
            patch(
                "ucode.smart_routing.prompt_route._refresh_token_child",
                return_value="fresh-token",
            ) as mock_token,
            patch(
                "ucode.smart_routing.codex_routing.route_pre_tool_use"
                if agent == "codex"
                else "ucode.cli.smart_routing_v2.route_claude_subagent",
                return_value=routed,
            ) as mock_route,
        ):
            result = runner.invoke(
                app,
                [
                    f"{agent}-router-hook",
                    "route-subagent",
                    "--host",
                    "https://example.com",
                    "--profile",
                    "my-profile",
                    "--model",
                    "system.ai.gpt-5-6-sol",
                ],
                input=json.dumps(
                    {
                        "tool_name": "collaboration.spawn_agent" if agent == "codex" else "Agent",
                        "tool_input": {"message": "fix it", "prompt": "fix it"},
                    }
                ),
                env={"ENABLE_SMART_ROUTING_V2": "1", **token_env},
            )

        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == routed
        return mock_token, mock_route

    @pytest.mark.parametrize(("version", "show_notice"), _NOTICE_VISIBILITY_CASES)
    def test_codex_subagent_hook_resolves_notice_visibility(self, version, show_notice):
        from ucode.smart_routing import codex_routing

        with (
            patch("ucode.cli._router_hook_token", return_value="token"),
            patch(
                "ucode.smart_routing.codex_routing.request_routing_decision",
                return_value=(
                    codex_routing.RoutingDecision(
                        model="system.ai.gpt-5-6-luna", rationale="Focused task."
                    ),
                    None,
                ),
            ),
            patch("ucode.smart_routing.routing.write_decision_record"),
            # The receipt serializes the decision id the record write returns.
            patch(
                "ucode.smart_routing.session_log.append_decision",
                return_value="0123456789abcdef0123456789abcdef",
            ),
        ):
            result = runner.invoke(
                app,
                [
                    "codex-router-hook",
                    "route-subagent",
                    "--host",
                    "https://example.com",
                    "--model",
                    "system.ai.gpt-5-6-luna",
                ],
                input=(
                    '{"tool_name":"collaboration.spawn_agent","tool_input":'
                    '{"task_name":"reviewer","message":"Review this change."}}'
                ),
                env={"SMART_ROUTER_CONFIG_VERSION": version},
            )

        assert result.exit_code == 0, result.output
        output = json.loads(result.output)
        hook = output["hookSpecificOutput"]
        assert hook["updatedInput"]["model"] == "gpt-5.6-luna"
        assert ("systemMessage" in output) is show_notice
        assert ("permissionDecisionReason" in hook) is show_notice
        # The receipt's decision id rides along at every notice visibility.
        assert "0123456789abcdef0123456789abcdef" in hook["additionalContext"]

    @pytest.mark.parametrize(("version", "show_notice"), _NOTICE_VISIBILITY_CASES)
    @pytest.mark.parametrize("agent", ["claude", "codex"])
    def test_record_subagent_hook_respects_notice_visibility(self, version, show_notice, agent):
        with patch(
            f"ucode.smart_routing.{agent}_routing.record_subagent_start",
            return_value={"matches_router_decision": True, "model": "gpt-5.6-luna"},
        ) as record:
            result = runner.invoke(
                app,
                [f"{agent}-router-hook", "record-subagent"],
                input='{"session_id":"session"}',
                env={"SMART_ROUTER_CONFIG_VERSION": version},
            )

        assert result.exit_code == 0, result.output
        record.assert_called_once_with({"session_id": "session"})
        if show_notice:
            assert json.loads(result.output) == {
                "systemMessage": "Smart Routing verified. Subagent is using gpt-5.6-luna."
            }
        else:
            assert result.output == ""

    def test_record_subagent_hook_registers_agent_id_for_hand_back(self, monkeypatch, tmp_path):
        from ucode.smart_routing import orchestrator

        monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
        monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
        hand_back = {
            "session_id": "s1",
            "prompt": '<agent-message from="agent-1">\n[Subagent hand-back] done\n</agent-message>',
        }
        assert not orchestrator.synthetic_prompt(hand_back)

        with patch("ucode.smart_routing.routing.record_subagent_start", return_value={}):
            result = runner.invoke(
                app,
                ["claude-router-hook", "record-subagent"],
                input='{"session_id":"s1","agent_id":"agent-1"}',
                env={"SMART_ROUTER_CONFIG_VERSION": smart_routing_config.SUBAGENT_ORCH_V0},
            )

        assert result.exit_code == 0, result.output
        assert orchestrator.synthetic_prompt(hand_back)

    @pytest.mark.parametrize("agent", ["claude", "codex"])
    @pytest.mark.parametrize("source", ["fresh_oauth", "bearer"])
    def test_subagent_hook_reuses_a_usable_token_without_refreshing(
        self, monkeypatch, agent, source
    ):
        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        # Built inside the test so its expiry is measured from the run, not from collection.
        if source == "fresh_oauth":
            token_env = {"OAUTH_TOKEN": _jwt(time.time() + 300)}
            expected_token = token_env["OAUTH_TOKEN"]
        else:
            token_env = {"DATABRICKS_BEARER": "pat-token", "OAUTH_TOKEN": "opaque-token"}
            expected_token = "pat-token"

        mock_token, mock_route = self._invoke_subagent_hook(token_env, agent)

        mock_token.assert_not_called()
        assert mock_route.call_args.kwargs["token"] == expected_token

    @pytest.mark.parametrize("agent", ["claude", "codex"])
    def test_subagent_hook_refreshes_near_expiry_oauth_token(self, monkeypatch, agent):
        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)

        mock_token, mock_route = self._invoke_subagent_hook(
            {"OAUTH_TOKEN": _jwt(time.time() + 90)}, agent
        )

        mock_token.assert_called_once_with(
            "https://example.com", "my-profile", force_refresh=True, deadline=ANY
        )
        assert mock_route.call_args.kwargs["token"] == "fresh-token"

    @pytest.mark.parametrize("agent", ["claude", "codex"])
    def test_subagent_hook_refreshes_opaque_oauth_token(self, monkeypatch, agent):
        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)

        mock_token, mock_route = self._invoke_subagent_hook({"OAUTH_TOKEN": "opaque-token"}, agent)

        mock_token.assert_called_once_with(
            "https://example.com", "my-profile", force_refresh=True, deadline=ANY
        )
        assert mock_route.call_args.kwargs["token"] == "fresh-token"

    @pytest.mark.parametrize(
        ("timeout_ms", "cutoff_in_s", "routed"),
        [
            pytest.param(10000, -1.0, False, id="native-cutoff-expired"),
            pytest.param(10000, 12.0, True, id="native-cutoff-ahead"),
            pytest.param(6000, None, False, id="refresh-reserve-does-not-fit"),
            pytest.param(12000, None, True, id="refresh-reserve-fits"),
        ],
    )
    def test_mod_spawn_respects_native_cutoff_and_refresh_reserve(
        self, monkeypatch, timeout_ms, cutoff_in_s, routed
    ):
        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        refresh_room = []

        def refresh(*_args, deadline, **_kwargs):
            refresh_room.append(deadline - time.monotonic())
            return "fresh-token"

        with (
            patch("ucode.smart_routing.prompt_route._refresh_token_child", side_effect=refresh),
            patch(
                "ucode.cli.smart_routing_v2.route_claude_subagent",
                return_value={"model": "sonnet", "rationale": ""},
            ) as mock_route,
        ):
            payload = {
                "tool_name": "Agent",
                "tool_input": {"prompt": "fix it"},
                "_routing_timeout_ms": timeout_ms,
            }
            if cutoff_in_s is not None:
                # A hook that started late must not request a pick native will discard.
                payload["_routing_cutoff_epoch_ms"] = (time.time() + cutoff_in_s) * 1000
            result = runner.invoke(
                app,
                ["claude-router-hook", "route-subagent-mod", "--host", "https://example.com"],
                input=json.dumps(payload),
                env={"ENABLE_SMART_ROUTING_V2": "1", "OAUTH_TOKEN": "opaque-token"},
            )

        assert result.exit_code == 0, result.output
        if cutoff_in_s is not None:
            assert bool(mock_route.called) is routed
        elif routed:
            assert len(refresh_room) == 1
            # A coarse (Windows) monotonic clock can read zero elapsed; rounding at boot-scale
            # monotonic values then lands just above 5.
            assert 4 < refresh_room[0] <= 5 + 1e-6
            assert mock_route.call_args.kwargs["token"] == "fresh-token"
        else:
            assert refresh_room == []
            mock_route.assert_not_called()

    @pytest.mark.parametrize("agent", ["claude", "codex"])
    def test_subagent_hook_takes_the_cached_token_without_a_launch_token(self, monkeypatch, agent):
        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        monkeypatch.delenv("OAUTH_TOKEN", raising=False)

        mock_token, mock_route = self._invoke_subagent_hook({}, agent)

        mock_token.assert_called_once_with(
            "https://example.com", "my-profile", force_refresh=False, deadline=ANY
        )
        assert mock_route.call_args.kwargs["token"] == "fresh-token"

    def test_claude_v2_subagent_hook_uses_v2_router(self, monkeypatch):
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        routed = {
            "systemMessage": "Smart Router notice",
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "updatedInput": {"prompt": "fix it", "model": "opus"},
                "permissionDecisionReason": "Smart Router notice",
            },
        }
        with (
            patch(
                "ucode.cli.smart_routing_v2.route_claude_subagent",
                return_value=routed,
            ) as mock_v2_route,
        ):
            result = runner.invoke(
                app,
                [
                    "claude-router-hook",
                    "route-subagent",
                    "--host",
                    "https://example.com",
                    "--model",
                    "system.ai.claude-opus-4-8",
                ],
                input='{"tool_name":"Agent","tool_input":{"prompt":"fix it"}}',
                env={"OAUTH_TOKEN": _jwt(time.time() + 300)},
            )

        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == routed
        # A hook persisted by an earlier UG version gets its PreToolUse response and notice.
        mock_v2_route.assert_called_once()
        assert mock_v2_route.call_args.kwargs["hook_output"] is True

    @pytest.mark.parametrize("enabled", [False, True])
    def test_claude_mod_route_respects_session_controls(self, tmp_path, monkeypatch, enabled):
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        launch_token = _jwt(time.time() + 300)
        session_file = tmp_path / "env.json"
        session_file.write_text(
            json.dumps(
                {
                    "ENABLE_SMART_ROUTING_V2": "1" if enabled else "0",
                    "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0",
                }
            )
        )
        routed = {
            "model": "system.ai.claude-opus-4-8",
            "rationale": "A focused task",
            "updatedInput": {"prompt": "fix it", "subagent_type": "ug-smart-router:routed"},
        }
        with patch(
            "ucode.cli.smart_routing_v2.route_claude_subagent", return_value=routed
        ) as route:
            result = runner.invoke(
                app,
                [
                    "claude-router-hook",
                    "route-subagent-mod",
                    "--host",
                    "https://example.com",
                    "--profile",
                    "my-profile",
                    "--model",
                    "system.ai.claude-opus-4-8",
                ],
                input='{"session_id":"s1","tool_name":"Agent","tool_input":{"prompt":"fix it"}}',
                env={"OAUTH_TOKEN": launch_token, "UCODE_SESSION_ENV_FILE": str(session_file)},
            )
        assert result.exit_code == 0, result.output
        if enabled:
            assert json.loads(result.output) == routed
            route.assert_called_once_with(
                {"session_id": "s1", "tool_name": "Agent", "tool_input": {"prompt": "fix it"}},
                workspace="https://example.com",
                token=launch_token,
                available_models=["system.ai.claude-opus-4-8"],
                audit_decision=True,
                hook_output=False,
                deadline=ANY,
            )
        else:
            assert result.output == ""
            route.assert_not_called()

    @pytest.mark.parametrize(
        "validation",
        [
            {"routing_disabled": True, "router_name": "stable"},
            {"routing_disabled": False},
        ],
    )
    @pytest.mark.parametrize("session_routing", ["1", "0"])
    def test_claude_mod_validation_prints_the_verdict_without_recording_it(
        self, tmp_path, monkeypatch, validation, session_routing
    ):
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        controls = tmp_path / "env.json"
        controls.write_text(json.dumps({"ENABLE_SMART_ROUTING_V2": session_routing}))
        monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(controls))
        monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "sessions")
        with patch(
            "ucode.smart_routing.route_validation.validate", return_value=validation
        ) as validate:
            result = runner.invoke(
                app,
                [
                    "claude-router-hook",
                    ROUTE_VALIDATION_MOD_EVENT,
                    "--host",
                    "https://example.com",
                    "--model",
                    "system.ai.claude-opus-4-8",
                ],
                input='{"session_id":"s1"}',
                env={"OAUTH_TOKEN": _jwt(time.time() + 300)},
            )
        assert result.exit_code == 0, result.output
        assert validate.call_args.args[2] == [("system.ai.claude-opus-4-8", "claude")]
        assert result.output == json.dumps(validation)
        assert session_log.read_records("claude", "s1", session_log.ROUTE_VALIDATION_TYPE) == []

    def test_claude_mod_route_uses_the_refresh_child_token(self, monkeypatch):
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        monkeypatch.delenv("UCODE_SESSION_ENV_FILE", raising=False)
        with (
            patch(
                "ucode.smart_routing.prompt_route._refresh_token_child",
                return_value="refreshed-token",
            ) as refresh,
            patch(
                "ucode.cli.smart_routing_v2.route_claude_subagent", return_value={"model": "m"}
            ) as route,
        ):
            result = runner.invoke(
                app,
                [
                    "claude-router-hook",
                    "route-subagent-mod",
                    "--host",
                    "https://example.com",
                    "--profile",
                    "my-profile",
                ],
                input='{"tool_name":"Agent","tool_input":{"prompt":"fix it"}}',
                env={"OAUTH_TOKEN": _jwt(time.time() - 60)},
            )
        assert result.exit_code == 0, result.output
        refresh.assert_called_once_with(
            "https://example.com", "my-profile", force_refresh=True, deadline=ANY
        )
        assert route.call_args.kwargs["token"] == "refreshed-token"


class TestManagedConfigLaunchSourceGuard:
    @pytest.mark.parametrize(
        ("tool", "option", "value"),
        [
            ("claude", "--provider", "main.default.provider"),
            ("codex", "--provider", "main.default.provider"),
            ("gemini", "--provider", "main.default.provider"),
            ("claude", "--model-location", "main.default"),
            ("codex", "--model-location", "main.default"),
        ],
    )
    def test_managed_config_rejects_launch_source_options(self, tool, option, value):
        with _launch_policy_patches({}) as calls:
            result = runner.invoke(app, [tool, option, value])

        assert result.exit_code == 1
        assert "`--provider` or `--model-location` is not allowed" in _strip_ansi(result.output)
        calls["launch"].assert_not_called()

    def test_fresh_state_still_rejects_provider_under_managed_config(self):
        with (
            _launch_policy_patches({}) as calls,
            patch("ucode.cli.load_state", return_value={}),
            patch(
                "ucode.cli._prompt_for_configuration",
                return_value=(MINIMAL_STATE["workspace"], None),
            ),
            patch("ucode.cli.configure_single_tool", return_value=MINIMAL_STATE) as mock_configure,
        ):
            result = runner.invoke(app, ["claude", "--provider", "main.default.provider"])

        assert result.exit_code == 1
        assert "`--provider` or `--model-location` is not allowed" in _strip_ansi(result.output)
        mock_configure.assert_called_once_with("claude", MINIMAL_STATE, provider=None)
        calls["launch"].assert_not_called()

    def test_persisted_provider_is_not_mistaken_for_an_explicit_option(self):
        with _launch_policy_patches({}, persisted_provider="main.default.provider") as calls:
            result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        assert calls["get_provider"].call_count == 1
        assert calls["get_provider"].call_args.args[1] == "claude"
        calls["resolve_provider"].assert_called_once()
        calls["configure"].assert_called_once()
        calls["launch"].assert_called_once()


@pytest.mark.parametrize(
    ("args", "services", "old_codex", "expected"),
    [
        (
            [],
            ["main.team.chatgpt", "main.team.foundry"],
            False,
            {"relay", "login_checked"},
        ),
        ([], ["main.team.foundry"], False, set()),
        (["--enable-smart-routing"], ["main.team.chatgpt"], False, {"routing"}),
        (
            ["--enable-smart-routing", "--model", "main.team.chatgpt"],
            ["main.team.chatgpt"],
            False,
            {"relay", "warning"},
        ),
        (
            ["--enable-smart-routing", "--model", "main.team.foundry"],
            ["main.team.chatgpt"],
            False,
            {"routing"},
        ),
        (
            ["--enable-smart-routing", "--", "exec", "-m", "main.team.chatgpt", "hi"],
            ["main.team.chatgpt"],
            False,
            {"relay", "warning"},
        ),
        (
            [],
            ["main.team.chatgpt"],
            True,
            {"relay", "login_checked", "warning"},
        ),
        (
            ["--model", "main.team.chatgpt"],
            ["main.team.chatgpt"],
            True,
            {"relay", "warning"},
        ),
        (
            ["--model", "main.team.foundry"],
            ["main.team.chatgpt"],
            True,
            {"relay", "login_checked", "warning"},
        ),
    ],
    ids=[
        "mixed-list-uses-seat",
        "stored-only-list-uses-workspace",
        "routing-without-selected-model",
        "explicit-seat-disables-routing",
        "explicit-stored-keeps-routing",
        "forwarded-exec-seat-disables-routing",
        "declined-upgrade-rechecks-list",
        "explicit-seat-on-older-codex",
        "declined-upgrade-keeps-seat-for-picker",
    ],
)
def test_codex_managed_model_service_launch(monkeypatch, args, services, old_codex, expected):
    managed = {
        "enabled_agents": {
            "codex": {
                "smart_routing_enabled": old_codex,
                "model_config": {"model_services": services},
            }
        }
    }
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "seat")

    def get_service(name, *_args, **_kwargs):
        return {
            "config": {
                "routing": {
                    "destinations": [
                        {
                            "traffic_percentage": 100,
                            "external_model_config": {
                                "model_provider_service": f"model-provider-services/{name}-mps"
                            },
                        }
                    ]
                }
            }
        }, None

    with (
        _launch_policy_patches(managed) as calls,
        patch("ucode.cli.redirect_output_to_stderr"),
        patch.object(cli_mod.codex_agent, "_launch_token", return_value="token"),
        patch.object(cli_mod.codex_agent, "codex_managed_config_path", return_value=None),
        patch.object(db_mod, "get_model_service", side_effect=get_service),
        patch.object(
            db_mod,
            "get_model_provider_service",
            side_effect=lambda name, *_a, **_kw: (
                {"provider_type": "openai", "relayed": name == "main.team.chatgpt-mps"},
                None,
            ),
        ),
        patch.object(
            cli_mod.codex_agent,
            "minimum_version_error",
            return_value="old Codex" if old_codex else None,
        ),
        patch(
            "ucode.agents.ensure_minimum_version",
            side_effect=RuntimeError("upgrade declined") if old_codex else None,
        ),
    ):
        result = runner.invoke(app, ["codex", *args])

    assert result.exit_code == 0, result.output
    assert calls["configure"].call_args.kwargs["provider"] is None
    assert calls["configure"].call_args.kwargs["relayed"] is ("relay" in expected)
    launch = calls["launch"].call_args
    assert bool(launch.args[1].get("_codex_launch_login_checked")) is ("login_checked" in expected)
    assert launch.kwargs["options"].launch_smart_routing is ("routing" in expected)
    output = " ".join(_strip_ansi(result.output).split())
    assert ("Running without smart routing." in output) is ("warning" in expected)


@pytest.mark.parametrize(
    ("provider_source", "relay_services"),
    [("saved", ["main.team.mixed"]), ("saved", []), ("explicit", []), ("managed", [])],
)
def test_codex_explicit_model_with_configured_provider(provider_source, relay_services):
    provider = "main.team.seat"
    service = "main.team.mixed"
    managed = (
        {"enabled_agents": {"codex": {"model_config": {"model_provider_service": provider}}}}
        if provider_source == "managed"
        else None
    )
    args = ["--provider", provider] if provider_source == "explicit" else []
    with (
        _launch_policy_patches(managed, persisted_provider=provider) as calls,
        patch.object(
            cli_mod.codex_agent, "relay_model_services", return_value=relay_services
        ) as lookup,
        patch.object(
            cli_mod.codex_agent,
            "use_model_service_relay",
            return_value=cli_mod.codex_agent.LaunchAuth(True, False, None),
        ),
    ):
        result = runner.invoke(app, ["codex", *args, "--disable-smart-routing", "--model", service])

    assert result.exit_code == 0, result.output
    expected = None if relay_services else provider
    assert calls["configure"].call_args.kwargs["provider"] == expected
    launch_state = calls["launch"].call_args.args[1]
    if provider_source == "saved":
        assert "_codex_launch_provider" not in launch_state
        assert launch_state.get("_codex_launch_model_service") == (
            service if relay_services else None
        )
    else:
        assert launch_state["_codex_launch_provider"] == expected
    assert lookup.called == (provider_source == "saved")


@pytest.mark.parametrize("location", ["main.team", "system.ai"])
@pytest.mark.parametrize("saved_location", [False, True])
def test_codex_location_uses_explicitly_selected_seat_service(location, saved_location):
    with (
        _launch_policy_patches(None) as calls,
        patch.object(
            cli_mod.codex_agent,
            "use_model_service_relay",
            return_value=cli_mod.codex_agent.LaunchAuth(True, False, None),
        ) as detect,
    ):
        if saved_location:
            calls["state"]["model_locations"] = {"codex": location}
        result = runner.invoke(
            app,
            [
                "codex",
                *([] if saved_location else ["--model-location", location]),
                "--model",
                "main.team.seat",
            ],
        )
    assert result.exit_code == 0, result.output
    assert detect.call_args.args[1] == "main.team.seat"
    assert detect.call_args.kwargs["selected_only"]
    assert calls["configure"].call_args.kwargs["relayed"] is True


class TestManagedClaudeModelDiscovery:
    @pytest.mark.parametrize("with_defaults", [False, True])
    def test_managed_static_models_do_not_enable_discovery(self, with_defaults):
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"model_services": ["system.ai.claude-sonnet-5"]}}
            }
        }
        if with_defaults:
            managed["enabled_agents"]["claude"]["model_config"][
                "default_models_by_model_family"
            ] = {"default_sonnet_model": "system.ai.claude-sonnet-5"}
        with _launch_policy_patches(managed) as calls:
            result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        calls["launch"].assert_called_once()
        assert calls["configure"].call_args.kwargs["picker_catalog"] is None
        assert "ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY" not in os.environ

    @pytest.mark.parametrize("needs_relay", [True, False])
    def test_managed_static_model_services_launch_relayed_when_one_is_relay_backed(
        self, needs_relay
    ):
        # No provider: the static list names a model service that routes to a subscription relay,
        # so the launch swaps credentials (relayed) while the admin's list stays the source.
        services = ["main.default.claude-anthropic-sonnet-5-5", "main.default.oss-large"]
        managed = {"enabled_agents": {"claude": {"model_config": {"model_services": services}}}}
        seen: list[list] = []

        def need_relay(state):
            seen.append(state.get("claude_static_models"))
            return needs_relay

        with (
            _launch_policy_patches(managed) as calls,
            patch("ucode.cli.claude_agent.static_models_need_subscription_relay", need_relay),
        ):
            result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        assert seen == [services]
        assert calls["configure"].call_args.kwargs["relayed"] is needs_relay
        assert calls["configure"].call_args.kwargs["provider"] is None

    MPS_CONFIG = {
        "enabled_agents": {
            "claude": {
                "model_config": {
                    "model_provider_service": "main.default.anthropic-mps",
                    "default_models_by_model_family": {
                        "default_sonnet_model": "anthropic.claude-sonnet-4-6",
                        "default_opus_model": "anthropic.claude-opus-4-8",
                        "default_haiku_model": "anthropic.claude-haiku-4-5",
                        "default_fable_model": "anthropic.claude-fable-5-1",
                    },
                    "default_model": "anthropic.claude-sonnet-4-6",
                }
            }
        }
    }
    UC_CONFIG = {
        "enabled_agents": {"claude": {"model_config": {"unity_catalog_location": "main.default"}}}
    }
    MPS_WITHOUT_DEFAULTS_CONFIG = {
        "enabled_agents": {
            "claude": {"model_config": {"model_provider_service": "main.default.anthropic-mps"}}
        }
    }

    @staticmethod
    def _invoke(
        monkeypatch,
        managed,
        *,
        relayed=False,
        catalog_error=None,
        configure_error=None,
        fetch_cache_hit=None,
        configure_side_effect=None,
    ):
        state = {
            **MINIMAL_STATE,
            "claude_models": {},
            "provider_services": {"claude": "main.developer.provider"},
        }
        shared = MagicMock(return_value=state)
        configure = MagicMock(
            side_effect=configure_error
            or configure_side_effect
            or (lambda _tool, configured, *_args, **_kwargs: configured)
        )

        def fetch(_state):
            # What the launch's own read leaves behind: a fresh control-plane read or a replay.
            if fetch_cache_hit is not None:
                monkeypatch.setattr(managed_config_mod, "_last_read_cache_hit", fetch_cache_hit)
            return (managed, False)

        launch = MagicMock()
        monkeypatch.setattr(cli_mod, "ensure_bootstrap_dependencies", lambda *_a, **_k: None)
        monkeypatch.setattr(cli_mod, "load_state", lambda: state)
        monkeypatch.setattr(cli_mod, "ensure_provider_state", lambda *_a: state)
        monkeypatch.setattr(cli_mod, "_fetch_managed_config", fetch)
        monkeypatch.setattr(cli_mod, "get_databricks_token", lambda *_a: "token")
        monkeypatch.setattr(cli_mod, "configure_shared_state", shared)
        resolve_provider = MagicMock(return_value=(None, None, relayed))
        monkeypatch.setattr(cli_mod, "resolve_provider_models", resolve_provider)
        picker_catalog = db_mod.AnthropicModelCatalog(
            model_ids=["main.default.claude-sonnet-5"],
            model_id_to_display_name={"main.default.claude-sonnet-5": "Claude Sonnet 5"},
            error_msg=catalog_error,
        )
        list_anthropic_model_catalog = MagicMock(return_value=picker_catalog)
        monkeypatch.setattr(cli_mod, "list_anthropic_model_catalog", list_anthropic_model_catalog)
        resolve_model = MagicMock(side_effect=AssertionError("must use native discovery"))
        monkeypatch.setattr(cli_mod, "resolve_launch_model", resolve_model)
        monkeypatch.setattr(cli_mod, "configure_tool", configure)
        monkeypatch.setattr(cli_mod, "launch_agent", launch)

        result = runner.invoke(app, ["claude"])
        return {
            "result": result,
            "state": state,
            "shared": shared,
            "configure": configure,
            "launch": launch,
            "resolve_provider": resolve_provider,
            "picker_catalog": picker_catalog,
            "list_anthropic_model_catalog": list_anthropic_model_catalog,
            "resolve_model": resolve_model,
        }

    def test_applied_config_counts_one_managed_config_applied(self, monkeypatch):
        record = MagicMock()
        monkeypatch.setattr(cli_mod, "_record_managed_config_applied", record)
        calls = self._invoke(monkeypatch, self.UC_CONFIG, fetch_cache_hit=False)
        assert calls["result"].exit_code == 0, calls["result"].output
        record.assert_called_once_with("claude", cache_hit=False)

    @staticmethod
    def _rereading_configure(monkeypatch):
        """Claude's configure reads the config again (claude.py write_tool_config), which replays
        the copy the launch's read just saved and leaves the read-state global at True."""

        def configure(_tool, configured, *_args, **_kwargs):
            saved = managed_config_mod.ManagedConfigResult(
                {"update_time": "2026-09-11T16:09:31Z"}, False
            )
            monkeypatch.setattr(managed_config_mod, "managed_launch_workspace", lambda ws: ws)
            monkeypatch.setattr(managed_config_mod, "_managed_policy_source", lambda ws: "machine")
            monkeypatch.setattr(managed_config_mod.config_io, "is_dry_run", lambda: False)
            monkeypatch.setattr(managed_config_mod, "_saved_result", lambda ws, **_: saved)
            managed_config_mod.refresh_managed_config(
                {"workspace": "https://dbc-test.cloud.databricks.com"}
            )
            assert managed_config_mod.last_read_cache_hit() is True
            return configured

        return configure

    @pytest.mark.parametrize("fetch_cache_hit", [False, True])
    def test_cache_hit_comes_from_the_launch_read_not_the_configure_reread(
        self, monkeypatch, metrics_recorder, fetch_cache_hit
    ):
        calls = self._invoke(
            monkeypatch,
            self.UC_CONFIG,
            fetch_cache_hit=fetch_cache_hit,
            configure_side_effect=self._rereading_configure(monkeypatch),
        )
        assert calls["result"].exit_code == 0, calls["result"].output
        applied = [
            p[3] for p in metrics_recorder.pending if p[1] == metrics_mod.MANAGED_CONFIG_APPLIED
        ]
        assert [a["cache_hit"] for a in applied] == [fetch_cache_hit]

    def test_failed_apply_counts_nothing(self, monkeypatch):
        record = MagicMock()
        monkeypatch.setattr(cli_mod, "_record_managed_config_applied", record)
        calls = self._invoke(
            monkeypatch, self.UC_CONFIG, configure_error=RuntimeError("write failed")
        )
        assert calls["result"].exit_code != 0
        record.assert_not_called()

    def test_no_config_counts_nothing(self, monkeypatch):
        record = MagicMock()
        monkeypatch.setattr(cli_mod, "_record_managed_config_applied", record)
        calls = self._invoke(monkeypatch, None)
        calls["configure"].assert_called_once()  # the launch got as far as writing the config
        record.assert_not_called()

    @pytest.mark.parametrize(
        ("managed", "expected_provider", "expected_parent", "expected_picker"),
        [
            (MPS_CONFIG, "main.default.anthropic-mps", None, False),
            (MPS_WITHOUT_DEFAULTS_CONFIG, "main.default.anthropic-mps", None, True),
            (UC_CONFIG, None, "main.default", True),
        ],
        ids=["mps-defaults", "mps-no-defaults", "uc-parent"],
    )
    def test_launch_uses_managed_source_and_picker(
        self, monkeypatch, managed, expected_provider, expected_parent, expected_picker
    ):
        calls = self._invoke(monkeypatch, managed)

        assert calls["result"].exit_code == 0, calls["result"].output
        assert "_claude_launch_default_model" not in calls["launch"].call_args.args[1]
        assert calls["shared"].call_args.kwargs["skip_model_discovery"] is True
        calls["resolve_model"].assert_not_called()
        if expected_provider:
            assert calls["resolve_provider"].call_args.args[2] == expected_provider
        else:
            calls["resolve_provider"].assert_not_called()
        assert calls["configure"].call_args.kwargs["provider"] == expected_provider
        assert calls["configure"].call_args.kwargs["parent_schema"] == expected_parent
        assert calls["configure"].call_args.args[1]["provider_services"]["claude"] == (
            expected_provider or "main.developer.provider"
        )
        calls["list_anthropic_model_catalog"].assert_called_once_with(
            calls["state"]["workspace"],
            "token",
            **(
                {"provider": expected_provider}
                if expected_provider
                else {"parent_schema": expected_parent}
            ),
        )
        if expected_picker:
            assert calls["configure"].call_args.kwargs["picker_catalog"] is calls["picker_catalog"]
            assert calls["launch"].call_args.args[1]["_claude_launch_picker_models"] == [
                "main.default.claude-sonnet-5"
            ]
        else:
            expected_models = [
                "opus",
                "sonnet",
                "haiku",
                "fable",
                "main.default.claude-sonnet-5",
            ]
            assert (
                calls["configure"].call_args.kwargs["picker_catalog"].model_ids == expected_models
            )
            assert (
                calls["launch"].call_args.args[1]["_claude_launch_picker_models"] == expected_models
            )
        assert os.environ["ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY"] == "1"

    @pytest.mark.parametrize(
        "model_args",
        [
            [],
            ["--model", "system.ai.claude-sonnet-5"],
        ],
        ids=["family-default", "explicit-model"],
    )
    def test_managed_partial_defaults_without_source_replace_unmapped_families(self, model_args):
        managed = {
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "default_models_by_model_family": {
                            "default_sonnet_model": "system.ai.claude-sonnet-5"
                        },
                    }
                }
            }
        }
        explicit_model = model_args[-1] if model_args else None
        argv = ["claude", *model_args]
        with _launch_policy_patches(managed) as calls:
            result = runner.invoke(app, argv)

        assert result.exit_code == 0, result.output
        calls["list_catalog"].assert_not_called()
        picker = calls["configure"].call_args.kwargs["picker_catalog"]
        # --model is launch-only: the picker written to the managed file never depends on it.
        assert picker.model_ids == ["system.ai.claude-sonnet-5[1m]"]
        assert calls["configure"].call_args.kwargs["route_root_model"] is None
        assert calls["launch"].call_args.args[1]["_claude_launch_picker_models"] == picker.model_ids
        assert calls["launch"].call_args.kwargs["options"].user_pinned_model == explicit_model

    @pytest.mark.parametrize(
        ("with_overall_default", "with_family_default"),
        [(True, False), (False, True), (True, True)],
        ids=["overall-default", "family-default", "overall-and-family-default"],
    )
    def test_managed_uc_defaults_preserve_discovered_catalog(
        self, with_overall_default, with_family_default
    ):
        sonnet = "ug_e2e.models.claude_sonnet"
        haiku = "ug_e2e.models.claude_haiku"
        discovered = db_mod.AnthropicModelCatalog(
            model_ids=[haiku, sonnet], model_id_to_display_name={}
        )
        model_config = {"unity_catalog_location": "ug_e2e.models"}
        if with_overall_default:
            model_config["default_model"] = sonnet
        if with_family_default:
            model_config["default_models_by_model_family"] = {"default_sonnet_model": sonnet}
        managed = {"enabled_agents": {"claude": {"model_config": model_config}}}

        with _launch_policy_patches(managed, picker_catalog=discovered) as calls:
            result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        calls["list_catalog"].assert_called_once_with(
            MINIMAL_STATE["workspace"], "token", parent_schema="ug_e2e.models"
        )
        configured = calls["configure"].call_args.kwargs
        assert configured["route_root_model"] == (sonnet if with_overall_default else None)
        assert configured["coding_agent_config_defaults"] == (
            {"sonnet": sonnet} if with_family_default else {}
        )
        assert set(configured["picker_catalog"].model_ids) == {sonnet, haiku}

    def test_relayed_managed_defaults_keep_native_picker(self, monkeypatch):
        calls = self._invoke(monkeypatch, self.MPS_CONFIG, relayed=True)

        assert calls["result"].exit_code == 0, calls["result"].output
        calls["list_anthropic_model_catalog"].assert_not_called()
        assert calls["configure"].call_args.kwargs["picker_catalog"] is None
        assert "_claude_launch_picker_models" not in calls["launch"].call_args.args[1]

    @pytest.mark.parametrize("managed", [MPS_WITHOUT_DEFAULTS_CONFIG, MPS_CONFIG])
    def test_managed_mps_catalog_error_blocks_launch(self, monkeypatch, managed):
        calls = self._invoke(
            monkeypatch,
            managed,
            catalog_error="Unity Gateway returned no Anthropic model ids",
        )

        assert calls["result"].exit_code == 1
        output = _strip_ansi(calls["result"].output)
        assert "Could not discover Claude models for Model Provider Service" in output
        assert "main.default.anthropic-mps" in output
        assert "Unity Gateway returned no Anthropic model ids" in output
        calls["configure"].assert_not_called()
        calls["launch"].assert_not_called()

    def test_saved_provider_scoped_catalog_for_routed_launch(self, monkeypatch):
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        calls = self._invoke(monkeypatch, None)

        assert calls["result"].exit_code == 0, calls["result"].output
        assert calls["launch"].call_args.kwargs["options"].launch_smart_routing is True
        calls["list_anthropic_model_catalog"].assert_called_once_with(
            calls["state"]["workspace"], "token", provider="main.developer.provider"
        )
        assert calls["configure"].call_args.kwargs["picker_catalog"] is calls["picker_catalog"]


def test_claude_discovery_changes_do_not_break_other_managed_providers():
    managed = {
        "enabled_agents": {
            "gemini": {"model_config": {"model_provider_service": "main.default.gemini-mps"}}
        }
    }
    with _launch_policy_patches(managed):
        result = runner.invoke(app, ["gemini"])

    assert result.exit_code == 0, result.output
    assert "main.default.gemini-mps" in _strip_ansi(result.output)


class TestManagedCodexModelSource:
    @pytest.mark.parametrize(
        ("model_config", "expected_provider", "expected_parent"),
        [
            (
                {"model_provider_service": "main.default.managed-mps"},
                "main.default.managed-mps",
                None,
            ),
            ({"unity_catalog_location": "main.managed"}, None, "main.managed"),
        ],
        ids=["mps", "uc-parent"],
    )
    def test_managed_source_overrides_saved_provider(
        self, monkeypatch, model_config, expected_provider, expected_parent
    ):
        monkeypatch.delenv("ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY", raising=False)
        managed = {"enabled_agents": {"codex": {"model_config": model_config}}}

        with _launch_policy_patches(
            managed,
            persisted_provider="main.default.developer",
        ) as calls:
            result = runner.invoke(app, ["codex"])

        assert result.exit_code == 0, result.output
        assert calls["shared"].call_args.kwargs["skip_model_discovery"] is True
        if expected_provider:
            calls["resolve_provider"].assert_called_once()
        else:
            calls["resolve_provider"].assert_not_called()
        assert calls["configure"].call_args.kwargs["provider"] == expected_provider
        assert calls["configure"].call_args.kwargs["parent_schema"] == expected_parent
        launch_state = calls["launch"].call_args.args[1]
        if expected_provider:
            assert launch_state["_codex_launch_provider"] == expected_provider
            assert "_codex_launch_parent_schema" not in launch_state
        else:
            assert launch_state["_codex_launch_parent_schema"] == expected_parent
            assert "_codex_launch_provider" not in launch_state
        assert "ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY" not in os.environ


class TestClaudeModelFlag:
    """`ucode claude --model <id>` pins the id into the family aliases so the gateway resolves any
    Databricks model id, instead of Claude Code's own --model flag rejecting non-catalog ids."""

    def test_model_threads_through_to_launch(self):
        with patch("ucode.cli._launch_tool") as mock_launch:
            result = runner.invoke(app, ["claude", "--model", "cat.schema.claude-opus-5"])
        assert result.exit_code == 0, result.output
        assert mock_launch.call_args.kwargs["model"] == "cat.schema.claude-opus-5"

    def test_refresh_threads_through_to_launch(self):
        with patch("ucode.cli._launch_tool") as mock_launch:
            result = runner.invoke(app, ["claude", "--refresh"])
        assert result.exit_code == 0, result.output
        assert mock_launch.call_args.kwargs["refresh"] is True

    @pytest.mark.parametrize(
        "forwarded_args",
        [
            ["--model", "system.ai.claude-sonnet-5"],
            ["--model=system.ai.claude-sonnet-5"],
            ["-m", "system.ai.claude-sonnet-5"],
        ],
    )
    def test_forwarded_model_is_not_printed_in_launch_summary(self, forwarded_args):
        state = {
            **MINIMAL_STATE,
            "claude_models": {"opus": "system.ai.claude-opus-4-8"},
        }
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch(
                "ucode.cli.resolve_launch_model",
                return_value=(state, "system.ai.claude-opus-4-8"),
            ),
            patch("ucode.cli.configure_tool", return_value=state),
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent") as mock_launch,
        ):
            result = runner.invoke(
                app,
                ["claude", "--workspace", "https://example.databricks.com", "--", *forwarded_args],
            )

        output = _strip_ansi(result.output)
        assert result.exit_code == 0, result.output
        assert "Smart routing" not in output
        assert "Model:" not in output
        assert "Model: system.ai.claude-opus-4-8" not in output
        assert mock_launch.call_args.args[2] == forwarded_args

    def test_model_is_launch_scoped_for_claude(self, monkeypatch):
        monkeypatch.delenv("ENABLE_SMART_ROUTING_V2", raising=False)
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
            patch("ucode.cli.ensure_provider_state", return_value=MINIMAL_STATE),
            patch("ucode.cli.configure_shared_state", return_value=MINIMAL_STATE),
            patch("ucode.cli.resolve_launch_model", return_value=(MINIMAL_STATE, "system.ai.opus")),
            patch("ucode.cli.configure_tool", return_value=MINIMAL_STATE) as mock_configure,
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent") as mock_launch,
        ):
            result = runner.invoke(app, ["claude", "--model", "cat.schema.claude-opus-5"])
        assert result.exit_code == 0, result.output
        assert mock_configure.call_args.kwargs["custom_model"] is None
        assert mock_configure.call_args.kwargs["route_root_model"] is None
        assert "_claude_launch_custom_model" not in mock_launch.call_args.args[1]
        assert (
            mock_launch.call_args.kwargs["options"].user_pinned_model == "cat.schema.claude-opus-5"
        )

    def test_explicit_model_clears_managed_default_route_root(self):
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"default_model": "system.ai.claude-sonnet-5"}}
            }
        }
        with _launch_policy_patches(managed) as calls:
            result = runner.invoke(app, ["claude", "--model", "system.ai.claude-opus-4-8"])

        assert result.exit_code == 0, result.output
        # The managed default stays in the files `ug configure` wrote; --model is launch-only.
        assert (
            calls["configure"].call_args.kwargs["route_root_model"] == "system.ai.claude-sonnet-5"
        )
        assert (
            calls["launch"].call_args.kwargs["options"].user_pinned_model
            == "system.ai.claude-opus-4-8"
        )

    @pytest.mark.parametrize(
        ("model", "expected_model"),
        [
            ("system.ai.claude-sonnet-4-5", "system.ai.claude-sonnet-4-5"),
            ("system.ai.gpt-5-6-luna", "system.ai.gpt-5-6-luna[1m]"),
        ],
    )
    @pytest.mark.parametrize("equals_form", [False, True], ids=["separate", "equals"])
    def test_unmanaged_claude_model_reaches_native_launcher(
        self, monkeypatch, tmp_path, model, expected_model, equals_form
    ):
        """No workspace policy/catalog: explicit IDs reach native --model, not opus aliases."""
        from ucode.agents import claude

        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        monkeypatch.setenv("ANTHROPIC_MODEL", "stale-model")
        settings_path = tmp_path / "ucode-settings.json"
        original_settings = {
            "env": {
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-4-8[1m]",
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "system.ai.claude-sonnet-5[1m]",
            }
        }
        settings_path.write_text(json.dumps(original_settings))
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", settings_path)
        monkeypatch.setattr(claude, "_resolve_launch_binary", lambda binary: binary)
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_: "token")
        native_calls: list[list[str]] = []

        def capture_launch(argv: list[str]) -> None:
            captured = list(argv)
            if "ug-claude-settings-" in captured[2]:
                captured[2] = Path(captured[2]).read_text(encoding="utf-8")
            native_calls.append(captured)

        monkeypatch.setattr(claude, "exec_or_spawn", capture_launch)

        with _launch_policy_patches(None) as calls:
            calls["launch"].side_effect = lambda tool, state, args, *, options: claude.launch(
                state, args, options=options
            )
            model_args = [f"--model={model}"] if equals_form else ["--model", model]
            result = runner.invoke(app, ["claude", *model_args])

        assert result.exit_code == 0, result.output
        assert calls["launch"].call_args.kwargs["options"].launch_smart_routing is False
        assert "_claude_launch_picker_models" not in calls["launch"].call_args.args[1]
        assert "claude_static_models" not in calls["launch"].call_args.args[1]
        assert calls["configure"].call_args.kwargs["custom_model"] is None
        assert len(native_calls) == 1
        assert native_calls[0][3:] == ["--model", expected_model]
        settings = json.loads(native_calls[0][2])
        assert settings["env"]["ANTHROPIC_MODEL"] == expected_model
        for key, value in original_settings["env"].items():
            assert settings["env"][key] == value
        assert json.loads(settings_path.read_text()) == original_settings

    def test_v2_model_sets_transient_launch_override(self, monkeypatch):
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        state = {**MINIMAL_STATE, "claude_models": {"opus": "system.ai.claude-opus-4-8"}}
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch("ucode.cli.resolve_launch_model", return_value=(state, "system.ai.opus")),
            patch("ucode.cli.configure_tool", return_value=state),
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent") as mock_launch,
        ):
            result = runner.invoke(app, ["claude", "--model", "system.ai.glm-5-2"])

        assert result.exit_code == 0, result.output
        assert mock_launch.call_args.kwargs["options"].user_pinned_model == "system.ai.glm-5-2"
        assert mock_launch.call_args.kwargs["options"].launch_smart_routing is False

    @staticmethod
    def _provider_launch(monkeypatch, argv, provider_models, relayed=False):
        """Invoke a provider launch with model discovery/config stubbed, returning the
        configure_tool and launch_agent mocks so tests can assert what was threaded to each."""
        import ucode.cli as cli_mod

        state = dict(MINIMAL_STATE)
        monkeypatch.setattr(cli_mod, "ensure_bootstrap_dependencies", lambda *a, **k: None)
        monkeypatch.setattr(cli_mod, "load_state", lambda: state)
        monkeypatch.setattr(cli_mod, "ensure_provider_state", lambda t: state)
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(cli_mod, "_fetch_managed_config", lambda s: (None, False))
        monkeypatch.setattr(cli_mod, "_fetch_budget_recommendation", lambda s, m: None)
        monkeypatch.setattr(cli_mod, "get_databricks_token", lambda *_a: "token")
        monkeypatch.setattr(
            cli_mod,
            "list_anthropic_model_catalog",
            lambda *_a, **_k: db_mod.AnthropicModelCatalog(
                model_ids=list((provider_models or {}).values()) or ["claude-sonnet-5"],
                model_id_to_display_name={},
            ),
        )
        mock_launch = MagicMock()
        monkeypatch.setattr(cli_mod, "launch_agent", mock_launch)
        monkeypatch.setattr(
            cli_mod, "resolve_provider_models", lambda t, s, p: (provider_models, None, relayed)
        )
        mock_configure = MagicMock(return_value=state)
        monkeypatch.setattr(cli_mod, "configure_tool", mock_configure)
        result = runner.invoke(app, argv)
        return result, mock_configure, mock_launch

    def test_model_and_provider_now_pin_the_launch_tier(self, monkeypatch):
        # --model under a provider is no longer rejected: a family alias resolves to that tier's
        # declared target and is threaded as route_root_model (ANTHROPIC_MODEL), not custom_model.
        result, mock_configure, _ = self._provider_launch(
            monkeypatch,
            ["claude", "--model", "haiku", "--provider", "cat.schema.svc"],
            {"sonnet": "claude-sonnet-5", "haiku": "claude-haiku-4-5"},
        )
        assert result.exit_code == 0, result.output
        assert mock_configure.call_args.kwargs["route_root_model"] == "claude-haiku-4-5"
        assert mock_configure.call_args.kwargs["custom_model"] is None

    def test_provider_without_sonnet_pins_next_tier(self, monkeypatch):
        # No --model, sonnet not offered: pin the next preferred allowed tier (haiku here) rather
        # than dead-ending on Claude Code's sonnet default, which this service doesn't allow.
        result, mock_configure, _ = self._provider_launch(
            monkeypatch,
            ["claude", "--provider", "cat.schema.svc"],
            {"haiku": "claude-haiku-4-5"},
        )
        assert result.exit_code == 0, result.output
        assert mock_configure.call_args.kwargs["route_root_model"] == "claude-haiku-4-5"

    @pytest.mark.parametrize("explicit_model", [None, "backup-coding"])
    def test_provider_with_custom_deployment_pins_launch_model(self, monkeypatch, explicit_model):
        argv = ["claude", "--provider", "cat.schema.svc"]
        if explicit_model:
            argv.extend(["--model", explicit_model])
        result, mock_configure, _ = self._provider_launch(
            monkeypatch, argv, {"default": "team-coding"}
        )

        assert result.exit_code == 0, result.output
        assert mock_configure.call_args.kwargs["route_root_model"] == (
            explicit_model or "team-coding"
        )

    def test_provider_with_opus_still_defaults_to_sonnet(self, monkeypatch):
        # No --model: pin sonnet (Claude Code's default tier) whenever the service allows it, even
        # when opus is on offer — we always pin an allowed target instead of deferring to the default.
        result, mock_configure, _ = self._provider_launch(
            monkeypatch,
            ["claude", "--provider", "cat.schema.svc"],
            {"opus": "claude-opus-4-8", "sonnet": "claude-sonnet-5"},
        )
        assert result.exit_code == 0, result.output
        assert mock_configure.call_args.kwargs["route_root_model"] == "claude-sonnet-5"

    def test_model_family_not_offered_by_provider_errors(self, monkeypatch):
        result, _, _ = self._provider_launch(
            monkeypatch,
            ["claude", "--model", "opus", "--provider", "cat.schema.svc"],
            {"sonnet": "claude-sonnet-5", "haiku": "claude-haiku-4-5"},
        )
        assert result.exit_code == 1
        assert "does not offer a 'opus' model" in result.output

    def test_model_forwarded_to_claude_for_relayed_provider(self, monkeypatch):
        # Relayed = a subscription: --model rides Claude Code's own flag, not gateway env.
        result, mock_configure, mock_launch = self._provider_launch(
            monkeypatch,
            ["claude", "--model", "opus", "--provider", "cat.schema.svc"],
            None,
            relayed=True,
        )
        assert result.exit_code == 0, result.output
        assert mock_launch.call_args.args[2] == ["--model", "opus"]
        assert mock_configure.call_args.kwargs["route_root_model"] is None
        assert mock_configure.call_args.kwargs["custom_model"] is None
        assert "ignored" not in _strip_ansi(result.output)

    def test_relayed_provider_without_model_forwards_nothing(self, monkeypatch):
        # No --model on an allow_all relay: nothing to forward.
        result, _, mock_launch = self._provider_launch(
            monkeypatch,
            ["claude", "--provider", "cat.schema.svc"],
            None,
            relayed=True,
        )
        assert result.exit_code == 0, result.output
        assert mock_launch.call_args.args[2] == []

    def test_relayed_allowlist_resolves_model_to_declared_target(self, monkeypatch):
        # Curated relay: --model resolves to the declared id, which is what gets forwarded.
        result, _, mock_launch = self._provider_launch(
            monkeypatch,
            ["claude", "--model", "opus", "--provider", "cat.schema.svc"],
            {"opus": "claude-opus-4-8", "haiku": "claude-haiku-4-5"},
            relayed=True,
        )
        assert result.exit_code == 0, result.output
        assert mock_launch.call_args.args[2] == ["--model", "claude-opus-4-8"]

    def test_relayed_allowlist_auto_picks_preferred_tier_without_model(self, monkeypatch):
        # Curated relay, no --model: forward the preferred allowed tier (sonnet), not the (maybe
        # forbidden) default. Same resolution as the non-relayed path.
        result, _, mock_launch = self._provider_launch(
            monkeypatch,
            ["claude", "--provider", "cat.schema.svc"],
            {"opus": "claude-opus-4-8", "sonnet": "claude-sonnet-5"},
            relayed=True,
        )
        assert result.exit_code == 0, result.output
        assert mock_launch.call_args.args[2] == ["--model", "claude-sonnet-5"]

    def test_relayed_allowlist_rejects_unavailable_family(self, monkeypatch):
        result, _, _ = self._provider_launch(
            monkeypatch,
            ["claude", "--model", "opus", "--provider", "cat.schema.svc"],
            {"sonnet": "claude-sonnet-5", "haiku": "claude-haiku-4-5"},
            relayed=True,
        )
        assert result.exit_code == 1
        assert "does not offer a 'opus' model" in result.output

    def test_provider_sets_transient_claude_launch_marker(self):
        state = dict(MINIMAL_STATE)
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch("ucode.cli.resolve_provider_models", return_value=(None, None, False)),
            patch("ucode.cli.get_databricks_token", return_value="token"),
            patch(
                "ucode.cli.list_anthropic_model_catalog",
                return_value=db_mod.AnthropicModelCatalog(
                    model_ids=["claude-sonnet-5"], model_id_to_display_name={}
                ),
            ),
            patch("ucode.cli.configure_tool", return_value=state),
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent") as mock_launch,
        ):
            result = runner.invoke(app, ["claude", "--provider", "main.default.anthropic"])

        assert result.exit_code == 0, result.output
        assert mock_launch.call_args.args[1]["_claude_launch_provider"] == "main.default.anthropic"

    def test_provider_sets_transient_codex_launch_marker(self):
        state = dict(MINIMAL_STATE)
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch("ucode.cli.resolve_provider_models", return_value=(None, None, False)),
            patch("ucode.cli.configure_tool", return_value=state),
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent") as mock_launch,
        ):
            result = runner.invoke(app, ["codex", "--provider", "main.default.openai"])

        assert result.exit_code == 0, result.output
        assert mock_launch.call_args.args[1]["_codex_launch_provider"] == "main.default.openai"

    def test_provider_sets_transient_copilot_launch_marker(self):
        state = dict(MINIMAL_STATE, available_tools=["copilot"])
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch(
                "ucode.cli.resolve_provider_models", return_value=(None, None, False)
            ) as mock_resolve,
            patch("ucode.cli.configure_tool", return_value=state) as mock_configure,
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.set_current_workspace") as mock_set,
            patch("ucode.cli.launch_agent") as mock_launch,
        ):
            result = runner.invoke(
                app,
                [
                    "copilot",
                    "--workspace",
                    "https://example.databricks.com/",
                    "--provider",
                    "main.default.openai",
                ],
            )

        assert result.exit_code == 0, result.output
        mock_set.assert_called_once_with("https://example.databricks.com")
        assert mock_resolve.call_args.args[0] == "copilot"
        assert mock_configure.call_args.args[2] is None
        launch_state = mock_launch.call_args.args[1]
        assert launch_state[copilot_agent.LAUNCH_PROVIDER_SERVICE_KEY] == "main.default.openai"

    @pytest.mark.parametrize(
        ("args", "requested"),
        [
            (["opencode"], None),
            (["opencode", "--model", "deepseek.v3.2"], "deepseek.v3.2"),
            (["kilo", "--model", "deepseek.v3.2"], "deepseek.v3.2"),
            # Pi has no `--model` option in ug; its own is read from the forwarded arguments.
            (["pi", "--model", "deepseek.v3.2:high"], "deepseek.v3.2:high"),
        ],
    )
    def test_multi_api_agents_launch_on_the_provider_services_models(self, args, requested):
        tool = args[0]
        state = dict(MINIMAL_STATE, available_tools=[tool])
        models = MagicMock()
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch("ucode.cli.resolve_provider_models_by_api", return_value=models) as resolve,
            patch("ucode.cli.configure_tool", return_value=state) as configure,
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent") as launch,
        ):
            result = runner.invoke(app, [*args, "--provider", "main.default.models"])

        assert result.exit_code == 0, result.output
        assert resolve.call_args.args == (tool, state, "main.default.models", requested)
        assert configure.call_args.kwargs["models_by_api"] is models
        options = launch.call_args.kwargs["options"]
        assert options.provider_models is models
        assert options.user_pinned_model == requested
        if tool == "pi":
            assert launch.call_args.args[2] == args[1:]

    def test_a_forwarded_model_wins_over_ugs_own_under_a_provider(self):
        state = dict(MINIMAL_STATE, available_tools=["opencode"])
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch("ucode.cli.resolve_provider_models_by_api") as resolve,
            patch("ucode.cli.configure_tool", return_value=state),
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent"),
        ):
            result = runner.invoke(
                app,
                [
                    "opencode",
                    "--provider",
                    "main.default.models",
                    "--model",
                    "a.b",
                    "--",
                    "-m",
                    "c.d",
                ],
            )

        assert result.exit_code == 0, result.output
        # OpenCode starts on its own `-m` after `--`, so the provider's models are resolved for it.
        assert resolve.call_args.args[3] == "c.d"

    @pytest.mark.parametrize("tool", ["opencode", "kilo", "pi"])
    def test_a_saved_provider_gets_the_launch_model_when_first_configured(self, tool):
        saved = {"provider_services": {tool: "main.default.models"}}
        initial = {**MINIMAL_STATE, **saved, "available_tools": []}
        configured = {**initial, "available_tools": [tool]}
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=initial),
            patch("ucode.cli.configure_shared_state", return_value=configured),
            patch("ucode.cli.configure_single_tool", return_value=configured) as configure,
            patch("ucode.cli.ensure_provider_state", return_value=configured),
            patch("ucode.cli.resolve_provider_models_by_api"),
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.configure_tool", return_value=configured),
            patch("ucode.cli.launch_agent"),
        ):
            result = runner.invoke(app, [tool, "--model", "deepseek.v3.2"])

        assert result.exit_code == 0, result.output
        # A service that can't list its models needs the model named here, or setup fails again.
        assert configure.call_args.kwargs["requested_model"] == "deepseek.v3.2"

    @pytest.mark.parametrize(
        "args",
        [
            ["--provider", "databricks-openai", "-p", "hi"],
            # A `<catalog>.<schema>.<name>` value is ug's unless it comes after `--`.
            ["--", "--provider", "main.default.models", "-p", "hi"],
        ],
    )
    def test_pis_own_provider_option_still_reaches_pi(self, args):
        state = dict(MINIMAL_STATE, available_tools=["pi"])
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch("ucode.cli.resolve_provider_models_by_api") as resolve,
            patch("ucode.cli.configure_tool", return_value=state),
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent") as launch,
        ):
            result = runner.invoke(app, ["pi", *args])

        assert result.exit_code == 0, result.output
        resolve.assert_not_called()
        assert launch.call_args.args[2] == [arg for arg in args if arg != "--"]
        assert launch.call_args.kwargs["options"].provider_models is None

    @pytest.mark.parametrize("tool", ["opencode", "kilo", "pi"])
    def test_status_lists_a_provider_services_models_by_their_own_ids(self, tool):
        state = {
            f"{tool}_static_models": ["main.default.models.deepseek.v3.2", "system.ai.x"],
            "provider_services": {tool: "main.default.models"},
        }

        assert cli_mod._status_models(tool, state) == ["deepseek.v3.2"]
        state[f"{tool}_static_models"] = ["main.default.models.*"]
        assert cli_mod._status_models(tool, state) == []
        # The service's other models are allowed too, so the status doesn't list only these.
        state[f"{tool}_static_models"] = ["main.default.models.*", "main.default.models.x"]
        assert cli_mod._status_models(tool, state) == []

    @pytest.mark.parametrize("tool", ["opencode", "kilo", "pi"])
    def test_multi_api_agents_stop_when_the_provider_service_is_unusable(self, tool):
        state = dict(MINIMAL_STATE, available_tools=[tool])
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch(
                "ucode.cli.resolve_provider_models_by_api", side_effect=RuntimeError("no such one")
            ),
            patch("ucode.cli.configure_tool") as configure,
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent") as launch,
        ):
            result = runner.invoke(app, [tool, "--provider", "main.default.models"])

        assert result.exit_code == 1
        assert "no such one" in result.output
        configure.assert_not_called()
        launch.assert_not_called()

    def test_model_location_sets_transient_codex_launch_marker(self):
        state = dict(MINIMAL_STATE)
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch("ucode.cli.resolve_launch_model", return_value=(state, "system.ai.gpt-5")),
            patch("ucode.cli.configure_tool", return_value=state),
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent") as mock_launch,
        ):
            result = runner.invoke(app, ["codex", "--model-location", "main.default"])

        assert result.exit_code == 0, result.output
        assert mock_launch.call_args.args[1]["_codex_launch_parent_schema"] == "main.default"

    def test_model_location_sets_transient_copilot_launch_marker(self):
        state = dict(MINIMAL_STATE, available_tools=["copilot"])
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch("ucode.cli.configure_tool", return_value=state) as mock_configure,
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent") as mock_launch,
        ):
            result = runner.invoke(app, ["copilot", "--model-location", "main.default"])

        assert result.exit_code == 0, result.output
        assert mock_configure.call_args.args[2] is None
        launch_state = mock_launch.call_args.args[1]
        assert launch_state[copilot_agent.LAUNCH_MODEL_LOCATION_KEY] == "main.default"


class TestGeminiProviderLaunch:
    @staticmethod
    def _launch(monkeypatch, resolve_provider_models):
        state = dict(MINIMAL_STATE)
        monkeypatch.setattr("ucode.cli.ensure_bootstrap_dependencies", lambda *a, **k: None)
        monkeypatch.setattr("ucode.cli.load_state", lambda: state)
        monkeypatch.setattr("ucode.cli.ensure_provider_state", lambda t: state)
        monkeypatch.setattr("ucode.cli.configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr("ucode.cli._fetch_managed_config", lambda s: (None, False))
        monkeypatch.setattr("ucode.cli.resolve_provider_models", resolve_provider_models)
        monkeypatch.setattr("ucode.cli.configure_tool", lambda *a, **k: state)
        monkeypatch.setattr(
            "ucode.cli.resolve_gemini_provider_model",
            lambda s, p, m, **k: ("gemini-3.5-flash", None),
        )
        mock_launch = MagicMock()
        monkeypatch.setattr("ucode.cli.launch_agent", mock_launch)
        return runner.invoke(app, ["gemini", "--provider", "cat.schema.svc"])

    def test_does_not_print_resolved_target_model(self, monkeypatch):
        result = self._launch(monkeypatch, lambda t, s, p: (None, None, False))
        assert result.exit_code == 0, result.output
        assert "Model:" not in _strip_ansi(result.output)

    def test_skips_resolve_provider_models(self, monkeypatch):
        # Gemini resolves its own target, so the claude-family lookup must not run (no double fetch).
        mock_rpm = MagicMock(return_value=(None, None, False))
        result = self._launch(monkeypatch, mock_rpm)
        assert result.exit_code == 0, result.output
        mock_rpm.assert_not_called()


class TestMcpSubcommands:
    def test_web_search_subcommand_help(self):
        result = runner.invoke(app, ["mcp", "web-search", "--help"])
        assert result.exit_code == 0
        assert "Usage:" in result.output

    def test_mcp_group_lists_web_search(self):
        result = runner.invoke(app, ["mcp", "--help"])
        assert result.exit_code == 0
        assert "web-search" in result.output

    def test_bare_mcp_shows_group_help(self, monkeypatch):
        # `ug mcp` with no subcommand shows the group help (commands list), not the listing.
        monkeypatch.setattr(
            cli_mod,
            "list_mcp_command",
            lambda agents=None: pytest.fail("listing ran for bare mcp"),
        )
        result = runner.invoke(app, ["mcp"])
        assert "Usage:" in result.output
        assert "list" in result.output
        assert "add" in result.output

    def test_mcp_list_runs_the_lister(self, monkeypatch):
        calls: list[set[str] | None] = []
        monkeypatch.setattr(cli_mod, "list_mcp_command", lambda agents=None: calls.append(agents))
        result = runner.invoke(app, ["mcp", "list"])
        assert result.exit_code == 0, result.output
        assert calls == [None]

    def test_mcp_list_forwards_agents_option(self, monkeypatch):
        calls: list[set[str] | None] = []
        monkeypatch.setattr(cli_mod, "list_mcp_command", lambda agents=None: calls.append(agents))
        result = runner.invoke(app, ["mcp", "list", "--agents", "claude,codex"])
        assert result.exit_code == 0, result.output
        assert calls == [{"claude", "codex"}]

    def test_mcp_add_syncs_claude_cowork(self):
        with (
            patch("ucode.cli.add_mcp_command") as mock_add,
            patch("ucode.cli._sync_claude_cowork_plugin") as mock_sync,
        ):
            result = runner.invoke(app, ["mcp", "add", "--names", "system.ai.github"])

        assert result.exit_code == 0, result.output
        mock_add.assert_called_once_with(location=None, services={"system.ai.github"}, agents=None)
        mock_sync.assert_called_once_with()

    def test_mcp_add_skips_claude_cowork_when_scoped_to_non_claude_agent(self):
        with (
            patch("ucode.cli._configure_agents_for_mcp", return_value={"cursor"}),
            patch("ucode.cli.add_mcp_command") as mock_add,
            patch("ucode.cli._sync_claude_cowork_plugin") as mock_sync,
        ):
            result = runner.invoke(
                app,
                ["mcp", "add", "--agents", "cursor", "--names", "system.ai.github"],
            )

        assert result.exit_code == 0, result.output
        mock_add.assert_called_once_with(
            location=None, services={"system.ai.github"}, agents={"cursor"}
        )
        mock_sync.assert_not_called()

    def test_mcp_add_syncs_claude_cowork_when_claude_in_agents(self):
        with (
            patch("ucode.cli._configure_agents_for_mcp", return_value={"claude", "cursor"}),
            patch("ucode.cli.add_mcp_command") as mock_add,
            patch("ucode.cli._sync_claude_cowork_plugin") as mock_sync,
        ):
            result = runner.invoke(
                app,
                ["mcp", "add", "--agents", "claude,cursor", "--names", "system.ai.github"],
            )

        assert result.exit_code == 0, result.output
        mock_add.assert_called_once_with(
            location=None, services={"system.ai.github"}, agents={"claude", "cursor"}
        )
        mock_sync.assert_called_once_with()

    @pytest.mark.parametrize(
        ("operation", "message"),
        [
            ("remove", "Timed out removing MCP server 'exa'"),
            ("add", "Timed out adding MCP server 'exa'"),
        ],
    )
    def test_mcp_add_reports_agent_cli_timeout_without_traceback(
        self, monkeypatch, operation, message
    ):
        from ucode.agents import claude as claude_agent

        secret = "timeout-secret-sentinel"

        def hang(args, **kwargs):
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])

        def register(**_):
            if operation == "remove":
                claude_agent.remove_claude_mcp_server("exa", "local")
            else:
                claude_agent.add_claude_mcp_server(
                    "exa", {"command": "x", "env": {"API_KEY": secret}}
                )

        monkeypatch.setattr(claude_agent.subprocess, "run", hang)
        monkeypatch.setattr(cli_mod, "add_mcp_command", register)
        result = runner.invoke(app, ["mcp", "add", "--names", "system.ai.exa"])

        assert result.exit_code == 1, result.output
        assert message in " ".join(result.output.split())
        assert not isinstance(result.exception, subprocess.TimeoutExpired)
        assert "Traceback" not in result.output
        assert secret not in result.output

    def test_mcp_remove_syncs_claude_cowork(self):
        with (
            patch("ucode.cli.remove_mcp_command") as mock_remove,
            patch("ucode.cli._sync_claude_cowork_plugin") as mock_sync,
        ):
            result = runner.invoke(app, ["mcp", "remove"])

        assert result.exit_code == 0, result.output
        mock_remove.assert_called_once_with(agents=None)
        mock_sync.assert_called_once_with()

    def test_mcp_remove_skips_claude_cowork_when_scoped_to_non_claude_agent(self):
        with (
            patch("ucode.cli.remove_mcp_command") as mock_remove,
            patch("ucode.cli._sync_claude_cowork_plugin") as mock_sync,
        ):
            result = runner.invoke(app, ["mcp", "remove", "--agents", "cursor"])

        assert result.exit_code == 0, result.output
        mock_remove.assert_called_once_with(agents={"cursor"})
        mock_sync.assert_not_called()

    def test_mcp_remove_syncs_claude_cowork_when_claude_in_agents(self):
        with (
            patch("ucode.cli.remove_mcp_command") as mock_remove,
            patch("ucode.cli._sync_claude_cowork_plugin") as mock_sync,
        ):
            result = runner.invoke(app, ["mcp", "remove", "--agents", "claude,cursor"])

        assert result.exit_code == 0, result.output
        mock_remove.assert_called_once_with(agents={"claude", "cursor"})
        mock_sync.assert_called_once_with()

    def test_mcp_add_workspace_without_agents_preserves_missing_client_warning(self):
        ws = "https://ws.cloud.databricks.com"
        state = {"workspace": ws, "available_tools": ["claude", "codex"]}
        full_state = {"current": ws, "workspaces": {ws: state}}

        with (
            patch("ucode.cli.load_full_state", return_value=full_state),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.available_mcp_clients", return_value=["claude"]),
            patch("ucode.cli._configure_agents_for_mcp", return_value=set()),
            patch("ucode.cli.add_mcp_command") as mock_add,
            patch("ucode.cli._sync_claude_cowork_plugin"),
        ):
            result = runner.invoke(
                app, ["mcp", "add", "--workspace", ws, "--names", "system.ai.github"]
            )

        assert result.exit_code == 0, result.output
        mock_add.assert_called_once_with(
            location=None,
            services={"system.ai.github"},
            agents={"claude"},
            warn_missing_clients=True,
        )


@pytest.mark.usefixtures("isolated_databricks_bearer")
class TestAuthTokenCommand:
    """`ucode auth-token` is the cross-platform apiKeyHelper (#116)."""

    @pytest.mark.parametrize("selector", [None, "unsupported_v99"])
    @pytest.mark.parametrize("browser_login", [False, True])
    def test_prints_only_the_token_to_stdout(self, monkeypatch, selector, browser_login):
        if selector is not None:
            monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", selector)
        previous = dict(os.environ)
        with (
            patch("ucode.cli.load_state", return_value={"workspace": "https://ws"}),
            patch("ucode.cli.get_databricks_token", return_value="tok-123") as fetch,
        ):
            args = ["auth-token", "--browser-login"] if browser_login else ["auth-token"]
            result = runner.invoke(app, args)
        assert result.exit_code == 0
        # Nothing but the bare token (plus trailing newline) may reach stdout,
        # or the consuming agent will treat the noise as part of the token.
        assert result.stdout == "tok-123\n"
        fetch.assert_called_once_with(
            "https://ws", None, force_refresh=False, browser_login=browser_login
        )
        assert dict(os.environ) == previous

    def test_host_and_profile_override_state(self):
        with (
            patch("ucode.cli.load_state", return_value={"workspace": "https://saved"}),
            patch("ucode.cli.get_databricks_token", return_value="tok") as fetch,
        ):
            result = runner.invoke(
                app, ["auth-token", "--host", "https://override", "--profile", "prod"]
            )
        assert result.exit_code == 0
        fetch.assert_called_once_with(
            "https://override", "prod", force_refresh=False, browser_login=False
        )

    def test_force_refresh_is_forwarded(self):
        with (
            patch("ucode.cli.load_state", return_value={"workspace": "https://ws"}),
            patch("ucode.cli.get_databricks_token", return_value="tok") as fetch,
        ):
            result = runner.invoke(app, ["auth-token", "--force-refresh"])
        assert result.exit_code == 0
        fetch.assert_called_once_with("https://ws", None, force_refresh=True, browser_login=False)

    def test_errors_without_workspace(self):
        with patch("ucode.cli.load_state", return_value={}):
            result = runner.invoke(app, ["auth-token"])
        assert result.exit_code == 1
        # The error goes to stderr, never stdout.
        assert result.stdout == ""

    def test_hidden_from_top_level_help(self):
        result = runner.invoke(app, ["--help"])
        assert "auth-token" not in _strip_ansi(result.output)

    def test_use_pat_emits_resolved_pat(self, monkeypatch):
        # --use-pat reads the profile's static PAT, exports it as
        # DATABRICKS_BEARER, and get_databricks_token returns it directly.
        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        monkeypatch.setattr("ucode.databricks.resolve_pat_token", lambda p: "dapi-pat")
        with (
            patch("ucode.cli.load_state", return_value={"workspace": "https://ws"}),
            patch(
                "ucode.cli.get_databricks_token",
                side_effect=lambda w, p, **_kwargs: os.environ.get("DATABRICKS_BEARER", ""),
            ),
        ):
            result = runner.invoke(app, ["auth-token", "--use-pat", "--profile", "p"])
        assert result.exit_code == 0
        assert result.stdout == "dapi-pat\n"

    def test_use_pat_ignores_empty_bearer_env(self, monkeypatch):
        # A stray empty DATABRICKS_BEARER must not shadow the PAT and force the
        # OAuth path (the regression that motivated ensure_pat_bearer).
        monkeypatch.setenv("DATABRICKS_BEARER", "")
        monkeypatch.setattr("ucode.databricks.resolve_pat_token", lambda p: "dapi-pat")
        with (
            patch("ucode.cli.load_state", return_value={"workspace": "https://ws"}),
            patch(
                "ucode.cli.get_databricks_token",
                side_effect=lambda w, p, **_kwargs: os.environ.get("DATABRICKS_BEARER", ""),
            ),
        ):
            result = runner.invoke(app, ["auth-token", "--use-pat", "--profile", "p"])
        assert result.exit_code == 0
        assert result.stdout == "dapi-pat\n"

    def test_use_pat_fails_closed_without_pat(self, monkeypatch):
        # --use-pat with no resolvable PAT must error, NOT fall through to OAuth
        # (which can't serve a PAT-only profile and yields a misleading message).
        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        monkeypatch.setattr("ucode.databricks.resolve_pat_token", lambda p: None)
        with (
            patch("ucode.cli.load_state", return_value={"workspace": "https://ws"}),
            patch("ucode.cli.get_databricks_token", return_value="oauth-tok") as fetch,
        ):
            result = runner.invoke(app, ["auth-token", "--use-pat", "--profile", "p"])
        assert result.exit_code == 1
        # Never attempted OAuth, and nothing leaked to stdout.
        fetch.assert_not_called()
        assert result.stdout == ""

    def test_use_pat_honors_non_empty_bearer_env(self, monkeypatch):
        # A real pre-set bearer (CI escape hatch) wins over the profile PAT.
        monkeypatch.setenv("DATABRICKS_BEARER", "ci-bearer")
        monkeypatch.setattr("ucode.databricks.resolve_pat_token", lambda p: "dapi-pat")
        with (
            patch("ucode.cli.load_state", return_value={"workspace": "https://ws"}),
            patch(
                "ucode.cli.get_databricks_token",
                side_effect=lambda w, p, **_kwargs: os.environ.get("DATABRICKS_BEARER", ""),
            ),
        ):
            result = runner.invoke(app, ["auth-token", "--use-pat", "--profile", "p"])
        assert result.exit_code == 0
        assert result.stdout == "ci-bearer\n"


class TestOtelHeadersCommand:
    def test_explicit_profile_refreshes_headers_and_keeps_diagnostics_off_stdout(self):
        def token(workspace, profile, *, force_refresh):
            assert (workspace, profile, force_refresh) == (
                "https://desktop.example",
                "desktop-profile",
                False,
            )
            print("Authentication diagnostic")
            return next(tokens)

        tokens = iter(["first-token", "refreshed-token"])
        with (
            patch(
                "ucode.cli.load_state",
                return_value={"workspace": "https://other.example", "profile": "other"},
            ),
            patch("ucode.cli.get_databricks_token", side_effect=token),
        ):
            for expected in ("first-token", "refreshed-token"):
                result = runner.invoke(
                    app,
                    [
                        "otel-headers",
                        "--host",
                        "https://desktop.example",
                        "--profile",
                        "desktop-profile",
                    ],
                )
                assert result.exit_code == 0
                assert json.loads(result.stdout) == {"Authorization": f"Bearer {expected}"}
                assert "Authentication diagnostic" in result.stderr

    def test_failed_refresh_emits_no_header_or_token(self):
        with (
            patch("ucode.cli.load_state", return_value={}),
            patch(
                "ucode.cli.get_databricks_token",
                side_effect=RuntimeError("Reauthenticate with Databricks CLI"),
            ),
        ):
            result = runner.invoke(
                app,
                [
                    "otel-headers",
                    "--host",
                    "https://desktop.example",
                    "--profile",
                    "desktop-profile",
                ],
            )
        assert result.exit_code == 1
        assert result.stdout == ""
        assert "Reauthenticate with Databricks CLI" in result.stderr

    def test_prints_only_the_authorization_header_json(self):
        with (
            patch("ucode.cli.load_state", return_value={"workspace": "https://ws"}),
            patch("ucode.cli.get_databricks_token", return_value="tok-123") as fetch,
        ):
            result = runner.invoke(app, ["otel-headers"])

        assert result.exit_code == 0
        assert result.stdout == '{"Authorization": "Bearer tok-123"}\n'
        fetch.assert_called_once_with("https://ws", None, force_refresh=False)

    def test_errors_without_workspace(self):
        with patch("ucode.cli.load_state", return_value={}):
            result = runner.invoke(app, ["otel-headers"])

        assert result.exit_code == 1
        assert result.stdout == ""


class TestStatus:
    @pytest.fixture(autouse=True)
    def _live_model_state(self):
        with (
            patch(
                "ucode.cli._live_status_model_state",
                side_effect=lambda state, _tools: (state, "live"),
            ),
            patch(
                "ucode.cli._live_status_managed_state",
                side_effect=lambda _state, cached: (cached, "live"),
            ),
        ):
            yield

    def test_points_to_ug_mcp_list_with_counts(self):
        # status is a high-level overview: it shows a per-agent MCP count and points to the
        # detail command, rather than surfacing each agent's raw `<agent> mcp list` command.
        with patch("ucode.cli.load_state", return_value=MINIMAL_STATE):
            result = runner.invoke(app, ["status"])

        output = re.sub(r"\s+", " ", _strip_ansi(result.output))
        assert result.exit_code == 0, result.output
        assert "Configuration: Self-configured" in output
        assert "MCP servers: 0" in output
        assert "Details:" not in result.output
        assert "Manage:" not in result.output
        assert "Config file" not in result.output
        assert "System settings" not in result.output
        # Rounded corners render as square on legacy Windows consoles; accept either.
        panel_tops = [
            line for line in _strip_ansi(result.output).splitlines() if line.startswith(("╭", "┌"))
        ]
        assert len({len(line) for line in panel_tops}) == 1

    def test_shows_mcp_server_counts_configured_by_ucode(self):
        state = {
            **MINIMAL_STATE,
            "mcp_servers": [
                {
                    "name": "github-mcp",
                    "url": "https://example.databricks.com/api/2.0/mcp/external/github-mcp",
                    "auth": "env:OAUTH_TOKEN",
                    "clients": ["claude", "codex"],
                },
                {
                    "name": "databricks-sql",
                    "url": "https://example.databricks.com/api/2.0/mcp/sql",
                    "auth": "env:OAUTH_TOKEN",
                    "clients": ["gemini"],
                },
            ],
        }
        with patch("ucode.cli.load_state", return_value=state):
            result = runner.invoke(app, ["status"])

        output = re.sub(r"\s+", " ", _strip_ansi(result.output))
        assert result.exit_code == 0, result.output
        # Counts, not names: claude, codex, and gemini each carry one server.
        assert "MCP servers: 1" in output
        assert "github-mcp" not in result.output
        assert "databricks-sql" not in result.output

    def test_mcp_count_includes_managed_servers_and_dedupes(self):
        # The count folds in workspace-managed servers (matching `ug mcp list`) and dedupes a
        # server present in both lists by name, so it isn't counted twice.
        state = {
            **MINIMAL_STATE,
            "mcp_servers": [
                {
                    "name": "dev-mcp",
                    "url": "https://example.databricks.com/api/2.0/mcp/external/dev-mcp",
                    "clients": ["claude"],
                },
                {
                    "name": "shared-mcp",
                    "url": "https://example.databricks.com/api/2.0/mcp/external/shared-mcp",
                    "clients": ["claude"],
                },
            ],
            "managed_mcp_servers": [
                {
                    "name": "managed-mcp",
                    "url": "https://example.databricks.com/ai-gateway/mcp-services/system.ai.x",
                    "clients": ["claude"],
                },
                {
                    "name": "shared-mcp",
                    "url": "https://example.databricks.com/api/2.0/mcp/external/shared-mcp",
                    "clients": ["claude"],
                },
            ],
        }
        with (
            patch("ucode.cli.load_state", return_value=state),
            patch(
                "ucode.cli.claude_agent.read_managed_mcp_urls",
                return_value={
                    "managed-mcp": "https://example.databricks.com/managed-mcp",
                    "os-only-mcp": "https://example.databricks.com/os-only-mcp",
                },
            ),
        ):
            result = runner.invoke(app, ["status"])

        output = re.sub(r"\s+", " ", _strip_ansi(result.output))
        assert result.exit_code == 0, result.output
        # The managed file adds os-only-mcp; managed-mcp remains deduplicated by name.
        assert "MCP servers: 4" in output

    def test_status_treats_available_tools_as_configured_agents(self):
        state = {
            **MINIMAL_STATE,
            "available_tools": ["copilot"],
            "base_urls": {
                **MINIMAL_STATE["base_urls"],
                "copilot": "https://example.databricks.com/ai-gateway/copilot",
            },
            "mcp_servers": [
                {
                    "name": "databricks-sql",
                    "url": "https://example.databricks.com/api/2.0/mcp/sql",
                    "auth": "env:OAUTH_TOKEN",
                    "clients": ["copilot"],
                }
            ],
        }
        with patch("ucode.cli.load_state", return_value=state):
            result = runner.invoke(app, ["status"])

        output = re.sub(r"\s+", " ", _strip_ansi(result.output))
        assert result.exit_code == 0, result.output
        assert "MCP servers: 1" in output
        assert "GitHub Copilot (CLI, VS Code and app)" in output
        assert "Claude Code" not in output
        assert "Gemini CLI" not in output
        assert "databricks-sql" not in result.output
        assert "https://example.databricks.com/ai-gateway/anthropic" not in result.output
        assert "https://example.databricks.com/ai-gateway/gemini" not in result.output

    def test_status_shows_effective_managed_models_and_tracing(self, monkeypatch):
        managed = {
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "default_model": "system.ai.claude-opus-4-8",
                        "model_services": [
                            "system.ai.claude-opus-4-8",
                            "system.ai.claude-sonnet-5",
                        ],
                    },
                    "otel_tracing_enabled": True,
                },
                "codex": {},
            },
            "mcp_servers": [{"name": "github-mcp", "type": "external"}],
            "skills": {"names": ["debug-ci"]},
        }
        with (
            patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
            patch("ucode.cli.load_managed_state", return_value=managed),
        ):
            result = runner.invoke(app, ["status"])

        output = re.sub(r"\s+", " ", _strip_ansi(result.output))
        assert result.exit_code == 0, result.output
        assert "Configuration: Workspace-managed" in output
        assert "Models (2, managed): system.ai.claude-opus-4-8, system.ai.claude-sonnet-5" in output
        assert "Default model: system.ai.claude-opus-4-8" in output
        assert "Tracing: enabled" in output

    def test_status_shows_opencode_models_as_provider_buckets(self):
        managed = {
            "enabled_agents": {
                "opencode": {
                    "model_config": {
                        "sources": [
                            "system.ai.claude-sonnet-5-5",
                            "system.ai.gpt-oss-120b",
                            "main.default.*",
                        ]
                    }
                }
            }
        }
        with (
            patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
            patch("ucode.cli.load_managed_state", return_value=managed),
        ):
            result = runner.invoke(app, ["status"])

        output = re.sub(r"\s+", " ", _strip_ansi(result.output))
        assert result.exit_code == 0, result.output
        assert "Models (1, managed): system.ai.claude-sonnet-5-5" in output
        assert "gpt-oss" not in output
        assert "main.default.*" not in output

    @pytest.mark.parametrize(
        ("installed", "expected"),
        [
            (True, "Models (live): none available"),
            (False, "Models (1, managed): system.ai.claude-fable-5-2"),
        ],
        ids=["allow-list-installed", "no-allow-list"],
    )
    def test_status_hides_opencode_models_only_when_allow_list_is_installed(
        self, monkeypatch, installed, expected
    ):
        managed = {
            "enabled_agents": {
                "opencode": {"model_config": {"sources": ["system.ai.gpt-oss-120b"]}}
            }
        }
        state = {
            **MINIMAL_STATE,
            "available_tools": ["opencode"],
            "opencode_models": {"anthropic": ["system.ai.claude-fable-5-2"]},
        }
        monkeypatch.setattr(
            "ucode.published_agent_config.opencode_family_allow_list_installed",
            lambda tool: installed if tool == "opencode" else False,
        )
        with (
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.load_managed_state", return_value=managed),
        ):
            result = runner.invoke(app, ["status"])

        output = re.sub(r"\s+", " ", _strip_ansi(result.output))
        assert result.exit_code == 0, result.output
        assert expected in output
        assert ("claude-fable-5-2" in output) is not installed

    def test_status_shows_copilot_vscode_turned_off_by_managed_config(self, monkeypatch):
        state = {
            **MINIMAL_STATE,
            "available_tools": ["copilot"],
            "base_urls": {"copilot": "https://example.databricks.com/ai-gateway/copilot"},
        }
        for enabled, shown in ((False, True), (True, False)):
            managed = {"enabled_agents": {"copilot": {"vscode_integration_enabled": enabled}}}
            with (
                patch("ucode.cli.load_state", return_value=state),
                patch("ucode.cli.load_managed_state", return_value=managed),
            ):
                result = runner.invoke(app, ["status"])

            output = re.sub(r"\s+", " ", _strip_ansi(result.output))
            assert result.exit_code == 0, result.output
            assert ("VS Code: off (workspace-managed)" in output) is shown

    def test_status_shows_the_copilot_app_row_and_its_warnings(self, monkeypatch):
        from ucode.agents.desktop.setup import CopilotAppStatus

        state = {
            **MINIMAL_STATE,
            "available_tools": ["copilot"],
            "base_urls": {"copilot": "https://example.databricks.com/ai-gateway/copilot"},
        }
        seen = []

        def app_status(effective_state, *, provider, location):
            seen.append(effective_state)
            return CopilotAppStatus(
                "plugin disabled, models registered", ("their turns fail without it",)
            )

        with (
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.load_managed_state", return_value=None),
            patch("ucode.agents.desktop.setup.copilot_app_status", side_effect=app_status),
        ):
            result = runner.invoke(app, ["status"])

        output = re.sub(r"\s+", " ", _strip_ansi(result.output))
        assert result.exit_code == 0, result.output
        assert "GitHub Copilot app: plugin disabled, models registered" in output
        assert "their turns fail without it" in output
        assert seen[0]["workspace"] == state["workspace"]

    def test_status_shows_a_pending_copilot_app_removal_after_revert(self):
        with (
            patch("ucode.cli.load_state", return_value={}),
            patch(
                "ucode.agents.desktop.setup.copilot_app_unconfigured_status",
                return_value="removal pending: soon",
            ),
        ):
            result = runner.invoke(app, ["status"])

        output = re.sub(r"\s+", " ", _strip_ansi(result.output))
        assert result.exit_code == 0, result.output
        assert "GitHub Copilot app" in output
        assert "removal pending: soon" in output

    def test_status_labels_self_configured_setup(self, monkeypatch):
        with (
            patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
            patch("ucode.cli.load_managed_state", return_value=None),
        ):
            result = runner.invoke(app, ["status"])
        output = re.sub(r"\s+", " ", _strip_ansi(result.output))
        assert result.exit_code == 0, result.output
        assert "Configuration: Self-configured" in output
        assert "Models (1, live): codex-mini" in output
        assert "Models (1, live): databricks-claude-sonnet-4" in output
        assert cli_mod._status_default_model("claude", MINIMAL_STATE, ["cached"]) is None
        assert "Tracing: disabled" in output


class TestStatusLiveModels:
    def test_refreshes_models_with_the_saved_profile_without_persisting(self):
        state = {
            **MINIMAL_STATE,
            "profile": "explicit-profile",
            "claude_models": {"sonnet": "cached-claude"},
            "codex_models": ["cached-codex"],
        }
        with (
            patch("ucode.cli.get_databricks_token", return_value="token") as get_token,
            patch(
                "ucode.cli.discover_model_services",
                return_value=(
                    {"opus": "live-claude"},
                    ["live-codex"],
                    ["live-gemini"],
                    ["live-oss"],
                    None,
                ),
            ),
            patch(
                "ucode.cli.cached_model_service_entries",
                return_value=[
                    db_mod.ModelServiceEntry(f"system.ai.{name}")
                    for name in ("grok-4-7", "grok-image-1", "amazon-ergo-1-0")
                ],
            ),
            patch("ucode.cli.discover_claude_models") as legacy_claude,
            patch("ucode.cli.discover_codex_models") as legacy_codex,
            patch("ucode.cli.discover_gemini_models") as legacy_gemini,
            patch("ucode.cli.save_state") as save,
        ):
            live, freshness = cli_mod._live_status_model_state(state, {"claude", "codex"})

        assert freshness == "live"
        assert live["claude_models"] == {"opus": "live-claude"}
        assert live["codex_models"] == ["live-codex"]
        assert live["opencode_models"]["oss"] == ["live-oss", "system.ai.amazon-ergo-1-0"]
        assert live["opencode_models"]["grok"] == ["system.ai.grok-4-7"]
        assert live["opencode_models"]["openai"] == ["live-codex"]
        # `ug status` shows the first model listed as the default, so the order matters.
        assert list(live["opencode_models"]) == ["anthropic", "gemini", "oss", "openai", "grok"]
        assert state["codex_models"] == ["cached-codex"]
        get_token.assert_called_once_with("https://example.databricks.com", "explicit-profile")
        legacy_claude.assert_not_called()
        legacy_codex.assert_not_called()
        legacy_gemini.assert_not_called()
        save.assert_not_called()

    def test_labels_cached_fallback_when_live_auth_fails(self):
        state = {**MINIMAL_STATE, "profile": "explicit-profile"}
        with patch("ucode.cli.get_databricks_token", side_effect=RuntimeError("expired login")):
            resolved, freshness = cli_mod._live_status_model_state(state, {"claude"})

        assert resolved is state
        assert freshness == "cached"


class TestStatusLiveManagedConfig:
    def test_refreshes_with_saved_profile_without_persisting(self):
        state = {**MINIMAL_STATE, "profile": "explicit-profile"}
        raw = {"enabled_agents": []}
        normalized = {"enabled_agents": {"codex": {}}}
        with (
            patch("ucode.cli.get_databricks_token", return_value="token") as get_token,
            patch("ucode.cli.get_managed_config", return_value=(raw, None)) as fetch,
            patch("ucode.cli.normalize_managed_config", return_value=normalized) as normalize,
            patch("ucode.cli.save_state") as save,
        ):
            managed, freshness = cli_mod._live_status_managed_state(state, {"cached": True})

        assert managed == normalized
        assert freshness == "live"
        get_token.assert_called_once_with("https://example.databricks.com", "explicit-profile")
        fetch.assert_called_once_with("https://example.databricks.com", "token")
        normalize.assert_called_once_with(raw)
        save.assert_not_called()

    def test_labels_cached_fallback_when_live_auth_fails(self):
        state = {**MINIMAL_STATE, "profile": "explicit-profile"}
        cached = {"enabled_agents": {"claude": {}}}
        with patch("ucode.cli.get_databricks_token", side_effect=RuntimeError("expired [/x]")):
            managed, freshness = cli_mod._live_status_managed_state(state, cached)

        assert managed is cached
        assert freshness == "cached"

    def test_labels_cached_fallback_when_the_live_read_fails(self, capsys):
        state = {**MINIMAL_STATE, "profile": "explicit-profile"}
        cached = {"enabled_agents": {"claude": {}}}
        with (
            patch("ucode.cli.get_databricks_token", return_value="token"),
            patch("ucode.cli.get_managed_config", return_value=(None, "HTTP 500 [/x]")),
        ):
            assert cli_mod._live_status_managed_state(state, cached) == (cached, "cached")

        assert "configuration failed (HTTP 500 [/x]);" in capsys.readouterr().out


class TestSkillsEntrypoint:
    """Bare `ug skills` registers the schema-less MCP connection, then prints help."""

    @pytest.fixture(autouse=True)
    def _stub_install_cli(self):
        with patch("ucode.cli.install_databricks_cli") as mock_install:
            yield mock_install

    def test_first_run_configures_shows_help_and_create_note(self, _stub_install_cli):
        from ucode.databricks import SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION

        with patch("ucode.cli.configure_bare_skills_mcp_command", return_value=True) as mock_conf:
            result = runner.invoke(app, ["skills"])

        assert result.exit_code == 0, result.output
        mock_conf.assert_called_once_with()
        _stub_install_cli.assert_called_once_with(minimum=SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION)
        output = _strip_ansi(result.output)
        assert "To create a skill" in output
        # Still prints the group help it always showed, and prints it before the MCP messages.
        assert "Usage:" in output
        assert output.index("Usage:") < output.index("To create a skill")
        for command in ("list", "add", "remove"):
            assert command in output

    def test_already_configured_omits_create_note(self):
        with patch("ucode.cli.configure_bare_skills_mcp_command", return_value=False):
            result = runner.invoke(app, ["skills"])

        assert result.exit_code == 0, result.output
        output = _strip_ansi(result.output)
        assert "To create a skill" not in output
        assert "Usage:" in output

    def test_subcommand_skips_entrypoint_configuration(self):
        with (
            patch("ucode.cli.configure_bare_skills_mcp_command") as mock_conf,
            patch("ucode.cli.list_configured_skills_command"),
        ):
            result = runner.invoke(app, ["skills", "list"])

        assert result.exit_code == 0, result.output
        mock_conf.assert_not_called()


class TestSkillsAddCommand:
    """`ucode skills add` is purely additive: `--via mcp` unions schemas into the
    connection scope, the default mode downloads."""

    @pytest.fixture(autouse=True)
    def _stub_install_cli(self):
        with patch("ucode.cli.install_databricks_cli") as mock_install:
            yield mock_install

    def test_requires_skills_mcp_cli_floor(self, _stub_install_cli):
        from ucode.databricks import SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION

        with patch("ucode.cli.add_skills_command"):
            result = runner.invoke(app, ["skills", "add", "--location", "a.b", "--via", "mcp"])
        assert result.exit_code == 0, result.output
        _stub_install_cli.assert_called_once_with(minimum=SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION)

    def test_mcp_flag_unions_locations(self):
        with patch("ucode.cli.add_skills_command") as mock_add:
            result = runner.invoke(app, ["skills", "add", "--location", "a.b", "--via", "mcp"])
        assert result.exit_code == 0, result.output
        mock_add.assert_called_once_with(["a.b"], agents=None)

    def test_comma_location_yields_multiple_schemas(self):
        with patch("ucode.cli.add_skills_command") as mock_add:
            result = runner.invoke(app, ["skills", "add", "--location", "a.b, c.d", "--via", "mcp"])
        assert result.exit_code == 0, result.output
        mock_add.assert_called_once_with(["a.b", "c.d"], agents=None)

    def test_default_mode_dispatches_download(self):
        with patch("ucode.cli.configure_location_skills_download_command") as mock_download:
            result = runner.invoke(app, ["skills", "add", "--location", "a.b", "--path", "/tmp/s"])
        assert result.exit_code == 0, result.output
        mock_download.assert_called_once_with(["a.b"], path="/tmp/s")

    def test_skills_download_fully_qualified_across_schemas(self):
        with patch("ucode.cli.configure_selected_skills_download_command") as mock_download:
            result = runner.invoke(app, ["skills", "add", "--names", "a.b.s1, c.d.s2"])
        assert result.exit_code == 0, result.output
        mock_download.assert_called_once_with(["a.b.s1", "c.d.s2"], None)

    def test_skills_thread_path_through(self):
        with patch("ucode.cli.configure_selected_skills_download_command") as mock_download:
            result = runner.invoke(app, ["skills", "add", "--names", "a.b.s1", "--path", "/tmp/s"])
        assert result.exit_code == 0, result.output
        mock_download.assert_called_once_with(["a.b.s1"], "/tmp/s")

    def test_skills_with_location_exit_1(self):
        with patch("ucode.cli.configure_selected_skills_download_command") as mock_download:
            result = runner.invoke(app, ["skills", "add", "--location", "a.b", "--names", "a.b.s1"])
        assert result.exit_code == 1
        assert "--names takes fully-qualified names; drop --location" in _strip_ansi(result.output)
        mock_download.assert_not_called()

    @pytest.mark.parametrize("skill", ["a.b", "a..s1", "a.b.c.d", "leaf"])
    def test_non_fully_qualified_skill_exit_1(self, skill):
        with patch("ucode.cli.configure_selected_skills_download_command") as mock_download:
            result = runner.invoke(app, ["skills", "add", "--names", skill])
        assert result.exit_code == 1
        assert "must be fully-qualified" in _strip_ansi(result.output)
        mock_download.assert_not_called()

    def test_without_location_non_interactive_exit_1(self):
        with (
            patch("ucode.cli._stdin_is_interactive", return_value=False),
            patch("ucode.cli.add_skills_command") as mock_add,
            patch("ucode.cli.configure_location_skills_download_command") as mock_download,
            patch("ucode.cli.configure_skills_download_picker_command") as mock_picker,
        ):
            result = runner.invoke(app, ["skills", "add"])
        assert result.exit_code == 1
        assert "--location is required" in _strip_ansi(result.output)
        mock_add.assert_not_called()
        mock_download.assert_not_called()
        mock_picker.assert_not_called()

    def test_no_args_interactive_opens_picker(self):
        with (
            patch("ucode.cli._stdin_is_interactive", return_value=True),
            patch("ucode.cli.configure_skills_download_picker_command") as mock_picker,
        ):
            result = runner.invoke(app, ["skills", "add"])
        assert result.exit_code == 0, result.output
        mock_picker.assert_called_once_with(path=None)

    def test_interactive_picker_passes_path(self):
        with (
            patch("ucode.cli._stdin_is_interactive", return_value=True),
            patch("ucode.cli.configure_skills_download_picker_command") as mock_picker,
        ):
            result = runner.invoke(app, ["skills", "add", "--path", "/tmp/s"])
        assert result.exit_code == 0, result.output
        mock_picker.assert_called_once_with(path="/tmp/s")

    def test_mcp_no_location_interactive_opens_schema_picker(self):
        with (
            patch("ucode.cli._stdin_is_interactive", return_value=True),
            patch("ucode.cli.configure_skills_mcp_picker_command") as mock_picker,
            patch("ucode.cli.configure_skills_download_picker_command") as mock_download,
        ):
            result = runner.invoke(app, ["skills", "add", "--via", "mcp"])
        assert result.exit_code == 0, result.output
        mock_picker.assert_called_once_with(agents=None)
        mock_download.assert_not_called()

    def test_mcp_no_location_non_interactive_exit_1(self):
        with (
            patch("ucode.cli._stdin_is_interactive", return_value=False),
            patch("ucode.cli.configure_skills_mcp_picker_command") as mock_picker,
        ):
            result = runner.invoke(app, ["skills", "add", "--via", "mcp"])
        assert result.exit_code == 1
        assert "--location is required" in _strip_ansi(result.output)
        mock_picker.assert_not_called()

    def test_mcp_picker_with_agents_forwards_scope(self):
        with (
            patch("ucode.cli._stdin_is_interactive", return_value=True),
            patch(
                "ucode.cli._configure_agents_for_mcp", return_value={"claude", "codex"}
            ) as configure,
            patch("ucode.cli.configure_skills_mcp_picker_command") as mock_picker,
        ):
            result = runner.invoke(
                app, ["skills", "add", "--via", "mcp", "--agents", "codex,claude"]
            )
        assert result.exit_code == 0, result.output
        configure.assert_called_once_with(["claude", "codex"])
        mock_picker.assert_called_once_with(agents={"claude", "codex"})

    def test_skills_bypass_picker_even_when_interactive(self):
        with (
            patch("ucode.cli._stdin_is_interactive", return_value=True),
            patch("ucode.cli.configure_skills_download_picker_command") as mock_picker,
            patch("ucode.cli.configure_selected_skills_download_command") as mock_download,
        ):
            result = runner.invoke(app, ["skills", "add", "--names", "a.b.s1"])
        assert result.exit_code == 0, result.output
        mock_picker.assert_not_called()
        mock_download.assert_called_once_with(["a.b.s1"], None)

    def test_skill_with_mcp_exit_1(self):
        with (
            patch("ucode.cli.add_skills_command") as mock_add,
            patch("ucode.cli.configure_selected_skills_download_command") as mock_download,
        ):
            result = runner.invoke(app, ["skills", "add", "--via", "mcp", "--names", "a.b.s1"])
        assert result.exit_code == 1
        assert "--names" in _strip_ansi(result.output)
        mock_add.assert_not_called()
        mock_download.assert_not_called()

    def test_path_with_mcp_exit_1(self):
        with patch("ucode.cli.add_skills_command") as mock_add:
            result = runner.invoke(
                app, ["skills", "add", "--location", "a.b", "--via", "mcp", "--path", "/tmp/s"]
            )
        assert result.exit_code == 1
        assert "--path" in _strip_ansi(result.output)
        mock_add.assert_not_called()

    def test_malformed_location_exit_1(self):
        with patch("ucode.cli.add_skills_command") as mock_add:
            result = runner.invoke(app, ["skills", "add", "--location", "a.b.c", "--via", "mcp"])
        assert result.exit_code == 1
        assert "--location" in _strip_ansi(result.output)
        mock_add.assert_not_called()

    def test_agents_scope_delegates_to_helper_and_forwards_returned_scope(self):
        with (
            patch(
                "ucode.cli._configure_agents_for_mcp", return_value={"claude", "codex"}
            ) as configure,
            patch("ucode.cli.add_skills_command") as mock_add,
        ):
            result = runner.invoke(
                app,
                ["skills", "add", "--location", "a.b", "--via", "mcp", "--agents", "codex,claude"],
            )

        assert result.exit_code == 0, result.output
        configure.assert_called_once_with(["claude", "codex"])
        mock_add.assert_called_once_with(["a.b"], agents={"claude", "codex"})

    def test_empty_agents_folds_to_global_scope(self):
        with (
            patch("ucode.cli._configure_agents_for_mcp") as configure,
            patch("ucode.cli.add_skills_command") as mock_add,
        ):
            result = runner.invoke(
                app,
                ["skills", "add", "--location", "a.b", "--via", "mcp", "--agents", ","],
            )

        assert result.exit_code == 0, result.output
        configure.assert_not_called()
        mock_add.assert_called_once_with(["a.b"], agents=None)

    def test_agents_is_rejected_for_download_mode(self):
        with patch("ucode.cli.configure_location_skills_download_command") as mock_download:
            result = runner.invoke(
                app, ["skills", "add", "--location", "a.b", "--agents", "claude"]
            )

        assert result.exit_code == 1
        assert "--agents is only supported with --via mcp" in _strip_ansi(result.output)
        mock_download.assert_not_called()


class TestConfigureAgentsForMcp:
    def test_records_mcp_clients_without_configuring_models(self):
        with (
            patch("ucode.cli.load_state", return_value={"workspace": "https://ws"}),
            patch("ucode.cli.available_mcp_clients", return_value=["claude", "codex"]),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
            patch("ucode.cli.save_state") as mock_save,
        ):
            scope = cli_mod._configure_agents_for_mcp(["claude", "codex"])

        assert scope == {"claude", "codex"}
        mock_cfg.assert_not_called()
        assert mock_save.call_args.args[0]["mcp_clients"] == ["claude", "codex"]

    def test_all_configured_skips_bootstrap(self):
        with (
            patch("ucode.cli.load_state", return_value={"workspace": "https://ws"}),
            patch("ucode.cli.available_mcp_clients", return_value=["claude", "codex"]),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            scope = cli_mod._configure_agents_for_mcp(["claude", "codex"])

        assert scope == {"claude", "codex"}
        mock_cfg.assert_not_called()

    def test_workspace_entries_select_workspace_without_bootstrap(self):
        entries = [("https://ws", None)]
        with (
            patch("ucode.cli.set_current_workspace") as mock_switch,
            patch("ucode.cli.load_full_state", return_value={"workspaces": {}}),
            patch("ucode.cli.load_state", return_value={}),
            patch("ucode.cli.available_mcp_clients", return_value=["claude"]),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            cli_mod._configure_agents_for_mcp(["claude"], entries)

        mock_switch.assert_called_once_with("https://ws")
        mock_cfg.assert_not_called()

    def test_known_workspace_with_ready_agents_switches_without_bootstrap(self):
        entries = [("https://ws", None)]
        with (
            patch("ucode.cli.set_current_workspace") as mock_switch,
            patch("ucode.cli.load_full_state", return_value={"workspaces": {"https://ws": {}}}),
            patch("ucode.cli.load_state", return_value={"workspace": "https://ws"}),
            patch("ucode.cli.available_mcp_clients", return_value=["claude", "cursor"]),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
            patch("ucode.cli._configure_shared_workspace_states") as mock_states,
        ):
            scope = cli_mod._configure_agents_for_mcp(["claude", "cursor"], entries)

        assert scope == {"claude", "cursor"}
        mock_switch.assert_called_once_with("https://ws")
        mock_cfg.assert_not_called()
        mock_states.assert_not_called()

    def test_cursor_on_unseen_workspace_is_mcp_only(self):
        entries = [("https://ws", None)]
        with (
            patch("ucode.cli.set_current_workspace"),
            patch("ucode.cli.load_full_state", return_value={"workspaces": {}}),
            patch("ucode.cli.load_state", return_value={}),
            patch("ucode.cli.available_mcp_clients", return_value=["cursor"]),
            patch("ucode.cli._prompt_for_configuration") as mock_prompt,
            patch("ucode.cli._configure_shared_workspace_states") as mock_states,
        ):
            scope = cli_mod._configure_agents_for_mcp(["cursor"], entries)

        assert scope == {"cursor"}
        mock_prompt.assert_not_called()
        mock_states.assert_not_called()

    def test_missing_mcp_only_cli_errors_instead_of_prompting(self):
        with (
            patch("ucode.cli.load_state", return_value={}),
            patch("ucode.cli.available_mcp_clients", return_value=[]),
            patch("ucode.cli._prompt_for_configuration") as mock_prompt,
            pytest.raises(RuntimeError, match="cursor-agent"),
        ):
            cli_mod._configure_agents_for_mcp(["cursor"])

        mock_prompt.assert_not_called()

    def test_other_clients_without_cli_still_fail_before_prompt(self):
        with (
            patch("ucode.cli.load_state", return_value={}),
            patch("ucode.cli.available_mcp_clients", return_value=[]),
            patch("ucode.cli._prompt_for_configuration") as prompt,
            pytest.raises(RuntimeError, match="Not installed or not set up: GitHub Copilot"),
        ):
            cli_mod._configure_agents_for_mcp(["copilot"])

        prompt.assert_not_called()

    def test_config_writable_client_without_cli_is_accepted(self):
        # Gemini joins Claude and Codex: its user MCP config is written directly, so naming it
        # needs no CLI on PATH.
        saved: dict = {}
        with (
            patch("ucode.cli.load_state", return_value={"workspace": "https://w.com"}),
            patch("ucode.cli.load_full_state", return_value={"workspaces": {}}),
            patch("ucode.cli.available_mcp_clients", return_value=[]),
            patch("ucode.cli.save_state", lambda state: saved.update(state)),
            patch("ucode.cli._prompt_for_configuration") as prompt,
        ):
            assert cli_mod._configure_agents_for_mcp(["gemini"]) == {"gemini"}

        prompt.assert_not_called()
        assert saved["mcp_clients"] == ["gemini"]


class TestMcpAddWorkspace:
    def test_workspace_flag_forwarded_to_agent_setup(self):
        with (
            patch("ucode.cli._configure_agents_for_mcp", return_value={"cursor"}) as configure,
            patch("ucode.cli.add_mcp_command") as mock_add,
        ):
            result = runner.invoke(
                app,
                [
                    "mcp",
                    "add",
                    "--agents",
                    "cursor",
                    "--names",
                    "a.b.c",
                    "--workspace",
                    "https://ws",
                ],
            )

        assert result.exit_code == 0, result.output
        configure.assert_called_once_with(["cursor"], [("https://ws", None)])
        mock_add.assert_called_once_with(location=None, services={"a.b.c"}, agents={"cursor"})

    def test_ug_workspace_env_used_when_no_flag(self, monkeypatch):
        monkeypatch.setenv("UG_WORKSPACE", "https://ws")
        with (
            patch("ucode.cli._configure_agents_for_mcp", return_value={"cursor"}) as configure,
            patch("ucode.cli.add_mcp_command"),
        ):
            result = runner.invoke(app, ["mcp", "add", "--agents", "cursor", "--names", "a.b.c"])

        assert result.exit_code == 0, result.output
        configure.assert_called_once_with(["cursor"], [("https://ws", None)])

    def test_new_workspace_without_agents_explains_selection(self):
        with patch("ucode.cli.add_mcp_command") as mock_add:
            result = runner.invoke(
                app, ["mcp", "add", "--names", "a.b.c", "--workspace", "https://ws"]
            )

        assert result.exit_code == 1
        assert "Pass --agents to select" in _strip_ansi(result.output)
        mock_add.assert_not_called()

    def test_workspace_and_profile_together_exit_1(self):
        with patch("ucode.cli.add_mcp_command") as mock_add:
            result = runner.invoke(
                app,
                ["mcp", "add", "--agents", "cursor", "--workspace", "https://ws", "--profile", "P"],
            )

        assert result.exit_code == 1
        assert "not both" in _strip_ansi(result.output)
        mock_add.assert_not_called()


class TestMcpAddWorkspaceState:
    """`ug mcp add --agents` against real (temporary) state, so persisted side effects show."""

    WS_A = "https://ws-a.cloud.databricks.com"
    WS_B = "https://ws-b.cloud.databricks.com"

    @pytest.fixture(autouse=True)
    def _real_state_writes(self):
        # Undo `no_state_writes`; conftest already points the state file at tmp_path.
        with (
            patch("ucode.state.save_state", real_save_state),
            patch("ucode.cli.save_state", real_save_state),
        ):
            yield

    @staticmethod
    def _save_workspace(workspace: str, **extra) -> None:
        real_save_state({"workspace": workspace, "available_tools": ["codex"], **extra})

    @pytest.mark.parametrize("agent", ["claude", "codex"])
    def test_explicit_config_writable_client_needs_no_cli(self, agent):
        from ucode.mcp import setup_mcp_clients
        from ucode.state import load_state

        selected = []

        def register(**kwargs):
            selected.append(
                setup_mcp_clients(
                    load_state(),
                    "MCP servers",
                    agents=kwargs["agents"],
                    require_auth=False,
                    purge_foreign=False,
                )[2]
            )

        with (
            patch("ucode.cli.available_mcp_clients", return_value=[]),
            patch("ucode.mcp.available_mcp_clients", return_value=[]),
            patch("ucode.cli.add_mcp_command", side_effect=register),
            patch("ucode.cli._sync_claude_cowork_plugin"),
        ):
            result = runner.invoke(
                app,
                ["mcp", "add", "--agents", agent, "--names", "a.b.c", "--workspace", self.WS_B],
            )

        assert result.exit_code == 0, result.output
        assert selected == [[agent]]
        assert load_state()["mcp_clients"] == [agent]

    def test_first_mcp_add_selects_its_workspace(self):
        from ucode.state import load_full_state

        with (
            patch("ucode.cli.available_mcp_clients", return_value=["codex"]),
            patch("ucode.cli.add_mcp_command") as add_mcp,
            patch("ucode.cli._sync_claude_cowork_plugin"),
        ):
            result = runner.invoke(
                app,
                ["mcp", "add", "--agents", "codex", "--names", "a.b.c", "--workspace", self.WS_B],
            )

        assert result.exit_code == 0, result.output
        add_mcp.assert_called_once()
        assert load_full_state()["current_workspace"] == self.WS_B

    def test_mcp_add_preserves_selected_workspace_id_without_workspace_flag(self):
        from ucode.state import current_workspace_key, load_full_state

        key = f"{self.WS_A}?w=111"
        self._save_workspace(self.WS_A, workspace_id="111")
        with (
            patch("ucode.cli.available_mcp_clients", return_value=["codex"]),
            patch("ucode.cli.add_mcp_command") as add_mcp,
            patch("ucode.cli._sync_claude_cowork_plugin"),
        ):
            result = runner.invoke(app, ["mcp", "add", "--agents", "codex", "--names", "a.b.c"])

        assert result.exit_code == 0, result.output
        add_mcp.assert_called_once()
        full = load_full_state()
        assert current_workspace_key(full) == key
        assert full["workspaces"][key]["mcp_clients"] == ["codex"]

    def test_profile_used_for_auth_when_workspace_already_ready(self):
        from ucode.mcp import setup_mcp_clients
        from ucode.state import load_state

        self._save_workspace(self.WS_A, profile="OLD")
        profiles = [{"name": "OLD", "host": self.WS_A}, {"name": "NEW", "host": self.WS_A}]

        def register(**kwargs):
            setup_mcp_clients(load_state(), "MCP servers", agents=kwargs["agents"])

        with (
            patch("ucode.cli.list_profile_entries", return_value=profiles),
            patch("ucode.cli.available_mcp_clients", return_value=["codex"]),
            patch("ucode.mcp.available_mcp_clients", return_value=["codex"]),
            patch("ucode.mcp.purge_cross_workspace_mcp_residue"),
            patch("ucode.mcp.ensure_databricks_auth") as mock_auth,
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
            patch("ucode.cli.add_mcp_command", side_effect=register),
        ):
            result = runner.invoke(
                app, ["mcp", "add", "--agents", "codex", "--names", "a.b.c", "--profile", "NEW"]
            )

        assert result.exit_code == 0, result.output
        mock_cfg.assert_not_called()
        mock_auth.assert_called_once_with(self.WS_A, "NEW")
        assert load_state()["profile"] == "NEW"

    def test_new_profile_drops_saved_pat_mode(self):
        from ucode.state import load_state

        self._save_workspace(self.WS_A, profile="OLD", use_pat=True)
        profiles = [{"name": "OLD", "host": self.WS_A}, {"name": "NEW", "host": self.WS_A}]
        with patch("ucode.cli.list_profile_entries", return_value=profiles):
            cli_mod._configure_agents_for_mcp([], [(self.WS_A, "NEW")])

        state = load_state()
        assert state["profile"] == "NEW"
        assert "use_pat" not in state

    def test_second_workspace_add_requires_explicit_workspace_switch(self):
        from ucode.state import load_full_state

        self._save_workspace(self.WS_A, profile="A", mcp_servers=[{"name": "existing"}])
        before = load_full_state()["workspaces"][self.WS_A].copy()
        with (
            patch("ucode.cli.available_mcp_clients", return_value=["claude", "codex"]),
            patch("ucode.cli.configure_workspace_command") as configure_models,
            patch("ucode.cli._configure_shared_workspace_states") as configure_workspace,
            patch("ucode.cli.add_mcp_command") as add_mcp,
            patch("ucode.cli._sync_claude_cowork_plugin") as sync_cowork,
        ):
            result = runner.invoke(
                app,
                [
                    "mcp",
                    "add",
                    "--agents",
                    "claude,codex",
                    "--names",
                    "a.b.c",
                    "--workspace",
                    self.WS_B,
                ],
            )

        assert result.exit_code == 1, result.output
        assert f"configure --workspace {self.WS_B}" in _strip_ansi(result.output)
        configure_models.assert_not_called()
        configure_workspace.assert_not_called()
        sync_cowork.assert_not_called()
        add_mcp.assert_not_called()
        full = load_full_state()
        assert full["current_workspace"] == self.WS_A
        assert full["workspaces"][self.WS_A] == before
        assert self.WS_B not in full["workspaces"]

    @pytest.mark.parametrize("use_env", [False, True])
    def test_second_workspace_without_agents_uses_its_existing_mcp_clients(
        self, monkeypatch, use_env
    ):
        from ucode.state import load_full_state

        self._save_workspace(self.WS_B, mcp_clients=["codex"])
        self._save_workspace(self.WS_A)
        if use_env:
            monkeypatch.setenv("UG_WORKSPACE", self.WS_B)
        args = ["mcp", "add", "--names", "a.b.c"]
        if not use_env:
            args += ["--workspace", self.WS_B]
        with (
            patch("ucode.cli.available_mcp_clients", return_value=["codex"]),
            patch("ucode.cli.add_mcp_command") as add_mcp,
            patch("ucode.cli.configure_workspace_command") as configure_models,
        ):
            result = runner.invoke(app, args)

        assert result.exit_code == 1, result.output
        assert f"configure --workspace {self.WS_B}" in _strip_ansi(result.output)
        add_mcp.assert_not_called()
        configure_models.assert_not_called()
        assert load_full_state()["current_workspace"] == self.WS_A
        assert load_full_state()["workspaces"][self.WS_B]["mcp_clients"] == ["codex"]

    def test_failed_setup_with_no_previous_workspace_clears_current(self):
        from ucode.state import load_full_state

        with (
            patch("ucode.cli.available_mcp_clients", return_value=["codex"]),
            patch("ucode.cli.save_state", side_effect=RuntimeError("boom")),
            pytest.raises(RuntimeError, match="boom"),
        ):
            cli_mod._configure_agents_for_mcp(["codex"], [(self.WS_B, None)])

        assert load_full_state()["current_workspace"] is None

    @pytest.mark.parametrize(
        ("error", "exit_code"), [(RuntimeError("boom"), 1), (KeyboardInterrupt(), 130)]
    )
    def test_failed_same_workspace_add_preserves_workspace(self, error, exit_code):
        from ucode.state import load_full_state

        self._save_workspace(self.WS_A)
        with (
            patch("ucode.cli.available_mcp_clients", return_value=["codex"]),
            patch("ucode.cli.add_mcp_command", side_effect=error) as mock_add,
        ):
            result = runner.invoke(
                app,
                ["mcp", "add", "--agents", "codex", "--names", "a.b.c", "--workspace", self.WS_A],
            )

        assert result.exit_code == exit_code, result.output
        mock_add.assert_called_once()
        full = load_full_state()
        assert full["current_workspace"] == self.WS_A
        assert self.WS_B not in full["workspaces"]


class TestMcpAddRootWorkspace:
    """`ug --workspace <url> mcp add ...` is forwarded rather than silently ignored."""

    def test_root_workspace_forwarded_to_agent_setup(self):
        with (
            patch("ucode.cli._configure_agents_for_mcp", return_value={"codex"}) as configure,
            patch("ucode.cli.add_mcp_command"),
        ):
            result = runner.invoke(
                app,
                [
                    "--workspace",
                    "https://ws",
                    "mcp",
                    "add",
                    "--agents",
                    "codex",
                    "--names",
                    "a.b.c",
                ],
            )

        assert result.exit_code == 0, result.output
        configure.assert_called_once_with(["codex"], [("https://ws", None)])

    def test_same_workspace_in_both_positions_is_accepted(self):
        with (
            patch("ucode.cli._configure_agents_for_mcp", return_value={"codex"}) as configure,
            patch("ucode.cli.add_mcp_command"),
        ):
            result = runner.invoke(
                app,
                [
                    "--workspace",
                    "https://ws",
                    "mcp",
                    "add",
                    "--agents",
                    "codex",
                    "--workspace",
                    "https://ws/",
                ],
            )

        assert result.exit_code == 0, result.output
        configure.assert_called_once_with(["codex"], [("https://ws", None)])

    @pytest.mark.parametrize(
        ("extra", "message"),
        [
            (["--agents", "codex", "--workspace", "https://other"], "two different --workspace"),
            (["--agents", "codex", "--profile", "P"], "not both"),
            (["--names", "a.b.c"], "Pass --agents to select"),
        ],
    )
    def test_root_workspace_conflicts_exit_1(self, extra, message):
        with patch("ucode.cli.add_mcp_command") as mock_add:
            result = runner.invoke(app, ["--workspace", "https://ws", "mcp", "add", *extra])

        assert result.exit_code == 1
        assert message in _strip_ansi(result.output)
        mock_add.assert_not_called()


class TestSkillsRemoveCommand:
    """`ug skills remove`: `--via mcp` drops MCP scopes, the default mode deletes downloads."""

    @pytest.fixture(autouse=True)
    def _stub_install_cli(self):
        with patch("ucode.cli.install_databricks_cli") as mock_install:
            yield mock_install

    def test_requires_skills_mcp_cli_floor(self, _stub_install_cli):
        from ucode.databricks import SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION

        with patch("ucode.cli.remove_downloaded_skills_command"):
            result = runner.invoke(app, ["skills", "remove", "--location", "a.b"])
        assert result.exit_code == 0, result.output
        _stub_install_cli.assert_called_once_with(minimum=SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION)

    def test_mcp_remove_no_location_interactive_opens_picker(self):
        with (
            patch("ucode.cli._stdin_is_interactive", return_value=True),
            patch("ucode.cli.remove_skills_command") as remove,
        ):
            result = runner.invoke(app, ["skills", "remove", "--via", "mcp"])

        assert result.exit_code == 0, result.output
        remove.assert_called_once_with(agents=None)

    def test_mcp_remove_forwards_agent_scope(self):
        with (
            patch("ucode.cli._stdin_is_interactive", return_value=True),
            patch("ucode.cli.remove_skills_command") as remove,
        ):
            result = runner.invoke(
                app, ["skills", "remove", "--via", "mcp", "--agents", "claude, codex"]
            )

        assert result.exit_code == 0, result.output
        remove.assert_called_once_with(agents={"claude", "codex"})

    def test_location_routes_to_download_remove(self):
        with patch("ucode.cli.remove_downloaded_skills_command") as mock_remove:
            result = runner.invoke(app, ["skills", "remove", "--location", "a.b, c.d"])
        assert result.exit_code == 0, result.output
        mock_remove.assert_called_once_with(["a.b", "c.d"], path=None)

    def test_location_with_path_narrows_base(self):
        with patch("ucode.cli.remove_downloaded_skills_command") as mock_remove:
            result = runner.invoke(app, ["skills", "remove", "--location", "a.b", "--path", "/abs"])
        assert result.exit_code == 0, result.output
        mock_remove.assert_called_once_with(["a.b"], path="/abs")

    def test_skills_routes_to_download_remove_by_name(self):
        with patch("ucode.cli.remove_downloaded_skills_command") as mock_remove:
            result = runner.invoke(app, ["skills", "remove", "--names", "a.b.s1, c.d.s2"])
        assert result.exit_code == 0, result.output
        mock_remove.assert_called_once_with([], ["a.b.s1", "c.d.s2"], path=None)

    def test_skills_with_path(self):
        with patch("ucode.cli.remove_downloaded_skills_command") as mock_remove:
            result = runner.invoke(app, ["skills", "remove", "--names", "a.b.s1", "--path", "/abs"])
        assert result.exit_code == 0, result.output
        mock_remove.assert_called_once_with([], ["a.b.s1"], path="/abs")

    def test_skills_with_location_exit_1(self):
        with patch("ucode.cli.remove_downloaded_skills_command") as mock_remove:
            result = runner.invoke(
                app, ["skills", "remove", "--names", "a.b.s1", "--location", "a.b"]
            )
        assert result.exit_code == 1
        assert "--names takes fully-qualified names; drop --location" in _strip_ansi(result.output)
        mock_remove.assert_not_called()

    @pytest.mark.parametrize("skill", ["a.b", "a..s1", "a.b.c.d", "leaf"])
    def test_non_fully_qualified_skill_exit_1(self, skill):
        with patch("ucode.cli.remove_downloaded_skills_command") as mock_remove:
            result = runner.invoke(app, ["skills", "remove", "--names", skill])
        assert result.exit_code == 1
        assert "must be fully-qualified" in _strip_ansi(result.output)
        mock_remove.assert_not_called()

    def test_no_args_interactive_opens_picker(self):
        with (
            patch("ucode.cli._stdin_is_interactive", return_value=True),
            patch("ucode.cli.remove_downloaded_skills_command") as mock_remove,
        ):
            result = runner.invoke(app, ["skills", "remove"])
        assert result.exit_code == 0, result.output
        mock_remove.assert_called_once_with([], path=None)

    def test_no_args_non_interactive_exit_1(self):
        with (
            patch("ucode.cli._stdin_is_interactive", return_value=False),
            patch("ucode.cli.remove_downloaded_skills_command") as mock_remove,
        ):
            result = runner.invoke(app, ["skills", "remove"])
        assert result.exit_code == 1
        assert "--location or --names is required" in _strip_ansi(result.output)
        mock_remove.assert_not_called()

    def test_path_without_location_exit_1(self):
        with patch("ucode.cli.remove_downloaded_skills_command") as mock_remove:
            result = runner.invoke(app, ["skills", "remove", "--path", "/abs"])
        assert result.exit_code == 1
        assert "--path is only supported with --location or --names" in _strip_ansi(result.output)
        mock_remove.assert_not_called()

    def test_agents_without_mcp_exit_1(self):
        with patch("ucode.cli.remove_downloaded_skills_command") as mock_remove:
            result = runner.invoke(app, ["skills", "remove", "--agents", "claude"])
        assert result.exit_code == 1
        assert "--agents is only supported with --via mcp" in _strip_ansi(result.output)
        mock_remove.assert_not_called()

    def test_mcp_with_location_routes_to_location_removal(self):
        with patch("ucode.cli.remove_skills_locations_command") as remove:
            result = runner.invoke(
                app, ["skills", "remove", "--via", "mcp", "--location", "a.b, c.d"]
            )
        assert result.exit_code == 0, result.output
        remove.assert_called_once_with(["a.b", "c.d"], agents=None)

    def test_mcp_with_location_forwards_agent_scope(self):
        with patch("ucode.cli.remove_skills_locations_command") as remove:
            result = runner.invoke(
                app,
                [
                    "skills",
                    "remove",
                    "--via",
                    "mcp",
                    "--location",
                    "a.b",
                    "--agents",
                    "claude, codex",
                ],
            )
        assert result.exit_code == 0, result.output
        remove.assert_called_once_with(["a.b"], agents={"claude", "codex"})

    def test_mcp_no_location_non_interactive_exit_1(self):
        with (
            patch("ucode.cli._stdin_is_interactive", return_value=False),
            patch("ucode.cli.remove_skills_command") as remove,
            patch("ucode.cli.remove_skills_locations_command") as remove_locations,
        ):
            result = runner.invoke(app, ["skills", "remove", "--via", "mcp"])
        assert result.exit_code == 1
        assert "--location is required" in _strip_ansi(result.output)
        remove.assert_not_called()
        remove_locations.assert_not_called()

    def test_mcp_malformed_location_exit_1(self):
        with patch("ucode.cli.remove_skills_locations_command") as remove:
            result = runner.invoke(app, ["skills", "remove", "--via", "mcp", "--location", "a.b.c"])
        assert result.exit_code == 1
        assert "--location" in _strip_ansi(result.output)
        remove.assert_not_called()

    def test_mcp_with_path_exit_1(self):
        with patch("ucode.cli.remove_skills_locations_command") as remove:
            result = runner.invoke(app, ["skills", "remove", "--via", "mcp", "--path", "/abs"])
        assert result.exit_code == 1
        assert "--path" in _strip_ansi(result.output)
        remove.assert_not_called()

    def test_mcp_with_skills_exit_1(self):
        with patch("ucode.cli.remove_skills_locations_command") as remove:
            result = runner.invoke(app, ["skills", "remove", "--via", "mcp", "--names", "a.b.s1"])
        assert result.exit_code == 1
        assert "--names" in _strip_ansi(result.output)
        remove.assert_not_called()


class TestManagedSkills:
    """Managed skills are downloaded at `ug configure` (alongside MCP registration), not on the
    launch hot path, so `ug <agent>` makes no per-launch skill-discovery calls."""

    def _launch(self, monkeypatch, *, managed):
        state = dict(MINIMAL_STATE)
        monkeypatch.setattr("ucode.cli.get_model_recommendation", lambda ws, tok: (None, None))
        with (
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.apply_pat_environment"),
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch("ucode.cli.configure_tool", return_value=state),
            patch("ucode.cli.get_databricks_token", return_value="tok"),
            patch("ucode.cli._fetch_managed_config", return_value=(managed, False)),
            patch("ucode.cli.launch_agent"),
            patch(
                "ucode.cli.reconcile_managed_skills", return_value=(["pr-review"], [])
            ) as mock_dl,
        ):
            result = runner.invoke(app, ["claude"])
        return result, state, mock_dl

    def test_launch_does_not_reconcile_managed_skills(self, monkeypatch):
        # Skills are reconciled at `ug configure`; the launch path must not re-fetch them, so a
        # managed config's `names` never triggers per-launch get_skill calls.
        managed = {
            "enabled_agents": {"claude": {}},
            "skills": {"names": ["main.default.pr-review", "ml.prod.test-writer"]},
        }
        result, _state, mock_dl = self._launch(monkeypatch, managed=managed)

        assert result.exit_code == 0, result.output
        mock_dl.assert_not_called()

    def test_configure_passes_managed_to_reconcile(self):
        with patch("ucode.cli.reconcile_managed_skills", return_value=([], [])) as mock_dl:
            from ucode import cli

            cli._configure_managed_skills({"skills": {"names": ["a.b.c"]}})

        mock_dl.assert_called_once_with({"skills": {"names": ["a.b.c"]}})

    def test_no_managed_config_reconciles_empty(self):
        # No managed config still reconciles, so a prior workspace's managed skills are removed.
        with patch("ucode.cli.reconcile_managed_skills", return_value=([], [])) as mock_dl:
            from ucode import cli

            cli._configure_managed_skills(None)

        mock_dl.assert_called_once_with({})

    def test_failure_never_blocks_configure(self):
        # A RuntimeError (auth/discovery) or OSError (disk) must not abort configure.
        for exc in (RuntimeError("no auth"), OSError("read-only file system")):
            with patch("ucode.cli.reconcile_managed_skills", side_effect=exc):
                from ucode import cli

                cli._configure_managed_skills(
                    {"skills": {"unity_catalog_location": "main.default"}}
                )


class TestStatusSkillsSection:
    def _run(self, state, counts=None):
        with (
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli._live_status_managed_state", return_value=(None, "live")),
            patch("ucode.cli._live_status_model_state", return_value=(state, "live")),
            patch("ucode.cli.configured_skill_counts_by_agent", return_value=counts or {}),
        ):
            return runner.invoke(app, ["status"])

    def test_shows_zero_when_no_skills(self):
        result = self._run(MINIMAL_STATE)
        assert result.exit_code == 0, result.output
        flat = re.sub(r"\s+", " ", _strip_ansi(result.output))
        assert "Skills: 0" in flat
        assert "Skills MCP" not in flat

    def test_shows_one_combined_count_per_agent(self):
        result = self._run(MINIMAL_STATE, counts={"claude": 4, "codex": 3, "gemini": 2})
        assert result.exit_code == 0, result.output
        flat = re.sub(r"\s+", " ", _strip_ansi(result.output))
        assert "Skills: 4" in flat
        assert "Skills: 3" in flat
        assert "Skills: 2" in flat

    def test_only_configured_agents_show_a_skills_count(self):
        state = {**MINIMAL_STATE, "available_tools": ["claude"]}
        result = self._run(state, counts={"claude": 1})
        assert result.exit_code == 0, result.output
        flat = re.sub(r"\s+", " ", _strip_ansi(result.output))
        assert "Skills: 1" in flat
        assert flat.count("Skills:") == 1

    def test_skills_entry_absent_from_per_client_mcp_lines(self):
        state = {
            **MINIMAL_STATE,
            "mcp_servers": [
                {
                    "name": "github-mcp",
                    "url": "https://example.databricks.com/api/2.0/mcp/external/github-mcp",
                    "auth": "env:OAUTH_TOKEN",
                    "clients": ["claude"],
                },
                {
                    "name": "databricks-skill-registry",
                    "kind": "skills",
                    "skill_locations": ["main.default"],
                    "url": "https://example.databricks.com/ai-gateway/skills/?schema=main.default",
                    "auth": "env:OAUTH_TOKEN",
                    "clients": ["claude"],
                },
            ],
        }
        result = self._run(state)
        assert result.exit_code == 0, result.output
        out = _strip_ansi(result.output)
        # The skills registry is never counted as a general MCP server.
        for line in out.splitlines():
            if "MCP servers:" in line:
                assert "databricks-skill-registry" not in line
        assert "MCP servers: 1" in re.sub(r"\s+", " ", out)


class TestAntigravityAllowAllProviderModel:
    _STATE = {**MINIMAL_STATE, "workspace": "https://ws.databricks.com"}

    def _run(self, monkeypatch, service, answer="gemini-4-argon"):
        monkeypatch.setattr(
            cli_mod, "resolve_provider_service", lambda tool, name, ws, token: (service, None)
        )
        asked = []
        monkeypatch.setattr(
            cli_mod,
            "prompt_for_text",
            lambda message, required=False: asked.append(message) or answer,
        )
        monkeypatch.setattr(cli_mod, "save_state", lambda state: None)
        state = cli_mod._prompt_allow_all_provider_model(
            "antigravity", dict(self._STATE), "c.s.g", "token"
        )
        return state, asked

    def test_asks_for_a_start_model_when_the_service_declares_none(self, monkeypatch):
        state, asked = self._run(monkeypatch, {"targets": [], "allow_all_targets": True})

        assert state["antigravity_provider_model"] == "gemini-4-argon"
        assert asked and "Antigravity CLI" in asked[0]

    @pytest.mark.parametrize(
        "service",
        [
            {"targets": ["gemini-3.8-flash"], "allow_all_targets": True},
            {"targets": [], "allow_all_targets": False},
        ],
    )
    def test_does_not_ask_when_a_target_can_be_pinned_or_none_is_allowed(
        self, monkeypatch, service
    ):
        state, asked = self._run(monkeypatch, service)

        assert asked == []
        assert "antigravity_provider_model" not in state

    def test_cancelling_the_prompt_stops_configure(self, monkeypatch):
        with pytest.raises(KeyboardInterrupt):
            self._run(monkeypatch, {"targets": [], "allow_all_targets": True}, answer=None)


class TestRevert:
    @pytest.fixture(autouse=True)
    def _stub_desktop_revert(self):
        # Real Desktop revert edits the developer's Desktop profile, Cowork, Claude Code
        # plugin, and MDM state; the Desktop test modules cover that behavior.
        with patch("ucode.agents.desktop.setup.revert_desktop", return_value="unchanged"):
            yield

    def test_invalid_routing_config_does_not_block_revert(self, monkeypatch):
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "unsupported_v99")
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        previous = dict(os.environ)
        with patch("ucode.cli.revert", return_value=0) as revert:
            result = runner.invoke(app, ["revert"])

        assert result.exit_code == 0, result.output
        revert.assert_called_once_with()
        assert dict(os.environ) == previous

    def test_a_failed_copilot_session_sweep_does_not_stop_revert(self):
        cleared: list[bool] = []

        with (
            patch("ucode.cli.load_state", return_value=dict(MINIMAL_STATE)),
            patch("ucode.cli.restore_file", return_value=False),
            patch("ucode.cli.revert_mcp_configs", return_value=McpRevertResult({}, False)),
            patch.object(
                cli_mod.copilot_agent,
                "sweep_session_registries",
                side_effect=PermissionError("read-only"),
            ),
            patch("ucode.cli.clear_state", side_effect=lambda: cleared.append(True)),
        ):
            result = runner.invoke(app, ["revert"])

        assert result.exit_code == 0, result.output
        assert "Could not remove leftover Copilot session files" in _strip_ansi(result.output)
        assert cleared == [True]

    def test_revert_prints_opencode_managed_settings_result(self):
        revert_opencode = MagicMock(return_value="removed")
        with (
            patch("ucode.cli.load_state", return_value=dict(MINIMAL_STATE)),
            patch("ucode.cli.restore_file", return_value=False),
            patch("ucode.cli.revert_mcp_configs", return_value=McpRevertResult({}, False)),
            patch("ucode.cli.clear_state"),
            patch(
                "ucode.published_agent_config.revert_opencode_native_config",
                revert_opencode,
            ),
        ):
            result = runner.invoke(app, ["revert"])

        output = re.sub(r"\s+", " ", _strip_ansi(result.output))
        assert result.exit_code == 0, result.output
        revert_opencode.assert_called_once_with()
        assert "OpenCode OS-managed settings: removed" in output

    @pytest.mark.parametrize("existed", [False, True])
    def test_antigravity_revert_keeps_skills_entries_added_after_configure(
        self, existed, monkeypatch, tmp_path
    ):
        from ucode.agents import antigravity

        monkeypatch.setattr(antigravity, "UG_AGENTS_SKILLS_DIR", tmp_path / ".agents/skills")
        skills = antigravity.AGY_SKILLS_CONFIG_PATH
        if existed:
            skills.parent.mkdir(parents=True)
            skills.write_text(json.dumps({"entries": [{"path": "/mine"}]}))
        antigravity.write_tool_config({**MINIMAL_STATE}, None)
        # skills.json is shared with the Antigravity app: the user adds to it after configure.
        config = json.loads(skills.read_text())
        config["entries"].append({"path": "/later"})
        skills.write_text(json.dumps(config))

        with (
            patch("ucode.cli.load_state", return_value=dict(MINIMAL_STATE)),
            patch("ucode.cli.revert_mcp_configs", return_value=McpRevertResult({}, False)),
            patch("ucode.cli.clear_state"),
        ):
            result = runner.invoke(app, ["revert"])

        assert result.exit_code == 0, result.output
        expected = [{"path": "/mine"}, {"path": "/later"}] if existed else [{"path": "/later"}]
        assert json.loads(skills.read_text()) == {"entries": expected}
        assert "Antigravity CLI config: restored" in _strip_ansi(result.output)

    def test_antigravity_revert_deletes_skills_file_it_created(self, monkeypatch, tmp_path):
        from ucode.agents import antigravity

        monkeypatch.setattr(antigravity, "UG_AGENTS_SKILLS_DIR", tmp_path / ".agents/skills")
        antigravity.write_tool_config({**MINIMAL_STATE}, None)

        with (
            patch("ucode.cli.load_state", return_value=dict(MINIMAL_STATE)),
            patch("ucode.cli.revert_mcp_configs", return_value=McpRevertResult({}, False)),
            patch("ucode.cli.clear_state"),
        ):
            result = runner.invoke(app, ["revert"])

        assert result.exit_code == 0, result.output
        assert not antigravity.AGY_SKILLS_CONFIG_PATH.exists()

    def test_reverts_mcp_configs_before_clearing_state(self):
        state = {
            **MINIMAL_STATE,
            "mcp_servers": [{"name": "github-mcp", "clients": ["claude"]}],
        }
        reverted_mcp: list[dict] = []
        cleared: list[bool] = []

        with (
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.restore_file", return_value=False),
            patch(
                "ucode.cli.revert_mcp_configs",
                side_effect=lambda loaded_state: (
                    reverted_mcp.append(loaded_state) or McpRevertResult({"claude": True}, False)
                ),
            ),
            patch("ucode.cli.clear_state", side_effect=lambda: cleared.append(True)),
        ):
            result = runner.invoke(app, ["revert"])

        assert result.exit_code == 0, result.output
        assert reverted_mcp == [state]
        assert cleared == [True]
        assert "Claude Code MCP config: restored" in result.output

    def test_desktop_revert_failure_is_actionable(self):
        with (
            patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
            patch("ucode.agents.desktop.setup.revert_desktop", return_value="failed"),
            patch("ucode.cli.revert_mcp_configs", return_value=McpRevertResult({}, False)),
            patch("ucode.cli.claude_agent.revert_managed_settings", return_value="unchanged"),
            patch("ucode.cli.codex_agent.revert_managed_config", return_value="unchanged"),
            patch("ucode.cli.restore_file", return_value=False),
            patch("ucode.cli.revert_legacy_shared_config", return_value=False),
            patch("ucode.cli.clear_state") as clear_state,
        ):
            result = runner.invoke(app, ["revert"])

        assert result.exit_code == 1
        clear_state.assert_not_called()
        assert "ug state retained" in result.output
        assert "Fix the Claude Desktop error and run ug revert again" in result.output

    def test_skipped_desktop_mdm_revert_still_completes(self):
        with (
            patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
            patch("ucode.agents.desktop.setup.revert_desktop", return_value="skipped"),
            patch("ucode.cli.revert_mcp_configs", return_value=McpRevertResult({}, False)),
            patch("ucode.cli.claude_agent.revert_managed_settings", return_value="unchanged"),
            patch("ucode.cli.codex_agent.revert_managed_config", return_value="unchanged"),
            patch("ucode.cli.restore_file", return_value=False),
            patch("ucode.cli.revert_legacy_shared_config", return_value=False),
            patch("ucode.cli.clear_state") as clear_state,
        ):
            result = runner.invoke(app, ["revert"])

        assert result.exit_code == 0, result.output
        clear_state.assert_called_once_with()
        assert "Claude Desktop profile: skipped" in result.output

    def test_vscode_revert_failure_is_reported_and_the_rest_still_reverts(self):
        with (
            patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
            patch("ucode.agents.desktop.setup.revert_desktop", return_value="unchanged"),
            patch("ucode.cli.revert_mcp_configs", return_value=McpRevertResult({}, False)),
            patch("ucode.cli.claude_agent.revert_managed_settings", return_value="unchanged"),
            patch("ucode.cli.codex_agent.revert_managed_config", return_value="unchanged"),
            patch("ucode.cli.revert_machine_policy", return_value="unchanged"),
            patch("ucode.cli.restore_file", return_value=False) as restore_file,
            patch("ucode.cli.revert_legacy_shared_config", return_value=False),
            patch("ucode.agents.vscode.revert", side_effect=RuntimeError("code timed out")),
            patch("ucode.cli.clear_state") as clear_state,
        ):
            result = runner.invoke(app, ["revert"])

        output = " ".join(result.output.split())
        assert result.exit_code == 0, result.output
        assert "Could not revert VS Code: code timed out" in output
        assert "VS Code extension: failed" in output
        assert restore_file.called
        clear_state.assert_called_once()

    @pytest.mark.parametrize("result", ["removed", "not set up", "failed: x"])
    def test_reports_the_copilot_app(self, result):
        with (
            patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
            patch("ucode.agents.desktop.setup.revert_desktop", return_value="unchanged"),
            patch("ucode.cli.revert_mcp_configs", return_value=McpRevertResult({}, False)),
            patch("ucode.cli.claude_agent.revert_managed_settings", return_value="unchanged"),
            patch("ucode.cli.codex_agent.revert_managed_config", return_value="unchanged"),
            patch("ucode.cli.revert_machine_policy", return_value="unchanged"),
            patch("ucode.cli.restore_file", return_value=False),
            patch("ucode.cli.revert_legacy_shared_config", return_value=False),
            patch("ucode.agents.desktop.setup.revert_copilot_app", return_value=result),
            patch("ucode.cli.clear_state"),
        ):
            outcome = runner.invoke(app, ["revert"])

        output = " ".join(outcome.output.split())
        assert outcome.exit_code == 0, outcome.output
        assert f"GitHub Copilot app: {result}" in output
        assert "keep the Databricks models" not in output


@pytest.mark.parametrize("args", [[], ["claude"], ["codex"]])
def test_unknown_routing_config_does_not_block_launch(monkeypatch, args):
    monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "unsupported_v99")
    previous = dict(os.environ)
    with (
        patch("ucode.cli._launch_tool") as launch,
        patch("ucode.cli._launch_managed_default") as launch_default,
        patch("ucode.cli.configure_shared_state") as configure,
    ):
        result = runner.invoke(app, args)

    assert result.exit_code == 0, result.output
    if args:
        launch.assert_called_once()
        launch_default.assert_not_called()
    else:
        launch.assert_not_called()
        launch_default.assert_called_once()
    configure.assert_not_called()
    assert dict(os.environ) == previous


class TestOtelProxyCommand:
    def test_reuses_cli_proxy_and_auth_for_the_configured_workspace(self):
        workspace = "https://configured.example"
        real_save_state({"workspace": workspace, "profile": "saved-profile"})
        real_save_state({"workspace": "https://other.example", "profile": "other-profile"})
        server, cache, client = MagicMock(), MagicMock(), MagicMock()
        with (
            patch(
                "ucode.gateway_proxy.start_otel_proxy", return_value=(server, cache, client)
            ) as start,
            patch("ucode.custom_oauth.get_databricks_token", return_value="fresh-token") as token,
        ):
            result = runner.invoke(app, ["otel-proxy", "--host", workspace, "--port", "43199"])
            assert start.call_args.args[1](True) == "fresh-token"
        assert result.exit_code == 0, result.output
        assert start.call_args.args[0] == workspace
        assert start.call_args.kwargs == {"port": 43199}
        token.assert_called_once_with(workspace, "saved-profile", force_refresh=True)
        server.serve_forever.assert_called_once()

    def test_model_service_relay_reuses_existing_relay(self):
        workspace = "https://configured.example"
        real_save_state({"workspace": workspace, "profile": "saved-profile"})
        cmd = [
            "otel-proxy",
            "--host",
            workspace,
            "--port",
            "43199",
            "--model-service-relay-port",
            "43198",
        ]
        with (
            patch(
                "ucode.gateway_proxy.start_otel_proxy",
                return_value=(MagicMock(), MagicMock(), MagicMock()),
            ),
            patch(
                "ucode.gateway_proxy.start_relay_proxy",
                return_value=(MagicMock(), MagicMock(), MagicMock()),
            ) as start,
            patch(
                "ucode.databricks.codex_model_service_relay_lookup",
                return_value=db_mod.RelayLookup.RELAYED,
            ) as lookup,
        ):
            result = runner.invoke(app, cmd)
            assert result.exit_code == 0, result.output
            assert start.call_args.args[0] == workspace
            assert start.call_args.args[2] == 43198
            assert start.call_args.kwargs["fallback_on_bind_error"] is False
            callback = start.call_args.kwargs["routes_to_subscription_relay"]
            assert callback("cat.s.seat", "workspace-token")
            lookup.assert_called_once_with(
                workspace, "workspace-token", "cat.s.seat", use_cache=True
            )
            start.reset_mock()
            assert runner.invoke(app, [*cmd, "--relay-port", "43197"]).exit_code == 1
            start.assert_not_called()
            start.side_effect = OSError("occupied")
            assert runner.invoke(app, cmd).exit_code == 1

    def test_relay_port_also_starts_the_codex_relay_proxy(self):
        workspace = "https://configured.example"
        real_save_state({"workspace": workspace, "profile": "saved-profile"})
        otel, relay = (
            (MagicMock(), MagicMock(), MagicMock()),
            (MagicMock(), MagicMock(), MagicMock()),
        )
        with (
            patch("ucode.gateway_proxy.start_otel_proxy", return_value=otel),
            patch("ucode.gateway_proxy.start_relay_proxy", return_value=relay) as start_relay,
            # Run the relay thread's target inline so its serve_forever call is deterministic.
            patch("ucode.cli.threading.Thread", lambda target, daemon: MagicMock(start=target)),
        ):
            result = runner.invoke(
                app,
                ["otel-proxy", "--host", workspace, "--relay-port", "43198", "--port", "43199"],
            )
        assert result.exit_code == 0, result.output
        assert start_relay.call_args.args[0] == workspace
        assert start_relay.call_args.args[2] == 43198
        assert start_relay.call_args.kwargs == {
            "agent": "codex",
            "fallback_on_bind_error": False,
            "routes_to_subscription_relay": None,
        }
        relay[0].serve_forever.assert_called_once()
        otel[0].serve_forever.assert_called_once()


class TestDoctorCommand:
    def test_invokes_doctor(self):
        with patch("ucode.doctor.doctor", return_value=0) as mock_doctor:
            result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 0, result.output
        mock_doctor.assert_called_once_with()

    def test_reports_runtime_error(self):
        with patch("ucode.doctor.doctor", side_effect=RuntimeError("boom")):
            result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 1
        assert "boom" in _strip_ansi(result.output)


class TestCopilotLaunchModel:
    MANAGED = {
        "enabled_agents": {"copilot": {"model_config": {"default_model": "system.ai.gpt-5-4"}}}
    }

    def test_managed_default_is_the_launch_model(self):
        with _launch_policy_patches(self.MANAGED) as calls:
            result = runner.invoke(app, ["copilot"])

        assert result.exit_code == 0, result.output
        assert calls["launch"].call_args.kwargs["options"].launch_model == "system.ai.gpt-5-4"

    @pytest.mark.parametrize(
        "model_source",
        [
            {"unity_catalog_location": "main.models"},
            {"model_provider_service": "main.default.mps"},
        ],
    )
    def test_managed_default_is_the_launch_model_under_a_managed_source(self, model_source):
        managed = {
            "enabled_agents": {
                "copilot": {"model_config": {"default_model": "gpt-5-4", **model_source}}
            }
        }
        with _launch_policy_patches(managed) as calls:
            result = runner.invoke(app, ["copilot"])

        assert result.exit_code == 0, result.output
        assert calls["launch"].call_args.kwargs["options"].launch_model == "gpt-5-4"

    @pytest.mark.parametrize(
        ("model_config", "expected_provider", "expected_location"),
        [
            (
                {"model_provider_service": "main.default.managed-mps"},
                "main.default.managed-mps",
                None,
            ),
            ({"unity_catalog_location": "main.managed"}, None, "main.managed"),
        ],
        ids=["mps", "uc-parent"],
    )
    def test_managed_source_overrides_saved_provider(
        self, model_config, expected_provider, expected_location
    ):
        managed = {"enabled_agents": {"copilot": {"model_config": model_config}}}
        with _launch_policy_patches(managed, persisted_provider="main.default.developer") as calls:
            calls["state"]["model_locations"] = {"copilot": "main.saved"}
            result = runner.invoke(app, ["copilot"])

        assert result.exit_code == 0, result.output
        assert calls["shared"].call_args.kwargs["skip_model_discovery"] is True
        launch_state = calls["launch"].call_args.args[1]
        assert launch_state.get(copilot_agent.LAUNCH_PROVIDER_SERVICE_KEY) == expected_provider
        assert launch_state.get(copilot_agent.LAUNCH_MODEL_LOCATION_KEY) == expected_location

    def test_a_managed_default_still_discovers_the_catalog(self):
        assert not cli_mod._skip_model_discovery(
            self.MANAGED, "copilot", provider=None, managed_parent_schema=None, family_defaults=None
        )

    @pytest.mark.parametrize(
        ("managed", "provider", "parent_schema"),
        [
            (None, "main.default.mps", None),
            (None, None, "main.models"),
            (
                {
                    "enabled_agents": {
                        "copilot": {"model_config": {"model_services": ["system.ai.gpt-5-4"]}}
                    }
                },
                None,
                None,
            ),
        ],
    )
    def test_a_named_model_source_skips_discovery(self, managed, provider, parent_schema):
        assert cli_mod._skip_model_discovery(
            managed,
            "copilot",
            provider=provider,
            managed_parent_schema=parent_schema,
            family_defaults=None,
        )


class TestOpenCodeModelFlag:
    @pytest.mark.parametrize("flag", ["--model", "-m"])
    def test_model_option_threads_to_config_and_launch(self, flag):
        with _launch_policy_patches(None) as calls:
            result = runner.invoke(app, ["opencode", flag, "databricks-claude-sonnet-4"])

        assert result.exit_code == 0, result.output
        assert calls["configure"].call_args.args[2] == "databricks-claude-sonnet-4"
        assert (
            calls["launch"].call_args.kwargs["options"].user_pinned_model
            == "databricks-claude-sonnet-4"
        )

    def test_native_model_is_forwarded_alongside_owned_option(self):
        native = "openrouter/anthropic/claude-sonnet"
        with _launch_policy_patches(None) as calls:
            result = runner.invoke(
                app,
                [
                    "opencode",
                    "--model",
                    "databricks-claude-sonnet-4",
                    "run",
                    "--",
                    "--model",
                    native,
                ],
            )

        assert result.exit_code == 0, result.output
        assert calls["configure"].call_args.args[2] == "databricks-claude-sonnet-4"
        assert calls["launch"].call_args.args[2] == ["run", "--model", native]
        # The launcher receives both raw selections and applies native argument precedence.
        assert (
            calls["launch"].call_args.kwargs["options"].user_pinned_model
            == "databricks-claude-sonnet-4"
        )

    def test_unknown_model_fails_before_native_launch(self):
        from ucode.agents import launch

        with (
            _launch_policy_patches(None) as calls,
            patch("ucode.agents.opencode.subprocess_cross_os.popen") as popen,
        ):
            calls["launch"].side_effect = launch
            result = runner.invoke(app, ["opencode", "--model", "missing-model"])

        assert result.exit_code == 1
        assert "not configured" in _strip_ansi(result.output)
        popen.assert_not_called()

    @pytest.mark.parametrize(
        "args",
        [
            ["--model", "openrouter/custom-model"],
            ["run", "--", "--model", "openrouter/custom-model"],
        ],
    )
    def test_explicit_model_still_requires_a_configured_default(self, args):
        with _launch_policy_patches(None) as calls:
            calls["state"]["opencode_models"] = {}
            result = runner.invoke(app, ["opencode", *args])

        assert result.exit_code == 1
        assert "No models available for opencode" in _strip_ansi(result.output)
        calls["configure"].assert_not_called()
        calls["launch"].assert_not_called()

    def test_model_after_separator_is_prompt_text(self):
        with _launch_policy_patches(None) as calls:
            result = runner.invoke(app, ["opencode", "run", "--", "--", "--model", "literal"])

        assert result.exit_code == 0, result.output
        assert calls["configure"].call_args.args[2] == "databricks-claude-sonnet-4"
        assert calls["launch"].call_args.args[2] == ["run", "--", "--model", "literal"]
        assert calls["launch"].call_args.kwargs["options"].user_pinned_model is None


class TestAutoConfigureOnFirstRun:
    @pytest.mark.parametrize("tool", list(cli_mod.TOOL_SPECS))
    @pytest.mark.parametrize("has_workspace", [False, True])
    def test_launch_autoconfigures_without_test_prompt(self, tool, has_workspace):
        initial_state = {**MINIMAL_STATE, "available_tools": []} if has_workspace else {}
        configured_state = {**MINIMAL_STATE, "available_tools": [tool]}
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.load_state", return_value=initial_state),
            patch(
                "ucode.cli._prompt_for_configuration",
                return_value=(MINIMAL_STATE["workspace"], None),
            ),
            patch("ucode.cli.configure_shared_state", return_value=configured_state),
            patch(
                "ucode.cli.configure_single_tool", return_value=configured_state
            ) as mock_configure,
            patch("ucode.cli.ensure_provider_state", return_value=configured_state),
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.configure_tool", return_value=configured_state) as write_config,
            patch("ucode.cli.restore_file") as mock_restore,
            patch("ucode.cli.launch_agent") as mock_launch,
        ):
            result = runner.invoke(app, [tool])

        assert result.exit_code == 0, result.output
        if tool == "codex":
            mock_configure.assert_not_called()
            write_config.assert_called_once()
        else:
            mock_configure.assert_called_once_with(tool, configured_state, provider=None)
        mock_restore.assert_not_called()
        mock_launch.assert_called_once()
        assert mock_launch.call_args.args[:2] == (tool, configured_state)

    def test_triggers_when_no_workspace(self):
        """Auto-configure runs when state has no workspace."""
        empty_state = {}
        configured_state = {**MINIMAL_STATE}
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies") as mock_bootstrap,
            patch("ucode.cli.load_state", return_value=empty_state),
            patch("ucode.cli._auto_configure_tool") as mock_auto,
            patch("ucode.cli.configure_shared_state", return_value=MINIMAL_STATE),
            patch(
                "ucode.cli.ensure_provider_state",
                return_value=configured_state,
            ),
            patch(
                "ucode.cli.resolve_launch_model",
                return_value=(configured_state, "databricks-claude-sonnet-4"),
            ),
            patch("ucode.cli.configure_tool", return_value=configured_state),
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent"),
        ):
            result = runner.invoke(app, ["claude"])
        assert result.exit_code == 0, result.output
        mock_bootstrap.assert_called_once_with("claude", skip_cli_version_check=False)
        mock_auto.assert_called_once_with("claude", provider=None)

    def test_triggers_when_tool_not_in_available_tools(self):
        """Auto-configure runs when workspace exists but the tool wasn't configured."""
        state_without_tool = {**MINIMAL_STATE, "available_tools": ["codex"]}
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies") as mock_bootstrap,
            patch("ucode.cli.load_state", return_value=state_without_tool),
            patch("ucode.cli._auto_configure_tool") as mock_auto,
            patch("ucode.cli.configure_shared_state", return_value=MINIMAL_STATE),
            patch(
                "ucode.cli.ensure_provider_state",
                return_value=MINIMAL_STATE,
            ),
            patch(
                "ucode.cli.resolve_launch_model",
                return_value=(MINIMAL_STATE, "databricks-claude-sonnet-4"),
            ),
            patch("ucode.cli.configure_tool", return_value=MINIMAL_STATE),
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent"),
        ):
            result = runner.invoke(app, ["claude"])
        assert result.exit_code == 0, result.output
        mock_bootstrap.assert_called_once_with("claude", skip_cli_version_check=False)
        mock_auto.assert_called_once_with("claude", provider=None)

    @pytest.fixture
    def codex_first_run(self, monkeypatch, tmp_path):
        codex = cli_mod.codex_agent
        policy = tmp_path / "managed_config.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: policy)
        # The shared fixtures null codex_system_config_path to keep tests off real machine paths;
        # on POSIX restore the real function, which reads the fixture-patched
        # CODEX_SYSTEM_CONFIG_PATH. Windows needs its own tmp machine config.
        if managed_files.current_os() is managed_files.OS.WINDOWS:
            monkeypatch.setattr(
                codex, "codex_system_config_path", lambda: tmp_path / "system-config.toml"
            )
        else:
            monkeypatch.setattr(
                codex, "codex_system_config_path", managed_files.codex_system_config_path
            )
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "codex-config.backup.toml")
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.171.0")
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: True)
        monkeypatch.setattr(managed_files, "managed_writes_allowed", lambda **_: True)
        monkeypatch.setattr(managed_files, "managed_files_supported", lambda: True)

        def write_managed(path, text):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

        monkeypatch.setattr(managed_files, "_privileged_replace", write_managed)
        monkeypatch.setattr(managed_files, "_sudo_replace", write_managed)
        monkeypatch.setattr(managed_files, "_windows_replace", write_managed)
        monkeypatch.setattr(codex, "_launch_token", lambda *_: "token")
        # These launch tests must not require an installed Codex or live catalog metadata.
        monkeypatch.setattr(
            codex,
            "prepare_codex_catalog",
            lambda _binary, names, **_kwargs: {
                "models": [{"slug": name, "visibility": "list"} for name in names]
            },
        )
        monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
        with _launch_policy_patches(None) as calls:
            calls["state"]["available_tools"] = ["claude"]
            calls["configure"].side_effect = agents.configure_tool
            yield policy, calls

    @pytest.mark.parametrize(
        ("args", "signed_in", "relay", "model_config"),
        [
            (["--model", "main.team.seat"], False, True, None),
            (["--", "exec", "-m", "main.team.seat"], True, True, None),
            (["--model", "main.team.stored"], False, False, None),
            ([], False, False, {"model_services": ["main.team.stored", "main.team.seat"]}),
            ([], True, True, {"model_services": ["main.team.stored", "main.team.seat"]}),
            ([], False, False, {"default_model": "main.team.seat"}),
            ([], False, False, {"model_services": ["main.team.stored"]}),
            (
                ["--model", "main.team.stored"],
                False,
                False,
                {"model_services": ["main.team.stored", "main.team.seat"]},
            ),
            (
                [],
                False,
                False,
                {
                    "model_services": ["main.team.stored", "main.team.seat"],
                    "default_model": "main.team.stored",
                },
            ),
            (
                [],
                False,
                False,
                {
                    "model_services": ["system.ai.gpt-5-5", "main.team.seat"],
                    "default_model": "system.ai.gpt-5-5",
                },
            ),
            *[
                (
                    args,
                    False,
                    False,
                    {
                        "model_services": ["system.ai.gpt-5-5", "main.team.seat"],
                        "default_model": default,
                    },
                )
                for args in ([], ["--", "exec", "hello"])
                for default in (None, "main.team.seat")
            ],
            (
                ["--", "exec", "hello"],
                False,
                False,
                {
                    "model_services": ["system.ai.gpt-5-5", "main.team.seat"],
                    "default_model": "system.ai.gpt-5-5",
                },
            ),
            (
                ["--model", "system.ai.gpt-5-5"],
                False,
                False,
                {
                    "model_services": ["system.ai.gpt-5-5", "main.team.seat"],
                    "default_model": "system.ai.gpt-5-5",
                },
            ),
        ],
    )
    def test_first_codex_model_service_launch(
        self, codex_first_run, args, signed_in, relay, model_config
    ):
        policy, calls = codex_first_run
        codex = cli_mod.codex_agent
        managed = (
            {"enabled_agents": {"codex": {"model_config": model_config}}}
            if model_config is not None
            else None
        )
        ensure_login = codex._ensure_chatgpt_login
        native_login = MagicMock()

        def login(binary):
            with patch.object(codex.subprocess_cross_os, "run", native_login):
                ensure_login(binary)

        with (
            patch("ucode.cli._fetch_managed_config", return_value=(managed, False)),
            patch.object(
                db_mod,
                "codex_model_service_relay_lookup",
                side_effect=lambda _ws, _token, name, **_kw: (
                    db_mod.RelayLookup.RELAYED
                    if name == "main.team.seat"
                    else db_mod.RelayLookup.NOT_RELAYED
                ),
            ),
            patch.object(codex, "_has_chatgpt_login", return_value=signed_in),
            patch.object(codex, "_ensure_chatgpt_login", side_effect=login),
            patch("ucode.cli.redirect_output_to_stderr"),
            patch("ucode.gateway_proxy.start_relay_proxy") as proxy,
            patch.object(cli_mod.codex_agent, "_run_codex") as run_codex,
        ):
            calls["launch"].side_effect = agents.launch
            result = runner.invoke(app, ["codex", "--disable-smart-routing", *args])

        assert result.exit_code == 0, result.output
        run_codex.assert_called_once()
        assert "Configuration Complete" in result.output
        assert calls["configure"].call_args.kwargs["relayed"] is relay
        listed = (model_config or {}).get("model_services", [])
        default_model = (model_config or {}).get("default_model")
        needs_login = not signed_in and not relay and "main.team.seat" in [*listed, default_model]
        assert ("Run `codex login`" in _strip_ansi(result.output)) is needs_login
        assert proxy.called is relay
        assert native_login.called is (relay and not signed_in)
        if native_login.called:
            assert native_login.call_args.args[0][-1] == "login"
        assert policy.exists() is (not relay)
        if not relay:
            assert "model_provider" in cli_mod.codex_agent._managed_relayed_conflicts(policy)
        if default_model and not relay:
            assert tomllib.loads(policy.read_text())["model"] == default_model
        if listed:
            catalog = json.loads(codex.CODEX_MODEL_CATALOG_PATH.read_text())
            assert [m["slug"] for m in catalog["models"] if m["visibility"] == "list"] == listed
        assert set(calls["launch"].call_args.args[1]["available_tools"]) == {"claude", "codex"}

    @pytest.mark.parametrize("preconfigured", [False, True])
    @pytest.mark.parametrize("args", [[], ["--model", "main.team.seat"], ["--", "exec", "hello"]])
    def test_signed_out_configure_allows_login_without_reconfiguring(
        self, codex_first_run, capsys, preconfigured, args
    ):
        policy, calls = codex_first_run
        codex = cli_mod.codex_agent
        policy.write_text('[mcp_servers.admin]\nurl = "https://admin.example/mcp"\n')
        models = ["system.ai.gpt-5-5", "main.team.seat"]
        managed = {
            "enabled_agents": {
                "codex": {
                    "model_config": {
                        "model_services": models,
                        "default_model": models[0],
                    }
                }
            }
        }
        state = calls["state"]
        state.update(cli_mod.resolve_state(managed, state, "codex"))
        with (
            patch("ucode.cli._fetch_managed_config", return_value=(managed, False)),
            patch.object(
                db_mod, "codex_model_service_relay_lookup", return_value=db_mod.RelayLookup.RELAYED
            ),
            patch.object(codex, "_has_chatgpt_login", return_value=False) as logged_in,
            patch.object(codex, "_ensure_chatgpt_login") as login,
            patch("ucode.cli.redirect_output_to_stderr"),
            patch("ucode.gateway_proxy.start_relay_proxy") as proxy,
            patch.object(codex, "_run_codex") as run_codex,
        ):
            calls["launch"].side_effect = agents.launch
            if preconfigured:
                codex.write_tool_config(state)
            before = tomllib.loads(policy.read_text())

            with patch.object(codex, "_explicit_configure", True):
                agents._configure_one("codex", state, None)
            login.assert_not_called()
            assert "Run `codex login`" in capsys.readouterr().out
            after = tomllib.loads(policy.read_text())
            assert "model_provider" not in after
            assert "auth" in after["model_providers"]["Databricks"]
            if preconfigured:
                assert after["model_providers"] == before["model_providers"]
            assert after["model"] == models[0]
            assert after["mcp_servers"] == before["mcp_servers"]
            # The catalog reference ships in the overridable system config, not the lock file.
            assert "model_catalog_json" not in after
            system = tomllib.loads(codex.codex_system_config_path().read_text())
            catalog = Path(system["model_catalog_json"])
            catalog_before = catalog.read_bytes()
            assert [model["slug"] for model in json.loads(catalog_before)["models"]] == models
            profile = tomllib.loads(codex.CODEX_CONFIG_PATH.read_text())
            assert profile["model_provider"] == "Databricks"
            assert not state.get("codex_relayed")
            if managed_files.current_os() in (managed_files.OS.LINUX, managed_files.OS.MACOS):
                assert (
                    tomllib.loads(managed_files.CODEX_SYSTEM_CONFIG_PATH.read_text())[
                        "model_provider"
                    ]
                    == "Databricks"
                )
            else:
                assert not managed_files.CODEX_SYSTEM_CONFIG_PATH.exists()
            configured = policy.read_bytes()

            # Reconfiguring while still logged out must not restore the provider lock.
            with patch.object(codex, "_explicit_configure", True):
                agents._configure_one("codex", state, None)
            assert policy.read_bytes() == configured
            login.assert_not_called()

            with patch.object(
                managed_files,
                "_privileged_replace",
                side_effect=AssertionError("launch must not write machine auth"),
            ):
                for signed_in in (False, True, False, True):
                    logged_in.return_value = signed_in
                    proxy.reset_mock()
                    run_codex.reset_mock()
                    launch_args = args if signed_in else []
                    result = runner.invoke(app, ["codex", "--disable-smart-routing", *launch_args])
                    assert result.exit_code == 0, result.output
                    run_codex.assert_called_once()
                    assert proxy.called is signed_in
                    assert policy.read_bytes() == configured
                    assert catalog.read_bytes() == catalog_before
                    assert ("Run `codex login`" in result.output) is (not signed_in)

    @pytest.mark.parametrize(
        "error",
        [subprocess.CalledProcessError(1, "codex"), subprocess.TimeoutExpired("codex", 300)],
    )
    def test_codex_explicit_relay_login_failure_stops_launch(self, codex_first_run, error):
        policy, calls = codex_first_run
        codex = cli_mod.codex_agent
        managed = {
            "enabled_agents": {
                "codex": {
                    "smart_routing_enabled": True,
                    "model_config": {"default_model": "main.team.seat"},
                }
            }
        }
        ensure_login = codex._ensure_chatgpt_login

        def login(binary):
            with patch.object(codex.subprocess_cross_os, "run", side_effect=error):
                ensure_login(binary)

        with (
            patch("ucode.cli._fetch_managed_config", return_value=(managed, False)),
            patch.object(
                db_mod, "codex_model_service_relay_lookup", return_value=db_mod.RelayLookup.RELAYED
            ),
            patch.object(codex, "_has_chatgpt_login", return_value=False),
            patch.object(codex, "_ensure_chatgpt_login", side_effect=login),
            patch("ucode.gateway_proxy.start_relay_proxy") as proxy,
            patch.object(codex, "_run_codex") as run_codex,
        ):
            calls["launch"].side_effect = agents.launch
            result = runner.invoke(app, ["codex", "--model", "main.team.seat"])

        assert result.exit_code == 1, result.output
        assert "`codex login`" in result.output
        assert not calls["launch"].call_args.kwargs["options"].launch_smart_routing
        assert not policy.exists()
        proxy.assert_not_called()
        run_codex.assert_not_called()

    def test_first_codex_launch_requires_an_available_gateway_model(
        self, codex_first_run, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))
        policy, calls = codex_first_run
        calls["state"]["codex_models"] = []
        result = runner.invoke(app, ["codex", "--disable-smart-routing"])

        assert result.exit_code == 1
        assert "Codex is not available on this workspace" in result.output
        assert calls["state"]["available_tools"] == ["claude"]
        assert not policy.exists()
        calls["launch"].assert_not_called()

    @pytest.mark.parametrize("filename", ["managed_config.toml", "requirements.toml"])
    def test_first_codex_seat_launch_respects_existing_policy(self, codex_first_run, filename):
        managed_path, calls = codex_first_run
        policy = managed_path.with_name(filename)
        original = b'# installed by the administrator\nmodel_provider = "Enterprise"\n'
        policy.write_bytes(original)
        with patch.object(
            db_mod, "codex_model_service_relay_lookup", return_value=db_mod.RelayLookup.RELAYED
        ):
            result = runner.invoke(
                app, ["codex", "--disable-smart-routing", "--model", "main.team.seat"]
            )

        assert result.exit_code == 1
        assert "needs your ChatGPT subscription" in result.output
        calls["configure"].assert_not_called()
        assert policy.read_bytes() == original
        assert managed_path.exists() is (policy == managed_path)
        assert calls["state"]["available_tools"] == ["claude"]
        calls["launch"].assert_not_called()

    def test_first_run_configures_through_launch_provider(self):
        """A default-gateway first-run setup would write the managed auth keys that a relayed
        provider's launch then refuses to start over."""
        with (
            _launch_policy_patches(None) as calls,
            patch("ucode.cli.load_state", return_value={}),
            patch("ucode.cli._auto_configure_tool") as mock_auto,
        ):
            calls["resolve_provider"].return_value = (None, None, True)
            result = runner.invoke(app, ["claude", "--provider", "main.default.relay"])

        assert result.exit_code == 0, result.output
        mock_auto.assert_called_once_with("claude", provider="main.default.relay")
        assert calls["configure"].call_args.kwargs["relayed"] is True

    def test_launch_registers_managed_mcp_and_records_policy(self):
        managed = {
            "enabled_agents": {"claude": {}},
            "mcp_servers": {"names": ["system.ai.web_search"]},
        }
        state = {"workspace": "https://ws.example.com", "available_tools": ["claude"]}
        with (
            patch("ucode.cli.available_mcp_clients", return_value=["claude"]),
            patch("ucode.cli.reconcile_managed_mcp_servers") as reconcile,
            patch(
                "ucode.cli.load_user_mcp_delivery",
                side_effect=[(None, []), (state["workspace"], [])],
            ),
            patch("ucode.cli.load_state", return_value={"managed_mcp_servers": []}),
            patch("ucode.cli.save_state") as save,
        ):
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
        reconcile.assert_called_once_with(
            managed, {"claude"}, user_only=True, launch_agent="claude"
        )
        assert state["managed_mcp_servers"] == []
        assert (
            state[cli_mod.MANAGED_MCP_RECONCILE_KEY]
            == save.call_args.args[0][cli_mod.MANAGED_MCP_RECONCILE_KEY]
        )

    def test_workspace_switch_invalidates_cached_mcp_success(self):
        managed = {
            "enabled_agents": {"claude": {}},
            "mcp_servers": {"names": ["system.ai.github"]},
        }
        a, b = "https://a.example.com", "https://b.example.com"
        states = {
            a: {"workspace": a, "available_tools": ["claude"]},
            b: {"workspace": b, "available_tools": ["claude"]},
        }
        active = [a]
        delivery = [(None, [])]
        calls = []

        def reconcile(*args, **kwargs):
            workspace = active[0]
            calls.append(workspace)
            servers = [{"name": "shared", "url": f"{workspace}/mcp/shared", "clients": ["claude"]}]
            states[workspace]["managed_mcp_servers"] = servers
            delivery[0] = (workspace, servers)

        with (
            patch("ucode.cli.available_mcp_clients", return_value=["claude"]),
            patch("ucode.cli.configured_mcp_clients", return_value=["claude"]),
            patch("ucode.cli.load_user_mcp_delivery", side_effect=lambda: delivery[0]),
            patch("ucode.mcp.load_user_mcp_delivery", side_effect=lambda: delivery[0]),
            patch(
                "ucode.mcp.save_user_mcp_delivery",
                side_effect=lambda workspace, servers: delivery.__setitem__(
                    0, (workspace, servers)
                ),
            ),
            patch("ucode.mcp.apply_mcp_server_changes"),
            patch("ucode.cli.reconcile_managed_mcp_servers", side_effect=reconcile),
            patch("ucode.cli.load_state", side_effect=lambda: states[active[0]]),
            patch("ucode.cli.save_state"),
        ):
            for workspace in (a, b, a):
                active[0] = workspace
                cli_mod.clear_previous_workspace_user_mcp_servers(states[workspace])
                cli_mod._reconcile_managed_mcp_on_launch(states[workspace], managed, "claude")

        assert calls == [a, b, a]

    @pytest.mark.parametrize(
        "error", [OSError("write failed"), subprocess.TimeoutExpired("claude mcp remove", 30)]
    )
    def test_workspace_switch_cleanup_failure_blocks_launch(self, error):
        with (
            _launch_policy_patches(None) as calls,
            patch("ucode.cli.clear_previous_workspace_user_mcp_servers", side_effect=error),
        ):
            result = runner.invoke(app, ["claude", "--skip-preflight"])
        assert result.exit_code != 0
        assert "refusing to launch with another workspace's tools" in result.output.replace(
            "\n", ""
        )
        assert " ".join(str(error).split()) in " ".join(result.output.split())
        assert "run `ug configure`" in result.output.replace("\n", "")
        calls["launch"].assert_not_called()

    def test_codex_machine_mcp_conflict_blocks_launch_reconcile(self):
        from ucode.mcp import ManagedMcpNativeConflict

        state = {"workspace": "https://ws.example.com", "available_tools": ["codex"]}
        managed = {
            "enabled_agents": {"codex": {}},
            "mcp_servers": {"names": ["system.ai.github"]},
        }
        with (
            patch("ucode.cli.available_mcp_clients", return_value=["codex"]),
            patch("ucode.cli.configured_mcp_clients", return_value=["codex"]),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.save_state"),
            patch(
                "ucode.cli.reconcile_managed_mcp_servers",
                side_effect=[
                    ManagedMcpNativeConflict("Run `ug configure`"),
                    RuntimeError("discovery unavailable"),
                    RuntimeError("discovery unavailable after policy update"),
                ],
            ) as reconcile,
        ):
            with pytest.raises(ManagedMcpNativeConflict, match="Run `ug configure`"):
                cli_mod._reconcile_managed_mcp_on_launch(state, managed, "codex")
            assert state[cli_mod.MANAGED_MCP_RETRY_KEY]["partial_conflict"] is True
            with pytest.raises(ManagedMcpNativeConflict, match="discovery unavailable"):
                cli_mod._reconcile_managed_mcp_on_launch(state, managed, "codex")
            managed["update_time"] = "new policy"
            with pytest.raises(ManagedMcpNativeConflict, match="policy update"):
                cli_mod._reconcile_managed_mcp_on_launch(state, managed, "codex")
            assert state[cli_mod.MANAGED_MCP_RETRY_KEY]["partial_conflict"] is True
            assert reconcile.call_count == 3
            state[cli_mod.MANAGED_MCP_RECONCILE_KEY] = state[cli_mod.MANAGED_MCP_RETRY_KEY]["key"]
            reconcile.side_effect = RuntimeError("discovery still unavailable")
            with (
                patch(
                    "ucode.cli.load_user_mcp_delivery",
                    return_value=("https://ws.example.com", []),
                ),
                patch("ucode.cli.user_mcp_delivery_pending", return_value=False),
                pytest.raises(ManagedMcpNativeConflict, match="still unavailable"),
            ):
                cli_mod._reconcile_managed_mcp_on_launch(state, managed, "codex")
            assert reconcile.call_count == 4

    @pytest.mark.parametrize(
        "managed",
        [None, {"enabled_agents": {"codex": {}}, "mcp_servers": {}}],
    )
    def test_known_codex_conflict_blocks_without_managed_policy(self, managed):
        from ucode.mcp import ManagedMcpNativeConflict

        state = {
            "workspace": "https://ws.example.com",
            cli_mod.MANAGED_MCP_RETRY_KEY: {
                "key": "previous policy",
                "partial_conflict": True,
                "after": 9999999999,
            },
        }
        with (
            patch("ucode.cli.load_user_mcp_delivery", return_value=(None, [])),
            patch("ucode.cli.codex_agent.managed_mcp_entries_present", return_value=True),
            patch("ucode.cli.reconcile_managed_mcp_servers") as reconcile,
        ):
            with pytest.raises(ManagedMcpNativeConflict, match="machine MCP conflict"):
                cli_mod._reconcile_managed_mcp_on_launch(state, managed, "codex")
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
        reconcile.assert_not_called()

    @pytest.mark.parametrize("managed", [None, {"mcp_servers": {}}])
    def test_known_codex_conflict_clears_after_confirmed_absence_and_machine_removal(self, managed):
        state = {
            "workspace": "https://ws.example.com",
            cli_mod.MANAGED_MCP_RETRY_KEY: {"partial_conflict": True, "key": "old policy"},
        }
        with (
            patch("ucode.cli.load_user_mcp_delivery", return_value=(None, [])),
            patch("ucode.cli.managed_config_absence_confirmed", return_value=True),
            patch("ucode.cli.codex_agent.managed_mcp_entries_present", return_value=False),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.save_state") as save,
        ):
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "codex")
        assert cli_mod.MANAGED_MCP_RETRY_KEY not in state
        save.assert_called_once()

    def test_known_codex_conflict_blocks_on_unreadable_machine_settings(self):
        from ucode.mcp import ManagedMcpNativeConflict

        state = {
            "workspace": "https://ws.example.com",
            cli_mod.MANAGED_MCP_RETRY_KEY: {"partial_conflict": True, "key": "old policy"},
        }
        with (
            patch("ucode.cli.load_user_mcp_delivery", return_value=(None, [])),
            patch("ucode.cli.managed_config_absence_confirmed", return_value=True),
            patch(
                "ucode.cli.codex_agent.managed_mcp_entries_present",
                side_effect=RuntimeError("unreadable machine file"),
            ),
            pytest.raises(ManagedMcpNativeConflict, match="unreadable machine file"),
        ):
            cli_mod._reconcile_managed_mcp_on_launch(state, None, "codex")
        assert state[cli_mod.MANAGED_MCP_RETRY_KEY]["partial_conflict"] is True

    def test_partial_machine_conflict_backs_off_other_agents_but_rechecks_codex(self):
        from ucode.mcp import ManagedMcpNativeConflict

        state = {"workspace": "https://ws.example.com", "available_tools": ["claude", "codex"]}
        managed = {
            "enabled_agents": {"claude": {}, "codex": {}},
            "mcp_servers": {"names": ["system.ai.github"]},
        }
        now = [1000.0]
        with (
            patch("ucode.cli.time.time", side_effect=lambda: now[0]),
            patch("ucode.cli.available_mcp_clients", return_value=["claude", "codex"]),
            patch("ucode.cli.configured_mcp_clients", return_value=["claude", "codex"]),
            patch("ucode.cli.load_user_mcp_delivery", return_value=(None, [])),
            patch("ucode.cli.user_mcp_delivery_pending", return_value=True) as pending,
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.save_state"),
            patch("ucode.cli.metrics.failure") as failure,
            patch("ucode.cli.reconcile_managed_mcp_servers") as reconcile,
        ):
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
            assert state[cli_mod.MANAGED_MCP_RETRY_KEY]["after"] == 1060.0
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
            assert reconcile.call_count == 1
            now[0] = 1061.0
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
            assert state[cli_mod.MANAGED_MCP_RETRY_KEY]["after"] == 1181.0
            assert reconcile.call_count == 2
            reconcile.side_effect = ManagedMcpNativeConflict("machine entry still conflicts")
            with pytest.raises(ManagedMcpNativeConflict, match="machine entry still conflicts"):
                cli_mod._reconcile_managed_mcp_on_launch(state, managed, "codex")
            assert reconcile.call_count == 3
            reconcile.side_effect = RuntimeError("discovery unavailable")
            with pytest.raises(ManagedMcpNativeConflict, match="discovery unavailable"):
                cli_mod._reconcile_managed_mcp_on_launch(state, managed, "codex")
            assert state[cli_mod.MANAGED_MCP_RETRY_KEY]["partial_conflict"] is True
            assert failure.call_args.kwargs["continued_with_fallback"] is False
            assert reconcile.call_count == 4
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
            assert reconcile.call_count == 4
            now[0] = state[cli_mod.MANAGED_MCP_RETRY_KEY]["after"] + 1
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
            assert state[cli_mod.MANAGED_MCP_RETRY_KEY]["partial_conflict"] is True
            assert failure.call_args.kwargs["continued_with_fallback"] is True
            assert reconcile.call_count == 5
            with pytest.raises(ManagedMcpNativeConflict, match="discovery unavailable"):
                cli_mod._reconcile_managed_mcp_on_launch(state, managed, "codex")
            assert reconcile.call_count == 6
            reconcile.side_effect = None
            pending.return_value = False
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "codex")
            assert cli_mod.MANAGED_MCP_RETRY_KEY not in state
            assert reconcile.call_count == 7

    def test_newly_installed_managed_agent_gets_mcp_on_next_launch(self):
        managed = {
            "enabled_agents": {"claude": {}, "codex": {}},
            "mcp_servers": {"names": ["system.ai.web_search"]},
        }
        state = {
            "workspace": "https://ws.example.com",
            "available_tools": ["claude", "codex"],
        }
        with (
            patch("ucode.cli.available_mcp_clients", side_effect=[["claude"], ["claude", "codex"]]),
            patch("ucode.cli.reconcile_managed_mcp_servers") as reconcile,
            patch("ucode.cli.load_state", return_value={"managed_mcp_servers": []}),
            patch("ucode.cli.save_state"),
        ):
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
        assert reconcile.call_args_list == [
            call(managed, {"claude"}, user_only=True, launch_agent="claude"),
            call(managed, {"claude", "codex"}, user_only=True, launch_agent="claude"),
        ]

    def test_existing_user_and_policy_change_reconcile(self):
        state = {
            "workspace": "https://ws.example.com",
            "available_tools": ["claude"],
            "managed_mcp_servers": [],
        }
        managed = {
            "enabled_agents": {"claude": {}},
            "mcp_servers": {"names": ["system.ai.web_search"]},
        }
        with (
            patch("ucode.cli.available_mcp_clients", return_value=["claude"]),
            patch("ucode.cli.configured_mcp_clients", return_value=["claude"]),
            patch("ucode.cli.reconcile_managed_mcp_servers") as reconcile,
            patch("ucode.cli.load_state", return_value={"managed_mcp_servers": []}),
            patch("ucode.cli.save_state"),
        ):
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
            managed["mcp_servers"] = {"names": ["system.ai.dbsql"]}
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
        assert reconcile.call_count == 2

    def test_removed_policy_clears_user_fallback(self):
        state = {
            "workspace": "https://ws.example.com",
            "available_tools": ["claude"],
            "managed_mcp_servers": [{"name": "system-ai-web_search", "clients": ["claude"]}],
        }
        with (
            patch("ucode.cli.reconcile_managed_mcp_servers") as reconcile,
            patch("ucode.cli.managed_config_absence_confirmed", return_value=True),
            patch("ucode.cli.load_state", return_value={"managed_mcp_servers": []}),
            patch("ucode.cli.save_state"),
        ):
            cli_mod._reconcile_managed_mcp_on_launch(state, None, "claude")
        reconcile.assert_called_once_with({}, set(), user_only=True, launch_agent="claude")
        assert state["managed_mcp_servers"] == []

    def test_unconfirmed_absence_preserves_mcp_after_failed_policy_read(self):
        existing = [{"name": "system-ai-web_search", "clients": ["claude"]}]
        state = {
            "workspace": "https://ws.example.com",
            "available_tools": ["claude"],
            "managed_mcp_servers": existing,
        }
        with (
            patch("ucode.cli.managed_config_absence_confirmed", return_value=False),
            patch("ucode.cli.reconcile_managed_mcp_servers") as reconcile,
        ):
            cli_mod._reconcile_managed_mcp_on_launch(state, None, "claude")
        reconcile.assert_not_called()

    def test_managed_launch_runs_mcp_setup_before_agent(self):
        managed = {
            "enabled_agents": {"claude": {}},
            "mcp_servers": {"names": ["system.ai.web_search"]},
        }
        with (
            _launch_policy_patches(managed) as calls,
            patch("ucode.cli._reconcile_managed_mcp_on_launch") as register,
        ):
            result = runner.invoke(app, ["claude"])
        assert result.exit_code == 0, result.output
        register.assert_called_once_with(calls["state"], managed, "claude")
        calls["launch"].assert_called_once()

    def test_workspace_mcp_cleanup_precedes_destination_restore(self):
        events = []
        with (
            _launch_policy_patches(None) as calls,
            patch(
                "ucode.cli.clear_previous_workspace_user_mcp_servers",
                side_effect=lambda state: events.append("remove old"),
            ),
            patch("ucode.cli._reconcile_managed_mcp_on_launch"),
        ):
            calls["shared"].side_effect = lambda *args, **kwargs: (
                events.append("configure destination") or calls["state"]
            )
            result = runner.invoke(app, ["claude"])
        assert result.exit_code == 0, result.output
        assert events == ["remove old", "configure destination"]

    def test_self_managed_launch_preserves_managed_mcp_registrations(self):
        managed = {
            "enabled_agents": {"claude": {}},
            "mcp_servers": {"names": ["system.ai.web_search"]},
        }
        with (
            _launch_policy_patches(managed) as calls,
            patch("ucode.cli._launches_self_managed", return_value=True),
            patch("ucode.cli._reconcile_managed_mcp_on_launch") as reconcile,
            patch("ucode.cli.clear_previous_workspace_user_mcp_servers") as cleanup,
        ):
            existing = [{"name": "system.ai.web_search", "clients": ["claude"]}]
            calls["state"]["managed_mcp_servers"] = existing
            result = runner.invoke(app, ["claude"])
        assert result.exit_code == 0, result.output
        reconcile.assert_not_called()
        cleanup.assert_called_once_with(calls["state"])
        calls["launch"].assert_called_once()

    def test_skip_preflight_does_not_discover_mcp_servers(self):
        managed = {
            "enabled_agents": {"claude": {}},
            "mcp_servers": {"names": ["system.ai.web_search"]},
        }
        with (
            _launch_policy_patches(managed) as calls,
            patch("ucode.cli._reconcile_managed_mcp_on_launch") as reconcile,
            patch("ucode.cli.clear_previous_workspace_user_mcp_servers") as cleanup,
        ):
            result = runner.invoke(app, ["claude", "--skip-preflight"])
        assert result.exit_code == 0, result.output
        reconcile.assert_not_called()
        cleanup.assert_called_once_with(calls["state"])
        calls["launch"].assert_called_once()

    @pytest.mark.parametrize("error", [TypeError("bad config"), KeyError("missing key")])
    def test_workspace_cleanup_programming_errors_propagate(self, error):
        with (
            _launch_policy_patches(None) as calls,
            patch("ucode.cli.clear_previous_workspace_user_mcp_servers", side_effect=error),
        ):
            result = runner.invoke(app, ["claude", "--skip-preflight"])
        assert isinstance(result.exception, type(error))
        calls["launch"].assert_not_called()

    @pytest.mark.parametrize(
        "error",
        [
            RuntimeError("unavailable"),
            OSError("unavailable"),
            ValueError("unavailable"),
            subprocess.TimeoutExpired("mcp setup", 30),
        ],
    )
    def test_launch_mcp_failure_is_best_effort_and_retries_after_backoff(self, error):
        managed = {
            "enabled_agents": {"claude": {}},
            "mcp_servers": {"names": ["system.ai.web_search"]},
        }
        state = {"workspace": "https://ws.example.com"}
        persisted = {"workspace": "https://ws.example.com"}
        with (
            patch("ucode.cli.available_mcp_clients", return_value=["claude"]),
            patch("ucode.cli.configured_mcp_clients", return_value=["claude"]),
            patch("ucode.cli.reconcile_managed_mcp_servers", side_effect=error) as reconcile,
            patch("ucode.cli.load_state", return_value=persisted),
            patch("ucode.cli.save_state") as save,
            patch("ucode.cli.time.time", return_value=1000),
            patch("ucode.cli.print_warning") as warning,
        ):
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
            reconcile.assert_called_once()
            save.assert_called_once_with(persisted)
            assert persisted[cli_mod.MANAGED_MCP_RETRY_KEY] == state[cli_mod.MANAGED_MCP_RETRY_KEY]
            assert state[cli_mod.MANAGED_MCP_RETRY_KEY]["after"] == 1060
        with (
            patch("ucode.cli.available_mcp_clients", return_value=["claude"]),
            patch("ucode.cli.configured_mcp_clients", return_value=["claude"]),
            patch("ucode.cli.reconcile_managed_mcp_servers", side_effect=error) as reconcile,
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.save_state"),
            patch("ucode.cli.time.time", return_value=1061),
            patch("ucode.cli.print_warning"),
        ):
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
            reconcile.assert_called_once()
        assert state[cli_mod.MANAGED_MCP_RETRY_KEY]["after"] == 1181
        assert cli_mod.MANAGED_MCP_RECONCILE_KEY not in state
        assert str(error) in warning.call_args.args[0]

    @pytest.mark.parametrize("error", [TypeError("bad client"), KeyError("missing key")])
    def test_launch_mcp_programming_error_is_not_retried_as_network_failure(self, error):
        managed = {
            "enabled_agents": {"claude": {}},
            "mcp_servers": {"names": ["system.ai.web_search"]},
        }
        state = {"workspace": "https://ws.example.com"}
        with (
            patch("ucode.cli.available_mcp_clients", return_value=["claude"]),
            patch("ucode.cli.configured_mcp_clients", return_value=["claude"]),
            patch("ucode.cli.reconcile_managed_mcp_servers", side_effect=error),
            patch("ucode.cli.save_state") as save,
        ):
            with pytest.raises(type(error)):
                cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
        save.assert_not_called()

    def test_launch_mcp_state_save_failure_reports_registration_success(self):
        managed = {
            "enabled_agents": {"claude": {}},
            "mcp_servers": {"names": ["system.ai.web_search"]},
        }
        state = {"workspace": "https://ws.example.com", "available_tools": ["claude"]}
        with (
            patch("ucode.cli.available_mcp_clients", return_value=["claude"]),
            patch("ucode.cli.configured_mcp_clients", return_value=["claude"]),
            patch("ucode.cli.reconcile_managed_mcp_servers") as reconcile,
            patch("ucode.cli.load_state", return_value={}),
            patch("ucode.cli.save_state", side_effect=OSError("disk full")),
            patch("ucode.cli.print_warning") as warning,
        ):
            cli_mod._reconcile_managed_mcp_on_launch(state, managed, "claude")
        reconcile.assert_called_once()
        assert "Registered workspace MCP servers" in warning.call_args.args[0]
        assert cli_mod.MANAGED_MCP_RETRY_KEY not in state

    @pytest.mark.parametrize(
        ("manifest", "expected_provider"),
        [(None, "main.default.relay"), ({"claude": {}}, None)],
    )
    def test_auto_configure_forwards_provider_unless_managed(self, manifest, expected_provider):
        # A managed config must still reject --provider with its own error later in the launch.
        with (
            patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
            patch("ucode.cli.configure_shared_state", return_value=MINIMAL_STATE),
            patch(
                "ucode.cli._fetch_managed_config",
                return_value=ManagedConfigResult(manifest, False),
            ),
            patch("ucode.cli.configure_single_tool", return_value=MINIMAL_STATE) as mock_configure,
        ):
            cli_mod._auto_configure_tool("claude", provider="main.default.relay")

        mock_configure.assert_called_once_with("claude", MINIMAL_STATE, provider=expected_provider)

    @pytest.mark.parametrize("provider", [None, "main.default.other"])
    @pytest.mark.parametrize("tool", ["opencode", "kilo", "pi"])
    def test_auto_configure_uses_the_managed_provider_service(self, tool, provider):
        managed = {
            "enabled_agents": {
                tool: {"model_config": {"model_provider_service": "main.default.mps"}}
            }
        }
        with (
            patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
            patch("ucode.cli.configure_shared_state", return_value=MINIMAL_STATE),
            patch(
                "ucode.cli._fetch_managed_config",
                return_value=ManagedConfigResult(managed, False),
            ),
            # The workspace has no Databricks models for the agent, only the admin's service.
            patch("ucode.agents.check_gateway_endpoint", return_value=False),
            patch("ucode.agents._configure_one", side_effect=lambda t, s, *a, **k: s) as one,
            patch("ucode.agents.save_state"),
            patch("ucode.cli._print_first_run_summary"),
        ):
            cli_mod._auto_configure_tool(tool, provider=provider)

        assert one.call_args.args[2] == "main.default.mps"

    def test_skipped_when_already_configured(self):
        """Auto-configure is skipped when workspace and tool are already set up."""
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies") as mock_bootstrap,
            patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
            patch("ucode.cli._auto_configure_tool") as mock_auto,
            patch("ucode.cli.configure_shared_state", return_value=MINIMAL_STATE),
            patch(
                "ucode.cli.ensure_provider_state",
                return_value=MINIMAL_STATE,
            ),
            patch(
                "ucode.cli.resolve_launch_model",
                return_value=(MINIMAL_STATE, "databricks-claude-sonnet-4"),
            ),
            patch("ucode.cli.configure_tool", return_value=MINIMAL_STATE),
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent"),
        ):
            runner.invoke(app, ["claude"])
        mock_bootstrap.assert_called_once_with("claude", skip_cli_version_check=False)
        mock_auto.assert_not_called()

    def test_skip_preflight_bypasses_cli_version_check(self):
        """`--skip-preflight` tells bootstrap to skip the CLI minimum-version gate,
        so a public-preview `databricks` (e.g. v0.299.2) isn't a false positive."""
        with (
            patch("ucode.cli.ensure_bootstrap_dependencies") as mock_bootstrap,
            patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
            patch("ucode.cli._auto_configure_tool"),
            patch("ucode.cli.configure_shared_state", return_value=MINIMAL_STATE),
            patch("ucode.cli.ensure_provider_state", return_value=MINIMAL_STATE),
            patch(
                "ucode.cli.resolve_launch_model",
                return_value=(MINIMAL_STATE, "databricks-claude-sonnet-4"),
            ),
            patch("ucode.cli.configure_tool", return_value=MINIMAL_STATE),
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent"),
        ):
            result = runner.invoke(app, ["claude", "--skip-preflight"])
        assert result.exit_code == 0, result.output
        mock_bootstrap.assert_called_once_with("claude", skip_cli_version_check=True)


@pytest.mark.parametrize(
    ("tool", "expected"),
    [
        ("claude", "Launching Claude Code with Unity Gateway"),
        ("codex", "Launching Codex with Unity Gateway"),
        ("gemini", "Launching Gemini CLI with Unity Gateway"),
        ("opencode", "Launching OpenCode with Unity Gateway"),
        ("copilot", "Launching GitHub Copilot CLI with Unity Gateway"),
        ("pi", "Launching Pi with Unity Gateway"),
    ],
)
def test_launch_title(tool, expected):
    from ucode.cli import _launch_title

    assert _launch_title(tool) == expected


def test_cursor_launch_uses_unity_gateway_branding():
    with (
        patch("ucode.cli.shutil.which", return_value="/usr/local/bin/cursor-agent"),
        patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
        patch("ucode.agents.cursor.launch") as mock_launch,
    ):
        result = runner.invoke(app, ["cursor"])

    assert result.exit_code == 0, result.output
    assert "Unity Gateway with Cursor" in result.output
    assert "--experimental" not in result.output
    mock_launch.assert_called_once_with(
        MINIMAL_STATE, [], binary="/usr/local/bin/cursor-agent", experimental=False
    )


def test_cursor_launch_experimental_flag_forwarded():
    with (
        patch("ucode.cli.shutil.which", return_value="/usr/local/bin/cursor-agent"),
        patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
        patch("ucode.agents.cursor.launch") as mock_launch,
    ):
        result = runner.invoke(app, ["cursor", "--experimental", "--resume"])

    assert result.exit_code == 0, result.output
    assert "temporary" in result.output
    assert "2026.12.14" in result.output
    mock_launch.assert_called_once_with(
        MINIMAL_STATE, ["--resume"], binary="/usr/local/bin/cursor-agent", experimental=True
    )


def test_cursor_ide_and_experimental_flag_are_hidden_from_help():
    root_help = runner.invoke(app, ["--help"])
    assert root_help.exit_code == 0
    assert "cursor-ide" not in root_help.output

    cursor_help = runner.invoke(app, ["cursor", "--help"])
    assert cursor_help.exit_code == 0
    assert "--experimental" not in cursor_help.output


def test_cursor_ide_requires_experimental_flag():
    with (
        patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
        patch("ucode.agents.desktop.cursor_ide.launch") as mock_launch,
    ):
        result = runner.invoke(app, ["cursor-ide"])

    assert result.exit_code == 1
    assert "--experimental" in result.output
    assert "3.34" in result.output
    mock_launch.assert_not_called()


def test_cursor_ide_launch_uses_unity_gateway_branding():
    with (
        patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
        patch("ucode.agents.desktop.cursor_ide.launch") as mock_launch,
    ):
        result = runner.invoke(app, ["cursor-ide", "--experimental", "/tmp/project"])

    assert result.exit_code == 0, result.output
    assert "Unity Gateway with Cursor IDE" in result.output
    assert "temporary" in result.output
    assert "3.34" in result.output
    mock_launch.assert_called_once_with(MINIMAL_STATE, ["/tmp/project"])


@pytest.mark.parametrize(
    "names,expected",
    [
        (["b.mcp", "a.mcp"], "2 (a.mcp, b.mcp)"),  # counted, deduped, sorted
        (["a.mcp", "a.mcp"], "1 (a.mcp)"),
        ([], "[dim]none configured[/dim]"),
        (["", None], "[dim]none configured[/dim]"),
        ([f"s{i}" for i in range(7)], "7 (s0, s1, s2, s3, s4, ...)"),  # truncated past 5
    ],
)
def test_configured_summary(names, expected):
    from ucode.cli import _configured_summary

    assert _configured_summary(names) == expected


def test_print_managed_summary_counts_registered_mcps_and_skills():
    # The `ug configure` completion panel counts the MCP servers reconcile registered this run and
    # the managed skills ug wrote to disk, not the admin's raw selector (AIGTWY-4789).
    from ucode.cli import _print_managed_summary, console

    managed = {"enabled_agents": {"claude": {}, "codex": {}}}
    state = {"workspace": "https://example.databricks.com"}
    with patch("ucode.cli.records_for_scope", return_value=[{"bundle_name": "debug-ci"}]):
        with console.capture() as capture:
            _print_managed_summary(
                managed, state, tool=None, registered_mcps=["jira-mcp", "github-mcp"]
            )

    output = re.sub(r"\s+", " ", capture.get())
    assert "MCPs: 2 (github-mcp, jira-mcp)" in output
    assert "Skills: 1 (debug-ci)" in output


class TestConfigureAgentFlag:
    def test_no_flag_calls_configure_all(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure"])
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(offer_optional_setup=True)

    def test_optional_setup_installs_ai_tools_and_configures_mcp(self):
        import ucode.cli as cli_mod

        state = {"available_tools": ["claude", "codex"]}
        configured_state = {
            **state,
            "mcp_servers": [
                {
                    "name": "system-ai-github",
                    "url": "https://workspace.example/api/2.0/mcp/system.ai.github",
                    "clients": ["claude"],
                }
            ],
        }
        with (
            patch("ucode.cli.prompt_yes_no", return_value=True) as mock_prompt,
            patch("ucode.cli.save_state") as mock_save,
            patch("ucode.cli.install_databricks_ai_tools_for_agents") as mock_install,
            patch("ucode.cli.configure_mcp_command") as mock_mcp,
            patch("ucode.cli.load_state", return_value=configured_state),
            patch("ucode.cli.load_managed_mcp_servers", return_value=[]),
            patch("ucode.agents.desktop.setup.configure_claude_code_plugin") as mock_configure_code,
            patch("ucode.agents.desktop.setup.configure_claude_cowork") as mock_configure_cowork,
        ):
            cli_mod._configure_optional_setup(state, ["claude", "codex"])

        mock_prompt.assert_called_once_with("Configure MCP servers, skills, and plugins?")
        assert state["databricks_ai_tools_enabled"] is True
        mock_save.assert_called_once_with(state)
        mock_install.assert_called_once_with(["claude", "codex"], state)
        mock_mcp.assert_called_once_with()
        mock_configure_code.assert_called_once_with(configured_state["mcp_servers"])
        mock_configure_cowork.assert_called_once_with(
            configured_state, configured_state["mcp_servers"], sync_plugin=True
        )

    def test_cowork_sync_merges_user_and_managed_mcp_servers(self):
        import ucode.cli as cli_mod

        state = {
            **MINIMAL_STATE,
            "available_tools": ["claude"],
            "mcp_servers": [
                {
                    "name": "user-server",
                    "url": "https://workspace.example/user",
                    "clients": ["claude"],
                }
            ],
        }
        managed = [
            {
                "name": "managed-server",
                "url": "https://workspace.example/managed",
                "clients": ["claude"],
            }
        ]
        with (
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.agents.desktop.setup.configure_claude_code_plugin") as mock_code,
            patch("ucode.agents.desktop.setup.configure_claude_cowork") as mock_configure,
        ):
            cli_mod._sync_claude_cowork_plugin(state, managed_mcp_servers=managed)

        mock_code.assert_called_once_with([*state["mcp_servers"], *managed])
        mock_configure.assert_called_once_with(
            state, [*state["mcp_servers"], *managed], sync_plugin=True
        )

    def test_cowork_sync_loads_managed_mcp_servers_when_not_supplied(self):
        import ucode.cli as cli_mod

        state = {
            **MINIMAL_STATE,
            "available_tools": ["claude"],
            "mcp_servers": [],
        }
        managed = [
            {
                "name": "managed-server",
                "url": "https://workspace.example/managed",
                "clients": ["claude"],
            }
        ]
        with (
            patch("ucode.cli.load_state", side_effect=AssertionError("must not reload state")),
            patch("ucode.cli.load_managed_mcp_servers", return_value=managed) as mock_managed,
            patch("ucode.agents.desktop.setup.configure_claude_code_plugin") as mock_code,
            patch("ucode.agents.desktop.setup.configure_claude_cowork") as mock_configure,
        ):
            cli_mod._sync_claude_cowork_plugin(state)

        mock_managed.assert_called_once_with(state, {"claude"})
        mock_code.assert_called_once_with(managed)
        mock_configure.assert_called_once_with(state, managed, sync_plugin=True)

    def test_cowork_sync_preserves_explicit_empty_managed_mcp_state(self):
        import ucode.cli as cli_mod

        state = {
            **MINIMAL_STATE,
            "available_tools": ["claude"],
            "mcp_servers": [],
        }
        with (
            patch(
                "ucode.cli.load_managed_mcp_servers",
                side_effect=AssertionError("explicit managed state must be preserved"),
            ),
            patch("ucode.agents.desktop.setup.configure_claude_code_plugin") as mock_code,
            patch("ucode.agents.desktop.setup.configure_claude_cowork") as mock_configure,
        ):
            cli_mod._sync_claude_cowork_plugin(state, managed_mcp_servers=[])

        mock_code.assert_called_once_with([])
        mock_configure.assert_called_once_with(state, [], sync_plugin=True)

    @pytest.mark.parametrize("mcp_clients", [[], ["codex"], ["claude"]])
    def test_cowork_sync_skips_when_claude_is_not_configured(self, mcp_clients):
        import ucode.cli as cli_mod

        servers = [{"name": "system-ai-github", "clients": ["claude"]}]
        state = {
            **MINIMAL_STATE,
            "available_tools": ["codex"],
            "mcp_clients": mcp_clients,
            "mcp_servers": servers,
        }
        with (
            patch("ucode.agents.desktop.setup.configure_claude_code_plugin") as mock_code,
            patch("ucode.agents.desktop.setup.configure_claude_cowork") as mock_configure,
        ):
            cli_mod._sync_claude_cowork_plugin(state, managed_mcp_servers=[])

        mock_configure.assert_not_called()
        if "claude" in mcp_clients:
            mock_code.assert_called_once_with(servers)
        else:
            mock_code.assert_not_called()

    def test_cowork_sync_excludes_non_claude_servers(self):
        import ucode.cli as cli_mod

        claude_server = {
            "name": "claude-server",
            "url": "https://workspace.example/claude",
            "clients": ["claude", "cursor"],
        }
        cursor_only = {
            "name": "cursor-only-server",
            "url": "https://workspace.example/cursor",
            "clients": ["cursor"],
        }
        managed_claude = {
            "name": "managed-claude",
            "url": "https://workspace.example/managed-claude",
            "clients": ["claude"],
        }
        managed_cursor_only = {
            "name": "managed-cursor",
            "url": "https://workspace.example/managed-cursor",
            "clients": ["cursor"],
        }
        state = {
            **MINIMAL_STATE,
            "available_tools": ["claude"],
            "mcp_servers": [claude_server, cursor_only],
        }
        with (
            patch("ucode.agents.desktop.setup.configure_claude_code_plugin") as mock_code,
            patch("ucode.agents.desktop.setup.configure_claude_cowork") as mock_configure,
        ):
            cli_mod._sync_claude_cowork_plugin(
                state, managed_mcp_servers=[managed_claude, managed_cursor_only]
            )

        expected = [claude_server, managed_claude]
        mock_code.assert_called_once_with(expected)
        mock_configure.assert_called_once_with(state, expected, sync_plugin=True)

    def test_optional_setup_decline_does_nothing(self):
        import ucode.cli as cli_mod

        with (
            patch("ucode.cli.prompt_yes_no", return_value=False),
            patch("ucode.cli.save_state") as mock_save,
            patch("ucode.cli.install_databricks_ai_tools_for_agents") as mock_install,
            patch("ucode.cli.configure_mcp_command") as mock_mcp,
        ):
            state = {}
            cli_mod._configure_optional_setup(state, ["claude"])

        assert state["databricks_ai_tools_enabled"] is False
        mock_save.assert_called_once_with(state)
        mock_install.assert_not_called()
        mock_mcp.assert_not_called()

    def test_agents_flag_skips_mcp_prompt(self):
        # Flag-driven (non-interactive) runs must stay scriptable: no MCP prompt.
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command"),
        ):
            result = runner.invoke(app, ["configure", "--agents", "claude,codex"])
        assert result.exit_code == 0, result.output

    def test_agents_flag_calls_configure_with_tools(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary") as mock_install,
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure", "--agents", "claude,codex"])
        assert result.exit_code == 0, result.output
        mock_install.assert_not_called()
        mock_cfg.assert_called_once_with(
            selected_tools=["claude", "codex"],
        )

    def test_agents_flag_normalizes_aliases_and_dedupes(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure", "--agents", " claude-code, codex,claude "])
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(
            selected_tools=["claude", "codex"],
        )

    def test_workspace_flag_calls_configure_with_workspace(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(
                app,
                ["configure", "--workspace", "first.databricks.com"],
            )
        assert result.exit_code == 0, result.output
        # A bare host is normalized to an https URL.
        mock_cfg.assert_called_once_with(
            workspaces=[("https://first.databricks.com", None)],
        )

    def test_agents_and_workspace_flags_call_configure_with_both(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(
                app,
                ["configure", "--agents", "claude,codex", "--workspace", "https://first.com"],
            )
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(
            selected_tools=["claude", "codex"],
            workspaces=[("https://first.com", None)],
        )

    def test_agent_and_workspace_flags_call_configure_with_both(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary") as mock_install,
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(
                app,
                ["configure", "--agent", "claude", "--workspace", "https://first.com"],
            )
        assert result.exit_code == 0, result.output
        mock_install.assert_called_once_with("claude", strict=True)
        mock_cfg.assert_called_once_with("claude", workspaces=[("https://first.com", None)])

    def test_deprecated_workspaces_alias_forwards_single_workspace(self):
        # `--workspaces` is a hidden alias of `--workspace` and takes one URL.
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure", "--workspaces", "first.databricks.com"])
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(
            workspaces=[("https://first.databricks.com", None)],
        )

    def test_workspace_and_workspaces_are_mutually_exclusive(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(
                app,
                [
                    "configure",
                    "--workspace",
                    "https://a.databricks.com",
                    "--workspaces",
                    "https://b.databricks.com",
                ],
            )
        assert result.exit_code == 1
        assert "not both" in _strip_ansi(result.output)
        mock_cfg.assert_not_called()

    def test_agent_flag_calls_configure_with_tool(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary") as mock_install,
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure", "--agent", "claude"])
        assert result.exit_code == 0, result.output
        mock_install.assert_called_once_with("claude", strict=True)
        mock_cfg.assert_called_once_with("claude")

    @pytest.mark.parametrize("flag", ["--enable-fable", "--disable-fable"])
    def test_fable_toggles_removed(self, flag):
        result = runner.invoke(app, ["configure", flag])
        assert result.exit_code == 2
        assert "No such option" in _strip_ansi(result.output)

    def test_removed_configure_options_hidden_from_help(self):
        result = runner.invoke(app, ["configure", "--help"])
        assert result.exit_code == 0
        for flag in ("--enable-fable", "--disable-fable", "--skip-upgrade", "--skip-unavailable"):
            assert flag not in _strip_ansi(result.output)

    def test_skip_upgrade_flag_is_noop(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
            # Fully-interactive configure ends by offering the MCP step; decline it.
            patch("ucode.cli.prompt_yes_no", return_value=False),
            patch("ucode.cli.configure_mcp_command"),
        ):
            result = runner.invoke(app, ["configure", "--skip-upgrade"])
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(offer_optional_setup=True)

    def test_disable_databricks_ai_tools_forwards_false_and_skips_prompt(self):
        # An explicit flag suppresses the interactive prompt and forwards the choice.
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
            # Fully-interactive configure ends by offering the MCP step; decline it.
            patch("ucode.cli.prompt_yes_no", return_value=False),
            patch("ucode.cli.configure_mcp_command"),
        ):
            result = runner.invoke(app, ["configure", "--disable-databricks-ai-tools"])
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(databricks_ai_tools_enabled=False)

    @pytest.mark.parametrize(
        ("flag", "expected"),
        [("--enable-server-side-web-search", True), ("--disable-server-side-web-search", False)],
    )
    def test_server_side_web_search_flag_forwards_choice(self, flag, expected):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure", flag, "--agents", "claude"])
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(
            selected_tools=["claude"], claude_server_side_web_search=expected
        )

    def test_enable_databricks_ai_tools_with_agents_forwards_true(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(
                app, ["configure", "--enable-databricks-ai-tools", "--agents", "claude,codex"]
            )
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(
            selected_tools=["claude", "codex"],
            databricks_ai_tools_enabled=True,
        )

    def test_skip_upgrade_flag_with_agent_is_noop(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary") as mock_install,
            patch("ucode.cli.configure_workspace_command"),
        ):
            result = runner.invoke(app, ["configure", "--agent", "claude", "--skip-upgrade"])
        assert result.exit_code == 0, result.output
        mock_install.assert_called_once_with("claude", strict=True)

    def test_skip_upgrade_flag_with_agents_is_noop(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure", "--agents", "claude,codex", "--skip-upgrade"])
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(
            selected_tools=["claude", "codex"],
        )

    def test_agent_flag_normalizes_alias(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure", "--agent", "claude-code"])
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with("claude")

    def test_agent_flag_rejects_unknown(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure", "--agent", "bogus"])
        assert result.exit_code != 0
        mock_cfg.assert_not_called()

    def test_agents_flag_rejects_unknown(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure", "--agents", "claude,bogus"])
        assert result.exit_code != 0
        assert "Unsupported tool 'bogus'" in result.output
        assert "codex, claude, gemini, opencode, kilo, copilot, pi" in " ".join(
            result.output.split()
        )
        mock_cfg.assert_not_called()

    def test_agents_flag_rejects_empty_list(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure", "--agents", ","])
        assert result.exit_code != 0
        mock_cfg.assert_not_called()

    def test_agent_and_agents_flags_are_mutually_exclusive(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure", "--agent", "claude", "--agents", "codex"])
        assert result.exit_code != 0
        mock_cfg.assert_not_called()

    def test_workspace_flag_rejects_comma_separated_list(self):
        # `--workspace` takes a single URL; the old comma-list syntax is rejected
        # with an actionable error instead of being treated as one bad URL.
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(
                app,
                ["configure", "--workspace", "https://first.com,https://second.com"],
            )
        assert result.exit_code != 0
        assert "single workspace" in _strip_ansi(result.output)
        mock_cfg.assert_not_called()


class TestConfigureMcpFlag:
    def test_mcp_with_agents_configures_then_registers_services(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
            patch("ucode.cli.configure_mcp_command") as mock_mcp,
            patch("ucode.cli._sync_claude_cowork_plugin") as mock_sync,
        ):
            result = runner.invoke(
                app,
                ["configure", "--agents", "claude", "--mcp", "system.ai.slack,system.ai.github"],
            )
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(
            selected_tools=["claude"],
        )
        mock_mcp.assert_called_once_with(services={"system.ai.slack", "system.ai.github"})
        mock_sync.assert_called_once_with()

    def test_mcp_only_configures_workspace_without_agent_picker(self):
        # `--mcp` with no --agents (e.g. Cursor): configure the workspace directly,
        # never the interactive agent picker, then register the MCP service.
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
            patch("ucode.cli._configure_shared_workspace_states") as mock_shared,
            patch("ucode.cli.configure_mcp_command") as mock_mcp,
            patch("ucode.cli._sync_claude_cowork_plugin") as mock_sync,
        ):
            result = runner.invoke(
                app,
                [
                    "configure",
                    "--workspace",
                    "https://ws.databricks.com",
                    "--mcp",
                    "system.ai.slack",
                ],
            )
        assert result.exit_code == 0, result.output
        # Never the model-agent picker path.
        mock_cfg.assert_not_called()
        mock_shared.assert_called_once()
        # Workspace-only: no model tools fetched.
        assert (
            mock_shared.call_args.kwargs.get("tools") == [] or mock_shared.call_args.args[1] == []
        )
        mock_mcp.assert_called_once_with(services={"system.ai.slack"})
        mock_sync.assert_called_once_with()

    @pytest.mark.parametrize("flag", [True, False])
    @pytest.mark.parametrize("extra", [["--mcp", "system.ai.slack"], ["--agents", "cursor"]])
    def test_mcp_only_and_cursor_paths_forward_server_side_web_search(self, flag, extra):
        option = "--enable-server-side-web-search" if flag else "--disable-server-side-web-search"
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.configure_workspace_command"),
            patch("ucode.cli._configure_shared_workspace_states") as mock_shared,
            patch("ucode.cli.configure_mcp_command"),
            patch("ucode.cli._sync_claude_cowork_plugin"),
            patch("ucode.cli._restore_mcp_after_workspace_switch"),
        ):
            result = runner.invoke(
                app, ["configure", "--workspace", "https://ws.databricks.com", option, *extra]
            )
        assert result.exit_code == 0, result.output
        assert mock_shared.call_args.kwargs["claude_server_side_web_search"] is flag

    def test_mcp_rejects_bare_short_name(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.configure_workspace_command"),
            patch("ucode.cli._configure_shared_workspace_states"),
            patch("ucode.cli.configure_mcp_command") as mock_mcp,
        ):
            result = runner.invoke(
                app, ["configure", "--workspace", "https://ws.databricks.com", "--mcp", "slack"]
            )
        assert result.exit_code != 0
        mock_mcp.assert_not_called()


class TestConfigureAgentsSelection:
    @pytest.fixture(autouse=True)
    def _no_managed_config(self, monkeypatch):
        # `ug configure` now fetches the managed config, which shells out to the `databricks` CLI.
        # Default it to absent so these personal-flow tests never hit the CLI (it isn't on CI);
        # the managed-branch test overrides this.
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda state, **_k: (None, False))

    def test_workspace_configuration_uses_one_command_scoped_managed_write_session(
        self, monkeypatch
    ):
        events: list[str] = []

        @contextlib.contextmanager
        def capture_session():
            events.append("enter")
            try:
                yield
            finally:
                events.append("exit")

        monkeypatch.setattr(cli_mod, "managed_write_session", capture_session)
        monkeypatch.setattr(
            cli_mod,
            "_configure_workspace_command",
            lambda *args, **kwargs: events.append("configure") or 17,
        )

        assert (
            cli_mod.configure_workspace_command(
                selected_tools=["claude", "codex"],
                workspaces=[("https://example.databricks.com", None)],
            )
            == 17
        )
        assert events == ["enter", "configure", "exit"]

    @pytest.mark.parametrize(("keys", "expected"), [(" \r", ["codex"]), ("\r", [])])
    def test_interactive_picker_installs_only_checked_agents(self, monkeypatch, keys, expected):
        state = {**MINIMAL_STATE, "available_tools": []}
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *args, **kwargs: state)
        monkeypatch.setattr(
            cli_mod, "check_gateway_endpoint", lambda state, tool: tool in {"codex", "gemini"}
        )
        monkeypatch.setattr(cli_mod, "_maybe_select_provider_service", lambda tool, state: state)
        installed = []
        monkeypatch.setattr(
            cli_mod, "install_tool_binary", lambda tool, **kwargs: installed.append(tool) or True
        )
        configured = []
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda state, tools: configured.append(tools) or state,
        )

        with (
            create_pipe_input() as pipe,
            create_app_session(input=pipe, output=DummyOutput()),
        ):
            pipe.send_text(keys)
            assert (
                cli_mod.configure_workspace_command(
                    workspaces=[("https://example.databricks.com", None)]
                )
                == 0
            )

        assert installed == expected
        assert configured == ([expected] if expected else [])

    def test_selected_tools_skip_picker(self, monkeypatch):
        import ucode.cli as cli_mod

        state = {**MINIMAL_STATE, "available_tools": []}
        monkeypatch.setattr(
            cli_mod,
            "_prompt_for_configuration",
            lambda tool=None: ("https://example.com", None),
        )
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *args, **kwargs: state)
        monkeypatch.setattr(
            cli_mod, "check_gateway_endpoint", lambda state, tool: tool in {"claude", "codex"}
        )
        monkeypatch.setattr(
            cli_mod,
            "prompt_for_tools",
            lambda available: pytest.fail("prompt_for_tools should not be called"),
        )
        install_calls: list[str] = []
        monkeypatch.setattr(
            cli_mod,
            "install_tool_binary",
            lambda tool, strict=False: install_calls.append(tool) or True,
        )
        configured: list[list[str]] = []
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda state, tools: configured.append(tools) or {**state, "available_tools": tools},
        )

        assert cli_mod.configure_workspace_command(selected_tools=["claude", "codex"]) == 0
        assert install_calls == ["claude", "codex"]
        assert configured == [["claude", "codex"]]

    def _picker(self, monkeypatch, tool, *, services, answers, text=("main.models",)):
        state = {**MINIMAL_STATE, "provider_services": {tool: "old.mps.name"}}
        monkeypatch.setattr(cli_mod, "get_databricks_token", lambda *a: "token")
        names, reason = services
        monkeypatch.setattr(
            cli_mod,
            "tool_provider_service_choices",
            lambda *a: ([(name, name) for name in names], reason),
        )
        saved: list[dict] = []
        monkeypatch.setattr(cli_mod, "save_state", lambda s: saved.append(dict(s)))
        asked: list[list[str]] = []
        replies = iter(answers)

        def _select(prompt, options):
            asked.append([value for value, _ in options])
            return next(replies)

        monkeypatch.setattr(cli_mod, "prompt_for_selection", _select)
        texts = iter(text)
        monkeypatch.setattr(cli_mod, "prompt_for_text", lambda *a, **k: next(texts))
        return state, saved, asked

    def test_picker_saves_custom_model_location_and_clears_provider(self, monkeypatch):
        state, saved, asked = self._picker(
            monkeypatch, "claude", services=(["a.b.mps"], None), answers=["location"]
        )

        result = cli_mod._maybe_select_provider_service("claude", state)

        assert asked == [["databricks", "mps", "location"]]
        assert cli_mod.get_model_location(result, "claude") == "main.models"
        assert cli_mod.get_provider_service(result, "claude") is None
        assert saved

    def test_picker_offers_location_when_provider_feature_unavailable(self, monkeypatch):
        state, _saved, asked = self._picker(
            monkeypatch,
            "codex",
            services=([], "model provider services are not enabled"),
            answers=["location"],
        )
        monkeypatch.setattr(cli_mod, "is_model_provider_feature_unavailable", lambda r: True)

        result = cli_mod._maybe_select_provider_service("codex", state)

        assert asked == [["databricks", "location"]]
        assert cli_mod.get_model_location(result, "codex") == "main.models"

    def test_picker_offers_location_for_copilot(self, monkeypatch):
        state, _saved, asked = self._picker(
            monkeypatch, "copilot", services=(["a.b.mps"], None), answers=["location"]
        )

        result = cli_mod._maybe_select_provider_service("copilot", state)

        assert asked == [["databricks", "mps", "location"]]
        assert cli_mod.get_model_location(result, "copilot") == "main.models"
        assert cli_mod.get_provider_service(result, "copilot") is None

    def test_picker_reprompts_until_location_is_valid(self, monkeypatch):
        state, _saved, _asked = self._picker(
            monkeypatch,
            "claude",
            services=(["a.b.mps"], None),
            answers=["location"],
            text=("not-a-schema", "a.b.c", "main.models"),
        )

        result = cli_mod._maybe_select_provider_service("claude", state)

        assert cli_mod.get_model_location(result, "claude") == "main.models"

    def test_picker_cancelled_location_prompt_exits_without_saving(self, monkeypatch):
        state, saved, _asked = self._picker(
            monkeypatch, "claude", services=(["a.b.mps"], None), answers=["location"]
        )
        monkeypatch.setattr(cli_mod, "prompt_for_text", lambda *a, **k: None)

        with pytest.raises(KeyboardInterrupt):
            cli_mod._maybe_select_provider_service("claude", state)

        assert saved == []

    def test_picker_databricks_and_mps_clear_saved_location(self, monkeypatch):
        state, _saved, _asked = self._picker(
            monkeypatch, "claude", services=(["a.b.mps"], None), answers=["databricks"]
        )
        state["model_locations"] = {"claude": "main.old"}
        result = cli_mod._maybe_select_provider_service("claude", state)
        assert cli_mod.get_model_location(result, "claude") is None
        assert cli_mod.get_provider_service(result, "claude") is None

        state, _saved, _asked = self._picker(
            monkeypatch, "claude", services=(["a.b.mps"], None), answers=["mps", "a.b.mps"]
        )
        state["model_locations"] = {"claude": "main.old"}
        result = cli_mod._maybe_select_provider_service("claude", state)
        assert cli_mod.get_model_location(result, "claude") is None
        assert cli_mod.get_provider_service(result, "claude") == "a.b.mps"

    def test_picker_shows_service_labels(self, monkeypatch):
        state, _saved, _asked = self._picker(
            monkeypatch, "copilot", services=([], None), answers=[]
        )
        label = "a.b.seats (GitHub Copilot subscription)"
        monkeypatch.setattr(
            cli_mod, "tool_provider_service_choices", lambda *a: ([("a.b.seats", label)], None)
        )
        shown: list[list[tuple[str, str]]] = []
        replies = iter(["mps", "a.b.seats"])
        monkeypatch.setattr(
            cli_mod,
            "prompt_for_selection",
            lambda prompt, options: shown.append(list(options)) or next(replies),
        )

        result = cli_mod._maybe_select_provider_service("copilot", state)

        assert shown[1] == [("a.b.seats", label)]
        assert cli_mod.get_provider_service(result, "copilot") == "a.b.seats"

    def test_picker_gemini_has_no_custom_location(self, monkeypatch):
        state, _saved, asked = self._picker(
            monkeypatch, "gemini", services=(["a.b.g"], None), answers=["databricks"]
        )

        cli_mod._maybe_select_provider_service("gemini", state)

        assert asked == [["databricks", "mps"]]

    def test_provider_picker_gated_by_interactive_path(self, monkeypatch):
        import ucode.cli as cli_mod

        state = {**MINIMAL_STATE, "available_tools": []}
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda s, t: t == "claude")
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        monkeypatch.setattr(
            cli_mod, "configure_selected_tools", lambda s, tools: {**s, "available_tools": tools}
        )
        picked_for: list[str] = []
        monkeypatch.setattr(
            cli_mod,
            "_maybe_select_provider_service",
            lambda tool, s: picked_for.append(tool) or s,
        )

        # Non-interactive (--agents passed): no provider picker.
        cli_mod.configure_workspace_command(
            selected_tools=["claude"], workspaces=[("https://w.com", None)]
        )
        assert picked_for == []

        # Interactive (`ucode configure`): picker offered for each picked tool.
        monkeypatch.setattr(
            cli_mod, "_prompt_for_configuration", lambda tool=None: ("https://w.com", None)
        )
        monkeypatch.setattr(cli_mod, "prompt_for_tools", lambda options: ["claude"])
        cli_mod.configure_workspace_command()
        assert picked_for == ["claude"]

    def test_managed_config_applies_all_enabled_and_skips_selection(self, monkeypatch):
        # A managed config means the admin dictates the agents, so `ug configure` applies it to every
        # enabled+available agent and does NOT prompt the developer to pick.
        import ucode.cli as cli_mod

        state = {**MINIMAL_STATE, "available_tools": []}
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(
            cli_mod,
            "refresh_managed_config",
            lambda s, **_k: ({"enabled_agents": {"claude": {}, "codex": {}}}, False),
        )
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda s, t: True)
        installed: list[str] = []
        monkeypatch.setattr(
            cli_mod,
            "install_tool_binary",
            lambda tool, **kwargs: installed.append(tool) or True,
        )
        monkeypatch.setattr(cli_mod, "resolve_state", lambda managed, s, tool: s)
        monkeypatch.setattr(cli_mod, "_print_managed_summary", lambda *a, **k: None)
        configured: list[str] = []
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda s, tools, **kwargs: configured.extend(tools) or s,
        )
        monkeypatch.setattr(
            cli_mod,
            "prompt_for_tools",
            lambda options: pytest.fail("must not prompt for tools when a managed config exists"),
        )

        assert cli_mod.configure_workspace_command(workspaces=[("https://w.com", None)]) == 0
        assert installed == ["claude", "codex"]
        assert configured == ["claude", "codex"]

    @pytest.mark.parametrize("skip", [True, False], ids=["skip_installs", "default"])
    def test_managed_config_skip_installs_configures_a_missing_agent(self, monkeypatch, skip):
        # Under --skip-installs a missing binary warns and the settings are still written;
        # without the flag a failed install skips the agent and fails the run.
        import ucode.agents as agents_mod

        state = {**MINIMAL_STATE, "available_tools": []}
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        managed = {"enabled_agents": {"claude": {}}}
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda *a, **k: (managed, False))
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda s, t: True)
        monkeypatch.setattr(cli_mod, "resolve_state", lambda managed, s, tool: s)
        monkeypatch.setattr(cli_mod, "_print_managed_summary", lambda *a, **k: None)
        configured: list[str] = []
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda s, tools, **kwargs: (
                configured.extend(tools)
                or {**s, "available_tools": tools, "last_configured_tools": tools}
            ),
        )
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: False)
        monkeypatch.setattr(agents_mod, "_skip_agent_installs", skip)

        if skip:
            assert cli_mod.configure_workspace_command(workspaces=[("https://w.com", None)]) == 0
            assert configured == ["claude"]
        else:
            with pytest.raises(RuntimeError, match="None of the coding agents"):
                cli_mod.configure_workspace_command(workspaces=[("https://w.com", None)])
            assert configured == []

    @pytest.mark.parametrize(
        ("agent_args", "expected", "unavailable", "failing_tool"),
        [
            (["--agents", "codex,claude"], ["codex", "claude"], None, "codex"),
            (["--agents", "claude,pi"], ["claude"], "Pi", None),
            (["--agents", "pi"], [], "Pi", None),
        ],
        ids=["subset", "disabled", "no-overlap"],
    )
    def test_managed_config_respects_agent_selection(
        self, monkeypatch, agent_args, expected, unavailable, failing_tool
    ):
        self._assert_managed_config_selection(
            monkeypatch, agent_args, expected, unavailable, failing_tool=failing_tool
        )

    @pytest.mark.parametrize("scope", [None, "--user", "--global"])
    def test_managed_selection_without_enabled_agents_across_scopes(self, monkeypatch, scope):
        monkeypatch.setattr(cli_mod, "_configure_global_from_agent_config", lambda **_kw: None)
        monkeypatch.setattr(cli_mod, "_require_shared_installation", lambda: None)
        self._assert_managed_config_selection(
            monkeypatch,
            ["--agents", "codex", *([scope] if scope else [])],
            [],
            "Codex",
            enabled_agents=("claude", "copilot"),
        )

    def test_managed_global_filter_excludes_skipped_per_user_agents_from_summary(self, monkeypatch):
        monkeypatch.setattr(cli_mod, "_configure_global_from_agent_config", lambda **_kw: None)
        monkeypatch.setattr(cli_mod, "_require_shared_installation", lambda: None)
        self._assert_managed_config_selection(
            monkeypatch,
            ["--global"],
            ["claude", "codex"],
            None,
            enabled_agents=("claude", "codex", "copilot"),
        )

    @pytest.mark.parametrize(
        ("enabled_agents", "expected", "kilo_ok", "exit_code"),
        [
            (("claude", "kilo"), ["claude"], True, 0),
            (("claude", "kilo"), ["claude"], False, 1),
            (("kilo",), [], True, 0),
            (("kilo",), [], False, 1),
        ],
        ids=["with-claude", "with-claude-kilo-fails", "kilo-only", "kilo-only-fails"],
    )
    def test_managed_global_writes_kilo_admin_keys_without_per_user_config(
        self, monkeypatch, enabled_agents, expected, kilo_ok, exit_code
    ):
        monkeypatch.setattr(cli_mod, "_configure_global_from_agent_config", lambda **_kw: None)
        monkeypatch.setattr(cli_mod, "_require_shared_installation", lambda: None)
        apply_kilo = MagicMock(return_value=kilo_ok)
        monkeypatch.setattr(cli_mod, "_apply_kilo_native_config_machine_wide", apply_kilo)
        state = {**MINIMAL_STATE, "available_tools": []}
        managed = {"enabled_agents": {name: {} for name in enabled_agents}}
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(cli_mod, "load_state", lambda: state)
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda *a, **k: (managed, False))
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda *a: True)
        monkeypatch.setattr(cli_mod, "resolve_state", lambda _m, s, _t: dict(s))
        monkeypatch.setattr(cli_mod, "records_for_scope", lambda *_a: [])
        monkeypatch.setattr(cli_mod, "_restore_mcp_after_workspace_switch", lambda *a: None)
        monkeypatch.setattr(cli_mod, "_sync_claude_cowork_plugin", lambda *a, **k: None)
        monkeypatch.setattr(
            "ucode.agents.desktop.setup.configure_claude_desktop", lambda *a, **k: None
        )
        monkeypatch.setattr(cli_mod, "install_tool_binary", MagicMock(return_value=True))
        monkeypatch.setattr(
            cli_mod,
            "_expand_managed_model_sources",
            MagicMock(side_effect=lambda m, _s, _t: (m, {})),
        )
        configure = MagicMock(
            side_effect=lambda s, tools, **_k: {
                **s,
                "available_tools": [*(s.get("available_tools") or []), *tools],
                "last_configured_tools": list(tools),
            }
        )
        monkeypatch.setattr(cli_mod, "configure_selected_tools", configure)
        monkeypatch.setattr(cli_mod, "reconcile_managed_mcp_servers", MagicMock(return_value=[]))
        monkeypatch.setattr(cli_mod, "reconcile_managed_skills", MagicMock(return_value=([], [])))

        result = runner.invoke(
            app, ["configure", "--workspace", "https://example.databricks.com", "--global"]
        )

        output = " ".join(_strip_ansi(result.output).split())
        assert result.exit_code == exit_code, output
        apply_kilo.assert_called_once()
        assert apply_kilo.call_args.args[0] is managed
        assert [tool for call in configure.call_args_list for tool in call.args[1]] == expected
        assert "Skipped Kilo" not in output
        if not kilo_ok:
            assert "could not configure Kilo Code;" in output

    @pytest.mark.parametrize(
        ("enabled_agents", "expected", "opencode_ok", "exit_code"),
        [
            (("claude", "opencode"), ["claude"], True, 0),
            (("claude", "opencode"), ["claude"], False, 1),
            (("opencode",), [], True, 0),
            (("opencode",), [], False, 1),
        ],
        ids=["with-claude", "with-claude-opencode-fails", "opencode-only", "opencode-only-fails"],
    )
    def test_managed_global_writes_opencode_admin_keys_without_per_user_config(
        self, monkeypatch, enabled_agents, expected, opencode_ok, exit_code
    ):
        monkeypatch.setattr(cli_mod, "_configure_global_from_agent_config", lambda **_kw: None)
        monkeypatch.setattr(cli_mod, "_require_shared_installation", lambda: None)
        apply_opencode = MagicMock(return_value=opencode_ok)
        monkeypatch.setattr(cli_mod, "_apply_opencode_native_config_machine_wide", apply_opencode)
        state = {**MINIMAL_STATE, "available_tools": []}
        managed = {"enabled_agents": {name: {} for name in enabled_agents}}
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(cli_mod, "load_state", lambda: state)
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda *a, **k: (managed, False))
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda *a: True)
        monkeypatch.setattr(cli_mod, "resolve_state", lambda _m, s, _t: dict(s))
        monkeypatch.setattr(cli_mod, "records_for_scope", lambda *_a: [])
        monkeypatch.setattr(cli_mod, "_restore_mcp_after_workspace_switch", lambda *a: None)
        monkeypatch.setattr(cli_mod, "_sync_claude_cowork_plugin", lambda *a, **k: None)
        monkeypatch.setattr(
            "ucode.agents.desktop.setup.configure_claude_desktop", lambda *a, **k: None
        )
        monkeypatch.setattr(cli_mod, "install_tool_binary", MagicMock(return_value=True))
        monkeypatch.setattr(
            cli_mod,
            "_expand_managed_model_sources",
            MagicMock(side_effect=lambda m, _s, _t: (m, {})),
        )
        configure = MagicMock(
            side_effect=lambda s, tools, **_k: {
                **s,
                "available_tools": [*(s.get("available_tools") or []), *tools],
                "last_configured_tools": list(tools),
            }
        )
        monkeypatch.setattr(cli_mod, "configure_selected_tools", configure)
        monkeypatch.setattr(cli_mod, "reconcile_managed_mcp_servers", MagicMock(return_value=[]))
        monkeypatch.setattr(cli_mod, "reconcile_managed_skills", MagicMock(return_value=([], [])))

        result = runner.invoke(
            app, ["configure", "--workspace", "https://example.databricks.com", "--global"]
        )

        output = " ".join(_strip_ansi(result.output).split())
        assert result.exit_code == exit_code, output
        apply_opencode.assert_called_once()
        assert apply_opencode.call_args.args[0] is managed
        assert [tool for call in configure.call_args_list for tool in call.args[1]] == expected
        assert "Skipped OpenCode" not in output
        if not opencode_ok:
            assert "could not configure OpenCode;" in output

    def test_managed_configure_withdraws_opencode_native_config_when_not_enabled(self, monkeypatch):
        withdraw_opencode = MagicMock()
        monkeypatch.setattr(cli_mod, "_withdraw_opencode_native_config", withdraw_opencode)
        monkeypatch.setattr(cli_mod, "_withdraw_kilo_native_config", lambda: None)
        state = {**MINIMAL_STATE, "available_tools": []}
        managed = {"enabled_agents": {"claude": {}}}
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(cli_mod, "load_state", lambda: state)
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda *a, **k: (managed, False))
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda *a: True)
        monkeypatch.setattr(cli_mod, "resolve_state", lambda _m, s, _t: dict(s))
        monkeypatch.setattr(cli_mod, "records_for_scope", lambda *_a: [])
        monkeypatch.setattr(cli_mod, "_restore_mcp_after_workspace_switch", lambda *a: None)
        monkeypatch.setattr(cli_mod, "_sync_claude_cowork_plugin", lambda *a, **k: None)
        monkeypatch.setattr(cli_mod, "install_tool_binary", MagicMock(return_value=True))
        monkeypatch.setattr(
            cli_mod,
            "_expand_managed_model_sources",
            MagicMock(side_effect=lambda m, _s, _t: (m, {})),
        )
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            MagicMock(
                side_effect=lambda s, tools, **_k: {**s, "last_configured_tools": list(tools)}
            ),
        )
        monkeypatch.setattr(cli_mod, "reconcile_managed_mcp_servers", MagicMock(return_value=[]))
        monkeypatch.setattr(cli_mod, "reconcile_managed_skills", MagicMock(return_value=([], [])))

        result = runner.invoke(app, ["configure", "--workspace", "https://example.databricks.com"])

        assert result.exit_code == 0, result.output
        withdraw_opencode.assert_called_once()

    @pytest.mark.parametrize(
        "source_args",
        [["--model-location", "main.models"], ["--provider", "main.default.anthropic"]],
        ids=["model-location", "provider"],
    )
    def test_managed_selection_still_rejects_model_source_on_no_overlap(
        self, monkeypatch, source_args
    ):
        self._assert_managed_config_selection(
            monkeypatch,
            ["--agents", "codex", *source_args],
            [],
            None,
            enabled_agents=("claude",),
            refused="the managed config controls the model source",
        )

    def _assert_managed_config_selection(
        self,
        monkeypatch,
        agent_args,
        expected,
        unavailable,
        *,
        failing_tool=None,
        enabled_agents=("claude", "codex", "copilot"),
        refused=None,
    ):
        state = {**MINIMAL_STATE, "available_tools": []}
        enabled = {name: {} for name in enabled_agents}
        managed = {
            "enabled_agents": enabled,
            "mcp_servers": {"names": ["main.default.server"]},
            "skills": {"names": ["main.default.skill"]},
        }
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(cli_mod, "load_state", lambda: state)
        monkeypatch.setattr(cli_mod, "available_mcp_clients", lambda: [])
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda *a, **k: (managed, False))
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda *a: True)
        monkeypatch.setattr(cli_mod, "resolve_state", lambda _m, s, _t: dict(s))
        monkeypatch.setattr(cli_mod, "records_for_scope", lambda *_a: [])
        monkeypatch.setattr(cli_mod, "_restore_mcp_after_workspace_switch", lambda *a: None)
        monkeypatch.setattr(cli_mod, "_sync_claude_cowork_plugin", lambda *a, **k: None)
        monkeypatch.setattr(
            "ucode.agents.desktop.setup.configure_claude_desktop", lambda *a, **k: None
        )
        install = MagicMock(return_value=True)
        monkeypatch.setattr(cli_mod, "install_tool_binary", install)
        expand = MagicMock(side_effect=lambda m, _s, _t: (m, {}))
        monkeypatch.setattr(cli_mod, "_expand_managed_model_sources", expand)
        configure = MagicMock(
            side_effect=lambda s, tools, **_k: {
                **s,
                "available_tools": [*(s.get("available_tools") or []), *tools],
                "last_configured_tools": [tool for tool in tools if tool != failing_tool],
            }
        )
        monkeypatch.setattr(cli_mod, "configure_selected_tools", configure)
        reconcile_mcp = MagicMock(return_value=[])
        monkeypatch.setattr(cli_mod, "reconcile_managed_mcp_servers", reconcile_mcp)
        reconcile_skills = MagicMock(return_value=([], []))
        monkeypatch.setattr(cli_mod, "reconcile_managed_skills", reconcile_skills)
        monkeypatch.setattr(
            cli_mod, "prompt_for_tools", lambda *_a: pytest.fail("managed config must not prompt")
        )

        result = runner.invoke(
            app, ["configure", "--workspace", "https://example.databricks.com", *agent_args]
        )

        output = " ".join(_strip_ansi(result.output).split())
        if refused:
            assert result.exit_code == 1, output
            assert refused in output
            reconcile_mcp.assert_not_called()
            reconcile_skills.assert_not_called()
            install.assert_not_called()
            return
        assert result.exit_code == 0, output
        assert [call.args[0] for call in install.call_args_list] == list(expected)
        assert [call.args[2] for call in expand.call_args_list] == list(expected)
        assert [tool for call in configure.call_args_list for tool in call.args[1]] == list(
            expected
        )
        assert set(managed["enabled_agents"]) == set(enabled_agents)
        if unavailable:
            assert (
                "Skipping agent(s) not enabled by the workspace's published "
                f"configuration: {unavailable}." in output
            )
        else:
            assert "Skipping agent(s)" not in output
        mcp_agents = set(enabled) & set(cli_mod.MCP_CLIENTS)
        reconcile_mcp.assert_called_once_with(managed, mcp_agents)
        if "--global" in agent_args:
            reconcile_skills.assert_not_called()
            assert "Skipped your workspace's skills" in output
        else:
            reconcile_skills.assert_called_once_with(managed)
        if not expected:
            assert "No coding agents selected — nothing to configure." in output
            assert "Coding Agents:" not in output
            return
        assert "Coding Agents:" in output
        for name in expected:
            assert cli_mod._agent_label(name) in output
        for name in set(enabled) - set(expected):
            assert cli_mod._agent_label(name) not in output
        if failing_tool:
            configured_labels = ", ".join(
                cli_mod._agent_label(name) for name in expected if name != failing_tool
            )
            assert f"Coding Agents: {configured_labels}" in output
            assert f"Failed to configure: {cli_mod._agent_label(failing_tool)}" in output
        else:
            assert "Failed to configure:" not in output

    def test_managed_summary_separates_configured_and_failed_agents(self, capsys, monkeypatch):
        # An enabled agent that failed to configure is listed under "Failed to configure",
        # not as a configured coding agent.
        import ucode.cli as cli_mod

        managed = {"enabled_agents": {"claude": {}, "codex": {}}}
        monkeypatch.setattr(cli_mod, "load_state", lambda: {"workspace": "https://w.com"})
        monkeypatch.setattr(cli_mod, "records_for_scope", lambda scope: [])
        cli_mod._summarize_managed_config(managed, ["claude"], [])

        out = capsys.readouterr().out
        # The rich panel wraps lines, so match on the labels and names rather than exact spacing.
        assert "Coding Agents:" in out and "Claude Code" in out
        assert "Failed to configure:" in out and "Codex" in out

    def test_managed_summary_names_everything_copilot_sets_up(self, capsys, monkeypatch):
        import ucode.cli as cli_mod

        managed = {"enabled_agents": {"copilot": {}}}
        monkeypatch.setattr(cli_mod, "load_state", lambda: {"workspace": "https://w.com"})
        monkeypatch.setattr(cli_mod, "records_for_scope", lambda scope: [])
        cli_mod._summarize_managed_config(managed, ["copilot"], [])

        out = " ".join(capsys.readouterr().out.split())
        assert "GitHub Copilot (CLI, VS Code and app)" in out
        assert "GitHub Copilot CLI" not in out

    @pytest.mark.parametrize(
        ("model_config", "expected_provider", "expected_parent"),
        [
            (
                {"model_provider_service": "main.default.anthropic-mps"},
                "main.default.anthropic-mps",
                None,
            ),
            ({"unity_catalog_location": "main.models"}, None, "main.models"),
        ],
        ids=["mps", "uc-parent"],
    )
    def test_managed_claude_source_configures_without_global_models(
        self, monkeypatch, model_config, expected_provider, expected_parent
    ):
        state = {
            **MINIMAL_STATE,
            "available_tools": [],
            "claude_models": {},
            "provider_services": {"claude": "main.default.developer"},
        }
        managed = {"enabled_agents": {"claude": {"model_config": model_config}}}
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda s, **_k: (managed, False))
        monkeypatch.setattr(
            cli_mod,
            "check_gateway_endpoint",
            lambda *_a: pytest.fail("managed model sources do not require global models"),
        )
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        monkeypatch.setattr(cli_mod, "_print_managed_summary", lambda *a, **k: None)
        monkeypatch.setattr(cli_mod, "_configure_managed_mcp_servers", lambda *_a: None)
        configured: list[tuple[dict, dict]] = []
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda resolved, tools, **kwargs: configured.append((resolved, kwargs)) or resolved,
        )

        assert cli_mod.configure_workspace_command(workspaces=[("https://w.com", None)]) == 0

        assert len(configured) == 1
        resolved, kwargs = configured[0]
        expected_saved_provider = expected_provider or "main.default.developer"
        assert cli_mod.get_provider_service(resolved, "claude") == expected_saved_provider
        assert kwargs["parent_schemas"] == (
            {"claude": expected_parent} if expected_parent else None
        )

    def test_single_claude_agent_passes_managed_uc_parent_directly(self, monkeypatch):
        state = {**MINIMAL_STATE, "provider_services": {"claude": "main.default.developer"}}
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"unity_catalog_location": "main.models"}}
            }
        }
        monkeypatch.setattr(cli_mod, "_configure_shared_workspace_states", lambda *a, **k: [state])
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda *a, **k: (managed, False))
        configure = MagicMock(return_value=state)
        monkeypatch.setattr(cli_mod, "configure_single_tool", configure)
        monkeypatch.setattr(cli_mod, "install_databricks_ai_tools_for_agents", lambda *a, **k: None)

        assert (
            cli_mod.configure_workspace_command(tool="claude", workspaces=[("https://w.com", None)])
            == 0
        )
        configure.assert_called_once_with(
            "claude", state, parent_schema="main.models", provider=None, with_vscode=True
        )

    def test_managed_codex_parent_is_passed_to_generic_configure(self, monkeypatch):
        state = {
            **MINIMAL_STATE,
            "available_tools": [],
            "codex_models": [],
            "provider_services": {"codex": "main.default.developer"},
        }
        managed = {
            "enabled_agents": {"codex": {"model_config": {"unity_catalog_location": "main.models"}}}
        }
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda s, **_k: (managed, False))
        monkeypatch.setattr(
            cli_mod,
            "check_gateway_endpoint",
            lambda *_a: pytest.fail("managed model sources do not require global models"),
        )
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        monkeypatch.setattr(cli_mod, "_print_managed_summary", lambda *a, **k: None)
        monkeypatch.setattr(cli_mod, "_configure_managed_mcp_servers", lambda *_a: None)
        configured: list[dict] = []
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda resolved, tools, **kwargs: configured.append(kwargs) or resolved,
        )

        assert cli_mod.configure_workspace_command(workspaces=[("https://w.com", None)]) == 0

        assert configured[0]["parent_schemas"] == {"codex": "main.models"}

    def test_single_codex_agent_passes_managed_parent_directly(self, monkeypatch):
        state = {
            **MINIMAL_STATE,
            "provider_services": {"codex": "main.default.developer"},
        }
        managed = {
            "enabled_agents": {"codex": {"model_config": {"unity_catalog_location": "main.models"}}}
        }
        monkeypatch.setattr(cli_mod, "install_databricks_cli", MagicMock())
        monkeypatch.setattr(cli_mod, "install_tool_binary", MagicMock())
        monkeypatch.setattr(cli_mod, "_configure_shared_workspace_states", lambda *a, **k: [state])
        refresh = MagicMock(return_value=(managed, False))
        monkeypatch.setattr(cli_mod, "refresh_managed_config", refresh)
        configure = MagicMock(return_value=state)
        monkeypatch.setattr(cli_mod, "configure_single_tool", configure)
        install_ai_tools = MagicMock()
        monkeypatch.setattr(cli_mod, "install_databricks_ai_tools_for_agents", install_ai_tools)

        result = runner.invoke(
            app, ["configure", "--agent", "codex", "--workspace", "https://w.com"]
        )

        assert result.exit_code == 0, result.output
        assert "(Provider: Databricks)" in _strip_ansi(result.output)
        refresh.assert_called_once_with(state, force_refresh=True, fail_on_incompatible_spec=True)
        configure.assert_called_once_with(
            "codex", state, parent_schema="main.models", provider=None, with_vscode=True
        )
        install_ai_tools.assert_called_once_with(["codex"], state, force_refresh=False)

    def test_managed_copilot_parent_is_passed_to_generic_configure(self, monkeypatch):
        state = {
            **MINIMAL_STATE,
            "available_tools": [],
            "copilot_models": [],
            "provider_services": {"copilot": "main.default.developer"},
        }
        managed = {
            "enabled_agents": {
                "copilot": {"model_config": {"unity_catalog_location": "main.models"}}
            }
        }
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda s, **_k: (managed, False))
        monkeypatch.setattr(
            cli_mod,
            "check_gateway_endpoint",
            lambda *_a: pytest.fail("managed model sources do not require global models"),
        )
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        monkeypatch.setattr(cli_mod, "_print_managed_summary", lambda *a, **k: None)
        monkeypatch.setattr(cli_mod, "_configure_managed_mcp_servers", lambda *_a: None)
        configured: list[dict] = []
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda resolved, tools, **kwargs: configured.append(kwargs) or resolved,
        )

        assert cli_mod.configure_workspace_command(workspaces=[("https://w.com", None)]) == 0

        assert configured[0]["parent_schemas"] == {"copilot": "main.models"}

    def test_single_copilot_agent_passes_managed_parent_directly(self, monkeypatch):
        state = {
            **MINIMAL_STATE,
            "provider_services": {"copilot": "main.default.developer"},
        }
        managed = {
            "enabled_agents": {
                "copilot": {"model_config": {"unity_catalog_location": "main.models"}}
            }
        }
        monkeypatch.setattr(cli_mod, "install_databricks_cli", MagicMock())
        monkeypatch.setattr(cli_mod, "install_tool_binary", MagicMock())
        monkeypatch.setattr(cli_mod, "_configure_shared_workspace_states", lambda *a, **k: [state])
        refresh = MagicMock(return_value=(managed, False))
        monkeypatch.setattr(cli_mod, "refresh_managed_config", refresh)
        configure = MagicMock(return_value=state)
        monkeypatch.setattr(cli_mod, "configure_single_tool", configure)
        install_ai_tools = MagicMock()
        monkeypatch.setattr(cli_mod, "install_databricks_ai_tools_for_agents", install_ai_tools)
        managed_mcps = MagicMock(return_value=[])
        monkeypatch.setattr(cli_mod, "_configure_managed_mcp_servers", managed_mcps)
        managed_skills = MagicMock(return_value=True)
        monkeypatch.setattr(cli_mod, "_configure_managed_skills", managed_skills)

        result = runner.invoke(
            app, ["configure", "--agent", "copilot", "--workspace", "https://w.com"]
        )

        assert result.exit_code == 0, result.output
        assert "(Provider: Databricks)" in _strip_ansi(result.output)
        refresh.assert_called_once_with(state, force_refresh=True, fail_on_incompatible_spec=True)
        configure.assert_called_once_with(
            "copilot", state, parent_schema="main.models", provider=None, with_vscode=True
        )
        managed_mcps.assert_called_once_with(managed)
        managed_skills.assert_called_once_with(managed)
        install_ai_tools.assert_called_once_with(["copilot"], state, force_refresh=False)

    @pytest.mark.parametrize("apply_managed", [True, False])
    def test_single_copilot_agent_refreshes_ai_tools_only_without_its_fresh_policy_read(
        self, monkeypatch, apply_managed
    ):
        state = dict(MINIMAL_STATE)
        monkeypatch.setattr(cli_mod, "_configure_shared_workspace_states", lambda *a, **k: [state])
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda *a, **k: (None, False))
        monkeypatch.setattr(cli_mod, "configure_single_tool", lambda *a, **k: state)
        monkeypatch.setattr(cli_mod, "_configure_managed_mcp_servers", lambda *_a: None)
        monkeypatch.setattr(cli_mod, "_configure_managed_skills", lambda *_a: False)
        install_ai_tools = MagicMock()
        monkeypatch.setattr(cli_mod, "install_databricks_ai_tools_for_agents", install_ai_tools)

        cli_mod._setup_single_agent(
            [("https://w.com", None)], "copilot", apply_managed=apply_managed
        )

        install_ai_tools.assert_called_once_with(
            ["copilot"], state, force_refresh=not apply_managed
        )

    @pytest.mark.parametrize("tool", ["opencode", "kilo", "pi"])
    def test_single_agent_configure_takes_the_managed_provider_service(self, monkeypatch, tool):
        state = dict(MINIMAL_STATE)
        managed = {
            "enabled_agents": {
                tool: {"model_config": {"model_provider_service": "main.default.mps"}}
            }
        }
        monkeypatch.setattr(cli_mod, "_configure_shared_workspace_states", lambda *a, **k: [state])
        monkeypatch.setattr(cli_mod, "_read_policy_for_other_agent", lambda *a: (managed, False))
        providers = []

        def configure(tool_, configured, **kwargs):
            providers.append(cli_mod.get_provider_service(configured, tool_))
            return configured

        monkeypatch.setattr(cli_mod, "configure_single_tool", configure)
        monkeypatch.setattr(cli_mod, "_configure_managed_mcp_servers", lambda *_a: None)
        monkeypatch.setattr(cli_mod, "_configure_managed_skills", lambda *_a: False)
        monkeypatch.setattr(cli_mod, "install_databricks_ai_tools_for_agents", lambda *a, **k: None)

        cli_mod._setup_single_agent([("https://w.com", None)], tool, apply_managed=True)

        assert providers == ["main.default.mps"]

    def test_single_codex_switch_reconciles_managed_mcps_before_restoring_saved_entries(
        self, monkeypatch
    ):
        state = {**MINIMAL_STATE, "workspace": "https://b.com"}
        calls = []
        monkeypatch.setattr(cli_mod, "load_state", lambda: {"workspace": "https://a.com"})
        monkeypatch.setattr(cli_mod, "_configure_shared_workspace_states", lambda *a, **k: [state])
        monkeypatch.setattr(
            cli_mod, "_refresh_configured_policy", lambda state, *args: (None, None)
        )
        monkeypatch.setattr(cli_mod, "note_user_scope_over_managed_config", lambda *a, **k: None)
        monkeypatch.setattr(cli_mod, "configure_single_tool", lambda *a, **k: state)
        monkeypatch.setattr(cli_mod, "_record_unmanaged_configured_agents", lambda s, t: s)
        monkeypatch.setattr(
            cli_mod, "_configure_managed_mcp_servers", lambda managed: calls.append("managed") or []
        )
        monkeypatch.setattr(
            cli_mod, "_configure_managed_skills", lambda managed: calls.append("skills") or True
        )
        monkeypatch.setattr(
            cli_mod,
            "_restore_mcp_after_workspace_switch",
            lambda previous, current: calls.append((previous, current["workspace"])),
        )
        monkeypatch.setattr(cli_mod, "install_databricks_ai_tools_for_agents", lambda *a, **k: None)

        cli_mod._setup_single_agent([("https://b.com", None)], "codex", apply_managed=True)

        assert calls == ["managed", "skills", ("https://a.com", "https://b.com")]

    def test_managed_config_fails_when_no_enabled_agent_is_available(self, monkeypatch):
        import ucode.cli as cli_mod

        state = {**MINIMAL_STATE, "available_tools": []}
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(
            cli_mod,
            "refresh_managed_config",
            lambda s, **_k: ({"enabled_agents": {"claude": {}, "codex": {}}}, False),
        )
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda s, t: False)
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda *args, **kwargs: pytest.fail("must not configure unavailable agents"),
        )

        with pytest.raises(RuntimeError, match="None of the coding agents enabled"):
            cli_mod.configure_workspace_command(workspaces=[("https://w.com", None)])

    def test_budget_only_managed_config_uses_requested_agents(self, monkeypatch):
        import ucode.cli as cli_mod

        state = {**MINIMAL_STATE, "available_tools": []}
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(
            cli_mod,
            "refresh_managed_config",
            lambda s, **_k: ({"budget_policy": {"policy_id": "budget"}}, False),
        )
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda s, t: t == "claude")
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        monkeypatch.setattr(cli_mod, "_configure_managed_mcp_servers", lambda managed: None)
        configured: list[str] = []
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda s, tools, **kwargs: configured.extend(tools) or s,
        )

        assert (
            cli_mod.configure_workspace_command(
                selected_tools=["claude"], workspaces=[("https://w.com", None)]
            )
            == 0
        )
        assert configured == ["claude"]

    def test_managed_config_registers_mcp_servers_after_configuring_agents(self, monkeypatch):
        # The managed branch registers the config's MCP servers for the enabled agents once they are
        # configured — after the per-agent configure loop, so the agents' MCP configs already exist.
        import ucode.cli as cli_mod

        state = {**MINIMAL_STATE, "available_tools": []}
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        managed = {
            "enabled_agents": {"claude": {}, "codex": {}},
            "mcp_servers": {"names": ["x.y.z"]},
        }
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda s, **_k: (managed, False))
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda s, t: True)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        monkeypatch.setattr(cli_mod, "resolve_state", lambda m, s, tool: s)
        monkeypatch.setattr(cli_mod, "_print_managed_summary", lambda *a, **k: None)
        order: list[str] = []
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda s, tools, **kwargs: order.append(f"configure:{tools[0]}") or s,
        )
        monkeypatch.setattr(
            cli_mod,
            "_configure_managed_mcp_servers",
            lambda m: order.append("mcp") or None,
        )
        monkeypatch.setattr(
            cli_mod,
            "_configure_managed_skills",
            lambda m: order.append("skills") or None,
        )

        assert cli_mod.configure_workspace_command(workspaces=[("https://w.com", None)]) == 0
        # Skills reconcile runs at configure too, after the MCP registration.
        assert order == ["configure:claude", "configure:codex", "mcp", "skills"]

    def test_managed_configure_accumulates_available_tools_for_all_agents(self, monkeypatch):
        # Regression: each agent is configured from a fresh copy of `state`, and
        # configure_selected_tools persists available_tools from that copy. Without carrying the
        # accumulated set forward, the last agent's save drops the earlier agents, so the MCP
        # reconcile would only see the final agent. Every enabled agent must survive in
        # available_tools by the time MCP registration runs.
        import ucode.cli as cli_mod

        state = {**MINIMAL_STATE, "available_tools": []}
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(
            cli_mod,
            "refresh_managed_config",
            lambda s, **_k: ({"enabled_agents": {"claude": {}, "codex": {}}}, False),
        )
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda s, t: True)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        # Mirror production: resolve_state hands each iteration a fresh copy of `state`.
        monkeypatch.setattr(cli_mod, "resolve_state", lambda m, s, tool: dict(s))
        monkeypatch.setattr(cli_mod, "_print_managed_summary", lambda *a, **k: None)

        def fake_configure(s, tools, **kwargs):
            # Mirror configure_selected_tools: merge onto a copy, never the caller's dict.
            merged = dict(s)
            merged["available_tools"] = sorted(set(s.get("available_tools") or []) | set(tools))
            return merged

        monkeypatch.setattr(cli_mod, "configure_selected_tools", fake_configure)
        seen: dict = {}
        monkeypatch.setattr(
            cli_mod,
            "_configure_managed_mcp_servers",
            lambda m: seen.update(available=list(state.get("available_tools") or [])),
        )

        assert cli_mod.configure_workspace_command(workspaces=[("https://w.com", None)]) == 0
        assert seen["available"] == ["claude", "codex"]

    def test_configure_managed_mcp_servers_scopes_to_enabled_mcp_clients(self, monkeypatch):
        import ucode.cli as cli_mod

        seen: dict = {}
        monkeypatch.setattr(cli_mod, "available_mcp_clients", lambda: ["claude", "codex"])
        monkeypatch.setattr(
            cli_mod,
            "reconcile_managed_mcp_servers",
            lambda managed, agents: seen.update(agents=agents) or [{"name": "x-y-z", "url": "u"}],
        )
        notes: list[str] = []
        monkeypatch.setattr(cli_mod, "print_note", lambda msg: notes.append(msg))
        # `pi` is enabled but not an MCP client, so it is excluded from the registration scope.
        cli_mod._configure_managed_mcp_servers(
            {"enabled_agents": {"claude": {}, "codex": {}, "pi": {}}}
        )
        assert seen["agents"] == {"claude", "codex"}
        assert notes and "x-y-z" in notes[0]

    def test_configure_managed_mcp_servers_warns_and_continues_on_failure(self, monkeypatch):
        import ucode.cli as cli_mod

        monkeypatch.setattr(
            cli_mod,
            "reconcile_managed_mcp_servers",
            lambda managed, agents: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        warned: list[str] = []
        monkeypatch.setattr(cli_mod, "print_warning", lambda msg: warned.append(msg))
        # Must not raise: a failed MCP registration warns but never aborts configure.
        cli_mod._configure_managed_mcp_servers({"enabled_agents": {"claude": {}}})
        assert warned and "boom" in warned[0]

    def test_configure_managed_mcp_servers_skips_gracefully_on_rate_limit(self, monkeypatch):
        # A 429 during MCP discovery is an info note (bypass), not a scary warning, and never aborts
        # configure. Existing servers are left untouched (reconcile raised before touching them).
        import ucode.cli as cli_mod
        from ucode.mcp import McpServiceListingRateLimited

        monkeypatch.setattr(
            cli_mod,
            "reconcile_managed_mcp_servers",
            lambda managed, agents: (_ for _ in ()).throw(
                McpServiceListingRateLimited("system.ai")
            ),
        )
        notes: list[str] = []
        warned: list[str] = []
        monkeypatch.setattr(cli_mod, "print_note", lambda msg: notes.append(msg))
        monkeypatch.setattr(cli_mod, "print_warning", lambda msg: warned.append(msg))

        result = cli_mod._configure_managed_mcp_servers({"enabled_agents": {"claude": {}}})

        assert result is None
        assert warned == []  # not surfaced as a failure
        assert notes and "rate-limited" in notes[0].lower() and "429" in notes[0]

    def test_unmanaged_workspace_reconciles_managed_mcp_servers(self, monkeypatch):
        # Switching to a workspace with no managed config must still run the MCP reconcile (with a
        # None managed config) so servers a prior managed workspace registered are unregistered,
        # rather than left behind — otherwise the MCP registry never resets across workspaces.
        import ucode.cli as cli_mod

        state = {**MINIMAL_STATE, "available_tools": []}
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda s, **_k: (None, False))
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda s, t: t == "claude")
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda s, tools, **k: {**s, "available_tools": tools},
        )
        calls: list = []
        monkeypatch.setattr(cli_mod, "_configure_managed_mcp_servers", lambda m: calls.append(m))
        cowork_sync = MagicMock()
        monkeypatch.setattr(cli_mod, "_sync_claude_cowork_plugin", cowork_sync)

        assert (
            cli_mod.configure_workspace_command(
                selected_tools=["claude"], workspaces=[("https://unmanaged.com", None)]
            )
            == 0
        )
        assert calls == [None]
        cowork_sync.assert_called_once()

    def test_configures_available_subset_by_default(self, monkeypatch):
        """A workspace with no OpenAI models still configures claude and pi."""
        import ucode.cli as cli_mod

        state = {**MINIMAL_STATE, "available_tools": []}
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(
            cli_mod, "check_gateway_endpoint", lambda state, tool: tool in {"claude", "pi"}
        )
        installed: list[str] = []
        monkeypatch.setattr(
            cli_mod,
            "install_tool_binary",
            lambda tool, **kwargs: installed.append(tool) or True,
        )
        configured: list[list[str]] = []
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda state, tools: configured.append(tools) or {**state, "available_tools": tools},
        )
        warnings: list[str] = []
        monkeypatch.setattr(cli_mod, "print_warning", lambda msg: warnings.append(msg))

        assert (
            cli_mod.configure_workspace_command(
                selected_tools=["claude", "codex", "pi"],
                workspaces=[("https://example.com", None)],
            )
            == 0
        )
        # Order of the original --agents list is preserved, minus codex.
        assert configured == [["claude", "pi"]]
        assert installed == ["claude", "pi"]
        assert any("Codex" in msg for msg in warnings)

    @pytest.mark.parametrize("flags", [[], ["--skip-unavailable"]])
    def test_configure_fails_when_none_available(self, monkeypatch, flags):
        import ucode.cli as cli_mod

        state = {**MINIMAL_STATE, "available_tools": []}
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda state, tool: False)
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda state, tools: pytest.fail("must not configure unavailable agents"),
        )

        result = runner.invoke(
            app,
            ["configure", "--agents", "codex", "--workspaces", "https://example.com", *flags],
        )
        assert result.exit_code == 1
        assert "No coding agents are available" in _strip_ansi(result.output)

    def test_picker_selected_profile_flows_to_configure_shared_state(self, monkeypatch):
        """Picker's (host, profile) tuple must reach configure_shared_state's
        `profile` kwarg, otherwise downstream --profile calls fall back to
        host-based resolution and silently pick the wrong profile."""
        import ucode.cli as cli_mod

        monkeypatch.setattr(
            cli_mod,
            "_prompt_for_configuration",
            lambda tool=None: ("https://shared.cloud.databricks.com", "picked-profile"),
        )
        captured: dict = {}

        def fake_configure_shared_state(
            workspace,
            profile=None,
            tools=None,
            force_login=False,
            use_pat=False,
            databricks_ai_tools_enabled=None,
            clear_custom_oauth=False,
        ):
            captured["workspace"] = workspace
            captured["profile"] = profile
            return {**MINIMAL_STATE, "workspace": workspace, "profile": profile}

        monkeypatch.setattr(cli_mod, "configure_shared_state", fake_configure_shared_state)
        monkeypatch.setattr(cli_mod, "save_state", lambda state: (None, False))
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda state, tool: True)
        monkeypatch.setattr(cli_mod, "prompt_for_tools", lambda available: ["claude"])
        monkeypatch.setattr(cli_mod, "_maybe_select_provider_service", lambda tool, state: state)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *args, **kwargs: True)
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda state, tools: {**state, "available_tools": tools},
        )

        assert cli_mod.configure_workspace_command() == 0
        assert captured["profile"] == "picked-profile"

    def test_multiple_workspaces_rejected(self):
        import ucode.cli as cli_mod

        # A configure run targets exactly one workspace; more than one is a
        # programming error, not a supported mode.
        with pytest.raises(RuntimeError, match="exactly one workspace"):
            cli_mod.configure_workspace_command(
                workspaces=[("https://first.com", None), ("https://second.com", None)]
            )


class TestParseProfileOption:
    @staticmethod
    def _patch_profiles(monkeypatch, entries):
        import ucode.cli as cli_mod

        monkeypatch.setattr(cli_mod, "list_profile_entries", lambda **kw: entries)
        return cli_mod

    def test_resolves_profile_to_workspace_entry(self, monkeypatch):
        cli_mod = self._patch_profiles(
            monkeypatch,
            [
                {"name": "DEFAULT", "host": "https://first.databricks.com/", "auth_type": "pat"},
            ],
        )
        # A single profile resolves to a one-element list; the trailing slash on
        # the host is normalized away.
        assert cli_mod._parse_profile_option("DEFAULT") == [
            ("https://first.databricks.com", "DEFAULT"),
        ]

    @pytest.mark.parametrize("workspace", [None, "https://first.databricks.com"])
    def test_comma_separated_list_raises(self, monkeypatch, workspace):
        cli_mod = self._patch_profiles(
            monkeypatch,
            [{"name": "DEFAULT", "host": "https://first.databricks.com", "auth_type": "pat"}],
        )
        with pytest.raises(RuntimeError, match="single Databricks CLI profile"):
            cli_mod._parse_profile_option("DEFAULT,second", workspace=workspace)

    def test_unknown_profile_raises_with_available_names(self, monkeypatch):
        cli_mod = self._patch_profiles(
            monkeypatch,
            [{"name": "DEFAULT", "host": "https://first.databricks.com", "auth_type": "pat"}],
        )
        with pytest.raises(RuntimeError, match=r"'missing' was not found.*DEFAULT"):
            cli_mod._parse_profile_option("missing")

    @pytest.mark.parametrize("workspace", [None, "https://target.databricks.com"])
    def test_profile_without_host_raises(self, monkeypatch, workspace):
        cli_mod = self._patch_profiles(monkeypatch, [{"name": "DEFAULT", "auth_type": "pat"}])
        with pytest.raises(RuntimeError, match="no host configured"):
            cli_mod._parse_profile_option("DEFAULT", workspace=workspace)

    def test_profile_workspace_id_selects_the_workspace_on_a_shared_host(self, monkeypatch):
        import ucode.workspace as workspace_mod

        cli_mod = self._patch_profiles(
            monkeypatch,
            [
                {
                    "name": "acme",
                    "host": "https://acme.cloud.databricks.com",
                    "account_id": "acct",
                    "workspace_id": "111",
                }
            ],
        )
        monkeypatch.setattr(workspace_mod, "host_type", lambda host: "unified")
        assert cli_mod._parse_profile_option("acme") == [
            ("https://acme.cloud.databricks.com?w=111", "acme"),
        ]

    def test_profile_workspace_id_on_a_single_workspace_host_is_ignored(self, monkeypatch):
        import ucode.workspace as workspace_mod

        cli_mod = self._patch_profiles(
            monkeypatch,
            [{"name": "ws", "host": "https://dbc-1.cloud.databricks.com", "workspace_id": "111"}],
        )
        monkeypatch.setattr(workspace_mod, "host_type", lambda host: "workspace")
        assert cli_mod._parse_profile_option("ws") == [("https://dbc-1.cloud.databricks.com", "ws")]

    def test_explicit_workspace_preserves_selector_and_selects_auth_profile(self, monkeypatch):
        import ucode.workspace as workspace_mod

        cli_mod = self._patch_profiles(
            monkeypatch,
            [{"name": "acme", "host": "https://acme.cloud.databricks.com", "workspace_id": "111"}],
        )
        monkeypatch.setattr(workspace_mod, "host_type", lambda host: "unified")
        assert cli_mod._parse_profile_option(
            " acme ", workspace="https://acme.cloud.databricks.com/?o=222"
        ) == [("https://acme.cloud.databricks.com?w=222", "acme")]

    def test_explicit_workspace_can_name_a_new_login_profile(self, monkeypatch):
        cli_mod = self._patch_profiles(monkeypatch, [])
        assert cli_mod._parse_profile_option(
            "new-profile", workspace="https://target.databricks.com/"
        ) == [("https://target.databricks.com", "new-profile")]

    @pytest.mark.parametrize("use_pat,target_id", [(False, "111"), (True, "111"), (False, "222")])
    def test_pat_profile_allows_its_workspace_or_oauth(self, monkeypatch, use_pat, target_id):
        import ucode.workspace as workspace_mod

        shared = "https://acme.cloud.databricks.com"
        cli_mod = self._patch_profiles(
            monkeypatch,
            [{"name": "ci", "host": shared, "workspace_id": "111", "auth_type": "pat"}],
        )
        monkeypatch.setattr(workspace_mod, "host_type", lambda host: "unified")
        assert cli_mod._parse_profile_option(
            "ci", workspace=f"{shared}?o={target_id}", use_pat=use_pat
        ) == [(f"{shared}?w={target_id}", "ci")]

    @pytest.mark.parametrize(
        ("profile", "workspace", "reason"),
        [
            (" ", "https://target.databricks.com", "single Databricks CLI profile"),
            ("ci", "https://first.com,https://second.com", "single workspace URL"),
        ],
    )
    def test_combined_options_still_require_one_workspace_and_profile(
        self, monkeypatch, profile, workspace, reason
    ):
        cli_mod = self._patch_profiles(
            monkeypatch, [{"name": "ci", "host": "https://target.databricks.com"}]
        )
        with pytest.raises(RuntimeError, match=reason):
            cli_mod._parse_profile_option(profile, workspace=workspace)


class TestParseWorkspaceOptionSelectors:
    def test_bare_url_is_unchanged(self, monkeypatch):
        import ucode.cli as cli_mod
        import ucode.workspace as workspace_mod

        monkeypatch.setattr(workspace_mod, "host_type", lambda host: pytest.fail("probed"))
        assert cli_mod._parse_workspace_option("https://first.databricks.com/") == [
            ("https://first.databricks.com", None)
        ]

    def test_selector_on_a_shared_host(self, monkeypatch):
        import ucode.cli as cli_mod
        import ucode.workspace as workspace_mod

        monkeypatch.setattr(workspace_mod, "host_type", lambda host: "unified")
        assert cli_mod._parse_workspace_option("https://acme.cloud.databricks.com/?o=111") == [
            ("https://acme.cloud.databricks.com?w=111", None)
        ]


class TestConfigureProfilesFlag:
    PROFILE_ENTRIES = [
        {"name": "DEFAULT", "host": "https://first.databricks.com", "auth_type": "pat"}
    ]

    def test_profiles_flag_resolves_workspaces(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.list_profile_entries", return_value=self.PROFILE_ENTRIES),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure", "--profile", "DEFAULT"])
        assert result.exit_code == 0, result.output
        # Auth behaves like --workspace: no skip flags are forwarded, so the
        # default forced OAuth login applies.
        mock_cfg.assert_called_once_with(
            workspaces=[("https://first.databricks.com", "DEFAULT")],
        )

    def test_ug_workspace_env_skips_workspace_prompt(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(
                app,
                ["configure"],
                env={"UG_WORKSPACE": "https://env.databricks.com"},
            )
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(
            workspaces=[("https://env.databricks.com", None)],
        )

    def test_explicit_profile_overrides_ug_workspace_env(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.list_profile_entries", return_value=self.PROFILE_ENTRIES),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(
                app,
                ["configure", "--profile", "DEFAULT"],
                env={"UG_WORKSPACE": "https://env.databricks.com"},
            )
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(
            workspaces=[("https://first.databricks.com", "DEFAULT")],
        )

    def test_explicit_workspace_overrides_ug_workspace_env(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(
                app,
                ["configure", "--workspace", "https://explicit.databricks.com"],
                env={"UG_WORKSPACE": "https://env.databricks.com"},
            )
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(
            workspaces=[("https://explicit.databricks.com", None)],
        )

    def test_deprecated_profiles_alias_resolves_single_profile(self):
        # `--profiles` is a hidden alias of `--profile` and takes one profile.
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.list_profile_entries", return_value=self.PROFILE_ENTRIES),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure", "--profiles", "DEFAULT"])
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(
            workspaces=[("https://first.databricks.com", "DEFAULT")],
        )

    def test_profile_and_profiles_are_mutually_exclusive(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(
                app, ["configure", "--profile", "DEFAULT", "--profiles", "second"]
            )
        assert result.exit_code == 1
        assert "not both" in _strip_ansi(result.output)
        mock_cfg.assert_not_called()

    def test_profiles_flag_with_agents(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.list_profile_entries", return_value=self.PROFILE_ENTRIES),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(
                app, ["configure", "--agents", "claude,codex", "--profile", "DEFAULT"]
            )
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(
            selected_tools=["claude", "codex"],
            workspaces=[("https://first.databricks.com", "DEFAULT")],
        )

    def test_profiles_flag_with_agent(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.list_profile_entries", return_value=self.PROFILE_ENTRIES),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure", "--agent", "claude", "--profile", "DEFAULT"])
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(
            "claude",
            workspaces=[("https://first.databricks.com", "DEFAULT")],
        )

    def test_use_pat_forwarded_and_skip_validate_ignored(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.list_profile_entries", return_value=self.PROFILE_ENTRIES),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(
                app,
                [
                    "configure",
                    "--agents",
                    "claude,codex",
                    "--profile",
                    "DEFAULT",
                    "--use-pat",
                    "--skip-validate",
                ],
            )
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(
            selected_tools=["claude", "codex"],
            workspaces=[("https://first.databricks.com", "DEFAULT")],
            use_pat=True,
        )

    def test_use_pat_requires_profiles(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(
                app,
                ["configure", "--workspace", "https://first.databricks.com", "--use-pat"],
            )
        assert result.exit_code == 1
        assert "--use-pat requires --profile" in _strip_ansi(result.output)
        mock_cfg.assert_not_called()

    def test_skip_unavailable_accepted_without_agents(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
            patch("ucode.cli.prompt_yes_no", return_value=False),
        ):
            result = runner.invoke(app, ["configure", "--skip-unavailable"])
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once_with(offer_optional_setup=True)

    def test_skip_unavailable_is_not_forwarded_with_agents(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(
                app,
                [
                    "configure",
                    "--workspace",
                    "https://example.azuredatabricks.net",
                    "--agents",
                    "claude,codex,pi",
                    "--skip-unavailable",
                ],
            )
        assert result.exit_code == 0, result.output
        assert "skip_unavailable" not in mock_cfg.call_args.kwargs
        assert mock_cfg.call_args.kwargs["selected_tools"] == ["claude", "codex", "pi"]

    def test_skip_unavailable_absent_by_default(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, ["configure", "--agents", "claude,codex"])
        assert result.exit_code == 0, result.output
        assert "skip_unavailable" not in mock_cfg.call_args.kwargs

    @pytest.mark.parametrize("scope", [None, "--user", "--global"])
    @pytest.mark.parametrize("use_pat", [False, True])
    def test_explicit_workspace_uses_selected_profile_for_auth(self, scope, use_pat):
        from ucode import published_agent_config

        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.list_profile_entries", return_value=self.PROFILE_ENTRIES),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
            patch.object(published_agent_config, "sign_in", return_value="token"),
            patch.object(published_agent_config, "fetch_published", return_value=None),
        ):
            result = runner.invoke(
                app,
                [
                    "configure",
                    "--agents",
                    "claude,codex",
                    "--profile",
                    "DEFAULT",
                    "--workspace",
                    "https://first.databricks.com/",
                    *([scope] if scope else []),
                    *(["--use-pat"] if use_pat else []),
                ],
            )
        assert result.exit_code == 0, result.output
        assert mock_cfg.call_args.kwargs["workspaces"] == [
            ("https://first.databricks.com", "DEFAULT")
        ]
        assert mock_cfg.call_args.kwargs.get("use_pat", False) is use_pat

    @pytest.mark.parametrize("scope", [None, "--user", "--global"])
    @pytest.mark.parametrize("use_pat", [False, True])
    def test_mismatched_profile_host_fails_before_authentication(self, scope, use_pat):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.list_profile_entries", return_value=self.PROFILE_ENTRIES),
            patch(
                "ucode.databricks.run", side_effect=AssertionError("must not authenticate")
            ) as run,
            patch("ucode.cli.configure_workspace_command") as configure,
            patch("ucode.cli.resolve_pat_token") as pat,
        ):
            result = runner.invoke(
                app,
                [
                    "configure",
                    "--agents",
                    "claude,codex",
                    "--workspace",
                    "https://other.databricks.com",
                    "--profile",
                    "DEFAULT",
                    *([scope] if scope else []),
                    *(["--use-pat"] if use_pat else []),
                ],
            )
        assert result.exit_code != 0
        assert "different host" in _strip_ansi(result.output)
        run.assert_not_called()
        pat.assert_not_called()
        configure.assert_not_called()

    @pytest.mark.parametrize("scope", [None, "--user", "--global"])
    def test_pat_workspace_mismatch_stops_before_authentication(self, monkeypatch, scope):
        from ucode import published_agent_config
        from ucode import workspace as workspace_mod

        shared = "https://acme.cloud.databricks.com"
        monkeypatch.setattr(workspace_mod, "host_type", lambda host: "unified")
        entries = [{"name": "ci", "host": shared, "workspace_id": "111", "auth_type": "pat"}]
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.list_profile_entries", return_value=entries),
            patch("ucode.cli.configure_workspace_command") as configure,
            patch("ucode.cli.resolve_pat_token") as pat,
            patch.object(published_agent_config, "sign_in", return_value="token") as sign_in,
            patch.object(published_agent_config, "fetch_published", return_value=None),
        ):
            result = runner.invoke(
                app,
                [
                    "configure",
                    "--workspace",
                    f"{shared}?o=222",
                    "--profile",
                    "ci",
                    "--use-pat",
                    *([scope] if scope else []),
                ],
            )
        assert result.exit_code != 0
        assert "different workspace" in _strip_ansi(result.output)
        pat.assert_not_called()
        sign_in.assert_not_called()
        configure.assert_not_called()

    def test_unreadable_profiles_stop_configure_before_login(self, monkeypatch):
        calls = []

        def fail_listing(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unreadable config")

        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        monkeypatch.setattr(db_mod, "run", fail_listing)
        result = runner.invoke(
            app,
            ["configure", "--workspace", "https://target.databricks.com", "--profile", "DEFAULT"],
        )
        assert result.exit_code != 0
        assert "Could not read Databricks profiles" in _strip_ansi(result.output)
        assert calls and all(cmd[1:3] == ["auth", "profiles"] for cmd in calls)

    @pytest.mark.parametrize("workspace_flag", ["--workspace", "--workspaces"])
    @pytest.mark.parametrize("profile_flag", ["--profile", "--profiles"])
    def test_workspace_and_profile_aliases_can_be_combined(self, workspace_flag, profile_flag):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.list_profile_entries", return_value=[]),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(
                app,
                ["configure", workspace_flag, "https://target.databricks.com", profile_flag, "ci"],
            )
        assert result.exit_code == 0, result.output
        assert mock_cfg.call_args.kwargs["workspaces"] == [("https://target.databricks.com", "ci")]


class TestConfigureScopeFlags:
    """`ug configure --global/--user` picks, saves, and reapplies the managed-settings scope."""

    ARGS = ["configure", "--agents", "claude,codex", "--workspace", "https://first.databricks.com"]

    @pytest.fixture(autouse=True)
    def _no_published_agent_config(self, monkeypatch):
        # The workspace publishes no agent configuration, so --global merges.
        from ucode import published_agent_config

        monkeypatch.setattr(published_agent_config, "sign_in", lambda *a, **kw: "token")
        monkeypatch.setattr(published_agent_config, "fetch_published", lambda *a, **kw: None)

    @staticmethod
    def _configure(extra=(), *, args=None):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as mock_cfg,
        ):
            result = runner.invoke(app, [*(args or TestConfigureScopeFlags.ARGS), *extra])
        return result, mock_cfg

    def test_default_is_global_and_not_persisted(self):
        result, _ = self._configure()
        assert result.exit_code == 0, result.output
        assert managed_files.config_scope() == "global"
        assert "config_scope" not in cli_mod.load_full_state()

    def test_user_flag_sets_and_persists_scope(self):
        result, mock_cfg = self._configure(["--user"])
        assert result.exit_code == 0, result.output
        assert managed_files.config_scope() == "user"
        assert cli_mod.load_full_state()["config_scope"] == "user"
        assert "user_scope" not in mock_cfg.call_args.kwargs

    def test_global_flag_overrides_saved_user_scope(self):
        self._configure(["--user"])
        result, _ = self._configure(["--global"])
        assert result.exit_code == 0, result.output
        assert managed_files.config_scope() == "global"
        assert cli_mod.load_full_state()["config_scope"] == "global"

    def test_configure_without_flag_resets_saved_user_scope(self):
        self._configure(["--user"])
        result, _ = self._configure()
        assert result.exit_code == 0, result.output
        assert managed_files.config_scope() == "global"
        assert cli_mod.load_full_state()["config_scope"] == "global"

    def test_managed_file_refuses_before_any_agent_is_configured(self, tmp_path):
        codex_managed = tmp_path / "managed_config.toml"
        codex_managed.write_text("x", encoding="utf-8")
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.agents.claude._managed_settings_path", return_value=None),
            patch("ucode.agents.codex.codex_managed_config_path", return_value=codex_managed),
            patch("ucode.cli._configure_shared_workspace_states") as mock_login,
            patch("ucode.cli.configure_selected_tools") as mock_selected,
        ):
            result = runner.invoke(app, [*self.ARGS, "--user"])
        assert result.exit_code == 1
        assert "managed settings exist" in _strip_ansi(result.output)
        mock_login.assert_not_called()
        mock_selected.assert_not_called()
        assert "config_scope" not in cli_mod.load_full_state()

    @staticmethod
    @contextlib.contextmanager
    def _single_agent_env(manifest, *, feature_disabled=False):
        """Stub the workspace login, managed read, and on-disk checks for --agent/--agents runs."""
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                patch("ucode.agents.claude._managed_settings_path", return_value=None)
            )
            stack.enter_context(
                patch("ucode.agents.codex.codex_managed_config_path", return_value=None)
            )
            stack.enter_context(patch("ucode.cli.install_databricks_cli"))
            stack.enter_context(patch("ucode.cli.install_tool_binary", return_value=True))
            stack.enter_context(patch("ucode.cli.save_state"))
            stack.enter_context(
                patch(
                    "ucode.cli._configure_shared_workspace_states",
                    return_value=[{"workspace": "https://first.databricks.com"}],
                )
            )
            stack.enter_context(
                patch(
                    "ucode.cli.refresh_managed_config",
                    return_value=(manifest, feature_disabled),
                )
            )
            yield

    @pytest.mark.parametrize("agent_args", [["--agent", "claude"], ["--agent", "gemini"]])
    def test_managed_config_applies_in_user_scope_for_single_agent(self, agent_args):
        manifest = {
            "enabled_agents": {
                "claude": {"agent_native_settings": {"permissions": {"deny": ["WebSearch"]}}}
            }
        }
        with (
            self._single_agent_env(manifest),
            patch("ucode.agents.desktop.setup.configure_claude_desktop"),
            patch("ucode.cli._configure_managed_mcp_servers", return_value=[]),
            patch("ucode.cli._configure_managed_skills", return_value=True),
            patch("ucode.cli._restore_mcp_after_workspace_switch"),
            patch("ucode.cli._sync_claude_cowork_plugin"),
            patch("ucode.cli.install_databricks_ai_tools_for_agents"),
            patch(
                "ucode.cli.configure_single_tool", side_effect=lambda _tool, state, **_kw: state
            ) as mock_single,
        ):
            result = runner.invoke(
                app,
                ["configure", *agent_args, "--workspace", "https://first.databricks.com", "--user"],
            )
        output = " ".join(_strip_ansi(result.output).split())
        assert result.exit_code == 0, output
        if agent_args == ["--agent", "claude"]:
            assert "applying the managed config published by https://first.databricks.com" in output
            assert "user's settings only" in output
            assert "Skipped its admin native settings for Claude Code" in output
        else:
            # A non-fresh agent's own configure run applies nothing from the config — no
            # model overlay, MCP servers or skills — so the note never prints.
            assert "applying the managed config" not in output
        mock_single.assert_called_once()
        assert cli_mod.load_full_state()["config_scope"] == "user"

    def test_managed_config_applies_in_user_scope_for_agents_list(self):
        with (
            self._single_agent_env({"enabled_agents": {"claude": {}, "codex": {}}}),
            patch("ucode.cli.check_gateway_endpoint", return_value=True),
            patch("ucode.agents.desktop.setup.configure_claude_desktop"),
            patch("ucode.cli._configure_managed_mcp_servers", return_value=[]),
            patch("ucode.cli._configure_managed_skills", return_value=True),
            patch("ucode.cli._restore_mcp_after_workspace_switch"),
            patch("ucode.cli._sync_claude_cowork_plugin"),
            patch(
                "ucode.cli.configure_selected_tools",
                side_effect=lambda state, tools, **_k: {
                    **state,
                    "available_tools": tools,
                    "last_configured_tools": tools,
                },
            ) as mock_selected,
        ):
            result = runner.invoke(app, [*self.ARGS, "--user"])
        output = " ".join(_strip_ansi(result.output).split())
        assert result.exit_code == 0, output
        assert "applying the managed config published by https://first.databricks.com" in output
        assert [tool for call in mock_selected.call_args_list for tool in call.args[1]] == [
            "claude",
            "codex",
        ]
        assert cli_mod.load_full_state()["config_scope"] == "user"

    @pytest.mark.parametrize(
        "feature_disabled", [False, True], ids=["no_config", "feature_disabled"]
    )
    def test_user_scope_proceeds_without_managed_config(self, feature_disabled):
        with (
            self._single_agent_env(None, feature_disabled=feature_disabled),
            patch(
                "ucode.cli.configure_single_tool", side_effect=lambda _tool, state, **_kw: state
            ) as mock_single,
        ):
            result = runner.invoke(
                app,
                [
                    "configure",
                    "--agent",
                    "claude",
                    "--workspace",
                    "https://first.databricks.com",
                    "--user",
                ],
            )
        assert result.exit_code == 0, _strip_ansi(result.output)
        mock_single.assert_called_once()
        assert cli_mod.load_full_state()["config_scope"] == "user"

    def test_user_scope_single_agent_rejection_prints_no_note(self):
        # The note says it is applying, so a `--user` run the config rejects must not print it:
        # `--agent codex` under a config enabling only Claude fails before the note.
        with (
            self._single_agent_env({"enabled_agents": {"claude": {}}}),
            patch("ucode.cli.configure_single_tool") as mock_single,
        ):
            result = runner.invoke(
                app,
                [
                    "configure",
                    "--agent",
                    "codex",
                    "--workspace",
                    "https://first.databricks.com",
                    "--user",
                ],
            )
        output = " ".join(_strip_ansi(result.output).split())
        assert result.exit_code == 1, output
        assert "doesn't enable Codex" in output
        assert "applying the managed config" not in output
        mock_single.assert_not_called()

    @pytest.mark.parametrize("exists", [True, False])
    def test_user_scope_unenabled_agents_still_refuse_over_managed_files(self, tmp_path, exists):
        # `--agents gemini` under a config enabling only Claude still syncs the config's MCP
        # servers and skills for Claude, so an existing Claude managed file must refuse `--user`.
        claude_managed = tmp_path / "managed-settings.json"
        if exists:
            claude_managed.write_text("{}", encoding="utf-8")
        with (
            self._single_agent_env({"enabled_agents": {"claude": {}}}),
            patch("ucode.agents.claude._managed_settings_path", return_value=claude_managed),
            patch("ucode.cli._configure_managed_mcp_servers") as mock_mcp,
            patch("ucode.cli._configure_managed_skills") as mock_skills,
        ):
            result = runner.invoke(
                app,
                [
                    "configure",
                    "--agents",
                    "gemini",
                    "--workspace",
                    "https://first.databricks.com",
                    "--user",
                ],
            )
        output = " ".join(_strip_ansi(result.output).split())
        if exists:
            assert result.exit_code == 1, output
            assert "managed settings exist" in output
            assert "applying the managed config" not in output
            mock_mcp.assert_not_called()
            mock_skills.assert_not_called()
        else:
            assert result.exit_code == 0, output
            assert "No coding agents selected — nothing to configure." in output
            # The sync still applied the config's MCP servers and skills, so the note ran.
            assert "applying the managed config published by https://first.databricks.com" in output
            mock_mcp.assert_called_once()
            mock_skills.assert_called_once()

    @pytest.mark.parametrize("agent_args", [["--agent", "codex"], ["--agents", "codex"]])
    @pytest.mark.parametrize("exists", [True, False])
    def test_user_scope_refuses_over_any_enabled_agents_managed_file(
        self, tmp_path, agent_args, exists
    ):
        # The managed MCP and skills syncs run for every enabled agent, so a run naming only Codex
        # still refuses `--user` while enabled Claude's managed file exists, and proceeds without.
        claude_managed = tmp_path / "managed-settings.json"
        if exists:
            claude_managed.write_text("{}", encoding="utf-8")
        with (
            self._single_agent_env({"enabled_agents": {"claude": {}, "codex": {}}}),
            patch("ucode.agents.claude._managed_settings_path", return_value=claude_managed),
            patch("ucode.cli.check_gateway_endpoint", return_value=True),
            patch("ucode.agents.desktop.setup.configure_claude_desktop"),
            patch("ucode.cli._configure_managed_mcp_servers", return_value=[]),
            patch("ucode.cli._configure_managed_skills", return_value=True),
            patch("ucode.cli._restore_mcp_after_workspace_switch"),
            patch("ucode.cli._sync_claude_cowork_plugin"),
            patch("ucode.cli.install_databricks_ai_tools_for_agents"),
            patch("ucode.cli.configure_single_tool", side_effect=lambda _tool, state, **_k: state),
            patch(
                "ucode.cli.configure_selected_tools",
                side_effect=lambda state, tools, **_k: {
                    **state,
                    "available_tools": tools,
                    "last_configured_tools": tools,
                },
            ),
        ):
            result = runner.invoke(
                app,
                ["configure", *agent_args, "--workspace", "https://first.databricks.com", "--user"],
            )
        output = " ".join(_strip_ansi(result.output).split())
        if exists:
            assert result.exit_code == 1, output
            assert "managed settings exist" in output
            assert "applying the managed config" not in output
        else:
            assert result.exit_code == 0, output
            assert "applying the managed config published by https://first.databricks.com" in output

    def test_global_scope_proceeds_with_managed_config(self):
        with (
            self._single_agent_env({"enabled_agents": {}}),
            patch("ucode.agents.desktop.mdm.configure"),
            patch(
                "ucode.cli.configure_single_tool", side_effect=lambda _tool, state, **_kw: state
            ) as mock_single,
        ):
            result = runner.invoke(
                app,
                [
                    "configure",
                    "--agent",
                    "claude",
                    "--workspace",
                    "https://first.databricks.com",
                    "--global",
                ],
            )
        assert result.exit_code == 0, _strip_ansi(result.output)
        mock_single.assert_called_once()
        assert "config_scope" not in cli_mod.load_full_state()

    @pytest.mark.parametrize("signed_in", [True, False], ids=["signed_in", "signed_out"])
    def test_global_scope_keeps_gateway_auth_for_a_relay_backed_static_list(self, signed_in):
        # A relay is per-user, so a signed-in administrator's `--global` run must not go relayed:
        # write_tool_config would reject it and fail the machine-wide setup.
        relayed_calls: list[bool] = []

        def configure_tool(_tool, state, _model=None, **kwargs):
            relayed_calls.append(kwargs.get("relayed", False))
            return state

        with (
            self._single_agent_env({"enabled_agents": {}}),
            patch(
                "ucode.cli._configure_shared_workspace_states",
                return_value=[
                    {
                        "workspace": "https://first.databricks.com",
                        "claude_static_models": ["main.default.relayed", "system.ai.kimi"],
                    }
                ],
            ),
            patch("ucode.agents.desktop.mdm.configure"),
            patch(
                "ucode.agents.resolve_launch_model",
                side_effect=lambda _tool, state, _model: (state, "system.ai.kimi"),
            ),
            patch("ucode.agents.check_gateway_endpoint", return_value=True),
            patch("ucode.agents.configure_tool", side_effect=configure_tool),
            patch("ucode.agents.claude.get_databricks_token", return_value="tok"),
            patch("ucode.agents.claude.model_services_need_subscription_relay", return_value=True),
            patch("ucode.agents.claude._has_subscription_login", return_value=signed_in),
        ):
            result = runner.invoke(
                app,
                [
                    "configure",
                    "--agent",
                    "claude",
                    "--workspace",
                    "https://first.databricks.com",
                    "--global",
                ],
            )
        assert result.exit_code == 0, _strip_ansi(result.output)
        assert relayed_calls == [False]

    @pytest.mark.parametrize("managed", [True, False], ids=["managed_config", "picker"])
    def test_workspace_paths_refuse_before_configuring(self, tmp_path, managed, capsys):
        claude_managed = tmp_path / "managed-settings.json"
        claude_managed.write_text("{}", encoding="utf-8")
        managed_files.set_config_scope("user")
        with (
            patch("ucode.agents.claude._managed_settings_path", return_value=claude_managed),
            patch(
                "ucode.cli._configure_shared_workspace_states",
                return_value=[{"workspace": "https://first.databricks.com"}],
            ),
            patch("ucode.cli.save_state"),
            patch(
                "ucode.cli.refresh_managed_config",
                return_value=({"enabled": True} if managed else None, None),
            ),
            patch("ucode.cli.managed_enabled_tools", return_value=["claude"]),
            patch("ucode.cli.check_gateway_endpoint", return_value=True),
            patch("ucode.cli.prompt_for_tools", return_value=["claude"]),
            patch("ucode.cli.install_tool_binary") as mock_install,
            patch("ucode.cli.configure_selected_tools") as mock_selected,
        ):
            # The managed files outrank user settings, so they still refuse `--user` — with a
            # published managed config too, which `--user` now applies only where it can.
            with pytest.raises(RuntimeError, match="managed settings exist"):
                cli_mod._configure_workspace_command(
                    workspaces=[("https://first.databricks.com", None)]
                )
        # The note says it is applying, so a refused run must not have printed it.
        assert "applying the managed config" not in " ".join(capsys.readouterr().out.split())
        mock_install.assert_not_called()
        mock_selected.assert_not_called()

    def test_global_flag_is_machine_wide_only_for_the_run(self):
        seen: list = []
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch(
                "ucode.cli.configure_workspace_command",
                side_effect=lambda **_kw: seen.append(managed_files.machine_wide_only()),
            ),
        ):
            assert runner.invoke(app, [*self.ARGS, "--global"]).exit_code == 0
            assert runner.invoke(app, self.ARGS).exit_code == 0
        assert seen == [True, False]
        assert managed_files.machine_wide_only() is False

    @pytest.mark.parametrize(
        "scope",
        [[], ["--user"], ["--global"], ["--global", "--mdm"]],
        ids=["bare", "user", "global", "global-mdm"],
    )
    def test_skip_installs_flag_scopes_to_the_run(self, scope):
        seen: list[bool] = []
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch(
                "ucode.cli.configure_workspace_command",
                side_effect=lambda **_kw: seen.append(cli_mod.skip_agent_installs()),
            ),
        ):
            assert runner.invoke(app, [*self.ARGS, *scope, "--skip-installs"]).exit_code == 0
            assert runner.invoke(app, [*self.ARGS, *scope]).exit_code == 0
        assert seen == [True, False]
        assert managed_files.machine_wide_only() is False
        assert cli_mod.skip_agent_installs() is False

    @pytest.mark.parametrize(
        ("failure", "exit_code"),
        [(TyperExit(0), 0), (TyperExit(3), 3), (RuntimeError("boom"), 1)],
        ids=["published-exit-ok", "published-exit-error", "published-failure"],
    )
    def test_skip_installs_resets_when_the_published_config_path_exits(self, failure, exit_code):
        # The published path exits before configure's own finally, so the flag must reset on
        # its way out — clean exit, documented error code, or failure alike.
        seen: list[bool] = []

        def exit_published(**_kw):
            seen.append(cli_mod.skip_agent_installs())
            raise failure

        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli._configure_global_from_agent_config", side_effect=exit_published),
        ):
            result = runner.invoke(app, [*self.ARGS, "--global", "--skip-installs"])
        assert result.exit_code == exit_code
        assert seen == [True]
        assert cli_mod.skip_agent_installs() is False

    @pytest.mark.parametrize(
        ("extra", "expected"),
        [
            (["--agents", "claude,gemini,cursor"], ((), {"selected_tools": ["claude"]})),
            (["--agents", "Gemini,vscode"], None),
            (["--agent", "copilot"], None),
            (["--agent", "codex"], (("codex",), {})),
        ],
    )
    def test_global_flag_skips_per_user_agents(self, extra, expected):
        args = ["configure", "--workspace", "https://first.databricks.com", "--global", *extra]
        result, mock_cfg = self._configure(args=args)
        output = " ".join(_strip_ansi(result.output).split())
        assert result.exit_code == 0, output
        if expected is None:
            mock_cfg.assert_not_called()
        else:
            expected_args, expected_kwargs = expected
            assert mock_cfg.call_args.args == expected_args
            for key, value in expected_kwargs.items():
                assert mock_cfg.call_args.kwargs[key] == value
        assert ("writes only machine-wide settings" in output) == (extra[1] != "codex")

    def test_global_flag_is_a_noop_when_managed_config_enables_only_per_user_agents(self):
        managed_files.set_machine_wide_only(True)
        with (
            patch(
                "ucode.cli._configure_shared_workspace_states",
                return_value=[{"workspace": "https://first.databricks.com"}],
            ),
            patch("ucode.cli.save_state"),
            patch("ucode.cli.refresh_managed_config", return_value=({"enabled": True}, None)),
            patch("ucode.cli.managed_enabled_tools", return_value=["gemini"]),
            patch("ucode.cli.configure_selected_tools") as mock_selected,
            patch("ucode.cli._configure_managed_mcp_servers") as mock_mcp,
        ):
            assert (
                cli_mod._configure_workspace_command(
                    workspaces=[("https://first.databricks.com", None)]
                )
                == 0
            )
        mock_selected.assert_not_called()
        mock_mcp.assert_not_called()

    @pytest.mark.parametrize(
        ("extra", "message"),
        [
            (["--mcp", "system.ai.slack"], "--mcp registers MCP servers in per-user settings"),
            (["--enable-databricks-ai-tools"], "can't be combined with --global"),
        ],
    )
    def test_global_flag_rejects_per_user_requests(self, extra, message):
        args = ["configure", "--workspace", "https://first.databricks.com", "--global", *extra]
        result, mock_cfg = self._configure(args=args)
        assert result.exit_code == 1
        assert message in " ".join(_strip_ansi(result.output).split())
        mock_cfg.assert_not_called()
        assert managed_files.machine_wide_only() is False

    @pytest.mark.parametrize(
        ("ug", "per_user", "message"),
        [
            ("/home/me/.local/bin/ug", ["/home/me/.local/bin/ug"], "in a user's home folder"),
            ("ug", [], "needs `ug` on PATH"),
        ],
    )
    def test_global_flag_rejects_a_per_user_installation(self, monkeypatch, ug, per_user, message):
        monkeypatch.setattr(cli_mod, "_require_shared_installation", _REAL_REQUIRE_SHARED)
        monkeypatch.setattr(cli_mod, "ug_binary", lambda: ug)
        monkeypatch.setattr(cli_mod, "per_user_paths", lambda paths: per_user)
        result, mock_cfg = self._configure(["--global"])
        output = " ".join(_strip_ansi(result.output).split())
        assert result.exit_code == 1, output
        assert message in output
        for path in per_user:
            assert path in output
        mock_cfg.assert_not_called()

    def test_global_flag_accepts_a_shared_installation(self, monkeypatch):
        monkeypatch.setattr(cli_mod, "_require_shared_installation", _REAL_REQUIRE_SHARED)
        monkeypatch.setattr(cli_mod, "ug_binary", lambda: "/usr/local/bin/ug")
        checked: list = []
        monkeypatch.setattr(cli_mod, "per_user_paths", lambda paths: checked.extend(paths) or [])
        result, mock_cfg = self._configure(["--global"])
        assert result.exit_code == 0, result.output
        assert checked == ["/usr/local/bin/ug", sys.executable]
        mock_cfg.assert_called_once()

    def test_default_run_allows_a_per_user_installation(self, monkeypatch):
        monkeypatch.setattr(cli_mod, "_require_shared_installation", _REAL_REQUIRE_SHARED)
        monkeypatch.setattr(cli_mod, "per_user_paths", lambda paths: list(paths))
        result, mock_cfg = self._configure()
        assert result.exit_code == 0, result.output
        mock_cfg.assert_called_once()

    def test_global_flag_rejects_skip_os_settings(self, monkeypatch):
        monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")
        result, mock_cfg = self._configure(["--global"])
        assert result.exit_code == 1
        assert "Unset UG_SKIP_OS_SETTINGS" in " ".join(_strip_ansi(result.output).split())
        mock_cfg.assert_not_called()

    @pytest.mark.parametrize("managed", [True, False], ids=["managed_config", "picker"])
    def test_global_flag_fails_after_every_agent_and_mcp_setup(self, managed):
        # An agent failing under --global must not stop the others or the MCP reconcile; the run
        # fails at the end so provisioning scripts see a nonzero exit.
        managed_files.set_machine_wide_only(True)
        attempted: list = []

        def configure(state, tools, **_kw):
            attempted.extend(tools)
            ok = [tool for tool in tools if tool != "claude"]
            return {**state, "available_tools": ok, "last_configured_tools": ok}

        with (
            patch(
                "ucode.cli._configure_shared_workspace_states",
                return_value=[{"workspace": "https://first.databricks.com"}],
            ),
            patch("ucode.cli.save_state"),
            patch(
                "ucode.cli.refresh_managed_config",
                return_value=({"enabled": True} if managed else None, None),
            ),
            patch("ucode.cli.managed_enabled_tools", return_value=["claude", "codex"]),
            patch("ucode.cli.resolve_state", side_effect=lambda _m, state, _t: state),
            patch("ucode.cli.check_gateway_endpoint", return_value=True),
            patch("ucode.cli.install_tool_binary", return_value=True),
            patch("ucode.cli.configure_selected_tools", side_effect=configure),
            patch("ucode.cli._record_unmanaged_configured_agents", side_effect=lambda s, _t: s),
            patch("ucode.cli._configure_managed_mcp_servers", return_value=[]) as mock_mcp,
            patch("ucode.cli._summarize_managed_config"),
        ):
            with pytest.raises(RuntimeError, match="could not configure Claude Code"):
                cli_mod._configure_workspace_command(
                    selected_tools=None if managed else ["claude", "codex"],
                    workspaces=[("https://first.databricks.com", None)],
                )
        assert attempted == ["claude", "codex"]
        mock_mcp.assert_called_once()

    def test_global_flag_skips_per_user_setup(self):
        managed_files.set_machine_wide_only(True)
        with (
            patch(
                "ucode.cli._configure_shared_workspace_states",
                return_value=[{"workspace": "https://first.databricks.com"}],
            ),
            patch("ucode.cli.save_state"),
            patch("ucode.cli.refresh_managed_config", return_value=(None, None)),
            patch("ucode.cli.check_gateway_endpoint", return_value=True) as mock_check,
            patch("ucode.cli.prompt_for_tools", return_value=["claude"]),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli._maybe_select_provider_service", side_effect=lambda _t, state: state),
            patch(
                "ucode.cli.configure_selected_tools",
                side_effect=lambda state, tools, **_kw: {
                    **state,
                    "last_configured_tools": tools,
                },
            ),
            patch("ucode.cli._configure_managed_mcp_servers"),
            patch("ucode.cli.reconcile_managed_skills") as mock_skills,
            patch("ucode.cli.restore_workspace_mcp_servers") as mock_restore,
            patch(
                "ucode.agents.desktop.setup._configure_claude_desktop_user_level"
            ) as mock_desktop,
            patch("ucode.agents.desktop.mdm.configure"),
            patch("ucode.agents.desktop.setup.configure_cowork") as mock_cowork,
        ):
            cli_mod._configure_workspace_command(
                workspaces=[("https://first.databricks.com", None)]
            )
        # The picker offers only the agents with machine-wide settings.
        assert sorted(call.args[1] for call in mock_check.call_args_list) == ["claude", "codex"]
        mock_skills.assert_not_called()
        mock_restore.assert_not_called()
        mock_desktop.assert_not_called()
        mock_cowork.assert_not_called()

    def test_flags_are_mutually_exclusive(self):
        result, mock_cfg = self._configure(["--global", "--user"])
        assert result.exit_code == 1
        assert "Use either --global or --user, not both." in _strip_ansi(result.output)
        mock_cfg.assert_not_called()
        assert "config_scope" not in cli_mod.load_full_state()

    def test_dry_run_applies_but_does_not_persist(self):
        result, _ = self._configure(["--user", "--dry-run"])
        assert result.exit_code == 0, result.output
        assert managed_files.config_scope() == "user"
        assert "config_scope" not in cli_mod.load_full_state()

    def test_saved_scope_applies_to_other_commands(self):
        self._configure(["--user"])
        managed_files.set_config_scope("global")
        runner.invoke(app, ["agents", "--help"])
        assert managed_files.config_scope() == "user"

    def test_revert_does_not_apply_saved_user_scope(self):
        self._configure(["--user"])
        managed_files.set_config_scope("global")
        with patch("ucode.cli.revert", return_value=0):
            runner.invoke(app, ["revert"])
        assert managed_files.config_scope() == "global"


@pytest.mark.usefixtures("isolated_databricks_bearer")
class TestConfigureSharedStateUsePat:
    """--use-pat reads the profile's PAT from ~/.databrickscfg, exports it as
    DATABRICKS_BEARER, persists the mode, and never opens a browser."""

    WS = "https://example.databricks.com"

    @staticmethod
    def _stub_deps(monkeypatch, *, pat_token, existing_state=None):
        import ucode.cli as cli_mod

        logins: list[tuple] = []
        ensures: list[tuple] = []
        saved: list[dict] = []
        monkeypatch.setattr(cli_mod, "load_state", lambda: dict(existing_state or {}))
        monkeypatch.setattr(cli_mod, "save_state", lambda s: saved.append(dict(s)))
        monkeypatch.setattr(cli_mod, "run_databricks_login", lambda w, p: logins.append((w, p)))
        monkeypatch.setattr(
            cli_mod, "ensure_databricks_auth", lambda w, p=None: ensures.append((w, p))
        )
        monkeypatch.setattr(cli_mod, "resolve_pat_token", lambda p: pat_token)
        monkeypatch.setattr(cli_mod, "find_profile_name_for_host", lambda w: None)
        monkeypatch.setattr(cli_mod, "get_databricks_token", lambda w, p: "token")
        monkeypatch.setattr(
            cli_mod, "probe_unity_gateway_capabilities", lambda w, t: MODEL_SERVICE_PROBE
        )
        monkeypatch.setattr(cli_mod, "discover_model_services", lambda w, t: ({}, [], [], [], None))
        monkeypatch.setattr(cli_mod, "discover_claude_models", lambda w, t: ({}, None))
        monkeypatch.setattr(cli_mod, "discover_gemini_models", lambda w, t: ([], None))
        monkeypatch.setattr(cli_mod, "discover_codex_models", lambda w, t: ([], None))
        monkeypatch.setattr(cli_mod, "build_shared_base_urls", lambda w: {})
        return cli_mod, logins, ensures, saved

    @pytest.mark.parametrize("global_desktop", [False, True])
    def test_use_pat_exports_bearer_and_skips_login(self, monkeypatch, global_desktop):
        import os as os_mod

        cli_mod, logins, ensures, saved = self._stub_deps(monkeypatch, pat_token="dapi-pat")
        monkeypatch.setattr(cli_mod, "machine_wide_only", lambda: global_desktop)
        if global_desktop:
            monkeypatch.setattr(cli_mod.sys, "platform", "darwin")

        state = cli_mod.configure_shared_state(
            self.WS, profile="DEFAULT", tools=["claude"], force_login=True, use_pat=True
        )

        assert logins == []
        assert ensures == [(self.WS, "DEFAULT")]
        assert os_mod.environ["DATABRICKS_BEARER"] == "dapi-pat"
        assert state["use_pat"] is True
        assert saved and saved[-1]["use_pat"] is True

    def test_named_profile_login_preserves_profile_and_saves_explicit_workspace(self, monkeypatch):
        import ucode.workspace as workspace_mod

        cli, _, _, saved = self._stub_deps(monkeypatch, pat_token=None)
        shared = "https://acme.cloud.databricks.com"
        monkeypatch.setattr(workspace_mod, "host_type", lambda host: "unified")
        monkeypatch.setattr(
            cli,
            "list_profile_entries",
            lambda **kw: [{"name": "mine", "host": shared, "workspace_id": "111"}],
        )
        monkeypatch.setattr(db_mod, "list_profile_entries", cli.list_profile_entries)
        monkeypatch.setattr(cli, "run_databricks_login", db_mod.run_databricks_login)
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
        calls = []
        monkeypatch.setattr(db_mod, "run", lambda cmd, **kw: calls.append(cmd))
        [(workspace, profile)] = cli._parse_profile_option("mine", workspace=f"{shared}?w=222")

        state = cli.configure_shared_state(workspace, profile=profile, force_login=True)

        assert calls == [
            ["databricks", "auth", "login", "--host", f"{shared}?w=111", "--profile", "mine"]
        ]
        assert state["workspace_id"] == "222"
        assert saved[-1]["workspace"] == shared
        assert saved[-1]["workspace_id"] == "222"
        assert saved[-1]["profile"] == "mine"

    def test_happy_path_prints_success_without_model_service_detail(self, monkeypatch, capsys):
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")

        cli_mod.configure_shared_state(self.WS, profile="DEFAULT")

        output = _strip_ansi(capsys.readouterr().out)
        assert "Unity Gateway connected" in output
        assert "Model service:" not in output

    @pytest.mark.parametrize(
        ("responses", "expected_model_service"),
        [
            (
                [({}, None)],
                "reachable, no accessible model services returned; check USE CATALOG on system, "
                "and USE SCHEMA and EXECUTE on system.ai",
            ),
            (
                [({"next_page_token": "more"}, None)] * db_mod._MODEL_SERVICE_PROBE_MAX_PAGES,
                "reachable",
            ),
        ],
        ids=[
            "model-service-empty",
            "model-service-inconclusive",
        ],
    )
    def test_prints_warning_when_model_service_not_detected(
        self,
        monkeypatch,
        capsys,
        responses,
        expected_model_service,
    ):
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")
        response_iter = iter(responses)
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kwargs: next(response_iter)
        )
        monkeypatch.setattr(
            cli_mod, "probe_unity_gateway_capabilities", db_mod.probe_unity_gateway_capabilities
        )

        cli_mod.configure_shared_state(self.WS, profile="DEFAULT")

        output = " ".join(_strip_ansi(capsys.readouterr().out).split())
        assert f"Model service: {expected_model_service}" in output
        assert "Unity Gateway connected" not in output
        assert "(Legacy) endpoints:" not in output
        assert "V2" not in output
        assert "V3" not in output

    @pytest.mark.parametrize(
        ("responses", "error_match"),
        [
            (
                [(None, "HTTP 404 Not Found: model service unavailable")],
                "not enabled",
            ),
            (
                [
                    (None, "HTTP 403 Forbidden: Missing Unity Catalog grants"),
                    (None, "HTTP 403 Forbidden"),
                ],
                "model service access could not be verified",
            ),
            ([(None, "HTTP 401 Unauthorized")], "rejected the access token"),
        ],
        ids=[
            "model-service-unavailable",
            "model-service-forbidden",
            "invalid-token",
        ],
    )
    def test_local_gateway_probe_failures_do_not_print_success(
        self, monkeypatch, capsys, responses, error_match
    ):
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")
        response_iter = iter(responses)
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kwargs: next(response_iter)
        )
        monkeypatch.setattr(
            cli_mod, "probe_unity_gateway_capabilities", db_mod.probe_unity_gateway_capabilities
        )

        with pytest.raises(RuntimeError, match=error_match) as excinfo:
            cli_mod.configure_shared_state(self.WS, profile="DEFAULT")

        output = _strip_ansi(capsys.readouterr().out)
        assert "Unity Gateway connected" not in output
        message = str(excinfo.value)
        assert "v2" not in message.lower()
        assert "v3" not in message.lower()

    def test_gateway_scoped_token_connects_through_gateway_model_listing(self, monkeypatch, capsys):
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")

        def fake_get(url, token, **kwargs):
            if "/ai-gateway/v1/models" in url:
                return {"object": "list", "data": [{"query_name": "system.ai.gpt-5"}]}, None
            return None, "HTTP 403 Forbidden: Invalid scope, required scopes: unity-catalog"

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        monkeypatch.setattr(
            cli_mod, "probe_unity_gateway_capabilities", db_mod.probe_unity_gateway_capabilities
        )

        cli_mod.configure_shared_state(self.WS, profile="DEFAULT")

        output = " ".join(_strip_ansi(capsys.readouterr().out).split())
        assert "Unity Gateway connected" in output
        assert "Model service:" not in output
        assert "listed through Unity Gateway" in output

        cli_mod.configure_shared_state(self.WS, profile="DEFAULT")

        repeat = " ".join(_strip_ansi(capsys.readouterr().out).split())
        assert "Unity Gateway connected" in repeat
        assert "listed through Unity Gateway" not in repeat

    def test_second_configure_in_process_does_not_reprobe_the_gateway(self, monkeypatch):
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")
        calls: list[str] = []

        def fake_get(url, token, **kwargs):
            calls.append(url)
            return {"model_services": [{"name": "model-services/system.ai.gpt-5"}]}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        monkeypatch.setattr(
            cli_mod, "probe_unity_gateway_capabilities", db_mod.probe_unity_gateway_capabilities
        )

        cli_mod.configure_shared_state(self.WS, profile="DEFAULT")
        cli_mod.configure_shared_state(self.WS, profile="DEFAULT")

        assert len(calls) == 1

    def test_use_pat_without_pat_profile_raises(self, monkeypatch):
        cli_mod, logins, _, _ = self._stub_deps(monkeypatch, pat_token=None)

        with pytest.raises(RuntimeError, match="no personal access token"):
            cli_mod.configure_shared_state(
                self.WS, profile="oauth-profile", force_login=True, use_pat=True
            )
        assert logins == []

    def test_use_pat_without_profile_raises(self, monkeypatch):
        cli_mod, _, _, _ = self._stub_deps(monkeypatch, pat_token="dapi-pat")

        with pytest.raises(RuntimeError, match="requires a Databricks CLI profile"):
            cli_mod.configure_shared_state(self.WS, force_login=True, use_pat=True)

    def test_launch_inherits_persisted_use_pat(self, monkeypatch):
        # A launch re-run passes use_pat=None; the persisted mode for the same
        # workspace must apply so no OAuth login is forced.
        cli_mod, logins, ensures, _ = self._stub_deps(
            monkeypatch,
            pat_token="dapi-pat",
            existing_state={"workspace": self.WS, "profile": "DEFAULT", "use_pat": True},
        )

        state = cli_mod.configure_shared_state(self.WS, profile="DEFAULT", force_login=False)

        assert logins == []
        assert state["use_pat"] is True

    def test_reconfigure_without_flag_clears_use_pat(self, monkeypatch):
        cli_mod, logins, _, _ = self._stub_deps(
            monkeypatch,
            pat_token="dapi-pat",
            existing_state={"workspace": self.WS, "profile": "DEFAULT", "use_pat": True},
        )

        state = cli_mod.configure_shared_state(
            self.WS, profile="DEFAULT", force_login=True, use_pat=False
        )

        assert logins == [(self.WS, "DEFAULT")]
        assert "use_pat" not in state

    def test_uc_models_used_without_legacy_fallback(self, monkeypatch):
        # When model-services returns models, they're used and the legacy
        # per-family discovery is never consulted.
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")
        monkeypatch.setattr(
            cli_mod,
            "discover_model_services",
            lambda w, t: (
                {"opus": "system.ai.claude-opus-4-8"},
                ["system.ai.gpt-5"],
                [],
                [],
                None,
            ),
        )
        legacy_called: list[str] = []
        monkeypatch.setattr(
            cli_mod,
            "discover_claude_models",
            lambda w, t: legacy_called.append("claude") or ({}, None),
        )

        state = cli_mod.configure_shared_state(self.WS, profile="DEFAULT")

        assert state["claude_models"] == {"opus": "system.ai.claude-opus-4-8"}
        assert state["codex_models"] == ["system.ai.gpt-5"]
        assert legacy_called == []
        assert "uc_enabled" not in state

    def test_codex_only_configure_persists_discovered_oss_models(self, monkeypatch):
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")
        monkeypatch.setattr(
            cli_mod,
            "discover_model_services",
            lambda w, t: (
                {},
                ["system.ai.gpt-5-6-sol"],
                [],
                ["system.ai.glm-5-2"],
                None,
            ),
        )

        state = cli_mod.configure_shared_state(
            self.WS,
            profile="DEFAULT",
            tools=["codex"],
        )

        assert state["codex_models"] == ["system.ai.gpt-5-6-sol"]
        assert state["oss_models"] == ["system.ai.glm-5-2"]

    @pytest.mark.parametrize("tool", ["opencode", "kilo"])
    def test_opencode_or_kilo_only_configure_persists_gpt_models(self, monkeypatch, tool):
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")
        codex_models = ["system.ai.gpt-oss-120b", "system.ai.gpt-5-6-sol"]
        monkeypatch.setattr(
            cli_mod,
            "discover_model_services",
            lambda w, t: ({}, codex_models, [], [], None),
        )

        state = cli_mod.configure_shared_state(self.WS, profile="DEFAULT", tools=[tool])

        assert state["opencode_models"]["openai"] == ["system.ai.gpt-5-6-sol"]
        assert state["codex_models"] == codex_models

    @pytest.mark.parametrize("tool", ["opencode", "kilo"])
    def test_configure_offers_grok_and_amazon_ergo_to_these_agents_only(self, monkeypatch, tool):
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")
        names = ("amazon-ergo-1-0", "gemma-3-12b", "grok-4-7", "grok-image-1")
        monkeypatch.setattr(
            cli_mod,
            "discover_model_services",
            lambda w, t: ({}, [], [], ["system.ai.kimi-k3"], None),
        )
        monkeypatch.setattr(
            cli_mod,
            "cached_model_service_entries",
            lambda w, t: [db_mod.ModelServiceEntry(f"system.ai.{name}") for name in names],
        )

        state = cli_mod.configure_shared_state(self.WS, profile="DEFAULT", tools=[tool])

        assert state["opencode_models"] == {
            "oss": ["system.ai.kimi-k3", "system.ai.amazon-ergo-1-0"],
            "grok": ["system.ai.grok-4-7"],
        }
        # Codex routing reads this list, so neither model is in it.
        assert state["oss_models"] == ["system.ai.kimi-k3"]

    @pytest.mark.parametrize("tool", ["opencode", "kilo"])
    def test_opencode_or_kilo_configure_lists_older_claude_models(self, monkeypatch, tool):
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")
        from ucode import databricks as db_mod

        newest = "system.ai.claude-sonnet-4-6"
        older = "system.ai.claude-sonnet-4-5"
        monkeypatch.setattr(
            cli_mod,
            "discover_model_services",
            lambda w, t: ({"sonnet": newest}, [], [], [], None),
        )
        monkeypatch.setattr(
            cli_mod,
            "cached_model_service_entries",
            lambda w, t: [db_mod.ModelServiceEntry(older), db_mod.ModelServiceEntry(newest)],
        )

        state = cli_mod.configure_shared_state(self.WS, profile="DEFAULT", tools=[tool])

        assert state["opencode_models"]["anthropic"] == [newest, older]

    def _stub_with_fable(self, monkeypatch):
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")
        monkeypatch.setattr(
            cli_mod,
            "discover_model_services",
            lambda w, t: (
                {"fable": "system.ai.claude-fable-5", "opus": "system.ai.claude-opus-4-8"},
                [],
                [],
                [],
                None,
            ),
        )
        return cli_mod

    def test_fable_discovered_without_opt_in(self, monkeypatch):
        cli_mod = self._stub_with_fable(monkeypatch)

        state = cli_mod.configure_shared_state(self.WS, profile="DEFAULT")

        assert state["claude_models"] == {
            "fable": "system.ai.claude-fable-5",
            "opus": "system.ai.claude-opus-4-8",
        }
        assert state["opencode_models"]["anthropic"] == [
            "system.ai.claude-fable-5",
            "system.ai.claude-opus-4-8",
        ]
        assert "fable_enabled" not in state

    @pytest.mark.parametrize("legacy_enabled", [False, True])
    def test_legacy_fable_toggle_is_discarded(self, monkeypatch, legacy_enabled):
        cli_mod, *_ = self._stub_deps(
            monkeypatch,
            pat_token="dapi-pat",
            existing_state={
                "workspace": self.WS,
                "profile": "DEFAULT",
                "fable_enabled": legacy_enabled,
            },
        )
        monkeypatch.setattr(
            cli_mod,
            "discover_model_services",
            lambda w, t: ({"fable": "system.ai.claude-fable-5"}, [], [], [], None),
        )

        state = cli_mod.configure_shared_state(self.WS, profile="DEFAULT")

        assert state["claude_models"]["fable"] == "system.ai.claude-fable-5"
        assert "fable_enabled" not in state

    def test_ai_tools_disable_persists(self, monkeypatch):
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")
        state = cli_mod.configure_shared_state(
            self.WS, profile="DEFAULT", databricks_ai_tools_enabled=False
        )
        assert state["databricks_ai_tools_enabled"] is False

    def test_ai_tools_enable_persists_explicit_true(self, monkeypatch):
        # We ask explicitly, so store the on choice too (not just absent-default).
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")
        state = cli_mod.configure_shared_state(
            self.WS, profile="DEFAULT", databricks_ai_tools_enabled=True
        )
        assert state["databricks_ai_tools_enabled"] is True

    WS_B = "https://other.databricks.com"

    @pytest.mark.parametrize(
        ("source", "destination", "flag", "expected"),
        [
            (True, False, None, False),
            (False, True, None, True),
            (True, None, None, None),
            (True, False, True, True),
            (False, True, False, False),
        ],
    )
    def test_server_side_web_search_is_per_workspace_when_switching(
        self, monkeypatch, source, destination, flag, expected
    ):
        key = "claude_server_side_web_search"
        cli_mod, *_ = self._stub_deps(
            monkeypatch,
            pat_token="dapi-pat",
            existing_state={"workspace": self.WS, "profile": "DEFAULT", key: source},
        )
        block = {} if destination is None else {key: destination}
        monkeypatch.setattr(cli_mod, "load_full_state", lambda: {"workspaces": {self.WS_B: block}})
        monkeypatch.setattr(cli_mod, "activate", lambda *a, **k: None)

        state = cli_mod.configure_shared_state(
            self.WS_B, profile="DEFAULT", claude_server_side_web_search=flag
        )

        assert state.get(key) is expected

    def test_server_side_web_search_saved_and_kept_when_flag_omitted(self, monkeypatch):
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")
        state = cli_mod.configure_shared_state(
            self.WS, profile="DEFAULT", claude_server_side_web_search=True
        )
        assert state["claude_server_side_web_search"] is True

        cli_mod, *_ = self._stub_deps(
            monkeypatch,
            pat_token="dapi-pat",
            existing_state={
                "workspace": self.WS,
                "profile": "DEFAULT",
                "claude_server_side_web_search": True,
            },
        )
        kept = cli_mod.configure_shared_state(self.WS, profile="DEFAULT")
        assert kept["claude_server_side_web_search"] is True
        off = cli_mod.configure_shared_state(
            self.WS, profile="DEFAULT", claude_server_side_web_search=False
        )
        assert off["claude_server_side_web_search"] is False

    def test_ai_tools_off_by_default_no_flag(self, monkeypatch):
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")
        state = cli_mod.configure_shared_state(self.WS, profile="DEFAULT")
        assert state["databricks_ai_tools_enabled"] is False

    def test_ai_tools_prior_enable_not_carried_forward(self, monkeypatch):
        # A stale True from the opt-out era is not treated as a standing opt-in.
        cli_mod, *_ = self._stub_deps(
            monkeypatch,
            pat_token="dapi-pat",
            existing_state={
                "workspace": self.WS,
                "profile": "DEFAULT",
                "databricks_ai_tools_enabled": True,
            },
        )
        state = cli_mod.configure_shared_state(self.WS, profile="DEFAULT")
        assert state["databricks_ai_tools_enabled"] is False

    def test_falls_back_to_legacy_when_uc_empty(self, monkeypatch):
        # No UC model-services: each family falls back to the legacy listing.
        cli_mod, *_ = self._stub_deps(monkeypatch, pat_token="dapi-pat")
        monkeypatch.setattr(
            cli_mod, "discover_model_services", lambda w, t: ({}, [], [], [], "no model services")
        )
        monkeypatch.setattr(
            cli_mod,
            "discover_claude_models",
            lambda w, t: (
                {"opus": "databricks-claude-opus-4-8", "sonnet": "databricks-claude-sonnet-4-6"},
                None,
            ),
        )

        state = cli_mod.configure_shared_state(self.WS, profile="DEFAULT")

        assert state["claude_models"] == {
            "opus": "databricks-claude-opus-4-8",
            "sonnet": "databricks-claude-sonnet-4-6",
        }


class TestConfigureSharedStateOverlapsProbeAndListing:
    """The model-service listing runs on a daemon thread while the gateway probe is in flight; the
    probe still gates configure."""

    WS = "https://example.databricks.com"
    # Bounds every wait so a regression fails the test instead of hanging the suite.
    WAIT_SECONDS = 5

    @contextlib.contextmanager
    def _loopback_model_services(self, listing_names):
        """When models are expected, hold the probe until the listing arrives."""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from types import SimpleNamespace

        listing_served = threading.Event()
        wait_seconds = self.WAIT_SECONDS
        requests: list[dict] = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                if "parent=" in self.path:
                    body = json.dumps(
                        {
                            "model_services": [
                                {"name": f"model-services/{name}"} for name in listing_names
                            ]
                        }
                    ).encode()
                    listing_served.set()
                elif not listing_names or listing_served.wait(wait_seconds):
                    body = json.dumps(
                        {"model_services": [{"name": "model-services/system.ai.gpt-5"}]}
                    ).encode()
                else:
                    self.send_error(500, "listing did not overlap the probe")
                    return
                requests.append(
                    {
                        "path": self.path,
                        "authorization": self.headers.get("Authorization"),
                        "accept": self.headers.get("Accept"),
                    }
                )
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}", requests=requests)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_probe_failure_raises_without_waiting_for_listing(self, monkeypatch):
        cli_mod, *_ = TestConfigureSharedStateUsePat._stub_deps(monkeypatch, pat_token=None)
        listing_started = threading.Event()
        release_listing = threading.Event()
        listing_finished = threading.Event()
        listing_threads: list[threading.Thread] = []

        def fake_get(url, token, **kwargs):
            if "parent=" in url:
                listing_threads.append(threading.current_thread())
                listing_started.set()
                release_listing.wait(self.WAIT_SECONDS)
                listing_finished.set()
                return {}, None
            assert listing_started.wait(self.WAIT_SECONDS), "listing did not overlap the probe"
            return None, "HTTP 404 Not Found: model service unavailable"

        monkeypatch.setattr(cli_mod, "discover_model_services", db_mod.discover_model_services)
        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        monkeypatch.setattr(
            cli_mod, "probe_unity_gateway_capabilities", db_mod.probe_unity_gateway_capabilities
        )

        try:
            with pytest.raises(RuntimeError, match="not enabled"):
                cli_mod.configure_shared_state(
                    self.WS,
                    profile="DEFAULT",
                    tools=["claude"],
                    skip_model_discovery=True,
                )
            # The listing is still blocked, so the probe's error did not wait for it.
            assert not listing_finished.is_set()
            # Interpreter exit does not wait for a daemon thread either.
            assert [thread.daemon for thread in listing_threads] == [True]
        finally:
            release_listing.set()
            for thread in listing_threads:
                thread.join(self.WAIT_SECONDS)

    def test_listing_error_propagates_after_successful_probe(self, monkeypatch):
        cli_mod, _, _, saved = TestConfigureSharedStateUsePat._stub_deps(
            monkeypatch, pat_token=None
        )

        def discover(workspace, token):
            raise RuntimeError("listing exploded")

        monkeypatch.setattr(cli_mod, "discover_model_services", discover)

        with pytest.raises(RuntimeError, match="listing exploded"):
            cli_mod.configure_shared_state(self.WS, profile="DEFAULT", tools=["claude"])
        assert saved == []

    def test_skip_model_discovery_overlaps_web_search_listing_with_probe(
        self, monkeypatch, fresh_pooled_client
    ):
        cli_mod, *_ = TestConfigureSharedStateUsePat._stub_deps(monkeypatch, pat_token=None)
        monkeypatch.setattr(cli_mod, "discover_model_services", db_mod.discover_model_services)
        monkeypatch.setattr(
            cli_mod, "probe_unity_gateway_capabilities", db_mod.probe_unity_gateway_capabilities
        )
        with self._loopback_model_services(["system.ai.gpt-5"]) as server:
            state = cli_mod.configure_shared_state(
                server.url, profile="DEFAULT", tools=["claude"], skip_model_discovery=True
            )
            requests = list(server.requests)

        assert state["web_search_model"] == "system.ai.gpt-5"
        # One probe GET and one listing GET: the web-search fetch joins the overlapped
        # background call instead of making a second, serial one.
        assert len(requests) == 2
        assert sum("parent=" in request["path"] for request in requests) == 1
        assert all("unity-catalog/model-services" in request["path"] for request in requests)
        # Both threads share the pooled client; the token and Accept reach the wire.
        for request in requests:
            assert request["authorization"] == "Bearer token"
            assert request["accept"] == "application/json"

    def test_skip_model_discovery_without_claude_never_lists_models(
        self, monkeypatch, fresh_pooled_client
    ):
        cli_mod, *_ = TestConfigureSharedStateUsePat._stub_deps(monkeypatch, pat_token=None)
        monkeypatch.setattr(cli_mod, "discover_model_services", db_mod.discover_model_services)
        monkeypatch.setattr(
            cli_mod, "probe_unity_gateway_capabilities", db_mod.probe_unity_gateway_capabilities
        )
        with self._loopback_model_services([]) as server:
            state = cli_mod.configure_shared_state(
                server.url, profile="DEFAULT", tools=["codex"], skip_model_discovery=True
            )

        assert len(server.requests) == 1
        assert "parent=" not in server.requests[0]["path"]
        assert "web_search_model" not in state

    def test_overlapped_listing_composes_with_process_caches(
        self, monkeypatch, fresh_pooled_client
    ):
        cli_mod, *_ = TestConfigureSharedStateUsePat._stub_deps(monkeypatch, pat_token=None)
        monkeypatch.setattr(cli_mod, "discover_model_services", db_mod.discover_model_services)
        monkeypatch.setattr(
            cli_mod, "probe_unity_gateway_capabilities", db_mod.probe_unity_gateway_capabilities
        )
        with self._loopback_model_services(
            ["system.ai.claude-opus-4-8", "system.ai.gpt-5"]
        ) as server:
            first = cli_mod.configure_shared_state(server.url, profile="DEFAULT", tools=["claude"])
            second = cli_mod.configure_shared_state(server.url, profile="DEFAULT", tools=["claude"])
            requests = list(server.requests)

        for state in (first, second):
            assert state["claude_models"] == {"opus": "system.ai.claude-opus-4-8"}
            assert state["codex_models"] == ["system.ai.gpt-5"]
        # One probe and one listing page; the second configure answers from both process caches.
        assert len(requests) == 2


class TestConfigureNoLongerValidates:
    @pytest.fixture(autouse=True)
    def _no_managed_config(self, monkeypatch):
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda state, **_k: (None, False))

    def test_configure_completes_without_probe(self, monkeypatch):
        import ucode.cli as cli_mod

        state = {**MINIMAL_STATE, "workspace": "https://first.com"}
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(cli_mod, "save_state", lambda s: None)
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda s, t: True)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda s, tools: {**s, "available_tools": tools},
        )
        # No validate_* stubs are needed anymore: configure must not probe.
        assert not hasattr(cli_mod, "validate_all_tools")
        assert not hasattr(cli_mod, "validate_tool")
        result = cli_mod.configure_workspace_command(
            selected_tools=["codex"],
            workspaces=[("https://first.com", None)],
        )
        assert result == 0


class TestConfigureSharedStateMcpCleanup:
    """A workspace switch should scrub the previous workspace's MCP entries from
    installed client configs. Switching to the same workspace must not."""

    @staticmethod
    def _stub_external_deps(monkeypatch):
        import ucode.cli as cli_mod

        monkeypatch.setattr(cli_mod, "normalize_workspace_url", lambda w: w)
        monkeypatch.setattr(cli_mod, "run_databricks_login", lambda w, p, **kwargs: None)
        monkeypatch.setattr(cli_mod, "ensure_databricks_auth", lambda w, p=None, **kwargs: None)
        monkeypatch.setattr(cli_mod, "find_profile_name_for_host", lambda w: None)
        monkeypatch.setattr(cli_mod, "find_profile_name_for_workspace", lambda w, i: None)
        monkeypatch.setattr(cli_mod, "get_databricks_token", lambda w, p: "token")
        monkeypatch.setattr(
            cli_mod, "probe_unity_gateway_capabilities", lambda w, t: MODEL_SERVICE_PROBE
        )
        monkeypatch.setattr(cli_mod, "discover_model_services", lambda w, t: ({}, [], [], [], None))
        monkeypatch.setattr(cli_mod, "discover_claude_models", lambda w, t: ({}, None))
        monkeypatch.setattr(cli_mod, "discover_gemini_models", lambda w, t: ([], None))
        monkeypatch.setattr(cli_mod, "discover_codex_models", lambda w, t: ([], None))
        monkeypatch.setattr(cli_mod, "build_shared_base_urls", lambda w: {})

    def test_switch_reconciles_source_managed_fallback_without_losing_destination_choices(
        self, monkeypatch
    ):
        from ucode import mcp
        from ucode import state as state_mod

        self._stub_external_deps(monkeypatch)
        monkeypatch.setattr(state_mod, "APP_DIR", state_mod.STATE_PATH.parent)
        monkeypatch.setattr(state_mod, "build_agent_state", lambda state: {})
        monkeypatch.setattr(cli_mod, "save_state", mcp.save_state)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        monkeypatch.setattr(mcp, "_MANAGED_FILE_AGENTS", {})
        monkeypatch.setattr(
            mcp,
            "setup_mcp_clients",
            lambda state, *args, **kwargs: (state["workspace"], None, ["claude"]),
        )
        changes = []
        monkeypatch.setattr(
            mcp,
            "apply_mcp_server_changes",
            lambda original, working, clients, *args, **kwargs: changes.append(
                (original, working, clients)
            ),
        )
        source = "https://source.databricks.com"
        destination = "https://destination.databricks.com"
        managed = {
            "name": "shared-name",
            "url": f"{source}/ai-gateway/mcp-services/system.ai.old",
            "clients": ["claude"],
        }
        selected = {
            "name": "shared-name",
            "url": f"{destination}/ai-gateway/mcp-services/system.ai.choice",
            "clients": ["claude"],
        }
        mcp.save_state({"workspace": destination, "mcp_servers": [selected]})
        mcp.save_state(
            {"workspace": source, "available_tools": ["claude"], "managed_mcp_servers": [managed]}
        )
        monkeypatch.setattr(cli_mod, "purge_cross_workspace_mcp_residue", lambda *args: None)

        switched = cli_mod.configure_shared_state(destination, force_login=True)
        assert switched["mcp_servers"] == [selected]
        assert switched["managed_mcp_servers"] == [managed]

        mcp.reconcile_managed_mcp_servers({}, {"claude"})
        assert changes == [([managed], [], ["claude"])]
        assert mcp.load_state().get("managed_mcp_servers") == []

        # The original configure snapshot still has A's managed server. Restore must use
        # reconciliation's persisted result so B's user choice can reuse that name.
        cli_mod._restore_mcp_after_workspace_switch(source, switched)
        assert changes == [([managed], [], ["claude"]), ([], [selected], ["claude"])]

    @pytest.mark.parametrize("via_global", [False, True])
    @pytest.mark.parametrize("same_name", [False, True])
    @pytest.mark.parametrize("same_host", [False, True])
    def test_explicit_configure_switch_restores_saved_mcp_entries(
        self, monkeypatch, same_name, same_host, via_global
    ):
        from ucode import mcp
        from ucode import state as state_mod

        self._stub_external_deps(monkeypatch)
        monkeypatch.setattr(state_mod, "APP_DIR", state_mod.STATE_PATH.parent)
        monkeypatch.setattr(state_mod, "build_agent_state", lambda state: {})
        monkeypatch.setattr(cli_mod, "save_state", mcp.save_state)
        monkeypatch.setattr(
            cli_mod, "_refresh_configured_policy", lambda state, *args: (None, None)
        )
        monkeypatch.setattr(cli_mod, "refuse_user_scope_over_managed_files", lambda tools: None)
        monkeypatch.setattr(
            cli_mod, "note_user_scope_over_managed_config", lambda *args, **kwargs: None
        )
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda state, tool: True)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *args, **kwargs: True)
        monkeypatch.setattr(
            cli_mod,
            "configure_selected_tools",
            lambda state, tools, **kwargs: {
                **state,
                "available_tools": tools,
                "last_configured_tools": tools,
            },
        )
        monkeypatch.setattr(
            cli_mod, "_record_unmanaged_configured_agents", lambda state, tools: state
        )
        monkeypatch.setattr(cli_mod, "_configure_managed_mcp_servers", lambda managed: [])
        monkeypatch.setattr(cli_mod, "_configure_managed_skills", lambda managed: True)
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["codex"])
        monkeypatch.setattr(mcp, "managed_mcp_server_names", lambda state, agents: set())
        monkeypatch.setattr(mcp, "_oauth_http_client", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            mcp,
            "_managed_mcp_entry",
            lambda client, url, *args, **kwargs: {"url": url},
        )
        actual: dict[str, dict] = {}

        def write(add: dict, remove: set[str]) -> set[str]:
            removed = set(actual) & remove
            for name in remove:
                actual.pop(name, None)
            actual.update(add)
            return removed

        monkeypatch.setattr(mcp.codex, "write_user_mcp_servers", write)
        a = "https://a.databricks.com"
        b = a if same_host else "https://b.databricks.com"
        a_key = f"{a}?w=111" if same_host else a
        b_key = f"{b}?w=222" if same_host else b
        a_entry = {"name": "a-tools", "url": f"{a}/mcp/a", "clients": ["codex"]}
        b_entry = {
            "name": "a-tools" if same_name else "b-tools",
            "url": f"{b}/mcp/b",
            "clients": ["codex"],
        }
        mcp.save_state(
            {"workspace": b, "workspace_id": "222" if same_host else None, "mcp_servers": [b_entry]}
        )
        mcp.save_state(
            {"workspace": a, "workspace_id": "111" if same_host else None, "mcp_servers": [a_entry]}
        )
        actual["a-tools"] = {"url": a_entry["url"]}

        if via_global:
            # `--global` switches to B without touching per-user entries; the next configure of B
            # without it sees no switch but still owes the purge and restore.
            managed_files.set_machine_wide_only(True)
            cli_mod._configure_workspace_command(
                selected_tools=["codex"], workspaces=[(b_key, None)]
            )
            managed_files.set_machine_wide_only(False)
            assert actual == {"a-tools": {"url": a_entry["url"]}}
            assert state_mod.user_mcp_reconcile_pending() is True
        cli_mod._configure_workspace_command(selected_tools=["codex"], workspaces=[(b_key, None)])
        assert actual == {b_entry["name"]: {"url": b_entry["url"]}}
        assert state_mod.current_workspace_key(state_mod.load_full_state()) == b_key
        assert state_mod.user_mcp_reconcile_pending() is False

        cli_mod._configure_workspace_command(selected_tools=["codex"], workspaces=[(a_key, None)])
        assert actual == {"a-tools": {"url": a_entry["url"]}}
        full = state_mod.load_full_state()
        assert full["current_workspace"] == a
        assert state_mod.current_workspace_key(full) == a_key
        assert full["workspaces"][a_key]["mcp_servers"] == [a_entry]
        assert full["workspaces"][b_key]["mcp_servers"] == [b_entry]

        # Revert clears only A's active bucket. B's saved choice should return when
        # configure selects B again, even though there is no current workspace.
        state_mod.clear_state()
        actual.clear()
        cli_mod._configure_workspace_command(selected_tools=["codex"], workspaces=[(b_key, None)])
        assert actual == {b_entry["name"]: {"url": b_entry["url"]}}

    def test_workspace_switch_continues_after_skills_cleanup_timeout(self, monkeypatch, capsys):
        from ucode import mcp
        from ucode import state as state_mod

        self._stub_external_deps(monkeypatch)
        monkeypatch.setattr(state_mod, "APP_DIR", state_mod.STATE_PATH.parent)
        monkeypatch.setattr(state_mod, "build_agent_state", lambda state: {})
        # Use the real writer against the global fixture's temporary state file.
        monkeypatch.setattr(cli_mod, "save_state", mcp.save_state)
        old_workspace = "https://old.databricks.com"
        new_workspace = "https://new.databricks.com"
        entry = {
            "name": "databricks-skill-registry",
            "kind": "skills",
            "url": f"{old_workspace}/ai-gateway/skills/",
            "clients": ["claude"],
        }
        mcp.save_state({"workspace": old_workspace, "mcp_servers": [entry]})
        monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["claude"])
        calls: list[tuple[dict, set]] = []

        def time_out(add, remove):
            calls.append((add, remove))
            raise subprocess.TimeoutExpired(["claude"], 5)

        monkeypatch.setattr(mcp.claude, "write_user_mcp_servers", time_out)

        state = cli_mod.configure_shared_state(new_workspace, force_login=True)

        assert state["workspace"] == new_workspace
        assert state.get("mcp_servers", []) == []
        assert "_discovery_reasons" in state
        assert calls == [({}, {"databricks-skill-registry"})]
        full = state_mod.load_full_state()
        assert full["current_workspace"] == new_workspace
        assert full["workspaces"][new_workspace].get("mcp_servers", []) == []
        # The previous workspace's own bucket is always preserved so switching back still recognizes
        # its configured servers.
        assert full["workspaces"][old_workspace]["mcp_servers"] == [entry]
        output = " ".join(_strip_ansi(capsys.readouterr().out).split())
        assert "Unity Gateway connected" in output
        assert "Dropping 1 stale MCP entry" not in output
        assert "Failed to remove stale MCP entries from Claude Code" in output
        assert "left over from previously-configured workspaces" not in output

    def test_purges_residue_when_workspace_changes(self, monkeypatch):
        import ucode.cli as cli_mod

        self._stub_external_deps(monkeypatch)
        monkeypatch.setattr(
            cli_mod, "load_state", lambda: {"workspace": "https://old.databricks.com"}
        )
        purge_calls: list[tuple[dict, str]] = []
        monkeypatch.setattr(
            cli_mod,
            "purge_cross_workspace_mcp_residue",
            lambda state, workspace: purge_calls.append((state, workspace)),
        )

        cli_mod.configure_shared_state("https://new.databricks.com")

        assert len(purge_calls) == 1
        _, called_workspace = purge_calls[0]
        assert called_workspace == "https://new.databricks.com"

    def test_skips_purge_when_workspace_unchanged(self, monkeypatch):
        import ucode.cli as cli_mod

        self._stub_external_deps(monkeypatch)
        monkeypatch.setattr(
            cli_mod, "load_state", lambda: {"workspace": "https://same.databricks.com"}
        )
        purge_calls: list = []
        monkeypatch.setattr(
            cli_mod,
            "purge_cross_workspace_mcp_residue",
            lambda state, workspace: purge_calls.append((state, workspace)),
        )

        cli_mod.configure_shared_state("https://same.databricks.com")

        assert purge_calls == []


class TestConfigureSharedStateSkipDiscovery:
    """Provider mode discovers its search model through UC first and preserves agent models."""

    @staticmethod
    def _stub(monkeypatch):
        import ucode.cli as cli_mod

        monkeypatch.setattr(cli_mod, "normalize_workspace_url", lambda w: w)
        monkeypatch.setattr(cli_mod, "ensure_databricks_auth", lambda w, p=None: None)
        monkeypatch.setattr(cli_mod, "run_databricks_login", lambda w, p: None)
        monkeypatch.setattr(cli_mod, "find_profile_name_for_host", lambda w: None)
        monkeypatch.setattr(cli_mod, "get_databricks_token", lambda w, p: "token")
        monkeypatch.setattr(
            cli_mod, "probe_unity_gateway_capabilities", lambda w, t: MODEL_SERVICE_PROBE
        )
        monkeypatch.setattr(cli_mod, "build_shared_base_urls", lambda w: {})
        monkeypatch.setattr(cli_mod, "save_state", lambda s: None)

    @pytest.mark.parametrize(
        ("uc_models", "reason", "expected"),
        [
            (
                ["system.ai.gpt-6-astra", "system.ai.gpt-5-mini", "system.ai.gpt-6-luna"],
                None,
                "system.ai.gpt-6-luna",
            ),
            (["system.ai.gpt-6-astra", "system.ai.gpt-5-mini"], None, "system.ai.gpt-5-mini"),
            (["system.ai.gpt-5"], None, "system.ai.gpt-5"),
            ([], None, "databricks-gpt-5"),
            ([], "model-services unavailable", "databricks-gpt-5"),
        ],
    )
    def test_fetches_web_search_model_without_replacing_agent_models(
        self, monkeypatch, uc_models, reason, expected
    ):
        import ucode.cli as cli_mod

        ws = "https://prov.databricks.com"
        self._stub(monkeypatch)
        # A previous provider configure saved the legacy search model.
        monkeypatch.setattr(
            cli_mod,
            "load_state",
            lambda: {
                "workspace": ws,
                "claude_models": {"opus": "databricks-claude-opus-4-8"},
                "web_search_model": "databricks-gpt-5",
            },
        )
        uc_calls: list = []
        monkeypatch.setattr(
            cli_mod,
            "discover_model_services",
            lambda w, t: uc_calls.append((w, t)) or ({}, uc_models, [], [], reason),
        )
        codex_calls: list = []
        monkeypatch.setattr(
            cli_mod,
            "discover_codex_models",
            lambda w, t: codex_calls.append((w, t)) or (["databricks-gpt-5"], None),
        )

        state = cli_mod.configure_shared_state(ws, tools=["claude"], skip_model_discovery=True)

        assert state["web_search_model"] == expected
        assert uc_calls == [(ws, "token")]
        assert codex_calls == ([] if uc_models else [(ws, "token")])
        # Existing model list preserved, not overwritten to {}.
        assert state["claude_models"] == {"opus": "databricks-claude-opus-4-8"}
        assert "codex_models" not in state


class _ModelServicesGateway:
    """Loopback Unity Catalog endpoint that records every request it receives.

    Probes (no ``parent``) and schema listings (``parent=``) each serve their queued responses
    first, then a successful default. The real HTTP client sends the requests; nothing above
    the transport is faked.
    """

    PATH = "/api/2.1/unity-catalog/model-services"
    PROBE_PAGE = {"model_services": [{"name": "model-services/system.ai.gpt-5"}]}
    LISTING_PAGE = {
        "model_services": [
            {"name": "model-services/system.ai.claude-opus-4-8"},
            {"name": "model-services/system.ai.gpt-5"},
        ]
    }

    def __init__(self):
        self.requests: list[dict] = []
        self.queued = {"probe": [], "listing": []}
        gateway = self
        defaults = {"probe": self.PROBE_PAGE, "listing": self.LISTING_PAGE}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urlsplit(self.path)
                query = parse_qs(parsed.query)
                kind = "listing" if "parent" in query else "probe"
                gateway.requests.append(
                    {
                        "path": parsed.path,
                        "query": query,
                        "authorization": self.headers.get("Authorization"),
                    }
                )
                queue = gateway.queued[kind]
                status, payload = queue.pop(0) if queue else (200, defaults[kind])
                body = (
                    payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
                )
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def probes(self) -> list[dict]:
        return [
            request
            for request in self.requests
            if request["path"] == self.PATH and "parent" not in request["query"]
        ]


@pytest.fixture
def gateways():
    started: list[_ModelServicesGateway] = []

    def start() -> _ModelServicesGateway:
        gateway = _ModelServicesGateway()
        started.append(gateway)
        return gateway

    yield start
    for gateway in started:
        gateway.close()


class TestConfigureSharedStateCachedGatewayVerification:
    """Warm launches trust saved probes unless required discovery was skipped."""

    @pytest.fixture(autouse=True)
    def _databricks_auth(self, monkeypatch):
        monkeypatch.setattr(cli_mod, "save_state", real_save_state)
        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
        monkeypatch.setattr(cli_mod, "ensure_databricks_auth", lambda w, p=None, **kw: None)
        monkeypatch.setattr(cli_mod, "get_databricks_token", lambda w, p: "token")
        monkeypatch.setattr(cli_mod, "build_shared_base_urls", lambda w: {})

    @staticmethod
    def _configure(workspace, tools=("claude",), **kwargs):
        # A warm launch is a new process: its in-memory probe and listing caches are empty.
        db_mod.clear_gateway_probe_cache()
        db_mod.clear_model_services_cache()
        return cli_mod.configure_shared_state(
            workspace, profile="DEFAULT", tools=list(tools), **kwargs
        )

    @staticmethod
    def _record(age=60.0, profile="DEFAULT", auth="cli", version=None):
        return {
            "at": time.time() - age,
            "profile": profile,
            "auth": auth,
            "version": version or cli_mod.ug_version(),
        }

    @staticmethod
    def _saved(*, workspace, verified=None, web_search_model="system.ai.gpt-5", **extra):
        saved = {
            "workspace": workspace,
            "profile": "DEFAULT",
            "claude_models": {"opus": "system.ai.claude-opus-4-8"},
            **extra,
        }
        if web_search_model:
            saved["web_search_model"] = web_search_model
        if verified is not None:
            saved["gateway_verified"] = verified
        return saved

    def test_warm_launch_makes_no_gateway_request(self, gateways):
        gateway = gateways()
        real_save_state(self._saved(workspace=gateway.url, web_search_model=None))

        cold = self._configure(
            gateway.url, skip_model_discovery=True, allow_cached_gateway_verification=True
        )

        assert [request["path"] for request in gateway.requests] == [
            _ModelServicesGateway.PATH,
            _ModelServicesGateway.PATH,
        ]
        assert {request["authorization"] for request in gateway.requests} == {"Bearer token"}
        assert len(gateway.probes()) == 1
        assert gateway.probes()[0]["query"]["page_size"]
        assert cold["web_search_model"] == "system.ai.gpt-5"
        recorded_at = cold["gateway_verified"]["at"]

        gateway.requests.clear()
        warm = self._configure(
            gateway.url, skip_model_discovery=True, allow_cached_gateway_verification=True
        )

        assert gateway.requests == []
        assert warm["web_search_model"] == "system.ai.gpt-5"
        assert warm["gateway_verified"]["at"] == recorded_at

    def test_warm_codex_launch_makes_no_gateway_request(self, gateways):
        """Codex has no web-search listing, so its cold launch sends only the probe."""
        gateway = gateways()
        real_save_state(
            self._saved(
                workspace=gateway.url,
                web_search_model=None,
            )
        )
        kwargs = {
            "tools": ("codex",),
            "skip_model_discovery": True,
            "allow_cached_gateway_verification": True,
        }

        self._configure(gateway.url, **kwargs)
        assert len(gateway.requests) == 1

        gateway.requests.clear()
        self._configure(gateway.url, **kwargs)
        assert gateway.requests == []

    def test_warm_launch_with_model_discovery_probes_and_discovers(self, gateways):
        """Full discovery never skips the probe, whatever the saved record says."""
        gateway = gateways()
        real_save_state(self._saved(workspace=gateway.url, verified=self._record()))

        state = self._configure(
            gateway.url,
            allow_cached_gateway_verification=True,
            claude_server_side_web_search=True,
            require_web_search_model=False,
        )

        assert len(gateway.requests) == 2
        assert len(gateway.probes()) == 1
        assert state["claude_models"] == {"opus": "system.ai.claude-opus-4-8"}
        assert state["web_search_model"] == "system.ai.gpt-5"
        assert state["gateway_verified"]["profile"] == "DEFAULT"

    @pytest.mark.parametrize(
        "verified",
        [
            None,
            "invalid-record",
            {"age": cli_mod.GATEWAY_VERIFICATION_TTL_SECONDS + 60},
            {"version": "0.0.0-older"},
            {"age": -3600},
            {"profile": "other"},
            {"auth": "custom_oauth"},
        ],
        ids=[
            "never",
            "invalid-record",
            "expired",
            "ug-version-changed",
            "clock-jump",
            "profile-changed",
            "auth-mode-changed",
        ],
    )
    def test_missing_expired_or_mismatched_verification_probes(self, gateways, verified):
        gateway = gateways()
        record = self._record(**verified) if isinstance(verified, dict) else verified
        real_save_state(self._saved(workspace=gateway.url, verified=record))

        state = self._configure(
            gateway.url, skip_model_discovery=True, allow_cached_gateway_verification=True
        )

        assert len(gateway.probes()) == 1
        assert state["gateway_verified"]["version"] == cli_mod.ug_version()

    @pytest.mark.parametrize("auth", ["pat", "external_bearer"])
    def test_pat_and_external_bearer_always_probe_live(self, gateways, monkeypatch, auth):
        """Their auth validation never calls the workspace, so a fresh record is not trusted."""
        gateway = gateways()
        record = self._record(auth=auth)
        real_save_state(self._saved(workspace=gateway.url, verified=record))
        kwargs = {"allow_cached_gateway_verification": True, "skip_model_discovery": True}
        if auth == "pat":
            monkeypatch.setattr(cli_mod, "resolve_pat_token", lambda profile: "pat")
            monkeypatch.setattr(cli_mod, "ensure_pat_bearer", lambda profile, pat: None)
            kwargs["use_pat"] = True
        else:
            monkeypatch.setenv("DATABRICKS_BEARER", "configured")

        for _ in range(2):
            state = self._configure(gateway.url, **kwargs)

        assert len(gateway.probes()) == 2
        assert state["gateway_verified"] == record

    def test_custom_oauth_change_reprobes(self, gateways, monkeypatch):
        gateway = gateways()
        real_save_state(self._saved(workspace=gateway.url))
        monkeypatch.setenv("ENABLE_CUSTOM_OAUTH_FROM_CLI", "1")
        monkeypatch.setattr(cli_mod, "ensure_custom_oauth_cli_token", lambda *args: "token")
        oauth = {
            "client_id": "client",
            "scopes": ["offline_access", "all-apis"],
            "redirect_url": "http://localhost:8020",
            "profile": "custom-profile",
        }
        changes = [
            ("client_id", "other-client"),
            ("scopes", ["offline_access", "other-scope"]),
            ("redirect_url", "http://localhost:8021"),
            ("profile", "other-profile"),
        ]
        kwargs = {"allow_cached_gateway_verification": True, "skip_model_discovery": True}

        self._configure(gateway.url, custom_oauth=oauth, **kwargs)
        assert len(gateway.probes()) == 1
        self._configure(
            gateway.url, custom_oauth={**oauth, "scopes": list(reversed(oauth["scopes"]))}, **kwargs
        )
        assert len(gateway.probes()) == 1
        for index, (field, value) in enumerate(changes, start=2):
            oauth[field] = value
            self._configure(gateway.url, custom_oauth=oauth, **kwargs)
            assert len(gateway.probes()) == index

    @pytest.mark.parametrize("switch", ["other-host", "other-workspace-id"])
    def test_workspace_switch_probes_despite_fresh_verification(self, gateways, switch):
        gateway = gateways()
        seeded = self._record()
        if switch == "other-host":
            previous = gateways()
            real_save_state(self._saved(workspace=previous.url, verified=seeded))
            target = gateway.url
        else:
            real_save_state(self._saved(workspace=gateway.url, verified=seeded, workspace_id="42"))
            target = f"{gateway.url}?w=99"

        state = self._configure(
            target, skip_model_discovery=True, allow_cached_gateway_verification=True
        )

        assert len(gateway.probes()) == 1
        assert state["gateway_verified"]["at"] > seeded["at"]
        assert state["workspace"] == gateway.url
        assert state.get("workspace_id") == ("99" if switch == "other-workspace-id" else None)

    def test_missing_web_search_model_probes_and_discovers(self, gateways):
        gateway = gateways()
        real_save_state(
            self._saved(workspace=gateway.url, verified=self._record(), web_search_model=None)
        )

        state = self._configure(
            gateway.url, skip_model_discovery=True, allow_cached_gateway_verification=True
        )

        assert len(gateway.requests) == 2
        assert state["web_search_model"] == "system.ai.gpt-5"

    @pytest.mark.parametrize("initial_model", [None, "system.ai.gpt-5-mini"])
    def test_full_discovery_saves_search_model_for_warm_launch(self, gateways, initial_model):
        gateway = gateways()
        gateway.queued["listing"] = [
            (
                200,
                {
                    "model_services": [
                        {"name": "model-services/system.ai.claude-opus-4-8"},
                        {"name": "model-services/system.ai.gpt-6-luna"},
                    ]
                },
            )
        ]
        real_save_state(self._saved(workspace=gateway.url, web_search_model=initial_model))

        configured = self._configure(gateway.url, allow_cached_gateway_verification=True)
        assert configured["web_search_model"] == "system.ai.gpt-6-luna"
        gateway.requests.clear()
        warm = self._configure(
            gateway.url, skip_model_discovery=True, allow_cached_gateway_verification=True
        )
        assert gateway.requests == []
        assert warm["web_search_model"] == "system.ai.gpt-6-luna"

    @pytest.mark.parametrize("listing", ["empty", "no-gpt", "failure"])
    def test_full_discovery_without_search_model_preserves_saved(
        self, gateways, monkeypatch, listing
    ):
        gateway = gateways()
        models = (
            [] if listing == "empty" else [{"name": "model-services/system.ai.claude-opus-4-8"}]
        )
        gateway.queued["listing"] = (
            [(500, "unavailable")] * 4
            if listing == "failure"
            else [(200, {"model_services": models})]
        )
        real_get_json = db_mod._http_get_json

        def get_json(url, token, **kwargs):
            if "serving-endpoints:foundation-models" in url:
                return {"endpoints": []}, None
            return real_get_json(url, token, **kwargs)

        monkeypatch.setattr(db_mod, "_http_get_json", get_json)
        real_save_state(self._saved(workspace=gateway.url, web_search_model="system.ai.gpt-5-mini"))
        state = self._configure(gateway.url, allow_cached_gateway_verification=True)
        assert state["web_search_model"] == "system.ai.gpt-5-mini"
        assert state_mod.load_state()["web_search_model"] == "system.ai.gpt-5-mini"

    @pytest.mark.parametrize(
        "probe_pages",
        [[(200, {})], [(200, {"next_page_token": "more"}), (500, "second page unavailable")]],
        ids=["empty", "inconclusive"],
    )
    def test_non_available_probe_clears_the_saved_record(self, gateways, probe_pages):
        gateway = gateways()
        gateway.queued["probe"] = probe_pages
        real_save_state(
            self._saved(
                workspace=gateway.url, verified=self._record(age=3600), user_setting="preserved"
            )
        )

        self._configure(gateway.url, skip_model_discovery=True)

        saved_block = json.loads(state_mod.STATE_PATH.read_text())["workspaces"][gateway.url]
        assert "gateway_verified" not in saved_block
        assert saved_block["user_setting"] == "preserved"

    @pytest.mark.parametrize("switch", [False, True], ids=["same-workspace", "workspace-switch"])
    def test_unreachable_probe_clears_saved_record_and_forces_reprobe(self, gateways, switch):
        gateway = gateways()
        target = gateway.url
        if switch:
            previous = gateways()
            real_save_state(
                self._saved(
                    workspace=previous.url, verified=self._record(), user_setting="preserved"
                )
            )
        else:
            real_save_state(
                self._saved(
                    workspace=gateway.url, verified=self._record(), user_setting="preserved"
                )
            )
        gateway.queued["probe"] = [(404, "model service unavailable")]
        before = json.loads(state_mod.STATE_PATH.read_text())

        with pytest.raises(RuntimeError, match="not enabled"):
            self._configure(target, skip_model_discovery=True)

        after = json.loads(state_mod.STATE_PATH.read_text())
        if switch:
            # The switch itself seeds user_mcp_delivery before the probe runs.
            after.pop("user_mcp_delivery", None)
            assert after == before
            return
        assert "gateway_verified" not in after["workspaces"][gateway.url]
        state = self._configure(
            target, skip_model_discovery=True, allow_cached_gateway_verification=True
        )
        assert len(gateway.probes()) == 2
        assert state["gateway_verified"]["profile"] == "DEFAULT"


class TestWarmClaudeLaunchGatewayVerification:
    """Warm Claude launches reuse saved gateway verification when search discovery is skipped."""

    @staticmethod
    def _setup_launch(gateway, monkeypatch, **state):
        real_save_state(
            {
                "workspace": gateway.url,
                "profile": "DEFAULT",
                "available_tools": ["claude"],
                "claude_models": {"opus": "system.ai.claude-opus-4-8"},
                **state,
            }
        )
        monkeypatch.setattr(cli_mod, "save_state", real_save_state)
        monkeypatch.setattr(cli_mod, "ensure_databricks_auth", lambda *_a, **_k: None)
        monkeypatch.setattr(cli_mod, "get_databricks_token", lambda *_a, **_k: "token")
        monkeypatch.setattr(cli_mod, "ensure_bootstrap_dependencies", lambda *_a, **_k: None)
        monkeypatch.setattr(cli_mod, "_fetch_managed_config", lambda *_a, **_k: (None, False))
        monkeypatch.setattr(cli_mod, "_fetch_budget_recommendation", lambda *_a, **_k: None)
        monkeypatch.setattr(cli_mod, "ensure_provider_state", lambda _tool: cli_mod.load_state())
        monkeypatch.setattr(
            cli_mod,
            "resolve_launch_model",
            lambda _tool, state, *_a, **_k: (state, "system.ai.claude-opus-4-8"),
        )
        monkeypatch.setattr(cli_mod, "configure_tool", lambda _tool, state, *_a, **_k: state)
        monkeypatch.setattr(cli_mod, "launch_agent", MagicMock())

    def test_server_side_search_caches_verification_without_saved_model(
        self, gateways, monkeypatch, tmp_path
    ):
        gateway = gateways()
        self._setup_launch(gateway, monkeypatch, claude_server_side_web_search=True)
        policy = tmp_path / "settings.json"
        policy.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(
            cli_mod.claude_agent, "native_settings_paths", lambda **kwargs: (policy,)
        )
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"default_model": "system.ai.claude-opus-4-8"}}
            }
        }
        monkeypatch.setattr(cli_mod, "_fetch_managed_config", lambda *_a, **_k: (managed, False))
        monkeypatch.setattr(cli_mod, "get_provider_service", lambda *_a, **_k: None)
        monkeypatch.setattr(cli_mod, "_reconcile_managed_mcp_on_launch", lambda *_a, **_k: None)
        monkeypatch.setattr(cli_mod, "refresh_downloaded_skills_on_launch", lambda *_a, **_k: None)

        db_mod.clear_gateway_probe_cache()
        db_mod.clear_model_services_cache()
        first = runner.invoke(app, ["claude"])
        first_state = state_mod.load_state()

        assert first.exit_code == 0, first.output
        assert len(gateway.requests) == 1
        probe = gateway.requests[0]
        assert probe["path"] == _ModelServicesGateway.PATH
        assert "parent" not in probe["query"]
        assert "gateway_verified" in first_state
        assert "web_search_model" not in first_state

        db_mod.clear_gateway_probe_cache()
        db_mod.clear_model_services_cache()
        gateway.requests.clear()
        second = runner.invoke(app, ["claude"])
        second_state = state_mod.load_state()

        assert second.exit_code == 0, second.output
        assert gateway.requests == []
        assert second_state["gateway_verified"] == first_state["gateway_verified"]
        assert "web_search_model" not in second_state

    def test_relayed_launch_keeps_search_model_discovery(self, gateways, monkeypatch, tmp_path):
        gateway = gateways()
        self._setup_launch(gateway, monkeypatch, claude_server_side_web_search=True)
        policy = tmp_path / "settings.json"
        policy.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(
            cli_mod.claude_agent, "native_settings_paths", lambda **kwargs: (policy,)
        )
        monkeypatch.setattr(
            cli_mod, "get_provider_service", lambda *_a, **_k: "main.default.provider"
        )
        monkeypatch.setattr(
            cli_mod,
            "resolve_provider_models",
            lambda *_a, **_k: ({"sonnet": "system.ai.claude-opus-4-8"}, None, True),
        )
        monkeypatch.setattr(cli_mod, "_reconcile_managed_mcp_on_launch", lambda *_a, **_k: None)
        monkeypatch.setattr(cli_mod, "refresh_downloaded_skills_on_launch", lambda *_a, **_k: None)

        db_mod.clear_gateway_probe_cache()
        db_mod.clear_model_services_cache()
        result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        assert len(gateway.probes()) == 1
        assert len(gateway.requests) == 2
        assert state_mod.load_state()["web_search_model"] == "system.ai.gpt-5"

    def test_second_claude_launch_makes_no_gateway_request(self, gateways, monkeypatch):
        gateway = gateways()
        self._setup_launch(gateway, monkeypatch, web_search_model="system.ai.gpt-5")

        first = runner.invoke(app, ["claude"])
        assert first.exit_code == 0, first.output
        assert len(gateway.probes()) == 1
        gateway.requests.clear()

        second = runner.invoke(app, ["claude"])
        assert second.exit_code == 0, second.output
        assert gateway.requests == []


class TestExplicitConfigureGatewayVerification:
    """`ug configure` always probes, even when a fresh record for the workspace exists."""

    def test_configure_command_probes_despite_a_fresh_record(self, gateways, monkeypatch):
        gateway = gateways()
        real_save_state(
            {
                "workspace": gateway.url,
                "profile": "DEFAULT",
                "available_tools": ["claude"],
                "claude_models": {"opus": "system.ai.claude-opus-4-8"},
                "web_search_model": "system.ai.gpt-5",
                "gateway_verified": {
                    "at": time.time(),
                    "profile": "DEFAULT",
                    "auth": "cli",
                    "version": cli_mod.ug_version(),
                },
            }
        )
        monkeypatch.setattr(cli_mod, "save_state", real_save_state)
        monkeypatch.setattr(cli_mod, "ensure_databricks_auth", lambda w, p=None, **kw: None)
        monkeypatch.setattr(cli_mod, "get_databricks_token", lambda w, p: "token")
        monkeypatch.setattr(cli_mod, "run_databricks_login", lambda *a, **k: None)
        monkeypatch.setattr(
            cli_mod,
            "list_profile_entries",
            lambda **k: [{"name": "DEFAULT", "host": gateway.url}],
        )
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda *a, **k: None)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        monkeypatch.setattr(cli_mod, "_configure_optional_setup", lambda *a, **k: None)
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda state, tool: True)
        monkeypatch.setattr(cli_mod, "configure_selected_tools", lambda state, tools, **k: state)
        monkeypatch.setattr(
            cli_mod, "_refresh_configured_policy", lambda state, previous: (None, False)
        )

        result = runner.invoke(
            app,
            ["configure", "--agents", "claude", "--workspace", gateway.url, "--profile", "DEFAULT"],
        )

        assert result.exit_code == 0, result.output
        assert len(gateway.probes()) == 1


class TestConfigureSharedStateCopilotCatalog:
    """Copilot's catalog comes from the same listings as the other agents' models."""

    WS = "https://copilot.databricks.com"

    def _configure(self, monkeypatch, *, listed, saved=None, previous_ws=None, dest_saved=None):
        import ucode.cli as cli_mod
        import ucode.databricks as db_mod

        TestConfigureSharedStateSkipDiscovery._stub(monkeypatch)
        previous = {"workspace": previous_ws or self.WS}
        if saved is not None:
            previous["copilot_catalog"] = saved
        monkeypatch.setattr(cli_mod, "load_state", lambda: dict(previous))
        dest_block = {} if dest_saved is None else {"copilot_catalog": dest_saved}
        monkeypatch.setattr(
            cli_mod, "load_full_state", lambda: {"workspaces": {self.WS: dest_block}}
        )
        if listed is not None:
            db_mod._MODEL_SERVICES_CACHE[(self.WS, "token")] = [
                db_mod.ModelServiceEntry(m) for m in listed
            ]
        reason = None if listed else "HTTP 503 [/x]"
        sonnet = "system.ai.claude-sonnet-4-6"
        monkeypatch.setattr(
            cli_mod,
            "discover_model_services",
            lambda w, t: (
                ({"sonnet": sonnet}, [], [], [], None) if listed else ({}, [], [], [], reason)
            ),
        )
        monkeypatch.setattr(cli_mod, "discover_claude_models", lambda w, t: ({}, reason))
        monkeypatch.setattr(cli_mod, "discover_codex_models", lambda w, t: ([], reason))
        return cli_mod.configure_shared_state(self.WS, tools=["copilot"])

    @pytest.mark.parametrize("view", ["configure", "status"])
    @pytest.mark.parametrize("first_token", ["scoped", "full"])
    def test_copilot_catalog_uses_the_current_credential_listing(
        self, monkeypatch, view, first_token
    ):
        TestConfigureSharedStateSkipDiscovery._stub(monkeypatch)
        monkeypatch.setattr(cli_mod, "load_state", lambda: {})
        monkeypatch.setattr(cli_mod, "load_full_state", lambda: {})
        token = [first_token]
        monkeypatch.setattr(cli_mod, "get_databricks_token", lambda w, p: token[0])
        monkeypatch.setattr(cli_mod, "discover_claude_models", lambda w, t: ({}, None))
        monkeypatch.setattr(cli_mod, "discover_gemini_models", lambda w, t: ([], None))
        monkeypatch.setattr(cli_mod, "discover_codex_models", lambda w, t: ([], None))

        def model_services_page(url, credential):
            if credential == "scoped":
                return None, "HTTP 403 Forbidden: Invalid scope, required scopes: unity-catalog"
            return {"model_services": [{"name": "system.ai.deepseek-v3"}]}, None

        monkeypatch.setattr(db_mod, "_get_model_services_page", model_services_page)
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, credential, **kwargs: (
                {"data": [{"query_name": "system.ai.glm-5-2"}]},
                None,
            ),
        )

        def catalog():
            if view == "configure":
                state = cli_mod.configure_shared_state(self.WS, tools=["copilot"])
            else:
                state, freshness = cli_mod._live_status_model_state(
                    {"workspace": self.WS, "profile": "DEFAULT"}, {"copilot"}
                )
                assert freshness == "live"
            return state["copilot_catalog"]["models"]

        expected = {"scoped": ["system.ai.glm-5-2"], "full": ["system.ai.deepseek-v3"]}
        assert catalog() == expected[first_token]
        token[0] = "full" if first_token == "scoped" else "scoped"
        assert catalog() == expected[token[0]]

    def test_saves_the_classified_catalog(self, monkeypatch):
        state = self._configure(
            monkeypatch,
            listed=["system.ai.claude-sonnet-4-6", "system.ai.gpt-5-4", "system.ai.gemini-3-flash"],
        )

        assert state["copilot_catalog"]["models"] == [
            "system.ai.claude-sonnet-4-6",
            "system.ai.gpt-5-4",
        ]

    def test_saves_the_anthropic_route_catalog_with_its_limits(self, monkeypatch):
        import ucode.cli as cli_mod
        import ucode.databricks as db_mod

        monkeypatch.setattr(
            cli_mod,
            "list_anthropic_model_catalog",
            lambda *_args, **_kwargs: db_mod.AnthropicModelCatalog(
                model_ids=[
                    "system.ai.claude-sonnet-4-6",
                    "anthropic-aigw-481f0baa-system.ai.gpt-6-luna",
                ],
                model_id_to_display_name={},
                model_id_to_limits={
                    "anthropic-aigw-481f0baa-system.ai.gpt-6-luna": (922_000, 128_000)
                },
            ),
        )

        state = self._configure(
            monkeypatch, listed=["system.ai.claude-sonnet-4-6", "system.ai.gpt-5-4"]
        )

        assert state["copilot_catalog"]["models"] == [
            "system.ai.claude-sonnet-4-6",
            "system.ai.gpt-6-luna",
            "system.ai.gpt-5-4",
        ]
        assert state["copilot_catalog"]["limits"] == {"system.ai.gpt-6-luna": [922_000, 128_000]}

    def test_failed_listing_keeps_the_saved_catalog(self, monkeypatch, capsys):
        saved = {"models": ["system.ai.gpt-5-4"], "discovered_at": "2026-10-01T00:00:00+00:00"}

        state = self._configure(monkeypatch, listed=None, saved=saved)

        assert state["copilot_catalog"] == saved
        assert state["_discovery_reasons"]["copilot"] == "HTTP 503 [/x]"
        assert "Copilot model discovery failed (HTTP 503 [/x])" in capsys.readouterr().out

    def test_failed_listing_after_a_workspace_switch_drops_the_other_workspace_catalog(
        self, monkeypatch
    ):
        saved = {"models": ["system.ai.gpt-5-4"], "discovered_at": "2026-10-01T00:00:00+00:00"}

        state = self._configure(
            monkeypatch, listed=None, saved=saved, previous_ws="https://other.databricks.com"
        )

        assert "copilot_catalog" not in state

    def test_failed_listing_after_a_workspace_switch_keeps_that_workspace_catalog(
        self, monkeypatch
    ):
        other = {"models": ["system.ai.gpt-5-4"], "discovered_at": "2026-10-01T00:00:00+00:00"}
        own = {"models": ["system.ai.gpt-5-5"], "discovered_at": "2026-10-02T00:00:00+00:00"}

        state = self._configure(
            monkeypatch,
            listed=None,
            saved=other,
            previous_ws="https://other.databricks.com",
            dest_saved=own,
        )

        assert state["copilot_catalog"] == own


class TestConfigureSharedStateAntigravityListing:
    """Antigravity's non-Gemini models come from the model-services listing."""

    WS = "https://antigravity.databricks.com"
    KEY = "antigravity_listed_models"
    CHAT = "mlflow/v1/chat/completions"
    CLAUDE = "system.ai.claude-opus-5-5"

    def _stub(self, monkeypatch, *, listed, previous=None, dest=None):
        TestConfigureSharedStateSkipDiscovery._stub(monkeypatch)
        monkeypatch.setattr(
            cli_mod, "load_state", lambda: {"workspace": self.WS, **(previous or {})}
        )
        monkeypatch.setattr(
            cli_mod, "load_full_state", lambda: {"workspaces": {self.WS: dest or {}}}
        )
        if listed is not None:
            db_mod._MODEL_SERVICES_CACHE[(self.WS, "token")] = [
                db_mod.ModelServiceEntry(model, (self.CHAT,)) for model in listed
            ]
        gemini = ["system.ai.gemini-3-8-flash"]
        # Rich reads an unescaped `[/x]` as markup and raises.
        reason = "HTTP 500 [/x]" if listed is None else None
        monkeypatch.setattr(
            cli_mod, "discover_model_services", lambda w, t: ({}, [], gemini, [], reason)
        )
        monkeypatch.setattr(cli_mod, "discover_claude_models", lambda w, t: ({}, None))
        monkeypatch.setattr(cli_mod, "discover_codex_models", lambda w, t: ([], None))

    def test_configure_saves_the_listed_models(self, monkeypatch):
        self._stub(monkeypatch, listed=[self.CLAUDE, "system.ai.gemini-3-8-flash"])

        state = cli_mod.configure_shared_state(self.WS, tools=["antigravity"])

        assert state[self.KEY] == {self.CLAUDE: [self.CHAT]}

    @pytest.mark.parametrize("scope", [None, "--user", "--global"])
    def test_configure_modes_save_the_listing_for_a_per_user_agent(self, monkeypatch, scope):
        from ucode import published_agent_config

        self._stub(monkeypatch, listed=[self.CLAUDE])
        monkeypatch.setattr(published_agent_config, "sign_in", lambda *a, **kw: "token")
        monkeypatch.setattr(published_agent_config, "fetch_published", lambda *a, **kw: None)
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda *a, **kw: None)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **kw: True)
        # The policy read would run the `databricks` CLI, which unit-test runners don't have.
        monkeypatch.setattr(cli_mod, "_refresh_configured_policy", lambda *a: (None, False))
        configured = {}

        def configure_selected(state, tools, **kwargs):
            configured.update(dict.fromkeys(tools, state.get(self.KEY)))
            return state

        monkeypatch.setattr(cli_mod, "configure_selected_tools", configure_selected)
        args = ["configure", "--agents", "antigravity", "--workspace", self.WS]

        result = runner.invoke(app, [*args, *([scope] if scope else [])])

        assert result.exit_code == 0, result.output
        # Antigravity has no machine-wide settings, so `--global` leaves it out.
        expected = {} if scope == "--global" else {"antigravity": {self.CLAUDE: [self.CHAT]}}
        assert configured == expected, result.output

    def test_status_shows_the_provider_target_a_launch_starts_on(self):
        state = {
            "gemini_models": ["system.ai.gemini-3-8-flash"],
            "provider_services": {"antigravity": "cat.sch.svc"},
            "antigravity_provider_model": "gemini-3.1-pro-preview",
        }

        assert cli_mod._status_default_model("antigravity", state, []) == "gemini-3.1-pro-preview"

    @pytest.mark.parametrize("provider", [None, "cat.sch.svc"])
    def test_status_lists_only_models_a_launch_accepts(self, provider):
        state = {
            "gemini_models": ["system.ai.gemini-3-8-flash"],
            self.KEY: {self.CLAUDE: [self.CHAT]},
            "provider_services": {"antigravity": provider} if provider else {},
        }

        expected = ["system.ai.gemini-3-8-flash", *([] if provider else [self.CLAUDE])]
        assert cli_mod._status_models("antigravity", state) == expected

    def test_failed_listing_keeps_the_saved_models_and_warns(self, monkeypatch, capsys):
        saved = {self.CLAUDE: [self.CHAT]}
        self._stub(monkeypatch, listed=None, previous={self.KEY: saved})

        state = cli_mod.configure_shared_state(self.WS, tools=["antigravity"])

        assert state[self.KEY] == saved
        assert "Antigravity model discovery failed (HTTP 500 [/x]);" in capsys.readouterr().out

    @pytest.mark.parametrize("own", [None, {"system.ai.glm-5-4": ["mlflow/v1/chat/completions"]}])
    def test_workspace_switch_never_keeps_the_other_workspace_models(self, monkeypatch, own):
        self._stub(
            monkeypatch,
            listed=None,
            previous={
                "workspace": "https://other.databricks.com",
                self.KEY: {self.CLAUDE: [self.CHAT]},
            },
            dest={self.KEY: own} if own else None,
        )

        state = cli_mod.configure_shared_state(self.WS, tools=["antigravity"])

        assert state.get(self.KEY) == own

    def test_live_status_lists_them_and_still_starts_on_gemini(self, monkeypatch):
        self._stub(monkeypatch, listed=[self.CLAUDE])

        state, freshness = cli_mod._live_status_model_state(
            {"workspace": self.WS, "profile": "DEFAULT"}, {"antigravity"}
        )
        models = cli_mod._status_models("antigravity", state)

        assert freshness == "live"
        assert models == ["system.ai.gemini-3-8-flash", self.CLAUDE]
        assert (
            cli_mod._status_default_model("antigravity", state, models)
            == "system.ai.gemini-3-8-flash"
        )


class TestConfigureSharedStateSkipPreflight:
    """With skip_preflight (--skip-preflight), a prior configure is trusted:
    no auth login, token fetch, gateway probe, or model discovery runs — but the
    profile and base URLs are still resolved and state is persisted."""

    WS = "https://cfg.databricks.com"

    @staticmethod
    def _stub(monkeypatch):
        import ucode.cli as cli_mod

        def _boom(name):
            def _f(*a, **k):
                raise AssertionError(f"{name} must not run under skip_preflight")

            return _f

        monkeypatch.setattr(cli_mod, "normalize_workspace_url", lambda w: w)
        # Any network round-trip is a hard failure in this mode.
        monkeypatch.setattr(cli_mod, "ensure_databricks_auth", _boom("ensure_databricks_auth"))
        monkeypatch.setattr(cli_mod, "run_databricks_login", _boom("run_databricks_login"))
        monkeypatch.setattr(cli_mod, "ensure_pat_bearer", _boom("ensure_pat_bearer"))
        monkeypatch.setattr(cli_mod, "get_databricks_token", _boom("get_databricks_token"))
        monkeypatch.setattr(
            cli_mod,
            "probe_unity_gateway_capabilities",
            _boom("probe_unity_gateway_capabilities"),
        )
        monkeypatch.setattr(cli_mod, "discover_model_services", _boom("discover_model_services"))
        monkeypatch.setattr(cli_mod, "_start_in_background", _boom("_start_in_background"))
        monkeypatch.setattr(cli_mod, "discover_codex_models", _boom("discover_codex_models"))
        monkeypatch.setattr(cli_mod, "find_profile_name_for_host", lambda w: "resolved")
        monkeypatch.setattr(cli_mod, "build_shared_base_urls", lambda w: {"codex": "u/codex"})
        saved: list[dict] = []
        monkeypatch.setattr(cli_mod, "save_state", lambda s: saved.append(dict(s)))
        return cli_mod, saved

    def test_skips_auth_gateway_and_discovery_but_persists(self, monkeypatch):
        cli_mod, saved = self._stub(monkeypatch)
        monkeypatch.setattr(
            cli_mod,
            "load_state",
            lambda: {"workspace": self.WS, "codex_models": ["databricks-gpt-5"]},
        )

        state = cli_mod.configure_shared_state(
            self.WS, profile="DEFAULT", tools=["codex"], skip_preflight=True
        )

        # base_urls rebuilt and state saved, but the prior model list is left intact.
        assert state["base_urls"] == {"codex": "u/codex"}
        assert state["codex_models"] == ["databricks-gpt-5"]
        assert saved and saved[-1]["base_urls"] == {"codex": "u/codex"}

    def test_configure_switch_seeds_delivery_for_existing_user(self, monkeypatch):
        cli_mod, _ = self._stub(monkeypatch)
        old = "https://old.databricks.com"
        server = {"name": "old-tool", "url": f"{old}/mcp", "clients": ["claude"]}
        monkeypatch.setattr(
            cli_mod,
            "load_state",
            lambda: {"workspace": old, "managed_mcp_servers": [server]},
        )
        seeded = []
        monkeypatch.setattr(
            cli_mod,
            "seed_user_mcp_delivery",
            lambda workspace, servers: seeded.append((workspace, servers)),
        )

        cli_mod.configure_shared_state(
            self.WS, profile="DEFAULT", tools=["codex"], skip_preflight=True
        )

        assert seeded == [(old, [server])]

    def test_same_workspace_legacy_key_does_not_seed_delivery(self, monkeypatch):
        from ucode.ui import normalize_workspace_url

        cli_mod, _ = self._stub(monkeypatch)
        monkeypatch.setattr(cli_mod, "normalize_workspace_url", normalize_workspace_url)
        server = {"name": "tool", "url": f"{self.WS}/mcp", "clients": ["claude"]}
        monkeypatch.setattr(
            cli_mod,
            "load_state",
            lambda: {"workspace": f"{self.WS}/", "managed_mcp_servers": [server]},
        )
        seeded = []
        monkeypatch.setattr(cli_mod, "seed_user_mcp_delivery", lambda *a: seeded.append(a))

        cli_mod.configure_shared_state(
            self.WS, profile="DEFAULT", tools=["codex"], skip_preflight=True
        )

        assert seeded == []

    def test_resolves_profile_locally_when_missing(self, monkeypatch):
        cli_mod, _ = self._stub(monkeypatch)
        monkeypatch.setattr(cli_mod, "load_state", lambda: {"workspace": self.WS})

        state = cli_mod.configure_shared_state(self.WS, profile=None, skip_preflight=True)

        # find_profile_name_for_host is a local ~/.databrickscfg lookup (no network).
        assert state["profile"] == "resolved"

    def test_shared_host_key_saves_the_workspace_id(self, monkeypatch):
        cli_mod, saved = self._stub(monkeypatch)
        monkeypatch.setattr(cli_mod, "load_state", lambda: {})
        monkeypatch.setattr(cli_mod, "find_profile_name_for_workspace", lambda w, i: f"p-{i}")

        state = cli_mod.configure_shared_state(
            "https://acme.cloud.databricks.com?w=111", profile=None, skip_preflight=True
        )

        assert state["workspace"] == "https://acme.cloud.databricks.com"
        assert state["workspace_id"] == "111"
        assert state["profile"] == "p-111"
        assert saved[-1]["workspace_id"] == "111"

    def test_reconfigure_with_the_bare_host_keeps_the_saved_workspace(self, monkeypatch):
        cli_mod, _ = self._stub(monkeypatch)
        shared = "https://acme.cloud.databricks.com"
        monkeypatch.setattr(
            cli_mod,
            "load_state",
            lambda: {"workspace": shared, "workspace_id": "111", "use_pat": True},
        )
        monkeypatch.setattr(cli_mod, "find_profile_name_for_workspace", lambda w, i: "acme")

        state = cli_mod.configure_shared_state(shared, profile="acme", skip_preflight=True)

        assert state["workspace_id"] == "111"
        assert state["use_pat"] is True

    def test_bare_host_from_another_host_keeps_the_saved_workspace(self, monkeypatch):
        from ucode import state as state_mod

        cli_mod, saved = self._stub(monkeypatch)
        shared = "https://acme.cloud.databricks.com"
        other = "https://other.cloud.databricks.com"
        block = {"workspace_id": "111", "profile": "acme"}
        state_mod.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        state_mod.STATE_PATH.write_text(
            json.dumps(
                {
                    "state_version": state_mod.STATE_VERSION,
                    "current_workspace": other,
                    "workspaces": {
                        f"{shared}?w=111": block,
                        shared: {**block, state_mod.ALIAS_OF_KEY: f"{shared}?w=111"},
                        other: {"profile": "other"},
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(cli_mod, "find_profile_name_for_workspace", lambda w, i: f"p-{i}")

        state = cli_mod.configure_shared_state(shared, profile=None, skip_preflight=True)

        assert state["workspace"] == shared
        assert state["workspace_id"] == "111"
        assert saved[-1]["workspace_id"] == "111"

    def test_switching_workspaces_on_one_host_purges_previous_mcp_entries(self, monkeypatch):
        cli_mod, _ = self._stub(monkeypatch)
        shared = "https://acme.cloud.databricks.com"
        monkeypatch.setattr(
            cli_mod, "load_state", lambda: {"workspace": shared, "workspace_id": "111"}
        )
        monkeypatch.setattr(cli_mod, "find_profile_name_for_workspace", lambda w, i: "acme")
        purges = []
        monkeypatch.setattr(
            cli_mod,
            "purge_cross_workspace_mcp_residue",
            lambda state, workspace, **kwargs: purges.append(kwargs),
        )

        cli_mod.configure_shared_state(f"{shared}?w=222", profile="acme", skip_preflight=True)

        assert purges == [{}]

    def test_explicit_selector_never_falls_back_to_the_saved_workspace(self, monkeypatch):
        import ucode.workspace as workspace_mod

        cli_mod, saved = self._stub(monkeypatch)
        shared = "https://acme.cloud.databricks.com"
        monkeypatch.setattr(
            cli_mod, "load_state", lambda: {"workspace": shared, "workspace_id": "111"}
        )

        def unreachable(host):
            raise workspace_mod.HostUnreachableError(f"{host} did not answer (timed out).")

        monkeypatch.setattr(workspace_mod, "host_type", unreachable)
        with pytest.raises(RuntimeError, match="Could not check"):
            cli_mod.configure_shared_state(f"{shared}/?o=222", profile="acme", skip_preflight=True)
        assert saved == []

    def test_classic_reconfigure_never_gains_a_workspace_id(self, monkeypatch):
        cli_mod, saved = self._stub(monkeypatch)
        monkeypatch.setattr(cli_mod, "load_state", lambda: {"workspace": self.WS})

        state = cli_mod.configure_shared_state(self.WS, profile="DEFAULT", skip_preflight=True)

        assert "workspace_id" not in state
        assert "workspace_id" not in saved[-1]


class TestSkipPreflightFlag:
    """`--skip-preflight` on a launch command threads through _launch_tool to
    configure_shared_state as skip_preflight."""

    LAUNCH_TOOLS = ["codex", "claude", "gemini", "opencode", "copilot", "pi"]

    @staticmethod
    def _patches(cfg):
        return [
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli._auto_configure_tool"),
            patch("ucode.cli.load_state", return_value=MINIMAL_STATE),
            patch("ucode.cli.ensure_provider_state", return_value=MINIMAL_STATE),
            patch("ucode.cli.configure_shared_state", cfg),
            patch("ucode.cli.codex_agent.has_ucode_config", return_value=False),
            patch(
                "ucode.cli.resolve_launch_model",
                return_value=(MINIMAL_STATE, "databricks-claude-sonnet-4"),
            ),
            patch("ucode.cli.configure_tool", return_value=MINIMAL_STATE),
            patch("ucode.cli._fetch_managed_config", return_value=(None, False)),
            patch("ucode.cli.launch_agent"),
        ]

    @pytest.mark.parametrize("tool", LAUNCH_TOOLS)
    def test_flag_sets_skip_preflight_true(self, tool):
        cfg = MagicMock(return_value=MINIMAL_STATE)
        with contextlib.ExitStack() as stack:
            for p in self._patches(cfg):
                stack.enter_context(p)
            result = runner.invoke(app, [tool, "--skip-preflight"])
        assert result.exit_code == 0, result.output
        assert cfg.call_args.kwargs["skip_preflight"] is True

    @pytest.mark.parametrize("tool", ["codex", "gemini"])
    def test_absent_flag_defaults_false(self, tool):
        cfg = MagicMock(return_value=MINIMAL_STATE)
        with contextlib.ExitStack() as stack:
            for p in self._patches(cfg):
                stack.enter_context(p)
            result = runner.invoke(app, [tool])
        assert result.exit_code == 0, result.output
        assert cfg.call_args.kwargs["skip_preflight"] is False


class TestDeniedMachineWorkspaceSwitch:
    INSTALLED = "https://installed.example.com"
    SELECTED = "https://selected.example.com"

    def test_mdm_guidance_replaces_unrecognized_spec_upgrade_hint(self):
        reason = (
            "Your managed configuration has an unrecognized spec_version ('v2'); "
            "update Unity Gateway with `ug upgrade`."
        )
        guidance = cli_mod._mdm_spec_upgrade_guidance(reason)
        assert "Update the provisioning script's `UG_REF`" in guidance
        assert "`ug upgrade`" not in guidance

    def test_incompatible_spec_restores_installed_workspace(self, monkeypatch):
        import ucode.managed_config as mc_mod
        from ucode.managed_config import load_managed_configuration, save_managed_state
        from ucode.state import load_state

        save_managed_state(self.INSTALLED, {"default_agent": "CODING_AGENT_CLAUDE_CODE"})
        cli_mod.set_current_workspace(self.SELECTED)
        monkeypatch.setattr(mc_mod, "get_databricks_token", lambda *_a: "tok")
        reason = "Your managed configuration needs a newer Unity Gateway (spec_version 3)."
        monkeypatch.setattr(mc_mod, "get_managed_config", lambda *_a: (None, reason))

        with pytest.raises(
            mc_mod.ManagedPolicySpecIncompatible,
            match=f"spec_version 3.*Your selection stays on {self.INSTALLED}",
        ):
            cli_mod._refresh_configured_policy({"workspace": self.SELECTED, "profile": None})

        assert load_state().get("workspace") == self.INSTALLED
        assert load_managed_configuration(self.INSTALLED) == {
            "default_agent": "CODING_AGENT_CLAUDE_CODE"
        }

    @pytest.mark.parametrize("other_agent", [False, True])
    def test_incompatible_spec_restores_previous_selection_without_machine_policy(
        self, monkeypatch, other_agent
    ):
        import ucode.managed_config as mc_mod
        from ucode.state import load_state, save_state

        save_state({"workspace": self.INSTALLED, "profile": None})
        cli_mod.set_current_workspace(self.SELECTED)
        monkeypatch.setattr(cli_mod, "managed_state_workspace", lambda: None)
        monkeypatch.setattr(mc_mod, "_machine_policy_installable", lambda: False)
        monkeypatch.setattr(mc_mod, "get_databricks_token", lambda *_a: "tok")
        monkeypatch.setattr(
            mc_mod,
            "get_managed_config",
            lambda *_a: (None, "Unsupported spec_version 3. Run `ug upgrade`."),
        )
        selected = {"workspace": self.SELECTED, "profile": None}

        with pytest.raises(
            mc_mod.ManagedPolicySpecIncompatible,
            match=f"Your selection stays on {self.INSTALLED}",
        ):
            if other_agent:
                cli_mod._read_policy_for_other_agent(selected, self.INSTALLED)
            else:
                cli_mod._refresh_configured_policy(selected, self.INSTALLED)

        assert load_state()["workspace"] == self.INSTALLED

    @pytest.mark.parametrize("mdm", [True, False])
    def test_global_configure_exits_nonzero_on_incompatible_spec(self, monkeypatch, mdm):
        import ucode.managed_config as mc_mod

        state = {"workspace": self.SELECTED, "profile": None}
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda **_kw: None)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *_a, **_kw: True)
        monkeypatch.setattr(cli_mod, "_configure_global_from_agent_config", lambda **kw: None)
        monkeypatch.setattr(cli_mod, "_configure_shared_workspace_states", lambda *a, **k: [state])
        monkeypatch.setattr(mc_mod, "get_databricks_token", lambda *_a: "tok")
        monkeypatch.setattr(
            mc_mod,
            "fetch_managed_coding_agent_configs",
            lambda *_a, **_kw: ([{"spec_version": mc_mod.MAX_SPEC_VERSION + 1}], None),
        )

        configure = MagicMock()
        monkeypatch.setattr(cli_mod, "configure_single_tool", configure)

        args = ["configure", "--global"]
        if mdm:
            args.append("--mdm")
        result = runner.invoke(app, [*args, "--agent", "claude", "--workspace", self.SELECTED])

        assert result.exit_code != 0
        assert "needs a newer Unity Gateway" in _strip_ansi(result.output)
        if mdm:
            assert "Update the provisioning script's `UG_REF`" in _strip_ansi(result.output)
            assert "Run `ug upgrade`" not in _strip_ansi(result.output)
        else:
            assert "Update the provisioning script's `UG_REF`" not in _strip_ansi(result.output)
            assert "Run `ug upgrade`" in _strip_ansi(result.output)
        configure.assert_not_called()

    def test_mdm_published_fetch_gets_installer_ref_guidance(self, monkeypatch):
        import ucode.managed_config as mc_mod
        from ucode import published_agent_config as pub_mod

        state = {"workspace": self.SELECTED, "profile": None}
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda **_kw: None)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *_a, **_kw: True)
        monkeypatch.setattr(cli_mod, "_configure_shared_workspace_states", lambda *a, **k: [state])
        monkeypatch.setattr(mc_mod, "get_databricks_token", lambda *_a: "tok")
        monkeypatch.setattr(
            mc_mod,
            "fetch_managed_coding_agent_configs",
            lambda *_a, **_kw: ([{"spec_version": mc_mod.MAX_SPEC_VERSION + 1}], None),
        )
        monkeypatch.setattr(pub_mod, "sign_in", lambda *_a, **_kw: "tok")
        monkeypatch.setattr(
            pub_mod,
            "fetch_published",
            lambda *_a: (_ for _ in ()).throw(
                pub_mod.ManagedRunError(
                    pub_mod.EXIT_FETCH,
                    "Your managed configuration needs a newer Unity Gateway (spec_version 3). "
                    "Run `ug upgrade`.",
                )
            ),
        )

        result = runner.invoke(
            app,
            ["configure", "--global", "--mdm", "--agent", "claude", "--workspace", self.SELECTED],
        )

        assert result.exit_code != 0
        assert "Update the provisioning script's `UG_REF`" in _strip_ansi(result.output)
        assert "Run `ug upgrade`" not in _strip_ansi(result.output)

    def test_user_configure_other_agent_rejects_newer_spec(self, monkeypatch):
        import ucode.managed_config as mc_mod

        state = {"workspace": self.SELECTED, "profile": None}
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda **_kw: None)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *_a, **_kw: True)
        monkeypatch.setattr(cli_mod, "_configure_shared_workspace_states", lambda *a, **k: [state])
        monkeypatch.setattr(mc_mod, "get_databricks_token", lambda *_a: "tok")
        monkeypatch.setattr(
            mc_mod,
            "fetch_managed_coding_agent_configs",
            lambda *_a, **_kw: ([{"spec_version": mc_mod.MAX_SPEC_VERSION + 1}], None),
        )
        configure = MagicMock()
        monkeypatch.setattr(cli_mod, "configure_single_tool", configure)

        result = runner.invoke(
            app, ["configure", "--user", "--agent", "opencode", "--workspace", self.SELECTED]
        )

        assert result.exit_code != 0
        assert "needs a newer Unity Gateway" in _strip_ansi(result.output)
        configure.assert_not_called()

    @pytest.mark.parametrize("published", [True, False], ids=["replace", "remove"])
    def test_denied_switch_keeps_the_saved_workspace_on_the_installed_one(
        self, monkeypatch, published
    ):
        """Configure saves B first; when it can't replace or remove A's policy, launches stay on A."""
        import ucode.managed_config as mc_mod
        from ucode.managed_config import load_managed_configuration, save_managed_state
        from ucode.state import load_state

        save_managed_state(self.INSTALLED, {"default_agent": "CODING_AGENT_CLAUDE_CODE"})
        cli_mod.set_current_workspace(self.SELECTED)
        monkeypatch.setattr(mc_mod, "get_databricks_token", lambda *_a: "tok")
        raw = {"default_agent": "CODING_AGENT_CODEX"} if published else None
        monkeypatch.setattr(mc_mod, "get_managed_config", lambda *_a: (raw, None))

        def denied(*_a, **_k):
            raise RuntimeError("sudo: a password is required")

        monkeypatch.setattr(mc_mod, "update_workspace_policy", denied)

        with pytest.raises(RuntimeError, match="needs sudo"):
            cli_mod._refresh_configured_policy({"workspace": self.SELECTED, "profile": None})

        assert load_state().get("workspace") == self.INSTALLED
        assert load_managed_configuration(self.INSTALLED) == {
            "default_agent": "CODING_AGENT_CLAUDE_CODE"
        }


class TestUnrelatedConfigureFailure:
    def test_other_errors_leave_the_saved_workspace_alone(self, monkeypatch):
        """Only a denied policy install moves the selection back to the installed workspace."""
        from ucode.managed_config import save_managed_state
        from ucode.state import load_state

        save_managed_state("https://installed.example.com", {"default_agent": "claude"})
        cli_mod.set_current_workspace("https://selected.example.com")

        def boom(*_a, **_k):
            raise RuntimeError("could not write ~/.ucode/refresh_ts.json")

        monkeypatch.setattr(cli_mod, "refresh_managed_config", boom)
        with pytest.raises(RuntimeError, match="refresh_ts"):
            cli_mod._refresh_configured_policy(
                {"workspace": "https://selected.example.com", "profile": None}
            )

        assert load_state().get("workspace") == "https://selected.example.com"


class TestDryRunAdoptsInstalledWorkspace:
    def test_dry_run_launch_state_uses_the_installed_workspace(self):
        """A dry run saves nothing, so the adopted workspace is carried for that run."""
        from ucode.managed_config import save_managed_state

        save_managed_state("https://installed.example.com", {"default_agent": "claude"})
        cli_mod.set_dry_run(True)
        try:
            state = cli_mod._launch_workspace_state(None)
        finally:
            cli_mod.set_dry_run(False)

        assert state["workspace"] == "https://installed.example.com"


class TestPickerOnSharedHosts:
    def test_picked_profile_keeps_its_workspace(self, monkeypatch):
        import ucode.workspace as workspace_mod

        monkeypatch.setattr(workspace_mod, "host_type", lambda host: "unified")
        monkeypatch.setattr(
            cli_mod,
            "prompt_for_workspace",
            lambda desc, profiles: ("https://acme.cloud.databricks.com", "b"),
        )
        monkeypatch.setattr(
            cli_mod,
            "list_profile_entries",
            lambda: [
                {"name": "b", "host": "https://acme.cloud.databricks.com", "workspace_id": "222"}
            ],
        )
        assert cli_mod._prompt_for_configuration() == (
            "https://acme.cloud.databricks.com?w=222",
            "b",
        )

    def test_typed_url_is_resolved(self, monkeypatch):
        import ucode.workspace as workspace_mod

        monkeypatch.setattr(workspace_mod, "host_type", lambda host: "unified")
        monkeypatch.setattr(cli_mod, "list_profile_entries", lambda: [])
        monkeypatch.setattr(
            cli_mod,
            "prompt_for_workspace",
            lambda desc, profiles: ("https://acme.cloud.databricks.com/?o=111", None),
        )
        assert cli_mod._prompt_for_configuration() == (
            "https://acme.cloud.databricks.com?w=111",
            None,
        )

    def test_classic_pick_is_unchanged(self, monkeypatch):
        import ucode.workspace as workspace_mod

        monkeypatch.setattr(workspace_mod, "host_type", lambda host: pytest.fail("probed"))
        monkeypatch.setattr(
            cli_mod,
            "prompt_for_workspace",
            lambda desc, profiles: ("https://first.databricks.com", "p"),
        )
        monkeypatch.setattr(cli_mod, "list_profile_entries", lambda: [{"name": "p"}])
        assert cli_mod._prompt_for_configuration() == ("https://first.databricks.com", "p")

    def test_profiles_are_listed_once(self, monkeypatch):
        import ucode.workspace as workspace_mod

        monkeypatch.setattr(workspace_mod, "host_type", lambda host: "unified")
        entries = [
            {"name": "a", "host": "https://acme.cloud.databricks.com", "workspace_id": "111"},
            {"name": "pat", "host": "https://acme.cloud.databricks.com", "auth_type": "pat"},
        ]
        calls = []
        monkeypatch.setattr(cli_mod, "list_profile_entries", lambda: calls.append(1) or entries)
        offered = []

        def pick(desc, profiles):
            offered.extend(profiles)
            return "https://acme.cloud.databricks.com", "a"

        monkeypatch.setattr(cli_mod, "prompt_for_workspace", pick)
        assert cli_mod._prompt_for_configuration() == (
            "https://acme.cloud.databricks.com?w=111",
            "a",
        )
        assert len(calls) == 1
        assert offered == [("https://acme.cloud.databricks.com", "a")]


class TestLaunchWorkspaceStateOnSharedHosts:
    def test_explicit_same_workspace_does_not_seed_delivery_for_legacy_key(self):
        saved = {"workspace": "https://old.databricks.com/", "managed_mcp_servers": []}
        with (
            patch("ucode.cli.load_state", return_value=saved),
            patch("ucode.cli.resolve_workspace", return_value="https://old.databricks.com"),
            patch("ucode.cli.managed_state_workspace", return_value=None),
            patch("ucode.cli.seed_user_mcp_delivery") as seed,
            patch("ucode.cli.set_current_workspace"),
        ):
            cli_mod._launch_workspace_state("https://old.databricks.com")
        seed.assert_not_called()

    def test_launch_switch_seeds_delivery_for_existing_user(self, monkeypatch):
        import ucode.state as state_mod

        old, new = "https://old.databricks.com", "https://new.databricks.com"
        server = {"name": "old-tool", "url": f"{old}/mcp", "clients": ["claude"]}
        real_save_state({"workspace": old, "managed_mcp_servers": [server]})
        monkeypatch.setattr(cli_mod, "resolve_workspace", lambda value: value)

        cli_mod._launch_workspace_state(new)

        assert state_mod.load_user_mcp_delivery() == (old, [server])

    def test_launch_selector_saves_the_workspace_key(self, monkeypatch):
        import ucode.workspace as workspace_mod

        monkeypatch.setattr(workspace_mod, "host_type", lambda host: "unified")
        state = cli_mod._launch_workspace_state("https://acme.cloud.databricks.com/?w=111")
        assert state["workspace"] == "https://acme.cloud.databricks.com"
        assert state["workspace_id"] == "111"

    def test_launch_with_the_bare_host_keeps_the_saved_workspace(self):
        import ucode.state as state_mod

        shared = "https://acme.cloud.databricks.com"
        block = {"workspace": shared, "workspace_id": "111"}
        state_mod.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        state_mod.STATE_PATH.write_text(
            json.dumps(
                {
                    "state_version": state_mod.STATE_VERSION,
                    "current_workspace": shared,
                    state_mod.CURRENT_WORKSPACE_KEY: f"{shared}?w=111",
                    "workspaces": {
                        f"{shared}?w=111": block,
                        shared: {**block, state_mod.ALIAS_OF_KEY: f"{shared}?w=111"},
                    },
                }
            ),
            encoding="utf-8",
        )
        state = cli_mod._launch_workspace_state(shared)
        assert state["workspace_id"] == "111"
        assert state_mod.load_full_state()[state_mod.CURRENT_WORKSPACE_KEY] == f"{shared}?w=111"

    def test_policy_for_another_workspace_on_the_same_host_refuses_the_launch(self, monkeypatch):
        """A policy installed for one workspace of a shared host doesn't admit its siblings."""
        import ucode.workspace as workspace_mod
        from ucode.managed_config import save_managed_state

        monkeypatch.setattr(workspace_mod, "host_type", lambda host: "unified")
        save_managed_state("https://acme.cloud.databricks.com?w=111", {"default_agent": "claude"})
        with pytest.raises(
            RuntimeError, match="managed for https://acme.cloud.databricks.com\\?w=111"
        ):
            cli_mod._launch_workspace_state("https://acme.cloud.databricks.com/?w=222")


class TestConfigureOtherAgentReadsPolicyOnly:
    @pytest.mark.parametrize(("tool", "forced"), [("opencode", False), ("claude", True)])
    def test_only_claude_and_codex_force_the_policy_read(self, monkeypatch, tool, forced):
        """As on main, other agents only read the policy, so they never prompt for sudo."""
        calls = []
        monkeypatch.setattr(
            cli_mod, "_configure_shared_workspace_states", lambda *a, **k: [dict(MINIMAL_STATE)]
        )
        monkeypatch.setattr(
            cli_mod,
            "refresh_managed_config",
            lambda state, force_refresh=False, **kwargs: (
                calls.append((force_refresh, kwargs.get("fail_on_incompatible_spec")))
                or (None, False)
            ),
        )
        monkeypatch.setattr(cli_mod, "configure_single_tool", lambda tool, state, **k: state)
        monkeypatch.setattr(cli_mod, "_record_unmanaged_configured_agents", lambda s, t: s)
        monkeypatch.setattr(cli_mod, "install_databricks_ai_tools_for_agents", lambda *a, **k: None)
        monkeypatch.setattr(
            "ucode.agents.desktop.setup.configure_claude_desktop", lambda *a, **k: None
        )

        cli_mod._setup_single_agent(
            [("https://example.databricks.com", None)], tool, apply_managed=True
        )

        assert calls == [(forced, True)]


class TestConfigureOtherAgentOnAnotherWorkspacesMachine:
    def test_other_agent_configure_keeps_the_machine_workspace(self, monkeypatch):
        """It can't switch the machine, so it fails early and leaves the selection on A."""
        from ucode.managed_config import save_managed_state
        from ucode.state import load_state

        save_managed_state("https://installed.example.com", {"default_agent": "claude"})
        cli_mod.set_current_workspace("https://selected.example.com")
        monkeypatch.setattr(
            cli_mod,
            "_configure_shared_workspace_states",
            lambda *a, **k: [{**MINIMAL_STATE, "workspace": "https://selected.example.com"}],
        )
        monkeypatch.setattr(
            cli_mod, "configure_single_tool", lambda *a, **k: pytest.fail("must fail before")
        )

        with pytest.raises(RuntimeError, match="managed for https://installed.example.com"):
            cli_mod._setup_single_agent(
                [("https://selected.example.com", None)], "opencode", apply_managed=True
            )

        assert load_state().get("workspace") == "https://installed.example.com"


class TestInstalledMachineWorkspace:
    INSTALLED = "https://installed.example.com"
    SELECTED = "https://selected.example.com"

    # Every agent takes the same `_launch_tool` path, so Claude stands in for the agents next to
    # the bare launch.
    @pytest.mark.parametrize("tool", [None, "claude"])
    @pytest.mark.parametrize("dry_run", [False, True])
    def test_foreign_workspace_flag_fails_before_setup(self, monkeypatch, tool, dry_run):
        from ucode.managed_config import save_managed_state

        cli_mod.set_dry_run(False)
        save_managed_state(self.INSTALLED, {"default_agent": "CODING_AGENT_CLAUDE_CODE"})
        monkeypatch.setattr(
            cli_mod, "load_state", lambda: {**MINIMAL_STATE, "workspace": self.INSTALLED}
        )
        for helper in (
            "set_current_workspace",
            "apply_pat_environment",
            "install_databricks_cli",
            "ensure_bootstrap_dependencies",
            "ensure_provider_state",
            "refresh_managed_config",
            "launch_agent",
        ):
            monkeypatch.setattr(
                cli_mod,
                helper,
                lambda *args, **kwargs: pytest.fail("mismatch must fail before setup"),
            )
        args = [tool] if tool else []
        args += ["--skip-preflight", "--workspace", self.SELECTED]
        if dry_run:
            args = ["--dry-run", *args]
        result = runner.invoke(app, args)
        assert result.exit_code == 1, result.output
        output = " ".join(_strip_ansi(result.output).split())
        assert "the launch was refused" in output
        assert f"Run `ug configure --workspace {self.SELECTED}`" in output
        assert self.INSTALLED in output
        assert self.SELECTED in output
        assert "IT team or an administrator" in output

    def test_stale_saved_workspace_switches_to_installed_and_sets_up_again(self):
        """An admin switched the machine since this user configured: follow it, don't refuse."""
        from ucode.managed_config import save_managed_state
        from ucode.state import load_full_state, load_state

        cli_mod.set_dry_run(False)
        save_managed_state(self.INSTALLED, {"default_agent": "CODING_AGENT_CLAUDE_CODE"})
        real_save_state({"workspace": self.INSTALLED, "available_tools": ["claude"]})
        real_save_state({"workspace": self.SELECTED, "available_tools": ["claude"]})

        state = cli_mod._launch_workspace_state(None)

        assert state["workspace"] == self.INSTALLED
        # Set up again, so the launch rewrites the user's agent settings for this workspace.
        assert "available_tools" not in state
        assert load_state()["workspace"] == self.INSTALLED
        # The other workspace's saved setup is kept, only no longer selected.
        assert load_full_state()["workspaces"][self.SELECTED]["available_tools"] == ["claude"]

    def test_stale_saved_workspace_dry_run_uses_installed_without_saving(self):
        from ucode.managed_config import save_managed_state
        from ucode.state import load_state

        save_managed_state(self.INSTALLED, {"default_agent": "CODING_AGENT_CLAUDE_CODE"})
        real_save_state({"workspace": self.SELECTED, "available_tools": ["claude"]})
        cli_mod.set_dry_run(True)
        try:
            state = cli_mod._launch_workspace_state(None)
        finally:
            cli_mod.set_dry_run(False)

        assert state["workspace"] == self.INSTALLED
        assert "available_tools" not in state
        assert load_state()["workspace"] == self.SELECTED

    def test_bare_launch_without_user_workspace_uses_installed_workspace(self, monkeypatch):
        from ucode.managed_config import save_managed_state

        cli_mod.set_dry_run(False)
        save_managed_state(self.INSTALLED, {"default_agent": "CODING_AGENT_CLAUDE_CODE"})
        state = {}
        selected = []
        refreshed = []
        launched = []
        managed = {"default_agent": "claude", "enabled_agents": {"claude": {}}}

        def select(workspace):
            selected.append(workspace)
            state["workspace"] = workspace

        def refresh(current, **kwargs):
            refreshed.append(current["workspace"])
            return managed, False

        monkeypatch.setattr(cli_mod, "load_state", lambda: state.copy())
        monkeypatch.setattr(cli_mod, "set_current_workspace", select)
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda **kwargs: None)
        monkeypatch.setattr(cli_mod, "apply_pat_environment", lambda *args: None)
        monkeypatch.setattr(cli_mod, "refresh_managed_config", refresh)
        monkeypatch.setattr(cli_mod, "_fetch_budget_recommendation", lambda *args: None)
        monkeypatch.setattr(
            cli_mod, "_launch_tool", lambda tool, ctx, **kwargs: launched.append(tool)
        )
        result = runner.invoke(app, [])
        assert result.exit_code == 0, result.output
        assert selected == refreshed == [self.INSTALLED]
        assert launched == ["claude"]


class TestRejectDisabledAgent:
    """`enabled_agents` is an allowlist: an agent the admin didn't enable would launch unmanaged."""

    @staticmethod
    def _reject(managed, tool):
        import ucode.cli as cli_mod

        cli_mod._reject_disabled_agent(managed, tool)

    def test_raises_naming_the_enabled_agents(self):
        managed = {"enabled_agents": {"claude": {}, "opencode": {}}}
        with pytest.raises(RuntimeError, match="doesn't enable Gemini CLI") as exc:
            self._reject(managed, "gemini")
        assert "Claude Code, OpenCode" in str(exc.value)

    def test_allows_an_enabled_agent(self):
        self._reject({"enabled_agents": {"claude": {}}}, "claude")

    @pytest.mark.parametrize("managed", [None, {}, {"budget_policy": {}}])
    def test_a_config_naming_no_agents_blocks_nothing(self, managed):
        # No managed config, or one that only sets a budget policy, expresses no opinion on agents.
        self._reject(managed, "gemini")


class TestFetchManagedConfig:
    """The launch path's managed-config read, which gates both the allowlist and model discovery."""

    @staticmethod
    def _fetch(state):
        import ucode.cli as cli_mod

        return cli_mod._fetch_managed_config(state)

    def test_fetches_fresh_when_enabled(self, monkeypatch):
        monkeypatch.setattr(
            "ucode.cli.refresh_managed_config",
            lambda state, **kwargs: ({"enabled_agents": {}}, False),
        )
        assert self._fetch({"workspace": "https://w"}) == ({"enabled_agents": {}}, False)

    def test_feature_disabled_returns_none_and_the_flag(self, monkeypatch):
        monkeypatch.setattr(
            "ucode.cli.refresh_managed_config", lambda state, **kwargs: (None, True)
        )
        assert self._fetch({"workspace": "https://w"}) == (None, True)


class TestManagedConfigDecidesDiscoveryFromFreshRead:
    def test_a_removed_model_list_no_longer_skips_discovery(self, monkeypatch):
        """The sweep decision must come from the fetched config, not the cached one.

        An admin who removes a previously published model list leaves a cache that still names
        models. Deciding from that cache would skip discovery for a config that no longer supplies
        models, so the launch would have neither.
        """
        stale_cache = {
            "enabled_agents": {"claude": {"model_config": {"models": {"default_opus_model": "m"}}}}
        }
        fresh = {"enabled_agents": {"claude": {"model_config": {}}}}
        monkeypatch.setattr("ucode.cli.load_managed_state", lambda ws: stale_cache)
        monkeypatch.setattr(
            "ucode.cli.refresh_managed_config", lambda state, **kwargs: (fresh, False)
        )

        state = dict(MINIMAL_STATE)
        with (
            patch("ucode.cli.normalize_tool", return_value="claude"),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.apply_pat_environment"),
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state) as mock_shared,
            patch("ucode.cli.configure_tool", return_value=state),
            patch("ucode.cli.launch_agent"),
        ):
            result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        assert mock_shared.call_args.kwargs["skip_model_discovery"] is False


class TestBareUcode:
    """Bare `ucode` launches the managed default agent, or explains why it can't."""

    MANAGED = {"default_agent": "claude", "enabled_agents": {"claude": {}, "opencode": {}}}

    @staticmethod
    def _run(
        monkeypatch,
        *,
        managed,
        args=None,
        cached=None,
        coding_agent_config_feature_disabled=False,
    ):
        launched: list[tuple] = []
        monkeypatch.setattr("ucode.cli.install_databricks_cli", lambda *a, **k: None)
        monkeypatch.setattr("ucode.cli.apply_pat_environment", lambda *a, **k: None)
        monkeypatch.setattr("ucode.cli.load_state", lambda: {"workspace": "https://w"})

        if coding_agent_config_feature_disabled:
            monkeypatch.setattr(
                "ucode.cli.refresh_managed_config", lambda state, **kwargs: (None, True)
            )
        else:
            monkeypatch.setattr(
                "ucode.cli.refresh_managed_config", lambda state, **kwargs: (managed, False)
            )

        monkeypatch.setattr("ucode.cli.load_managed_state", lambda ws: cached)
        monkeypatch.setattr(
            "ucode.cli._launch_tool",
            lambda tool, ctx, **kw: launched.append((tool, kw)),
        )
        result = runner.invoke(app, args or [])
        return result, launched

    def test_launches_the_managed_default_agent(self, monkeypatch):
        result, launched = self._run(monkeypatch, managed=self.MANAGED)
        assert result.exit_code == 0, result.output
        assert launched and launched[0][0] == "claude"
        assert "paved" not in result.output  # no policy set in this config
        assert "Claude Code" in result.output

    def test_bare_launch_skips_recommendation_without_smart_defaults(self, monkeypatch):
        monkeypatch.setattr("ucode.cli.get_databricks_token", lambda *args: "token")
        monkeypatch.setattr(
            "ucode.cli.get_model_recommendation",
            lambda *args: pytest.fail("recommendModel must not run without smart defaults"),
        )
        result, launched = self._run(monkeypatch, managed=self.MANAGED)
        assert result.exit_code == 0, result.output
        assert launched[0][0] == "claude"
        assert launched[0][1]["recommendation"] is None

    def test_falls_back_to_the_first_enabled_agent(self, monkeypatch):
        managed = {"enabled_agents": {"opencode": {}}}
        result, launched = self._run(monkeypatch, managed=managed)
        assert result.exit_code == 0, result.output
        assert launched[0][0] == "opencode"

    def test_launch_banner_is_abridged_not_the_full_box(self, monkeypatch):
        managed = {
            "default_agent": "claude",
            "enabled_agents": {"claude": {"model_config": {"default_model": "system.ai.opus"}}},
            "mcp_servers": [{"name": "system.ai.slack", "type": "mcp-service"}],
            "skills": {"names": ["main.default.my_skill"]},
        }
        result, _ = self._run(monkeypatch, managed=managed)
        assert result.exit_code == 0, result.output
        # One-line banner: the agent it launches, and the model.
        assert "launching Claude Code as the default agent" in result.output
        assert "system.ai.opus" in result.output
        # The full box's per-config enumeration is left to `ucode status`.
        assert "Coding Agents:" not in result.output
        assert "system.ai.slack" not in result.output
        assert "main.default.my_skill" not in result.output

    def test_launch_banner_omits_default_agent_when_a_tier_overrides(self, monkeypatch):
        # A budget tier can launch a different agent than the config's default; the banner must not
        # then call it "the default agent" (the tier note in _launch_tool explains the swap).
        managed = {"default_agent": "claude", "enabled_agents": {"claude": {}, "opencode": {}}}
        monkeypatch.setattr(
            "ucode.cli._fetch_budget_recommendation", lambda state, m: {"agent": "opencode"}
        )
        result, launched = self._run(monkeypatch, managed=managed)
        assert result.exit_code == 0, result.output
        assert launched[0][0] == "opencode"
        assert "launching OpenCode" in result.output
        assert "as the default agent" not in result.output

    def test_no_config_points_the_dev_at_configure(self, monkeypatch):
        # With no managed config a developer can still set up locally, so the guidance points at
        # `ug configure` (not the removed authoring commands).
        result, launched = self._run(monkeypatch, managed=None)
        assert result.exit_code == 0, result.output
        assert launched == []
        flat = " ".join(result.output.split())
        assert "ug configure" in flat
        assert "ug setup" not in flat
        assert "ug publish" not in flat

    def test_feature_disabled_guides_without_managed_mention(self, monkeypatch):
        result, launched = self._run(
            monkeypatch, managed=None, coding_agent_config_feature_disabled=True
        )
        assert result.exit_code == 0, result.output
        assert launched == []
        assert "ug configure" in result.output
        assert "managed" not in result.output.lower()

    def test_dry_run_uses_the_cache_and_does_not_fetch(self, monkeypatch):
        monkeypatch.setattr("ucode.cli.install_databricks_cli", lambda *a, **k: None)
        monkeypatch.setattr("ucode.cli.apply_pat_environment", lambda *a, **k: None)
        monkeypatch.setattr("ucode.cli.load_state", lambda: {"workspace": "https://w"})
        monkeypatch.setattr(
            "ucode.cli.refresh_managed_config",
            lambda state: pytest.fail("--dry-run must not fetch"),
        )
        monkeypatch.setattr("ucode.cli.load_managed_state", lambda ws: self.MANAGED)
        launched: list[tuple] = []
        monkeypatch.setattr(
            "ucode.cli._launch_tool", lambda tool, ctx, **kw: launched.append((tool, kw))
        )
        result = runner.invoke(app, ["--dry-run"])
        assert result.exit_code == 0, result.output
        # The config bare `ucode` already read is handed down, so the launch path does not refetch.
        assert launched[0][1]["managed"] == self.MANAGED

    def test_dry_run_with_no_cached_config_does_not_crash(self, monkeypatch):
        # --dry-run doesn't fetch, so the feature-disabled flag is never assigned by the fetch path.
        # With no cached config it must still be well-defined (defaults False) rather than raising
        # UnboundLocalError when the guidance check reads it.
        monkeypatch.setattr("ucode.cli.install_databricks_cli", lambda *a, **k: None)
        monkeypatch.setattr("ucode.cli.apply_pat_environment", lambda *a, **k: None)
        monkeypatch.setattr("ucode.cli.load_state", lambda: {"workspace": "https://w"})
        monkeypatch.setattr(
            "ucode.cli.refresh_managed_config",
            lambda state: pytest.fail("--dry-run must not fetch"),
        )
        monkeypatch.setattr("ucode.cli.load_managed_state", lambda ws: None)
        monkeypatch.setattr(
            "ucode.cli._launch_tool",
            lambda *a, **k: pytest.fail("nothing to launch without a config"),
        )
        result = runner.invoke(app, ["--dry-run"])
        assert result.exit_code == 0, result.output

    def test_skip_preflight_still_resolves_an_agent_from_the_managed_config(self, monkeypatch):
        # --skip-preflight is now only about auth/gateway re-validation, decoupled from managed
        # config, so bare `ucode --skip-preflight` still fetches the config and picks its agent.
        monkeypatch.setattr("ucode.cli.install_databricks_cli", lambda *a, **k: None)
        monkeypatch.setattr("ucode.cli.apply_pat_environment", lambda *a, **k: None)
        monkeypatch.setattr("ucode.cli.load_state", lambda: {"workspace": "https://w"})
        managed = {
            "default_agent": "claude",
            "enabled_agents": {"claude": {"model_config": {"default_model": "m"}}},
        }
        monkeypatch.setattr(
            "ucode.cli.refresh_managed_config", lambda state, **kwargs: (managed, False)
        )
        monkeypatch.setattr("ucode.cli._fetch_budget_recommendation", lambda state, m: None)
        monkeypatch.setattr("ucode.cli._print_managed_summary", lambda *a, **k: None)
        seen: dict = {}
        monkeypatch.setattr(
            "ucode.cli._launch_tool",
            lambda tool, ctx, **kw: seen.update({"tool": tool, **kw}),
        )
        result = runner.invoke(app, ["--skip-preflight"])
        assert result.exit_code == 0, result.output
        assert seen["tool"] == "claude"
        assert seen["skip_preflight"] is True

    def test_subcommands_still_work(self, monkeypatch):
        # The callback runs for every invocation, so it must not intercept `ucode status`.
        monkeypatch.setattr(
            "ucode.cli.refresh_managed_config",
            lambda state: pytest.fail("the callback must not run for a subcommand"),
        )
        monkeypatch.setattr("ucode.cli.load_state", lambda: {"workspace": "https://w"})
        result = runner.invoke(app, ["status"])
        assert result.exit_code == 0, result.output


class TestBudgetRecommendationAtLaunch:
    """The budget read informs the launch; it never blocks it."""

    SMART_DEFAULTS = {
        "smart_defaults": {
            "budget_id": "c6563b45-df9a-4b19-afb2-d42dc2b52576",
            "tiers": [
                {
                    "spending_percentage": 0.8,
                    "recommended_agent": "claude",
                    "recommended_model": "system.ai.claude-sonnet-4-6",
                }
            ],
        }
    }

    @staticmethod
    def _launch(monkeypatch, *, tool="claude", managed, recommendation=None, reason=None):
        state = dict(MINIMAL_STATE)
        calls: list[str] = []

        def fake_recommendation(workspace, token):
            calls.append(workspace)
            return recommendation, reason

        monkeypatch.setattr("ucode.cli.get_model_recommendation", fake_recommendation)
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.refresh_managed_config", return_value=(managed, False)),
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.apply_pat_environment"),
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch("ucode.cli.configure_tool", return_value=state) as cfg,
            patch("ucode.cli.get_databricks_token", return_value="tok"),
            patch("ucode.cli._fetch_managed_config", return_value=(managed, False)),
            patch("ucode.cli.launch_agent"),
        ):
            result = runner.invoke(app, [tool] if tool else [])
        return result, calls, cfg

    @pytest.mark.parametrize("tool", [None, "claude"])
    @pytest.mark.parametrize(
        ("reason", "warnings"), [(None, 0), ("HTTP 404 Not Found", 0), ("timed out [/x]", 1)]
    )
    def test_no_recommendation_is_read_once_per_launch(self, monkeypatch, tool, reason, warnings):
        managed = {
            "default_agent": "claude",
            "enabled_agents": {
                "claude": {"model_config": {"default_model": "system.ai.claude-opus-4-8"}}
            },
            **self.SMART_DEFAULTS,
        }
        result, calls, cfg = self._launch(monkeypatch, tool=tool, managed=managed, reason=reason)
        assert result.exit_code == 0, result.output
        assert calls == [MINIMAL_STATE["workspace"]]
        assert cfg.call_args.args[0] == "claude"
        assert cfg.call_args.args[2] == "system.ai.claude-opus-4-8"
        assert result.output.count("Could not check your budget") == warnings

    def test_budget_check_fetches_with_the_launch_profile(self, tmp_path, monkeypatch):
        # A `--client-id` configure leaves the machine's credentials only in the custom-OAuth
        # profile, so the budget read must authenticate with it, never the default one.
        log = install_profile_token_cli(monkeypatch, tmp_path, CUSTOM_OAUTH_PROFILE)
        # The file's autouse stub keeps launches off real auth; this test drives the real fetch.
        monkeypatch.setattr(cli_mod, "get_databricks_token", db_mod.get_databricks_token)
        tokens = []

        def recommendation(workspace, token):
            tokens.append(token)
            return {"agent": "claude"}, None

        monkeypatch.setattr(cli_mod, "get_model_recommendation", recommendation)

        result = cli_mod._fetch_budget_recommendation(
            custom_oauth_launch_state(MINIMAL_STATE["workspace"]),
            {"smart_defaults": {"tiers": [{"recommended_agent": "claude"}]}},
        )

        assert result == {"agent": "claude"}
        assert tokens == ["custom-token"]
        assert log.read_text().splitlines() == [
            "auth token --host https://example.databricks.com "
            f"--profile {CUSTOM_OAUTH_PROFILE} --output json"
        ]

    def test_bare_launch_reuses_recommended_agent_and_model(self, monkeypatch):
        """The new checked flag must preserve an existing successful agent/model override."""
        managed = {
            "default_agent": "claude",
            "enabled_agents": {"claude": {}, "codex": {}},
            **self.SMART_DEFAULTS,
        }
        result, calls, cfg = self._launch(
            monkeypatch,
            tool=None,
            managed=managed,
            recommendation={"agent": "codex", "model": "system.ai.gpt-5-2"},
        )
        assert result.exit_code == 0, result.output
        assert calls == [MINIMAL_STATE["workspace"]]
        assert cfg.call_args.args[0] == "codex"
        assert cfg.call_args.args[2] == "system.ai.gpt-5-2"

    def test_not_checked_without_a_managed_config(self, monkeypatch):
        result, calls, _ = self._launch(monkeypatch, managed=None)
        assert result.exit_code == 0, result.output
        assert calls == []

    @pytest.mark.parametrize(
        "managed",
        [
            {"enabled_agents": {"claude": {}}},
            {
                "enabled_agents": {"claude": {}},
                "smart_defaults": {"budget_id": "c6563b45-df9a-4b19-afb2-d42dc2b52576"},
            },
            {"enabled_agents": {"claude": {}}, "smart_defaults": {"tiers": []}},
        ],
    )
    def test_not_checked_without_smart_defaults(self, monkeypatch, managed):
        result, calls, _ = self._launch(monkeypatch, managed=managed)
        assert result.exit_code == 0, result.output
        assert calls == []

    def test_wire_smart_defaults_reach_recommendation(self, monkeypatch):
        raw = {
            "enabled_agents": [
                {"agent": "CODING_AGENT_CLAUDE_CODE", "config": {}},
            ],
            "smart_defaults": {
                "tiers": [
                    {
                        "spending_percentage": 0.8,
                        "recommended_agent": "CODING_AGENT_CLAUDE_CODE",
                        "recommended_model": "system.ai.claude-sonnet-4-6",
                    }
                ]
            },
        }
        managed = normalize_managed_config(raw)
        assert "smart_defaults" in managed
        result, calls, _ = self._launch(monkeypatch, managed=managed)
        assert result.exit_code == 0, result.output
        assert calls == [MINIMAL_STATE["workspace"]]

    def test_the_recommended_agent_gets_the_recommended_model(self, monkeypatch):
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"default_model": "system.ai.claude-opus-4-8"}}
            },
            **self.SMART_DEFAULTS,
        }
        _result, _calls, cfg = self._launch(
            monkeypatch,
            managed=managed,
            recommendation={"agent": "claude", "model": "system.ai.claude-haiku-4-5"},
        )
        assert cfg.call_args.args[2] == "system.ai.claude-haiku-4-5"

    def test_budget_pick_is_launch_only_and_managed_inputs_match_configure(self):
        managed = {
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "default_model": "system.ai.claude-opus-4-8",
                        "default_models_by_model_family": {
                            "default_opus_model": "system.ai.claude-opus-4-8"
                        },
                    }
                }
            },
            **self.SMART_DEFAULTS,
        }
        recommendation = {"agent": "claude", "model": "system.ai.claude-haiku-4-5"}
        with _launch_policy_patches(managed, recommendation=recommendation) as calls:
            result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        expected = cli_mod.claude_agent.managed_model_inputs(calls["state"], managed)
        kwargs = calls["configure"].call_args.kwargs
        # What the launch writes is what `ug configure` writes: the admin default, not the pick.
        assert kwargs["route_root_model"] == "system.ai.claude-opus-4-8"
        assert kwargs["coding_agent_config_defaults"] == expected.coding_agent_config_defaults
        assert kwargs["picker_catalog"] == expected.picker_catalog
        options = calls["launch"].call_args.kwargs["options"]
        assert options.launch_model == "system.ai.claude-haiku-4-5"
        assert options.user_pinned_model is None

    def test_budget_pick_equal_to_default_needs_no_launch_model(self):
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"default_model": "system.ai.claude-opus-4-8"}}
            },
            **self.SMART_DEFAULTS,
        }
        recommendation = {"agent": "claude", "model": "system.ai.claude-opus-4-8"}
        with _launch_policy_patches(managed, recommendation=recommendation) as calls:
            result = runner.invoke(app, ["claude"])
        assert result.exit_code == 0, result.output
        assert calls["launch"].call_args.kwargs["options"].launch_model is None

    def test_budget_pick_starts_on_its_picker_row(self):
        """A pick matching a `[1m]` family row starts on that row, so Claude adds no duplicate."""
        managed = {
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "default_model": "system.ai.claude-opus-4-8",
                        "default_models_by_model_family": {
                            "default_opus_model": "system.ai.claude-opus-4-8",
                            "default_sonnet_model": "system.ai.claude-sonnet-4-6",
                        },
                    }
                }
            },
            **self.SMART_DEFAULTS,
        }
        recommendation = {"agent": "claude", "model": "system.ai.claude-sonnet-4-6"}
        with _launch_policy_patches(managed, recommendation=recommendation) as calls:
            result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        picker = calls["configure"].call_args.kwargs["picker_catalog"]
        assert "system.ai.claude-sonnet-4-6[1m]" in picker.model_ids
        options = calls["launch"].call_args.kwargs["options"]
        assert options.launch_model == "system.ai.claude-sonnet-4-6[1m]"

    def test_passes_configured_claude_defaults_to_writer(self, monkeypatch):
        managed = {
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "default_models_by_model_family": {
                            "default_sonnet_model": "system.ai.claude-sonnet-4-6",
                        }
                    }
                }
            }
        }

        result, _calls, cfg = self._launch(monkeypatch, managed=managed)

        assert result.exit_code == 0, result.output
        assert cfg.call_args.kwargs["coding_agent_config_defaults"] == {
            "sonnet": "system.ai.claude-sonnet-4-6"
        }

    def test_another_agent_keeps_its_own_model_and_is_told_why(self, monkeypatch):
        # A tier's model belongs to the tier's agent; pinning it on claude would land a Kimi id in
        # ANTHROPIC_MODEL, which the Anthropic-dialect endpoint cannot serve.
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"default_model": "system.ai.claude-opus-4-8"}},
                "opencode": {},
            },
            **self.SMART_DEFAULTS,
        }
        result, _calls, cfg = self._launch(
            monkeypatch,
            managed=managed,
            recommendation={
                "agent": "opencode",
                "model": "system.ai.kimi-k2-7-code",
                "current_spend": 412.5,
                "effective_threshold": 500.0,
            },
        )
        assert result.exit_code == 0, result.output
        assert cfg.call_args.args[2] == "system.ai.claude-opus-4-8"
        assert "recommends OpenCode" in result.output

    def test_a_failed_read_does_not_block_the_launch(self, monkeypatch):
        result, _calls, _cfg = self._launch(
            monkeypatch,
            managed={"enabled_agents": {"claude": {}}, **self.SMART_DEFAULTS},
            recommendation=None,
            reason="HTTP 500",
        )
        assert result.exit_code == 0, result.output
        assert "Could not check your budget" in result.output

    def test_a_404_is_silently_ignored(self, monkeypatch):
        result, _calls, _cfg = self._launch(
            monkeypatch,
            managed={"enabled_agents": {"claude": {}}, **self.SMART_DEFAULTS},
            recommendation=None,
            reason=(
                'HTTP 404 Not Found: {"error_code":"FEATURE_DISABLED",'
                '"message":"Coding agent config recommendation is not enabled."}'
            ),
        )
        assert result.exit_code == 0, result.output
        assert "Could not check your budget" not in result.output
        assert "FEATURE_DISABLED" not in result.output

    def test_a_token_failure_does_not_block_the_launch(self, monkeypatch):
        # Auth can lapse between the config refresh and the budget check.
        state = dict(MINIMAL_STATE)
        monkeypatch.setattr("ucode.cli.get_model_recommendation", lambda ws, tok: (None, None))
        with (
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.apply_pat_environment"),
            patch("ucode.cli.ensure_bootstrap_dependencies"),
            patch("ucode.cli.ensure_provider_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state),
            patch("ucode.cli.configure_tool", return_value=state),
            patch("ucode.cli.get_databricks_token", side_effect=RuntimeError("token expired")),
            patch(
                "ucode.cli._fetch_managed_config",
                return_value=(
                    {"enabled_agents": {"claude": {}}, **self.SMART_DEFAULTS},
                    False,
                ),
            ),
            patch("ucode.cli.launch_agent"),
        ):
            result = runner.invoke(app, ["claude"])
        assert result.exit_code == 0, result.output
        assert "Could not check your budget" in result.output

    def test_shows_the_budget_bar(self, monkeypatch):
        result, _calls, _cfg = self._launch(
            monkeypatch,
            managed={"enabled_agents": {"claude": {}}, **self.SMART_DEFAULTS},
            recommendation={
                "agent": "claude",
                "model": "m",
                "current_spend": 412.5,
                "effective_threshold": 500.0,
            },
        )
        assert result.exit_code == 0, result.output
        assert "83% used" in result.output
        assert "█" in result.output


class TestMcpProxyCmdForwardsUsePat:
    """`ucode mcp-proxy` forwards the PAT choice to `serve`, which owns the
    actual PAT resolution. Behavior of that resolution lives in test_mcp_proxy."""

    def _invoke(self, monkeypatch, *, flag, state):
        captured: dict = {}
        monkeypatch.setattr("ucode.mcp_proxy_runtime.load_proxy_state", lambda **_: state)
        monkeypatch.setattr(
            "ucode.mcp_proxy_runtime.serve",
            lambda *a, **kw: captured.update(args=a, kwargs=kw),
        )
        args = ["mcp-proxy", "--url", "https://x/mcp", "--host", "https://x"]
        if flag:
            args.append("--use-pat")
        result = runner.invoke(app, args)
        return result, captured

    def test_flag_forwards_use_pat_true(self, monkeypatch):
        result, captured = self._invoke(
            monkeypatch, flag=True, state={"workspace": "https://x", "profile": "p"}
        )
        assert result.exit_code == 0, result.output
        assert captured["kwargs"]["use_pat"] is True

    def test_saved_use_pat_state_forwards_true(self, monkeypatch):
        # A workspace configured with --use-pat persists use_pat=True; the proxy
        # honors it without the flag being repeated.
        result, captured = self._invoke(
            monkeypatch, flag=False, state={"workspace": "https://x", "use_pat": True}
        )
        assert result.exit_code == 0, result.output
        assert captured["kwargs"]["use_pat"] is True

    def test_no_flag_and_no_state_forwards_false(self, monkeypatch):
        result, captured = self._invoke(monkeypatch, flag=False, state={"workspace": "https://x"})
        assert result.exit_code == 0, result.output
        assert captured["kwargs"]["use_pat"] is False


class TestForcedLoginWithExternalBearer:
    """`configure --workspace` forces `databricks auth login`, which cannot help
    when a bearer (or a command that mints one) is supplied from outside: the
    login is interactive, and `get_databricks_token` returns before it would ever
    reach the OAuth path. A sandbox whose credential comes from a broker would
    otherwise hang on a browser prompt it can never satisfy."""

    _SENTINEL = "stop-after-auth"

    def _run(self, monkeypatch) -> list:
        """Drive configure_shared_state's auth branch, stopping right after it."""
        calls: list = []
        monkeypatch.setattr(
            cli_mod, "run_databricks_login", lambda ws, profile=None: calls.append(ws)
        )
        monkeypatch.setattr(cli_mod, "ensure_databricks_auth", lambda *a, **k: None)
        monkeypatch.setattr(cli_mod, "find_profile_name_for_host", lambda ws: None)

        def stop(*_a, **_k):
            raise RuntimeError(self._SENTINEL)

        monkeypatch.setattr(cli_mod, "get_databricks_token", stop)
        with pytest.raises(RuntimeError, match=self._SENTINEL):
            cli_mod.configure_shared_state("https://ws.cloud.databricks.com", force_login=True)
        return calls

    def test_bearer_command_skips_the_interactive_login(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_BEARER_COMMAND", "/opt/broker/mint.sh")
        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)

        assert self._run(monkeypatch) == []

    def test_static_bearer_skips_the_interactive_login(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_BEARER", "ci-bearer")
        monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)

        assert self._run(monkeypatch) == []

    def test_still_logs_in_when_nothing_external_is_set(self, monkeypatch):
        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)

        assert self._run(monkeypatch) == ["https://ws.cloud.databricks.com"]


# The configure modes a launch can follow. `ug configure` with no flag writes both machine-wide and
# per-user settings, `--global` writes machine-wide settings only, and `--user` writes per-user only.
CONFIGURE_MODES = {
    "bare": ("global", False),
    "global": ("global", True),
    "user": ("user", False),
}


def _follow_configure_mode(monkeypatch, mode: str) -> None:
    scope, machine_wide_only = CONFIGURE_MODES[mode]
    monkeypatch.setattr(managed_files, "_config_scope", scope)
    monkeypatch.setattr(managed_files, "_machine_wide_only", machine_wide_only)


class TestChildStdoutLaunch:
    """Claude print mode and Codex exec/app-server reserve stdout for the child."""

    @pytest.fixture(autouse=True)
    def preserve_runner_stdout(self, monkeypatch):
        """Keep CliRunner's temporary stdout alive when ug rebinds sys.stdout."""
        original_isolation = runner.isolation

        @contextlib.contextmanager
        def isolation(*args, **kwargs):
            with original_isolation(*args, **kwargs) as streams:
                with contextlib.redirect_stdout(sys.stdout):
                    yield streams

        monkeypatch.setattr(runner, "isolation", isolation)

    @pytest.mark.parametrize(
        "preset,installed,managed_enabled",
        [
            (smart_routing_config.SUBAGENT_AUTO_V0, "0.179.0", False),
            (smart_routing_config.SUBAGENT_AUTO_V0, "0.179.0", True),
            (smart_routing_config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0, "0.179.0", False),
            (smart_routing_config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0, "0.179.0", True),
            (None, "0.179.0", False),
            (smart_routing_config.SUBAGENT_ORCH_V0, "0.170.0", False),
            (smart_routing_config.SUBAGENT_ORCH_V0, "0.170.0", True),
        ],
    )
    @pytest.mark.parametrize(
        "args", [["exec", "--json", "-"], ["exec", "resume", "--last", "next"]]
    )
    def test_unavailable_exec_routing_warns_and_preserves_native_io(
        self, monkeypatch, tmp_path, capfd, preset, installed, managed_enabled, args
    ):
        codex = cli_mod.codex_agent
        if preset is None:
            monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        else:
            monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", preset)
        managed = {"enabled_agents": {"codex": {"smart_routing_enabled": managed_enabled}}}
        profile = tmp_path / "ucode.config.toml"
        profile.write_text('model_provider = "Databricks"\n')
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile)
        monkeypatch.setattr(codex, "agent_version", lambda *a, **kw: installed)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: None)
        monkeypatch.setattr(codex, "_launch_token", lambda *a: "synthetic-token")
        monkeypatch.setattr(
            codex, "use_model_service_relay", lambda *a, **kw: codex.LaunchAuth(False, False, None)
        )
        monkeypatch.setattr(
            agents, "ensure_minimum_version", lambda *a, **kw: pytest.fail("upgrade prompt")
        )
        monkeypatch.setattr(
            codex, "_launch_smart_routing", lambda *a, **kw: pytest.fail("routed fallback")
        )
        child_output = b'{"type":"native-result"}\n'

        def native(argv):
            assert argv[-len(args) :] == args
            assert sys.stdin.read() == "piped prompt\n"
            assert not cli_mod.smart_routing_v2.smart_routing_enabled(
                None, default=False, agent="codex"
            )
            assert not any("hooks." in a or "smart_router_recipe_name" in a for a in argv)
            os.write(1, child_output)
            raise SystemExit(7)

        monkeypatch.setattr(codex, "exec_or_spawn", native)
        launch_agent = cli_mod.launch_agent
        with _launch_policy_patches(managed) as calls:
            calls["launch"].side_effect = launch_agent
            result = runner.invoke(app, ["codex", "--", *args], input="piped prompt\n")
        captured = capfd.readouterr()
        assert result.exit_code == 7, result.output
        assert captured.out == child_output.decode()
        assert result.stdout == ""
        assert "without smart routing" in " ".join(_strip_ansi(result.stderr).split())

    def test_managed_exec_default_overrides_legacy_first_prompt_flag(self, monkeypatch):
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        managed = {"enabled_agents": {"codex": {"smart_routing_enabled": True}}}
        monkeypatch.setattr(cli_mod.codex_agent, "minimum_version_error", lambda **kw: None)
        with _launch_policy_patches(managed) as calls:
            result = runner.invoke(app, ["codex", "--", "exec", "--json", "task"])
        assert result.exit_code == 0, result.output
        assert calls["launch"].call_args.kwargs["options"].launch_smart_routing

    @pytest.mark.parametrize("separator", [[], ["--"]], ids=["direct", "separator"])
    @pytest.mark.parametrize(
        ("tool", "tool_args", "display"),
        [
            ("claude", ["-p", "say hello", "--output-format", "json"], "Claude Code"),
            ("copilot", ["-p", "say hello", "--output-format", "json"], "GitHub Copilot CLI"),
            ("copilot", ["--prompt=say hello"], "GitHub Copilot CLI"),
            (
                "claude",
                ["--output-format", "stream-json", "--verbose", "--print", "say hello"],
                "Claude Code",
            ),
            ("codex", ["app-server", "--listen", "stdio://"], "Codex"),
            ("codex", ["exec", "say hello"], "Codex"),
            ("codex", ["exec", "--json", "say hello"], "Codex"),
            ("codex", ["e", "say hello"], "Codex"),
            ("codex", ["e", "--json", "say hello"], "Codex"),
            ("codex", ["--model", "exec"], "Codex"),
            ("codex", ["--cd", "app-server"], "Codex"),
            ("codex", ["--profile", "e"], "Codex"),
            ("codex", ["--no-alt-screen", "explain", "exec"], "Codex"),
            ("codex", ["--image", "one.png", "two.png", "exec", "hello"], "Codex"),
            (
                "codex",
                ["-c", 'model_reasoning_effort="low"', "exec", "--json", "hello"],
                "Codex",
            ),
            ("codex", ["--config", 'model="example"', "e", "hello"], "Codex"),
            ("codex", ['--config=model="example"', "exec", "hello"], "Codex"),
            ("codex", ['-cmodel="example"', "exec", "--json", "hello"], "Codex"),
            ("codex", ["-m", "example", "exec", "--json", "hello"], "Codex"),
            ("codex", ["--model", "exec", "e", "--json", "hello"], "Codex"),
            ("codex", ["--model=example", "exec", "hello"], "Codex"),
            ("codex", ["-C", "dir with spaces", "exec", "--json", "hello"], "Codex"),
            ("codex", ["--cd", "exec", "e", "hello"], "Codex"),
            ("codex", ["--cd=example", "app-server", "--listen", "stdio://"], "Codex"),
            (
                "codex",
                ["--strict-config", "--no-alt-screen", "--search", "exec", "--json", "hello"],
                "Codex",
            ),
            (
                "codex",
                ["-c", 'model="example"', "--config", "features.web_search=true", "exec", "hello"],
                "Codex",
            ),
        ],
    )
    def test_status_goes_to_stderr_and_arguments_are_preserved(
        self, capfd, separator, tool, tool_args, display
    ):
        child_output = b'{"result":"child output"}\n'
        if tool == "codex" and tool_args[0] in {"exec", "e"} and "--json" not in tool_args:
            child_output = b"child output\n"

        def bootstrap_status(*_args, **_kwargs):
            print("Checking agent dependencies")
            cli_mod.print_warning("Agent setup warning")

        with (
            _launch_policy_patches(None) as calls,
            patch("ucode.cli.ensure_bootstrap_dependencies", side_effect=bootstrap_status),
        ):
            calls["launch"].side_effect = lambda *_args, **_kwargs: os.write(1, child_output)
            result = runner.invoke(app, [tool, *separator, *tool_args])

        captured = capfd.readouterr()
        diagnostics = (
            f"exit code: {result.exit_code}\n"
            f"output: {result.output}\n"
            f"stderr: {result.stderr}\n"
            f"captured stderr: {captured.err}\n"
            f"traceback: {''.join(traceback.format_exception(result.exception)) if result.exception else 'None'}"
        )
        assert result.exception is None, diagnostics
        assert result.exit_code == 0, diagnostics
        assert captured.out == child_output.decode()
        assert captured.err == ""
        assert result.stdout == ""
        stderr = _strip_ansi(result.stderr)
        assert "Checking agent dependencies" in stderr
        assert "Agent setup warning" in stderr
        assert "No managed coding agent config found" in stderr
        assert f"Starting {display}" in stderr
        calls["launch"].assert_called_once()
        assert calls["launch"].call_args.args[0] == tool
        assert calls["launch"].call_args.args[2] == tool_args

    def test_quiet_startup_keeps_fail_open_notes(self, monkeypatch, capfd):
        """S5b: a Sandbox launch hides routine status but must still show fail-open fallbacks."""
        monkeypatch.setenv("UCODE_QUIET_STARTUP", "1")

        def bootstrap_status(*_args, **_kwargs):
            cli_mod.print_note("Checking agent dependencies")

        with (
            _launch_policy_patches(None) as calls,
            patch("ucode.cli.ensure_bootstrap_dependencies", side_effect=bootstrap_status),
        ):
            calls["launch"].side_effect = lambda *_args, **_kwargs: None
            result = runner.invoke(app, ["claude", "-p", "hello"])

        assert result.exception is None, result.output
        assert result.exit_code == 0
        stderr = _strip_ansi(result.stderr)
        assert "Checking agent dependencies" not in stderr
        assert "No managed coding agent config found" in stderr

    @pytest.mark.parametrize("separator", [[], ["--"]], ids=["direct", "separator"])
    @pytest.mark.parametrize(
        ("tool", "tool_args"),
        [
            ("claude", ["-p", "hello"]),
            ("claude", ["--print", "hello"]),
            ("copilot", ["-p", "hello"]),
            ("codex", ["app-server"]),
            ("codex", ["exec", "hello"]),
            ("codex", ["exec", "--json", "hello"]),
            ("codex", ["e", "hello"]),
            ("codex", ["e", "--json", "hello"]),
            ("codex", ["-c", 'model_reasoning_effort="low"', "exec", "--json", "hello"]),
            ("codex", ["--no-alt-screen", "--model", "example", "e", "hello"]),
            ("codex", ["--cd", "example", "app-server"]),
        ],
    )
    def test_early_launch_failure_keeps_stdout_clean(self, separator, tool, tool_args):
        def fail_bootstrap(*_args, **_kwargs):
            print("Checking agent dependencies")
            raise RuntimeError("Agent setup failed")

        with (
            _launch_policy_patches(None) as calls,
            patch("ucode.cli.ensure_bootstrap_dependencies", side_effect=fail_bootstrap),
        ):
            result = runner.invoke(app, [tool, *separator, *tool_args])

        assert result.exit_code == 1
        assert result.stdout == ""
        stderr = _strip_ansi(result.stderr)
        assert "Checking agent dependencies" in stderr
        assert "Agent setup failed" in stderr
        calls["launch"].assert_not_called()

    @pytest.mark.parametrize(
        ("tool", "tool_args", "display"),
        [
            ("claude", [], "Claude Code"),
            ("claude", ["explain --print and -p"], "Claude Code"),
            ("copilot", [], "GitHub Copilot CLI"),
            ("copilot", ["--", "-p"], "GitHub Copilot CLI"),
            ("claude", ["--", "-p"], "Claude Code"),
            ("codex", [], "Codex"),
            ("codex", ["explain exec and e"], "Codex"),
            ("codex", ["--", "exec"], "Codex"),
            ("codex", ["--model=exec"], "Codex"),
            ("codex", ["-Cexec"], "Codex"),
            ("codex", ["-c", 'model="exec"'], "Codex"),
            ("codex", ["--model", "example", "--", "exec"], "Codex"),
            ("codex", ['--config=model="example"', "--", "e"], "Codex"),
            ("codex", ["--no-alt-screen", "--", "app-server"], "Codex"),
        ],
    )
    def test_other_launches_keep_status_on_stdout(self, tool, tool_args, display):
        with _launch_policy_patches(None) as calls:
            result = runner.invoke(app, [tool, "--", *tool_args])

        assert result.exit_code == 0, result.output
        assert f"Starting {display}" in _strip_ansi(result.stdout)
        assert result.stderr == ""
        calls["launch"].assert_called_once()
        assert calls["launch"].call_args.args[2] == tool_args

    def test_app_server_subcommand_owns_stdout(self):
        assert cli_mod._child_owns_stdout("codex", ["app-server", "--listen", "stdio://"]) is True

    def test_other_codex_launches_keep_stdout(self):
        assert cli_mod._child_owns_stdout("codex", []) is False
        assert cli_mod._child_owns_stdout("codex", ["--", "exec"]) is False
        assert cli_mod._child_owns_stdout("codex", ["--model=exec"]) is False

    def test_other_agent_commands_keep_stdout(self):
        assert cli_mod._child_owns_stdout("claude", ["app-server"]) is False
        assert cli_mod._child_owns_stdout("gemini", []) is False

    @pytest.mark.parametrize(
        ("tool_args", "expected"),
        [
            (["-p", "hi"], True),
            (["--prompt", "hi"], True),
            (["--prompt=hi"], True),
            ([], False),
            (["--", "-p", "hi"], False),
        ],
    )
    def test_copilot_prompt_mode_owns_stdout(self, tool_args, expected):
        assert cli_mod._child_owns_stdout("copilot", tool_args) is expected

    @pytest.mark.parametrize(
        "option",
        [
            "--strict-config",
            "--oss",
            "--approve-for-me",
            "--dangerously-bypass-approvals-and-sandbox",
            "--dangerously-bypass-hook-trust",
            "--worktree",
            "--search",
            "--no-alt-screen",
            "--no-daemon",
        ],
    )
    def test_codex_boolean_options_before_exec(self, option):
        assert cli_mod._child_owns_stdout("codex", [option, "exec", "hello"])

    @pytest.mark.parametrize(
        "option",
        [
            "-c",
            "--config",
            "-m",
            "--model",
            "-C",
            "--cd",
            "-p",
            "--profile",
            "-s",
            "--sandbox",
            "-a",
            "--ask-for-approval",
            "--enable",
            "--disable",
            "--remote",
            "--remote-auth-token-env",
            "--local-provider",
            "--add-dir",
        ],
    )
    def test_codex_token_membership_also_matches_option_values(self, option):
        assert cli_mod._child_owns_stdout("codex", [option, "exec"])
        assert cli_mod._child_owns_stdout("codex", [f"{option}=exec"]) is False
        assert cli_mod._child_owns_stdout("codex", [option, "exec", "e", "hello"])
        assert cli_mod._child_owns_stdout("codex", [option, "exec", "--", "app-server"])
        assert cli_mod._child_owns_stdout("codex", [option, "example", "--", "exec"]) is False

    @pytest.mark.parametrize(
        ("tool_args", "expected"),
        [
            (["--unknown", "exec"], True),
            (["--image", "one.png", "two.png", "e"], True),
            (["--model"], False),
            (["--model", "--", "exec"], False),
            (["--help", "exec"], True),
            (["--version", "exec"], True),
        ],
    )
    def test_codex_token_membership_does_not_parse_options(self, tool_args, expected):
        assert cli_mod._child_owns_stdout("codex", tool_args) is expected

    def test_redirect_rebinds_stdout_without_touching_the_descriptor(self, capfd):
        real_stdout = sys.stdout
        try:
            cli_mod.redirect_output_to_stderr()
            assert sys.stdout is sys.stderr
            cli_mod.print_note("Gateway status")
            os.write(1, b'{"result":"child output"}\n')
        finally:
            sys.stdout = real_stdout

        captured = capfd.readouterr()
        assert captured.out == '{"result":"child output"}\n'
        assert "Gateway status" in captured.err

    @pytest.mark.parametrize("mode", list(CONFIGURE_MODES))
    def test_headless_launch_keeps_the_receipt_off_stdout(self, mode, monkeypatch):
        """Scenario: `ug claude -p` hands stdout to Claude's JSON or text output, under each
        configure mode. Expected: the receipt goes to stderr, so the agent's stdout is unchanged."""
        _follow_configure_mode(monkeypatch, mode)
        managed = {"update_time": "2026-12-01T09:00:00Z", "enabled_agents": {"claude": {}}}
        with _launch_policy_patches(managed):
            result = runner.invoke(app, ["claude", "--", "-p", "say hello"])
        assert result.exit_code == 0, result.output
        assert "Coding agent config" not in result.stdout
        assert "Coding agent config" in result.stderr


class TestHeadlessConfigureModelSource:
    """ug configure --model-location / --provider headless flags."""

    def _base_patches(self, monkeypatch, tool: str, *, saved_source: dict | None = None):
        state = {**MINIMAL_STATE, "available_tools": [tool], **(saved_source or {})}
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        monkeypatch.setattr(cli_mod, "_configure_shared_workspace_states", lambda *a, **k: [state])
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda *a, **k: (None, False))
        monkeypatch.setattr(cli_mod, "install_databricks_ai_tools_for_agents", lambda *a, **k: None)
        saved: list[dict] = []
        monkeypatch.setattr(cli_mod, "save_state", lambda s: saved.append(dict(s)))
        configure = MagicMock(return_value=state)
        monkeypatch.setattr(cli_mod, "configure_single_tool", configure)
        return state, saved, configure

    def _agents_patches(self, monkeypatch, state: dict, *, configured: list[str] | None = None):
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: state)
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda *a, **k: (None, False))
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        saved: list[dict] = []
        monkeypatch.setattr(cli_mod, "save_state", lambda s: saved.append(dict(s)))
        calls: list[dict] = []

        def _configure_selected(s, tools, **kwargs):
            calls.append(kwargs)
            ok = tools if configured is None else [tool for tool in tools if tool in configured]
            return {**s, "available_tools": ok, "last_configured_tools": ok}

        monkeypatch.setattr(cli_mod, "configure_selected_tools", _configure_selected)
        return saved, calls

    def _invoke(self, *args: str):
        return runner.invoke(app, ["configure", "--workspace", "https://w.com", *args])

    def test_model_location_replaces_saved_provider_single_agent(self, monkeypatch):
        state, saved, configure = self._base_patches(
            monkeypatch, "claude", saved_source={"provider_services": {"claude": "old.mps.name"}}
        )

        result = self._invoke("--agent", "claude", "--model-location", "main.models")

        assert result.exit_code == 0, result.output
        assert cli_mod.get_model_location(saved[-1], "claude") == "main.models"
        assert cli_mod.get_provider_service(saved[-1], "claude") is None
        configure.assert_called_once_with(
            "claude", state, parent_schema="main.models", provider=None, with_vscode=True
        )

    @pytest.mark.parametrize("tool", ["claude", "gemini"])
    def test_provider_replaces_saved_model_location_single_agent(self, monkeypatch, tool):
        state, saved, configure = self._base_patches(
            monkeypatch, tool, saved_source={"model_locations": {tool: "old.location"}}
        )

        result = self._invoke("--agent", tool, "--provider", "main.default.mps")

        assert result.exit_code == 0, result.output
        assert cli_mod.get_provider_service(saved[-1], tool) == "main.default.mps"
        assert cli_mod.get_model_location(saved[-1], tool) is None
        configure.assert_called_once_with(
            tool, state, parent_schema=None, provider="main.default.mps", with_vscode=True
        )

    def test_failed_provider_keeps_the_saved_source(self, monkeypatch):
        """A provider that fails to resolve must not replace the source that works."""
        _state, saved, configure = self._base_patches(
            monkeypatch, "claude", saved_source={"provider_services": {"claude": "main.default.ok"}}
        )
        configure.side_effect = RuntimeError("Model Provider Service main.default.nope not found")

        result = self._invoke("--agent", "claude", "--provider", "main.default.nope")

        assert result.exit_code != 0
        assert "main.default.nope not found" in _strip_ansi(result.output)
        assert not any(
            cli_mod.get_provider_service(s, "claude") == "main.default.nope" for s in saved
        )

    def test_model_location_and_provider_together_rejected(self):
        result = self._invoke(
            "--agent", "claude", "--model-location", "main.models", "--provider", "main.default.mps"
        )
        assert result.exit_code != 0
        assert "--model-location and --provider cannot be combined" in _strip_ansi(result.output)

    @pytest.mark.parametrize(
        ("flag", "value"),
        [("--model-location", "main.models"), ("--provider", "main.default.anthropic")],
    )
    def test_source_flag_without_agent_rejected(self, flag, value):
        result = self._invoke(flag, value)
        assert result.exit_code != 0
        assert f"{flag} requires --agent or --agents" in _strip_ansi(result.output)

    @pytest.mark.parametrize(
        ("flag", "value", "message"),
        [
            ("--model-location", "not-a-schema", "--model-location must be <catalog>.<schema>"),
            ("--provider", "main.anthropic", "--provider must be <catalog>.<schema>.<name>"),
        ],
    )
    def test_malformed_source_rejected(self, monkeypatch, flag, value, message):
        install = MagicMock()
        monkeypatch.setattr(cli_mod, "install_databricks_cli", install)

        result = self._invoke("--agent", "claude", flag, value)

        assert result.exit_code != 0
        assert message in _strip_ansi(result.output)
        install.assert_not_called()

    @pytest.mark.parametrize(
        ("flag", "value"),
        [("--model-location", "main.models"), ("--provider", "main.default.anthropic")],
    )
    def test_managed_config_rejects_source_flags(self, monkeypatch, flag, value):
        """A managed config controls the model source, matching `ug claude --provider`."""
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"unity_catalog_location": "admin.schema"}}
            }
        }
        _state, saved, configure = self._base_patches(monkeypatch, "claude")
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda *a, **k: (managed, False))

        result = self._invoke("--agent", "claude", flag, value)

        assert result.exit_code != 0
        assert "is not allowed when a managed config exists" in " ".join(
            _strip_ansi(result.output).split()
        )
        assert saved == []
        configure.assert_not_called()

    def test_agents_managed_config_rejects_source_flags(self, monkeypatch):
        managed = {"enabled_agents": {"claude": {"model_config": {}}}}
        state = {**MINIMAL_STATE, "available_tools": []}
        _saved, calls = self._agents_patches(monkeypatch, state)
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda *a, **k: (managed, False))

        result = self._invoke("--agents", "claude", "--provider", "main.default.anthropic")

        assert result.exit_code != 0
        assert "is not allowed when a managed config exists" in " ".join(
            _strip_ansi(result.output).split()
        )
        assert calls == []

    def test_managed_config_without_agents_accepts_source_flags(self, monkeypatch):
        """A config that enables no agents doesn't control the source, on both paths."""
        empty_managed = {"enabled_agents": {}}
        _state, saved, configure = self._base_patches(monkeypatch, "claude")
        monkeypatch.setattr(
            cli_mod, "refresh_managed_config", lambda *a, **k: (empty_managed, False)
        )

        single = self._invoke("--agent", "claude", "--model-location", "main.models")

        assert single.exit_code == 0, single.output
        assert configure.call_args.kwargs == {
            "parent_schema": "main.models",
            "provider": None,
            "with_vscode": True,
        }
        assert cli_mod.get_model_location(saved[-1], "claude") == "main.models"

        state = {**MINIMAL_STATE, "available_tools": []}
        saved, calls = self._agents_patches(monkeypatch, state)
        monkeypatch.setattr(
            cli_mod, "refresh_managed_config", lambda *a, **k: (empty_managed, False)
        )
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda *a: True)

        multi = self._invoke("--agents", "claude", "--model-location", "main.models")

        assert multi.exit_code == 0, multi.output
        assert calls[0]["parent_schemas"] == {"claude": "main.models"}
        assert cli_mod.get_model_location(saved[-1], "claude") == "main.models"

    @pytest.mark.parametrize(
        ("agent_args", "flag", "value", "unsupported"),
        [
            (["--agent", "gemini"], "--model-location", "main.models", "Gemini CLI"),
            (["--agent", "antigravity"], "--provider", "main.default.anthropic", "Antigravity CLI"),
            (["--agents", "claude,gemini"], "--model-location", "main.models", "Gemini CLI"),
            (["--agents", "cursor"], "--model-location", "main.models", "the selected agents"),
        ],
        ids=["gemini-location", "antigravity-provider", "agents-mixed", "cursor-only"],
    )
    def test_unsupported_agent_rejected_before_setup(
        self, monkeypatch, agent_args, flag, value, unsupported
    ):
        install_cli = MagicMock()
        install_tool = MagicMock()
        workspaces = MagicMock()
        monkeypatch.setattr(cli_mod, "install_databricks_cli", install_cli)
        monkeypatch.setattr(cli_mod, "install_tool_binary", install_tool)
        monkeypatch.setattr(cli_mod, "_configure_shared_workspace_states", workspaces)

        result = self._invoke(*agent_args, flag, value)

        output = _strip_ansi(result.output)
        assert result.exit_code != 0
        assert f"`{flag}` isn't supported for {unsupported}." in output
        install_cli.assert_not_called()
        install_tool.assert_not_called()
        workspaces.assert_not_called()

    @pytest.mark.parametrize(
        ("flag", "value", "kwarg", "expected"),
        [
            ("--model-location", "main.models", "parent_schemas", "main.models"),
            ("--provider", "main.default.mps", "providers", "main.default.mps"),
        ],
    )
    def test_agents_source_flags_configure_without_system_ai_models(
        self, monkeypatch, flag, value, kwarg, expected
    ):
        """A custom source must not be filtered out because system.ai has no models."""
        state = {**MINIMAL_STATE, "available_tools": []}
        saved, calls = self._agents_patches(monkeypatch, state)
        monkeypatch.setattr(
            cli_mod,
            "check_gateway_endpoint",
            lambda *_a: pytest.fail("a custom source skips the system.ai availability check"),
        )

        result = self._invoke("--agents", "claude,codex", flag, value)

        assert result.exit_code == 0, result.output
        assert calls[0][kwarg] == {"claude": expected, "codex": expected}
        for tool in ("claude", "codex"):
            if flag == "--model-location":
                assert cli_mod.get_model_location(saved[-1], tool) == expected
            else:
                assert cli_mod.get_provider_service(saved[-1], tool) == expected

    @pytest.mark.parametrize("scope", [None, "--user", "--global"])
    def test_multi_api_agents_save_their_provider_in_each_configure_mode(self, monkeypatch, scope):
        from ucode import published_agent_config

        monkeypatch.setattr(published_agent_config, "sign_in", lambda *a, **kw: "token")
        monkeypatch.setattr(published_agent_config, "fetch_published", lambda *a, **kw: None)
        tools = ["opencode", "kilo", "pi"]
        saved, calls = self._agents_patches(monkeypatch, {**MINIMAL_STATE, "available_tools": []})
        args = ["--agents", ",".join(tools), "--provider", "main.default.mps"]

        result = self._invoke(*args, *([scope] if scope else []))

        assert result.exit_code == 0, result.output
        # Pi has no machine-wide settings, so `--global` leaves it out.
        configured = [t for t in tools if not (scope == "--global" and t == "pi")]
        assert calls[0]["providers"] == dict.fromkeys(configured, "main.default.mps")
        assert {t: cli_mod.get_provider_service(saved[-1], t) for t in tools} == {
            t: "main.default.mps" if t in configured else None for t in tools
        }

    def test_agents_failed_agent_keeps_its_saved_source(self, monkeypatch):
        state = {
            **MINIMAL_STATE,
            "available_tools": [],
            "provider_services": {"claude": "main.default.old", "codex": "main.default.old"},
        }
        saved, _calls = self._agents_patches(monkeypatch, state, configured=["claude"])

        result = self._invoke("--agents", "claude,codex", "--provider", "main.default.new")

        assert result.exit_code == 0, result.output
        assert cli_mod.get_provider_service(saved[-1], "claude") == "main.default.new"
        assert cli_mod.get_provider_service(saved[-1], "codex") == "main.default.old"

    SEAT_MPS = "main.default.copilot_seats"

    def _stub_copilot_service(self, monkeypatch, service, error=None):
        agent = cli_mod.copilot_agent
        monkeypatch.setattr(agent, "launch_token", lambda *a, **k: "dbx-token")
        monkeypatch.setattr(
            agent,
            "resolve_provider_service",
            lambda tool, name, workspace, token: (None, error) if error else (service, None),
        )
        monkeypatch.setattr(
            agent,
            "list_provider_service_models",
            lambda *a, **kw: pytest.fail("a seat relay doesn't list the service's models"),
        )

    SEAT_SERVICE = {
        "provider_type": "github_copilot",
        "relayed": True,
        "allow_all_targets": True,
        "targets": [],
    }

    @pytest.mark.parametrize("flag", ["--agent", "--agents"])
    def test_seat_relay_provider_configures_copilot_without_its_catalog(self, monkeypatch, flag):
        self._stub_copilot_service(monkeypatch, self.SEAT_SERVICE)
        if flag == "--agent":
            state, saved, configure = self._base_patches(monkeypatch, "copilot")
        else:
            state = {**MINIMAL_STATE, "available_tools": []}
            saved, calls = self._agents_patches(monkeypatch, state)

        result = self._invoke(flag, "copilot", "--provider", self.SEAT_MPS)

        assert result.exit_code == 0, result.output
        assert cli_mod.get_provider_service(saved[-1], "copilot") == self.SEAT_MPS
        if flag == "--agent":
            configure.assert_called_once_with(
                "copilot", state, parent_schema=None, provider=self.SEAT_MPS, with_vscode=True
            )
        else:
            assert calls[0]["providers"] == {"copilot": self.SEAT_MPS}

    @pytest.mark.parametrize("flag", ["--agent", "--agents"])
    def test_unusable_seat_relay_provider_fails_before_configuring(self, monkeypatch, flag):
        reason = "this version of ug can't route GitHub Copilot through yet"
        self._stub_copilot_service(monkeypatch, None, error=reason)
        if flag == "--agent":
            _state, saved, configure = self._base_patches(monkeypatch, "copilot")
        else:
            saved, calls = self._agents_patches(monkeypatch, {**MINIMAL_STATE})

        result = self._invoke(flag, "copilot", "--provider", self.SEAT_MPS)

        assert result.exit_code != 0
        assert reason in " ".join(_strip_ansi(result.output).split())
        assert not any(cli_mod.get_provider_service(s, "copilot") for s in saved)
        if flag == "--agent":
            configure.assert_not_called()
        else:
            assert calls == []

    def test_a_failed_seat_relay_lookup_is_reported_not_taken_for_another_service(
        self, monkeypatch
    ):
        agent = cli_mod.copilot_agent
        monkeypatch.setattr(agent, "launch_token", lambda *a, **k: "dbx-token")
        answers = [
            (None, "Model provider service 'x' was not found. (HTTP 503 Service Unavailable)"),
            (self.SEAT_SERVICE, None),
        ]
        monkeypatch.setattr(agent, "resolve_provider_service", lambda *a: answers.pop(0))
        monkeypatch.setattr(
            agent,
            "provider_service_catalog",
            lambda *a, **k: pytest.fail("a failed lookup isn't a service with a model catalog"),
        )
        _state, saved, configure = self._base_patches(monkeypatch, "copilot")

        result = self._invoke("--agent", "copilot", "--provider", self.SEAT_MPS)

        assert result.exit_code != 0
        assert "HTTP 503" in " ".join(_strip_ansi(result.output).split())
        configure.assert_not_called()
        assert not any(cli_mod.get_provider_service(s, "copilot") for s in saved)


class TestLaunchWithManagedFilePicker:
    PICKER_MODELS = {"opus": "system.ai.claude-opus-5-5", "haiku": "system.ai.claude-haiku-4-5"}

    @contextlib.contextmanager
    def _managed_file_picker(self, monkeypatch):
        settings = {
            "modelPicker": {"options": [{"model": "system.ai.claude-opus-5-5"}]},
            "env": {
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-5-5[1m]",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "system.ai.claude-haiku-4-5",
            },
        }
        monkeypatch.delenv(managed_files.SKIP_OS_SETTINGS_ENV, raising=False)
        with (
            patch(
                "ucode.agents.claude._managed_settings_path",
                return_value=Path("/managed-settings.json"),
            ),
            patch("ucode.agents.claude.read_managed_file", return_value=json.dumps(settings)),
        ):
            yield

    @pytest.mark.parametrize("os_mode", ["default", "skip-os-settings", "user-scope"])
    def test_launch_uses_the_picker_owners_models(self, monkeypatch, os_mode):
        monkeypatch.delenv("ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY", raising=False)
        discovered = {"opus": "system.ai.claude-opus-5-5", "fable": "system.ai.claude-fable-5-1"}
        with self._managed_file_picker(monkeypatch), _launch_policy_patches(None) as calls:
            if os_mode == "skip-os-settings":
                monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")
            elif os_mode == "user-scope":
                cli_mod.save_config_scope("user")
            calls["state"]["claude_models"] = dict(discovered)
            result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        assert calls["shared"].call_args.kwargs["skip_model_discovery"] is True
        calls["list_catalog"].assert_not_called()
        assert calls["configure"].call_args.kwargs["picker_catalog"] is None
        assert "ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY" not in os.environ
        launch_state = calls["configure"].call_args.args[1]
        assert launch_state["claude_models"] == self.PICKER_MODELS
        # The picker's models are launch-only; state.json keeps the discovered cache.
        from ucode import state as state_mod

        assert state_mod._without_managed_overlay(launch_state)["claude_models"] == discovered

    def test_warm_launch_with_skip_os_settings_makes_no_discovery_or_probe_requests(
        self, tmp_path, monkeypatch
    ):
        from ucode.agents import claude

        managed_path = tmp_path / "managed-settings.json"
        managed_text = json.dumps(
            {
                "modelPicker": {"options": [{"model": "system.ai.claude-opus-5-5"}]},
                "env": {
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-5-5[1m]",
                    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "system.ai.claude-haiku-4-5",
                },
            }
        )
        managed_path.write_text(managed_text)
        monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed_path)
        install_profile_token_cli(monkeypatch, tmp_path, "DEFAULT")

        with loopback_json_server(monkeypatch, {}) as (workspace, requests):
            real_save_state(
                {
                    "workspace": workspace,
                    "profile": "DEFAULT",
                    "available_tools": ["claude"],
                    "web_search_model": "system.ai.gpt-5",
                    "gateway_verified": {
                        "at": time.time() - 60,
                        "profile": "DEFAULT",
                        "auth": "cli",
                        "custom_oauth": None,
                        "version": cli_mod.ug_version(),
                    },
                }
            )
            managed_config_mod._save_user_cache(workspace, {}, outcome="none")
            with (
                patch("ucode.cli.ensure_bootstrap_dependencies"),
                patch("ucode.agents.claude.add_claude_mcp_server"),
                patch("ucode.agents.claude.remove_claude_mcp_server", return_value=False),
                patch("ucode.cli.launch_agent"),
            ):
                result = runner.invoke(app, ["claude"])

        assert result.exit_code == 0, result.output
        assert requests == []
        assert managed_path.read_text() == managed_text
        written_env = json.loads(claude.CLAUDE_SETTINGS_PATH.read_text())["env"]
        assert written_env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "system.ai.claude-opus-5-5[1m]"
        assert written_env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "system.ai.claude-haiku-4-5"

    @pytest.mark.parametrize(
        "args",
        [["--provider", "bedrock"], ["--model-location", "main.default"]],
        ids=["provider", "model-location"],
    )
    def test_launch_source_ignores_the_picker(self, monkeypatch, args):
        monkeypatch.delenv("ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY", raising=False)
        discovered = {"opus": "system.ai.claude-opus-5-5", "fable": "system.ai.claude-fable-5-1"}
        with self._managed_file_picker(monkeypatch), _launch_policy_patches(None) as calls:
            calls["state"]["claude_models"] = dict(discovered)
            result = runner.invoke(app, ["claude", *args])

        assert result.exit_code == 0, result.output
        # The launch's own source supplies the models, so the picker neither seeds nor skips.
        assert calls["configure"].call_args.args[1]["claude_models"] == discovered


class TestAutoCleanupLifecycle:
    def _seed(self):
        from ucode.agents import claude

        private = claude.CLAUDE_SETTINGS_PATH
        private.parent.mkdir(parents=True, exist_ok=True)
        private.write_text(
            json.dumps({"modelOverrides": {"ug-auto-old": "team.models.main"}, "other": True})
        )
        native = claude.CLAUDE_USER_SETTINGS_PATH
        native.write_text(json.dumps({"model": "ug-auto-old", "theme": "dark"}))
        return private, native

    @pytest.mark.parametrize(
        "args", [["--agent", "codex"], ["--agents", "codex"], ["--user", "--agent", "codex"]]
    )
    def test_configuring_another_agent_removes_claude_auto(self, args):
        private, native = self._seed()
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command"),
        ):
            result = runner.invoke(app, ["configure", *args])
        assert result.exit_code == 0, result.output
        assert json.loads(private.read_text()) == {"modelOverrides": {}, "other": True}
        assert json.loads(native.read_text()) == {"model": "team.models.main", "theme": "dark"}

    @pytest.mark.parametrize("mode", ["exact", "dry_run"])
    def test_eligible_and_dry_configure_preserve_auto(self, monkeypatch, mode):
        private, native = self._seed()
        before = [private.read_bytes(), native.read_bytes()]
        if mode == "exact":
            monkeypatch.setenv(
                "SMART_ROUTER_CONFIG_VERSION", smart_routing_config.SUBAGENT_AUTO_V0_CLAUDE_ONLY
            )
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command"),
        ):
            result = runner.invoke(
                app,
                ["configure", "--agent", "codex", *(["--dry-run"] if mode == "dry_run" else [])],
            )
        assert result.exit_code == 0, result.output
        assert [private.read_bytes(), native.read_bytes()] == before

    @pytest.mark.parametrize("restore_backup", [False, True])
    def test_revert_cleans_untracked_and_restored_aliases_and_keeps_native_target(
        self, restore_backup
    ):
        from ucode.config_io import restore_file

        private, native = self._seed()
        backup = private.with_suffix(".backup")
        if restore_backup:
            backup.write_text(
                json.dumps(
                    {"modelOverrides": {"ug-auto-backup": "backup-target"}, "original": True}
                )
            )
        with (
            patch("ucode.cli.load_state", return_value=dict(MINIMAL_STATE)),
            patch(
                "ucode.cli.TOOL_SPECS",
                {
                    "claude": {
                        "config_path": private,
                        "backup_path": backup,
                        "display": "Claude Code",
                    }
                },
            ),
            patch(
                "ucode.cli.restore_file",
                side_effect=lambda path, back, managed: (
                    restore_file(path, back, managed) if path == private else False
                ),
            ),
            patch("ucode.cli.revert_mcp_configs", return_value=McpRevertResult({}, False)),
            patch("ucode.agents.desktop.setup.revert_desktop", return_value="unchanged"),
            patch("ucode.cli.clear_state") as clear,
        ):
            result = runner.invoke(app, ["revert"])
        assert result.exit_code == 0, result.output
        assert json.loads(native.read_text()) == {"model": "team.models.main", "theme": "dark"}
        expected = (
            {"modelOverrides": {}, "original": True}
            if restore_backup
            else {"modelOverrides": {}, "other": True}
        )
        assert json.loads(private.read_text()) == expected
        clear.assert_called_once()

    def test_cleanup_failure_retains_state(self):
        self._seed()
        with (
            patch("ucode.cli.load_state", return_value=dict(MINIMAL_STATE)),
            patch("ucode.cli.restore_file", return_value=False),
            patch("ucode.cli.revert_mcp_configs", return_value=McpRevertResult({}, False)),
            patch("ucode.agents.desktop.setup.revert_desktop", return_value="unchanged"),
            patch(
                "ucode.cli.claude_agent.cleanup_auto_configuration",
                side_effect=RuntimeError("Cannot remove Claude Auto settings"),
            ),
            patch("ucode.cli.clear_state") as clear,
        ):
            result = runner.invoke(app, ["revert"])
        assert result.exit_code == 1
        assert "Cannot remove Claude Auto settings" in result.output
        clear.assert_not_called()

    @pytest.mark.parametrize("restored", ["deleted", "allowed", "denied"])
    @pytest.mark.parametrize("has_workspace", [False, True])
    def test_revert_retry_keeps_target_after_source_mapping_is_restored_away(
        self, monkeypatch, restored, has_workspace
    ):
        from ucode import state as state_mod
        from ucode.agents import claude
        from ucode.config_io import restore_file

        private, native = self._seed()
        backup = private.with_suffix(".backup")
        if restored != "deleted":
            backup.write_text(
                json.dumps(
                    {
                        "availableModels": ["forbidden"]
                        if restored == "denied"
                        else ["team.models.main"]
                    }
                )
            )
        if has_workspace:
            real_save_state({**MINIMAL_STATE, "managed_configs": {"claude": restored == "deleted"}})
        elif restored == "deleted":
            # Without state, only a real backup restore can replace the untracked source.
            backup.write_text("{}")
        state_mod.set_claude_auto_revert_targets({"ug-auto-old": "stale.target"})
        real_write = claude.atomic_write_json

        def fail_native(path, document):
            if path == native:
                raise OSError("injected native write failure")
            real_write(path, document)

        monkeypatch.setattr(claude, "atomic_write_json", fail_native)
        with (
            patch(
                "ucode.cli.TOOL_SPECS",
                {
                    "claude": {
                        "config_path": private,
                        "backup_path": backup,
                        "display": "Claude Code",
                    }
                },
            ),
            patch(
                "ucode.cli.restore_file",
                side_effect=lambda path, back, managed: (
                    restore_file(path, back, managed) if path == private else False
                ),
            ),
            patch("ucode.cli.revert_mcp_configs", return_value=McpRevertResult({}, False)),
            patch("ucode.agents.desktop.setup.revert_desktop", return_value="unchanged"),
        ):
            first = runner.invoke(app, ["revert"])
            assert first.exit_code == 1, first.output
            # The message may wrap at any width, depending on the temporary path length.
            assert "injected native write failure" in " ".join(first.output.split())
            assert state_mod.get_claude_auto_revert_targets() == {"ug-auto-old": "team.models.main"}
            assert (
                not private.exists()
                if restored == "deleted" and has_workspace
                else "ug-auto-old" not in private.read_text()
            )
            assert json.loads(native.read_text())["model"] == "ug-auto-old"
            monkeypatch.setattr(claude, "atomic_write_json", real_write)
            second = runner.invoke(app, ["revert"])
        assert second.exit_code == 0, second.output
        expected = {"theme": "dark"}
        if restored != "denied":
            expected["model"] = "team.models.main"
        assert json.loads(native.read_text()) == expected
        assert not state_mod.load_state()
        assert state_mod.CLAUDE_AUTO_REVERT_TARGETS_KEY not in state_mod.load_full_state()


class TestCopilotSeatRuntime:
    def _run(self, monkeypatch, state, args):
        seen: dict = {}
        pinned: list = []
        monkeypatch.setattr(cli_mod, "load_state", lambda: state)
        monkeypatch.setattr(
            cli_mod, "pin", lambda host, workspace_id: pinned.append((host, workspace_id))
        )

        def run(state_arg, provider, runtime, runtime_args):
            print("not for VS Code")
            seen.update(provider=provider, runtime=runtime, args=runtime_args)
            return 7

        monkeypatch.setattr(cli_mod.copilot_agent, "run_seat_runtime", run)
        result = CliRunner().invoke(cli_mod.app, args)
        return result, seen, pinned

    def test_runs_the_runtime_with_vscodes_arguments(self, monkeypatch):
        result, seen, pinned = self._run(
            monkeypatch,
            {"workspace": "https://ws.example"},
            [
                "copilot-seat-runtime",
                "--provider",
                "main.ai.seats",
                "--host",
                "https://ws.example",
                "--workspace-id",
                "42",
                "--runtime",
                "/vscode/copilot-runtime",
                "--",
                "--stdio",
                "--log-level",
                "info",
            ],
        )

        assert result.exit_code == 7
        assert seen == {
            "provider": "main.ai.seats",
            "runtime": "/vscode/copilot-runtime",
            "args": ["--stdio", "--log-level", "info"],
        }
        assert pinned == [("https://ws.example", "42")]
        # The runtime owns stdout.
        assert "not for VS Code" not in result.stdout

    def test_looks_the_runtime_up_again_from_the_code_command(self, monkeypatch):
        from ucode.agents import vscode

        monkeypatch.setattr(vscode, "resolve_runtime", lambda runtime, code: f"{runtime}@{code}")
        _result, seen, _pinned = self._run(
            monkeypatch,
            {"workspace": "https://ws.example"},
            [
                "copilot-seat-runtime",
                "--provider",
                "p",
                "--host",
                "https://ws.example",
                "--runtime",
                "/old/copilot-runtime",
                "--code",
                "/vscode/bin/code",
                "--",
            ],
        )

        assert seen["runtime"] == "/old/copilot-runtime@/vscode/bin/code"

    def test_needs_a_configured_workspace(self, monkeypatch):
        result, seen, _pinned = self._run(
            monkeypatch,
            {},
            ["copilot-seat-runtime", "--provider", "p", "--host", "h", "--runtime", "/r", "--"],
        )

        assert result.exit_code == 1
        assert seen == {}

    @pytest.mark.parametrize(
        ("state", "args"),
        [
            ({"workspace": "https://b.example"}, []),
            ({"workspace": "https://a.example", "profile": "b"}, ["--profile", "a"]),
            ({"workspace": "https://a.example", "profile": "b"}, []),
            ({"workspace": "https://a.example"}, ["--profile", "a"]),
        ],
        ids=["other-workspace", "other-profile", "profile-added", "profile-dropped"],
    )
    def test_refuses_to_run_once_ug_moved_to_another_workspace_or_profile(
        self, monkeypatch, state, args
    ):
        result, seen, pinned = self._run(
            monkeypatch,
            state,
            [
                "copilot-seat-runtime",
                "--provider",
                "p",
                "--host",
                "https://a.example",
                *args,
                "--runtime",
                "/r",
                "--",
            ],
        )

        assert result.exit_code == 1
        assert seen == {} and pinned == []
        assert "ug configure --agents copilot" in result.stderr

    def test_accepts_the_same_workspace_and_profile(self, monkeypatch):
        result, seen, _pinned = self._run(
            monkeypatch,
            {"workspace": "https://a.example/", "profile": "a"},
            [
                "copilot-seat-runtime",
                "--provider",
                "p",
                "--host",
                "https://a.example",
                "--profile",
                "a",
                "--runtime",
                "/r",
                "--",
            ],
        )

        assert result.exit_code == 7
        assert seen["provider"] == "p"


class TestLaunchOverlapsPickerCatalogWithConfigure:
    """The Anthropic picker catalog is settled by inputs known before `configure_shared_state`
    runs, so the launch starts it speculatively and reads the result where it always did."""

    WAIT_SECONDS = 5

    @staticmethod
    def _invoke_with_overlapped_catalog(
        monkeypatch,
        *,
        managed,
        argv=("claude",),
        persisted_provider=None,
        auto_picker=False,
        expect_catalog_start=True,
        relayed=False,
        catalog_error_msg: str | None = None,
        catalog_error_once: str | None = None,
        token_error: Exception | None = None,
        configure_returns: dict | None = None,
        configure_hook: object | None = None,
        real_speculation_fetch: bool = False,
    ):
        state = dict(MINIMAL_STATE)
        catalog_started = threading.Event()
        catalog_calls: list[tuple[threading.Thread, tuple, dict]] = []
        picker_catalog = db_mod.AnthropicModelCatalog(
            model_ids=["main.default.claude-sonnet-5"],
            model_id_to_display_name={"main.default.claude-sonnet-5": "Claude Sonnet 5"},
        )

        catalog_fetches = {"n": 0}

        def fake_catalog(*args, **kwargs):
            catalog_calls.append((threading.current_thread(), args, kwargs))
            catalog_started.set()
            n = catalog_fetches["n"]
            catalog_fetches["n"] += 1
            error = catalog_error_msg or (catalog_error_once if n == 0 else None)
            if error:
                return db_mod.AnthropicModelCatalog(
                    model_ids=[], model_id_to_display_name={}, error_msg=error
                )
            return picker_catalog

        def fake_configure_shared_state(*_args, **_kwargs):
            # The speculative fetch must be in flight by the time configure runs; a launch that
            # never sees it start fails right here.
            if expect_catalog_start:
                assert catalog_started.wait(
                    TestLaunchOverlapsPickerCatalogWithConfigure.WAIT_SECONDS
                ), "picker catalog did not start during configure"
            if configure_hook is not None:
                configure_hook()
            return {**state, **(configure_returns or {})}

        configure = MagicMock(side_effect=lambda _tool, configured, *_args, **_kwargs: configured)
        monkeypatch.setattr(cli_mod, "ensure_bootstrap_dependencies", lambda *_a, **_k: None)
        monkeypatch.setattr(cli_mod, "load_state", lambda: state)
        monkeypatch.setattr(cli_mod, "ensure_provider_state", lambda *_a: state)
        monkeypatch.setattr(cli_mod, "_fetch_managed_config", lambda _state: (managed, False))
        monkeypatch.setattr(
            cli_mod, "get_provider_service", lambda _state, _tool: persisted_provider
        )
        token_calls: list[tuple[tuple, dict]] = []

        def fake_token(*args, **kwargs):
            token_calls.append((args, kwargs))
            if token_error is not None and len(token_calls) == 1:
                raise token_error
            return "token"

        if not real_speculation_fetch:
            monkeypatch.setattr(cli_mod, "fetch_databricks_token_untimed", fake_token)
        monkeypatch.setattr(cli_mod, "configure_shared_state", fake_configure_shared_state)
        monkeypatch.setattr(
            cli_mod, "resolve_provider_models", lambda *a, **k: (None, None, relayed)
        )
        monkeypatch.setattr(cli_mod, "list_anthropic_model_catalog", fake_catalog)
        monkeypatch.setattr(cli_mod, "configure_tool", configure)
        monkeypatch.setattr(cli_mod, "launch_agent", MagicMock())
        if auto_picker:
            monkeypatch.setattr(cli_mod.smart_routing_config, "auto_mode_enabled", lambda: True)
            monkeypatch.setattr(cli_mod, "_routes_launch", lambda *a, **k: True)

        result = runner.invoke(app, list(argv))
        current = threading.current_thread()
        for thread in {entry[0] for entry in catalog_calls} - {current}:
            thread.join(TestLaunchOverlapsPickerCatalogWithConfigure.WAIT_SECONDS)

        return {
            "result": result,
            "configure": configure,
            "catalog_calls": catalog_calls,
            "catalog_thread": catalog_calls[0][0] if catalog_calls else None,
            "token_calls": token_calls,
        }

    def test_unmanaged_picker_catalog_starts_during_configure_and_feeds_it(
        self, monkeypatch, metrics_recorder
    ):
        calls = self._invoke_with_overlapped_catalog(
            monkeypatch, managed=None, persisted_provider=None
        )

        assert calls["result"].exit_code == 0, calls["result"].output
        assert calls["catalog_thread"] is not None and calls["catalog_thread"].daemon
        assert len(calls["catalog_calls"]) == 1
        # The untimed speculative fetch takes no re-auth kwargs at all.
        assert calls["token_calls"] == [((MINIMAL_STATE["workspace"], None), {})]
        assert "main.default.claude-sonnet-5" in (
            calls["configure"].call_args.kwargs["picker_catalog"].model_ids
        )

    def test_scoped_picker_catalog_starts_during_configure(self, monkeypatch):
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"unity_catalog_location": "main.default"}}
            }
        }
        calls = self._invoke_with_overlapped_catalog(monkeypatch, managed=managed)

        assert calls["result"].exit_code == 0, calls["result"].output
        assert len(calls["catalog_calls"]) == 1
        assert calls["catalog_calls"][0][2] == {"parent_schema": "main.default"}

    def test_speculated_fetch_is_reported_as_the_launchs_cache_miss(
        self, monkeypatch, metrics_recorder
    ):
        """Configure's timed token fetch waits on the speculation's inflight fetch; it must
        report the real CLI fetch as the launch's cache miss with that fetch's duration,
        not as a cache hit, and record no second duration sample."""
        db_mod.clear_databricks_token_cache()
        cli_fetch_started = threading.Event()

        def fake_cli_run(cmd, **_kwargs):
            cli_fetch_started.set()
            time.sleep(0.2)
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"access_token": "token", "expires_in": 3600}), ""
            )

        monkeypatch.setattr(db_mod, "run", fake_cli_run)
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        monkeypatch.setattr(db_mod, "find_profile_name_for_host", lambda _workspace: None)
        for key in [k for k in os.environ if k.startswith("DATABRICKS_BEARER")]:
            monkeypatch.delenv(key, raising=False)
        # Run the real timed wrapper and the real memo/single-flight machinery; only the CLI
        # subprocess is faked. configure's own fetch below is the production one at
        # `configure_shared_state`'s gateway probe, which overlaps the speculation.
        monkeypatch.setattr(cli_mod, "get_databricks_token", db_mod.get_databricks_token)
        monkeypatch.setattr(
            cli_mod, "fetch_databricks_token_untimed", db_mod.fetch_databricks_token_untimed
        )

        def configure_hook():
            assert cli_fetch_started.wait(self.WAIT_SECONDS), "speculation never fetched"
            assert cli_mod.get_databricks_token(MINIMAL_STATE["workspace"], None) == "token"

        try:
            calls = self._invoke_with_overlapped_catalog(
                monkeypatch,
                managed=None,
                expect_catalog_start=False,
                configure_hook=configure_hook,
                real_speculation_fetch=True,
            )
        finally:
            db_mod.clear_databricks_token_cache()

        assert calls["result"].exit_code == 0, calls["result"].output
        assert len(calls["catalog_calls"]) == 1
        [(value, labels)] = metric_observations(
            metrics_recorder, metrics_mod.DATABRICKS_TOKEN_FETCH_DURATION_MS
        )
        assert labels["in_process_cache_hit"] is False
        assert labels["token_source"] == "cli"
        assert value >= 100

    @pytest.mark.parametrize(
        "configure_returns",
        [
            {"profile": "resolved-profile"},
            {"workspace": "https://other.example.com"},
            {"workspace_id": "111"},
        ],
        ids=["profile", "workspace", "workspace_id"],
    )
    def test_changed_state_refetches_serially(self, monkeypatch, configure_returns):
        """configure_shared_state can resolve a different profile, workspace or workspace id
        than the one the speculation tokenized for; the result must not be reused then."""
        calls = self._invoke_with_overlapped_catalog(
            monkeypatch, managed=None, configure_returns=configure_returns
        )

        assert calls["result"].exit_code == 0, calls["result"].output
        assert len(calls["catalog_calls"]) == 2
        # The speculation tokenized for and queried the launch's original workspace even though
        # configure resolved a different one; its result is dropped, not reused.
        speculative_workspace = calls["catalog_calls"][0][1][0]
        assert speculative_workspace == MINIMAL_STATE["workspace"]
        assert calls["token_calls"][0][0] == (speculative_workspace, None)
        assert calls["catalog_calls"][1][1][0] == configure_returns.get(
            "workspace", MINIMAL_STATE["workspace"]
        )

    def test_speculative_catalog_error_refetches_with_live_token(
        self, monkeypatch, metrics_recorder
    ):
        calls = self._invoke_with_overlapped_catalog(
            monkeypatch, managed=None, catalog_error_once="HTTP 401 Unauthorized"
        )

        assert calls["result"].exit_code == 0, calls["result"].output
        assert len(calls["catalog_calls"]) == 2
        assert "main.default.claude-sonnet-5" in (
            calls["configure"].call_args.kwargs["picker_catalog"].model_ids
        )
        # The definitive auth failure was reported as handled before the refetch.
        [(count, labels)] = metric_observations(metrics_recorder, metrics_mod.UG_CLI_ERROR)
        assert count == 1
        assert labels["operation"] == metrics_mod.MODELS_LIST_OPERATION
        assert labels["continued_with_fallback"] is True

    def test_speculative_token_failure_falls_back_to_the_serial_fetch(
        self, monkeypatch, metrics_recorder
    ):
        """A background token failure must not fail the launch: the join falls back to the
        serial fetch on the live token."""
        # The token failure kills the speculation before any catalog request, so configure
        # cannot see one start.
        calls = self._invoke_with_overlapped_catalog(
            monkeypatch,
            managed=None,
            token_error=RuntimeError("Databricks CLI returned no access token"),
            expect_catalog_start=False,
        )

        assert calls["result"].exit_code == 0, calls["result"].output
        assert len(calls["catalog_calls"]) == 1
        # The raised exception is the background token fetch, reported under its operation.
        [(count, labels)] = metric_observations(metrics_recorder, metrics_mod.UG_CLI_ERROR)
        assert count == 1
        assert labels["operation"] == metrics_mod.DATABRICKS_TOKEN_FETCH_OPERATION
        assert labels["continued_with_fallback"] is True
        assert "main.default.claude-sonnet-5" in (
            calls["configure"].call_args.kwargs["picker_catalog"].model_ids
        )

    def test_expected_login_miss_falls_back_without_an_error_report(
        self, monkeypatch, metrics_recorder
    ):
        """A no-reauth speculation miss on missing credentials is expected: configure's auth
        step performs the login, so the join falls back without reporting a token-fetch
        failure; other failures still report."""
        calls = self._invoke_with_overlapped_catalog(
            monkeypatch,
            managed=None,
            token_error=db_mod.DatabricksLoginRequiredError(
                "Databricks CLI returned no access token"
            ),
            expect_catalog_start=False,
        )

        assert calls["result"].exit_code == 0, calls["result"].output
        assert len(calls["catalog_calls"]) == 1
        assert metric_observations(metrics_recorder, metrics_mod.UG_CLI_ERROR) == []
        assert "main.default.claude-sonnet-5" in (
            calls["configure"].call_args.kwargs["picker_catalog"].model_ids
        )

    def test_persistent_403_makes_exactly_one_request(self, monkeypatch):
        """A non-auth catalog failure would fail a live-token fetch the same way, so the
        speculative result is kept instead of doubling the request on every launch."""
        calls = self._invoke_with_overlapped_catalog(
            monkeypatch, managed=None, catalog_error_msg="HTTP 403 Forbidden"
        )

        assert calls["result"].exit_code == 0, calls["result"].output
        assert len(calls["catalog_calls"]) == 1

    def test_auto_picker_starts_no_unmanaged_catalog(self, monkeypatch):
        monkeypatch.setattr(cli_mod.smart_routing_config, "auto_mode_enabled", lambda: True)
        monkeypatch.setattr(cli_mod, "_routes_launch", lambda *a, **k: True)

        calls = self._invoke_with_overlapped_catalog(
            monkeypatch, managed=None, auto_picker=True, expect_catalog_start=False
        )

        assert calls["result"].exit_code == 0, calls["result"].output
        assert calls["catalog_calls"] == []

    def test_relayed_provider_launch_starts_no_catalog(self, monkeypatch):
        calls = self._invoke_with_overlapped_catalog(
            monkeypatch,
            managed=None,
            persisted_provider="main.default.relay",
            relayed=True,
            expect_catalog_start=False,
        )

        assert calls["result"].exit_code == 0, calls["result"].output
        assert calls["catalog_calls"] == []

    def test_catalog_error_still_fails_the_launch(self, monkeypatch):
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"unity_catalog_location": "main.default"}}
            }
        }
        calls = self._invoke_with_overlapped_catalog(
            monkeypatch,
            managed=managed,
            catalog_error_msg="HTTP 403 Forbidden",
        )

        assert calls["result"].exit_code == 1
        assert "Could not discover Claude models for Unity Catalog location main.default" in (
            calls["result"].output
        )
        assert len(calls["catalog_calls"]) == 1


def test_claude_launch_keeps_catalog_out_of_persisted_state():
    with _launch_policy_patches(None) as calls:
        catalog = db_mod.AnthropicModelCatalog(
            model_ids=["catalog-model"],
            model_id_to_display_name={},
            raw_models=[
                {"id": "catalog-model", "extra": "catalog-only", "sentinel": "test-secret"}
            ],
            request_identity="fixture-digest",
        )
        calls["list_catalog"].return_value = catalog

        def launch(_tool, state, _args, *, options):
            assert options.claude_gateway_catalog is catalog
            real_save_state(state)
            persisted = state_mod.STATE_PATH.read_text()
            assert "test-secret" not in persisted
            assert "catalog-only" not in persisted

        calls["launch"].side_effect = launch
        result = runner.invoke(app, ["claude"])

    assert result.exit_code == 0, result.output
    real_save_state(calls["state"])
    assert state_mod.load_state()["workspace"] == calls["state"]["workspace"]


class TestSpeculativePickerCatalogJoin:
    """The speculation's join drops the result unless the launch identity and the catalog
    scope it started with still match; None sends that caller to the serial fetch."""

    def test_result_requires_the_started_scope(self, monkeypatch):
        monkeypatch.setattr(cli_mod, "fetch_databricks_token_untimed", lambda *_a, **_k: "token")
        catalog_calls: list[tuple[str, dict]] = []

        def fake_catalog(workspace, _token, **kwargs):
            catalog_calls.append((workspace, kwargs))
            return db_mod.AnthropicModelCatalog(
                model_ids=["main.default.claude-sonnet-5"], model_id_to_display_name={}
            )

        monkeypatch.setattr(cli_mod, "list_anthropic_model_catalog", fake_catalog)
        state = dict(MINIMAL_STATE)
        speculation = cli_mod._SpeculativePickerCatalog.start(
            state, None, parent_schema="main.default"
        )
        speculation.future.result()

        assert speculation.result(state, None, parent_schema="main.default") is not None
        # A join for a different Unity Catalog location must not reuse the speculation.
        assert speculation.result(state, None, parent_schema="other.default") is None
        assert catalog_calls == [
            ("https://example.databricks.com", {"parent_schema": "main.default"})
        ]


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ("route-subagent-mod", {"deny": orchestrator.INSTALLED_SKILL_SPAWN_DENIAL}),
        (
            "route-subagent",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": orchestrator.INSTALLED_SKILL_SPAWN_DENIAL,
                }
            },
        ),
    ],
)
def test_claude_hook_refuses_an_installed_skill_spawn_without_a_router_token(event, expected):
    spawn = json.dumps(
        {
            "session_id": "s1",
            "tool_name": "Agent",
            "tool_input": {"subagent_type": "ug-smart-router:sonnet", "prompt": "do it"},
        }
    )
    with (
        patch("ucode.cli._router_hook_token", return_value=None) as token,
        patch("ucode.smart_routing.v2.smart_routing_enabled", return_value=True),
        patch("ucode.smart_routing.orchestrator.enabled", return_value=True),
        patch("ucode.smart_routing.orchestrator.installed_skill_active", return_value=True),
    ):
        result = runner.invoke(
            app,
            ["claude-router-hook", event, "--host", "https://example.com"],
            input=spawn,
        )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == expected
    token.assert_not_called()


def test_claude_hook_routes_when_the_orchestrator_is_off():
    spawn = json.dumps(
        {
            "session_id": "s1",
            "tool_name": "Agent",
            "tool_input": {"subagent_type": "ug-smart-router:sonnet", "prompt": "do it"},
        }
    )
    with (
        patch("ucode.cli._router_hook_token", return_value=None) as token,
        patch("ucode.smart_routing.v2.smart_routing_enabled", return_value=True),
        patch("ucode.smart_routing.orchestrator.enabled", return_value=False),
        patch("ucode.smart_routing.orchestrator.installed_skill_active", return_value=True),
    ):
        result = runner.invoke(
            app,
            ["claude-router-hook", "route-subagent-mod", "--host", "https://example.com"],
            input=spawn,
        )
    # No refusal: the hook goes on to the router, which here has no token to answer with.
    assert result.exit_code == 0, result.output
    assert result.output == ""
    token.assert_called_once()


class TestForceAgentConfigCli:
    def test_status_flag_sets_and_resets_force_agent_config(self):
        import ucode.managed_config as mc_mod

        seen: list[bool] = []

        def fake_status():
            seen.append(mc_mod.force_agent_config_enabled())

        with patch("ucode.cli.status", side_effect=fake_status):
            result = runner.invoke(app, ["status", "--force-agent-config"])

        assert result.exit_code == 0, result.output
        assert seen == [True]
        assert mc_mod.force_agent_config_enabled() is False

    def test_claude_flag_sets_and_resets_force_agent_config(self):
        import ucode.managed_config as mc_mod

        seen: list[tuple[bool, str | None]] = []

        def fake_launch(*args, **kwargs):
            seen.append(
                (mc_mod.force_agent_config_enabled(), os.environ.get("UG_FORCE_AGENT_CONFIG"))
            )

        with patch("ucode.cli._launch_tool", side_effect=fake_launch):
            result = runner.invoke(app, ["claude", "--force-agent-config"])

        assert result.exit_code == 0, result.output
        assert seen == [(True, "1")]
        assert mc_mod.force_agent_config_enabled() is False
        assert "UG_FORCE_AGENT_CONFIG" not in os.environ

    def test_codex_flag_sets_and_resets_force_agent_config(self):
        import ucode.managed_config as mc_mod

        seen: list[bool] = []

        def fake_launch(*args, **kwargs):
            seen.append(mc_mod.force_agent_config_enabled())

        with patch("ucode.cli._launch_tool", side_effect=fake_launch):
            result = runner.invoke(app, ["codex", "--force-agent-config"])

        assert result.exit_code == 0, result.output
        assert seen == [True]
        assert mc_mod.force_agent_config_enabled() is False

    def test_configure_flag_sets_and_resets_force_agent_config(self):
        import ucode.managed_config as mc_mod

        seen: list[bool] = []

        def fake_configure(*args, **kwargs):
            seen.append(mc_mod.force_agent_config_enabled())

        with (
            patch("ucode.cli.configure_workspace_command", side_effect=fake_configure),
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.save_requested_mdm_os"),
            patch("ucode.cli.save_config_scope"),
        ):
            result = runner.invoke(app, ["configure", "--user", "--force-agent-config"])

        assert result.exit_code == 0, result.output
        assert seen == [True]
        assert mc_mod.force_agent_config_enabled() is False

    @pytest.mark.parametrize("scope", [[], ["--global"], ["--user"]])
    def test_configure_scopes_see_force_agent_config(self, scope):
        import ucode.managed_config as mc_mod

        seen: list[bool] = []

        def record(*args, **kwargs):
            seen.append(mc_mod.force_agent_config_enabled())

        with (
            patch("ucode.cli.configure_workspace_command", side_effect=record),
            patch("ucode.cli._configure_global_from_agent_config", side_effect=record),
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.save_requested_mdm_os"),
            patch("ucode.cli.save_config_scope"),
        ):
            result = runner.invoke(app, ["configure", *scope, "--force-agent-config"])

        assert result.exit_code == 0, result.output
        assert seen and all(seen)
        assert mc_mod.force_agent_config_enabled() is False

    def test_configure_flag_applies_before_a_subcommand(self):
        import ucode.managed_config as mc_mod
        from ucode.cli import configure_app

        seen: list[bool] = []

        @configure_app.command("force-probe")
        def force_probe():
            seen.append(mc_mod.force_agent_config_enabled())

        try:
            result = runner.invoke(app, ["configure", "--force-agent-config", "force-probe"])
        finally:
            configure_app.registered_commands.pop()

        assert result.exit_code == 0, result.output
        assert seen == [True]
        assert mc_mod.force_agent_config_enabled() is False
        assert "UG_FORCE_AGENT_CONFIG" not in os.environ

    def test_flag_and_env_are_restored_when_launch_fails(self):
        import ucode.managed_config as mc_mod

        with patch("ucode.cli._launch_tool", side_effect=RuntimeError("boom")):
            result = runner.invoke(app, ["claude", "--force-agent-config"])

        assert result.exit_code != 0
        assert mc_mod.force_agent_config_enabled() is False
        assert "UG_FORCE_AGENT_CONFIG" not in os.environ

    def test_bare_ug_flag_sets_and_resets_force_agent_config(self):
        import ucode.managed_config as mc_mod

        seen: list[bool] = []

        def fake_default(*args, **kwargs):
            seen.append(mc_mod.force_agent_config_enabled())

        with patch("ucode.cli._launch_managed_default", side_effect=fake_default):
            result = runner.invoke(app, ["--force-agent-config"])

        assert result.exit_code == 0, result.output
        assert seen == [True]
        assert mc_mod.force_agent_config_enabled() is False


class TestLaunchReceipt:
    """A local launch names the coding agent config it applies, and prints nothing when none applies."""

    @pytest.fixture(params=list(CONFIGURE_MODES), autouse=True)
    def configure_mode(self, request, monkeypatch):
        _follow_configure_mode(monkeypatch, request.param)
        return request.param

    def test_launch_names_the_applied_revision(self):
        """Scenario: a workspace config enables Claude, and the user runs `ug claude`.
        Expected: the launch prints the workspace, the config's update time, and its receipt hash."""
        managed = {"update_time": "2026-12-01T09:00:00Z", "enabled_agents": {"claude": {}}}
        workspace = MINIMAL_STATE["workspace"]
        expected = policy_receipt(workspace, managed)
        with _launch_policy_patches(managed):
            result = runner.invoke(app, ["claude"])
        assert result.exit_code == 0, result.output
        line = f"Coding agent config: {workspace} rev 2026-12-01T09:00:00Z ({expected['sha']})"
        assert line in " ".join(result.output.split())

    def test_launch_without_a_workspace_config_prints_no_receipt(self):
        """Scenario: the workspace publishes no config, and the user runs `ug claude`.
        Expected: no receipt line; the existing fail-open note says the launch uses its own settings."""
        with _launch_policy_patches(None):
            result = runner.invoke(app, ["claude"])
        assert result.exit_code == 0, result.output
        assert "Coding agent config" not in result.output
        assert "No managed coding agent config found" in result.output

    def test_launch_without_a_workspace_key_skips_the_receipt(self, monkeypatch):
        """Scenario: the launch's workspace key cannot be computed (nothing is selected), while a
        workspace config applies. Expected: no receipt line and an undisturbed launch — the old
        fallback read the raw workspace and raised when the key was absent."""
        managed = {"update_time": "2026-12-01T09:00:00Z", "enabled_agents": {"claude": {}}}
        monkeypatch.setattr(cli_mod, "state_workspace_key", lambda state: None)
        # Nothing installed on the machine, so the launch keeps the patched state's workspace.
        monkeypatch.setattr("ucode.managed_config.managed_state_workspace", lambda: None)
        with _launch_policy_patches(managed):
            result = runner.invoke(app, ["claude"])
        assert result.exit_code == 0, result.output
        assert "Coding agent config" not in result.output

    def test_quiet_startup_hides_the_receipt_but_normal_launch_shows_it(self, monkeypatch):
        """Scenario: a workspace config applies, once in a Sandbox's quiet ug and once locally.
        Expected: only the local launch prints the receipt; the cloud launcher prints its own."""
        managed = {"update_time": "2026-12-01T09:00:00Z", "enabled_agents": {"claude": {}}}
        with _launch_policy_patches(managed):
            local = runner.invoke(app, ["claude"])
        monkeypatch.setenv(ui.QUIET_STARTUP_ENV, "1")
        with _launch_policy_patches(managed):
            quiet = runner.invoke(app, ["claude"])
        assert local.exit_code == 0 and quiet.exit_code == 0, quiet.output
        assert "Coding agent config:" in local.output
        assert "Coding agent config:" not in quiet.output

    def test_quiet_startup_keeps_the_fail_open_notice(self, monkeypatch):
        """Scenario: a Sandbox's ug launches with quiet startup, and no config is published.
        Expected: the fail-open notice prints as a warning."""
        monkeypatch.setenv(ui.QUIET_STARTUP_ENV, "1")
        with _launch_policy_patches(None):
            result = runner.invoke(app, ["claude"])
        assert result.exit_code == 0, result.output
        assert "Coding agent config" not in result.output
        assert "No managed coding agent config found" in result.output


class TestExternalCodexConfigCatalog:
    @staticmethod
    def _setup_resolver(monkeypatch, tmp_path):
        config = tmp_path / "config.toml"
        profile = tmp_path / "ucode.config.toml"
        profile.write_text('model_provider = "Databricks"\n')
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(cli_mod.codex_agent, "user_mcp_config_path", lambda: config)
        monkeypatch.setattr(cli_mod.codex_agent, "CODEX_CONFIG_PATH", profile)
        monkeypatch.setattr(
            cli_mod.codex_agent, "CODEX_MODEL_CATALOG_PATH", tmp_path / "ug-model-catalog.json"
        )
        monkeypatch.setattr(cli_mod.codex_agent, "codex_managed_config_path", lambda: None)
        monkeypatch.setattr(cli_mod.codex_agent, "_managed_catalog_path", lambda: None)
        return config

    @staticmethod
    def _setup(gateway, monkeypatch, tmp_path):
        real_save_state(
            {
                "workspace": gateway.url,
                "profile": "DEFAULT",
                "available_tools": ["codex"],
                "gateway_verified": TestConfigureSharedStateCachedGatewayVerification._record(),
            }
        )
        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
        monkeypatch.setattr(cli_mod, "save_state", real_save_state)
        monkeypatch.setattr(cli_mod, "ensure_databricks_auth", lambda *_a, **_k: None)
        monkeypatch.setattr(cli_mod, "get_databricks_token", lambda *_a, **_k: "token")
        monkeypatch.setattr(cli_mod, "ensure_bootstrap_dependencies", lambda *_a, **_k: None)
        monkeypatch.setattr(cli_mod, "_fetch_managed_config", lambda *_a, **_k: (None, False))
        monkeypatch.setattr(cli_mod, "_fetch_budget_recommendation", lambda *_a, **_k: None)
        monkeypatch.setattr(cli_mod, "ensure_provider_state", lambda _tool: cli_mod.load_state())
        monkeypatch.setattr(cli_mod, "configure_tool", lambda _tool, state, *_a, **_k: state)
        monkeypatch.setattr(cli_mod, "_reconcile_managed_mcp_on_launch", lambda *_a, **_k: None)
        monkeypatch.setattr(cli_mod, "refresh_downloaded_skills_on_launch", lambda *_a, **_k: None)
        monkeypatch.setattr(cli_mod, "redirect_output_to_stderr", lambda: None)
        monkeypatch.setattr(
            cli_mod.codex_agent,
            "launch_relay_and_routing",
            lambda *_a, **_k: cli_mod.codex_agent.LaunchAuth(False, False, None),
        )
        profile = tmp_path / "ucode.config.toml"
        profile.write_text('model_provider = "Databricks"\n')
        monkeypatch.setattr(cli_mod.codex_agent, "CODEX_CONFIG_PATH", profile)
        monkeypatch.setattr(cli_mod.codex_agent, "codex_managed_config_path", lambda: None)
        monkeypatch.setattr(cli_mod.codex_agent, "agent_version", lambda _binary: "0.180.0")
        monkeypatch.setattr(cli_mod.codex_agent, "_launch_token", lambda *_a, **_k: "token")
        launches = []
        monkeypatch.setattr(cli_mod.codex_agent, "exec_or_spawn", launches.append)
        db_mod.clear_gateway_probe_cache()
        db_mod.clear_model_services_cache()
        return launches

    @pytest.mark.parametrize("first_launch", [False, True])
    def test_external_catalog_cold_and_warm(self, gateways, monkeypatch, tmp_path, first_launch):
        gateway = gateways()
        launches = self._setup(gateway, monkeypatch, tmp_path)
        state = cli_mod.load_state()
        state.pop("gateway_verified", None)
        if first_launch:
            state["available_tools"] = []
        real_save_state(state)
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        catalog = tmp_path / "catalog.json"
        catalog.write_text(json.dumps({"models": [{"slug": "configured-model"}]}))
        (tmp_path / "config.toml").write_text('model_catalog_json = "catalog.json"\n')
        monkeypatch.setattr(cli_mod, "configure_tool", agents.configure_tool)

        cold = runner.invoke(app, ["codex"])
        assert cold.exit_code == 0, cold.output
        assert gateway.probes() and gateway.requests == gateway.probes()
        before = len(gateway.requests)
        db_mod.clear_gateway_probe_cache()
        db_mod.clear_model_services_cache()
        warm = runner.invoke(app, ["codex"])
        assert warm.exit_code == 0, warm.output
        assert len(gateway.requests) == before
        assert json.loads(catalog.read_text())["models"][0]["slug"] == "configured-model"
        assert len(launches) == 2

    @pytest.mark.parametrize("saved_models", [False, True], ids=["empty-state", "stale-state"])
    def test_all_hidden_catalog_discovers_fresh_models_before_routing(
        self, gateways, monkeypatch, tmp_path, saved_models
    ):
        gateway = gateways()
        self._setup(gateway, monkeypatch, tmp_path)
        state = cli_mod.load_state()
        if saved_models:
            state["codex_models"] = ["stale-model"]
        real_save_state(state)
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        catalog = tmp_path / "catalog.json"
        catalog.write_text(json.dumps({"models": [{"slug": "hidden-model", "visibility": "hide"}]}))
        (tmp_path / "config.toml").write_text('model_catalog_json = "catalog.json"\n')
        monkeypatch.setattr(cli_mod, "configure_tool", agents.configure_tool)
        launches = []
        monkeypatch.setattr(
            cli_mod,
            "launch_agent",
            lambda tool, state, args, *, options: launches.append((state, options)),
        )

        result = runner.invoke(app, ["codex", "--enable-smart-routing", "app-server"])

        assert result.exit_code == 0, result.output
        assert any(
            request["path"] == _ModelServicesGateway.PATH and "parent" in request["query"]
            for request in gateway.requests
        )
        [(launched_state, options)] = launches
        assert launched_state["codex_models"] == ["system.ai.gpt-5"]
        assert options.codex_config_catalog is None

    @pytest.mark.parametrize(
        "case",
        [
            "missing",
            "invalid",
            "empty",
            "owned",
            "desktop-symlink",
            "scoped",
            "session",
            "cli",
            "cli-attached",
            "provider",
            "project-provider",
            "profile",
            "managed-provider",
        ],
    )
    def test_unsafe_or_owned_catalog_is_ineligible(self, monkeypatch, tmp_path, case):
        config = self._setup_resolver(monkeypatch, tmp_path)
        if case == "owned":
            catalog = cli_mod.codex_agent.CODEX_MODEL_CATALOG_PATH
        elif case == "desktop-symlink":
            actual = tmp_path / "actual"
            actual.mkdir()
            alias = tmp_path / "alias"
            try:
                alias.symlink_to(actual, target_is_directory=True)
            except OSError:
                pytest.skip("directory symlinks are unavailable")
            monkeypatch.setattr(
                cli_mod.codex_agent, "CODEX_MODEL_CATALOG_PATH", alias / "codex-model-catalog.json"
            )
            catalog = actual / "codex-model-catalog-desktop-relay.json"
        elif case == "scoped":
            catalog = cli_mod.codex_agent._model_catalog_path(
                "https://example.databricks.com", "provider:test"
            )
        elif case == "session":
            catalog = tmp_path / "ug-session-env-test" / "env.models.json"
        else:
            catalog = tmp_path / "catalog.json"
        catalog.parent.mkdir(parents=True, exist_ok=True)
        if case not in {"missing", "owned"}:
            catalog.write_text(
                "{"
                if case == "invalid"
                else json.dumps({"models": [] if case == "empty" else [{"slug": "model"}]})
            )
        config.write_text(f"model_catalog_json = {json.dumps(str(catalog))}\n")
        if case == "project-provider":
            project = tmp_path / "project" / ".codex"
            project.mkdir(parents=True)
            (project / "config.toml").write_text('model_provider = "Other"\n')
            monkeypatch.chdir(project.parent)
        if case == "managed-provider":
            managed = tmp_path / "managed.toml"
            managed.write_text('model_provider = "Other"\n')
            monkeypatch.setattr(cli_mod.codex_agent, "codex_managed_config_path", lambda: managed)
        args = {
            "cli": ["-c", "model_catalog_json=other.json"],
            "cli-attached": ["-cmodel_catalog_json=other.json"],
            "provider": ["-c", 'model_provider="Other"'],
            "profile": ["--profile=other"],
        }.get(case, [])
        assert cli_mod.codex_agent.configured_external_catalog(args) is None

    def test_missing_external_catalog_falls_back_through_launch(
        self, gateways, monkeypatch, tmp_path
    ):
        gateway = gateways()
        self._setup(gateway, monkeypatch, tmp_path)
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        (tmp_path / "config.toml").write_text('model_catalog_json = "missing.json"\n')

        result = runner.invoke(app, ["codex"])

        assert result.exit_code == 0, result.output
        assert gateway.probes() and len(gateway.requests) > len(gateway.probes())

    @pytest.mark.parametrize("saved_models", [False, True])
    def test_late_managed_config_keeps_its_discovery_decision(
        self, gateways, monkeypatch, tmp_path, saved_models
    ):
        gateway = gateways()
        self._setup(gateway, monkeypatch, tmp_path)
        state = cli_mod.load_state()
        state["available_tools"] = []
        if saved_models:
            state["codex_models"] = ["admin-model"]
        real_save_state(state)
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        (tmp_path / "catalog.json").write_text(json.dumps({"models": [{"slug": "external"}]}))
        (tmp_path / "config.toml").write_text('model_catalog_json = "catalog.json"\n')
        policy = {"enabled_agents": {"codex": {"model_config": {"default_model": "admin-model"}}}}
        replies = iter([(None, False), (policy, False)])
        monkeypatch.setattr(cli_mod, "databricks_cli_installed", lambda: True)
        monkeypatch.setattr(cli_mod, "_fetch_managed_config", lambda *_a, **_k: next(replies))
        configure_calls = []
        configure_shared_state = cli_mod.configure_shared_state

        def configure_once_per_stage(*args, **kwargs):
            configure_calls.append(kwargs)
            return configure_shared_state(*args, **kwargs)

        monkeypatch.setattr(cli_mod, "configure_shared_state", configure_once_per_stage)

        result = runner.invoke(app, ["codex"])

        assert result.exit_code == 0, result.output
        assert len(configure_calls) == 2
        assert gateway.probes()
        assert (len(gateway.requests) > len(gateway.probes())) is not saved_models

    def test_codex_home_profile_is_not_the_ug_launch_profile(self, monkeypatch, tmp_path):
        self._setup_resolver(monkeypatch, tmp_path)
        home = tmp_path / "private-home"
        home.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(home))
        (home / "catalog.json").write_text(json.dumps({"models": [{"slug": "selected"}]}))
        (home / "other.json").write_text(json.dumps({"models": [{"slug": "other"}]}))
        (home / "config.toml").write_text('model_catalog_json = "catalog.json"\n')
        (home / "ucode.config.toml").write_text('model_catalog_json = "other.json"\n')
        monkeypatch.setattr(
            cli_mod.codex_agent, "user_mcp_config_path", lambda: home / "config.toml"
        )

        catalog = cli_mod.codex_agent.configured_external_catalog([])

        assert catalog is not None
        assert catalog.path == home / "catalog.json"

    @pytest.mark.parametrize(
        ("visibility", "expected"),
        [
            pytest.param(None, ["implicit-model"], id="visibility-omitted"),
            pytest.param("hide", None, id="hidden-only"),
            pytest.param("list", ["shown-model"], id="listed"),
        ],
    )
    def test_only_visible_models_are_routing_candidates(
        self, monkeypatch, tmp_path, visibility, expected
    ):
        config = self._setup_resolver(monkeypatch, tmp_path)
        row = (
            {"slug": "implicit-model"}
            if visibility is None
            else {
                "slug": "shown-model" if visibility == "list" else "hidden-model",
                "visibility": visibility,
            }
        )
        rows = [row]
        (tmp_path / "catalog.json").write_text(json.dumps({"models": rows}))
        config.write_text('model_catalog_json = "catalog.json"\n')

        catalog = cli_mod.codex_agent.configured_external_catalog([])

        assert (catalog.models if catalog else None) == expected

    def test_attached_catalog_override_is_consistent(self, monkeypatch, tmp_path):
        config = self._setup_resolver(monkeypatch, tmp_path)
        (tmp_path / "catalog.json").write_text(
            json.dumps({"models": [{"slug": "configured-model"}]})
        )
        config.write_text('model_catalog_json = "catalog.json"\n')
        args = ["-cmodel_catalog_json=caller.json"]

        assert cli_mod.codex_agent.configured_external_catalog(args) is None
        config.write_text("")
        monkeypatch.setattr(cli_mod.codex_agent, "codex_system_config_path", lambda: None)
        assert cli_mod.codex_agent._catalog_supplied_below_launch(args)


class TestCodexInteractiveInitialPrompts:
    @pytest.mark.parametrize("word, routed", [("refactor", True), ("future-command", False)])
    def test_first_launch_discovers_commands_after_install(
        self, tmp_path, monkeypatch, word, routed
    ):
        import shutil

        from tests.conftest import isolate_cli_env, write_fake_executable
        from ucode import codex_prompt

        isolate_cli_env(monkeypatch, tmp_path)
        monkeypatch.setattr(codex_prompt.subprocess_cross_os, "shutil", shutil)
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", smart_routing_config.SUBAGENT_ORCH_V0)
        monkeypatch.setattr(cli_mod.codex_agent, "agent_version", lambda *_a: "0.179.0")

        def install(*args, **kwargs):
            write_fake_executable(
                tmp_path,
                "codex",
                'assert sys.argv[1:] == ["--help"]\n'
                'print("Commands:\\n  future-command  Example\\n\\nArguments:")',
            )

        before = _routing_env()
        codex_prompt._native_commands.cache_clear()
        try:
            with _launch_policy_patches(None) as calls:
                cli_mod.ensure_bootstrap_dependencies.side_effect = install
                result = runner.invoke(app, ["codex", "--", word])
            assert result.exit_code == 0, result.output
            launch = calls["launch"].call_args
            assert launch.args[2] == [word]
            assert launch.kwargs["options"].launch_smart_routing is routed
            assert _routing_env() == before
        finally:
            codex_prompt._native_commands.cache_clear()

    @pytest.mark.parametrize(
        "args,forwarded",
        [
            (["summarize the diff"], ["summarize the diff"]),
            (["--", "summarize the diff"], ["summarize the diff"]),
            (
                ["--", "--dangerously-bypass-hook-trust", "--approve-for-me", "summarize the diff"],
                ["--dangerously-bypass-hook-trust", "--approve-for-me", "summarize the diff"],
            ),
            (
                ["--dangerously-bypass-hook-trust", "--", "summarize the diff"],
                ["--dangerously-bypass-hook-trust", "summarize the diff"],
            ),
            (
                [
                    "--dangerously-bypass-hook-trust",
                    "-c",
                    "developer_instructions=isaac",
                    "--",
                    "summarize the diff",
                ],
                [
                    "--dangerously-bypass-hook-trust",
                    "-c",
                    "developer_instructions=isaac",
                    "summarize the diff",
                ],
            ),
            (["--", "--add-dir=/work", "initial prompt"], ["--add-dir=/work", "initial prompt"]),
            (["--", "--", "exec"], ["--", "exec"]),
            (["--", "--", "--help"], ["--", "--help"]),
        ],
    )
    @pytest.mark.parametrize("disabled", [False, True])
    def test_real_launch_options_preserve_prompt_and_routing(
        self, monkeypatch, args, forwarded, disabled
    ):
        version = smart_routing_config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1_ROUTED_EFFORT_V0
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", version)
        monkeypatch.setattr(cli_mod.codex_agent, "agent_version", lambda *_a: "0.179.0")
        before = _routing_env()
        with _launch_policy_patches(None) as calls:
            result = runner.invoke(
                app, ["codex", *(["--disable-smart-routing"] if disabled else []), *args]
            )
        assert result.exit_code == 0, result.output
        launch = calls["launch"].call_args
        assert launch.args[2] == forwarded
        assert launch.kwargs["options"].launch_smart_routing is (not disabled)
        assert _routing_env() == before

    @pytest.mark.parametrize(
        "command", ["exec", "e", "review", "app", "doctor", "help", "resume", "fork"]
    )
    def test_ug_separator_does_not_turn_native_command_into_prompt(self, monkeypatch, command):
        monkeypatch.setenv(
            "SMART_ROUTER_CONFIG_VERSION",
            smart_routing_config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1_ROUTED_EFFORT_V0,
        )
        monkeypatch.setattr(cli_mod.codex_agent, "agent_version", lambda *_a: "0.179.0")
        with _launch_policy_patches(None) as calls, patch("ucode.cli.redirect_output_to_stderr"):
            result = runner.invoke(app, ["codex", "--", command])
        assert result.exit_code == 0, result.output
        assert calls["launch"].call_args.kwargs["options"].launch_smart_routing is (
            command in {"exec", "e", "resume", "fork"}
        )


@pytest.mark.parametrize("model_arg", ["-mpinned", "-m=pinned"])
def test_initial_prompt_attached_model_keeps_first_prompt_routing_off(monkeypatch, model_arg):
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    options = cli_mod._launch_options(
        "codex",
        [model_arg, "initial prompt"],
        smart_routing_enabled=True,
        explicit_prompt=False,
        user_pinned_model=None,
        provider=None,
    )
    assert options.launch_smart_routing is False


@pytest.mark.parametrize("option", ["--worktree"])
def test_native_only_prompt_options_warn_and_keep_original_launch(monkeypatch, option):
    monkeypatch.setenv(
        "SMART_ROUTER_CONFIG_VERSION",
        smart_routing_config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1_ROUTED_EFFORT_V0,
    )
    with _launch_policy_patches(
        {"enabled_agents": {"codex": {"smart_routing_enabled": True}}}
    ) as calls:
        result = runner.invoke(app, ["codex", "--", option, "initial prompt"])
    assert result.exit_code == 0, result.output
    assert calls["launch"].call_args.args[2] == [option, "initial prompt"]
    assert calls["launch"].call_args.kwargs["options"].launch_smart_routing is False
    assert "without smart routing" in " ".join(result.output.split())
