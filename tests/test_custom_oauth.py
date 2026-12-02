"""Tests for the hidden custom-client OAuth feature."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

import pytest
from databricks.sdk import oauth
from typer.testing import CliRunner

import ucode.cli as cli_mod
import ucode.custom_oauth as custom_oauth_mod
import ucode.databricks as db_mod
from tests.conftest import metric_observations
from ucode import metrics
from ucode.cli import app
from ucode.custom_oauth import (
    _custom_oauth_lock,
    build_custom_auth_token_argv,
    get_custom_client_token,
)

WS = "https://example.databricks.com"
TEST_SCOPES = ("offline_access", "catalog.catalogs:read")
runner = CliRunner()


class TestCustomOAuthLock:
    def test_releases_lock_when_login_fails(self, tmp_path):
        with pytest.raises(ValueError, match="login failed"):
            with _custom_oauth_lock(tmp_path, "http://localhost:8020/callback"):
                raise ValueError("login failed")
        with _custom_oauth_lock(tmp_path, "http://127.0.0.1:8020/other-callback"):
            assert len(list(tmp_path.glob("*.lock"))) == 1


class TestCustomOAuthCliLogin:
    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        monkeypatch.setattr(
            custom_oauth_mod, "ensure_databricks_cli_version", lambda _version: None
        )
        monkeypatch.setattr(custom_oauth_mod, "databricks_cli_path", lambda: "/tools/databricks")
        monkeypatch.setattr(custom_oauth_mod, "external_bearer_configured", lambda: False)
        self.has_auth = Mock(return_value=False)
        self.login = Mock()
        self.fetch_token = Mock(return_value="fresh-token")
        monkeypatch.setattr(custom_oauth_mod, "has_valid_databricks_auth", self.has_auth)
        monkeypatch.setattr(custom_oauth_mod, "run", self.login)
        monkeypatch.setattr(custom_oauth_mod, "get_databricks_token", self.fetch_token)
        self.config = custom_oauth_mod.create_custom_oauth_config("custom-client", TEST_SCOPES)

    @pytest.mark.parametrize(
        ("failure", "message"),
        [
            (
                subprocess.TimeoutExpired("private-command", 180),
                "Custom-client browser sign-in timed out after 180 seconds. "
                "Retry and complete sign-in in the browser.",
            ),
            (
                subprocess.CalledProcessError(1, "private-command"),
                "Custom-client browser sign-in failed. Check the Databricks CLI output and retry.",
            ),
            (
                OSError("private-path"),
                "Custom-client browser sign-in could not start. Check the Databricks CLI installation and retry.",
            ),
        ],
        ids=["timeout", "nonzero-exit", "unavailable-cli"],
    )
    def test_login_failure_is_actionable_without_subprocess_details(self, failure, message):
        self.login.side_effect = failure

        with pytest.raises(RuntimeError) as error:
            custom_oauth_mod.ensure_custom_oauth_cli_token(WS, self.config)

        assert str(error.value) == message
        assert error.value.__cause__ is failure
        self.fetch_token.assert_not_called()
        assert self.login.call_count == 1

    @pytest.mark.parametrize("has_auth", [False, True])
    def test_login_and_cached_auth_return_the_selected_profiles_token(self, has_auth):
        self.has_auth.return_value = has_auth

        assert custom_oauth_mod.ensure_custom_oauth_cli_token(WS, self.config) == "fresh-token"

        self.fetch_token.assert_called_once_with(WS, self.config["profile"])
        assert self.login.call_count == (0 if has_auth else 1)
        if not has_auth:
            assert self.login.call_args.kwargs["timeout"] == 180
            assert self.login.call_args.args[0][-1] == "catalog.catalogs:read"

    def test_keyboard_interrupt_still_cancels_login(self):
        self.login.side_effect = KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            custom_oauth_mod.ensure_custom_oauth_cli_token(WS, self.config)

        self.fetch_token.assert_not_called()

    def test_configure_prints_timeout_guidance_and_exits_cleanly(self, monkeypatch):
        self.login.side_effect = subprocess.TimeoutExpired("private-command", 180)
        monkeypatch.setenv("ENABLE_CUSTOM_OAUTH_FROM_CLI", "1")
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *_args, **_kwargs: None)

        result = runner.invoke(
            app,
            [
                "configure",
                "--agent",
                "claude",
                "--workspace",
                WS,
                "--client-id",
                "custom-client",
                "--scopes",
                ",".join(TEST_SCOPES),
            ],
        )

        assert result.exit_code == 1
        assert "Custom-client browser sign-in timed out" in result.output
        assert "Retry" in result.output
        assert isinstance(result.exception, SystemExit)
        self.fetch_token.assert_not_called()


class TestCustomClientToken:
    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path, monkeypatch):
        monkeypatch.setattr(oauth.TokenCache, "BASE_PATH", str(tmp_path / "oauth"))
        monkeypatch.setenv("DATABRICKS_BEARER", "unrelated-bearer")
        monkeypatch.setattr(db_mod, "run", Mock(side_effect=AssertionError("CLI not expected")))
        monkeypatch.setattr(
            db_mod, "find_profile_name_for_host", Mock(side_effect=AssertionError("No profile"))
        )
        self.endpoints = oauth.OidcEndpoints(
            authorization_endpoint=f"{WS}/oidc/v1/authorize",
            token_endpoint=f"{WS}/oidc/v1/token",
        )
        self.discovery = Mock(return_value=self.endpoints)
        monkeypatch.setattr(oauth, "get_workspace_endpoints", self.discovery)
        self.browser = Mock(return_value=self._credentials("browser-token", "browser-refresh"))
        monkeypatch.setattr(oauth.Consent, "launch_external_browser", self.browser)
        self.refresh = Mock(return_value=self._credentials("refreshed", "rotated-refresh").token())
        monkeypatch.setattr(oauth, "retrieve_token", self.refresh)

    def _credentials(self, access_token, refresh_token):
        return oauth.SessionCredentials(
            token=oauth.Token(
                access_token=access_token,
                token_type="Bearer",
                refresh_token=refresh_token,
                expiry=datetime.now(UTC) + timedelta(hours=1),
            ),
            token_endpoint=self.endpoints.token_endpoint,
            client_id="custom-client",
            redirect_url="http://localhost:8020",
        )

    def _cache(self, workspace=WS, client_id="custom-client"):
        return oauth.TokenCache(
            host=workspace,
            oidc_endpoints=self.endpoints,
            client_id=client_id,
            redirect_url="http://localhost:8020",
            scopes=list(TEST_SCOPES),
        )

    def test_saved_cli_profile_helper_omits_setup_options(self, monkeypatch):
        monkeypatch.setattr("ucode.databricks.ug_binary", lambda: "/tools/ug")

        assert build_custom_auth_token_argv(
            WS,
            {
                "client_id": "custom-client",
                "redirect_url": "http://localhost:8020/callback",
                "scopes": ["offline_access", "model-serving"],
                "profile": "custom-profile",
            },
        ) == [
            "/tools/ug",
            "auth-token",
            "--host",
            WS,
            "--profile",
            "custom-profile",
        ]

    def test_browser_login_uses_custom_client_and_redirect(self, capsys, metrics_recorder):
        redirect_url = "http://localhost:41735/ai-devtools-workspace-oauth"
        token = get_custom_client_token(
            WS, client_id="custom-client", redirect_url=redirect_url, scopes=TEST_SCOPES
        )
        assert token == "browser-token"
        cached = self._cache().load().token()
        assert cached.refresh_token == "browser-refresh"
        output = capsys.readouterr()
        assert output.out == ""
        query = parse_qs(output.err.split("?", 1)[1].strip())
        assert query["client_id"] == ["custom-client"]
        assert query["redirect_uri"] == [redirect_url]
        assert query["scope"][0].split() == list(TEST_SCOPES)

        [(_, token_labels)] = metric_observations(
            metrics_recorder, metrics.DATABRICKS_TOKEN_FETCH_DURATION_MS
        )
        assert token_labels["token_source"] == "sdk"
        assert token_labels["in_process_cache_hit"] is False
        [(_, login_labels)] = metric_observations(
            metrics_recorder, metrics.DATABRICKS_LOGIN_DURATION_MS
        )
        assert login_labels["login_method"] == "sdk"
        assert metrics_recorder.startup_labels["interactive_login"] is True

    def test_reuses_cached_token_without_refresh_or_login(self):
        self._cache().save(self._credentials("cached", "refresh"))
        assert (
            get_custom_client_token(WS + "/", client_id="custom-client", scopes=TEST_SCOPES)
            == "cached"
        )
        self.browser.assert_not_called()
        self.refresh.assert_not_called()

    def test_expired_token_refreshes_with_custom_client_and_saves_rotation(self):
        cached = self._credentials("expired", "old-refresh")
        self._cache().save(cached)
        cache_path = Path(self._cache().filename)
        payload = json.loads(cache_path.read_text())
        payload["token"]["expiry"] = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        cache_path.write_text(json.dumps(payload))
        assert (
            get_custom_client_token(WS, client_id="custom-client", scopes=TEST_SCOPES)
            == "refreshed"
        )
        self.refresh.assert_called_once()
        self.browser.assert_not_called()
        assert self._cache().load().token().refresh_token == "rotated-refresh"

    def test_force_refresh_bypasses_fresh_access_token(self):
        self._cache().save(self._credentials("cached", "refresh"))
        assert (
            get_custom_client_token(
                WS, client_id="custom-client", scopes=TEST_SCOPES, force_refresh=True
            )
            == "refreshed"
        )
        self.refresh.assert_called_once()
        self.browser.assert_not_called()

    def test_refresh_failure_falls_back_to_browser(self, capsys):
        self._cache().save(self._credentials("cached", "revoked-refresh"))
        self.refresh.side_effect = ValueError("sensitive server response")
        assert (
            get_custom_client_token(
                WS, client_id="custom-client", scopes=TEST_SCOPES, force_refresh=True
            )
            == "browser-token"
        )
        self.browser.assert_called_once()
        output = capsys.readouterr()
        assert "Sign in again" in output.err
        assert "sensitive server response" not in output.err

    def test_invalid_redirect_fails_before_network(self):
        with pytest.raises(RuntimeError, match="--redirect-url must be"):
            get_custom_client_token(
                WS,
                client_id="custom-client",
                redirect_url="https://example.com/callback",
                scopes=TEST_SCOPES,
            )
        self.discovery.assert_not_called()

    def test_login_failure_is_actionable_and_does_not_expose_response(self, metrics_recorder):
        self.browser.side_effect = ValueError("sensitive server response")
        with pytest.raises(RuntimeError, match="registered redirect URL") as error:
            get_custom_client_token(WS, client_id="custom-client", scopes=TEST_SCOPES)
        assert "sensitive server response" not in str(error.value)

        [(count, error_labels)] = metric_observations(metrics_recorder, metrics.UG_CLI_ERROR)
        assert count == 1
        assert error_labels["operation"] == metrics.DATABRICKS_LOGIN_OPERATION
        assert "sensitive server response" not in str(list(metrics_recorder.pending))

    @pytest.mark.parametrize("scopes", [["offline_access"], ["catalog.catalogs:read"]])
    def test_api_scopes_are_required(self, scopes):
        with pytest.raises(RuntimeError, match="OAuth scopes|API OAuth scope"):
            get_custom_client_token(WS, client_id="custom-client", scopes=scopes)
        self.discovery.assert_not_called()


class TestCustomClientCommand:
    @pytest.fixture(autouse=True)
    def _no_production_auth(self, monkeypatch):
        monkeypatch.setattr(
            "ucode.cli.get_databricks_token",
            Mock(side_effect=AssertionError("Custom auth must not use production auth")),
        )

    def test_custom_client_dispatches_with_explicit_scopes(self):
        with (
            patch(
                "ucode.cli.load_state",
                return_value={"workspace": "https://ws", "profile": "saved", "use_pat": True},
            ),
            patch("ucode.cli.ensure_pat_bearer") as pat,
            patch(
                "ucode.custom_oauth.get_custom_client_token", return_value="custom-token"
            ) as fetch,
        ):
            result = runner.invoke(
                app,
                [
                    "auth-token",
                    "--client-id",
                    "my-client",
                    "--redirect-url",
                    "http://localhost:41735/callback",
                    "--scopes",
                    "offline_access,catalog.catalogs:read",
                    "--force-refresh",
                ],
            )
        assert result.exit_code == 0, result.output
        assert result.stdout == "custom-token\n"
        pat.assert_not_called()
        fetch.assert_called_once_with(
            "https://ws",
            client_id="my-client",
            redirect_url="http://localhost:41735/callback",
            scopes=["offline_access", "catalog.catalogs:read"],
            profile="saved",
            force_refresh=True,
        )

    @pytest.mark.parametrize(
        ("options", "message"),
        [
            (["--client-id", "my-client", "--use-pat"], "cannot be combined"),
            (["--redirect-url", "http://localhost:8020"], "requires --client-id"),
            (["--client-id", "my-client"], "--scopes is required"),
        ],
    )
    def test_invalid_custom_client_options(self, options, message):
        with patch("ucode.custom_oauth.get_custom_client_token") as fetch:
            result = runner.invoke(app, ["auth-token", *options])
        assert result.exit_code == 1
        assert result.stdout == ""
        assert message in result.stderr
        fetch.assert_not_called()


class TestConfigureCustomOAuth:
    def test_forwards_config_to_claude_configuration(self):
        with (
            patch("ucode.cli.install_databricks_cli"),
            patch("ucode.cli.install_tool_binary"),
            patch("ucode.cli.configure_workspace_command") as configure_workspace,
        ):
            result = runner.invoke(
                app,
                [
                    "configure",
                    "--agent",
                    "claude",
                    "--workspace",
                    WS,
                    "--client-id",
                    "custom-client",
                    "--redirect-url",
                    "http://localhost:8020/callback",
                    "--scopes",
                    "offline_access,model-serving",
                ],
            )
        assert result.exit_code == 0, result.output
        configure_workspace.assert_called_once_with(
            "claude",
            workspaces=[(WS, None)],
            custom_oauth={
                "client_id": "custom-client",
                "redirect_url": "http://localhost:8020/callback",
                "scopes": ["offline_access", "model-serving"],
            },
        )

    def test_configure_without_custom_options_resets_custom_oauth(self):
        state = {"workspace": WS, "available_tools": ["claude"]}
        with (
            patch("ucode.cli._configure_shared_workspace_states", return_value=[state]) as shared,
            patch("ucode.cli.refresh_managed_config", return_value=(None, False)),
            patch("ucode.cli.configure_single_tool", return_value=state),
            patch("ucode.cli.install_databricks_ai_tools_for_agents"),
        ):
            result = cli_mod.configure_workspace_command(
                "claude",
                workspaces=[(WS, None)],
            )

        assert result == 0
        assert shared.call_args.kwargs["clear_custom_oauth"] is True

    def test_shared_state_persists_custom_oauth(self, monkeypatch):
        custom_oauth = {
            "client_id": "custom-client",
            "redirect_url": "http://localhost:8020/callback",
            "scopes": ["offline_access", "model-serving"],
        }
        saved = []
        monkeypatch.setattr(cli_mod, "load_state", lambda: {"workspace": WS})
        monkeypatch.setattr(cli_mod, "save_state", lambda state: saved.append(dict(state)))
        monkeypatch.setattr(cli_mod, "find_profile_name_for_host", lambda _workspace: None)

        state = cli_mod.configure_shared_state(
            WS,
            tools=["claude"],
            skip_preflight=True,
            custom_oauth=custom_oauth,
        )

        assert state["custom_oauth"] == custom_oauth
        assert saved[-1]["custom_oauth"] == custom_oauth

    def test_shared_state_clears_custom_oauth(self, monkeypatch):
        monkeypatch.setattr(
            cli_mod,
            "load_state",
            lambda: {"workspace": WS, "custom_oauth": {"client_id": "old"}},
        )
        monkeypatch.setattr(cli_mod, "save_state", lambda _state: None)
        monkeypatch.setattr(cli_mod, "find_profile_name_for_host", lambda _workspace: None)

        state = cli_mod.configure_shared_state(
            WS,
            tools=["claude"],
            skip_preflight=True,
            clear_custom_oauth=True,
        )

        assert "custom_oauth" not in state


class TestLaunchCustomOAuth:
    @pytest.mark.parametrize("command", ["auth-token", "configure", "claude", "codex"])
    def test_options_are_hidden(self, command):
        result = runner.invoke(app, [command, "--help"])
        assert result.exit_code == 0
        assert "--client-id" not in result.output
        assert "--redirect-url" not in result.output
        assert "--scopes" not in result.output

    @pytest.mark.parametrize("tool", ["claude", "codex"])
    def test_launch_forwards_custom_oauth(self, tool):
        with patch("ucode.cli._launch_tool") as launch:
            result = runner.invoke(
                app,
                [
                    tool,
                    "--workspace",
                    WS,
                    "--client-id",
                    "custom-client",
                    "--redirect-url",
                    "http://localhost:8020/callback",
                    "--scopes",
                    "offline_access,model-serving",
                ],
            )

        assert result.exit_code == 0, result.output
        assert launch.call_args.kwargs["custom_oauth"] == {
            "client_id": "custom-client",
            "redirect_url": "http://localhost:8020/callback",
            "scopes": ["offline_access", "model-serving"],
        }

    def test_auto_configure_receives_custom_oauth(self):
        custom_oauth = {
            "client_id": "custom-client",
            "redirect_url": "http://localhost:8020/callback",
            "scopes": ["offline_access", "model-serving"],
        }
        state = {"workspace": WS, "profile": None, "available_tools": ["codex"]}
        with (
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state) as configure_shared,
            patch("ucode.cli.configure_single_tool", return_value=state),
        ):
            cli_mod._auto_configure_tool("codex", custom_oauth=custom_oauth)

        configure_shared.assert_called_once_with(
            WS,
            profile=None,
            tools=["codex"],
            custom_oauth=custom_oauth,
        )

    def test_auto_configure_does_not_clear_custom_oauth(self):
        state = {"workspace": WS, "profile": None, "available_tools": ["claude"]}
        with (
            patch("ucode.cli.load_state", return_value=state),
            patch("ucode.cli.configure_shared_state", return_value=state) as configure_shared,
            patch("ucode.cli.configure_single_tool", return_value=state),
        ):
            cli_mod._auto_configure_tool("claude")

        configure_shared.assert_called_once_with(WS, profile=None, tools=["claude"])
