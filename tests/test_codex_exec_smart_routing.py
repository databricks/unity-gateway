"""Native headless dispatch, without replacing exec with a TUI or consuming stdin."""

import io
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
        (["exec", "--image", "review", "--", "task"], True),
        (["exec", "-i", "help", "--", "task"], True),
        (["exec", "--image", "-", "review", "--", "task"], True),
        (["exec", "-i", "first.png", "review", "help", "--", "task"], True),
        (["exec", "--image", "first.png", "--image", "review", "--", "task"], True),
        (["exec", "--image=review", "--", "help"], True),
        (["exec", "-ihelp", "--", "review"], True),
        (["exec", "-a", "never", "task"], True),
        (["exec", "-ohelp", "task"], True),
        (["exec", "--image", "first.png", "review", "--help"], False),
        (["exec", "--image=first.png", "review"], False),
        (["exec", "-ifirst.png", "help", "resume"], False),
        (["exec", "-i", "first.png", "--json", "review"], False),
        (["exec", "--image", "first.png", "--no-subagents", "task"], False),
        (["exec", "--image", "first.png", "--", "--no-subagents"], True),
        (["exec", "--image", "review", "--json", "resume", "--last", "task"], True),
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
        ["exec", "--image", "review", "help", "--json", "task"],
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
    launch_config = {"model": "saved-resume-model"} if args[1:2] == ["resume"] else None
    with pytest.raises(SystemExit) as exc:
        v2.launch_codex(
            {"workspace": "https://example.databricks.com", "codex_models": ["model-a"]},
            args,
            binary="/native/codex",
            start_model="fallback",
            configured_model="settings-model",
            render_overlay=lambda *a, **kw: {},
            managed_hooks=managed_hooks,
            launch_config=launch_config,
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
    model_overrides = [value for value in overrides if value.startswith("model=")]
    assert model_overrides == (['model="saved-resume-model"'] if launch_config else [])
    assert not any("smart_router_state=" in value for value in overrides)
    assert not any("statusline" in value for value in overrides)
    assert not any("trusted_hash" in value or "bypass-hook-trust" in value for value in argv)


@pytest.mark.parametrize(
    "preset,installed,reason",
    [
        (config.SUBAGENT_AUTO_V0, "0.179.0", "Auto picker"),
        (config.SUBAGENT_AUTO_SAVINGS_V0, "0.179.0", "Auto picker"),
        (config.FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0, "0.179.0", "first-prompt"),
        (config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0, "0.179.0", "first-prompt"),
        (None, "0.179.0", "first-prompt"),
        (PRESET, "0.170.0", "requires Codex 0.171.0"),
        (PRESET, "unknown", "Could not determine"),
    ],
)
@pytest.mark.parametrize("args", [["exec", "--json", "-"], ["exec", "resume", "--last", "next"]])
def test_headless_fallback_keeps_native_streams_status_and_environment(
    monkeypatch, tmp_path, capsys, preset, installed, reason, args
):
    if preset is None:
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
    else:
        monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, preset)
    inherited = dict(os.environ)
    profile = tmp_path / "ucode.config.toml"
    profile.write_text('model_provider = "Databricks"\n')
    monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile)
    monkeypatch.setattr(codex, "agent_version", lambda *a, **kw: installed)
    monkeypatch.setattr(codex, "_use_legacy_layout", lambda: False)
    monkeypatch.setattr(codex, "settings_default_model", lambda _: None)
    monkeypatch.setattr(
        codex.agents, "ensure_minimum_version", lambda *a, **kw: pytest.fail("interactive upgrade")
    )
    monkeypatch.setattr(
        codex, "_launch_smart_routing", lambda *a, **kw: pytest.fail("unavailable routing")
    )
    stdin = io.StringIO("caller's piped prompt\n")
    monkeypatch.setattr("sys.stdin", stdin)

    def native(argv):
        assert argv[-len(args) :] == args
        assert stdin.read() == "caller's piped prompt\n"
        assert not v2.smart_routing_enabled(None, default=False, agent="codex")
        assert not any("smart_router_recipe_name" in a or "hooks." in a for a in argv)
        print('{"type":"native-result"}')
        raise SystemExit(7)

    monkeypatch.setattr(codex, "exec_or_spawn", native)
    with pytest.raises(SystemExit) as exc:
        codex.launch({}, args, options=LaunchOptions(launch_smart_routing=True))
    assert exc.value.code == 7
    captured = capsys.readouterr()
    assert captured.out == '{"type":"native-result"}\n'
    assert reason in captured.err
    assert "without smart routing" in captured.err
    for key in (*v2.SMART_ROUTING_CONFIG_KEYS, config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR):
        assert os.getenv(key) == inherited.get(key)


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
