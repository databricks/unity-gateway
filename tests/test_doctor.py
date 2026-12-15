"""Tests for `ucode doctor` — check classification and the fix-apply flow."""

from __future__ import annotations

from unittest.mock import patch

import ucode.doctor as doctor_mod
from ucode.databricks import MIN_DATABRICKS_CLI_VERSION
from ucode.doctor import (
    Check,
    Suggestion,
    _check_agent_clis,
    _check_anthropic_env_collision,
    _check_databricks_auth,
    _check_databricks_cli,
    _check_npm,
    _check_uv,
    _check_workspace,
    doctor,
)


class TestUvCheck:
    def test_ok_when_present(self):
        with patch.object(doctor_mod.shutil, "which", return_value="/usr/bin/uv"):
            check = _check_uv()
        assert check.status == "ok"
        assert check.suggestion is None

    def test_error_when_missing(self):
        with patch.object(doctor_mod.shutil, "which", return_value=None):
            check = _check_uv()
        assert check.status == "error"


class TestNpmCheck:
    def test_ok_when_present(self):
        with patch.object(doctor_mod.shutil, "which", return_value="/usr/bin/npm"):
            assert _check_npm().status == "ok"

    def test_warn_when_missing(self):
        with patch.object(doctor_mod.shutil, "which", return_value=None):
            assert _check_npm().status == "warn"


class TestDatabricksCliCheck:
    def test_error_and_install_suggestion_when_missing(self):
        with patch.object(doctor_mod, "databricks_cli_installed", return_value=False):
            check = _check_databricks_cli()
        assert check.status == "error"
        assert check.suggestion is not None
        assert "Install" in check.suggestion.prompt

    def test_warn_and_upgrade_suggestion_when_below_floor(self):
        # A public-preview build below the aitools floor: recommend an upgrade,
        # not a hard failure.
        old = (MIN_DATABRICKS_CLI_VERSION[0], MIN_DATABRICKS_CLI_VERSION[1] - 1, 0)
        with (
            patch.object(doctor_mod, "databricks_cli_installed", return_value=True),
            patch.object(doctor_mod, "databricks_cli_version", return_value=old),
        ):
            check = _check_databricks_cli()
        assert check.status == "warn"
        assert check.suggestion is not None
        assert "Upgrade" in check.suggestion.prompt

    def test_ok_when_at_or_above_floor(self):
        with (
            patch.object(doctor_mod, "databricks_cli_installed", return_value=True),
            patch.object(
                doctor_mod, "databricks_cli_version", return_value=MIN_DATABRICKS_CLI_VERSION
            ),
        ):
            check = _check_databricks_cli()
        assert check.status == "ok"
        assert check.suggestion is None

    def test_warn_when_version_unreadable(self):
        with (
            patch.object(doctor_mod, "databricks_cli_installed", return_value=True),
            patch.object(doctor_mod, "databricks_cli_version", return_value=None),
        ):
            check = _check_databricks_cli()
        assert check.status == "warn"
        assert check.suggestion is None


class TestWorkspaceCheck:
    def test_ok_when_configured(self):
        with patch.object(doctor_mod, "load_state", return_value={"workspace": "https://ws"}):
            check = _check_workspace()
        assert check.status == "ok"
        assert "https://ws" in check.detail

    def test_warn_when_unconfigured(self):
        with patch.object(doctor_mod, "load_state", return_value={}):
            assert _check_workspace().status == "warn"


class TestAgentCliChecks:
    def test_missing_binary_offers_install(self):
        state = {"available_tools": ["claude"]}
        with (
            patch.object(doctor_mod, "load_state", return_value=state),
            patch.object(doctor_mod, "tool_binary_installed", return_value=False),
        ):
            checks = _check_agent_clis()
        assert len(checks) == 1
        assert checks[0].status == "warn"
        assert checks[0].suggestion is not None

    def test_compatible_agents_are_ok_without_registry_checks(self):
        state = {"available_tools": ["claude", "codex", "opencode", "gemini", "pi", "copilot"]}
        with (
            patch.object(doctor_mod, "load_state", return_value=state),
            patch.object(doctor_mod, "tool_binary_installed", return_value=True),
            patch.object(doctor_mod, "tool_version_error", return_value=None),
            patch("subprocess.run", side_effect=AssertionError("must not query npm")),
        ):
            checks = _check_agent_clis()
        assert len(checks) == 6
        assert all(check.status == "ok" and check.suggestion is None for check in checks)

    def test_only_below_minimum_agent_offers_upgrade(self):
        state = {"available_tools": ["claude", "opencode"]}
        with (
            patch.object(doctor_mod, "load_state", return_value=state),
            patch.object(doctor_mod, "tool_binary_installed", return_value=True),
            patch.object(doctor_mod, "tool_version_error", side_effect=[None, "version too old"]),
            patch.object(doctor_mod, "update_tool_binary", return_value=True) as update,
        ):
            checks = _check_agent_clis()
            assert checks[0].suggestion is None
            assert checks[1].status == "warn"
            assert checks[1].detail == "version too old"
            assert checks[1].suggestion.prompt == "Upgrade OpenCode to meet the required version?"
            assert checks[1].suggestion.apply() is True
        update.assert_called_once_with("opencode")

    def test_unknown_tool_is_skipped(self):
        state = {"available_tools": ["not-a-real-tool"]}
        with patch.object(doctor_mod, "load_state", return_value=state):
            assert _check_agent_clis() == []


class TestCopilotModelsCheck:
    def test_skipped_when_copilot_is_not_configured(self):
        with patch.object(doctor_mod, "load_state", return_value={"available_tools": ["claude"]}):
            assert doctor_mod._check_copilot_models() is None

    def test_counts_models_per_provider(self):
        state = {
            "available_tools": ["copilot"],
            "copilot_catalog": {"models": ["system.ai.claude-sonnet-4-6", "system.ai.gpt-5-4"]},
        }
        with patch.object(doctor_mod, "load_state", return_value=state):
            check = doctor_mod._check_copilot_models()

        assert check is not None
        assert check.status == "ok"
        assert check.detail == "2 models (1 databricks, 1 databricks-responses)"

    def test_counts_the_managed_list_launch_registers(self):
        state = {
            "workspace": "https://ws.databricks.com",
            "available_tools": ["copilot"],
            "copilot_catalog": {"models": ["system.ai.claude-sonnet-4-6", "system.ai.gpt-5-4"]},
        }
        managed = {
            "enabled_agents": {
                "copilot": {"model_config": {"model_services": ["system.ai.gpt-5-4-mini"]}}
            }
        }
        with (
            patch.object(doctor_mod, "load_state", return_value=state),
            patch.object(doctor_mod, "load_managed_state", return_value=managed),
        ):
            check = doctor_mod._check_copilot_models()

        assert check is not None
        assert check.detail == "1 models (1 databricks-responses)"

    def test_warns_when_nothing_is_usable(self):
        state = {"available_tools": ["copilot"], "copilot_catalog": {"models": []}}
        with patch.object(doctor_mod, "load_state", return_value=state):
            check = doctor_mod._check_copilot_models()

        assert check is not None
        assert check.status == "warn"
        assert "ug configure --agents copilot" in check.detail


class TestCopilotAppCheck:
    STATE = {"workspace": "https://ws.databricks.com", "available_tools": ["copilot"]}

    def _check(self, app_status, *, runtime=None, blocks=()):
        from ucode.agents.desktop import setup as desktop_setup

        with (
            patch.object(doctor_mod, "load_state", return_value=self.STATE),
            patch.object(doctor_mod, "load_managed_state", return_value=None),
            patch.object(desktop_setup, "copilot_app_status", return_value=app_status),
            patch.object(desktop_setup, "copilot_app_runtime_version", return_value=runtime),
            patch.object(desktop_setup, "copilot_app_managed_blocks", return_value=list(blocks)),
        ):
            return doctor_mod._check_copilot_app()

    def test_skipped_without_the_app_or_copilot(self):
        assert self._check(None) is None
        with patch.object(doctor_mod, "load_state", return_value={"available_tools": ["claude"]}):
            assert doctor_mod._check_copilot_app() is None

    def test_registered_models_are_ok(self):
        from ucode.agents.desktop.setup import CopilotAppStatus

        check = self._check(
            CopilotAppStatus("plugin installed, models registered (app 1.6.2)"), runtime="1.0.119-3"
        )

        assert check.status == "ok"
        assert check.detail == (
            "plugin installed, models registered (app 1.6.2), Copilot runtime 1.0.119-3"
        )

    def test_the_managed_inference_url_says_it_is_machine_wide(self):
        from ucode.agents.desktop import copilot_inference_url
        from ucode.agents.desktop.setup import CopilotAppStatus

        check = self._check(
            CopilotAppStatus(
                "plugin installed, models through copilot-seats (copilotInferenceUrl)",
                notes=(copilot_inference_url.MACHINE_WIDE_NOTE,),
            )
        )

        assert check.status == "ok"
        assert check.detail.endswith(copilot_inference_url.MACHINE_WIDE_NOTE)
        assert "every user of this machine" in check.detail

    def test_a_refusal_warns_with_its_reason(self):
        from ucode.agents.desktop.setup import CopilotAppStatus

        warning = "The GitHub Copilot app 1.6.2 doesn't let ug's plugin add the Databricks models."
        check = self._check(
            CopilotAppStatus(
                "plugin installed, models not available in this app version", (warning,)
            )
        )

        assert check.status == "warn"
        assert check.detail.endswith(warning)

    def test_managed_settings_that_can_block_the_plugin_warn(self):
        from ucode.agents.desktop.setup import CopilotAppStatus

        check = self._check(
            CopilotAppStatus("plugin installed, models unknown (app closed)"),
            blocks=["strictKnownMarketplaces"],
        )

        assert check.status == "warn"
        assert "strictKnownMarketplaces" in check.detail


class TestDatabricksAuthCheck:
    def test_none_when_no_workspace(self):
        with patch.object(doctor_mod, "load_state", return_value={}):
            assert _check_databricks_auth() is None

    def test_ok_when_valid(self):
        with (
            patch.object(doctor_mod, "load_state", return_value={"workspace": "https://ws"}),
            patch.object(doctor_mod, "check_databricks_auth", return_value=True),
        ):
            check = _check_databricks_auth()
        assert check.status == "ok"
        assert check.suggestion is None

    def test_warn_and_login_suggestion_when_invalid(self):
        with (
            patch.object(doctor_mod, "load_state", return_value={"workspace": "https://ws"}),
            patch.object(doctor_mod, "check_databricks_auth", return_value=False),
        ):
            check = _check_databricks_auth()
        assert check.status == "warn"
        assert check.suggestion is not None
        assert "Log in" in check.suggestion.prompt

    def test_unrunnable_cli_is_not_reported_as_invalid_credentials(self):
        with (
            patch.object(doctor_mod, "load_state", return_value={"workspace": "https://ws"}),
            patch.object(doctor_mod, "check_databricks_auth", return_value=None),
        ):
            check = _check_databricks_auth()
        assert check.status == "warn"
        assert "could not run" in check.detail
        assert "no valid credentials" not in check.detail
        assert check.suggestion is None

    def test_login_fix_reports_success(self):
        with (
            patch.object(doctor_mod, "load_state", return_value={"workspace": "https://ws"}),
            patch.object(doctor_mod, "check_databricks_auth", return_value=False),
            patch.object(doctor_mod, "has_valid_databricks_auth", return_value=True),
            patch.object(doctor_mod, "run_databricks_login") as login,
        ):
            check = _check_databricks_auth()
            assert check.suggestion.apply() is True
        login.assert_called_once()

    def test_login_fix_reports_failure_when_login_raises(self):
        with (
            patch.object(doctor_mod, "load_state", return_value={"workspace": "https://ws"}),
            patch.object(doctor_mod, "check_databricks_auth", return_value=False),
            patch.object(doctor_mod, "run_databricks_login", side_effect=RuntimeError("nope")),
        ):
            check = _check_databricks_auth()
            assert check.suggestion.apply() is False


class TestAnthropicEnvCollision:
    def test_none_when_unset(self, monkeypatch):
        for var in doctor_mod._CLAUDE_TOKEN_ENV_VARS:
            monkeypatch.delenv(var, raising=False)
        assert _check_anthropic_env_collision() is None

    def test_notes_when_set(self, monkeypatch):
        for var in doctor_mod._CLAUDE_TOKEN_ENV_VARS:
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "secret")
        check = _check_anthropic_env_collision()
        assert check.status == "info"  # advisory: ug blanks it for Claude Code
        assert check.detail == (
            "ANTHROPIC_AUTH_TOKEN is set; Claude Code launched via ug ignores it. To use your own "
            "Databricks token, set DATABRICKS_BEARER or run `ug configure --profile <name> "
            "--use-pat` (re-run `ug configure` if bare `claude` still fails with a 401)"
        )
        # Advisory only — no auto-fix for a parent shell's env.
        assert check.suggestion is None

    def test_blank_value_is_ignored(self, monkeypatch):
        for var in doctor_mod._CLAUDE_TOKEN_ENV_VARS:
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "   ")
        assert _check_anthropic_env_collision() is None


class TestUgCheck:
    def test_reports_version_without_optional_reinstall(self):
        with patch.object(doctor_mod, "ug_version", return_value="1.2.3"):
            check = doctor_mod._check_ug()
        assert "1.2.3" in check.detail
        assert check.suggestion is None


class TestDoctorFlow:
    def _only(self, checks: list[Check]):
        """Run doctor() with a fixed set of checks and a stubbed prompter."""
        return patch.object(doctor_mod, "_gather_checks", return_value=checks)

    def test_applies_fix_when_user_accepts(self):
        applied = []
        suggestion = Suggestion("Fix it?", lambda: applied.append(True) or True)
        check = Check("thing", "warn", "broken", suggestion)
        with (
            self._only([check]),
            patch.object(doctor_mod, "prompt_yes_no_default", return_value=True),
        ):
            rc = doctor()
        assert rc == 0
        assert applied == [True]

    def test_skips_fix_when_user_declines(self):
        applied = []
        suggestion = Suggestion("Fix it?", lambda: applied.append(True) or True)
        check = Check("thing", "warn", "broken", suggestion)
        with (
            self._only([check]),
            patch.object(doctor_mod, "prompt_yes_no_default", return_value=False),
        ):
            doctor()
        assert applied == []

    def test_reports_fix_failure_without_raising(self):
        suggestion = Suggestion("Fix it?", lambda: False)
        check = Check("thing", "error", "broken", suggestion)
        with (
            self._only([check]),
            patch.object(doctor_mod, "prompt_yes_no_default", return_value=True),
            patch.object(doctor_mod, "print_warning") as warn,
        ):
            rc = doctor()
        assert rc == 0
        warn.assert_called()

    def test_ok_check_is_never_prompted(self):
        check = Check("thing", "ok", "healthy", None)
        with (
            self._only([check]),
            patch.object(doctor_mod, "prompt_yes_no_default") as prompt,
        ):
            doctor()
        prompt.assert_not_called()


class TestLegacyEncodingOutput:
    def test_cp1252_console_renders_ascii_badges_instead_of_raising(self):
        import io

        from rich.console import Console

        import ucode.ui as ui_mod

        buffer = io.BytesIO()
        cp1252_console = Console(file=io.TextIOWrapper(buffer, encoding="cp1252"), highlight=False)
        checks = [
            doctor_mod.Check("uv", "ok", "found on PATH"),
            doctor_mod.Check("npm", "error", "not installed"),
        ]
        with (
            patch.object(ui_mod, "console", cp1252_console),
            patch.object(doctor_mod, "console", cp1252_console),
            patch.object(doctor_mod, "_gather_checks", return_value=checks),
        ):
            doctor_mod.doctor()
        cp1252_console.file.flush()

        output = buffer.getvalue().decode("cp1252")
        assert "+ uv: found on PATH" in output
        assert "x npm: not installed" in output


class TestManagedRelayedService:
    def _state(self, monkeypatch, service, lookup):
        monkeypatch.setattr(doctor_mod, "_managed_claude_provider_service", lambda: service)
        monkeypatch.setattr(
            doctor_mod, "load_state", lambda: {"workspace": "https://ws.example.com"}
        )
        monkeypatch.setattr(doctor_mod, "get_databricks_token", lambda workspace, profile: "tok")
        monkeypatch.setattr(doctor_mod, "get_model_provider_service", lambda *a: lookup)

    def test_relayed_service_in_machine_file_warns_and_names_revert(self, monkeypatch):
        self._state(monkeypatch, "main.relay.sub", ({"relayed": True}, None))
        check = doctor_mod._check_managed_relayed_service()
        assert check is not None
        assert check.status == "warn"
        assert "sudo ug revert" in check.detail

    def test_api_key_service_in_machine_file_is_not_reported(self, monkeypatch):
        self._state(monkeypatch, "main.direct.key", ({"relayed": False}, None))
        assert doctor_mod._check_managed_relayed_service() is None

    def test_unreadable_lookup_is_reported_as_unverified(self, monkeypatch):
        self._state(monkeypatch, "main.relay.sub", (None, "HTTP 403 Forbidden"))
        check = doctor_mod._check_managed_relayed_service()
        assert check is not None
        assert check.status == "info"
        assert "could not check" in check.detail

    def test_no_service_in_machine_file_makes_no_lookup(self, monkeypatch):
        monkeypatch.setattr(doctor_mod, "_managed_claude_provider_service", lambda: None)

        def no_lookup(*_a):
            raise AssertionError("no lookup without a service")

        monkeypatch.setattr(doctor_mod, "get_model_provider_service", no_lookup)
        assert doctor_mod._check_managed_relayed_service() is None

    def test_service_header_is_read_from_the_managed_file(self, monkeypatch, tmp_path):
        import json

        path = tmp_path / "managed-settings.json"
        path.write_text(
            json.dumps(
                {
                    "env": {
                        "ANTHROPIC_CUSTOM_HEADERS": "x-databricks-use-coding-agent-mode: true\n"
                        "Databricks-Model-Provider-Service: main.relay.sub"
                    }
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(doctor_mod.claude_agent, "_managed_settings_path", lambda: path)
        assert doctor_mod._managed_claude_provider_service() == "main.relay.sub"
