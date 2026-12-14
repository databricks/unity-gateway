"""Tests for agents/desktop/antigravity_app.py and its login service."""

from __future__ import annotations

import json
import plistlib
import socket

import pytest

from ucode.agents.desktop import antigravity_app, login_service
from ucode.constants import MODEL_PROVIDER_SERVICE_HEADER
from ucode.managed_files import OS

WS = "https://example.databricks.com"


def _state(**extra) -> dict:
    return {
        "workspace": WS,
        "profile": "p",
        "gemini_models": ["system.ai.gemini-3-8-flash", "system.ai.gemini-3-1-pro"],
        **extra,
    }


@pytest.fixture
def service_calls(monkeypatch):
    calls: list[list[str]] = []

    def record(argv, *, check=True):
        calls.append(argv)
        return True

    monkeypatch.setattr(login_service, "_run", record)
    monkeypatch.setattr(login_service, "ug_binary", lambda: "/usr/bin/ug")
    monkeypatch.setattr(login_service, "current_os", lambda: OS.LINUX)
    # The launchd path reads the uid, which Windows doesn't have; its tests force macOS there.
    monkeypatch.setattr(login_service.os, "getuid", lambda: 501, raising=False)
    return calls


def _settings() -> dict:
    return json.loads(antigravity_app.settings_path().read_text())


class TestConfigure:
    def test_writes_gateway_block_models_and_relay_record(self, service_calls):
        antigravity_app.configure(_state())

        settings = _settings()
        relay = antigravity_app.read_relay_config()
        assert settings["gateway"] == {
            "enabled": True,
            "url": f"http://127.0.0.1:{relay['port']}/ai-gateway/gemini",
            "apiKey": relay["secret"],
            "wireProtocol": "genai",
        }
        assert [m["modelId"] for m in settings["models"]["list"]] == list(relay["catalog"])
        assert settings["models"]["defaultModelId"] == "gemini-3.8-flash"
        assert relay["catalog"]["gemini-3.8-flash"] == "system.ai.gemini-3-8-flash"
        assert ["systemctl", "--user", "restart", "ug-antigravity-app.service"] in service_calls

    def test_reconfigure_keeps_port_and_secret_so_the_service_needs_no_restart(self, service_calls):
        antigravity_app.configure(_state())
        first = antigravity_app.read_relay_config()
        antigravity_app.configure(_state())

        again = antigravity_app.read_relay_config()
        assert (again["port"], again["secret"]) == (first["port"], first["secret"])

    def test_keeps_other_settings_and_a_users_own_models(self, service_calls):
        path = antigravity_app.settings_path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"theme": "dark", "models": {"list": [{"modelId": "mine"}]}}))

        antigravity_app.configure(_state())

        settings = _settings()
        assert settings["theme"] == "dark"
        assert settings["models"] == {"list": [{"modelId": "mine"}]}
        assert "gateway" in settings

    def test_refuses_a_gateway_the_user_set(self, service_calls):
        path = antigravity_app.settings_path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"gateway": {"enabled": True, "url": "https://corp"}}))

        with pytest.raises(RuntimeError, match="already sets its own gateway"):
            antigravity_app.configure(_state())

        assert _settings()["gateway"]["url"] == "https://corp"
        assert service_calls == []

    def test_refuses_unreadable_settings(self, service_calls):
        path = antigravity_app.settings_path()
        path.parent.mkdir(parents=True)
        path.write_text("{ not json")

        with pytest.raises(RuntimeError, match="not valid JSON"):
            antigravity_app.configure(_state())

        assert path.read_text() == "{ not json"

    def test_needs_a_gemini_model(self, service_calls):
        with pytest.raises(RuntimeError, match="No Gemini model"):
            antigravity_app.configure(_state(gemini_models=[]))

    def test_a_provider_service_pins_its_target_and_header(self, service_calls):
        state = _state(
            provider_services={"antigravity": "mps-1"},
            antigravity_provider_model="gemini-3.1-pro-preview",
        )
        antigravity_app.configure(state)

        relay = antigravity_app.read_relay_config()
        assert relay["catalog"] == {"gemini-3.1-pro-preview": "gemini-3.1-pro-preview"}
        assert antigravity_app.relay_headers(relay)[MODEL_PROVIDER_SERVICE_HEADER] == "mps-1"


class TestRevert:
    def test_removes_only_what_configure_wrote(self, service_calls):
        path = antigravity_app.settings_path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"theme": "dark"}))
        antigravity_app.configure(_state())

        assert antigravity_app.revert() == "removed"

        assert _settings() == {"theme": "dark"}
        assert not antigravity_app.RELAY_CONFIG_PATH.exists()
        assert not login_service.unit_path(antigravity_app.SERVICE).exists()
        assert ["systemctl", "--user", "disable", "--now", "ug-antigravity-app.service"] in (
            service_calls
        )

    def test_deletes_a_settings_file_that_held_only_ug_entries(self, service_calls):
        antigravity_app.configure(_state())

        antigravity_app.revert()

        assert not antigravity_app.settings_path().exists()

    def test_keeps_a_gateway_the_user_replaced_after_configure(self, service_calls):
        antigravity_app.configure(_state())
        path = antigravity_app.settings_path()
        path.write_text(json.dumps({"gateway": {"url": "https://corp"}}))

        antigravity_app.revert()

        assert _settings() == {"gateway": {"url": "https://corp"}}

    def test_unchanged_when_nothing_was_configured(self, service_calls):
        assert antigravity_app.revert() == "unchanged"


class TestRevertFailures:
    def test_a_service_that_cannot_be_stopped_keeps_the_unit_and_record_for_a_retry(
        self, monkeypatch, service_calls
    ):
        antigravity_app.configure(_state())

        def failing(argv, *, check=True):
            if "disable" in argv:
                raise RuntimeError("systemctl failed")
            return True

        monkeypatch.setattr(login_service, "_run", failing)
        with pytest.raises(RuntimeError, match="systemctl failed"):
            antigravity_app.revert()

        assert login_service.unit_path(antigravity_app.SERVICE).exists()
        assert antigravity_app.RELAY_CONFIG_PATH.exists()
        assert "gateway" in _settings()
        monkeypatch.setattr(login_service, "_run", lambda argv, *, check=True: True)
        assert antigravity_app.revert() == "removed"

    def test_unreadable_settings_keep_the_record_so_revert_can_be_retried(self, service_calls):
        antigravity_app.configure(_state())
        path = antigravity_app.settings_path()
        good = path.read_text()
        path.write_text("{ broken")

        with pytest.raises(RuntimeError, match="not valid JSON"):
            antigravity_app.revert()

        assert antigravity_app.RELAY_CONFIG_PATH.exists()
        path.write_text(good)
        assert antigravity_app.revert() == "removed"
        assert not path.exists()

    def test_a_models_block_the_user_edited_survives_revert(self, service_calls):
        antigravity_app.configure(_state())
        settings = _settings()
        settings["models"]["list"].append({"modelId": "mine"})
        antigravity_app.settings_path().write_text(json.dumps(settings))

        antigravity_app.revert()

        assert _settings() == {"models": settings["models"]}


class TestConfigureFailures:
    def test_a_failed_service_setup_restores_the_previous_relay_record(
        self, monkeypatch, service_calls
    ):
        antigravity_app.configure(_state())
        before = antigravity_app.read_relay_config()
        monkeypatch.setattr(login_service, "ensure", _raise_runtime)

        with pytest.raises(RuntimeError, match="no service manager"):
            antigravity_app.configure(_state(workspace="https://other.databricks.com", profile="q"))

        assert antigravity_app.read_relay_config() == before

    def test_a_failed_first_setup_leaves_no_relay_record(self, monkeypatch, service_calls):
        monkeypatch.setattr(login_service, "ensure", _raise_runtime)

        with pytest.raises(RuntimeError):
            antigravity_app.configure(_state())

        assert not antigravity_app.RELAY_CONFIG_PATH.exists()
        assert not antigravity_app.settings_path().exists()

    def test_a_models_block_the_user_edited_is_not_overwritten_by_reconfigure(self, service_calls):
        antigravity_app.configure(_state())
        settings = _settings()
        settings["models"]["list"].append({"modelId": "mine"})
        antigravity_app.settings_path().write_text(json.dumps(settings))

        antigravity_app.configure(_state())

        assert _settings()["models"] == settings["models"]

    def test_a_saved_port_another_process_took_is_replaced(self, service_calls):
        antigravity_app.configure(_state())
        saved = antigravity_app.read_relay_config()["port"]
        # Without ug's service installed, a bound port belongs to someone else.
        login_service.unit_path(antigravity_app.SERVICE).unlink()
        with socket.socket() as squatter:
            squatter.bind(("127.0.0.1", saved))
            squatter.listen()
            antigravity_app.configure(_state())

        relay = antigravity_app.read_relay_config()
        assert relay["port"] != saved
        assert str(relay["port"]) in _settings()["gateway"]["url"]

    def test_the_relay_record_carries_the_shell_settings_the_relay_needs(
        self, monkeypatch, service_calls, tmp_path
    ):
        config_file = tmp_path / "custom.cfg"
        monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(config_file))

        antigravity_app.configure(_state())

        assert antigravity_app.read_relay_config()["env"]["DATABRICKS_CONFIG_FILE"] == (
            str(config_file)
        )

    def test_a_relative_config_file_is_recorded_as_an_absolute_path(
        self, monkeypatch, service_calls, tmp_path
    ):
        # The service starts elsewhere, so a path relative to the shell's directory would break.
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("DATABRICKS_CONFIG_FILE", "custom.cfg")

        antigravity_app.configure(_state())

        recorded = antigravity_app.read_relay_config()["env"]["DATABRICKS_CONFIG_FILE"]
        assert recorded == str((tmp_path / "custom.cfg").absolute())

    def test_the_relay_service_argv_carries_the_workspace_id_on_a_shared_host(
        self, monkeypatch, service_calls
    ):
        from ucode import workspace as workspace_mod

        workspace_mod.activate("https://acme.cloud.databricks.com", "111")
        try:
            argv = antigravity_app.relay_argv("https://acme.cloud.databricks.com", 9)
        finally:
            workspace_mod.activate(None, None)

        assert argv[argv.index("--workspace-id") + 1] == "111"
        assert argv[argv.index("--port") + 1] == "9"


def _raise_runtime(*_args, **_kwargs):
    raise RuntimeError("no service manager")


class TestStatus:
    def test_reports_only_a_configured_relay(self, service_calls):
        assert antigravity_app.status(_state()) is None

        antigravity_app.configure(_state())

        assert "127.0.0.1" in (antigravity_app.status(_state()) or "")

    def test_another_workspaces_status_does_not_claim_the_relay(self, service_calls):
        antigravity_app.configure(_state())

        row = antigravity_app.status(_state(workspace="https://other.databricks.com"))

        assert row == f"AI Gateway relay serves {WS}"


class TestLoginService:
    def _spec(self):
        return antigravity_app.SERVICE

    def test_systemd_unit_runs_the_relay_and_is_removed_by_revert(self, service_calls):
        login_service.ensure(self._spec(), ["antigravity-app-relay", "--host", WS, "--port", "5"])

        text = login_service.unit_path(self._spec()).read_text()
        assert login_service.MARKER in text
        assert f'ExecStart="/usr/bin/ug" "antigravity-app-relay" "--host" "{WS}"' in text
        assert login_service.remove(self._spec()) is True
        assert not login_service.unit_path(self._spec()).exists()

    def test_launch_agent_plist_keeps_the_relay_alive(self, monkeypatch, service_calls):
        monkeypatch.setattr(login_service, "current_os", lambda: OS.MACOS)

        login_service.ensure(self._spec(), ["antigravity-app-relay", "--port", "5"])

        text = login_service.unit_path(self._spec()).read_text()
        plist = plistlib.loads(text.encode())
        assert plist["ProgramArguments"] == ["/usr/bin/ug", "antigravity-app-relay", "--port", "5"]
        assert plist["RunAtLoad"] is True
        assert any(call[:2] == ["launchctl", "bootstrap"] for call in service_calls)

    def test_scheduled_task_runs_at_logon(self, monkeypatch, service_calls):
        monkeypatch.setattr(login_service, "current_os", lambda: OS.WINDOWS)

        login_service.ensure(self._spec(), ["antigravity-app-relay", "--port", "5"])

        text = login_service.unit_path(self._spec()).read_text(encoding="utf-16")
        assert "<LogonTrigger>" in text
        assert any(call[:2] == ["schtasks", "/Create"] for call in service_calls)

    def test_never_replaces_a_unit_it_does_not_own(self, service_calls):
        path = login_service.unit_path(self._spec())
        path.write_text("[Service]\nExecStart=/bin/true\n")

        with pytest.raises(RuntimeError, match="unmanaged"):
            login_service.ensure(self._spec(), ["antigravity-app-relay"])
        assert login_service.remove(self._spec()) is False
        assert path.exists()


class TestConfigureIfInstalled:
    def test_skips_without_the_app(self, service_calls):
        antigravity_app.configure_if_installed(_state())

        assert not antigravity_app.settings_path().exists()
        assert service_calls == []

    def test_configures_the_installed_app(self, monkeypatch, service_calls, tmp_path):
        monkeypatch.setattr(antigravity_app, "app_location", lambda: tmp_path)

        antigravity_app.configure_if_installed(_state())

        assert "gateway" in _settings()

    def test_a_failure_only_warns(self, monkeypatch, service_calls, tmp_path):
        from ucode.ui import console

        monkeypatch.setattr(antigravity_app, "app_location", lambda: tmp_path)
        path = antigravity_app.settings_path()
        path.parent.mkdir(parents=True)
        path.write_text("[]")

        with console.capture() as captured:
            antigravity_app.configure_if_installed(_state())

        assert path.read_text() == "[]"
        assert "Skipped the Antigravity app" in " ".join(captured.get().split())

    def test_a_service_value_that_cannot_be_quoted_only_warns(
        self, monkeypatch, service_calls, tmp_path
    ):
        monkeypatch.setattr(antigravity_app, "app_location", lambda: tmp_path)
        monkeypatch.setattr(
            login_service, "ensure", lambda *a: (_ for _ in ()).throw(ValueError("newline"))
        )

        antigravity_app.configure_if_installed(_state())

        assert not antigravity_app.settings_path().exists()

    def test_an_app_older_than_enterprise_gateway_is_skipped_on_macos(
        self, monkeypatch, service_calls, tmp_path
    ):
        import plistlib

        (tmp_path / "Contents").mkdir()
        (tmp_path / "Contents" / "Info.plist").write_bytes(
            plistlib.dumps({"CFBundleShortVersionString": "2.14.9"})
        )
        monkeypatch.setattr(antigravity_app, "app_location", lambda: tmp_path)
        monkeypatch.setattr(antigravity_app, "current_os", lambda: OS.MACOS)

        antigravity_app.configure_if_installed(_state())

        assert not antigravity_app.settings_path().exists()
        assert service_calls == []

    def test_a_current_macos_app_is_configured(self, monkeypatch, service_calls, tmp_path):
        import plistlib

        (tmp_path / "Contents").mkdir()
        (tmp_path / "Contents" / "Info.plist").write_bytes(
            plistlib.dumps({"CFBundleShortVersionString": "2.15.0"})
        )
        monkeypatch.setattr(antigravity_app, "app_location", lambda: tmp_path)
        monkeypatch.setattr(antigravity_app, "current_os", lambda: OS.MACOS)
        monkeypatch.setattr(login_service, "current_os", lambda: OS.LINUX)

        antigravity_app.configure_if_installed(_state())

        assert "gateway" in _settings()

    def test_configure_runs_after_the_antigravity_cli_is_configured(
        self, monkeypatch, service_calls, tmp_path
    ):
        from ucode import agents

        monkeypatch.setattr(antigravity_app, "app_location", lambda: tmp_path)
        monkeypatch.setattr(agents, "_configure_one", lambda tool, state, *a, **k: state)
        monkeypatch.setattr(agents, "save_state", lambda state: None)
        monkeypatch.setattr(agents, "install_databricks_ai_tools_for_agents", lambda *a: None)

        agents.configure_selected_tools(_state(), ["antigravity"])

        assert "gateway" in _settings()

    @pytest.mark.parametrize(("with_vscode", "configured"), [(False, False), (True, True)])
    def test_only_an_explicit_configure_sets_up_the_app(
        self, monkeypatch, service_calls, tmp_path, with_vscode, configured
    ):
        from ucode import agents

        monkeypatch.setattr(antigravity_app, "app_location", lambda: tmp_path)
        monkeypatch.setattr(agents, "check_gateway_endpoint", lambda *a: True)
        monkeypatch.setattr(agents, "_configure_one", lambda tool, state, *a, **k: state)
        monkeypatch.setattr(agents, "save_state", lambda state: None)

        agents.configure_single_tool("antigravity", _state(), with_vscode=with_vscode)

        # A first `ug antigravity` launch auto-configures without `with_vscode`.
        assert antigravity_app.settings_path().exists() is configured


def test_antigravity_is_not_a_machine_wide_agent():
    from ucode import cli

    # The app's settings are per user, so `ug configure --global` leaves them alone.
    assert "antigravity" not in cli.MACHINE_WIDE_TOOLS
