"""Machine-only direct Claude setup with temporary native files and synthetic auth."""

import json
import shlex
import sys

import pytest
from typer.testing import CliRunner

from ucode import cli, workspace
from ucode.agents import claude
from ucode.smart_routing import managed_native_claude as managed
from ucode.smart_routing import native_claude as native
from ucode.smart_routing import route_validation, v2

HOST = "https://example.cloud.databricks.com"
MODEL = "catalog.schema.worker"
CLI = ["smart-router", "enable", "--global", "--agents", "claude"]


@pytest.fixture
def machine(tmp_path, monkeypatch):
    path = tmp_path / "managed-settings.json"
    doc = {
        "apiKeyHelper": f"'/opt/Unity Gateway/ug' auth-token --host {HOST}",
        "env": {
            "ANTHROPIC_BASE_URL": f"{HOST}/ai-gateway/anthropic",
            "ANTHROPIC_CUSTOM_HEADERS": "X-Databricks-Org-Id: 123\nX-Databricks-Workspace-Id: 123",
        },
        "modelPicker": {"options": [{"model": MODEL}, {"model": "system.ai.gpt-5-6"}]},
    }
    path.write_text(json.dumps(doc))
    monkeypatch.setattr(claude, "managed_settings_path", lambda: path)
    monkeypatch.setattr(claude, "native_settings_paths", lambda: (path,))
    monkeypatch.setattr(managed.mdm, "_check_machine_path", lambda *a, **kw: None)
    monkeypatch.setattr(managed.mdm, "_shared_path", lambda *a, **kw: None)
    monkeypatch.setattr(managed.system_cross_os, "is_admin", lambda: True)
    monkeypatch.delenv("UG_SKIP_OS_SETTINGS", raising=False)
    monkeypatch.setattr(native.config_io, "APP_DIR", tmp_path / "user-state")
    monkeypatch.setattr(workspace, "_pinned", False)
    monkeypatch.setattr(workspace, "_active_host", None)
    monkeypatch.setattr(workspace, "_active_workspace_id", None)
    return path, doc


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="POSIX managed Claude")
def test_machine_provision_and_disable_leave_user_and_base_policy_alone(machine, monkeypatch):
    path, doc = machine
    root = path.parent
    monkeypatch.setattr(native, "load_state", lambda: pytest.fail("must not load admin state"))
    monkeypatch.setattr(native, "save_state", lambda _: pytest.fail("must not save admin state"))
    runner = CliRunner()
    for _ in range(2):
        result = runner.invoke(cli.app, CLI)
        assert result.exit_code == 0, result.output
    assert (root / managed.SKILL).is_file()
    assert 'model: "catalog.schema.worker"' in native._agent_path(MODEL, root).read_text()
    groups = json.loads((root / managed.DROP_IN).read_text())["hooks"]["PreToolUse"]
    argv = shlex.split(groups[0]["hooks"][0]["command"])
    assert argv[0] == "/opt/Unity Gateway/ug"
    assert "--managed" in argv
    assert argv[argv.index("--workspace-id") + 1] == "123"
    assert "--profile" not in argv
    status = runner.invoke(cli.app, ["smart-router", "status", "--global"])
    assert status.exit_code == 0 and "installed" in status.output
    result = runner.invoke(cli.app, ["smart-router", "disable", "--global", "--all"])
    assert result.exit_code == 0, result.output
    assert json.loads(path.read_text()) == doc
    assert not (root / managed.DROP_IN).exists()
    assert not (root / managed.SKILL).exists()
    assert not native._agent_path(MODEL, root).exists()


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="POSIX managed Claude")
def test_user_identity_and_duplicate_hook_suppression(machine, monkeypatch):
    path, doc = machine
    managed.set_enabled(True)
    saved = {"workspace": HOST, "workspace_id": "123", "profile": "developer"}
    monkeypatch.setattr(native, "load_state", lambda: dict(saved))
    monkeypatch.setattr(native, "save_state", saved.update)
    profiles = []

    def auth(host, profile, *_, **kwargs):
        assert workspace.workspace_headers(host) == workspace.selector_headers("123")
        profiles.append(profile)
        return "synthetic"

    monkeypatch.setattr("ucode.smart_routing.prompt_route.router_hook_token", auth)
    monkeypatch.setattr(route_validation, "validate", lambda *a, **kw: {"routing_disabled": False})
    monkeypatch.setattr(
        v2.routing, "select_route", lambda *a, **kw: (v2.routing.RoutingDecision(MODEL), None)
    )
    transcript = path.parent / "test-session.jsonl"
    transcript.write_text(json.dumps({"sessionId": "new", "version": "2.1.325"}))
    payload = {
        "session_id": "new",
        "transcript_path": str(transcript),
        "tool_name": "Agent",
        "tool_input": {"prompt": "Help"},
    }
    assert native.route(payload, doc["env"]) is None
    assert native.route(payload, doc["env"], managed=True, host=HOST, workspace_id="999") is None
    assert not profiles
    response = native.route(payload, doc["env"], managed=True, host=HOST, workspace_id="123")
    assert (
        response["hookSpecificOutput"]["updatedInput"]["subagent_type"]
        == native._agent_path(MODEL, path.parent).stem
    )
    assert profiles == ["developer"]
    native.set_enabled(False)
    assert native.route(payload, doc["env"], managed=True, host=HOST, workspace_id="123") is None
    assert (path.parent / managed.DROP_IN).exists()
    key = workspace.state_workspace_key(saved)
    monkeypatch.setattr("ucode.state.load_full_state", lambda: {"workspaces": {key: saved}})
    monkeypatch.setattr(native, "load_state", lambda: {"workspace": HOST, "workspace_id": "456"})
    assert native.route(payload, doc["env"], managed=True, host=HOST, workspace_id="123") is None
    assert profiles == ["developer"]


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="POSIX managed Claude")
def test_foreign_settings_and_local_edits_block_machine_updates(machine):
    path, doc = machine
    doc["apiKeyHelper"] += " --profile provisioning-admin"
    path.write_text(json.dumps(doc))
    with pytest.raises(RuntimeError, match="profile"):
        managed.set_enabled(True)
    assert not (path.parent / managed.DROP_IN).exists()
    doc["apiKeyHelper"] = f"/opt/ug auth-token --host {HOST}"
    path.write_text(json.dumps(doc))
    managed.set_enabled(True)
    skill = path.parent / managed.SKILL
    skill.write_text("admin changes")
    with pytest.raises(RuntimeError, match="edited"):
        managed.set_enabled(True)
    managed.set_enabled(False)
    assert skill.read_text() == "admin changes"
    assert not (path.parent / managed.DROP_IN).exists()


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="POSIX managed Claude")
def test_global_scope_never_falls_through_to_per_user_setup(machine, monkeypatch):
    path, _ = machine
    monkeypatch.setattr(managed.system_cross_os, "is_admin", lambda: False)
    monkeypatch.setattr(native, "set_enabled", lambda _: pytest.fail("no user writes"))
    assert CliRunner().invoke(cli.app, CLI).exit_code != 0
    assert CliRunner().invoke(cli.app, [*CLI[:-1], "cowork"]).exit_code != 0
    assert not (path.parent / managed.DROP_IN).exists()


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="POSIX managed Claude")
def test_machine_failed_publish_restores_previous_install(machine, monkeypatch):
    path, doc = machine
    root = path.parent
    managed.set_enabled(True)
    old = (root / managed.RECORD).read_bytes()
    doc["modelPicker"]["options"] = [{"model": "catalog.schema.new"}]
    path.write_text(json.dumps(doc))
    write = managed._write

    def fail_record_once(target, text):
        if target == root / managed.RECORD and text != old.decode():
            raise OSError("disk full")
        write(target, text)

    monkeypatch.setattr(managed, "_write", fail_record_once)
    with pytest.raises(OSError, match="disk full"):
        managed.set_enabled(True)
    assert (root / managed.RECORD).read_bytes() == old
    assert native._agent_path(MODEL, root).exists()
    assert not native._agent_path("catalog.schema.new", root).exists()
    monkeypatch.setattr(managed, "_write", write)
    managed.revert()
    assert not (root / managed.DROP_IN).exists()
    assert not (root / managed.RECORD).exists()


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="POSIX managed Claude")
def test_desktop_target_uses_shared_machine_hook(machine, monkeypatch):
    path, _ = machine
    monkeypatch.setattr(native, "load_state", lambda: pytest.fail("must not load admin state"))
    runner = CliRunner()
    result = runner.invoke(cli.app, ["smart-router", "enable", "claude-desktop", "--global"])
    assert result.exit_code == 0, result.output
    assert (path.parent / managed.DROP_IN).is_file()
    result = runner.invoke(cli.app, ["smart-router", "disable", "claude", "--global"])
    assert result.exit_code == 0, result.output
    assert not (path.parent / managed.DROP_IN).exists()


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="POSIX managed Claude")
@pytest.mark.parametrize("action", ["disable", "uninstall"])
def test_configure_smart_router_global_controls_machine_policy(machine, monkeypatch, action):
    path, _ = machine
    monkeypatch.setattr(native, "load_state", lambda: pytest.fail("must not load admin state"))
    runner = CliRunner()
    result = runner.invoke(cli.app, ["configure", "smart-router", "enable", "--global", "claude"])
    assert result.exit_code == 0, result.output
    assert (path.parent / managed.DROP_IN).is_file()
    result = runner.invoke(cli.app, ["configure", "smart-router", action, "--global", "claude"])
    assert result.exit_code == 0, result.output
    assert not (path.parent / managed.DROP_IN).exists()


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="POSIX managed Claude")
@pytest.mark.parametrize("enabled", [False, True])
def test_machine_install_encodes_workspace_default_without_user_state(
    machine, monkeypatch, enabled
):
    from ucode import managed_config

    path, doc = machine
    monkeypatch.setattr(native, "load_state", lambda: pytest.fail("no user state"))

    def policy(key):
        assert key == workspace.workspace_key(HOST, "123")
        return {"enabled_agents": {"claude": {"smart_routing_enabled": enabled}}}

    monkeypatch.setattr(managed_config, "load_managed_state", policy)
    runner = CliRunner()
    result = runner.invoke(cli.app, ["configure", "smart-router", "install", "--global", "--all"])
    assert result.exit_code == 0, result.output
    assert managed.active_policy()[native.DEFAULT_KEY] is enabled
    assert json.loads(path.read_text()) == doc
    result = runner.invoke(cli.app, ["configure", "smart-router", "uninstall", "--global", "--all"])
    assert result.exit_code == 0, result.output
    assert not (path.parent / managed.DEFAULTS).exists()
    assert json.loads(path.read_text()) == doc


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="POSIX managed Claude")
def test_legacy_machine_install_without_defaults_keeps_routing_on(machine):
    path, _ = machine
    managed.set_enabled(True)
    (path.parent / managed.DEFAULTS).unlink()
    assert managed.active_policy()[native.DEFAULT_KEY] is True


def test_stale_policy_allows_user_opt_out(monkeypatch):
    def stale():
        raise RuntimeError("Missing managed agent")

    saved = {"workspace": HOST, "workspace_id": "123"}
    monkeypatch.setattr(managed, "active_policy", stale)
    monkeypatch.setattr(native, "load_state", lambda: dict(saved))
    monkeypatch.setattr(native, "save_state", saved.update)
    native.set_enabled(False)
    assert saved[native.ENABLED_KEY] is False
    with pytest.raises(RuntimeError, match="Missing managed agent"):
        native.set_enabled(True)
