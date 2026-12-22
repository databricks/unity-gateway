"""Native headless dispatch, without replacing exec with a TUI or consuming stdin."""

import json
import os
from concurrent.futures import Future

import pytest
from typer.testing import CliRunner

from ucode import cli, codex_config
from ucode.agents import LaunchOptions, codex
from ucode.smart_routing import config, route_validation, session_env, v2

PRESET = "subagent_orch_v0_router_policies_v1_routed_effort_v0"


@pytest.mark.parametrize(
    "args,expected",
    [
        (["exec"], True),
        (["e", "--json", "-"], True),
        (["-cmodel=exec", "exec", "--json", "task"], True),
        (["--model", "exec", "e", "task"], True),
        (["-C", "exec", "exec", "--output-last-message", "--help", "task"], True),
        (["exec", "resume", "--last", "--json", "next task"], True),
        (["exec", "fork", "session-id", "task"], True),
        (["exec", "--", "--help"], True),
        (["exec", "--json", "review"], False),
        (["exec", "help", "resume"], False),
        (["exec", "--help"], False),
        (["--help", "exec"], False),
        (["exec", "--remote=ws://example", "task"], False),
        (["exec", "--cloud", "task"], False),
        (["exec", "--oss", "task"], False),
        (["exec", "--no-subagents", "task"], False),
        (["--local-provider", "ollama", "exec", "task"], False),
        (["review"], False),
        (["resume"], False),
        (["app-server"], False),
        (["--", "exec"], False),
        (["explain exec"], False),
        (["--unknown", "exec"], False),
    ],
)
def test_exec_launch_classification(args, expected):
    assert codex_config.is_codex_exec_launch(args) is expected


@pytest.mark.parametrize("separator", [[], ["--"]])
@pytest.mark.parametrize("disabled", [False, True])
@pytest.mark.parametrize(
    "args",
    [
        ["exec", "task"],
        ["exec", "--json", "-"],
        ["exec", "resume", "--last", "task"],
        ["-c", "developer_instructions=caller guidance", "exec", "--json", "task"],
    ],
)
def test_real_typer_context_keeps_exec_routing(monkeypatch, separator, disabled, args):
    monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, PRESET)
    inherited = dict(os.environ)
    seen = []

    def launch(_tool, ctx, **_kwargs):
        seen.append((ctx.args, v2.smart_routing_enabled(None, default=False, agent="codex")))

    monkeypatch.setattr(cli, "_launch_tool", launch)
    result = CliRunner().invoke(
        cli.app,
        ["codex", *(["--disable-smart-routing"] if disabled else []), *separator, *args],
    )
    assert result.exit_code == 0, result.output
    assert seen == [(args, not disabled)]
    assert os.environ == inherited


@pytest.mark.parametrize("managed_hooks", [False, True])
@pytest.mark.parametrize("args", [["exec", "--json", "-"], ["exec", "resume", "--last", "task"]])
def test_native_exec_handoff_preserves_arguments_and_settings(
    monkeypatch, tmp_path, managed_hooks, args
):
    monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, PRESET)
    monkeypatch.setattr(v2, "launch_token", lambda *_: "synthetic-token")
    monkeypatch.setattr(v2, "custom_catalog_path", lambda: None)
    monkeypatch.setattr(v2, "codex_managed_config_path", lambda: None)
    monkeypatch.setattr(v2, "codex_app_server_session_directory", lambda: tmp_path)
    monkeypatch.setattr(v2, "mark_codex_app_server_session", lambda _: None)
    monkeypatch.setattr(v2, "prune_stale_codex_app_server_sessions", lambda: None)
    monkeypatch.setattr(
        v2, "_codex_routing_catalog", lambda *a, **kw: str(tmp_path / "catalog.json")
    )
    monkeypatch.setattr(v2, "_refresh_savings_prices", lambda *a, **kw: None)
    monkeypatch.setattr(v2, "check_resolver_trust_once", lambda *a: None)
    checked = []

    def validate(*a, **kw):
        checked.append(True)
        future = Future()
        future.set_result({"routing_disabled": False})
        return future

    monkeypatch.setattr(route_validation, "start", validate)
    monkeypatch.setattr(
        v2.subprocess_cross_os, "popen", lambda *a, **kw: pytest.fail("exec must remain native")
    )
    captured = []

    def handoff(argv):
        assert checked
        captured.append(argv)
        assert session_env.session_revision() == PRESET
        raise SystemExit(23)

    monkeypatch.setattr(v2, "exec_or_spawn", handoff)
    with pytest.raises(SystemExit) as exc:
        v2.launch_codex(
            {"workspace": "https://example.databricks.com", "codex_models": ["model-a"]},
            args,
            binary="/native/codex",
            start_model="fallback",
            configured_model="settings-model",
            render_overlay=lambda *a, **kw: {},
            managed_hooks=managed_hooks,
        )
    assert exc.value.code == 23
    [argv] = captured
    assert argv[-len(args) :] == args
    overrides = argv[1 : -len(args)]
    assert (
        "responses_api_metadata.smart_router_recipe_name="
        + json.dumps(v2.routing.configured_router_name())
        in overrides
    )
    assert 'responses_api_metadata.default_model="settings-model"' in overrides
    assert "features.hooks=true" in overrides
    assert any(value.startswith("hooks.PreToolUse=") for value in overrides) is not managed_hooks
    assert not any(value.startswith("model=") for value in overrides)
    assert not any("smart_router_state=" in value for value in overrides)
    assert not any("statusline" in value for value in overrides)
    assert not any("trusted_hash" in value or "bypass-hook-trust" in value for value in argv)


def test_first_prompt_preset_refuses_headless_switch_before_auth(monkeypatch):
    monkeypatch.setenv(
        config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0
    )
    monkeypatch.setattr(v2, "launch_token", lambda *_: pytest.fail("must refuse before auth"))
    with pytest.raises(RuntimeError, match="not first-prompt model switching"):
        v2.launch_codex({}, ["exec", "-"], binary="codex", start_model=None, render_overlay=dict)


@pytest.mark.parametrize("version", config.CODEX_AUTO_VERSIONS)
def test_auto_picker_is_explicitly_unsupported_headlessly(monkeypatch, version):
    monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, version)
    with pytest.raises(RuntimeError, match="cannot use the native Auto picker"):
        v2.launch_codex({}, ["exec", "-"], binary="codex", start_model=None, render_overlay=dict)


def test_outdated_headless_codex_never_prompts_for_upgrade(monkeypatch):
    monkeypatch.setattr(codex, "agent_version", lambda *_: "0.170.0")
    monkeypatch.setattr(
        codex.agents, "ensure_minimum_version", lambda *a, **kw: pytest.fail("interactive upgrade")
    )
    with pytest.raises(RuntimeError, match="requires Codex 0.171.0"):
        codex.launch({}, ["exec", "-"], options=LaunchOptions(launch_smart_routing=True))


def test_managed_headless_version_fallback_never_prompts(monkeypatch):
    monkeypatch.setattr(codex, "agent_version", lambda *_: "0.170.0")
    monkeypatch.setattr(
        codex.agents, "ensure_minimum_version", lambda *a, **kw: pytest.fail("interactive upgrade")
    )
    auth = codex.launch_relay_and_routing(
        {},
        None,
        provider="provider",
        parent_schema=None,
        relayed=False,
        routed=True,
        managed_routing=True,
        workspace_routing_enabled=True,
        allow_upgrade=False,
    )
    assert "requires Codex 0.171.0" in auth.routing_unavailable
