"""The Antigravity desktop app's relay as a running server, and the configure/status/revert flow.

`test_antigravity_app.py` covers the settings and service-unit writers. These tests start the
real relay (`antigravity_app.start_relay`) on its configured loopback port in front of a local
fake gateway and drive it as the app does: a Gemini request carrying the key from the app's
`settings.json`. Hermetic: no Antigravity binary, no workspace, no network. Only the OS service
manager is stubbed (by `conftest.py`), so every test runs on the Linux, macOS and Windows jobs.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
from unittest.mock import patch

import httpx
import pytest
from typer.testing import CliRunner

from tests.test_gateway_proxy_integration import _counting_token, _FakeGateway
from ucode import cli as cli_mod
from ucode import custom_oauth
from ucode.agents.desktop import antigravity_app, login_service
from ucode.cli import app
from ucode.constants import MODEL_PROVIDER_SERVICE_HEADER
from ucode.managed_files import OS
from ucode.mcp import McpRevertResult

runner = CliRunner()

GEMINI_PREFIX = "/ai-gateway/gemini/v1beta/models"
TOKEN = "dbx-fresh-token"


def _state(**extra) -> dict:
    return {
        "workspace": "https://example.databricks.com",
        "profile": "p",
        "gemini_models": ["system.ai.gemini-3-8-flash", "system.ai.gemini-3-1-pro"],
        **extra,
    }


@pytest.fixture
def make_gateway():
    gateways: list[_FakeGateway] = []

    def make(**kwargs) -> _FakeGateway:
        gateway = _FakeGateway(**kwargs)
        gateway.start()
        gateways.append(gateway)
        return gateway

    yield make
    for gateway in gateways:
        gateway.stop()


@pytest.fixture(autouse=True)
def _service_stubs(monkeypatch):
    monkeypatch.setattr(login_service, "ug_binary", lambda: "/usr/bin/ug")
    # The launchd path reads the uid, which Windows doesn't have; its test forces macOS there.
    monkeypatch.setattr(login_service.os, "getuid", lambda: 501, raising=False)


@contextlib.contextmanager
def _running_relay(gateway: _FakeGateway, state: dict, monkeypatch):
    """Configure the app, then serve the relay on its recorded port in front of ``gateway``.

    Yields ``(base_url, api_key)`` as the app reads them from its settings file."""
    monkeypatch.setattr(custom_oauth, "launch_token", lambda *a, **k: _counting_token(TOKEN)())
    antigravity_app.configure(state)
    settings = json.loads(antigravity_app.settings_path().read_text())["gateway"]
    port = antigravity_app.read_relay_config()["port"]
    server, cache, client = antigravity_app.start_relay(state, gateway.base_url, port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield settings["url"], settings["apiKey"]
    finally:
        server.shutdown()
        server.server_close()
        cache.stop()
        client.close()
        thread.join(timeout=2)


def _auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


class TestRelayServing:
    def test_forwards_a_request_with_a_fresh_token_and_the_gateway_model(
        self, make_gateway, monkeypatch
    ):
        gateway = make_gateway(chunks=[b'{"candidates":[]}'])
        with _running_relay(gateway, _state(), monkeypatch) as (url, key):
            response = httpx.post(
                f"{url}/v1beta/models/gemini-3.8-flash:generateContent",
                headers=_auth(key),
                content=b'{"contents":[]}',
                timeout=10,
            )

        assert response.status_code == 200
        assert response.content == b'{"candidates":[]}'
        (request,) = gateway.requests
        assert request.path == f"{GEMINI_PREFIX}/system.ai.gemini-3-8-flash:generateContent"
        assert request.header("Authorization") == f"Bearer {TOKEN}"
        assert key not in json.dumps(request.headers)
        assert request.body == b'{"contents":[]}'
        assert "antigravity-app" in (request.header("User-Agent") or "")

    def test_streams_server_sent_events_through(self, make_gateway, monkeypatch):
        events = [b'data: {"n":1}\n\n', b'data: {"n":2}\n\n', b'data: {"n":3}\n\n']
        gateway = make_gateway(chunks=events, sse_delay=0.05)
        with _running_relay(gateway, _state(), monkeypatch) as (url, key):
            with httpx.stream(
                "POST",
                f"{url}/v1beta/models/gemini-3.1-pro-preview:streamGenerateContent?alt=sse",
                headers=_auth(key),
                content=b"{}",
                timeout=10,
            ) as response:
                body = b"".join(response.iter_bytes())

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert body == b"".join(events)
        (request,) = gateway.requests
        assert request.path == (
            f"{GEMINI_PREFIX}/system.ai.gemini-3-1-pro:streamGenerateContent?alt=sse"
        )

    def test_fixes_the_thinking_config_gemini_4_rejects(self, make_gateway, monkeypatch):
        gateway = make_gateway()
        state = _state(gemini_models=["system.ai.gemini-4-argon"])
        with _running_relay(gateway, state, monkeypatch) as (url, key):
            httpx.post(
                f"{url}/v1beta/models/gemini-4-argon:generateContent",
                headers=_auth(key),
                json={"generationConfig": {"thinkingConfig": {"thinkingBudget": 1024}}},
                timeout=10,
            )

        sent = json.loads(gateway.requests[0].body)
        assert sent["generationConfig"]["thinkingConfig"] == {}

    @pytest.mark.parametrize("headers", [{}, _auth("not-the-secret"), {"Authorization": "Basic x"}])
    def test_rejects_a_request_without_the_apps_key_and_never_forwards_it(
        self, make_gateway, monkeypatch, headers
    ):
        gateway = make_gateway()
        with _running_relay(gateway, _state(), monkeypatch) as (url, _key):
            response = httpx.post(
                f"{url}/v1beta/models/gemini-3.8-flash:generateContent",
                headers=headers,
                content=b"{}",
                timeout=10,
            )

        assert response.status_code in (401, 403)
        assert gateway.requests == []

    def test_does_not_forward_a_path_outside_the_gemini_route(self, make_gateway, monkeypatch):
        gateway = make_gateway()
        with _running_relay(gateway, _state(), monkeypatch) as (url, key):
            origin = url.removesuffix("/ai-gateway/gemini")
            response = httpx.post(
                f"{origin}/ai-gateway/anthropic/v1/messages",
                headers=_auth(key),
                content=b"{}",
                timeout=10,
            )

        assert response.status_code >= 400
        assert gateway.requests == []

    def test_a_provider_service_header_is_sent_per_request(self, make_gateway, monkeypatch):
        gateway = make_gateway()
        state = _state(
            provider_services={"antigravity": "main.default.mps"},
            antigravity_provider_model="gemini-3.1-pro-preview",
        )
        with _running_relay(gateway, state, monkeypatch) as (url, key):
            httpx.post(
                f"{url}/v1beta/models/gemini-3.1-pro-preview:generateContent",
                headers=_auth(key),
                content=b"{}",
                timeout=10,
            )

        request = gateway.requests[0]
        assert request.header(MODEL_PROVIDER_SERVICE_HEADER) == "main.default.mps"
        assert request.path == f"{GEMINI_PREFIX}/gemini-3.1-pro-preview:generateContent"

    def test_reconfiguring_takes_effect_without_restarting_the_relay(
        self, make_gateway, monkeypatch
    ):
        gateway = make_gateway()
        with _running_relay(gateway, _state(), monkeypatch) as (url, key):
            old = f"{url}/v1beta/models/gemini-3.8-flash:generateContent"
            new = f"{url}/v1beta/models/gemini-3.9-flash:generateContent"
            httpx.post(new, headers=_auth(key), content=b"{}", timeout=10)
            before = antigravity_app.read_relay_config()

            # A later `ug configure` finds a newer model and adds a provider header.
            antigravity_app.configure(
                _state(
                    gemini_models=["system.ai.gemini-3-9-flash", "system.ai.gemini-3-8-flash"],
                    provider_services={"antigravity": "main.default.mps"},
                    antigravity_provider_model="system.ai.gemini-3-9-flash",
                )
            )
            after = antigravity_app.read_relay_config()
            httpx.post(new, headers=_auth(key), content=b"{}", timeout=10)
            httpx.post(old, headers=_auth(key), content=b"{}", timeout=10)

        assert (after["port"], after["secret"]) == (before["port"], before["secret"])
        unmapped, mapped, _old = gateway.requests
        # Before: gemini-3.9-flash was unknown, so its path went through unchanged.
        assert unmapped.path == f"{GEMINI_PREFIX}/gemini-3.9-flash:generateContent"
        assert mapped.header(MODEL_PROVIDER_SERVICE_HEADER) == "main.default.mps"


class TestTokenMinting:
    def test_uses_the_latest_profile_and_the_recorded_shell_settings(
        self, monkeypatch, make_gateway, tmp_path
    ):
        seen: list[tuple[str | None, str | None]] = []

        def mint(state, host, force_refresh=False):
            seen.append((state.get("profile"), os.environ.get("DATABRICKS_CONFIG_FILE")))
            return TOKEN

        monkeypatch.setattr(custom_oauth, "launch_token", mint)
        monkeypatch.delenv("DATABRICKS_CONFIG_FILE", raising=False)
        gateway = make_gateway()
        started = _state(profile="old")
        antigravity_app.configure(started)
        # A later `ug configure` switched the profile and recorded the shell's config file.
        config_file = str(tmp_path / "custom.cfg")
        monkeypatch.setenv("DATABRICKS_CONFIG_FILE", config_file)
        antigravity_app.configure(started)
        monkeypatch.delenv("DATABRICKS_CONFIG_FILE")
        relay = antigravity_app.read_relay_config()
        monkeypatch.setattr(
            "ucode.state.load_full_state",
            lambda: {"workspaces": {gateway.base_url: _state(profile="new")}},
        )
        server, cache, client = antigravity_app.start_relay(
            started, gateway.base_url, relay["port"]
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            key = json.loads(antigravity_app.settings_path().read_text())["gateway"]["apiKey"]
            httpx.post(
                f"http://127.0.0.1:{relay['port']}/ai-gateway/gemini/v1beta/models/"
                "gemini-3.8-flash:generateContent",
                headers=_auth(key),
                content=b"{}",
                timeout=10,
            )
        finally:
            server.shutdown()
            server.server_close()
            cache.stop()
            client.close()
            thread.join(timeout=2)

        assert seen
        assert set(seen) == {("new", config_file)}


@pytest.fixture
def installed_app(monkeypatch, tmp_path):
    app_dir = tmp_path / "Applications" / "Antigravity.app"
    app_dir.mkdir(parents=True)
    monkeypatch.setattr(antigravity_app, "app_location", lambda: app_dir)
    return app_dir


class TestConfigureStatusRevertFlow:
    """`ug configure`, `ug status` and `ug revert` through the CLI with a fake installed app."""

    def _configure(self, monkeypatch, state, *scope):
        monkeypatch.setattr(cli_mod, "configure_shared_state", lambda *a, **k: dict(state))
        monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda *a: True)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda *a, **k: None)
        monkeypatch.setattr(cli_mod, "_configure_optional_setup", lambda *a, **k: None)
        # Reads the workspace's managed policy with a Databricks token, which needs the CLI and a
        # login; a workspace with no policy is what this flow configures.
        monkeypatch.setattr(cli_mod, "_refresh_configured_policy", lambda *a, **k: (None, None))
        return runner.invoke(
            app,
            ["configure", "--agents", "antigravity", "--workspace", state["workspace"], *scope],
        )

    @staticmethod
    def _text(result) -> str:
        return re.sub(r"\s+", " ", re.sub(r"\x1b\[[0-9;]*m", "", result.output))

    def test_configure_status_revert(self, monkeypatch, installed_app):
        state = _state()
        result = self._configure(monkeypatch, state)
        assert result.exit_code == 0, result.output

        settings_path = antigravity_app.settings_path()
        settings = json.loads(settings_path.read_text())
        relay = antigravity_app.read_relay_config()
        assert settings["gateway"]["url"] == (f"http://127.0.0.1:{relay['port']}/ai-gateway/gemini")
        assert settings["gateway"]["apiKey"] == relay["secret"]
        assert settings["models"]["defaultModelId"] == "gemini-3.8-flash"
        assert login_service.unit_path(antigravity_app.SERVICE).is_file()

        with (
            patch("ucode.cli.load_managed_state", return_value=None),
            # The live policy and model reads mint a Databricks token through the CLI.
            patch("ucode.cli._live_status_managed_state", return_value=(None, "cached")),
            patch("ucode.cli._live_status_model_state", side_effect=lambda s, tools: (s, "cached")),
        ):
            status = runner.invoke(app, ["status"])
        assert status.exit_code == 0, status.output
        assert f"Antigravity app: AI Gateway relay on 127.0.0.1:{relay['port']}" in (
            self._text(status)
        )

        with (
            patch("ucode.cli.revert_mcp_configs", return_value=McpRevertResult({}, False)),
            patch("ucode.agents.desktop.setup.revert_desktop", return_value="unchanged"),
        ):
            reverted = runner.invoke(app, ["revert"])
        assert reverted.exit_code == 0, reverted.output
        assert "Antigravity app: removed" in self._text(reverted)
        assert not settings_path.exists()
        assert not antigravity_app.RELAY_CONFIG_PATH.exists()
        assert not login_service.unit_path(antigravity_app.SERVICE).exists()

    @pytest.mark.parametrize(
        ("scope", "writes_app"), [((), True), (("--user",), True), (("--global",), False)]
    )
    def test_the_app_follows_the_configure_scope(
        self, monkeypatch, installed_app, scope, writes_app
    ):
        result = self._configure(monkeypatch, _state(), *scope)

        # `--global` is machine-wide only; the app's settings are per user.
        assert (result.exit_code == 0) or not writes_app, result.output
        assert antigravity_app.settings_path().exists() is writes_app
        assert login_service.unit_path(antigravity_app.SERVICE).exists() is writes_app

    def test_configure_without_the_app_installed_changes_nothing(self, monkeypatch):
        result = self._configure(monkeypatch, _state())

        assert result.exit_code == 0, result.output
        assert not antigravity_app.settings_path().exists()
        assert not antigravity_app.RELAY_CONFIG_PATH.exists()

    def test_configure_leaves_a_users_own_gateway_alone(self, monkeypatch, installed_app):
        path = antigravity_app.settings_path()
        path.parent.mkdir(parents=True)
        mine = {"gateway": {"enabled": True, "url": "https://corp.example", "apiKey": "k"}}
        path.write_text(json.dumps(mine))

        result = self._configure(monkeypatch, _state())

        assert result.exit_code == 0, result.output
        assert json.loads(path.read_text()) == mine
        assert not login_service.unit_path(antigravity_app.SERVICE).exists()


@pytest.mark.parametrize("system", [OS.MACOS, OS.WINDOWS, OS.LINUX])
def test_the_service_unit_names_the_relay_command_on_every_os(monkeypatch, system):
    """Whichever OS the job runs on, each OS's unit is generated and runs `antigravity-app-relay`."""
    monkeypatch.setattr(login_service, "current_os", lambda: system)

    login_service.ensure(
        antigravity_app.SERVICE,
        [antigravity_app.RELAY_COMMAND, "--host", "https://w", "--port", "9"],
    )

    path = login_service.unit_path(antigravity_app.SERVICE)
    text = path.read_text(encoding="utf-16" if system == OS.WINDOWS else "utf-8")
    assert antigravity_app.RELAY_COMMAND in text
    assert login_service.MARKER in text
    assert login_service.remove(antigravity_app.SERVICE) is True
