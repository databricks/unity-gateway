"""Desktop configuration, native trust and spawn behavior in isolated Codex homes."""

import io
import json
import os
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest
import tomlkit
from typer.testing import CliRunner

from ucode import (
    cli,
    config_io,
    databricks,
    managed_config,
    managed_files,
    published_agent_config,
    state,
)
from ucode.agents import codex
from ucode.agents.desktop import codex_hook_approval as approval
from ucode.agents.desktop import codex_routing as desktop
from ucode.managed_resolve import resolve_state
from ucode.smart_routing import codex_admin, routing

WS = "https://example.databricks.com"
MODEL = "system.ai.gpt-6-sol"
OTHER = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo other"}]}
ON = ["chatgpt-desktop-smart-routing", "on"]


def _publish(enabled, *, user=False, static=True):
    config = {
        "models": {"model_services": [MODEL]},
        "smart_routing": {"enabled": enabled},
    }
    if not static:
        config.pop("models")
    raw = {"enabled_agents": [{"agent": "CODING_AGENT_CODEX", "config": config}]}
    config_io.atomic_write_json(
        managed_config.USER_MANAGED_CONFIG_PATH if user else managed_config.MANAGED_CONFIG_PATH,
        {"workspace": WS, "config": raw},
    )
    return managed_config.normalize_managed_config(raw)


def _catalog():
    return {
        "models": [
            {
                "slug": MODEL,
                "visibility": "list",
                "multi_agent_version": "v2",
                "tool_mode": "code_mode_only",
            },
            {"slug": "gpt-6-sol", "visibility": "hide"},
            {"slug": "excluded", "visibility": "list"},
        ]
    }


@pytest.fixture
def home(monkeypatch, tmp_path):
    home = tmp_path / ".codex"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.delenv(codex_admin.LAUNCH_ENV, raising=False)
    monkeypatch.setattr(
        codex_admin, "policy_path", lambda: managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH
    )
    monkeypatch.setattr(
        codex, "codex_system_config_path", lambda: managed_files.CODEX_SYSTEM_CONFIG_PATH
    )
    monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup")
    monkeypatch.setattr(codex, "agent_version", lambda _: "0.179.0")
    monkeypatch.setattr(codex, "relay_model_services", lambda *a, **kw: [])
    monkeypatch.setattr(codex, "prepare_codex_catalog", lambda *a, **kw: _catalog())
    monkeypatch.setattr(codex, "_explicit_configure", True)
    return home


@pytest.fixture
def personal(home, monkeypatch):
    config_io.write_toml_file(home / "config.toml", codex.render_overlay(WS))
    config_io.atomic_write_json(home / "hooks.json", {"hooks": {"PreToolUse": [OTHER]}})
    state.save_state({"workspace": WS, "profile": "personal", "codex_models": [MODEL]})
    approvals = []
    monkeypatch.setattr(approval, "approve", lambda *args: approvals.append(args))
    return approvals


@pytest.mark.parametrize("scope", ["global", "user"])
def test_configure_applies_workspace_policy_without_persisting_user_opt_in(
    home, personal, monkeypatch, scope, gateway, capsys
):
    def replace(path, text):
        assert path.is_relative_to(home.parent)
        if text is None:
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    monkeypatch.setattr(managed_files, "current_os", lambda: managed_files.OS.LINUX)
    monkeypatch.setattr(codex, "current_os", lambda: managed_files.OS.LINUX)
    monkeypatch.setattr(managed_files, "_config_scope", scope)
    monkeypatch.setattr(managed_files, "_explicit_managed_command", "ug configure")
    monkeypatch.setattr(managed_files, "_privileged_replace", replace)
    monkeypatch.setattr(managed_files, "_sudo_replace", replace)
    monkeypatch.setattr(managed_files, "_privileged_remove", lambda path: replace(path, None))
    state.save_config_scope(scope)
    if scope == "global":
        (home / "config.toml").unlink()
    codex.write_tool_config(
        resolve_state(_publish(True, user=scope == "user"), state.load_state(), "codex")
    )
    groups = json.loads((home / "hooks.json").read_text())["hooks"]["PreToolUse"]
    assert len(groups) == 2 and groups[0] == OTHER
    command = groups[1]["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
    assert personal == [(home / "hooks.json", groups[1]["matcher"], command)]
    assert " -I -m ucode.agents.desktop.codex_routing" in command
    assert desktop.ENABLED_STATE_KEY not in state.load_state()
    managed_files.set_config_scope("global")
    assert _run(_payload(home), monkeypatch, capsys)["model"] == "gpt-6-sol"
    codex.write_tool_config(
        resolve_state(_publish(False, user=scope == "user"), state.load_state(), "codex")
    )
    assert json.loads((home / "hooks.json").read_text())["hooks"]["PreToolUse"] == [OTHER]


def test_manual_on_is_workspace_scoped_and_reconfigure_preserves_other_hooks(home, personal):
    runner = CliRunner()
    codex.write_tool_config(state.load_state())
    assert not personal
    result = runner.invoke(cli.app, ON)
    assert result.exit_code == 0, result.output
    assert state.load_state()[desktop.ENABLED_STATE_KEY]
    original = (home / "hooks.json").read_bytes()
    codex.write_tool_config(state.load_state())
    assert (home / "hooks.json").read_bytes() == original
    assert len(json.loads(original)["hooks"]["PreToolUse"]) == 2
    assert codex.revert_legacy_shared_config()
    assert json.loads((home / "hooks.json").read_text()) == {"hooks": {"PreToolUse": [OTHER]}}


@pytest.mark.parametrize("scope", ["dry", "machine", "managed_only", "disabled"])
def test_restricted_setup_never_trusts_a_user_hook(home, personal, monkeypatch, scope):
    _publish(True)
    if scope == "machine":
        monkeypatch.setattr(managed_files, "_machine_wide_only", True)
    elif scope == "dry":
        config_io.set_dry_run(True)
    else:
        requirements = (
            {"allow_managed_hooks_only": True}
            if scope == "managed_only"
            else {"features": {"hooks": False}}
        )
        config_io.write_toml_file(codex_admin.policy_path(), requirements)
    before = (home / "hooks.json").read_bytes()
    if scope in ("dry", "machine"):
        desktop.configure()
    else:
        with pytest.raises(RuntimeError, match="hooks"):
            desktop.configure()
    assert not personal
    assert (home / "hooks.json").read_bytes() == before


def test_malformed_or_modified_hook_never_approved(home, personal):
    for before in (
        b"{",
        b'{"hooks":{"PreToolUse":[{"hooks":[{"command":"echo ucode.agents.desktop.codex_routing"}]}]}}',
    ):
        (home / "hooks.json").write_bytes(before)
        assert CliRunner().invoke(cli.app, ON).exit_code == 1
        assert (home / "hooks.json").read_bytes() == before
        assert desktop.ENABLED_STATE_KEY not in state.load_state()
    assert not personal


@pytest.mark.parametrize(
    "mismatch", [None, "command", "source", "sourcePath", "enabled", "currentHash"]
)
def test_native_approval_verifies_identity_and_hash(home, monkeypatch, mismatch):
    path = home / "hooks.json"
    hook = {
        "source": "user",
        "sourcePath": str(path),
        "eventName": "preToolUse",
        "handlerType": "command",
        "matcher": "spawn_agent",
        "command": "ug-hook",
        "enabled": True,
        "isManaged": False,
        "key": "installed",
        "currentHash": "digest",
        "trustStatus": "untrusted",
    }
    writes = []

    def request(method, params):
        if method == "hooks/list":
            item = hook.copy()
            if mismatch and (mismatch != "currentHash" or writes):
                item[mismatch] = "changed"
            return {"data": [{"hooks": [{**hook, "command": "other"}, item]}]}
        assert method == "config/value/write"
        writes.append(params["value"])
        hook["trustStatus"] = "trusted"
        return {"status": "ok"}

    monkeypatch.setattr(approval, "_native_client", lambda _: nullcontext(request))
    with pytest.raises(RuntimeError) if mismatch else nullcontext():
        approval.approve(path, "spawn_agent", "ug-hook")
        approval.approve(path, "spawn_agent", "ug-hook")
    assert writes == (
        [{"installed": {"trusted_hash": "digest"}}] if mismatch in (None, "currentHash") else []
    )


def _payload(home, originator="Codex Desktop", tool="collaborationspawn_agent", *, stale=False):
    path = home / "sessions" / "rollout.jsonl"
    path.parent.mkdir(exist_ok=True)
    meta = {"id": "session", "originator": originator, "model_provider": "Databricks"}
    meta["timestamp"] = "2000-01-01T00:00:00Z" if stale else "2100-01-01T00:00:00Z"
    path.write_text(json.dumps({"type": "session_meta", "payload": meta}) + "\n")
    return {
        "hook_event_name": "PreToolUse",
        "cwd": str(home.parent),
        "session_id": "session",
        "transcript_path": str(path),
        "tool_name": tool,
        "tool_input": {"message": "Check this", "task_name": "worker"},
    }


@pytest.fixture
def gateway(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "_router_hook_token", lambda *args: calls.append(args) or "test")

    def select(workspace, token, task, options, **kwargs):
        calls.append((workspace, task, options))
        return routing.RoutingDecision(model=MODEL, rationale="match"), None

    monkeypatch.setattr(routing, "select_route", select)
    return calls


def _run(payload, monkeypatch, capsys, *, managed=False):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
    capsys.readouterr()
    if managed:
        monkeypatch.setattr(os, "environ", os.environ.copy())
        monkeypatch.setattr(
            sys, "argv", ["codex_admin", "route-subagent", "/opt/ug/bin/databricks"]
        )
        monkeypatch.setattr(codex_admin, "_protected_cli", lambda _: None)
        monkeypatch.setattr(databricks, "_read_databricks_cli_version", lambda _: (1, 0, 0))
        monkeypatch.setattr(databricks, "_DISCOVERED_DATABRICKS_CLIS_ORDERED", None)
        codex_admin.main()
    else:
        desktop.main()
    output = capsys.readouterr().out
    return json.loads(output)["hookSpecificOutput"]["updatedInput"] if output else None


@pytest.mark.parametrize(
    "tool", ["spawn_agent", "multi_agent_v1.spawn_agent", "collaborationspawn_agent"]
)
def test_personal_routes_only_unspecified_child_model(
    home, personal, gateway, monkeypatch, capsys, tool
):
    desktop.configure(opt_in=True)
    payload = _payload(home, tool=tool)
    assert _run(payload, monkeypatch, capsys) == {**payload["tool_input"], "model": "gpt-6-sol"}
    assert gateway[0][:3] == (WS, "personal", False)
    assert gateway[1] == (WS, "Check this", [(MODEL, "codex")])


@pytest.mark.parametrize(
    "reason",
    [
        "explicit",
        "foreign",
        "disabled",
        "wrong_session",
        "project",
        "wrong_workspace",
        "cli",
        "stale",
        "encrypted",
        "timeout",
    ],
)
def test_preserves_native_delegation(home, personal, gateway, monkeypatch, capsys, reason):
    if reason != "disabled":
        desktop.configure(opt_in=True)
    payload = _payload(
        home, "codex_cli_rs" if reason == "cli" else "Codex Desktop", stale=reason == "stale"
    )
    if reason == "explicit":
        payload["tool_input"]["model"] = "chosen"
    elif reason == "foreign":
        payload["tool_name"] = "other_spawn_agent"
    elif reason == "wrong_session":
        payload["session_id"] = "another"
    elif reason == "project":
        payload["cwd"] = str(home / "project")
        config_io.write_toml_file(
            Path(payload["cwd"]) / ".codex/config.toml", {"model_provider": "other"}
        )
    elif reason == "wrong_workspace":
        state.save_state(
            {"workspace": "https://other.databricks.com", desktop.ENABLED_STATE_KEY: True}
        )
    elif reason == "encrypted":
        payload["tool_input"]["message"] = {"ciphertext": "opaque"}
    elif reason == "timeout":
        monkeypatch.setattr(routing, "SPAWN_ROUTE_BUDGET_S", 0)
    assert _run(payload, monkeypatch, capsys) is None
    assert not gateway


def _install_machine_policy(home, monkeypatch, enabled, *, static=True):
    policy = _publish(enabled, static=static)
    monkeypatch.setattr(managed_files, "current_os", lambda: managed_files.OS.LINUX)
    monkeypatch.setattr(
        codex_admin, "_runtime", lambda: ("/opt/ug/bin/python", "/opt/ug/bin/databricks")
    )
    monkeypatch.setattr(
        published_agent_config, "prepare_codex_catalog", lambda *args, **kwargs: _catalog()
    )
    monkeypatch.setattr(published_agent_config, "agent_version", lambda _: "0.179.0")
    monkeypatch.setattr(
        published_agent_config, "CODEX_MANAGED_CONFIG_PATH", home.parent / "legacy.toml"
    )
    [plan] = published_agent_config.plan_agents(policy, WS, ["codex"], {}, None)
    for path, text in plan.files.items():
        if text is not None:
            assert path.is_relative_to(home.parent)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)


def test_published_global_routes_fresh_employee_without_user_hooks(
    home, gateway, monkeypatch, capsys
):
    _install_machine_policy(home, monkeypatch, True)
    catalog = json.loads(published_agent_config.codex_machine_catalog_path().read_text())
    assert catalog["models"][0]["multi_agent_tools_in_code_mode"]
    assert "PreToolUse" in tomlkit.parse(codex_admin.policy_path().read_text())["hooks"]
    assert not state.load_state()
    payload = _payload(home)
    assert _run(payload, monkeypatch, capsys) is None
    assert not gateway
    assert _run(payload, monkeypatch, capsys, managed=True) == {
        **payload["tool_input"],
        "model": "gpt-6-sol",
    }
    assert databricks.databricks_cli_path() == str(Path("/opt/ug/bin/databricks"))
    assert gateway[0][:3] == (WS, None, False)
    assert gateway[1] == (WS, "Check this", [(MODEL, "codex")])
    assert not (home / "hooks.json").exists()
    assert not state.load_state()


def test_manual_on_after_global_install_without_routing(home, gateway, monkeypatch, capsys):
    _install_machine_policy(home, monkeypatch, False)
    machine_catalog = published_agent_config.codex_machine_catalog_path()
    original = machine_catalog.read_bytes()
    approvals = []
    monkeypatch.setattr(approval, "approve", lambda *args: approvals.append(args))
    payload = _payload(home)
    assert _run(payload, monkeypatch, capsys) is None
    assert not gateway
    result = CliRunner().invoke(cli.app, ON)
    assert result.exit_code == 0, result.output
    assert len(approvals) == 1
    assert machine_catalog.read_bytes() == original
    catalog = json.loads(codex.CODEX_MODEL_CATALOG_PATH.read_bytes())
    assert catalog["models"][0]["multi_agent_tools_in_code_mode"]
    assert _run(_payload(home), monkeypatch, capsys)["model"] == "gpt-6-sol"


def test_approval_failure_does_not_enable_personal_routing(home, personal, monkeypatch):
    def unavailable(*args):
        raise RuntimeError(approval.MANUAL_APPROVAL_GUIDANCE)

    monkeypatch.setattr(approval, "approve", unavailable)
    result = CliRunner().invoke(cli.app, ON)
    assert result.exit_code == 1
    assert desktop.ENABLED_STATE_KEY not in state.load_state()


def test_withdrawn_managed_policy_cannot_route(home, gateway, monkeypatch, capsys):
    _install_machine_policy(home, monkeypatch, True)
    _publish(False)
    assert _run(_payload(home), monkeypatch, capsys, managed=True) is None
    assert not gateway


def test_router_failure_leaves_native_spawn_unchanged(home, personal, gateway, monkeypatch, capsys):
    desktop.configure(opt_in=True)
    monkeypatch.setattr(routing, "select_route", lambda *args, **kwargs: (None, "unavailable"))
    assert _run(_payload(home), monkeypatch, capsys) is None
    assert len(gateway) == 1


def test_global_without_static_list_uses_cli_discovery(home, gateway, monkeypatch, capsys):
    _install_machine_policy(home, monkeypatch, True, static=False)
    monkeypatch.setattr(
        databricks, "discover_model_services", lambda *_: ({}, [MODEL], [], [], None)
    )
    assert _run(_payload(home), monkeypatch, capsys, managed=True)["model"] == "gpt-6-sol"
    assert gateway[1] == (WS, "Check this", [(MODEL, "codex")])
    assert not state.load_state()
