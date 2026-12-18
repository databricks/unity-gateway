"""Local environment/artifact safety checks for CUJ helpers."""

import json
import sys
from pathlib import Path

import pytest

from tests.e2e_cuj.helpers.session import UserSession
from tests.integration.utils.harness import UserSession as IntegrationSession


def test_cuj_session_does_not_inherit_agent_credentials_or_configuration(tmp_path, monkeypatch):
    for name in (
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "SMART_ROUTER_NAME",
        "PYTHONPATH",
        "DATABRICKS_CONFIG_PROFILE",
        "UCODE_MANAGED_CONFIG_STUB",
        "CODEX_HOME",
        "UG_CUJ_SP_CLIENT_ID",
        "UG_CUJ_SP_CLIENT_SECRET",
        "UG_BUDGET_CUJ_SP_CLIENT_ID",
        "UG_BUDGET_CUJ_SP_CLIENT_SECRET",
        "MDM_E2E_PROVISION_CLIENT_ID",
        "MDM_E2E_PROVISION_CLIENT_SECRET",
        "MDM_E2E_CALLER_CLIENT_ID",
        "MDM_E2E_CALLER_CLIENT_SECRET",
    ):
        monkeypatch.setenv(name, "developer-value")
    session = UserSession(tmp_path, Path("/installed/ug"), tmp_path / "artifacts", "test-token")
    assert "ANTHROPIC_API_KEY" not in session.env
    assert "OPENAI_API_KEY" not in session.env
    assert "SMART_ROUTER_NAME" not in session.env
    assert "PYTHONPATH" not in session.env
    assert "DATABRICKS_CONFIG_PROFILE" not in session.env
    assert "UCODE_MANAGED_CONFIG_STUB" not in session.env
    assert "UG_CUJ_SP_CLIENT_ID" not in session.env
    assert "UG_CUJ_SP_CLIENT_SECRET" not in session.env
    assert "UG_BUDGET_CUJ_SP_CLIENT_ID" not in session.env
    assert "UG_BUDGET_CUJ_SP_CLIENT_SECRET" not in session.env
    assert "MDM_E2E_PROVISION_CLIENT_ID" not in session.env
    assert "MDM_E2E_PROVISION_CLIENT_SECRET" not in session.env
    assert "MDM_E2E_CALLER_CLIENT_ID" not in session.env
    assert "MDM_E2E_CALLER_CLIENT_SECRET" not in session.env
    assert session.env["CODEX_HOME"] == str(session.home / ".codex")
    assert not list(session.home.iterdir()), "Fixtures must not manufacture ug/agent state"


def test_cuj_session_redacts_known_bearer_and_authorization_output(tmp_path):
    session = UserSession(tmp_path, Path("/installed/ug"), tmp_path / "artifacts", "known-token")
    redacted = session.redact("known-token Authorization: Bearer another-token")
    assert "known-token" not in redacted and "another-token" not in redacted
    assert redacted.count("<redacted>") == 2


def test_integration_session_redacts_relay_token_from_runner_env(tmp_path, monkeypatch):
    monkeypatch.setenv("UG_INTEGRATION_CLAUDE_OAUTH_TOKEN", "claude-relay-token")
    session = IntegrationSession(tmp_path, tmp_path, Path("/installed/ug"), tmp_path / "artifacts")

    assert session.redact("token=claude-relay-token") == "token=<redacted>"


def test_integration_session_redacts_the_copilot_app_login_and_its_account(tmp_path, monkeypatch):
    login = {
        "token": "inert-app-token",
        "account_id": "inert-account-id",
        "login": "inert-login",
        "host": "github.com",
        "client_id": "inert-client",
        "scope": "copilot",
    }
    monkeypatch.setenv("UG_INTEGRATION_COPILOT_APP_LOGIN", json.dumps(login))
    session = IntegrationSession(tmp_path, tmp_path, Path("/installed/ug"), tmp_path / "artifacts")

    assert "UG_INTEGRATION_COPILOT_APP_LOGIN" not in session.env
    redacted = session.redact("Continue as @inert-login (inert-account-id) with inert-app-token")
    assert redacted == "Continue as @<redacted> (<redacted>) with <redacted>"


def test_copilot_app_login_must_carry_every_field():
    from tests.integration.utils.copilot_app import parse_login

    login = {
        "token": " inert-app-token ",
        "account_id": "inert-account-id",
        "login": "inert-login",
        "host": "github.com",
        "client_id": "inert-client",
        "scope": "copilot",
    }
    assert parse_login(json.dumps(login))["token"] == "inert-app-token"
    for broken in ("", "not json", "[]", json.dumps({**login, "scope": ""})):
        with pytest.raises(AssertionError, match="must be a JSON object"):
            parse_login(broken)


def test_copilot_app_download_with_the_wrong_digest_is_not_cached(tmp_path, monkeypatch):
    import hashlib
    import io

    from tests.integration.utils import copilot_app

    body = b"inert app build"
    release = {"version": "1.8.0", "asset": "app.zip", "sha256": hashlib.sha256(body).hexdigest()}
    monkeypatch.setattr(
        copilot_app.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(b"truncated")
    )
    with pytest.raises(AssertionError, match="not the release's"):
        copilot_app._download(tmp_path, release)
    assert not (tmp_path / f"{release['sha256']}-app.zip").exists()

    monkeypatch.setattr(
        copilot_app.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(body)
    )
    path, downloaded = copilot_app._download(tmp_path, release)
    assert downloaded and path.read_bytes() == body
    assert copilot_app._download(tmp_path, release) == (path, False)


@pytest.mark.parametrize("name", ["DATABRICKS_BEARER", "UG_INTEGRATION_CODEX_ACCESS_TOKEN"])
@pytest.mark.parametrize("padding", ["", " \t\r\n"])
def test_integration_session_redacts_credentials_from_runner_env(
    tmp_path, monkeypatch, name, padding
):
    token = "inert-ci-token"
    original = padding + token + padding
    monkeypatch.setenv(name, original)
    session = IntegrationSession(tmp_path, tmp_path, Path(sys.executable), tmp_path / "artifacts")
    assert name not in session.env
    session.env[name] = original
    normalized = session.env.pop(name).strip()

    result = session.run(
        "-c",
        "import sys; token = sys.stdin.read(); print(token); print(token, file=sys.stderr)",
        input_text=normalized + "\n",
    )
    assert result.stdout.strip() == result.stderr.strip() == "<redacted>"
    evidence = (session.artifacts / "command-1.json").read_text()
    assert json.loads(evidence)["stdin"] == "<redacted>\n"
    assert token not in evidence
    assert session.redact(original) == "<redacted>"


@pytest.mark.parametrize("token", ["", " \t\r\n"])
def test_integration_session_ignores_blank_credentials(tmp_path, monkeypatch, token):
    monkeypatch.setenv("DATABRICKS_BEARER", token)
    session = IntegrationSession(tmp_path, tmp_path, Path("/installed/ug"), tmp_path / "artifacts")
    text = "ordinary \t\r\n output"

    assert session.redact(text) == text


def test_forget_claude_auto_main_model_keeps_other_mod_state(tmp_path):
    session = UserSession(tmp_path, Path("/installed/ug"), tmp_path / "artifacts", "test-token")
    assert session.forget_claude_auto_main_model() == 0
    store = Path(session.env["CLAUDE_CONFIG_DIR"]) / "plugins/store"
    store.mkdir(parents=True)
    (store / "router.json").write_text(json.dumps({"main-model-0123": "opus", "open": True}))
    (store / "other.json").write_text(json.dumps({"open": False}))

    assert session.forget_claude_auto_main_model() == 1
    assert json.loads((store / "router.json").read_text()) == {"open": True}
    assert json.loads((store / "other.json").read_text()) == {"open": False}
    assert session.forget_claude_auto_main_model() == 0


def test_copilot_app_failures_do_not_name_the_account(tmp_path, monkeypatch):
    from tests.integration.utils import copilot_app

    login = {"token": "inert-app-token", "account_id": "inert-account-id", "login": "inert-login"}
    monkeypatch.setenv("UG_INTEGRATION_COPILOT_APP_LOGIN", json.dumps(login))
    session = IntegrationSession(tmp_path, tmp_path, Path("/installed/ug"), tmp_path / "artifacts")
    desktop = copilot_app.AppDesktop(session, "1.8.0")
    monkeypatch.setattr(desktop, "tree", lambda: [["AXButton", "Continue as @inert-login"]])
    monkeypatch.setattr(desktop, "screenshot", lambda name: None)

    with pytest.raises(AssertionError) as failure:
        desktop.fail("Pressing the push button 'Continue as @inert-login' failed")
    assert "inert-login" not in str(failure.value)
    assert "inert-login" not in "".join(p.read_text() for p in session.artifacts.iterdir())
