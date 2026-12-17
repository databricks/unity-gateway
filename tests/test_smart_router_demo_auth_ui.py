"""Workspace-first auth regressions and deterministic compact diagnostic snapshots."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from tests.test_smart_router_demo import FakeGateway
from ucode import custom_oauth, databricks, workspace
from ucode.smart_routing.demo import cli as demo_cli
from ucode.smart_routing.demo import workspace_setup
from ucode.smart_routing.demo.credentials import SIGN_IN_HINT, noninteractive_token, sign_in_token
from ucode.smart_routing.demo.diagnostics import render_diagnostics
from ucode.smart_routing.demo.preflight import PreflightResult

SNAPSHOTS = Path(__file__).parent / "fixtures" / "smart_router_demo" / "diagnostics"


@pytest.fixture(autouse=True)
def isolated_selection(monkeypatch):
    monkeypatch.setattr(workspace, "_pinned", False)
    monkeypatch.setattr(workspace, "_active_host", None)
    monkeypatch.setattr(workspace, "_active_workspace_id", None)
    monkeypatch.setattr("ucode.managed_config.managed_state_workspace", lambda: None)


@pytest.mark.parametrize("custom", [False, True])
def test_named_cli_profile_and_bare_host_match_installed_auth_helper(
    monkeypatch, isolated_databricks_bearer, custom
):
    monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
    monkeypatch.delenv(custom_oauth.CUSTOM_OAUTH_CLI_ENV_VAR, raising=False)
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "DEFAULT")
    state = {
        "workspace": "https://named-workspace.invalid",
        "workspace_id": "42",
        "profile": "workspace-named",
    }
    if custom:
        state["profile"] = "DEFAULT"
        state["custom_oauth"] = {
            "profile": "workspace-named",
            "client_id": "fixture",
            "redirect_url": "http://localhost:8020",
            "scopes": ["offline_access", "all-apis"],
        }
    calls = []
    monkeypatch.setattr(databricks, "databricks_cli_path", lambda: "/tools/databricks")

    def run(argv, **kwargs):
        calls.append((argv, kwargs["env"]))
        assert argv[0] == "/tools/databricks"
        assert argv[argv.index("--host") + 1] == "https://named-workspace.invalid"
        assert argv[argv.index("--profile") + 1] == "workspace-named"
        return SimpleNamespace(
            returncode=0, stdout='{"access_token":"named-token","expires_in":3600}', stderr=""
        )

    monkeypatch.setattr(databricks, "run", run)

    def no_sdk(*args, **kwargs):
        raise AssertionError("A persisted CLI profile must not look in a separate SDK cache.")

    from databricks.sdk import oauth

    monkeypatch.setattr(oauth, "TokenCache", no_sdk)
    databricks.clear_databricks_token_cache()
    try:
        assert noninteractive_token(state, workspace.state_workspace_key(state)) == "named-token"
        assert len(calls) == 1
        assert calls[0][1]["DATABRICKS_HOST"] == "https://named-workspace.invalid"
    finally:
        databricks.clear_databricks_token_cache()


def test_missing_saved_profile_uses_workspace_aware_named_lookup(monkeypatch):
    calls = []
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
    monkeypatch.setattr(
        databricks,
        "find_profile_name_for_workspace",
        lambda host, selector: calls.append((host, selector)) or "workspace-named",
    )
    monkeypatch.setattr(
        databricks,
        "fetch_databricks_token_without_reauth",
        lambda host, profile: (
            "cached"
            if (host, profile) == ("https://workspace.invalid", "workspace-named")
            else None
        ),
    )
    assert (
        noninteractive_token(
            {"workspace": "https://workspace.invalid", "workspace_id": "42"},
            "https://workspace.invalid?w=42",
        )
        == "cached"
    )
    assert calls == [("https://workspace.invalid", "42")]


@pytest.mark.parametrize("mode", ["pat", "environment"])
def test_already_signed_in_pat_and_environment_bearer_need_no_login(monkeypatch, mode):
    monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
    state = {"workspace": "https://workspace.invalid", "profile": "workspace-named"}
    if mode == "pat":
        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        state["use_pat"] = True
        monkeypatch.setattr(databricks, "resolve_pat_token", lambda profile: "cached-pat")
        expected = "cached-pat"
    else:
        monkeypatch.setenv("DATABRICKS_BEARER", "cached-environment-bearer")
        expected = "cached-environment-bearer"

    def forbidden(*args, **kwargs):
        raise AssertionError("No CLI invocation or login is needed for an existing bearer.")

    monkeypatch.setattr(databricks, "run", forbidden)
    assert noninteractive_token(state, "https://workspace.invalid") == expected


def test_existing_sdk_cache_uses_the_normal_custom_oauth_function(monkeypatch):
    calls = []
    monkeypatch.delenv(custom_oauth.CUSTOM_OAUTH_CLI_ENV_VAR, raising=False)
    monkeypatch.setenv("DATABRICKS_BEARER", "unrelated-bearer")

    def shared(
        host, client_id, redirect_url, *, scopes, allow_login, profile=None, force_refresh=False
    ):
        calls.append((host, client_id, redirect_url, scopes, allow_login))
        return "sdk-cached"

    monkeypatch.setattr(custom_oauth, "get_custom_client_token", shared)
    state = {
        "custom_oauth": {
            "client_id": "fixture",
            "redirect_url": "http://localhost:8020",
            "scopes": ["offline_access", "all-apis"],
        }
    }
    assert noninteractive_token(state, "https://workspace.invalid?w=42") == "sdk-cached"
    assert calls == [
        (
            "https://workspace.invalid",
            "fixture",
            "http://localhost:8020",
            ["offline_access", "all-apis"],
            False,
        )
    ]


@pytest.mark.parametrize("interactive,machine_yes", [(False, False), (False, True)])
def test_noninteractive_workspace_auth_failure_never_starts_signin(
    monkeypatch, interactive, machine_yes
):
    state = {"workspace": "https://workspace.invalid", "profile": "workspace-named"}

    def missing(*args):
        raise RuntimeError(SIGN_IN_HINT)

    def forbidden(*args, **kwargs):
        raise AssertionError("Noninteractive flow cannot sign in or ask questions.")

    monkeypatch.setattr(workspace_setup, "noninteractive_token", missing)
    monkeypatch.setattr(workspace_setup, "sign_in_token", forbidden)
    unchanged, info, token = workspace_setup.prepare_workspace(
        state, interactive=interactive, yes=machine_yes, confirm=forbidden, announce=forbidden
    )
    assert unchanged == state and token is None and not info["signed_in"]
    assert info["workspace"] == "https://workspace.invalid"


def test_interactive_workspace_confirmation_precedes_normal_signin(monkeypatch):
    events = []
    state = {"workspace": "https://workspace.invalid", "profile": "workspace-named"}

    def confirm(question):
        events.append("confirm")
        assert question == "Check workspace https://workspace.invalid?"
        return True

    def missing(*args):
        events.append("cached")
        raise RuntimeError(SIGN_IN_HINT)

    def signin(selected, target, *, announce):
        announce(f"Signing in to {target}…")
        events.append("signin")
        assert events[-2] == "announce" and target == "https://workspace.invalid"
        return "signed-token", "workspace-named"

    monkeypatch.setattr(workspace_setup, "noninteractive_token", missing)
    monkeypatch.setattr(workspace_setup, "sign_in_token", signin)
    updated, info, token = workspace_setup.prepare_workspace(
        state,
        interactive=True,
        yes=False,
        confirm=confirm,
        announce=lambda text: events.append("announce"),
    )
    assert events == ["confirm", "cached", "announce", "signin"]
    assert info["signed_in"] and token == "signed-token" and state == updated


def test_workspace_decline_stops_without_auth_and_prints_switch_command(monkeypatch):
    def forbidden(*args):
        raise AssertionError("Declining the workspace cannot fetch a token.")

    monkeypatch.setattr(workspace_setup, "noninteractive_token", forbidden)
    _state, info, token = workspace_setup.prepare_workspace(
        {"workspace": "https://workspace.invalid", "profile": "workspace-named"},
        interactive=True,
        yes=False,
        confirm=lambda question: False,
        announce=forbidden,
    )
    assert info["declined"] and token is None
    assert "ug configure --workspace WORKSPACE_URL" in info["fix"]


@pytest.mark.parametrize("mode", ["cli", "custom-cli", "custom-sdk"])
def test_interactive_signin_reuses_existing_launch_functions(monkeypatch, mode):
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
    monkeypatch.delenv(custom_oauth.CUSTOM_OAUTH_CLI_ENV_VAR, raising=False)
    state = {
        "workspace": "https://workspace.invalid",
        "profile": "workspace-named",
        "workspace_id": "42",
    }
    calls = []
    monkeypatch.setattr(
        databricks,
        "ensure_databricks_auth",
        lambda host, profile, **kwargs: calls.append(("cli", host, profile, kwargs)),
    )
    monkeypatch.setattr(databricks, "get_databricks_token", lambda host, profile: "cli-token")
    monkeypatch.setattr(
        custom_oauth,
        "ensure_custom_oauth_cli_token",
        lambda host, config, selector: (
            calls.append(("custom-cli", host, config["profile"], selector)) or "custom-token"
        ),
    )
    monkeypatch.setattr(
        custom_oauth,
        "launch_token",
        lambda selected, host: calls.append(("sdk", host)) or "sdk-token",
    )
    if mode != "cli":
        state["custom_oauth"] = {
            "client_id": "fixture",
            "redirect_url": "http://localhost:8020",
            "scopes": ["offline_access", "all-apis"],
        }
        if mode == "custom-cli":
            state["custom_oauth"]["profile"] = "custom-named"
    token, _profile = sign_in_token(state, "https://workspace.invalid?w=42")
    assert (
        token == {"cli": "cli-token", "custom-cli": "custom-token", "custom-sdk": "sdk-token"}[mode]
    )
    assert calls[0][0] == {"cli": "cli", "custom-cli": "custom-cli", "custom-sdk": "sdk"}[mode]
    assert calls[0][1] == "https://workspace.invalid"


def test_cli_auth_block_says_model_checks_skipped_and_exits_quietly(monkeypatch):
    class Client(FakeGateway):
        def prepare_workspace(self, **kwargs):
            assert not kwargs["interactive"]
            self.workspace_info = {
                "workspace": "https://workspace.invalid",
                "profile": "workspace-named",
                "auth_type": "CLI OAuth",
                "resolution": "state.json current_workspace",
                "signed_in": False,
                "error": SIGN_IN_HINT,
                "fix": "Run `ug claude` once to sign in.",
            }
            return self.workspace_info

        def source(self, *args):
            raise AssertionError("No model checks before workspace sign-in.")

    monkeypatch.setattr(demo_cli, "WorkspaceGateway", Client)
    output = CliRunner().invoke(demo_cli.app, ["doctor", "--all-harnesses"])
    assert output.exit_code == 1
    assert "Model checks skipped until you're signed in" in output.stderr
    assert "0 probes" not in output.stderr and "Error: 1" not in output.stderr
    assert output.stderr.rstrip().endswith("1 issue blocks the demo")


def diagnostic_fixture(kind="pass"):
    info = {
        "workspace": "https://workspace.invalid",
        "profile": "workspace-named",
        "auth_type": "CLI OAuth",
        "resolution": "state.json current_workspace",
        "signed_in": kind != "sign-in-skipped",
    }
    if kind == "sign-in-skipped":
        info.update(error=SIGN_IN_HINT, fix="Run `ug claude` once to sign in.")
        return PreflightResult(workspace=info, skipped_harnesses=["claude", "codex"])
    model = "main.models.model-a[1m]"

    def check(name, ok, detail="", hint="", blocking=True):
        return {
            "harness": "claude",
            "check": name,
            "ok": ok,
            "detail": detail,
            "hint": hint,
            "blocking": blocking,
        }

    return PreflightResult(
        workspace=info,
        checks=[
            check("Models source", True),
            check("ON routing/hook policy", True),
            check("routes:validate", True),
            check("route options", True, "2 discovered"),
            check(
                f"priced: {model}",
                kind != "block",
                "USD rates unavailable" if kind == "block" else "",
            ),
            check(f"callable: {model}", True),
        ],
        main_models={"claude": model},
        probes_executed={"claude": [model]},
        probe_plan={"claude": [model]},
        recipe_tables={
            "claude": {
                "rows": [
                    {"model": model, "status": "recipe uses and your session offers", "reason": ""},
                    {
                        "model": "main.models.model-c",
                        "status": "ineligible",
                        "reason": "model_not_in_recipe",
                    },
                ],
                "notice": "",
            }
        },
    )


@pytest.mark.parametrize(
    "kind,width", [("pass", 80), ("block", 80), ("sign-in-skipped", 80), ("pass", 40)]
)
def test_compact_diagnostic_snapshots(kind, width):
    text = render_diagnostics(diagnostic_fixture(kind), width=width)
    assert text == (SNAPSHOTS / f"{kind}-{width}.txt").read_text()
    assert max(map(len, text.splitlines())) <= width
    assert not any(symbol in text for symbol in ("╭", "│", "┏"))
    assert "model-a[1m]" not in text
    assert text.rstrip().splitlines()[-1].strip().startswith(("Ready for", "1 issue"))


def test_valid_cli_recheck_does_not_announce_a_login(monkeypatch):
    monkeypatch.setattr(databricks, "has_valid_databricks_auth", lambda host, profile: True)
    monkeypatch.setattr(databricks, "get_databricks_token", lambda host, profile: "cached")

    def forbidden(*args, **kwargs):
        raise AssertionError("Already signed in; no login is needed.")

    monkeypatch.setattr(databricks, "run_databricks_login", forbidden)
    announcements = []
    token, profile = sign_in_token(
        {"profile": "workspace-named"}, "https://workspace.invalid", announce=announcements.append
    )
    assert token == "cached" and profile == "workspace-named" and not announcements


def test_launch_and_diagnostics_share_persisted_custom_cli_identity(monkeypatch):
    monkeypatch.delenv(custom_oauth.CUSTOM_OAUTH_CLI_ENV_VAR, raising=False)
    state = {
        "profile": "DEFAULT",
        "custom_oauth": {
            "profile": "workspace-named",
            "client_id": "fixture",
            "redirect_url": "http://localhost:8020",
            "scopes": ["offline_access", "all-apis"],
        },
    }
    calls = []
    monkeypatch.setattr(
        custom_oauth,
        "get_databricks_token",
        lambda host, profile, **kwargs: calls.append((host, profile)) or "named",
    )

    assert custom_oauth.launch_token(state, "https://workspace.invalid") == "named"
    assert calls == [("https://workspace.invalid", "workspace-named")]


def test_cli_login_is_announced_only_at_the_real_login_edge(monkeypatch):
    monkeypatch.setattr(databricks, "has_valid_databricks_auth", lambda *args: False)
    events = []
    monkeypatch.setattr(
        databricks, "run_databricks_login", lambda host, profile, **kwargs: events.append("login")
    )
    monkeypatch.setattr(databricks, "get_databricks_token", lambda *args: "signed")
    token, _profile = sign_in_token(
        {"profile": "workspace-named"},
        "https://workspace.invalid",
        announce=lambda text: events.append("announce"),
    )
    assert token == "signed" and events == ["announce", "login"]


def test_configure_only_cli_selector_cannot_hide_an_existing_sdk_grant(monkeypatch):
    monkeypatch.setenv(custom_oauth.CUSTOM_OAUTH_CLI_ENV_VAR, "1")

    def shared(host, client_id, redirect_url, **kwargs):
        assert not custom_oauth.custom_oauth_cli_enabled({"client_id": "fixture"})
        assert kwargs["allow_login"] is False
        return "sdk-cached"

    monkeypatch.setattr(custom_oauth, "get_custom_client_token", shared)
    state = {
        "custom_oauth": {
            "client_id": "fixture",
            "redirect_url": "http://localhost:8020",
            "scopes": ["offline_access", "all-apis"],
        }
    }
    assert noninteractive_token(state, "https://workspace.invalid") == "sdk-cached"
    assert os.environ[custom_oauth.CUSTOM_OAUTH_CLI_ENV_VAR] == "1"
