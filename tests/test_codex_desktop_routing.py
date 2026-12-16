"""Desktop routing consumes configure's catalog and preserves native fallback."""

from __future__ import annotations

import base64
import copy
import json
import os
import re
import shlex
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import tomlkit
from typer.testing import CliRunner

from ucode import cli, config_io, managed_config, managed_files, published_agent_config
from ucode.agents import codex
from ucode.agents.desktop import codex_routing as desktop
from ucode.smart_routing import codex_routing as routing

WS = "https://workspace.example"
PARENT = "system.ai.gpt-6-1-sol"
CHILD = "system.ai.kimi-k3-1-pro"


@pytest.fixture(autouse=True)
def native_approval(monkeypatch):
    from ucode.agents.desktop import codex_hook_approval

    calls = []
    monkeypatch.setattr(codex_hook_approval, "approve_hook", lambda: calls.append(True) or True)
    return calls


@pytest.fixture
def managed_device(device, monkeypatch):
    requirements = device.root / "requirements.toml"
    monkeypatch.setattr(managed_files, "CODEX_SYSTEM_REQUIREMENTS_PATH", requirements)
    if managed_files.current_os() is managed_files.OS.WINDOWS:
        monkeypatch.setattr(desktop, "codex_managed_config_path", lambda: requirements)
    monkeypatch.setattr(config_io, "APP_DIR", device.root / "ug-user")
    monkeypatch.setattr(
        desktop.workspace, "workspace_id_args", lambda host: ["--workspace-id", "123"]
    )

    def install():
        group = desktop.managed_group(WS)
        requirements.write_text(tomlkit.dumps({"hooks": {"PreToolUse": [group]}}))
        return group

    return device, install


@pytest.mark.parametrize("platform", [managed_files.OS.LINUX, managed_files.OS.WINDOWS])
def test_managed_hook_uses_platform_requirements_not_user_hooks(device, monkeypatch, platform):
    requirements = device.root / "requirements.toml"
    group = desktop.managed_group(WS)
    requirements.write_text(tomlkit.dumps({"hooks": {"PreToolUse": [group]}}))
    monkeypatch.setattr(managed_files, "current_os", lambda: platform)
    monkeypatch.setattr(managed_files, "CODEX_SYSTEM_REQUIREMENTS_PATH", requirements)
    monkeypatch.setattr(
        desktop,
        "codex_managed_config_path",
        lambda: requirements if platform is managed_files.OS.WINDOWS else None,
    )
    assert desktop.installed_group() == group
    requirements.unlink()
    desktop.hooks_path().write_text(json.dumps({"hooks": {"PreToolUse": [group]}}))
    assert desktop.managed_binding() is None


def test_managed_on_off_preserves_policy_and_never_requests_approval(managed_device, monkeypatch):
    device, install = managed_device
    assert command("on").exit_code == 0
    foreign = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user"}]}
    path = desktop.hooks_path()
    document = read_hooks()
    document["hooks"]["PreToolUse"].append(foreign)
    path.write_text(json.dumps(document))
    group = install()
    policy = managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH.read_bytes()
    monkeypatch.setattr(
        cli, "_stdin_is_interactive", lambda: pytest.fail("managed hook needs no approval")
    )

    assert desktop.status(device.state) == (True, True)
    result = command("on")
    assert result.exit_code == 0, result.output
    assert read_hooks()["hooks"]["PreToolUse"] == [foreign]
    assert desktop.installed_group() == group
    for action, enabled in (("off", False), ("on", True), ("off", False)):
        result = command(action)
        assert result.exit_code == 0, result.output
        assert desktop.status(device.state) == (enabled, True)
        assert managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH.read_bytes() == policy


def test_managed_hook_routes_without_user_setup_and_honors_off(managed_device, routed, monkeypatch):
    device, install = managed_device
    group = install()
    system = device.root / "system-config.toml"
    user = device.home / "config.toml"
    system.write_bytes(user.read_bytes())
    user.unlink()
    monkeypatch.setattr(desktop, "codex_system_config_path", lambda: system)
    monkeypatch.setattr(cli, "load_state", lambda: {})
    policy = device.root / "machine-policy.json"
    monkeypatch.setattr(managed_config, "MANAGED_CONFIG_PATH", policy)
    policy.write_text(
        json.dumps(
            {
                "workspace": desktop.workspace.workspace_key(WS, "123"),
                "config": {
                    "enabled_agents": [
                        {
                            "agent": "CODING_AGENT_CODEX",
                            "config": {"models": {"model_services": [PARENT, CHILD]}},
                        }
                    ]
                },
            }
        )
    )
    tokens = []
    monkeypatch.setattr(
        cli, "_router_hook_token", lambda *args: tokens.append(args) or "synthetic-token"
    )
    argv = shlex.split(group["hooks"][0]["command"])
    result = invoke(payload(device), argv)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["model"] == CHILD
    assert tokens == [(WS, None, False)]
    assert len(routed) == 1
    assert command("off").exit_code == 0
    assert invoke(payload(device), argv).stdout == ""
    assert len(routed) == 1


@pytest.mark.parametrize(
    ("originator", "should_route"),
    [("Codex Desktop", True), ("codex_work_desktop", True), ("Codex CLI", False)],
)
def test_managed_hook_routes_only_desktop_spawns(managed_device, routed, originator, should_route):
    device, install = managed_device
    group = install()
    request = payload(
        device, version="v1", tool="multi_agent_v1.spawn_agent", originator=originator
    )
    result = invoke(request, shlex.split(group["hooks"][0]["command"]))
    assert result.exit_code == 0, result.output
    if should_route:
        assert routed
        assert json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["model"] == CHILD
    else:
        assert not routed and result.stdout == ""


def test_managed_generated_requirements_route_and_reject_active_source(
    managed_device, routed, monkeypatch
):
    device, _ = managed_device
    raw = {
        "default_agent": "CODING_AGENT_CODEX",
        "enabled_agents": [
            {
                "agent": "CODING_AGENT_CODEX",
                "config": {
                    "models": {"model_services": [PARENT, CHILD]},
                    "smart_routing": {"enabled": True},
                },
            }
        ],
    }
    manifest = managed_config.normalize_managed_config(raw)
    monkeypatch.setattr(published_agent_config, "agent_version", lambda *args: "0.177.4")
    monkeypatch.setattr(managed_files, "per_user_paths", lambda paths: [])
    monkeypatch.setattr(
        codex,
        "workspace_headers",
        lambda url: desktop.workspace.selector_headers("123") if url == WS else {},
    )
    requirements = managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH
    requirements.write_text(
        tomlkit.dumps(
            published_agent_config.codex_requirements_ug_values(
                manifest, WS, databricks_profile="eng", use_pat=True
            )
        )
    )
    policy = device.root / "machine-policy.json"
    monkeypatch.setattr(managed_config, "MANAGED_CONFIG_PATH", policy)
    policy.write_text(
        json.dumps({"workspace": desktop.workspace.workspace_key(WS, "123"), "config": raw})
    )
    device.state["use_pat"] = True
    group = desktop.installed_group()
    assert group is not None

    tokens = []
    monkeypatch.setattr(
        cli, "_router_hook_token", lambda *args: tokens.append(args) or "synthetic-token"
    )
    result = invoke(payload(device), shlex.split(group["hooks"][0]["command"]))
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["model"] == CHILD
    assert tokens == [(WS, "eng", True)]

    monkeypatch.setenv("UG_CODEX_MODEL_PROVIDER_SERVICE", "other-source")
    result = invoke(payload(device), shlex.split(group["hooks"][0]["command"]))
    assert result.stdout == ""
    assert len(routed) == 1 and len(tokens) == 1


def test_managed_hook_supersedes_old_user_handler_without_double_routing(managed_device, routed):
    device, install = managed_device
    old_argv = installed_argv()
    group = install()
    assert invoke(payload(device), old_argv).stdout == ""
    assert routed == []
    assert invoke(payload(device), shlex.split(group["hooks"][0]["command"])).exit_code == 0
    assert len(routed) == 1


def test_managed_hook_rejects_another_workspace_before_auth(managed_device, routed, monkeypatch):
    device, install = managed_device
    group = install()
    device.state["workspace"] = "https://other.example"
    config_path = device.home / "config.toml"
    settings = tomlkit.parse(config_path.read_text())
    settings["model_providers"]["Databricks"]["base_url"] = (
        "https://other.example/ai-gateway/codex/v1"
    )
    config_path.write_text(tomlkit.dumps(settings))
    monkeypatch.setattr(
        cli, "_router_hook_token", lambda *args: pytest.fail("wrong workspace authenticated")
    )
    assert invoke(payload(device), shlex.split(group["hooks"][0]["command"])).stdout == ""
    assert routed == []


def test_user_hook_cannot_claim_managed_source(managed_device):
    device, _ = managed_device
    group = desktop.managed_group(WS)
    desktop.hooks_path().write_text(json.dumps({"hooks": {"PreToolUse": [group]}}))
    assert desktop.managed_binding() is None
    assert desktop.status(device.state) == (False, False)
    assert invoke(payload(device), shlex.split(group["hooks"][0]["command"])).stdout == ""


def command(action, *flags):
    return CliRunner().invoke(cli.app, ["codex-desktop-smart-routing", action, *flags])


def read_hooks():
    return json.loads(desktop.hooks_path().read_text())


def installed_argv():
    return shlex.split(read_hooks()["hooks"]["PreToolUse"][-1]["hooks"][0]["command"])


def test_native_user_hook_ignores_project_import_collision(device):
    assert command("on").exit_code == 0
    package = device.work / "ucode"
    package.mkdir()
    sentinel = device.work / "collision-ran"
    (package / "__init__.py").write_text(f"open({str(sentinel)!r}, 'w').close()\n")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    result = subprocess.run(
        installed_argv(),
        input="{}",
        text=True,
        capture_output=True,
        cwd=device.work,
        env=env,
        timeout=35,
    )
    assert result.returncode == 0, result.stderr
    assert not sentinel.exists()


def invoke(payload, argv=None):
    args = argv or installed_argv()
    return CliRunner().invoke(
        cli.app, args[args.index("codex-router-hook") :], input=json.dumps(payload)
    )


def test_encoded_windows_binding_routes_through_existing_hook(device, routed):
    assert command("on").exit_code == 0
    argv = installed_argv()
    index = argv.index("--desktop-binding") + 1
    argv[index] = "base64:" + base64.b64encode(argv[index].encode()).decode("ascii")
    result = invoke(payload(device), argv)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["model"] == CHILD
    assert len(routed) == 1


def payload(
    device,
    *,
    parent="gpt-6.1-sol",
    version="v2",
    tool="collaborationspawn_agent",
    originator="Codex Desktop",
):
    path = device.home / "sessions" / "rollout.jsonl"
    path.parent.mkdir(exist_ok=True)
    records = [
        {
            "type": "session_meta",
            "payload": {
                "id": "session",
                "timestamp": datetime.now(UTC).isoformat(),
                "originator": originator,
                "model_provider": "Databricks",
            },
        },
        {"type": "turn_context", "payload": {"model": parent, "multi_agent_version": version}},
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": {
            "message": "Read 日本語.txt.\nReturn café.\n",
            "task_name": "read_file",
            **({"fork_turns": "none"} if version == "v2" else {"fork_context": False}),
        },
        "session_id": "session",
        "tool_use_id": "call",
        "model": parent,
        "transcript_path": str(path),
        "cwd": str(device.work),
    }


@pytest.fixture
def routed(device, monkeypatch):
    requests = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return json.dumps(
                {
                    "route_selection": [{"route_option": {"model": CHILD, "harness": "codex"}}],
                    "rationale": "selected",
                }
            ).encode()

    def select(request, timeout):
        requests.append(json.loads(request.data))
        return Response()

    monkeypatch.setattr(routing.urllib.request, "urlopen", select)
    assert command("on").exit_code == 0
    return requests


@pytest.mark.parametrize("static", [False, True])
def test_configure_prepares_catalog_without_enabling_routing(device, static):
    if static:
        device.state["codex_static_models"] = [PARENT, CHILD]
    codex.write_tool_config(copy.deepcopy(device.state))
    settings = tomlkit.parse((device.home / "config.toml").read_text())
    catalog = Path(settings["model_catalog_json"])
    rows = json.loads(catalog.read_bytes())["models"]
    assert all(row["multi_agent_tools_in_code_mode"] for row in rows)
    gpt = next(row for row in rows if row["slug"] == "gpt-6.1-sol")
    assert (gpt["tool_mode"], gpt["multi_agent_version"]) == ("code_mode_only", "v2")
    assert {row["slug"] for row in rows if row["visibility"] == "list"} == {PARENT, CHILD}
    assert settings["model"] == "gpt-6.1-sol" and settings["user_setting"] == "preserved"
    assert not desktop.hooks_path().exists()
    before = catalog.read_bytes()
    assert command("on").exit_code == 0
    assert command("off").exit_code == 0
    assert catalog.read_bytes() == before


def test_revert_and_configure_replaces_workspace_catalog(device, monkeypatch):
    catalog = codex._desktop_catalog_path()
    settings_path = device.home / "config.toml"
    monkeypatch.setattr(codex, "_sync_desktop_relay", lambda *args, **kwargs: False)
    monkeypatch.setattr(codex, "_sync_desktop_tracing", lambda *args: False)
    monkeypatch.setattr(published_agent_config, "revert_codex_windows_user_config", lambda: False)

    def visible():
        return {
            model["slug"]
            for model in json.loads(catalog.read_text())["models"]
            if model["visibility"] == "list"
        }

    assert visible() == {PARENT, CHILD}
    codex.revert_legacy_shared_config()
    assert not catalog.exists()
    assert "model_catalog_json" not in tomlkit.parse(settings_path.read_text())

    new_model = "system.ai.glm-5-3-flash"
    device.state["codex_models"] = [CHILD, new_model]
    codex.write_tool_config(copy.deepcopy(device.state))
    assert visible() == {CHILD, new_model}
    assert tomlkit.parse(settings_path.read_text())["model_catalog_json"] == str(catalog)


def test_failed_workspace_discovery_preserves_desktop_catalog(device):
    catalog = codex._desktop_catalog_path()
    before = catalog.read_bytes()
    device.state.update(codex_models=[], _discovery_reasons={"codex": "network error"})
    with pytest.raises(RuntimeError, match="Could not discover any Codex models"):
        codex.write_tool_config(copy.deepcopy(device.state))
    assert catalog.read_bytes() == before
    assert tomlkit.parse((device.home / "config.toml").read_text())["model_catalog_json"] == str(
        catalog
    )


@pytest.mark.parametrize("static", [False, True])
def test_configure_reports_metadata_only_for_managed_lists_and_one_needed_restart(
    device, capsys, static
):
    names = [PARENT, CHILD, "system.ai.gpt-5-5-pro", "system.ai.gpt-oss-120b"]
    device.state["codex_models"] = names
    if static:
        device.state["codex_static_models"] = names
    capsys.readouterr()
    codex.write_tool_config(copy.deepcopy(device.state))
    captured = capsys.readouterr()
    output = " ".join((captured.out + captured.err).split())
    assert ("missing metadata for managed GPT" in output) is static
    assert "managed GPT model 'system.ai.gpt-oss-120b'" not in output
    assert output.count("Codex catalog updated.") == 1
    codex.write_tool_config(copy.deepcopy(device.state))
    captured = capsys.readouterr()
    assert "Codex catalog updated." not in captured.out + captured.err


def test_on_off_preserve_all_configuration_and_other_hooks(device):
    path = desktop.hooks_path()
    other = {"matcher": "Bash", "hooks": []}
    path.write_text(json.dumps({"hooks": {"PreToolUse": [other], "SessionStart": []}}))
    files = [device.home / "config.toml", codex._desktop_catalog_path()]
    before = [file.read_bytes() for file in files]
    assert command("on").exit_code == 0
    assert (
        tomlkit.parse(files[0].read_text())["features"]["multi_agent_v2"]["non_code_mode_only"]
        is False
    )
    installed = path.read_bytes()
    assert command("on").exit_code == 0 and path.read_bytes() == installed
    assert "preference: on" in command("status").stdout
    assert command("off").exit_code == 0
    assert command("off").exit_code == 0
    assert read_hooks() == {"hooks": {"PreToolUse": [other], "SessionStart": []}}
    assert [file.read_bytes() for file in files] == before
    assert desktop.status() == (False, False)


@pytest.mark.parametrize(
    "features",
    [
        "[features.multi_agent_v2]\nnon_code_mode_only = true",
        "features = {multi_agent_v2 = false}",
        "features.multi_agent_v2.non_code_mode_only = false",
        "features = { hooks = true }",
        "[features.multi_agent_v2]\n# User settings",
    ],
)
def test_routing_preserves_existing_feature_settings(device, features):
    config = device.home / "config.toml"
    before = (
        (features + "\n").encode() + config.read_bytes()
        if features.startswith("features")
        else config.read_bytes() + features.encode() + b"\n"
    )
    config.write_bytes(before)
    assert command("on").exit_code == 0
    value = tomlkit.parse(config.read_text())["features"]["multi_agent_v2"]
    if "non_code_mode_only" in features or "multi_agent_v2 = false" in features:
        assert config.read_bytes() == before
    else:
        assert value["non_code_mode_only"] is False
    assert command("off").exit_code == 0
    assert config.read_bytes() == before


@pytest.mark.parametrize("kind", ["malformed", "symlink"])
def test_off_removes_owned_hook_when_preference_is_unwritable(device, kind):
    config = (device.home / "config.toml").read_bytes()
    assert command("on").exit_code == 0
    hooks = read_hooks()
    other = {"matcher": "Bash", "hooks": []}
    edited = copy.deepcopy(hooks["hooks"]["PreToolUse"][0])
    edited["hooks"][0]["timeout"] = 99
    hooks["hooks"]["PreToolUse"].extend([other, edited])
    desktop.hooks_path().write_text(json.dumps(hooks))
    preference = config_io.APP_DIR / "codex-desktop-routing.json"
    preference.unlink()
    target = device.root / "other-preferences.json"
    target.write_text("{broken")
    if kind == "symlink":
        try:
            preference.symlink_to(target)
        except OSError as exc:
            pytest.skip(f"Cannot create symlink: {exc}")
    else:
        preference.write_text("{broken")
    result = command("off")
    assert result.exit_code == 1
    assert "removed" in result.output and "preference" in result.output
    assert read_hooks()["hooks"]["PreToolUse"] == [other, edited]
    assert preference.read_text() == "{broken" and target.read_text() == "{broken"
    assert preference.is_symlink() is (kind == "symlink")
    assert (device.home / "config.toml").read_bytes() == config


@pytest.mark.parametrize(
    "value,enabled",
    [(None, True), (False, False), (True, True), ("policy", True), ("invalid", False)],
)
def test_managed_preference_values_and_workspace_isolation(managed_device, value, enabled):
    device, install = managed_device
    install()
    binding = desktop.managed_binding()
    path = config_io.APP_DIR / "codex-desktop-routing.json"
    preferences = {"https://other.example": False}
    if value is not None:
        preferences[desktop.workspace.state_workspace_key(device.state)] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(preferences))
    assert desktop._managed_enabled(binding) is enabled


def test_non_object_preferences_fail_closed_and_are_preserved(managed_device):
    device, install = managed_device
    install()
    path = config_io.APP_DIR / "codex-desktop-routing.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[]")
    assert desktop.status(device.state) == (False, True)
    assert command("off").exit_code == 1
    assert path.read_text() == "[]"
    assert desktop.managed_binding() is not None


@pytest.mark.parametrize("catalog", [None, {}, {"models": []}, {"models": [1]}])
def test_on_reports_invalid_catalog_structure(device, catalog):
    codex._desktop_catalog_path().write_text(json.dumps(catalog))
    result = command("on")
    assert result.exit_code == 1
    assert "Invalid native catalog" in result.output


@pytest.mark.parametrize("scope", ["default", "user", "global"])
def test_policy_configure_enables_user_hook_unless_global_only(
    device, monkeypatch, native_approval, scope
):
    monkeypatch.setattr(desktop, "machine_wide_only", lambda: scope == "global")
    monkeypatch.setattr(
        managed_config,
        "load_managed_state",
        lambda key: {"enabled_agents": {"codex": {"smart_routing_enabled": True}}},
    )
    desktop.configure_from_policy(device.state)
    assert desktop.hooks_path().exists() is (scope != "global")
    assert len(native_approval) == (0 if scope == "global" else 1)
    if scope != "global":
        assert command("off").exit_code == 0
        desktop.configure_from_policy(device.state)
        assert not desktop.hooks_path().read_text().count(desktop.HOOK_MARKER)
        assert len(native_approval) == 1


def test_policy_refresh_uses_one_snapshot_for_enablement_and_binding(device, monkeypatch):
    def policy(enabled, model):
        return {
            "enabled_agents": {
                "codex": {"smart_routing_enabled": enabled, "model_config": {"sources": [model]}}
            }
        }

    enabled_policy = policy(True, PARENT)
    disabled_policy = policy(False, CHILD)
    policies = iter((enabled_policy, disabled_policy))
    monkeypatch.setattr(managed_config, "load_managed_state", lambda _: next(policies))
    desktop.configure_from_policy(device.state)

    binding = desktop._installed_binding()
    assert binding is not None
    configured = desktop._configuration(device.state, policy=enabled_policy, policy_loaded=True)
    assert configured["models"] == [PARENT]
    assert binding["digest"] == configured["digest"]
    assert desktop.runtime_configuration(payload(device), device.state, binding) is None
    with pytest.raises(StopIteration):
        next(policies)


def test_reconfigure_refreshes_explicit_opt_in_and_default_stays_off(
    device, monkeypatch, native_approval
):
    monkeypatch.setattr(managed_config, "load_managed_state", lambda key: {})
    desktop.configure_from_policy(device.state)
    assert not desktop.hooks_path().exists()
    assert command("on").exit_code == 0
    previous = desktop.installed_group()
    settings = tomlkit.parse((device.home / "config.toml").read_text())
    settings["features"] = {"multi_agent_v2": {"tool_namespace": "agents_"}}
    (device.home / "config.toml").write_text(tomlkit.dumps(settings))
    desktop.configure_from_policy(device.state)
    assert desktop.installed_group() != previous
    assert len(native_approval) == 2


def test_concurrent_off_wins_over_stale_policy_refresh(device, monkeypatch, native_approval):
    monkeypatch.setattr(
        managed_config,
        "load_managed_state",
        lambda key: {"enabled_agents": {"codex": {"smart_routing_enabled": True}}},
    )
    assert command("on").exit_code == 0
    original_read_preferences = desktop._read_preferences
    off_threads = []
    race_started = False

    def read_preferences_while_off_runs():
        preferences = original_read_preferences()
        nonlocal race_started
        if not race_started:
            race_started = True
            thread = threading.Thread(target=lambda: desktop.remove(device.state))
            off_threads.append(thread)
            thread.start()
            time.sleep(0.05)
        return preferences

    monkeypatch.setattr(desktop, "_read_preferences", read_preferences_while_off_runs)
    desktop.configure_from_policy(device.state)
    for thread in off_threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert desktop.status(device.state) == (False, False)
    assert desktop.installed_group() is None
    preference = json.loads(
        (config_io.APP_DIR / "codex-desktop-routing.json").read_text(encoding="utf-8")
    )
    assert preference[desktop.workspace.state_workspace_key(device.state)] is False


def test_explicit_reconfigure_retries_failed_native_approval(
    device, monkeypatch, native_approval, capsys
):
    from ucode.agents.desktop import codex_hook_approval

    assert command("on").exit_code == 0
    installed = desktop.installed_group()
    attempts = []

    def approve():
        attempts.append(True)
        return len(attempts) == 2

    monkeypatch.setattr(codex_hook_approval, "approve_hook", approve)
    desktop.configure_from_policy(device.state, explicit=True)
    assert attempts == [True]
    assert "needs approval" in capsys.readouterr().out
    desktop.configure_from_policy(device.state)
    assert attempts == [True]
    desktop.configure_from_policy(device.state, explicit=True)
    assert attempts == [True, True]
    assert desktop.installed_group() == installed


def test_codex_configure_applies_policy_then_respects_user_off(
    device, monkeypatch, native_approval
):
    monkeypatch.setattr(
        managed_config,
        "load_managed_state",
        lambda key: {"enabled_agents": {"codex": {"smart_routing_enabled": True}}},
    )
    codex.write_tool_config(copy.deepcopy(device.state))
    assert desktop.status(device.state) == (True, True)
    assert native_approval == [True]
    assert command("off").exit_code == 0
    codex.write_tool_config(copy.deepcopy(device.state))
    assert desktop.status(device.state) == (False, False)
    assert native_approval == [True]


def test_removed_policy_does_not_turn_policy_opt_in_into_user_opt_in(device, monkeypatch):
    policy = {"enabled_agents": {"codex": {"smart_routing_enabled": True}}}
    monkeypatch.setattr(managed_config, "load_managed_state", lambda key: policy)
    desktop.configure_from_policy(device.state)
    assert desktop.status(device.state).enabled
    policy.clear()
    desktop.configure_from_policy(device.state)
    assert not desktop.status(device.state).enabled


@pytest.mark.parametrize(
    ("parent", "version", "tool"),
    [
        ("gpt-6.1-sol", "v2", "collaborationspawn_agent"),
        (CHILD, "v1", "multi_agent_v1.spawn_agent"),
        (CHILD, "v1", "spawn_agent"),
    ],
)
def test_native_route_preserves_task_and_parent(device, routed, parent, version, tool):
    request = payload(device, parent=parent, version=version, tool=tool)
    before = copy.deepcopy(request)
    settings = (device.home / "config.toml").read_bytes()
    group = read_hooks()["hooks"]["PreToolUse"][-1]
    assert re.fullmatch(group["matcher"], tool)
    result = invoke(request)
    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    assert output == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": {**request["tool_input"], "model": CHILD},
        }
    }
    assert request == before and (device.home / "config.toml").read_bytes() == settings
    assert routed[0]["task"] == {"prompt": request["tool_input"]["message"]}
    assert {option["model"] for option in routed[0]["route_options"]} == {PARENT, CHILD}
    decision = json.loads(routing.DECISIONS_PATH.read_text())
    assert decision["requested_model"] == CHILD and decision["rationale"] == "selected"
    catalog = json.loads(codex._desktop_catalog_path().read_bytes())
    child = next(model for model in catalog["models"] if model["slug"] == CHILD)
    assert child["display_name"] == "Kimi K3.1 Pro"


@pytest.mark.parametrize("kind", ["explicit", "encrypted", "malformed", "oversized", "off"])
def test_fallback_never_authenticates(device, routed, monkeypatch, kind):
    request = payload(device)
    argv = installed_argv()
    monkeypatch.setattr(
        cli, "_router_hook_token", lambda *args: pytest.fail("fallback authenticated")
    )
    if kind == "explicit":
        request["tool_input"]["model"] = PARENT
    elif kind == "encrypted":
        request["tool_input"]["message"] = "gAAAAAnative_opaque_ciphertext=="
    elif kind == "malformed":
        request["tool_input"] = []
    elif kind == "oversized":
        request["tool_input"]["message"] = "x" * (desktop.HOOK_INPUT_LIMIT + 1)
    else:
        assert command("off").exit_code == 0
    result = invoke(request, argv)
    assert result.exit_code == 0 and result.stdout == ""
    assert routed == [] and not routing.DECISIONS_PATH.exists()


@pytest.mark.parametrize(
    "change",
    [
        "cli",
        "provider",
        "version",
        "parent",
        "session",
        "old",
        "outside",
        "project",
        "workspace",
        "profile",
        "selector",
        "dynamic",
        "source",
        "source_env",
        "catalog",
        "candidates",
        "namespace",
        "active_provider_source",
        "active_parent_schema",
    ],
)
def test_stale_or_unsupported_context_never_authenticates(device, routed, monkeypatch, change):
    request = payload(device)
    path = Path(request["transcript_path"])
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    if change in {"cli", "provider", "session", "old"}:
        key, value = {
            "cli": ("originator", "Codex CLI"),
            "provider": ("model_provider", "openai"),
            "session": ("id", "other"),
            "old": ("timestamp", (datetime.now(UTC) - timedelta(days=1)).isoformat()),
        }[change]
        rows[0]["payload"][key] = value
    elif change in {"version", "parent"}:
        rows[1]["payload"]["multi_agent_version" if change == "version" else "model"] = (
            "unsupported"
        )
    elif change == "outside":
        request["transcript_path"] = str(device.root / "outside.jsonl")
    elif change == "project":
        (device.work / ".codex").mkdir()
        (device.work / ".codex/config.toml").write_text("model = 'other'")
    elif change in {"workspace", "profile", "candidates"}:
        device.state[
            {"workspace": "workspace", "profile": "profile", "candidates": "codex_models"}[change]
        ] = [CHILD] if change == "candidates" else "other"
    elif change == "catalog":
        codex._desktop_catalog_path().write_text('{"models":[]}')
    else:
        settings_path = device.home / "config.toml"
        settings = tomlkit.parse(settings_path.read_text())
        provider = settings["model_providers"]["Databricks"]
        if change == "selector":
            provider["http_headers"]["X-Databricks-Workspace-Id"] = "different"
        elif change == "dynamic":
            provider["env_http_headers"] = {"X-Databricks-Workspace-Id": "WORKSPACE_ID"}
        elif change == "source":
            provider["http_headers"][codex.MODEL_PROVIDER_SERVICE_HEADER] = "other-source"
        elif change == "source_env":
            provider["env_http_headers"] = {
                codex.MODEL_SERVICE_PARENT_SCHEMA_HEADER: "other-source"
            }
        elif change in {"active_provider_source", "active_parent_schema"}:
            provider["env_http_headers"] = dict(codex._LAUNCH_ROUTING_HEADER_ENV_VARS)
            monkeypatch.setenv(
                (
                    "UG_CODEX_MODEL_PROVIDER_SERVICE"
                    if change == "active_provider_source"
                    else "UG_CODEX_MODEL_SERVICE_PARENT_SCHEMA"
                ),
                "other-source",
            )
        else:
            settings["features"] = {"multi_agent_v2": {"tool_namespace": "other"}}
        settings_path.write_text(tomlkit.dumps(settings))
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    monkeypatch.setattr(cli, "_router_hook_token", lambda *args: pytest.fail("guard authenticated"))
    result = invoke(request)
    assert result.exit_code == 0 and result.stdout == "" and routed == []


@pytest.mark.parametrize("change", ["off", "catalog", "workspace", "edit"])
def test_pending_selection_is_discarded(device, routed, monkeypatch, change):
    request = payload(device)
    original = routing.urllib.request.urlopen

    def select(*args, **kwargs):
        response = original(*args, **kwargs)
        if change == "off":
            desktop.remove()
        elif change == "catalog":
            codex._desktop_catalog_path().write_text('{"models":[]}')
        elif change == "workspace":
            device.state["workspace"] = "https://other.example"
        else:
            document = read_hooks()
            document["hooks"]["PreToolUse"][-1]["hooks"][0]["timeout"] = 99
            desktop.hooks_path().write_text(json.dumps(document))
        return response

    monkeypatch.setattr(routing.urllib.request, "urlopen", select)
    result = invoke(request)
    assert result.exit_code == 0 and result.stdout == ""
    assert not routing.DECISIONS_PATH.exists()


@pytest.mark.parametrize("failure", ["token", "router", "unknown"])
def test_routing_failures_preserve_native_input(device, routed, monkeypatch, failure):
    tokens = []
    monkeypatch.setattr(
        cli,
        "_router_hook_token",
        lambda *args: tokens.append(args) or (None if failure == "token" else "synthetic-token"),
    )
    if failure == "router":
        monkeypatch.setattr(
            routing.urllib.request,
            "urlopen",
            lambda *args, **kwargs: (_ for _ in ()).throw(OSError("unavailable")),
        )
    elif failure == "unknown":
        monkeypatch.setattr(
            routing,
            "request_routing_decision",
            lambda *args, **kwargs: (
                routing.routing.RoutingDecision(model="unknown", rationale="invalid"),
                None,
            ),
        )
    result = invoke(payload(device))
    assert result.exit_code == 0 and result.stdout == ""
    assert tokens == [(WS, "eng", False)]
    assert not routing.DECISIONS_PATH.exists()


@pytest.mark.parametrize("field", ["command", "timeout", "matcher"])
def test_user_edits_are_preserved_and_inactive(device, routed, monkeypatch, field):
    argv = installed_argv()
    document = read_hooks()
    group = document["hooks"]["PreToolUse"][-1]
    if field == "matcher":
        group[field] = ".*"
    else:
        group["hooks"][0][field] = (
            99 if field == "timeout" else group["hooks"][0][field] + " --help"
        )
    desktop.hooks_path().write_text(json.dumps(document))
    before = desktop.hooks_path().read_bytes()
    assert desktop.status() == (False, False)
    assert command("off").exit_code == 0 and command("on").exit_code == 1
    monkeypatch.setattr(
        cli, "_router_hook_token", lambda *args: pytest.fail("edited hook authenticated")
    )
    assert invoke(payload(device), argv).stdout == ""
    assert desktop.hooks_path().read_bytes() == before


@pytest.mark.parametrize("kind", ["missing", "foreign", "profile", "malformed"])
def test_on_never_repairs_or_takes_over_native_configuration(device, kind):
    settings_path = device.home / "config.toml"
    settings = tomlkit.parse(settings_path.read_text())
    if kind == "missing":
        settings.pop("model_catalog_json")
    elif kind == "foreign":
        foreign = device.root / "foreign.json"
        foreign.write_text('{"models":[{"slug":"foreign","visibility":"list"}]}')
        settings["model_catalog_json"] = str(foreign)
    elif kind == "profile":
        settings["profile"] = "custom"
    else:
        codex._desktop_catalog_path().write_text("malformed JSON")
    settings_path.write_text(tomlkit.dumps(settings))
    before = settings_path.read_bytes(), codex._desktop_catalog_path().read_bytes()
    assert command("on").exit_code == 1
    assert (settings_path.read_bytes(), codex._desktop_catalog_path().read_bytes()) == before
    assert not desktop.hooks_path().exists()


@pytest.mark.parametrize("action", ["on", "off", "status"])
def test_global_refused_and_dry_run_is_read_only(device, action):
    assert command(action, "--global").exit_code == 2
    result = CliRunner().invoke(cli.app, ["--dry-run", "codex-desktop-smart-routing", action])
    assert result.exit_code == 0 and not desktop.hooks_path().exists()


def test_hook_write_failure_preserves_original_and_retry_works(device, monkeypatch):
    other = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}]}}
    desktop.hooks_path().write_text(json.dumps(other))
    original = config_io.atomic_write_json
    config = device.home / "config.toml"
    before = config.read_bytes()
    with monkeypatch.context() as failure:
        failure.setattr(
            config_io,
            "atomic_write_json",
            lambda *args: (_ for _ in ()).throw(OSError("disk full")),
        )
        assert command("on").exit_code == 1
    assert read_hooks() == other
    assert command("off").exit_code == 0
    assert config.read_bytes() == before
    assert command("on").exit_code == 0
    assert config_io.atomic_write_json is original


@pytest.mark.parametrize("with_binding", [False, True], ids=["model-flags", "binding"])
def test_revert_removes_legacy_handler_and_allows_fresh_on(device, monkeypatch, with_binding):
    from ucode.agents.desktop import setup

    for name in ("revert_claude_code_plugin", "revert_claude_cowork", "revert_claude_desktop_mdm"):
        monkeypatch.setattr(setup, name, lambda: "unchanged")
    monkeypatch.setattr(setup, "claude_desktop_directory", lambda: None)
    python = str(device.root / "old install" / "python")
    argv = [
        python,
        "-m",
        "ucode.cli",
        "codex-router-hook",
        "route-subagent",
        "--desktop-routing-v1",
    ]
    if with_binding:
        binding = {
            "python": python,
            "workspace": WS,
            "profile": "eng",
            "tools": ["spawn_agent", "multi_agent_v1.spawn_agent"],
        }
        argv.extend(["--desktop-binding", json.dumps(binding, separators=(",", ":"))])
    argv.extend(["--host", WS, "--profile", "eng"])
    if not with_binding:
        argv.extend(["--workspace-id", "123", "--use-pat", "--model", CHILD])
    windows_command = subprocess.list2cmdline(argv)
    if with_binding:
        powershell = (
            desktop.windows_system32_dir() / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        )
        script = (
            "& "
            + " ".join("'" + arg.replace("'", "''") + "'" for arg in argv)
            + "; exit $LASTEXITCODE"
        )
        windows_command = subprocess.list2cmdline(
            [
                str(powershell),
                "-NoProfile",
                "-NonInteractive",
                "-EncodedCommand",
                base64.b64encode(script.encode("utf-16-le")).decode(),
            ]
        )
    handler = {
        "type": "command",
        "command": shlex.join(argv),
        "command_windows": windows_command,
        "timeout": 35,
        "statusMessage": "Routing subagent model",
    }
    foreign = {"type": "command", "command": "echo user"}
    group = {"matcher": r"^spawn_agent$|^multi_agent_v1\.spawn_agent$", "hooks": [handler, foreign]}
    path = desktop.hooks_path()
    path.write_text(json.dumps({"hooks": {"PreToolUse": [group], "SessionStart": [group]}}))
    assert command("on").exit_code == 1
    assert command("off").exit_code == 0 and read_hooks()["hooks"]["PreToolUse"] == [group]

    assert setup.revert_desktop(device.state) == "removed"
    assert read_hooks()["hooks"] == {
        "PreToolUse": [{**group, "hooks": [foreign]}],
        "SessionStart": [group],
    }
    assert setup.revert_desktop(device.state) == "unchanged"
    assert command("on").exit_code == 0
    assert desktop.status(device.state).enabled

    edited = {**handler, "command_windows": "echo user"}
    lookalike = {**handler, "command": "echo --desktop-routing-v1"}
    group["hooks"] = [edited, lookalike]
    path.write_text(json.dumps({"hooks": {"PreToolUse": [group]}}))
    before = path.read_bytes()
    assert setup.revert_desktop(device.state) == "unchanged"
    assert path.read_bytes() == before


def test_revert_removes_owned_hook(device, routed, monkeypatch):
    from ucode.agents.desktop import setup

    unrelated = "https://unrelated.example"
    preference_path = config_io.APP_DIR / "codex-desktop-routing.json"
    preference_path.parent.mkdir(parents=True, exist_ok=True)
    preference_path.write_text(json.dumps({unrelated: False}))
    for name in ("revert_claude_code_plugin", "revert_claude_cowork", "revert_claude_desktop_mdm"):
        monkeypatch.setattr(setup, name, lambda: "unchanged")
    monkeypatch.setattr(setup, "claude_desktop_directory", lambda: None)
    assert setup.revert_desktop(device.state) == "removed"
    assert desktop.status() == (False, False)
    preference = json.loads(preference_path.read_text(encoding="utf-8"))
    assert preference[desktop.workspace.state_workspace_key(device.state)] is False
    assert preference[unrelated] is False
    desktop.configure_from_policy(device.state)
    assert not desktop.hooks_path().read_text().count(desktop.HOOK_MARKER)


@pytest.mark.parametrize("managed", [True, False])
def test_revert_finishes_cleanup_when_preference_is_malformed(
    managed_device, managed, monkeypatch, capsys
):
    from ucode.agents.desktop import setup

    device, install = managed_device
    group = install() if managed else None
    if not managed:
        assert command("on").exit_code == 0
    for name in ("revert_claude_code_plugin", "revert_claude_cowork", "revert_claude_desktop_mdm"):
        monkeypatch.setattr(setup, name, lambda: "unchanged")
    monkeypatch.setattr(setup, "claude_desktop_directory", lambda: None)
    preference = config_io.APP_DIR / "codex-desktop-routing.json"
    preference.parent.mkdir(parents=True, exist_ok=True)
    preference.write_text("{broken")

    assert setup.revert_desktop(device.state) == "failed"
    output = capsys.readouterr()
    assert "preference" in output.out + output.err
    assert desktop.status(device.state) == (False, False)
    assert desktop.installed_group() == (group if managed else None)
    assert preference.read_text(encoding="utf-8") == "{broken"


@pytest.mark.parametrize("models", [[CHILD], ["system.ai.*"]])
def test_managed_candidates_are_authoritative(device, monkeypatch, models):
    policy = {
        "spec_version": 1,
        "enabled_agents": [
            {
                "agent": "CODING_AGENT_CODEX",
                "config": {"models": {"sources": models}},
            }
        ],
    }
    path = managed_config.MANAGED_CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"workspace": desktop.workspace.state_workspace_key(device.state), "config": policy}
        )
    )
    result = command("on")
    if models == [CHILD]:
        assert result.exit_code == 0, result.output
        assert desktop._catalog_candidates(
            device.state,
            managed_config.load_managed_state(desktop.workspace.state_workspace_key(device.state)),
        ) == [CHILD]
    else:
        assert result.exit_code == 1 and not desktop.hooks_path().exists()


@pytest.mark.parametrize("flags", [[], ["--user"], ["--global"]])
@pytest.mark.parametrize("static", [False, True])
def test_real_configure_scopes_prepare_catalog_without_installing_hook(
    device, monkeypatch, flags, static
):
    from ucode import published_agent_config

    managed_path = device.root / "managed.toml"
    system_path = device.root / "system.toml"
    if static:
        device.state["codex_static_models"] = [PARENT, CHILD]
    monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)
    monkeypatch.setattr(desktop, "codex_managed_config_path", lambda: managed_path)
    monkeypatch.setattr(codex, "codex_system_config_path", lambda: system_path, raising=False)
    monkeypatch.setattr(desktop, "codex_system_config_path", lambda: system_path)
    monkeypatch.setattr(codex, "managed_writes_allowed", lambda: True)
    monkeypatch.setattr(managed_files, "managed_files_supported", lambda: True)
    monkeypatch.setattr(managed_files, "managed_writes_allowed", lambda **kwargs: True)

    def install(path, text):
        assert path.is_relative_to(device.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    monkeypatch.setattr(managed_files, "_privileged_replace", install)
    monkeypatch.setattr(managed_files, "_sudo_replace", install)
    monkeypatch.setattr(managed_files, "_windows_replace", install)
    monkeypatch.setattr(managed_config, "get_databricks_token", lambda *args: "synthetic-token")
    monkeypatch.setattr(managed_config, "get_managed_config", lambda *args: (None, None))
    monkeypatch.setattr(cli, "install_databricks_cli", lambda: None)
    monkeypatch.setattr(cli, "ensure_bootstrap_dependencies", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        cli, "configure_shared_state", lambda *args, **kwargs: copy.deepcopy(device.state)
    )
    monkeypatch.setattr(cli, "check_gateway_endpoint", lambda *args, **kwargs: True)
    monkeypatch.setattr(cli, "install_tool_binary", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        published_agent_config, "sign_in", lambda *args, **kwargs: "synthetic-token"
    )
    monkeypatch.setattr(published_agent_config, "fetch_published", lambda *args, **kwargs: None)
    catalog = codex._desktop_catalog_path()
    before = catalog.read_bytes(), catalog.stat().st_mtime_ns
    result = CliRunner().invoke(
        cli.app, ["configure", "--agents", "codex", "--workspace", WS, *flags]
    )
    assert result.exit_code == 0, result.output
    assert not desktop.hooks_path().exists()
    if (static and flags != ["--user"]) or flags == ["--global"]:
        managed_settings = tomlkit.parse(managed_path.read_text())
        managed_reference = (
            managed_settings.get("model_catalog_json")
            or tomlkit.parse(system_path.read_text())["model_catalog_json"]
        )
        rows = json.loads(Path(managed_reference).read_bytes())["models"]
        assert {row["slug"] for row in rows if row.get("visibility") == "list"} == {PARENT, CHILD}
        assert all(
            row["multi_agent_tools_in_code_mode"]
            for row in rows
            if row.get("multi_agent_version") == "v2" and row.get("tool_mode") == "code_mode_only"
        )
        assert all(
            "multi_agent_tools_in_code_mode" not in row
            for row in rows
            if row.get("multi_agent_version") != "v2"
        )
    if flags == ["--global"]:
        assert (catalog.read_bytes(), catalog.stat().st_mtime_ns) == before
    else:
        rows = json.loads(catalog.read_bytes())["models"]
        assert all(row["multi_agent_tools_in_code_mode"] for row in rows)
        assert command("on").exit_code == 0


@pytest.mark.parametrize("static", [False, True])
def test_cli_refresh_preserves_desktop_scope_and_foreign_references(
    device, static, capsys, native_approval
):
    if static:
        device.state["codex_static_models"] = [PARENT, CHILD]
        codex.write_tool_config(copy.deepcopy(device.state))
    path = device.home / "config.toml"
    catalog = codex._desktop_catalog_path()
    before = catalog.read_bytes()
    assert command("on").exit_code == 0
    device.state["codex_models"].append("system.ai.new-model")
    capsys.readouterr()
    codex._explicit_configure = False
    codex.write_tool_config(copy.deepcopy(device.state))
    assert "custom model catalog" not in capsys.readouterr().err
    assert tomlkit.parse(path.read_text())["model_catalog_json"] == str(catalog)
    rows = json.loads(catalog.read_bytes())["models"]
    slugs = {row["slug"] for row in rows}
    if static:
        assert catalog.read_bytes() == before
        assert "system.ai.new-model" not in slugs
    else:
        assert "system.ai.new-model" in slugs
        assert "gpt-6.3-astra" not in slugs
    assert desktop.status(device.state) == (True, True)
    assert len(native_approval) == (1 if static else 2)
    if static:
        rows = json.loads(codex.CODEX_MODEL_CATALOG_PATH.read_bytes())["models"]
        assert all(row.get("multi_agent_tools_in_code_mode") is not True for row in rows)
    codex._explicit_configure = True
    foreign = device.root / "foreign.json"
    foreign.write_text('{"models":[]}')
    settings = tomlkit.parse(path.read_text())
    settings["model_catalog_json"] = str(foreign)
    path.write_text(tomlkit.dumps(settings))
    codex.write_tool_config(copy.deepcopy(device.state))
    assert tomlkit.parse(path.read_text())["model_catalog_json"] == str(foreign)
    assert foreign.read_text() == '{"models":[]}'


def test_cli_refresh_keeps_explicit_desktop_off(device, native_approval):
    assert command("on").exit_code == 0
    assert command("off").exit_code == 0
    device.state["codex_models"].append("system.ai.new-model")
    codex._explicit_configure = False
    codex.write_tool_config(copy.deepcopy(device.state))
    rows = json.loads(codex._desktop_catalog_path().read_bytes())["models"]
    assert "system.ai.new-model" in {row["slug"] for row in rows}
    assert not desktop.status(device.state).enabled
    assert len(native_approval) == 1


def test_cli_refresh_rebinds_when_only_candidates_change(device, native_approval):
    assert command("on").exit_code == 0
    assert desktop.status(device.state) == (True, True)
    device.state["codex_models"] = [CHILD]
    codex._explicit_configure = False
    codex.write_tool_config(copy.deepcopy(device.state))
    rows = json.loads(codex._desktop_catalog_path().read_bytes())["models"]
    assert {row["slug"] for row in rows if row["visibility"] == "list"} == {CHILD}
    assert desktop.status(device.state) == (True, True)
    assert len(native_approval) == 2


def test_cli_refresh_preserves_catalog_when_workspace_discovery_is_empty(device):
    before = codex._desktop_catalog_path().read_bytes()
    device.state["codex_models"] = []
    codex._explicit_configure = False
    codex.write_tool_config(copy.deepcopy(device.state))
    assert codex._desktop_catalog_path().read_bytes() == before


@pytest.mark.parametrize("static", [False, True])
def test_cli_router_uses_workspace_services_with_desktop_catalog(device, monkeypatch, static):
    launches = []
    monkeypatch.setattr(codex, "custom_catalog_path", lambda: codex._desktop_catalog_path())
    monkeypatch.setattr(
        codex,
        "custom_catalog_models",
        lambda: [
            row["slug"] for row in json.loads(codex._desktop_catalog_path().read_bytes())["models"]
        ],
    )
    monkeypatch.setattr(
        codex.smart_routing_v2, "launch_codex", lambda *args, **kw: launches.append(kw)
    )
    if static:
        device.state["codex_static_models"] = [CHILD]
    codex._launch_smart_routing(device.state, [])
    assert launches[0]["available_models"] == ([CHILD] if static else [PARENT, CHILD])
    assert "gpt-6.3-astra" not in launches[0]["available_models"]


def test_cli_refresh_does_not_change_another_workspace_desktop_catalog(device):
    path = codex._desktop_catalog_path()
    before = path.read_bytes()
    other = {**device.state, "workspace": "https://other.example", "codex_models": ["other"]}
    codex._explicit_configure = False
    codex.write_tool_config(other)
    assert path.read_bytes() == before


@pytest.mark.parametrize("header_kind", ["http_headers", "env_http_headers"])
def test_cli_refresh_preserves_desktop_source_header(device, header_kind):
    path = codex._desktop_catalog_path()
    before = path.read_bytes()
    config = device.home / "config.toml"
    settings = tomlkit.parse(config.read_text())
    headers = settings["model_providers"]["Databricks"].setdefault(header_kind, {})
    headers[codex.MODEL_PROVIDER_SERVICE_HEADER] = "other-source"
    config.write_text(tomlkit.dumps(settings))
    device.state["codex_models"].append("system.ai.new-model")
    codex._explicit_configure = False
    codex.write_tool_config(copy.deepcopy(device.state))
    assert path.read_bytes() == before


def test_hook_binding_size_does_not_grow_with_native_catalog(device):
    path = codex._desktop_catalog_path()
    catalog = json.loads(path.read_bytes())
    catalog["models"] += [{"slug": f"other-{index}", "visibility": "list"} for index in range(2000)]
    path.write_text(json.dumps(catalog))
    assert command("on").exit_code == 0
    handler = read_hooks()["hooks"]["PreToolUse"][-1]["hooks"][0]
    assert len(handler["command_windows"]) < 8191
    assert "other-1999" not in handler["command"]


def test_status_reports_stale_binding_after_configure(device):
    assert command("on").exit_code == 0
    device.state["codex_models"] = [CHILD]
    assert desktop.status(device.state) == (True, False)
    assert "stale" in command("status").stdout


@pytest.mark.parametrize("kind", ["malformed", "symlink"])
def test_off_preserves_unreadable_hooks_and_does_not_block_revert(device, kind):
    path = desktop.hooks_path()
    if kind == "symlink":
        target = device.root / "dotfile.json"
        target.write_text('{"hooks":{}}')
        path.symlink_to(target)
    else:
        path.write_text("{malformed")
    original = path.read_bytes()
    assert command("off").exit_code == 0
    assert path.read_bytes() == original


@pytest.mark.parametrize("desktop_reference", [False, True])
def test_catalog_invalidation_detaches_only_owned_references(device, desktop_reference):
    path = device.home / "config.toml"
    settings = tomlkit.parse(path.read_text())
    if not desktop_reference:
        settings["model_catalog_json"] = str(codex.CODEX_MODEL_CATALOG_PATH)
        path.write_text(tomlkit.dumps(settings))
    assert codex.detach_app_model_catalog()
    settings = tomlkit.parse(path.read_text())
    assert "model_catalog_json" not in settings
    assert settings["user_setting"] == "preserved"


def test_failed_reconfigure_preserves_desktop_catalog(device, monkeypatch):
    catalog = codex._desktop_catalog_path()
    before = catalog.read_bytes()
    monkeypatch.setattr(
        codex,
        "prepare_codex_catalog",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("unavailable")),
    )
    with pytest.raises(RuntimeError, match="unavailable"):
        codex.write_tool_config(copy.deepcopy(device.state))
    settings = tomlkit.parse((device.home / "config.toml").read_text())
    assert settings["model_catalog_json"] == str(catalog)
    assert catalog.read_bytes() == before
    assert settings["user_setting"] == "preserved"


@pytest.mark.parametrize("source", ["provider", "parent_schema"])
def test_reconfigure_to_dynamic_source_detaches_desktop_catalog(device, source):
    codex.write_tool_config(copy.deepcopy(device.state), **{source: "main.team.source"})
    settings = tomlkit.parse((device.home / "config.toml").read_text())
    assert "model_catalog_json" not in settings
    assert settings["user_setting"] == "preserved"


def test_configure_on_http_selection_off_journey(device, monkeypatch):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.headers["Authorization"] == "Bearer synthetic-token"
            assert self.headers["X-Databricks-Workspace-Id"] == "123"
            body = json.dumps(
                {
                    "route_selection": [{"route_option": {"model": CHILD, "harness": "codex"}}],
                    "rationale": "selected",
                }
            ).encode()
            requests.append(
                {"path": self.path, "request": request, "status": 200, "response": json.loads(body)}
            )
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        device.state["workspace"] = f"http://127.0.0.1:{server.server_port}"
        settings_path = device.home / "config.toml"
        settings = tomlkit.parse(settings_path.read_text())
        settings["model_providers"]["Databricks"]["base_url"] = (
            device.state["workspace"] + "/ai-gateway/codex/v1"
        )
        settings_path.write_text(tomlkit.dumps(settings))
        codex.write_tool_config(copy.deepcopy(device.state))
        assert command("on").exit_code == 0
        argv = installed_argv()
        hook_payload = payload(device)
        result = invoke(hook_payload)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["model"] == CHILD
        assert len(requests) == 1
        exchange = requests[0]
        assert exchange["path"] == "/ai-gateway/routing/v1/routes:select"
        assert exchange["status"] == 200
        assert exchange["request"]["task"]["prompt"] == hook_payload["tool_input"]["message"]
        assert {row["model"] for row in exchange["request"]["route_options"]} == {PARENT, CHILD}
        assert exchange["response"]["route_selection"][0]["route_option"]["model"] == CHILD
        decision = json.loads(routing.DECISIONS_PATH.read_text().splitlines()[-1])
        assert (decision["session_id"], decision["tool_use_id"], decision["requested_model"]) == (
            hook_payload["session_id"],
            hook_payload["tool_use_id"],
            CHILD,
        )
        assert command("off").exit_code == 0
        assert invoke(payload(device), argv).stdout == ""
        assert len(requests) == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def test_fresh_configure_supplies_native_provider_and_catalog(device, monkeypatch):
    (device.home / "config.toml").unlink()
    native_path = device.root / "native-managed.toml"
    monkeypatch.setattr(codex, "codex_managed_config_path", lambda: native_path)
    monkeypatch.setattr(desktop, "codex_managed_config_path", lambda: native_path)
    monkeypatch.setattr(codex, "managed_writes_allowed", lambda: True)
    monkeypatch.setattr(managed_files, "managed_files_supported", lambda: True)
    monkeypatch.setattr(managed_files, "managed_writes_allowed", lambda **kwargs: True)

    def install(path, text):
        assert path.is_relative_to(device.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    monkeypatch.setattr(managed_files, "_privileged_replace", install)
    codex.write_tool_config(copy.deepcopy(device.state))
    assert tomlkit.parse(native_path.read_text())["model_provider"] == "Databricks"
    assert command("on").exit_code == 0


def test_unavailable_desktop_metadata_blocks_configure(device, monkeypatch):
    path = device.home / "config.toml"
    settings = tomlkit.parse(path.read_text())
    settings.pop("model_catalog_json")
    path.write_text(tomlkit.dumps(settings))

    def unavailable(*args, **kwargs):
        raise RuntimeError("upgrade Codex")

    monkeypatch.setattr(codex, "prepare_codex_catalog", unavailable)
    with pytest.raises(RuntimeError, match="upgrade Codex"):
        codex.write_tool_config(copy.deepcopy(device.state))
    assert codex.CODEX_CONFIG_PATH.exists()
    assert not desktop.hooks_path().exists()
    assert command("on").exit_code == 1


def test_configure_preserves_foreign_native_provider_without_a_catalog(device):
    path = device.home / "config.toml"
    path.write_text("model_provider = 'openai'\nuser_setting = 'preserved'\n")
    codex.write_tool_config(copy.deepcopy(device.state))
    assert tomlkit.parse(path.read_text()).unwrap() == {
        "model_provider": "openai",
        "user_setting": "preserved",
    }
    assert command("on").exit_code == 1


def test_codex_configure_retries_approval_but_launch_refresh_does_not(
    device, monkeypatch, native_approval
):
    from ucode.agents.desktop import codex_hook_approval

    assert command("on").exit_code == 0
    attempts = []
    monkeypatch.setattr(codex_hook_approval, "approve_hook", lambda: attempts.append(True) or False)
    codex.write_tool_config(copy.deepcopy(device.state))
    assert attempts == [True]
    monkeypatch.setattr(codex, "_explicit_configure", False)
    codex.write_tool_config(copy.deepcopy(device.state))
    assert attempts == [True]
    monkeypatch.setattr(codex, "_explicit_configure", True)
    monkeypatch.setattr(codex_hook_approval, "approve_hook", lambda: attempts.append(True) or True)
    codex.write_tool_config(copy.deepcopy(device.state))
    assert attempts == [True, True]


def test_revert_continues_other_cleanup_if_hook_is_unreadable(device, monkeypatch, capsys):
    from ucode.agents.desktop import setup

    for name in ("revert_claude_code_plugin", "revert_claude_cowork", "revert_claude_desktop_mdm"):
        monkeypatch.setattr(setup, name, lambda: "unchanged")
    monkeypatch.setattr(setup, "claude_desktop_directory", lambda: device.root)
    cleaned = []
    monkeypatch.setattr(
        setup,
        "revert_claude_desktop",
        lambda: cleaned.append(True) or type("Result", (), {"changed": True})(),
    )
    original = desktop._read_bytes

    def unreadable(path):
        if path == desktop.hooks_path():
            raise PermissionError("unreadable hooks")
        return original(path)

    monkeypatch.setattr(desktop, "_read_bytes", unreadable)
    assert setup.revert_desktop(device.state) == "failed"
    assert cleaned == [True]
    assert "Could not revert Codex Desktop routing" in capsys.readouterr().out


def test_revert_reports_managed_hook_may_remain_on_after_write_failure(
    managed_device, monkeypatch, capsys
):
    from ucode.agents.desktop import setup

    device, install = managed_device
    install()
    for name in ("revert_claude_code_plugin", "revert_claude_cowork", "revert_claude_desktop_mdm"):
        monkeypatch.setattr(setup, name, lambda: "unchanged")
    monkeypatch.setattr(setup, "claude_desktop_directory", lambda: None)
    monkeypatch.setattr(
        config_io, "atomic_write_json", lambda *args: (_ for _ in ()).throw(OSError("disk full"))
    )
    assert setup.revert_desktop(device.state) == "failed"
    assert desktop.status(device.state).enabled
    assert "Routing may still be enabled" in capsys.readouterr().out


@pytest.mark.parametrize("source", ["desktop", "machine"])
def test_generated_catalog_cli_routes_only_workspace_models(device, monkeypatch, source):
    from ucode import codex_config
    from ucode.agents import LaunchOptions
    from ucode.smart_routing import v2

    catalog = codex._desktop_catalog_path()
    if source == "machine":
        catalog = device.root / "machine-catalog.json"
        monkeypatch.setattr(published_agent_config, "codex_machine_catalog_path", lambda: catalog)
        monkeypatch.setattr(published_agent_config, "agent_version", lambda *args: "0.177.4")
        monkeypatch.setattr(managed_files, "per_user_paths", lambda paths: [])
        monkeypatch.setenv("ProgramData", str(device.root))
        monkeypatch.setattr(managed_files, "CODEX_SYSTEM_CONFIG_PATH", device.root / "system.toml")
        monkeypatch.setattr(
            managed_files, "CODEX_SYSTEM_REQUIREMENTS_PATH", device.root / "requirements.toml"
        )
        monkeypatch.setattr(
            published_agent_config, "CODEX_MANAGED_CONFIG_PATH", device.root / "managed.toml"
        )
        raw = {
            "enabled_agents": [
                {"agent": "CODING_AGENT_CODEX", "config": {"smart_routing": {"enabled": True}}}
            ]
        }
        manifest = managed_config.normalize_managed_config(raw)
        [plan] = published_agent_config.plan_agents(
            manifest, WS, ["codex"], {}, None, codex_workspace_models=[PARENT, CHILD]
        )
        catalog.write_text(plan.files[catalog])
        assert CHILD in catalog.read_text()
        monkeypatch.setattr(codex, "_managed_catalog_path", lambda: catalog)
        monkeypatch.setattr(codex, "_desktop_catalog_path", lambda: device.root / "other.json")
        monkeypatch.setattr(codex, "published_agent_config_used", lambda: True)
        system = managed_files.codex_system_config_path()
        assert system is not None and system.is_relative_to(device.root)
        system.parent.mkdir(parents=True, exist_ok=True)
        system.write_text(plan.files[system])
        monkeypatch.setattr(codex, "codex_system_config_path", lambda: system)
        monkeypatch.setattr(codex, "user_mcp_config_path", lambda: device.root / "no-user.toml")
        monkeypatch.setattr(codex, "CODEX_MODEL_CATALOG_PATH", device.root / "no-static.json")
    monkeypatch.setattr(codex, "custom_catalog_path", lambda: catalog)
    monkeypatch.setattr(
        codex,
        "custom_catalog_models",
        lambda: codex_config.catalog_slugs(json.loads(catalog.read_text())),
    )
    monkeypatch.setattr(codex, "clear_model_preferences", lambda state: False)
    launches = []
    monkeypatch.setattr(v2, "launch_codex", lambda state, args, **kwargs: launches.append(kwargs))
    codex.launch(copy.deepcopy(device.state), [], options=LaunchOptions(launch_smart_routing=True))
    assert launches[0]["available_models"] == [PARENT, CHILD]
    assert "gpt-6.3-astra" not in launches[0]["available_models"]
    if source == "machine":
        assert launches[0]["workspace_catalog"] is True
        output = device.root / "session-catalog.json"
        v2._codex_routing_catalog(
            codex.SPEC["binary"],
            catalog,
            launches[0]["available_models"],
            output,
            workspace=WS,
            get_token=lambda: "unused",
            workspace_catalog=True,
        )
        assert CHILD in output.read_text()


def test_machine_workspace_catalog_never_overrides_locked_catalog(device, monkeypatch):
    from ucode.smart_routing import v2

    locked_catalog = device.root / "admin.json"
    locked_catalog.write_text(json.dumps({"models": [{"slug": "admin-model"}]}))
    managed = device.root / "managed.toml"
    managed.write_text(tomlkit.dumps({"model_catalog_json": str(locked_catalog)}))
    monkeypatch.setattr(v2, "codex_managed_config_path", lambda: managed)
    with pytest.raises(RuntimeError, match="managed Codex catalog"):
        v2._codex_routing_catalog(
            codex.SPEC["binary"],
            None,
            [CHILD],
            device.root / "session.json",
            workspace=WS,
            get_token=lambda: "unused",
            workspace_catalog=True,
        )
    assert json.loads(locked_catalog.read_text())["models"][0]["slug"] == "admin-model"
