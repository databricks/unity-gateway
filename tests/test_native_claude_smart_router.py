"""Persistent Claude Smart Router behavior with isolated native settings."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ucode import cli, skills
from ucode.agents import claude
from ucode.smart_routing import native_claude, route_validation, v2

WORKSPACE = "https://workspace.example.com"
MODEL = "system.ai.claude-sonnet-4-5"


def _spawn(tmp_path, session="first", version="2.1.325"):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"sessionId": session, "version": version}) + "\n")
    return {
        "session_id": session,
        "transcript_path": str(transcript),
        "tool_name": "Agent",
        "tool_input": {"prompt": "do the work"},
    }


@pytest.fixture
def native(monkeypatch, tmp_path):
    # Editable installs can retain an older wheel copy of the bundled Markdown.
    monkeypatch.setattr(skills, "_skills_source", lambda: Path(__file__).parents[1] / "skills")
    settings = tmp_path / "claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Read",
                            "hooks": [{"type": "command", "command": "foreign-hook"}],
                        }
                    ]
                }
            }
        )
    )
    saved = {
        "workspace": WORKSPACE,
        "profile": "workspace-profile",
        "claude_models": {"sonnet": MODEL},
    }
    monkeypatch.setattr(claude, "claude_user_settings_path", lambda: settings)
    monkeypatch.setattr(native_claude.config_io, "APP_DIR", tmp_path / "ucode")
    monkeypatch.setattr(claude, "native_settings_paths", lambda: (settings,))
    monkeypatch.setattr(native_claude, "load_state", lambda: dict(saved))
    monkeypatch.setattr(native_claude, "save_state", lambda state: saved.update(state))
    monkeypatch.setattr(native_claude, "load_managed_state", lambda _: None)
    monkeypatch.setattr(
        native_claude, "_discover_models", lambda state: list(state["claude_models"].values())
    )
    monkeypatch.setattr(native_claude, "ug_binary", lambda: "/bin/ug")
    monkeypatch.setattr(
        route_validation, "validate", lambda *_args, **_kwargs: {"routing_disabled": False}
    )
    return saved, settings


def test_enable_disable_preserves_foreign_hooks_and_creates_agents(native):
    saved, settings = native
    native_claude.set_enabled(True)
    doc = json.loads(settings.read_text())
    commands = [h["command"] for group in doc["hooks"]["PreToolUse"] for h in group["hooks"]]
    assert "foreign-hook" in commands
    assert any(native_claude.HOOK_COMMAND in command for command in commands)
    assert saved[native_claude.ENABLED_KEY] is True
    path = native_claude._agent_path(MODEL)
    assert path.read_text() == native_claude._agent_text(MODEL)
    native_claude.set_enabled(False)
    assert saved[native_claude.ENABLED_KEY] is False
    assert (
        json.loads(settings.read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        == "foreign-hook"
    )
    assert not path.exists()


def test_direct_hook_routes_generic_spawn_and_preserves_permission_review(native, monkeypatch):
    saved, _ = native
    native_claude.set_enabled(True)
    monkeypatch.setattr(
        "ucode.smart_routing.prompt_route.router_hook_token", lambda *_args, **_kw: "test-token"
    )
    calls = []

    def route(payload, **kwargs):
        calls.append(kwargs)
        return {
            "hookSpecificOutput": {
                "updatedInput": {
                    **payload["tool_input"],
                    "subagent_type": v2._routed_claude_agent_name(MODEL),
                },
                "permissionDecision": "allow",
            }
        }

    monkeypatch.setattr(v2, "route_claude_subagent", route)
    payload = {
        **_spawn(native[1].parent),
        "tool_input": {"subagent_type": "general-purpose", "prompt": "do the work"},
    }
    environment = {"ANTHROPIC_BASE_URL": f"{WORKSPACE}/ai-gateway/anthropic"}
    result = native_claude.route(payload, environment)
    assert (
        result["hookSpecificOutput"]["updatedInput"]["subagent_type"]
        == native_claude._agent_path(MODEL).stem
    )
    assert "permissionDecision" not in result["hookSpecificOutput"]
    assert calls[0]["workspace"] == WORKSPACE and calls[0]["available_models"] == [MODEL]
    assert saved[native_claude.ENABLED_KEY]
    monkeypatch.setenv("ANTHROPIC_BASE_URL", environment["ANTHROPIC_BASE_URL"])
    for key in (
        "ANTHROPIC_CUSTOM_HEADERS",
        "UCODE_SESSION_ENV_FILE",
        "CLAUDE_CODE_SUBAGENT_MODEL_FORCE",
    ):
        monkeypatch.delenv(key, raising=False)
    runner = CliRunner()
    args = [native_claude.HOOK_COMMAND, "--host", WORKSPACE]

    def invoke():
        reply = runner.invoke(cli.app, args, input=json.dumps(payload))
        assert reply.exit_code == 0, reply.output
        return reply.output.strip()

    assert json.loads(invoke()) == result
    monkeypatch.setattr(v2, "route_claude_subagent", lambda *a, **kw: None)
    assert not invoke()
    native_claude.set_enabled(False)
    monkeypatch.setattr(v2, "route_claude_subagent", route)
    assert not invoke()


@pytest.mark.parametrize(
    "change",
    [
        {"tool_input": {"subagent_type": "reviewer", "prompt": "do the work"}},
        {"tool_input": {"subagent_type": "fork", "prompt": "do the work"}},
        {"tool_input": {"resume": "previous", "prompt": "do the work"}},
        {"tool_input": {"model": "sonnet", "prompt": "do the work"}},
        {"tool_name": "Read"},
    ],
)
def test_direct_hook_skips_specialized_and_explicit_spawns(native, monkeypatch, change):
    native_claude.set_enabled(True)
    calls = []
    monkeypatch.setattr(
        "ucode.smart_routing.prompt_route.router_hook_token",
        lambda *_args, **_kw: calls.append("auth"),
    )
    payload = {"tool_name": "Agent", "tool_input": {"prompt": "do the work"}, **change}
    assert (
        native_claude.route(payload, {"ANTHROPIC_BASE_URL": f"{WORKSPACE}/ai-gateway/anthropic"})
        is None
    )
    assert not calls


def test_direct_hook_requires_matching_workspace_and_skips_ug_launch(native, monkeypatch):
    native_claude.set_enabled(True)
    calls = []
    monkeypatch.setattr(
        "ucode.smart_routing.prompt_route.router_hook_token",
        lambda *_args, **_kw: calls.append("auth"),
    )
    payload = _spawn(native[1].parent)
    for env in (
        {},
        {"ANTHROPIC_BASE_URL": "https://other.example/ai-gateway/anthropic"},
        {
            "ANTHROPIC_BASE_URL": f"{WORKSPACE}/ai-gateway/anthropic",
            "UCODE_SESSION_ENV_FILE": "/tmp/session",
        },
        {
            "ANTHROPIC_BASE_URL": f"{WORKSPACE}/ai-gateway/anthropic",
            "ANTHROPIC_CUSTOM_HEADERS": "X-Databricks-Workspace-Id: different",
        },
    ):
        assert native_claude.route(payload, env) is None
    assert not calls


def test_direct_hook_does_not_overwrite_a_user_agent(native):
    path = native_claude._agent_path(MODEL)
    path.parent.mkdir()
    path.write_text("user content")
    with pytest.raises(RuntimeError, match="agent file was changed"):
        native_claude.set_enabled(True)
    assert path.read_text() == "user content"


def test_unified_cli_enables_claude(native, monkeypatch):
    from ucode.smart_routing import controls

    saved, settings = native
    monkeypatch.setattr(controls, "_installed", lambda: set())
    result = CliRunner().invoke(cli.app, ["smart-router", "enable", "--agents", "claude"])
    assert result.exit_code == 0, result.output
    assert saved[native_claude.ENABLED_KEY] is True
    assert native_claude.HOOK_COMMAND in settings.read_text()


def test_revert_removes_only_unchanged_generated_agents(native):
    saved, settings = native
    saved["claude_models"]["opus"] = "system.ai.claude-opus-4-5"
    native_claude.set_enabled(True)
    generated = native_claude._agent_path(MODEL)
    edited = native_claude._agent_path("system.ai.claude-opus-4-5")
    generated.write_bytes(generated.read_text(encoding="utf-8").replace("\n", "\r\n").encode())
    edited.write_bytes("developer edits".encode("utf-16"))
    native_claude.cleanup()
    assert not generated.exists()
    assert edited.read_text(encoding="utf-16") == "developer edits"
    assert native_claude.HOOK_COMMAND not in settings.read_text()
    assert "foreign-hook" in settings.read_text()


def test_direct_hook_respects_native_model_policy(native, monkeypatch):
    _, settings = native
    native_claude.set_enabled(True)
    doc = json.loads(settings.read_text())
    doc["deniedModels"] = [MODEL]
    settings.write_text(json.dumps(doc))
    calls = []
    monkeypatch.setattr(
        "ucode.smart_routing.prompt_route.router_hook_token",
        lambda *_args, **_kw: calls.append("auth"),
    )
    payload = _spawn(native[1].parent)
    assert (
        native_claude.route(payload, {"ANTHROPIC_BASE_URL": f"{WORKSPACE}/ai-gateway/anthropic"})
        is None
    )
    assert not calls


def test_direct_hook_disable_during_selection_keeps_original_spawn(native, monkeypatch):
    saved, _ = native
    native_claude.set_enabled(True)
    monkeypatch.setattr(
        "ucode.smart_routing.prompt_route.router_hook_token", lambda *_args, **_kw: "test-token"
    )

    def select(payload, **kwargs):
        saved[native_claude.ENABLED_KEY] = False
        return {
            "hookSpecificOutput": {
                "updatedInput": {"subagent_type": v2._routed_claude_agent_name(MODEL)}
            }
        }

    monkeypatch.setattr(v2, "route_claude_subagent", select)
    payload = _spawn(native[1].parent)
    assert (
        native_claude.route(payload, {"ANTHROPIC_BASE_URL": f"{WORKSPACE}/ai-gateway/anthropic"})
        is None
    )


def test_unvalidated_route_keeps_original_spawn(native, monkeypatch):
    native_claude.set_enabled(True)
    monkeypatch.setattr(
        "ucode.smart_routing.prompt_route.router_hook_token", lambda *_args, **_kw: "test-token"
    )
    monkeypatch.setattr(
        route_validation, "validate", lambda *_args, **_kwargs: {"routing_disabled": True}
    )
    monkeypatch.setattr(
        v2,
        "route_claude_subagent",
        lambda *_args, **_kwargs: pytest.fail("must not select a route"),
    )
    payload = _spawn(native[1].parent)
    assert (
        native_claude.route(payload, {"ANTHROPIC_BASE_URL": f"{WORKSPACE}/ai-gateway/anthropic"})
        is None
    )


def test_workspace_selection_and_provider_must_match(native):
    saved, _ = native
    saved["workspace_id"] = "123"
    saved["provider_services"] = {"claude": "catalog.schema.provider"}
    from ucode.constants import MODEL_PROVIDER_SERVICE_HEADER
    from ucode.workspace import selector_headers

    headers = {**selector_headers("123"), MODEL_PROVIDER_SERVICE_HEADER: "catalog.schema.provider"}
    env = {
        "ANTHROPIC_BASE_URL": f"{WORKSPACE}/ai-gateway/anthropic",
        "ANTHROPIC_CUSTOM_HEADERS": "\n".join(f"{key}: {value}" for key, value in headers.items()),
    }
    assert native_claude._workspace_matches(saved, env)
    env["ANTHROPIC_CUSTOM_HEADERS"] += "\n" + MODEL_PROVIDER_SERVICE_HEADER + ": another"
    assert not native_claude._workspace_matches(saved, env)


def test_direct_hook_honors_routing_off_environment(native, monkeypatch):
    from ucode.constants import SMART_ROUTING_ENV_KEYS

    native_claude.set_enabled(True)
    calls = []
    monkeypatch.setattr(
        "ucode.smart_routing.prompt_route.router_hook_token",
        lambda *_args, **_kw: calls.append("auth"),
    )
    payload = _spawn(native[1].parent)
    env = {
        "ANTHROPIC_BASE_URL": f"{WORKSPACE}/ai-gateway/anthropic",
        **dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"),
    }
    assert native_claude.route(payload, env) is None
    assert not calls


@pytest.mark.parametrize("key", ["disableAllHooks", "allowManagedHooksOnly"])
def test_enable_refuses_hook_lockdown_without_writing(native, key):
    saved, settings = native
    doc = json.loads(settings.read_text())
    doc[key] = True
    settings.write_text(json.dumps(doc))
    with pytest.raises(RuntimeError, match="prevent user hooks"):
        native_claude.set_enabled(True)
    assert native_claude.ENABLED_KEY not in saved
    assert not native_claude._agent_path(MODEL).exists()
    assert native_claude.HOOK_COMMAND not in settings.read_text()


@pytest.mark.parametrize("model", ["catalog.schema.my-custom-model", "system.ai.gpt-5-6"])
def test_full_catalog_routes_exact_nonfamily_model(native, monkeypatch, model):
    saved, _ = native
    saved["claude_models"]["extra"] = model
    native_claude.set_enabled(True)
    monkeypatch.setattr(
        "ucode.smart_routing.prompt_route.router_hook_token", lambda *_args, **_kw: "test-token"
    )
    captured = []

    def select(host, token, prompt, options, **kwargs):
        captured.extend(name for name, _ in options)
        return v2.routing.RoutingDecision(model=model), None

    monkeypatch.setattr(v2.routing, "select_route", select)
    payload = _spawn(native[1].parent)
    result = native_claude.route(
        payload, {"ANTHROPIC_BASE_URL": f"{WORKSPACE}/ai-gateway/anthropic"}
    )
    assert model in captured
    slug = result["hookSpecificOutput"]["updatedInput"]["subagent_type"]
    assert slug == native_claude._agent_path(model).stem
    assert f"model: {json.dumps(model)}" in native_claude._agent_path(model).read_text()


def test_enable_discovers_full_gateway_catalog(monkeypatch):
    from ucode.state import set_managed_model_source_expansions

    models = [MODEL, "catalog.schema.custom", "system.ai.gpt-5-6"]
    saved = {"workspace": WORKSPACE, "profile": "workspace-profile"}
    monkeypatch.setattr(native_claude, "load_managed_state", lambda _: None)
    monkeypatch.setattr(claude, "native_settings_paths", lambda: ())
    monkeypatch.setattr(v2, "model_picker_catalog", lambda **_kwargs: None)
    monkeypatch.setattr(native_claude, "launch_token", lambda state, host: "test-token")
    monkeypatch.setattr(
        native_claude,
        "fetch_anthropic_gateway_models",
        lambda host, token, **kwargs: ([{"id": model} for model in models], None),
    )
    assert native_claude._discover_models(saved) == models
    saved["claude_static_models"] = ["system.ai.*", models[1]]
    set_managed_model_source_expansions(saved, "claude", {"system.ai.*": [MODEL]})
    assert native_claude._discover_models(saved) == models[:2]
    saved[native_claude.MODELS_KEY] = models
    assert native_claude._models(saved) == models[:2]


def test_enable_refuses_legacy_alias_instead_of_substituting(native, monkeypatch):
    saved, settings = native
    monkeypatch.setattr(
        native_claude, "_discover_models", lambda state: ["databricks-claude-sonnet-4"]
    )
    with pytest.raises(RuntimeError, match="legacy aliases"):
        native_claude.set_enabled(True)
    assert native_claude.ENABLED_KEY not in saved
    assert native_claude.HOOK_COMMAND not in settings.read_text()


def test_skill_controls_one_direct_session_without_a_launcher(native, monkeypatch):
    saved, settings = native
    monkeypatch.delenv("UCODE_SESSION_ENV_FILE", raising=False)
    monkeypatch.delenv("UCODE_SMART_ROUTER_PYTHON", raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"{WORKSPACE}/ai-gateway/anthropic")
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    native_claude.set_enabled(True)
    skill = settings.parent / "skills" / "smart-router" / "SKILL.md"
    assert "claude-native-router-session" in skill.read_text(encoding="utf-8")
    runner = CliRunner()

    def toggle(action, session):
        result = runner.invoke(
            cli.app, ["claude-native-router-session", action, "--session", session]
        )
        assert result.exit_code == 0, result.output
        return result.output

    assert "off" in toggle("off", "first")
    assert "off" in toggle("status", "first")
    assert "is on" in toggle("status", "second")
    assert saved[native_claude.ENABLED_KEY]
    calls = []
    monkeypatch.setattr(
        "ucode.smart_routing.prompt_route.router_hook_token",
        lambda *_args, **_kw: calls.append("auth"),
    )
    payload = _spawn(native[1].parent)
    env = {"ANTHROPIC_BASE_URL": f"{WORKSPACE}/ai-gateway/anthropic"}
    assert native_claude.route(payload, env) is None
    assert not calls
    assert "is on" in toggle("on", "first")
    native_claude.route(payload, env)
    assert calls
    native_claude.cleanup()
    assert not skill.exists()


def test_skill_conflict_stops_enable_and_revert_preserves_edits(native):
    _, settings = native
    path = settings.parent / "skills" / "smart-router" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("my skill")
    with pytest.raises(RuntimeError, match="existing Smart Router skill"):
        native_claude.set_enabled(True)
    assert path.read_text() == "my skill"
    assert native_claude.HOOK_COMMAND not in settings.read_text()
    path.unlink()
    native_claude.set_enabled(True)
    native_claude.set_enabled(True)
    path.write_text("edited locally")
    native_claude.cleanup()
    assert path.read_text() == "edited locally"


def test_direct_session_rejects_wrong_workspace_and_unsafe_id(native, monkeypatch):
    native_claude.set_enabled(True)
    monkeypatch.delenv("UCODE_SESSION_ENV_FILE", raising=False)
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://other.example/ai-gateway/anthropic")
    with pytest.raises(RuntimeError, match="workspace"):
        native_claude.session_control("off", "first")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"{WORKSPACE}/ai-gateway/anthropic")
    with pytest.raises(ValueError, match="session ID"):
        native_claude.session_control("off", "../another")


@pytest.mark.parametrize("case", ["old", "unknown", "mismatch", "missing", "forced"])
def test_direct_hook_requires_compatible_running_client(native, monkeypatch, case):
    native_claude.set_enabled(True)
    calls = []
    monkeypatch.setattr(
        "ucode.smart_routing.prompt_route.router_hook_token",
        lambda *_args, **_kw: calls.append("auth"),
    )
    env = {"ANTHROPIC_BASE_URL": f"{WORKSPACE}/ai-gateway/anthropic"}
    version = {"old": "2.1.290", "unknown": "unknown"}.get(case, "2.1.325")
    payload = _spawn(native[1].parent, version=version)
    if case == "mismatch":
        payload["session_id"] = "different"
    if case == "missing":
        Path(payload["transcript_path"]).unlink()
    if case == "forced":
        env["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"] = "1"
    assert native_claude.route(payload, env) is None
    assert not calls


@pytest.mark.parametrize(
    "args",
    [
        ["claude-desktop"],
        ["claude", "claude-desktop"],
        ["claude-desktop,claude"],
        ["--agents", "claude,claude-desktop"],
    ],
)
def test_cli_and_local_desktop_share_one_preference(native, args):
    saved, settings = native
    runner = CliRunner()
    result = runner.invoke(cli.app, ["smart-router", "enable", *args])
    assert result.exit_code == 0, result.output
    assert saved[native_claude.ENABLED_KEY]
    assert settings.read_text().count(native_claude.HOOK_COMMAND) == 1
    status = runner.invoke(cli.app, ["smart-router", "status"])
    assert status.exit_code == 0, status.output
    assert any(
        "CLI" in line and "Desktop Code" in line and "installed" in line
        for line in status.output.splitlines()
    )
    result = runner.invoke(cli.app, ["smart-router", "disable", "claude"])
    assert result.exit_code == 0, result.output
    assert not saved[native_claude.ENABLED_KEY]
    assert native_claude.HOOK_COMMAND not in settings.read_text()


@pytest.mark.parametrize(
    "args",
    [["claude", "codex"], ["claude", "--all"], ["claude", "--agents", "cowork"], ["claude,"]],
)
def test_invalid_target_list_is_rejected_before_any_writes(native, args):
    saved, settings = native
    result = CliRunner().invoke(cli.app, ["smart-router", "enable", *args])
    assert result.exit_code != 0
    assert native_claude.ENABLED_KEY not in saved
    assert native_claude.HOOK_COMMAND not in settings.read_text()


def test_configure_smart_router_controls_native_claude(native):
    saved, settings = native
    runner = CliRunner()
    result = runner.invoke(cli.app, ["configure", "smart-router", "enable", "claude"])
    assert result.exit_code == 0, result.output
    assert saved[native_claude.ENABLED_KEY]
    assert native_claude.HOOK_COMMAND in settings.read_text()
    result = runner.invoke(cli.app, ["configure", "smart-router", "disable", "claude-desktop"])
    assert result.exit_code == 0, result.output
    assert not saved[native_claude.ENABLED_KEY]
    assert native_claude.HOOK_COMMAND not in settings.read_text()


@pytest.mark.parametrize("scope", [[], ["--user"]])
@pytest.mark.parametrize("targets", [["claude,codex"], ["--all"]])
def test_uninstall_cleans_disabled_claude_and_codex_without_a_provider(
    native, scope, targets, monkeypatch
):
    from ucode.smart_routing import native_codex

    saved, settings = native
    native_claude.set_enabled(True)
    skill = settings.parent / "skills/smart-router/SKILL.md"
    assert skill.is_file()
    if targets == ["--all"]:
        native_claude.set_enabled(False)
    else:
        skill.write_text("my edits")
    # Simulate an earlier Codex installation whose provider has since been removed.
    home = settings.parent.parent / "codex"
    home.mkdir()
    hooks = home / "hooks.json"
    hooks.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"hooks": [{"command": "other"}, {"command": "ug " + native_codex.HOOK}]}
                    ]
                }
            }
        )
    )
    native_codex.config_io.atomic_write_json(
        native_codex.config_io.APP_DIR / "native-codex-routing.json",
        {"hooks_path": str(hooks), "generation": None},
    )
    monkeypatch.setattr(native_codex, "available", lambda: pytest.fail("no provider lookup"))
    runner = CliRunner()
    for _ in range(2):
        result = runner.invoke(
            cli.app, ["configure", "smart-router", "uninstall", *targets, *scope]
        )
        assert result.exit_code == 0, result.output
    assert not saved[native_claude.ENABLED_KEY]
    assert "foreign-hook" in settings.read_text()
    assert native_claude.HOOK_COMMAND not in settings.read_text()
    assert not native_claude._agent_path(MODEL).exists()
    if targets == ["--all"]:
        assert not skill.exists()
    else:
        assert skill.read_text() == "my edits"
    assert native_codex.HOOK not in hooks.read_text() and "other" in hooks.read_text()
    assert not native_codex.preference()


def test_installed_claude_can_start_off_and_enable_one_session(native, monkeypatch):
    saved, settings = native
    native_claude.set_enabled(True, default_enabled=False)
    monkeypatch.delenv("UCODE_SESSION_ENV_FILE", raising=False)
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"{WORKSPACE}/ai-gateway/anthropic")
    calls = []
    monkeypatch.setattr(
        "ucode.smart_routing.prompt_route.router_hook_token",
        lambda *_args, **_kw: calls.append("auth"),
    )
    initial = settings.read_bytes(), dict(saved)
    env = {"ANTHROPIC_BASE_URL": f"{WORKSPACE}/ai-gateway/anthropic"}
    assert native_claude.session_control("status", "first") == "off"
    assert native_claude.route(_spawn(settings.parent), env) is None
    assert native_claude.session_control("on", "first") == "on"
    assert native_claude.session_control("status", "other") == "off"
    assert native_claude.route(_spawn(settings.parent, "other"), env) is None
    assert not calls
    native_claude.route(_spawn(settings.parent), env)
    assert calls
    assert native_claude.session_control("off", "first") == "off"
    assert initial == (settings.read_bytes(), saved)


@pytest.mark.parametrize("scope", [[], ["--user"]])
@pytest.mark.parametrize("policy", [None, "claude", "codex"])
def test_install_claude_honors_workspace_default_and_can_toggle(native, monkeypatch, scope, policy):
    from ucode import managed_config

    _, settings = native
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"{WORKSPACE}/ai-gateway/anthropic")
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    monkeypatch.delenv("UCODE_SESSION_ENV_FILE", raising=False)
    monkeypatch.setattr(
        managed_config,
        "load_managed_state",
        lambda key: (
            {"enabled_agents": {policy: {"smart_routing_enabled": key == WORKSPACE}}}
            if policy
            else None
        ),
    )
    runner = CliRunner()
    result = runner.invoke(cli.app, ["configure", "smart-router", "install", "claude", *scope])
    assert result.exit_code == 0, result.output
    assert native_claude.HOOK_COMMAND in settings.read_text()
    assert (settings.parent / "skills/smart-router/SKILL.md").is_file()
    expected = "on" if policy == "claude" else "off"
    assert native_claude.session_control("status", "test") == expected
    assert native_claude.session_control("on", "test") == "on"
    assert native_claude.session_control("off", "test") == "off"
    assert native_claude.session_control("status", "fresh") == expected


def test_refresh_replaces_owned_agents_and_removes_stale_models(native, monkeypatch):
    saved, settings = native
    monkeypatch.setattr("ucode.state.load_state", lambda: dict(saved))
    native_claude.set_enabled(True)
    path = native_claude._agent_path(MODEL)
    original = native_claude._agent_text
    monkeypatch.setattr(native_claude, "_agent_text", lambda model: original(model) + "updated\n")
    native_claude.set_enabled(True)
    assert path.read_text().endswith("updated\n")
    saved["claude_models"] = {"sonnet": "system.ai.glm-5-3-flash"}
    native_claude.set_enabled(True)
    assert not path.exists()
    result = CliRunner().invoke(cli.app, ["smart-router", "disable", "--all"])
    assert result.exit_code == 0, result.output
    assert not saved[native_claude.ENABLED_KEY]
    assert native_claude.HOOK_COMMAND not in settings.read_text()


def test_targeted_setup_reports_claude_failure_and_still_attempts_cowork(native, monkeypatch):
    from ucode.agents.desktop import cowork_routing

    calls = []
    monkeypatch.setattr(
        cowork_routing, "configure_preference", lambda state, action: calls.append(action)
    )
    native[1].write_text(json.dumps({"disableAllHooks": True}))
    result = CliRunner().invoke(cli.app, ["smart-router", "enable", "--agents", "claude,cowork"])
    assert result.exit_code == 1 and "hooks" in result.output
    assert calls == ["on"]


def test_legacy_hook_without_host_never_blocks_claude():
    result = CliRunner().invoke(cli.app, ["claude-native-router-hook"], input="{}")
    assert result.exit_code == 0, result.output


def test_disabling_other_workspace_preserves_active_hooks(native, monkeypatch):
    saved, settings = native
    native_claude.set_enabled(True)
    other = {"workspace": "https://other.example.com"}
    monkeypatch.setattr(native_claude, "load_state", lambda: other)
    monkeypatch.setattr(native_claude, "save_state", other.update)
    native_claude.set_enabled(False)
    assert native_claude.HOOK_COMMAND in settings.read_text()
    assert native_claude._agent_path(MODEL).is_file()
    assert not other[native_claude.ENABLED_KEY]
