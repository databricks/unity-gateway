"""Desktop configuration, native trust and spawn behavior in isolated Codex homes."""

import asyncio
import base64
import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import time
import tomllib
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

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
from ucode.agents import codex, model_sources
from ucode.agents.desktop import codex_hook_approval as approval
from ucode.agents.desktop import codex_routing as desktop
from ucode.managed_resolve import resolve_state
from ucode.os_compatibility.system_cross_os import windows_system32_dir
from ucode.smart_routing import codex_admin, prompt_route, routing
from ucode.smart_routing.session_env import SESSION_ENV_VAR

WS = "https://example.databricks.com"
MODEL = "system.ai.gpt-6-sol"
OTHER = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo other"}]}
ON = ["chatgpt-desktop-smart-routing", "on"]


def _publish(enabled, *, user=False, static=True, sources=None):
    config = {
        "models": {"model_services": [MODEL]},
        "smart_routing": {"enabled": enabled},
    }
    if not static:
        config.pop("models")
    if sources is not None:
        config["models"] = {"sources": sources}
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
    monkeypatch.setattr(desktop, "validate_codex_catalog", lambda *args: None)
    return home


@pytest.fixture
def personal(home, monkeypatch):
    config_io.write_toml_file(home / "config.toml", codex.render_overlay(WS))
    config_io.atomic_write_json(home / "hooks.json", {"hooks": {"PreToolUse": [OTHER]}})
    state.save_state({"workspace": WS, "profile": "personal", "codex_models": [MODEL]})
    approvals = []
    monkeypatch.setattr(approval, "approve", lambda *args: approvals.append(args))
    monkeypatch.setattr(approval, "reconcile_pre_tool_use", lambda *args: nullcontext())
    return approvals


def _configure_scope(home, monkeypatch, scope):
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


@pytest.mark.parametrize("scope", ["global", "user"])
def test_configure_applies_workspace_policy_without_persisting_user_opt_in(
    home, personal, monkeypatch, scope, gateway, capsys
):
    _configure_scope(home, monkeypatch, scope)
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
    assert _run(_payload(home), monkeypatch, capsys)["model"] == MODEL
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


@pytest.mark.parametrize("scope", ["global", "user"])
def test_personal_opt_in_only_enables_user_catalog(home, personal, monkeypatch, scope):
    _configure_scope(home, monkeypatch, scope)
    state.save_config_scope(scope)
    state.save_state(
        {**state.load_state(), desktop.ENABLED_STATE_KEY: True, "codex_static_models": [MODEL]}
    )
    codex.write_tool_config(state.load_state())
    user_catalog = json.loads(codex.CODEX_MODEL_CATALOG_PATH.read_bytes())
    assert user_catalog["models"][0]["multi_agent_tools_in_code_mode"]
    machine_catalog = codex._managed_catalog_path()
    if scope == "global":
        assert (
            "multi_agent_tools_in_code_mode"
            not in json.loads(machine_catalog.read_bytes())["models"][0]
        )
    else:
        assert not machine_catalog.exists()


def test_disabled_desktop_routing_does_not_enable_code_mode_catalog_tools(home, personal):
    state.save_state({**state.load_state(), "codex_static_models": [MODEL]})
    codex.write_tool_config(state.load_state())
    catalog = json.loads(codex.CODEX_MODEL_CATALOG_PATH.read_bytes())
    assert not catalog["models"][0].get("multi_agent_tools_in_code_mode", False)


def test_manual_off_clears_opt_in_hook_and_trust(home, personal, monkeypatch):
    codex.write_tool_config(state.load_state())
    assert CliRunner().invoke(cli.app, ON).exit_code == 0
    revoked = []
    monkeypatch.setattr(
        approval, "reconcile_pre_tool_use", lambda *args: revoked.append(args) or nullcontext()
    )
    runner = CliRunner()
    result = runner.invoke(cli.app, ["chatgpt-desktop-smart-routing", "off"])
    assert result.exit_code == 0, result.output
    assert state.load_state()[desktop.ENABLED_STATE_KEY] is False
    assert len(revoked) == 1
    assert json.loads((home / "hooks.json").read_text()) == {"hooks": {"PreToolUse": [OTHER]}}
    result = runner.invoke(cli.app, ["chatgpt-desktop-smart-routing", "status"])
    assert result.exit_code == 0 and "off for this workspace" in result.output


def test_workspace_policy_cannot_be_disabled_by_user(home, personal):
    _publish(True)
    codex.write_tool_config(state.load_state())
    before = (home / "hooks.json").read_bytes()
    result = CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "off"])
    assert result.exit_code == 1
    assert "enabled by workspace policy" in result.output
    assert (home / "hooks.json").read_bytes() == before
    assert desktop.ENABLED_STATE_KEY not in state.load_state()


def test_old_interpreter_hook_is_replaced_and_its_trust_removed(home, personal, monkeypatch):
    selector = "123"
    state.save_state({**state.load_state(), "workspace_id": selector})
    current = desktop._user_group(selector)
    with monkeypatch.context() as old_install:
        old_install.setattr(sys, "executable", str(home.parent / "old installation" / "python"))
        old = desktop._user_group(selector)
    command_key = "command_windows" if sys.platform == "win32" else "command"
    config_io.atomic_write_json(home / "hooks.json", {"hooks": {"PreToolUse": [OTHER, old]}})
    revoked = []
    monkeypatch.setattr(
        approval, "reconcile_pre_tool_use", lambda *args: revoked.append(args) or nullcontext()
    )
    monkeypatch.setattr(desktop, "_configuration", lambda *args: ({}, [], False))
    desktop.configure(opt_in=True)
    groups = json.loads((home / "hooks.json").read_text())["hooks"]["PreToolUse"]
    assert groups == [OTHER, current]
    assert revoked == [
        (home / "hooks.json", [(1, old["matcher"], old["hooks"][0][command_key])], {})
    ]
    assert personal == [(home / "hooks.json", current["matcher"], current["hooks"][0][command_key])]


@pytest.mark.parametrize("change", ["mixed_interpreters", "extra_argument", "matcher", "foreign"])
def test_modified_interpreter_hook_is_never_replaced_or_trusted(
    home, personal, monkeypatch, change
):
    with monkeypatch.context() as old_install:
        old_install.setattr(sys, "executable", str(home.parent / "old installation" / "python"))
        old = desktop._user_group("123")
    hook = old["hooks"][0]
    if change == "mixed_interpreters":
        other_key = "command" if sys.platform == "win32" else "command_windows"
        hook[other_key] = desktop._user_group("123")["hooks"][0][other_key]
    elif change == "extra_argument":
        hook["command"] += " --unexpected"
    elif change == "matcher":
        old["matcher"] = "other"
    else:
        hook["command"] = "echo foreign"
    config_io.atomic_write_json(home / "hooks.json", {"hooks": {"PreToolUse": [OTHER, old]}})
    before = (home / "hooks.json").read_bytes()
    with pytest.raises(RuntimeError, match="modified Desktop routing hook"):
        desktop._sync_user_hook(desktop._user_group("123"))
    assert (home / "hooks.json").read_bytes() == before
    assert not personal


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_old_interpreter_group_checks_both_platform_commands(home, monkeypatch, platform):
    with monkeypatch.context() as old_install:
        old_install.setattr(sys, "executable", str(home.parent / "old installation" / "python"))
        old = desktop._user_group("123")
    with monkeypatch.context() as native:
        native.setattr(sys, "platform", platform)
        assert desktop._owned_group(old)
        mixed = json.loads(json.dumps(old))
        key = "command" if platform == "win32" else "command_windows"
        mixed["hooks"][0][key] = desktop._user_group("123")["hooks"][0][key]
        assert not desktop._owned_group(mixed)


def _legacy_group(home):
    binding = {
        "python": sys.executable,
        "workspace": WS,
        "profile": "personal",
        "tools": ["spawn_agent", "multi_agent_v1.spawn_agent", "collaborationspawn_agent"],
    }
    argv = [
        sys.executable,
        "-P",
        "-m",
        "ucode.cli",
        "codex-router-hook",
        "route-subagent",
        "--desktop-routing-v1",
        "--desktop-binding",
        json.dumps(binding, separators=(",", ":")),
        "--host",
        WS,
        "--profile",
        "personal",
    ]
    windows_argv = argv.copy()
    windows_argv[8] = "base64:" + base64.b64encode(argv[8].encode()).decode("ascii")
    script = (
        "& "
        + " ".join("'" + arg.replace("'", "''") + "'" for arg in windows_argv)
        + "; exit $LASTEXITCODE"
    )
    powershell = windows_system32_dir() / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    windows_command = subprocess.list2cmdline(
        [
            str(powershell),
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            base64.b64encode(script.encode("utf-16-le")).decode("ascii"),
        ]
    )
    return {
        "matcher": "^spawn_agent$|^multi_agent_v1\\.spawn_agent$|^collaborationspawn_agent$",
        "hooks": [
            {
                "type": "command",
                "command": shlex.join(argv),
                "command_windows": windows_command,
                "timeout": 35,
                "statusMessage": "Routing subagent model",
            }
        ],
    }


@pytest.mark.parametrize("action", ["on", "configure"])
def test_legacy_hook_is_replaced_without_touching_other_hooks(home, personal, monkeypatch, action):
    codex.write_tool_config(state.load_state())
    old = _legacy_group(home)
    edited = json.loads(json.dumps(old))
    edited["matcher"] = "custom"
    config_io.atomic_write_json(
        home / "hooks.json", {"hooks": {"PreToolUse": [OTHER, old, edited]}}
    )
    revoked = []
    monkeypatch.setattr(
        approval, "reconcile_pre_tool_use", lambda *args: revoked.append(args) or nullcontext()
    )
    if action == "on":
        result = CliRunner().invoke(cli.app, ON)
        assert result.exit_code == 0, result.output
    else:
        _publish(True, static=False)
        codex.write_tool_config(state.load_state())
    groups = json.loads((home / "hooks.json").read_text())["hooks"]["PreToolUse"]
    assert groups == [OTHER, edited, desktop._user_group(None)]
    key = "command_windows" if sys.platform == "win32" else "command"
    assert revoked == [(home / "hooks.json", [(1, old["matcher"], old["hooks"][0][key])], {2: 1})]
    assert len(personal) == 1


@pytest.mark.parametrize("managed", [False, True])
def test_legacy_hook_command_is_a_successful_noop(home, managed):
    argv = shlex.split(_legacy_group(home)["hooks"][0]["command"])
    if managed:
        argv[1] = "-I"
    completed = subprocess.run(
        argv, input="{}", text=True, capture_output=True, timeout=15, check=False
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == ""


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
    monkeypatch.setattr(
        prompt_route, "router_hook_token_with_deadline", lambda *args: calls.append(args) or "test"
    )

    def select(workspace, token, task, options, **kwargs):
        calls.append((workspace, task, options))
        return routing.RoutingDecision(model=MODEL, rationale="match"), None

    monkeypatch.setattr(routing, "select_route", select)
    return calls


def _run(payload, monkeypatch, capsys, *, managed=False, workspace_id=None, diagnostics=None):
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
        codex_admin.main(diagnostics=diagnostics)
    else:
        desktop.main(workspace_id=workspace_id, diagnostics=diagnostics)
    output = capsys.readouterr().out
    return json.loads(output)["hookSpecificOutput"]["updatedInput"] if output else None


@pytest.mark.parametrize("failure", ["missing", "malformed"])
def test_adapter_never_falls_back_to_workspace_routing_without_bound_controls(
    home, personal, gateway, monkeypatch, capsys, failure
):
    from ucode.agents.desktop import codex_app_server

    desktop.configure(opt_in=True)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    root = home.parent / "unavailable-session-controls"
    root.mkdir()
    thread_id = "00000000-0000-4000-8000-000000000001"
    if failure == "malformed":
        binding = codex_app_server.thread_controls(root, thread_id).with_name("root.json")
        binding.parent.mkdir()
        binding.write_text("invalid binding")
    monkeypatch.setenv(codex_app_server.SESSION_ROOT_ENV, str(root))
    payload = _payload(home)
    payload["session_id"] = thread_id
    transcript = Path(payload["transcript_path"])
    record = json.loads(transcript.read_text())
    record["payload"]["id"] = thread_id
    transcript.write_text(json.dumps(record) + "\n")
    assert _run(payload, monkeypatch, capsys) is None
    assert not gateway


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("explicit_model", [None, "gpt-6-sol"])
@pytest.mark.parametrize("is_child", [False, True])
@pytest.mark.parametrize("toggle_during_route", [False, True])
def test_session_control_stamps_every_new_child_without_changing_explicit_models(
    home,
    personal,
    gateway,
    monkeypatch,
    capsys,
    enabled,
    explicit_model,
    is_child,
    toggle_during_route,
    integrated_desktop,
):
    from ucode.agents.desktop import codex_app_server
    from ucode.smart_routing import session_env

    controller, payload = integrated_desktop
    root_id = "00000000-0000-4000-8000-000000000001"
    child_id = "00000000-0000-4000-8000-000000000002"
    root = controller.root
    controls = codex_app_server.thread_controls(root, root_id)
    if not enabled:
        session_env.disable_session_routing(env={session_env.SESSION_ENV_VAR: str(controls)})
    thread_id = child_id if is_child else root_id
    if is_child:
        asyncio.run(
            controller.observe(
                {
                    "method": "thread/started",
                    "params": {"thread": {"id": child_id, "parentThreadId": root_id}},
                }
            )
        )
    payload["session_id"] = thread_id
    path = Path(payload["transcript_path"])
    record = json.loads(path.read_text())
    record["payload"]["id"] = thread_id
    record["payload"]["originator"] = "codex_exec" if is_child else "Codex Desktop"
    path.write_text(json.dumps(record) + "\n")
    if explicit_model:
        payload["tool_input"]["model"] = explicit_model
    if toggle_during_route:
        select = routing.select_route

        def select_then_disable(*args, **kwargs):
            session_env.disable_session_routing(env={session_env.SESSION_ENV_VAR: str(controls)})
            return select(*args, **kwargs)

        monkeypatch.setattr(routing, "select_route", select_then_disable)
    assert desktop._binding_controls(root, thread_id) == controls
    binding = desktop._verified_binding(payload, root, controls)
    assert desktop._desktop_spawn(payload, binding)
    updated = _run(payload, monkeypatch, capsys)
    assert updated["task_name"] == f"worker__sr_{'on' if enabled else 'off'}"
    assert updated.get("model") == (explicit_model or (MODEL if enabled else None))
    assert bool(gateway) == (enabled and explicit_model is None)
    if toggle_during_route and enabled and explicit_model is None:
        monkeypatch.delenv(session_env.SESSION_ENV_VAR)
        gateway.clear()
        subsequent = _run(payload, monkeypatch, capsys)
        assert subsequent["task_name"] == "worker__sr_off"
        assert subsequent.get("model") is None
        assert not gateway


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("explicit_model", [None, "caller-model"])
def test_bound_child_attribution_preserves_protected_assignment_without_routing(
    home, integrated_desktop, monkeypatch, capsys, gateway, enabled, explicit_model
):
    from ucode.agents.desktop import codex_app_server
    from ucode.smart_routing import session_env

    controller, payload = integrated_desktop
    controls = codex_app_server.thread_controls(controller.root, payload["session_id"])
    if not enabled:
        session_env.disable_session_routing(env={session_env.SESSION_ENV_VAR: str(controls)})
    payload["tool_input"]["message"] = "gAAAAAprotected_assignment_sentinel"
    payload["tool_input"]["fork_turns"] = "all"
    if explicit_model:
        payload["tool_input"]["model"] = explicit_model
    assert routing.spawn_assignment(payload["tool_input"]) is None
    files = [home / "config.toml", home / "hooks.json", controls]
    before = {path: path.read_bytes() for path in files}
    stream = io.StringIO()

    updated = _run(payload, monkeypatch, capsys, diagnostics=desktop.AdapterDiagnostics(stream))

    assert updated == {
        **payload["tool_input"],
        "task_name": f"worker__sr_{'on' if enabled else 'off'}",
    }
    assert not gateway
    assert not any(row["stage"] == "selection" for row in _hook_records(stream))
    assert "protected_assignment_sentinel" not in stream.getvalue()
    assert {path: path.read_bytes() for path in files} == before


@pytest.mark.parametrize(
    "failure", ["unbound", "critical_config", "transcript", "blank", "tool", "missing_name"]
)
def test_protected_child_metadata_keeps_binding_and_payload_guards(
    home, integrated_desktop, monkeypatch, capsys, gateway, failure
):
    from ucode.agents.desktop import codex_app_server

    _, payload = integrated_desktop
    payload["tool_input"]["message"] = "gAAAAAprotected_assignment_sentinel"
    if failure == "unbound":
        monkeypatch.delenv(codex_app_server.SESSION_ROOT_ENV)
    elif failure == "critical_config":
        _rewrite_native_after_start(home, payload, {"model_provider": "other"})
    elif failure == "transcript":
        transcript = Path(payload["transcript_path"])
        record = json.loads(transcript.read_text())
        record["payload"]["id"] = "another-thread"
        transcript.write_text(json.dumps(record) + "\n")
    elif failure == "blank":
        payload["tool_input"]["message"] = "   "
    elif failure == "tool":
        payload["tool_name"] = "other_spawn_agent"
    else:
        del payload["tool_input"]["task_name"]

    assert _run(payload, monkeypatch, capsys) is None
    assert not gateway


@pytest.mark.parametrize(
    "tool", ["spawn_agent", "multi_agent_v1.spawn_agent", "collaborationspawn_agent"]
)
def test_personal_routes_only_unspecified_child_model(
    home, personal, gateway, monkeypatch, capsys, tool
):
    desktop.configure(opt_in=True)
    payload = _payload(home, tool=tool)
    assert _run(payload, monkeypatch, capsys) == {**payload["tool_input"], "model": MODEL}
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
        "provider_changed_user",
        "provider_changed_system",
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
        state.save_state({"workspace": WS, "workspace_id": "222", desktop.ENABLED_STATE_KEY: True})
    elif reason.startswith("provider_changed"):
        config_path = home / "config.toml"
        if reason.endswith("system"):
            config_path = home.parent / "system-config.toml"
            config_path.write_text("")
            monkeypatch.setattr(codex, "codex_system_config_path", lambda: config_path)
        os.utime(config_path, (4_102_444_801, 4_102_444_801))
    elif reason == "encrypted":
        payload["tool_input"]["message"] = {"ciphertext": "opaque"}
    elif reason == "timeout":
        monkeypatch.setattr(routing, "SPAWN_ROUTE_BUDGET_S", 0)
    assert (
        _run(
            payload,
            monkeypatch,
            capsys,
            workspace_id="111" if reason == "wrong_workspace" else None,
        )
        is None
    )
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
        "model": MODEL,
    }
    assert databricks.databricks_cli_path() == str(Path("/opt/ug/bin/databricks"))
    assert gateway[0][:3] == (WS, None, False)
    assert gateway[1] == (WS, "Check this", [(MODEL, "codex")])
    assert not (home / "hooks.json").exists()
    assert not state.load_state()


@pytest.mark.parametrize("scope", ["global", "user"])
@pytest.mark.parametrize("sources", [["system.ai.*"], ["system.ai.*", "other.schema.allowed"]])
def test_wildcard_policy_configures_and_routes_desktop(
    home, personal, monkeypatch, gateway, capsys, scope, sources
):
    _configure_scope(home, monkeypatch, scope)
    state.save_config_scope(scope)
    policy = _publish(True, user=scope == "user", sources=sources)
    codex.write_tool_config(resolve_state(policy, state.load_state(), "codex"))
    groups = json.loads((home / "hooks.json").read_text())["hooks"]["PreToolUse"]
    assert len(groups) == 2 and len(personal) == 1
    assert _run(_payload(home), monkeypatch, capsys)["model"] == MODEL
    assert gateway[1] == (WS, "Check this", [(MODEL, "codex")])


def test_wildcard_policy_routes_fresh_global_user_without_cache(home, gateway, monkeypatch, capsys):
    _install_machine_policy(home, monkeypatch, True)
    _publish(True, sources=["system.ai.*"])
    assert not state.load_state()
    assert _run(_payload(home), monkeypatch, capsys, managed=True)["model"] == MODEL
    assert gateway[1] == (WS, "Check this", [(MODEL, "codex")])


def test_wildcard_candidates_never_include_other_sources(home):
    catalog = home / "models.json"
    config_io.atomic_write_json(
        catalog,
        {
            "models": [
                {"slug": MODEL, "visibility": "list"},
                {"slug": "system.ai.other-provider.model", "visibility": "list"},
                {"slug": "system.other.model", "visibility": "list"},
                {"slug": "other.schema.allowed", "visibility": "list"},
                {"slug": "system.ai.hidden", "visibility": "hide"},
            ]
        },
    )
    policy = {
        "enabled_agents": {
            "codex": {"model_config": {"sources": ["system.ai.*", "other.schema.allowed"]}}
        }
    }
    assert desktop._models({"model_catalog_json": str(catalog)}, {}, policy) == [
        MODEL,
        "other.schema.allowed",
    ]


def test_provider_wildcard_uses_visible_provider_ids_without_duplicates(home):
    catalog = home / "models.json"
    provider_model = "main.default.provider.system.ai.gpt-6-1-terra"
    config_io.atomic_write_json(
        catalog,
        {
            "models": [
                {"slug": provider_model, "visibility": "list"},
                {"slug": "main.default.provider-other.model", "visibility": "list"},
                {"slug": "main.default.provider.hidden", "visibility": "hide"},
            ]
        },
    )
    policy = {
        "enabled_agents": {
            "codex": {
                "model_config": {
                    "sources": [
                        "main.default.provider.*",
                        provider_model,
                    ]
                }
            }
        }
    }
    assert desktop._models({"model_catalog_json": str(catalog)}, {}, policy) == [provider_model]


@pytest.mark.parametrize("sources", [["system.ai.*"], ["system.ai.*", "other.schema.allowed"]])
def test_wildcard_without_catalog_uses_cached_expansion(
    home, personal, gateway, monkeypatch, capsys, sources
):
    _publish(True, sources=sources)
    saved = state.load_state()
    state.set_managed_model_source_expansions(saved, "codex", {"system.ai.*": [MODEL]})
    state.save_state(saved)
    monkeypatch.setattr(
        model_sources, "_expand_wildcard_source", lambda *args: pytest.fail("cache should be used")
    )
    desktop.configure()
    assert _run(_payload(home), monkeypatch, capsys)["model"] == MODEL
    assert gateway[1][2] == [(name, "codex") for name in ([MODEL] + sources[1:])]


def test_wildcard_without_catalog_fresh_managed_user_uses_source_discovery(
    home, gateway, monkeypatch, capsys
):
    _install_machine_policy(home, monkeypatch, True, static=False)
    _publish(True, sources=["system.ai.*", "other.schema.allowed"])
    calls = []

    def discover(source, tool, host, token):
        calls.append((source, tool, host, token))
        return [MODEL, "other.schema.outside", "system.ai.*"], None

    monkeypatch.setattr(model_sources, "_expand_wildcard_source", discover)
    assert not state.load_state()
    assert _run(_payload(home), monkeypatch, capsys, managed=True)["model"] == MODEL
    assert calls == [("system.ai.*", "codex", WS, "test")]
    assert gateway[-1][2] == [(MODEL, "codex"), ("other.schema.allowed", "codex")]


def test_wildcard_without_catalog_unavailable_source_never_widens_policy(
    home, gateway, monkeypatch, capsys
):
    _install_machine_policy(home, monkeypatch, True, static=False)
    _publish(True, sources=["system.ai.*"])
    monkeypatch.setattr(model_sources, "_expand_wildcard_source", lambda *args: ([], "unavailable"))
    assert _run(_payload(home), monkeypatch, capsys, managed=True) is None
    assert len(gateway) == 1


def test_wildcard_without_catalog_keeps_explicit_model_when_source_unavailable(
    home, gateway, monkeypatch, capsys
):
    _install_machine_policy(home, monkeypatch, True, static=False)
    _publish(True, sources=["other.schema.*", MODEL])
    monkeypatch.setattr(model_sources, "_expand_wildcard_source", lambda *args: ([], "unavailable"))
    assert _run(_payload(home), monkeypatch, capsys, managed=True)["model"] == MODEL
    assert gateway[-1][2] == [(MODEL, "codex")]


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
    assert _run(_payload(home), monkeypatch, capsys)["model"] == MODEL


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


@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("hidden_alias", [False, True])
def test_desktop_routes_visible_explicit_catalog_model(
    home, personal, monkeypatch, capsys, managed, hidden_alias
):
    terra = "system.ai.gpt-6-1-terra"
    if managed:
        _install_machine_policy(home, monkeypatch, True)
        path = managed_config.MANAGED_CONFIG_PATH
        path.write_text(path.read_text().replace(MODEL, terra))
        catalog_path = published_agent_config.codex_machine_catalog_path()
    else:
        codex.write_tool_config(state.load_state())
        state.save_state({**state.load_state(), "codex_models": [terra]})
        catalog_path = codex.CODEX_MODEL_CATALOG_PATH
        config = config_io.read_toml_safe(home / "config.toml")
        config["model_catalog_json"] = str(catalog_path)
        config_io.write_toml_file(home / "config.toml", config)
    entries = [{"slug": terra, "visibility": "list"}]
    if hidden_alias:
        entries.append({"slug": "gpt-6.1-terra", "visibility": "hide"})
    config_io.atomic_write_json(catalog_path, {"models": entries})
    monkeypatch.setattr(prompt_route, "router_hook_token_with_deadline", lambda *args: "test")
    monkeypatch.setattr(
        routing,
        "select_route",
        lambda *args, **kwargs: (routing.RoutingDecision(model=terra, rationale="match"), None),
    )
    if not managed:
        desktop.configure(opt_in=True)
    payload = _payload(home, tool="spawn_agent")
    assert _run(payload, monkeypatch, capsys, managed=managed) == {
        **payload["tool_input"],
        "model": terra,
    }


def test_explicit_catalog_rejects_unoffered_router_model(home, personal, monkeypatch, capsys):
    codex.write_tool_config(state.load_state())
    config = config_io.read_toml_safe(home / "config.toml")
    config["model_catalog_json"] = str(codex.CODEX_MODEL_CATALOG_PATH)
    config_io.write_toml_file(home / "config.toml", config)
    config_io.atomic_write_json(codex.CODEX_MODEL_CATALOG_PATH, _catalog())
    monkeypatch.setattr(prompt_route, "router_hook_token_with_deadline", lambda *args: "test")
    monkeypatch.setattr(
        routing,
        "select_route",
        lambda *args, **kwargs: (
            routing.RoutingDecision(model="system.ai.gpt-6-1-terra", rationale="match"),
            None,
        ),
    )
    desktop.configure(opt_in=True)
    assert _run(_payload(home), monkeypatch, capsys) is None


@pytest.mark.parametrize("managed", [False, True])
def test_desktop_without_explicit_catalog_uses_gateway_model_id(
    home, personal, monkeypatch, capsys, managed
):
    terra = "system.ai.gpt-6-1-terra"
    if managed:
        _install_machine_policy(home, monkeypatch, True, static=False)
    else:
        codex.write_tool_config(state.load_state())
    state.save_state({**state.load_state(), "codex_models": [terra]})
    if not managed:
        desktop.configure(opt_in=True)
    monkeypatch.setattr(prompt_route, "router_hook_token_with_deadline", lambda *args: "test")
    monkeypatch.setattr(
        routing,
        "select_route",
        lambda *args, **kwargs: (routing.RoutingDecision(model=terra, rationale="match"), None),
    )
    assert _run(_payload(home), monkeypatch, capsys, managed=managed)["model"] == terra


def test_global_without_static_list_uses_cli_discovery(home, gateway, monkeypatch, capsys):
    terra = "system.ai.gpt-6-1-terra"
    _install_machine_policy(home, monkeypatch, True, static=False)
    monkeypatch.setattr(
        databricks, "discover_model_services", lambda *_: ({}, [terra], [], [], None)
    )

    def select(workspace, token, task, options, **kwargs):
        gateway.append((workspace, task, options))
        return routing.RoutingDecision(model=terra, rationale="match"), None

    monkeypatch.setattr(routing, "select_route", select)
    assert _run(_payload(home), monkeypatch, capsys, managed=True)["model"] == terra
    assert gateway[1] == (WS, "Check this", [(terra, "codex")])
    assert not state.load_state()


def test_managed_hook_skips_cli_spawn_before_protected_runtime_probe(home, gateway, monkeypatch):
    payload = _payload(home, originator="codex_cli_rs")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
    monkeypatch.setattr(sys, "argv", ["codex_admin", "route-subagent", "/opt/ug/databricks"])
    monkeypatch.delenv(SESSION_ENV_VAR, raising=False)
    probes = []
    monkeypatch.setattr(codex_admin, "_protected_cli", lambda path: probes.append(path))
    codex_admin.main()
    assert not probes
    assert not gateway


def test_manual_on_repairs_missing_legacy_desktop_catalog(home, personal):
    state.save_state({**state.load_state(), "codex_static_models": [MODEL]})
    config = config_io.read_toml_safe(home / "config.toml")
    missing = codex.CODEX_MODEL_CATALOG_PATH.with_name("codex-model-catalog-desktop.json")
    config["model_catalog_json"] = str(missing)
    config["custom_instructions"] = "keep this"
    config_io.write_toml_file(home / "config.toml", config)
    config_io.atomic_write_json(codex.CODEX_MODEL_CATALOG_PATH, _catalog())
    result = CliRunner().invoke(cli.app, ON)
    assert result.exit_code == 0, result.output
    repaired = config_io.read_toml_safe(home / "config.toml")
    assert repaired["model_catalog_json"] == str(codex.CODEX_MODEL_CATALOG_PATH)
    assert repaired["custom_instructions"] == "keep this"
    assert personal
    assert desktop._models(*[desktop._native_config()[0], state.load_state(), {}]) == [MODEL]


def test_manual_on_missing_legacy_catalog_without_static_fallback_fails_safely(home, personal):
    state.save_state({**state.load_state(), "codex_static_models": [MODEL]})
    config = config_io.read_toml_safe(home / "config.toml")
    config["model_catalog_json"] = str(
        codex.CODEX_MODEL_CATALOG_PATH.with_name("codex-model-catalog-desktop.json")
    )
    config_io.write_toml_file(home / "config.toml", config)
    before = (home / "config.toml").read_bytes()
    result = CliRunner().invoke(cli.app, ON)
    assert result.exit_code == 1
    assert "Reconfigure Codex" in result.output
    assert (home / "config.toml").read_bytes() == before
    assert not personal
    assert desktop.ENABLED_STATE_KEY not in state.load_state()


def test_manual_on_does_not_repair_missing_custom_catalog(home, personal):
    config = config_io.read_toml_safe(home / "config.toml")
    config["model_catalog_json"] = str(home / "custom.json")
    config_io.write_toml_file(home / "config.toml", config)
    before = (home / "config.toml").read_bytes()
    config_io.atomic_write_json(codex.CODEX_MODEL_CATALOG_PATH, _catalog())
    result = CliRunner().invoke(cli.app, ON)
    assert result.exit_code == 1
    assert (home / "config.toml").read_bytes() == before
    assert not personal


def test_manual_on_missing_legacy_catalog_uses_system_default(home, personal):
    state.save_state({**state.load_state(), "codex_static_models": [MODEL]})
    config = config_io.read_toml_safe(home / "config.toml")
    config["model_catalog_json"] = str(
        codex.CODEX_MODEL_CATALOG_PATH.with_name("codex-model-catalog-desktop.json")
    )
    config_io.write_toml_file(home / "config.toml", config)
    system_catalog = home.parent / "system-catalog.json"
    config_io.atomic_write_json(system_catalog, _catalog())
    config_io.write_toml_file(
        codex.codex_system_config_path(), {"model_catalog_json": str(system_catalog)}
    )
    result = CliRunner().invoke(cli.app, ON)
    assert result.exit_code == 0, result.output
    assert "model_catalog_json" not in config_io.read_toml_safe(home / "config.toml")
    assert desktop._native_config()[0]["model_catalog_json"] == str(system_catalog)


def test_manual_on_rejects_invalid_native_catalog(home, personal, monkeypatch):
    state.save_state({**state.load_state(), "codex_static_models": [MODEL]})
    config = config_io.read_toml_safe(home / "config.toml")
    config["model_catalog_json"] = str(
        codex.CODEX_MODEL_CATALOG_PATH.with_name("codex-model-catalog-desktop.json")
    )
    config_io.write_toml_file(home / "config.toml", config)
    before = (home / "config.toml").read_bytes()
    config_io.atomic_write_json(codex.CODEX_MODEL_CATALOG_PATH, _catalog())

    def reject_invalid_catalog(*args):
        raise RuntimeError("Invalid native catalog")

    monkeypatch.setattr(desktop, "validate_codex_catalog", reject_invalid_catalog)
    result = CliRunner().invoke(cli.app, ON)
    assert result.exit_code == 1
    assert "Invalid native catalog" in result.output
    assert (home / "config.toml").read_bytes() == before
    assert not personal


def _positional_codex_client(
    home, *, fail_writes=False, fail_verify_list=False, lost_write_reply=None
):
    """Simulate Codex's positional hooks.json keys and config.toml hooks.state store.

    `lost_write_reply` drops the first write's reply "before_apply" or "after_apply"; with
    "after_apply_then_unreadable" every later config/read fails, and with
    "after_apply_then_changed" another writer changes hooks.state before ug re-reads it.
    """
    hooks_path = home / "hooks.json"
    config_path = home / "config.toml"
    event_keys = {
        "PreToolUse": ("pre_tool_use", "preToolUse"),
        "PostToolUse": ("post_tool_use", "postToolUse"),
    }
    command_key = "command_windows" if sys.platform == "win32" else "command"
    writes = []
    list_calls = 0

    def read_config():
        if not config_path.exists():
            return {}, "sha256:empty"
        raw = config_path.read_bytes()
        version = "sha256:" + hashlib.sha256(raw).hexdigest()
        return tomllib.loads(raw.decode("utf-8")), version

    def hook_hash(event_snake, matcher, hook):
        payload = json.dumps(
            [
                event_snake,
                matcher,
                hook.get(command_key) or hook.get("command"),
                hook.get("timeout"),
            ],
            separators=(",", ":"),
        )
        return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()

    def list_hooks():
        config, _ = read_config()
        trust_state = config.get("hooks", {}).get("state", {})
        if not hooks_path.exists():
            return []
        doc = json.loads(hooks_path.read_text())
        listed = []
        for event_name, (event_snake, event_camel) in event_keys.items():
            for group_index, group in enumerate(doc.get("hooks", {}).get(event_name, [])):
                matcher = group.get("matcher")
                for hook_index, hook in enumerate(group.get("hooks", [])):
                    if hook.get("type") != "command":
                        continue
                    command = hook.get(command_key) or hook.get("command")
                    key = f"{hooks_path}:{event_snake}:{group_index}:{hook_index}"
                    digest = hook_hash(event_snake, matcher, hook)
                    record = trust_state.get(key, {})
                    trusted_hash = record.get("trusted_hash")
                    if trusted_hash is None:
                        status = "untrusted"
                    elif trusted_hash == digest:
                        status = "trusted"
                    else:
                        status = "modified"
                    listed.append(
                        {
                            "source": "user",
                            "sourcePath": str(hooks_path),
                            "eventName": event_camel,
                            "handlerType": "command",
                            "matcher": matcher,
                            "command": command,
                            "enabled": record.get("enabled", True),
                            "isManaged": False,
                            "key": key,
                            "currentHash": digest,
                            "trustStatus": status,
                        }
                    )
        return listed

    def request(method, params):
        nonlocal list_calls
        if method == "hooks/list":
            list_calls += 1
            if fail_verify_list and list_calls > 1:
                raise RuntimeError("Simulated post-write hooks/list failure")
            return {"data": [{"hooks": list_hooks(), "errors": []}]}
        if method == "config/read":
            if writes and lost_write_reply == "after_apply_then_unreadable":
                raise RuntimeError("Simulated config/read failure")
            config, version = read_config()
            return {
                "layers": [
                    {
                        "name": {"type": "user", "file": str(config_path)},
                        "version": version,
                        "config": config,
                    }
                ]
            }
        if method == "config/value/write":
            if fail_writes:
                raise RuntimeError("Simulated config write failure")
            lose_reply = lost_write_reply is not None and not writes
            if lose_reply and lost_write_reply == "before_apply":
                writes.append(None)
                raise RuntimeError("Simulated lost write reply")
            assert params["keyPath"] == "hooks.state"
            assert params["filePath"] == str(config_path)
            config, version = read_config()
            expected = params.get("expectedVersion")
            if expected is not None and expected != version:
                raise RuntimeError("Version conflict")
            current = config.setdefault("hooks", {}).setdefault("state", {})
            if params["mergeStrategy"] == "upsert":
                for key, value in params["value"].items():
                    current.setdefault(key, {}).update(value)
            elif params["mergeStrategy"] == "replace":
                config["hooks"]["state"] = params["value"]
            else:
                raise AssertionError(params["mergeStrategy"])
            writes.append(params)
            config_io.write_toml_file(config_path, config)
            if lose_reply:
                if lost_write_reply == "after_apply_then_changed":
                    config["hooks"]["state"] = {
                        **config["hooks"]["state"],
                        "/other/hooks.json:pre_tool_use:0:0": {"trusted_hash": "sha256:concurrent"},
                    }
                    config_io.write_toml_file(config_path, config)
                raise RuntimeError("Simulated lost write reply")
            _, new_version = read_config()
            return {"status": "ok", "version": new_version}
        raise AssertionError(f"Unexpected RPC {method}")

    request.writes = writes  # type: ignore[attr-defined]
    return request, list_hooks, read_config


def _setup_positional_home(
    home,
    monkeypatch,
    pre_groups,
    *,
    post_groups=None,
    fail_writes=False,
    fail_verify_list=False,
    lost_write_reply=None,
):
    config_io.write_toml_file(home / "config.toml", codex.render_overlay(WS))
    hooks_section = {"PreToolUse": pre_groups}
    if post_groups is not None:
        hooks_section["PostToolUse"] = post_groups
    config_io.atomic_write_json(home / "hooks.json", {"hooks": hooks_section})
    state.save_state(
        {
            "workspace": WS,
            "profile": "personal",
            "codex_models": [MODEL],
            desktop.ENABLED_STATE_KEY: True,
        }
    )
    request, list_hooks, read_config = _positional_codex_client(
        home,
        fail_writes=fail_writes,
        fail_verify_list=fail_verify_list,
        lost_write_reply=lost_write_reply,
    )
    monkeypatch.setattr(approval, "_native_client", lambda _: nullcontext(request))
    return request, list_hooks, read_config


def _set_hook_state(home, entries):
    config = tomllib.loads((home / "config.toml").read_text())
    config.setdefault("hooks", {})["state"] = entries
    config_io.write_toml_file(home / "config.toml", config)


def test_off_preserves_trusted_user_hook_after_ug(home, monkeypatch):
    before_group = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo before"}]}
    after_group = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo after"}]}
    post_group = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo post"}]}
    ug_group = desktop._user_group(None)
    _, list_hooks, read_config = _setup_positional_home(
        home, monkeypatch, [before_group, ug_group, after_group], post_groups=[post_group]
    )
    initial = {hook["command"]: hook for hook in list_hooks()}
    ug_cmd = ug_group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
    other_file_key = "/other/hooks.json:pre_tool_use:1:0"
    _set_hook_state(
        home,
        {
            initial["echo before"]["key"]: {"trusted_hash": initial["echo before"]["currentHash"]},
            initial[ug_cmd]["key"]: {"trusted_hash": initial[ug_cmd]["currentHash"]},
            initial["echo after"]["key"]: {"trusted_hash": initial["echo after"]["currentHash"]},
            initial["echo post"]["key"]: {"trusted_hash": initial["echo post"]["currentHash"]},
            other_file_key: {"trusted_hash": "sha256:other-file"},
        },
    )

    result = CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "off"])
    assert result.exit_code == 0, result.output

    assert json.loads((home / "hooks.json").read_text())["hooks"]["PreToolUse"] == [
        before_group,
        after_group,
    ]
    after = {hook["command"]: hook for hook in list_hooks()}
    assert ug_cmd not in after
    assert after["echo before"]["trustStatus"] == "trusted"
    assert after["echo before"]["key"] == f"{home / 'hooks.json'}:pre_tool_use:0:0"
    assert after["echo after"]["trustStatus"] == "trusted"
    assert after["echo after"]["key"] == f"{home / 'hooks.json'}:pre_tool_use:1:0"
    assert after["echo post"]["trustStatus"] == "trusted"
    saved_state = read_config()[0]["hooks"]["state"]
    assert saved_state == {
        f"{home / 'hooks.json'}:pre_tool_use:0:0": {
            "trusted_hash": initial["echo before"]["currentHash"]
        },
        f"{home / 'hooks.json'}:pre_tool_use:1:0": {
            "trusted_hash": initial["echo after"]["currentHash"]
        },
        f"{home / 'hooks.json'}:post_tool_use:0:0": {
            "trusted_hash": initial["echo post"]["currentHash"]
        },
        other_file_key: {"trusted_hash": "sha256:other-file"},
    }


def test_off_keeps_untrusted_modified_and_disabled_user_hooks_after_ug(home, monkeypatch):
    ug_group = desktop._user_group(None)
    untrusted_group = {
        "matcher": "Read",
        "hooks": [{"type": "command", "command": "echo untrusted"}],
    }
    modified_group = {"matcher": "Edit", "hooks": [{"type": "command", "command": "echo modified"}]}
    disabled_group = {
        "matcher": "Write",
        "hooks": [{"type": "command", "command": "echo disabled"}],
    }
    _, list_hooks, read_config = _setup_positional_home(
        home, monkeypatch, [ug_group, untrusted_group, modified_group, disabled_group]
    )
    initial = {hook["command"]: hook for hook in list_hooks()}
    ug_cmd = ug_group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
    _set_hook_state(
        home,
        {
            initial[ug_cmd]["key"]: {"trusted_hash": initial[ug_cmd]["currentHash"]},
            initial["echo modified"]["key"]: {"trusted_hash": "sha256:stale-user-hash"},
            initial["echo disabled"]["key"]: {
                "trusted_hash": initial["echo disabled"]["currentHash"],
                "enabled": False,
            },
        },
    )

    result = CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "off"])
    assert result.exit_code == 0, result.output

    after = {hook["command"]: hook for hook in list_hooks()}
    assert after["echo untrusted"]["trustStatus"] == "untrusted"
    assert after["echo modified"]["trustStatus"] == "modified"
    assert after["echo disabled"]["trustStatus"] == "trusted"
    assert after["echo disabled"]["enabled"] is False
    saved_state = read_config()[0]["hooks"]["state"]
    assert saved_state == {
        f"{home / 'hooks.json'}:pre_tool_use:1:0": {"trusted_hash": "sha256:stale-user-hash"},
        f"{home / 'hooks.json'}:pre_tool_use:2:0": {
            "trusted_hash": initial["echo disabled"]["currentHash"],
            "enabled": False,
        },
    }


def test_off_rekeys_multiple_groups_and_multi_hook_group(home, monkeypatch):
    before_group = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo before"}]}
    ug_group = desktop._user_group(None)
    empty_group = {"matcher": "Glob", "hooks": []}
    multi_group = {
        "matcher": "Read",
        "hooks": [
            {"type": "command", "command": "echo multi-trusted"},
            {"type": "command", "command": "echo multi-untrusted"},
        ],
    }
    tail_group = {"matcher": "Write", "hooks": [{"type": "command", "command": "echo tail"}]}
    _, list_hooks, read_config = _setup_positional_home(
        home, monkeypatch, [before_group, ug_group, empty_group, multi_group, tail_group]
    )
    initial = {hook["command"]: hook for hook in list_hooks()}
    ug_cmd = ug_group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
    _set_hook_state(
        home,
        {
            initial["echo before"]["key"]: {"trusted_hash": initial["echo before"]["currentHash"]},
            initial[ug_cmd]["key"]: {"trusted_hash": initial[ug_cmd]["currentHash"]},
            initial["echo multi-trusted"]["key"]: {
                "trusted_hash": initial["echo multi-trusted"]["currentHash"]
            },
            initial["echo tail"]["key"]: {"trusted_hash": initial["echo tail"]["currentHash"]},
        },
    )

    result = CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "off"])
    assert result.exit_code == 0, result.output

    after = {hook["command"]: hook for hook in list_hooks()}
    assert after["echo before"]["trustStatus"] == "trusted"
    assert after["echo multi-trusted"]["trustStatus"] == "trusted"
    assert after["echo multi-trusted"]["key"] == f"{home / 'hooks.json'}:pre_tool_use:2:0"
    assert after["echo multi-untrusted"]["trustStatus"] == "untrusted"
    assert after["echo tail"]["trustStatus"] == "trusted"
    assert after["echo tail"]["key"] == f"{home / 'hooks.json'}:pre_tool_use:3:0"
    assert set(read_config()[0]["hooks"]["state"]) == {
        f"{home / 'hooks.json'}:pre_tool_use:0:0",
        f"{home / 'hooks.json'}:pre_tool_use:2:0",
        f"{home / 'hooks.json'}:pre_tool_use:3:0",
    }


@pytest.mark.parametrize("kind", ["legacy", "old_interpreter", "duplicate_owned", "keep_in_place"])
def test_on_replacing_mid_list_owned_group_preserves_later_user_hooks(home, monkeypatch, kind):
    before_group = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo before"}]}
    after_trusted = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo after-ok"}]}
    after_untrusted = {
        "matcher": "Write",
        "hooks": [{"type": "command", "command": "echo after-new"}],
    }
    current_ug = desktop._user_group(None)
    if kind == "legacy":
        pre_groups = [before_group, _legacy_group(home), after_trusted, after_untrusted]
    elif kind == "old_interpreter":
        with monkeypatch.context() as old_install:
            old_install.setattr(sys, "executable", str(home.parent / "old-python" / "python"))
            old_ug = desktop._user_group(None)
        pre_groups = [before_group, old_ug, after_trusted, after_untrusted]
    elif kind == "keep_in_place":
        with monkeypatch.context() as old_install:
            old_install.setattr(sys, "executable", str(home.parent / "old-python" / "python"))
            old_ug = desktop._user_group(None)
        pre_groups = [old_ug, current_ug, after_trusted]
    else:
        pre_groups = [
            before_group,
            current_ug,
            after_trusted,
            after_untrusted,
            _legacy_group(home),
        ]

    request, list_hooks, read_config = _setup_positional_home(home, monkeypatch, pre_groups)
    initial = {hook["command"]: hook for hook in list_hooks()}
    command_key = "command_windows" if sys.platform == "win32" else "command"
    ug_cmd = current_ug["hooks"][0][command_key]
    trusted_state = {
        initial["echo after-ok"]["key"]: {"trusted_hash": initial["echo after-ok"]["currentHash"]},
    }
    if before_group in pre_groups:
        trusted_state[initial["echo before"]["key"]] = {
            "trusted_hash": initial["echo before"]["currentHash"]
        }
    for group in pre_groups:
        if group not in (before_group, after_trusted, after_untrusted):
            cmd = group["hooks"][0][command_key]
            trusted_state[initial[cmd]["key"]] = {"trusted_hash": initial[cmd]["currentHash"]}
    _set_hook_state(home, trusted_state)

    result = CliRunner().invoke(cli.app, ON)
    assert result.exit_code == 0, result.output

    groups = json.loads((home / "hooks.json").read_text())["hooks"]["PreToolUse"]
    after = {hook["command"]: hook for hook in list_hooks()}
    if kind == "keep_in_place":
        assert groups == [after_trusted, current_ug]
        assert after["echo after-ok"]["trustStatus"] == "trusted"
        assert after["echo after-ok"]["key"] == f"{home / 'hooks.json'}:pre_tool_use:0:0"
        assert after[ug_cmd]["trustStatus"] == "trusted"
        assert after[ug_cmd]["key"] == f"{home / 'hooks.json'}:pre_tool_use:1:0"
        # Keeping current_ug in place preserves its trust record without re-approving via upsert.
        assert [write["mergeStrategy"] for write in request.writes] == ["replace"]
        assert set(read_config()[0]["hooks"]["state"]) == {
            f"{home / 'hooks.json'}:pre_tool_use:0:0",
            f"{home / 'hooks.json'}:pre_tool_use:1:0",
        }
        return

    assert groups == [before_group, after_trusted, after_untrusted, current_ug]
    assert after["echo before"]["trustStatus"] == "trusted"
    assert after["echo after-ok"]["trustStatus"] == "trusted"
    assert after["echo after-ok"]["key"] == f"{home / 'hooks.json'}:pre_tool_use:1:0"
    assert after["echo after-new"]["trustStatus"] == "untrusted"
    assert after[ug_cmd]["trustStatus"] == "trusted"
    assert after[ug_cmd]["key"] == f"{home / 'hooks.json'}:pre_tool_use:3:0"
    assert set(read_config()[0]["hooks"]["state"]) == {
        f"{home / 'hooks.json'}:pre_tool_use:0:0",
        f"{home / 'hooks.json'}:pre_tool_use:1:0",
        f"{home / 'hooks.json'}:pre_tool_use:3:0",
    }


def test_rekey_write_failure_keeps_hooks_json_and_config_consistent(home, monkeypatch):
    ug_group = desktop._user_group(None)
    after_group = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo after"}]}
    _, list_hooks, _ = _setup_positional_home(
        home, monkeypatch, [ug_group, after_group], fail_writes=True
    )
    initial = {hook["command"]: hook for hook in list_hooks()}
    ug_cmd = ug_group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
    _set_hook_state(
        home,
        {
            initial[ug_cmd]["key"]: {"trusted_hash": initial[ug_cmd]["currentHash"]},
            initial["echo after"]["key"]: {"trusted_hash": initial["echo after"]["currentHash"]},
        },
    )
    hooks_before = (home / "hooks.json").read_bytes()
    config_before = (home / "config.toml").read_bytes()

    result = CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "off"])
    assert result.exit_code == 1
    output = " ".join(result.output.split())
    assert "Smart Routing is off" in output
    assert "left its hook in hooks.json" in output
    assert "later hooks" in output
    assert "codex" in output
    assert "ug chatgpt-desktop-smart-routing off" in output
    assert "ug revert" in output

    assert (home / "hooks.json").read_bytes() == hooks_before
    assert (home / "config.toml").read_bytes() == config_before
    assert {h["command"]: h["trustStatus"] for h in list_hooks()}["echo after"] == "trusted"


def test_revert_removes_ug_hook_and_warns_when_codex_cannot_rekey_later_hooks(home, monkeypatch):
    ug_group = desktop._user_group(None)
    after_group = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo after"}]}
    _, list_hooks, _ = _setup_positional_home(
        home, monkeypatch, [ug_group, after_group], fail_writes=True
    )
    initial = {hook["command"]: hook for hook in list_hooks()}
    ug_cmd = ug_group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
    _set_hook_state(
        home,
        {
            initial[ug_cmd]["key"]: {"trusted_hash": initial[ug_cmd]["currentHash"]},
            initial["echo after"]["key"]: {"trusted_hash": initial["echo after"]["currentHash"]},
        },
    )
    config_before = (home / "config.toml").read_bytes()
    warnings = []
    monkeypatch.setattr(desktop, "print_warning_err", warnings.append)

    codex.revert_legacy_shared_config()

    assert json.loads((home / "hooks.json").read_text())["hooks"]["PreToolUse"] == [after_group]
    assert (home / "config.toml").read_bytes() == config_before
    [warning] = warnings
    assert "Removed the Unity Gateway hook" in warning
    assert "untrusted" in warning
    assert "Desktop Settings > Hooks" in warning


def test_revert_without_later_hooks_warns_only_about_ug_approval_cleanup(home, monkeypatch):
    ug_group = desktop._user_group(None)
    _, list_hooks, _ = _setup_positional_home(home, monkeypatch, [ug_group], fail_writes=True)
    [ug_hook] = list_hooks()
    _set_hook_state(home, {ug_hook["key"]: {"trusted_hash": ug_hook["currentHash"]}})
    warnings = []
    monkeypatch.setattr(desktop, "print_warning_err", warnings.append)

    codex.revert_legacy_shared_config()

    assert "PreToolUse" not in json.loads((home / "hooks.json").read_text()).get("hooks", {})
    [warning] = warnings
    assert "Removed the Unity Gateway hook" in warning
    assert "approval state" in warning
    assert "later hooks" not in warning


@pytest.mark.parametrize("lost_write_reply", ["after_apply", "before_apply"])
def test_off_recovers_a_trust_write_whose_reply_was_lost(home, monkeypatch, lost_write_reply):
    ug_group = desktop._user_group(None)
    after_group = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo after"}]}
    _, list_hooks, read_config = _setup_positional_home(
        home, monkeypatch, [ug_group, after_group], lost_write_reply=lost_write_reply
    )
    initial = {hook["command"]: hook for hook in list_hooks()}
    ug_cmd = ug_group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
    _set_hook_state(
        home,
        {
            initial[ug_cmd]["key"]: {"trusted_hash": initial[ug_cmd]["currentHash"]},
            initial["echo after"]["key"]: {"trusted_hash": initial["echo after"]["currentHash"]},
        },
    )
    hooks_before = (home / "hooks.json").read_bytes()
    config_before = (home / "config.toml").read_bytes()

    result = CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "off"])

    after = {hook["command"]: hook for hook in list_hooks()}
    assert after["echo after"]["trustStatus"] == "trusted"
    if lost_write_reply == "after_apply":
        assert result.exit_code == 0, result.output
        assert json.loads((home / "hooks.json").read_text())["hooks"]["PreToolUse"] == [after_group]
        assert read_config()[0]["hooks"]["state"] == {
            f"{home / 'hooks.json'}:pre_tool_use:0:0": {
                "trusted_hash": initial["echo after"]["currentHash"]
            }
        }
    else:
        assert result.exit_code == 1
        assert "left its hook in hooks.json" in " ".join(result.output.split())
        assert (home / "hooks.json").read_bytes() == hooks_before
        assert (home / "config.toml").read_bytes() == config_before


@pytest.mark.parametrize("already_absent", [True, False])
def test_native_approval_forget_removes_only_ug_trust(home, monkeypatch, already_absent):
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
        "key": "ug-installed",
        "currentHash": "digest",
        "trustStatus": "trusted",
    }
    calls = []

    def request(method, params):
        calls.append((method, params))
        if method == "hooks/list":
            item = {**hook, "trustStatus": "untrusted" if len(calls) > 2 else "trusted"}
            return {"data": [{"hooks": [item]}]}
        if method == "config/read":
            return {
                "layers": [
                    {
                        "name": {"type": "user", "file": str(home / "config.toml")},
                        "version": "current-version",
                        "config": {
                            "hooks": {
                                "state": {
                                    **(
                                        {}
                                        if already_absent
                                        else {"ug-installed": {"trusted_hash": "digest"}}
                                    ),
                                    "unrelated": {"trusted_hash": "keep"},
                                }
                            }
                        },
                    }
                ]
            }
        return {"status": "ok"}

    monkeypatch.setattr(approval, "_native_client", lambda _: nullcontext(request))
    approval.forget(path, "spawn_agent", "ug-hook")
    assert calls[1][0] == "config/read"
    if already_absent:
        assert len(calls) == 2
        return
    assert calls[2][0] == "config/value/write"
    assert calls[2][1] == {
        "keyPath": "hooks.state",
        "value": {"unrelated": {"trusted_hash": "keep"}},
        "mergeStrategy": "replace",
        "filePath": str(home / "config.toml"),
        "expectedVersion": "current-version",
    }


def _ug_and_later_trusted_hook_home(home, monkeypatch, **client_options):
    ug_group = desktop._user_group(None)
    after_group = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo after"}]}
    request, list_hooks, read_config = _setup_positional_home(
        home, monkeypatch, [ug_group, after_group], **client_options
    )
    initial = {hook["command"]: hook for hook in list_hooks()}
    ug_cmd = ug_group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
    _set_hook_state(
        home,
        {
            initial[ug_cmd]["key"]: {"trusted_hash": initial[ug_cmd]["currentHash"]},
            initial["echo after"]["key"]: {"trusted_hash": initial["echo after"]["currentHash"]},
        },
    )
    return request


@pytest.mark.parametrize(
    "lost_write_reply", ["after_apply_then_unreadable", "after_apply_then_changed"]
)
def test_unconfirmed_trust_write_asks_to_recheck_desktop_settings(
    home, monkeypatch, lost_write_reply
):
    _ug_and_later_trusted_hook_home(home, monkeypatch, lost_write_reply=lost_write_reply)
    hooks_before = (home / "hooks.json").read_bytes()

    with pytest.raises(approval.HookTrustStateUnknownError, match="Desktop Settings > Hooks"):
        desktop.remove_user_hook()

    assert (home / "hooks.json").read_bytes() == hooks_before


@pytest.mark.parametrize(
    "lost_write_reply", ["after_apply_then_unreadable", "after_apply_then_changed"]
)
def test_revert_removes_ug_hook_when_codex_trust_state_is_unknown(
    home, monkeypatch, lost_write_reply
):
    _ug_and_later_trusted_hook_home(home, monkeypatch, lost_write_reply=lost_write_reply)
    after_group = json.loads((home / "hooks.json").read_text())["hooks"]["PreToolUse"][1]
    warnings = []
    monkeypatch.setattr(desktop, "print_warning_err", warnings.append)

    codex.revert_legacy_shared_config()

    assert json.loads((home / "hooks.json").read_text())["hooks"]["PreToolUse"] == [after_group]
    [warning] = warnings
    assert "different hook" in warning
    assert "Desktop Settings > Hooks" in warning


def test_applied_trust_write_with_a_non_object_reply_is_recovered(home, monkeypatch):
    request = _ug_and_later_trusted_hook_home(home, monkeypatch)
    _, list_hooks, read_config = _positional_codex_client(home)
    after_command = "echo after"
    after_hash = {hook["command"]: hook for hook in list_hooks()}[after_command]["currentHash"]

    def reply_with_a_list(method, params):
        reply = request(method, params)
        return [] if method == "config/value/write" else reply

    monkeypatch.setattr(approval, "_native_client", lambda _: nullcontext(reply_with_a_list))

    assert desktop.remove_user_hook()

    groups = json.loads((home / "hooks.json").read_text())["hooks"]["PreToolUse"]
    assert [group["hooks"][0]["command"] for group in groups] == [after_command]
    assert read_config()[0]["hooks"]["state"] == {
        f"{home / 'hooks.json'}:pre_tool_use:0:0": {"trusted_hash": after_hash}
    }
    [after] = list_hooks()
    assert (after["trustStatus"], after["enabled"]) == ("trusted", True)


def test_switch_to_managed_routing_reports_the_kept_personal_hook(home, monkeypatch):
    _ug_and_later_trusted_hook_home(home, monkeypatch, fail_writes=True)
    monkeypatch.setattr(desktop, "_repair_missing_desktop_catalog", lambda *_: None)
    monkeypatch.setattr(desktop, "_configuration", lambda *_: ({}, None, True))
    monkeypatch.setattr(codex_admin, "available", lambda: True)
    hooks_before = (home / "hooks.json").read_bytes()

    with pytest.raises(RuntimeError) as raised:
        desktop.configure(opt_in=True)

    message = str(raised.value)
    assert "Smart Routing is off" not in message
    assert "managed routing hooks" in message
    assert "ug configure --agents codex" in message
    assert (home / "hooks.json").read_bytes() == hooks_before


def test_off_removes_ug_hook_when_reconcile_fails_without_shifting(home, monkeypatch):
    before_group = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo before"}]}
    ug_group = desktop._user_group(None)
    _, list_hooks, _ = _setup_positional_home(
        home, monkeypatch, [before_group, ug_group], fail_writes=True
    )
    initial = {hook["command"]: hook for hook in list_hooks()}
    ug_cmd = ug_group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
    _set_hook_state(
        home,
        {
            initial["echo before"]["key"]: {"trusted_hash": initial["echo before"]["currentHash"]},
            initial[ug_cmd]["key"]: {"trusted_hash": initial[ug_cmd]["currentHash"]},
        },
    )

    with pytest.raises(RuntimeError, match="Could not clear Codex Desktop hook approval state"):
        desktop.remove_user_hook()

    assert json.loads((home / "hooks.json").read_text())["hooks"]["PreToolUse"] == [before_group]
    assert {h["command"]: h["trustStatus"] for h in list_hooks()} == {"echo before": "trusted"}


def test_verify_failure_after_writes_warns_to_check_desktop_settings(home, monkeypatch):
    ug_group = desktop._user_group(None)
    after_group = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo after"}]}
    _, list_hooks, read_config = _setup_positional_home(
        home, monkeypatch, [ug_group, after_group], fail_verify_list=True
    )
    initial = {hook["command"]: hook for hook in list_hooks()}
    ug_cmd = ug_group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
    _set_hook_state(
        home,
        {
            initial[ug_cmd]["key"]: {"trusted_hash": initial[ug_cmd]["currentHash"]},
            initial["echo after"]["key"]: {"trusted_hash": initial["echo after"]["currentHash"]},
        },
    )

    warnings = []
    monkeypatch.setattr(approval, "print_warning_err", warnings.append)

    assert desktop.remove_user_hook()

    [warning] = warnings
    assert "Desktop Settings > Hooks" in warning
    assert "could not remove" not in warning.lower()
    assert json.loads((home / "hooks.json").read_text())["hooks"]["PreToolUse"] == [after_group]
    assert read_config()[0]["hooks"]["state"] == {
        f"{home / 'hooks.json'}:pre_tool_use:0:0": {
            "trusted_hash": initial["echo after"]["currentHash"]
        }
    }


def test_hooks_json_write_failure_rolls_back_rekeyed_state(home, monkeypatch):
    ug_group = desktop._user_group(None)
    after_group = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo after"}]}
    _, list_hooks, read_config = _setup_positional_home(home, monkeypatch, [ug_group, after_group])
    initial = {hook["command"]: hook for hook in list_hooks()}
    ug_cmd = ug_group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
    original_state = {
        initial[ug_cmd]["key"]: {"trusted_hash": initial[ug_cmd]["currentHash"]},
        initial["echo after"]["key"]: {"trusted_hash": initial["echo after"]["currentHash"]},
    }
    _set_hook_state(home, original_state)
    hooks_before = (home / "hooks.json").read_bytes()

    def fail_write(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(config_io, "atomic_write_json", fail_write)
    with pytest.raises(OSError, match="disk full"):
        desktop.remove_user_hook()

    assert (home / "hooks.json").read_bytes() == hooks_before
    assert read_config()[0]["hooks"]["state"] == original_state
    assert {h["command"]: h["trustStatus"] for h in list_hooks()}["echo after"] == "trusted"


def test_hooks_json_write_failure_with_failed_rollback_raises_guidance(home, monkeypatch):
    ug_group = desktop._user_group(None)
    after_group = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo after"}]}
    _, list_hooks, _ = _setup_positional_home(home, monkeypatch, [ug_group, after_group])
    initial = {hook["command"]: hook for hook in list_hooks()}
    ug_cmd = ug_group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
    _set_hook_state(
        home,
        {
            initial[ug_cmd]["key"]: {"trusted_hash": initial[ug_cmd]["currentHash"]},
            initial["echo after"]["key"]: {
                "trusted_hash": initial["echo after"]["currentHash"],
                "enabled": False,
            },
        },
    )

    def fail_write_after_concurrent_config_edit(*args, **kwargs):
        config_path = home / "config.toml"
        config_path.write_text(config_path.read_text() + "\n# Desktop concurrent edit\n")
        raise OSError("disk full")

    monkeypatch.setattr(config_io, "atomic_write_json", fail_write_after_concurrent_config_edit)
    with pytest.raises(RuntimeError) as raised:
        desktop.remove_user_hook()

    message = str(raised.value)
    assert "Desktop Settings > Hooks" in message
    assert "different hook" in message
    assert isinstance(raised.value.__cause__, OSError)
    assert "disk full" in str(raised.value.__cause__)


def test_interrupted_hooks_write_with_failed_rollback_keeps_the_interrupt(home, monkeypatch):
    ug_group = desktop._user_group(None)
    after_group = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo after"}]}
    _, list_hooks, _ = _setup_positional_home(home, monkeypatch, [ug_group, after_group])
    initial = {hook["command"]: hook for hook in list_hooks()}
    ug_cmd = ug_group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
    _set_hook_state(
        home,
        {
            initial[ug_cmd]["key"]: {"trusted_hash": initial[ug_cmd]["currentHash"]},
            initial["echo after"]["key"]: {"trusted_hash": initial["echo after"]["currentHash"]},
        },
    )

    def interrupt_after_concurrent_config_edit(*args, **kwargs):
        config_path = home / "config.toml"
        config_path.write_text(config_path.read_text() + "\n# Desktop concurrent edit\n")
        raise KeyboardInterrupt

    warnings = []
    monkeypatch.setattr(approval, "print_warning_err", warnings.append)
    monkeypatch.setattr(config_io, "atomic_write_json", interrupt_after_concurrent_config_edit)
    with pytest.raises(KeyboardInterrupt):
        desktop.remove_user_hook()

    [warning] = warnings
    assert "different hook" in warning


def test_off_rekeys_later_user_hook_even_when_ug_trust_record_absent(home, monkeypatch):
    ug_group = desktop._user_group(None)
    after_group = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo after"}]}
    _, list_hooks, read_config = _setup_positional_home(home, monkeypatch, [ug_group, after_group])
    initial = {hook["command"]: hook for hook in list_hooks()}
    _set_hook_state(
        home,
        {
            initial["echo after"]["key"]: {"trusted_hash": initial["echo after"]["currentHash"]},
        },
    )

    result = CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "off"])
    assert result.exit_code == 0, result.output

    after = {hook["command"]: hook for hook in list_hooks()}
    assert after["echo after"]["trustStatus"] == "trusted"
    assert after["echo after"]["key"] == f"{home / 'hooks.json'}:pre_tool_use:0:0"
    assert read_config()[0]["hooks"]["state"] == {
        f"{home / 'hooks.json'}:pre_tool_use:0:0": {
            "trusted_hash": initial["echo after"]["currentHash"]
        }
    }


def _drop_write_reply_version(request):
    def without_version(method, params):
        reply = request(method, params)
        if method == "config/value/write" and isinstance(reply, dict):
            return {key: value for key, value in reply.items() if key != "version"}
        return reply

    return without_version


def test_rollback_without_write_version_rereads_it_before_restoring(home, monkeypatch):
    ug_group = desktop._user_group(None)
    after_group = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo after"}]}
    request, list_hooks, read_config = _setup_positional_home(
        home, monkeypatch, [ug_group, after_group]
    )
    monkeypatch.setattr(
        approval, "_native_client", lambda _: nullcontext(_drop_write_reply_version(request))
    )
    initial = {hook["command"]: hook for hook in list_hooks()}
    ug_cmd = ug_group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
    original_state = {
        initial[ug_cmd]["key"]: {"trusted_hash": initial[ug_cmd]["currentHash"]},
        initial["echo after"]["key"]: {"trusted_hash": initial["echo after"]["currentHash"]},
    }
    _set_hook_state(home, original_state)

    def fail_write(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(config_io, "atomic_write_json", fail_write)
    with pytest.raises(OSError, match="disk full"):
        desktop.remove_user_hook()

    assert read_config()[0]["hooks"]["state"] == original_state


def test_rollback_without_write_version_refuses_after_concurrent_trust_edit(home, monkeypatch):
    ug_group = desktop._user_group(None)
    after_group = {"matcher": "Read", "hooks": [{"type": "command", "command": "echo after"}]}
    request, list_hooks, read_config = _setup_positional_home(
        home, monkeypatch, [ug_group, after_group]
    )
    monkeypatch.setattr(
        approval, "_native_client", lambda _: nullcontext(_drop_write_reply_version(request))
    )
    initial = {hook["command"]: hook for hook in list_hooks()}
    ug_cmd = ug_group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
    _set_hook_state(
        home,
        {
            initial[ug_cmd]["key"]: {"trusted_hash": initial[ug_cmd]["currentHash"]},
            initial["echo after"]["key"]: {"trusted_hash": initial["echo after"]["currentHash"]},
        },
    )
    concurrent = {"/other/hooks.json:pre_tool_use:0:0": {"trusted_hash": "sha256:concurrent"}}

    def fail_write_after_concurrent_trust_edit(*args, **kwargs):
        state = read_config()[0]["hooks"]["state"]
        _set_hook_state(home, {**state, **concurrent})
        raise OSError("disk full")

    monkeypatch.setattr(config_io, "atomic_write_json", fail_write_after_concurrent_trust_edit)
    with pytest.raises(RuntimeError, match="different hook") as raised:
        desktop.remove_user_hook()

    assert isinstance(raised.value.__cause__, OSError)
    assert concurrent.items() <= read_config()[0]["hooks"]["state"].items()


def test_unrecognized_native_hook_key_fails_closed(home, monkeypatch):
    request = _ug_and_later_trusted_hook_home(home, monkeypatch)

    def rename_keys(method, params):
        reply = request(method, params)
        if method == "hooks/list":
            for entry in reply["data"]:
                for hook in entry["hooks"]:
                    hook["key"] = hook["key"].upper()
        return reply

    monkeypatch.setattr(approval, "_native_client", lambda _: nullcontext(rename_keys))
    hooks_before = (home / "hooks.json").read_bytes()
    config_before = (home / "config.toml").read_bytes()

    with pytest.raises(RuntimeError, match="left its hook in hooks.json"):
        desktop.remove_user_hook()

    assert (home / "hooks.json").read_bytes() == hooks_before
    assert (home / "config.toml").read_bytes() == config_before


def test_obsolete_hook_key_requires_ug_group_index():
    prefix = "/home/u/.codex/hooks.json:pre_tool_use:"
    user_copy = {"key": f"{prefix}0:0", "matcher": "^spawn_agent$", "command": "ug-hook"}
    # Codex lists only the user's same-command copy, not UG's group at index 1.
    with pytest.raises(RuntimeError, match="exactly one obsolete UG handler"):
        approval._obsolete_hook_keys([user_copy], [(1, "^spawn_agent$", "ug-hook")])

    ug_hook = {**user_copy, "key": f"{prefix}1:0"}
    matched = approval._obsolete_hook_keys([user_copy, ug_hook], [(1, "^spawn_agent$", "ug-hook")])
    assert matched == {(1, "^spawn_agent$", "ug-hook"): f"{prefix}1:0"}


@pytest.fixture
def integrated_desktop(home, personal, gateway, monkeypatch, request):
    from tests.test_codex_desktop_controls import ROOT, start
    from ucode.agents.desktop import codex_app_server

    if getattr(request, "param", None) == "catalog":
        catalog = home / "native-catalog.json"
        config_io.atomic_write_json(catalog, _catalog())
        doc = tomllib.loads((home / "config.toml").read_text())
        doc["model_catalog_json"] = str(catalog)
        config_io.write_toml_file(home / "config.toml", doc)
    desktop.configure(opt_in=True)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    state = desktop._desktop_state()
    policy = managed_config.load_managed_state(state["workspace"]) or {}
    settings, models, _ = desktop._configuration(state, policy)
    root = home.parent / "integrated-controls"
    root.mkdir(mode=0o700)
    controller = codex_app_server.DesktopControls(root, state, policy, settings, models)
    monkeypatch.setattr(controller, "validate", Mock(return_value={"routing_disabled": False}))
    asyncio.run(start(controller, home.parent))
    monkeypatch.setenv(codex_app_server.SESSION_ROOT_ENV, str(root))
    payload = _payload(home)
    payload["session_id"] = ROOT
    transcript = Path(payload["transcript_path"])
    record = json.loads(transcript.read_text())
    record["payload"].update(
        id=ROOT,
        cwd=payload["cwd"],
        timestamp=datetime.fromtimestamp(time.time() + 5, UTC).isoformat(),
    )
    transcript.write_text(json.dumps(record) + "\n")
    return controller, payload


def test_integrated_owned_root_routes_after_benign_native_config_write(
    home, integrated_desktop, monkeypatch, capsys, gateway
):
    from ucode.agents.desktop import codex_app_server

    controller, payload = integrated_desktop
    native = home / "config.toml"
    doc = tomllib.loads(native.read_text())
    doc.update(notify=["native-notification"], mcp_servers={"native": {"command": "native-tool"}})
    config_io.write_toml_file(native, doc)
    os.utime(native, (time.time() + 10, time.time() + 10))
    before = native.read_bytes()
    controls = codex_app_server.thread_controls(controller.root, payload["session_id"])
    snapshot = controls.read_bytes()
    updated = _run(payload, monkeypatch, capsys)
    assert updated is not None
    assert updated["model"] == MODEL
    assert updated["task_name"] == "worker__sr_on"
    assert native.read_bytes() == before
    assert controls.read_bytes() == snapshot
    assert "model" not in payload["tool_input"]
    assert gateway


def _rewrite_native_after_start(home, payload, change):
    path = home / "config.toml"
    doc = tomllib.loads(path.read_text())
    doc.update(change)
    config_io.write_toml_file(path, doc)
    record = json.loads(Path(payload["transcript_path"]).read_text())
    after_start = datetime.fromisoformat(record["payload"]["timestamp"]).timestamp() + 1
    os.utime(path, (after_start, after_start))
    return path


@pytest.mark.parametrize(
    "change",
    [
        {"model_provider": "foreign"},
        {"model_providers": {"Databricks": {"base_url": "https://foreign.example.com"}}},
        {"profile": "foreign"},
        {"profiles": {"foreign": {"model_provider": "foreign"}}},
        {"hooks": {"PreToolUse": []}},
        {"model_catalog_json": "/private/changed-catalog.json"},
        {"responses_api_metadata": {"smart_router_state": "off"}},
        {"features": {"hooks": False}},
        {"allow_managed_hooks_only": True},
        {"permissions": {"network": {"enabled": True}}},
        {"approval_policy": "never"},
        {"sandbox_mode": "danger-full-access"},
        {"sandbox_workspace_write": {"network_access": True}},
    ],
)
def test_integrated_proof_never_exempts_critical_configuration_changes(
    home, integrated_desktop, change, monkeypatch, capsys, gateway
):
    controller, payload = integrated_desktop
    before = {path: path.read_bytes() for path in controller.root.rglob("*") if path.is_file()}
    native = _rewrite_native_after_start(home, payload, change)
    native_before = native.read_bytes()
    assert _run(payload, monkeypatch, capsys) is None
    assert not gateway
    assert native.read_bytes() == native_before
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize("change", ["state", "policy"])
def test_integrated_proof_still_binds_full_saved_state_and_managed_policy(
    home, integrated_desktop, change, monkeypatch, capsys, gateway
):
    _, payload = integrated_desktop
    _rewrite_native_after_start(home, payload, {"notify": ["native-notification"]})
    if change == "state":
        state.save_state({**state.load_state(), "profile": "different-profile"})
    else:
        _publish(False)
    assert _run(payload, monkeypatch, capsys) is None
    assert not gateway


@pytest.mark.parametrize(
    "failure",
    [
        "missing-proof",
        "malformed-proof",
        "oversized-proof",
        "extra-proof-key",
        "wrong-version",
        "invalid-models",
        "wrong-proof-cwd",
        "wrong-digest",
        "copied-proof",
        "unknown-root",
        "wrong-payload-cwd",
        "wrong-transcript-cwd",
        "wrong-transcript-id",
        "foreign-provider",
        "foreign-originator",
        "project-override",
        "root-map-chain",
        "proof-directory",
    ],
)
def test_integrated_config_mtime_exemption_requires_exact_private_binding(
    home, integrated_desktop, failure, monkeypatch, capsys, gateway
):
    from tests.test_codex_desktop_controls import OTHER, start
    from ucode.agents.desktop import codex_app_server
    from ucode.smart_routing import session_env

    controller, payload = integrated_desktop
    native = _rewrite_native_after_start(home, payload, {"notify": ["native-notification"]})
    controls = codex_app_server.thread_controls(controller.root, payload["session_id"])
    proof = controls.with_name(desktop.BINDING_PROOF_FILE)
    doc = json.loads(proof.read_text())
    transcript = Path(payload["transcript_path"])
    record = json.loads(transcript.read_text())
    if failure == "missing-proof":
        proof.unlink()
    elif failure == "malformed-proof":
        config_io.atomic_write_text(proof, "private-invalid-json")
    elif failure == "oversized-proof":
        config_io.atomic_write_text(proof, "x" * (1_048_576 + 1))
    elif failure == "extra-proof-key":
        config_io.atomic_write_json(proof, {**doc, "private-arbitrary-key": "private-value"})
    elif failure == "wrong-version":
        config_io.atomic_write_json(proof, {**doc, "version": 2})
    elif failure == "invalid-models":
        config_io.atomic_write_json(proof, {**doc, "models": ["private model\n"]})
    elif failure == "wrong-proof-cwd":
        config_io.atomic_write_json(proof, {**doc, "cwd": str(home)})
    elif failure == "wrong-digest":
        config_io.atomic_write_json(proof, {**doc, "digest": "0" * 64})
    elif failure == "copied-proof":
        asyncio.run(start(controller, home.parent, OTHER))
        target = codex_app_server.thread_controls(controller.root, OTHER).with_name(
            desktop.BINDING_PROOF_FILE
        )
        config_io.atomic_write_text(target, proof.read_text())
        payload["session_id"] = OTHER
        record["payload"]["id"] = OTHER
    elif failure == "unknown-root":
        target = codex_app_server.thread_controls(controller.root, OTHER)
        target.parent.mkdir(mode=0o700)
        session_env.start_session(env={}, directory=target.parent)
        payload["session_id"] = OTHER
        record["payload"]["id"] = OTHER
    elif failure == "wrong-payload-cwd":
        payload["cwd"] = str(home)
    elif failure == "wrong-transcript-cwd":
        record["payload"]["cwd"] = str(home)
    elif failure == "wrong-transcript-id":
        record["payload"]["id"] = OTHER
    elif failure == "foreign-provider":
        record["payload"]["model_provider"] = "foreign"
    elif failure == "foreign-originator":
        record["payload"]["originator"] = "codex_cli_rs"
    elif failure == "project-override":
        project = home.parent / "workspace"
        project.mkdir()
        config_io.write_toml_file(project / ".codex/config.toml", {"model_provider": "foreign"})
        payload["cwd"] = str(project)
        record["payload"]["cwd"] = str(project)
    elif failure == "root-map-chain":
        config_io.atomic_write_json(controls.with_name("root.json"), {"root": OTHER})
        target = codex_app_server.thread_controls(controller.root, OTHER)
        target.parent.mkdir(mode=0o700)
        session_env.start_session(env={}, directory=target.parent)
        config_io.atomic_write_json(target.with_name("root.json"), {"root": payload["session_id"]})
    else:
        proof.unlink()
        proof.mkdir()
    transcript.write_text(json.dumps(record) + "\n")
    before = native.read_bytes()
    stream = io.StringIO()
    assert (
        _run(payload, monkeypatch, capsys, diagnostics=desktop.AdapterDiagnostics(stream)) is None
    )
    assert not gateway
    assert native.read_bytes() == before
    expected = {
        "missing-proof": ("other", "proof"),
        "malformed-proof": ("proof_json", "proof"),
        "oversized-proof": ("proof_size", "proof"),
        "extra-proof-key": ("proof_schema", "proof"),
        "wrong-version": ("proof_schema", "proof"),
        "invalid-models": ("proof_schema", "proof"),
        "wrong-proof-cwd": ("cwd_changed", None),
        "wrong-digest": ("digest_mismatch", None),
        "copied-proof": ("digest_mismatch", None),
        "unknown-root": ("other", "proof"),
        "wrong-payload-cwd": ("cwd_changed", None),
        "project-override": ("project_override", None),
        "root-map-chain": ("parent_chain", "parent"),
        "proof-directory": ("path_type", "proof"),
    }
    if failure in expected:
        reason, target = expected[failure]
        assert any(
            row.get("binding_reason") == reason and row.get("binding_target") == target
            for row in _hook_records(stream)
        )
    assert str(home) not in stream.getvalue()


@pytest.mark.parametrize("changed_path", ["hooks", "system", "managed", "policy"])
def test_integrated_proof_never_exempts_other_post_start_file_changes(
    home, integrated_desktop, changed_path, monkeypatch, capsys, gateway
):
    _, payload = integrated_desktop
    native = _rewrite_native_after_start(home, payload, {"notify": ["native-notification"]})
    if changed_path == "hooks":
        path = home / "hooks.json"
    elif changed_path == "system":
        path = home.parent / "system.toml"
        path.write_text("")
        monkeypatch.setattr(codex, "codex_system_config_path", lambda: path)
    elif changed_path == "managed":
        path = home.parent / "managed.toml"
        path.write_text("")
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: path)
    else:
        path = codex_admin.policy_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    changed_at = native.stat().st_mtime + 1
    os.utime(path, (changed_at, changed_at))
    assert _run(payload, monkeypatch, capsys) is None
    assert not gateway


@pytest.mark.parametrize("integrated", [False, True])
def test_config_write_during_route_uses_semantics_only_with_verified_integration(
    home, personal, integrated_desktop, integrated, gateway, monkeypatch, capsys
):
    from ucode.agents.desktop import codex_app_server

    _, payload = integrated_desktop
    if not integrated:
        monkeypatch.delenv(codex_app_server.SESSION_ROOT_ENV)
    select = routing.select_route

    def select_after_native_write(*args, **kwargs):
        _rewrite_native_after_start(home, payload, {"notify": ["native-notification"]})
        return select(*args, **kwargs)

    monkeypatch.setattr(routing, "select_route", select_after_native_write)
    updated = _run(payload, monkeypatch, capsys)
    if integrated:
        assert updated["model"] == MODEL
        assert updated["task_name"] == "worker__sr_on"
    else:
        assert updated is None
    assert gateway


@pytest.mark.parametrize("explicit", [False, True])
def test_integrated_off_and_explicit_children_after_benign_write_do_not_authenticate(
    home, integrated_desktop, explicit, monkeypatch, capsys, gateway
):
    from ucode.agents.desktop import codex_app_server
    from ucode.smart_routing import session_env

    controller, payload = integrated_desktop
    controls = codex_app_server.thread_controls(controller.root, payload["session_id"])
    if explicit:
        payload["tool_input"]["model"] = "parent-selected-model"
    else:
        session_env.disable_session_routing(env={SESSION_ENV_VAR: str(controls)})
    _rewrite_native_after_start(
        home, payload, {"mcp_servers": {"native": {"command": "native-tool"}}}
    )
    native_before = (home / "config.toml").read_bytes()
    read_controls = Mock(wraps=desktop.effective_environment)
    monkeypatch.setattr(desktop, "effective_environment", read_controls)
    stream = io.StringIO()
    recorder = desktop.AdapterDiagnostics(stream)
    updated = _run(payload, monkeypatch, capsys, diagnostics=recorder)
    assert updated["task_name"] == ("worker__sr_on" if explicit else "worker__sr_off")
    assert updated.get("model") == ("parent-selected-model" if explicit else None)
    read_controls.assert_called_once()
    assert not gateway
    assert (home / "config.toml").read_bytes() == native_before
    assert any(
        row.get("stage") == "preflight"
        and row.get("hook_reason") == ("explicit_model" if explicit else "disabled")
        for row in _hook_records(stream)
    )


def test_unwrapped_desktop_keeps_stale_user_config_rejection(
    home, integrated_desktop, monkeypatch, capsys, gateway
):
    from ucode.agents.desktop import codex_app_server

    _, payload = integrated_desktop
    monkeypatch.delenv(codex_app_server.SESSION_ROOT_ENV)
    _rewrite_native_after_start(home, payload, {"notify": ["native-notification"]})
    assert _run(payload, monkeypatch, capsys) is None
    assert not gateway


@pytest.mark.parametrize(
    "failure", ["proof-removed", "critical-config", "model-inventory", "policy", "state"]
)
def test_integrated_route_rechecks_critical_binding_after_selection(
    home, integrated_desktop, failure, gateway, monkeypatch, capsys
):
    from ucode.agents.desktop import codex_app_server

    controller, payload = integrated_desktop
    select = routing.select_route

    def change_during_selection(*args, **kwargs):
        if failure == "proof-removed":
            controls = codex_app_server.thread_controls(controller.root, payload["session_id"])
            controls.with_name(desktop.BINDING_PROOF_FILE).unlink()
        elif failure == "critical-config":
            _rewrite_native_after_start(home, payload, {"sandbox_mode": "danger-full-access"})
        elif failure == "model-inventory":
            state.save_state({**state.load_state(), "codex_models": ["different-model"]})
        elif failure == "policy":
            _publish(False)
        else:
            state.save_state({**state.load_state(), "profile": "different-profile"})
        return select(*args, **kwargs)

    monkeypatch.setattr(routing, "select_route", change_during_selection)
    updated = _run(payload, monkeypatch, capsys)
    assert updated is None or "model" not in updated
    assert gateway


@pytest.mark.parametrize("integrated_desktop", ["catalog"], indirect=True)
@pytest.mark.parametrize("change_during_route", [False, True])
def test_integrated_binding_retains_catalog_inventory_validation(
    home, integrated_desktop, change_during_route, gateway, monkeypatch, capsys
):
    controller, payload = integrated_desktop
    catalog = Path(controller.settings["model_catalog_json"])
    select = routing.select_route

    def change_inventory():
        config_io.atomic_write_json(catalog, {"models": []})

    def select_then_change_inventory(*args, **kwargs):
        change_inventory()
        return select(*args, **kwargs)

    if change_during_route:
        monkeypatch.setattr(routing, "select_route", select_then_change_inventory)
    else:
        change_inventory()
    _rewrite_native_after_start(home, payload, {"notify": ["native-notification"]})
    updated = _run(payload, monkeypatch, capsys)
    assert updated is None or "model" not in updated
    assert bool(gateway) is change_during_route


def _hook_records(stream):
    return [
        json.loads(line.removeprefix("UG_CODEX_DESKTOP_ADAPTER "))
        for line in stream.getvalue().splitlines()
    ]


def test_hook_stages_preserve_routed_output_and_never_include_request_material(
    home, personal, gateway, monkeypatch, capsys
):
    desktop.configure(opt_in=True)
    payload = _payload(home)
    secret = "private-hook-stage-sentinel"
    payload["tool_input"]["message"] = secret
    stream = io.StringIO()
    updated = _run(payload, monkeypatch, capsys, diagnostics=desktop.AdapterDiagnostics(stream))
    assert updated == {**payload["tool_input"], "model": MODEL}
    rows = _hook_records(stream)
    assert all(row["event"] == "spawn_hook" for row in rows)
    assert {row["stage"] for row in rows} >= {
        "entry",
        "payload",
        "preflight",
        "selection",
        "return",
    }
    assert rows[-1]["hook_reason"] == "accepted" and rows[-1]["success"] is True
    for private in (secret, MODEL, WS, str(home), "session", "transcript_path", "tool_input"):
        assert private not in stream.getvalue()
    assert gateway
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "failure,reason",
    [
        ("payload", "invalid_payload"),
        ("transcript", "invalid_transcript"),
        ("project", "project_override"),
        ("explicit", "explicit_model"),
        ("disabled", "disabled"),
        ("workspace", "state_changed"),
        ("managed", "managed_scope"),
        ("tool", "unsupported_tool"),
        ("auth", "missing_auth"),
        ("candidates", "missing_candidates"),
        ("decision", "no_decision"),
    ],
)
def test_existing_hook_guard_exits_emit_fixed_reasons(
    home, personal, gateway, monkeypatch, capsys, failure, reason
):
    if failure != "disabled":
        desktop.configure(opt_in=True)
    payload = _payload(home)
    options = {}
    if failure == "payload":
        payload["hook_event_name"] = "private-invalid-event"
    elif failure == "transcript":
        payload["transcript_path"] = str(home.parent / "private-missing-rollout.jsonl")
    elif failure == "project":
        project = home.parent / "project"
        config_io.write_toml_file(project / ".codex/config.toml", {"model_provider": "foreign"})
        payload["cwd"] = str(project)
    elif failure == "explicit":
        payload["tool_input"]["model"] = "private-explicit-model"
    elif failure == "workspace":
        options["workspace_id"] = "12345"
    elif failure == "managed":
        configuration = desktop._configuration

        def managed_configuration(*args, **kwargs):
            settings, models, _ = configuration(*args, **kwargs)
            return settings, models, True

        monkeypatch.setattr(desktop, "_configuration", managed_configuration)
    elif failure == "tool":
        payload["tool_name"] = "foreignspawn_agent"
    elif failure == "auth":
        monkeypatch.setattr(prompt_route, "router_hook_token_with_deadline", lambda *args: None)
    elif failure == "candidates":
        configuration = desktop._configuration

        def empty_configuration(*args, **kwargs):
            settings, _, managed = configuration(*args, **kwargs)
            return settings, [], managed

        monkeypatch.setattr(desktop, "_configuration", empty_configuration)
        monkeypatch.setattr(desktop, "_discover_models", lambda *args: [])
    elif failure == "decision":
        monkeypatch.setattr(
            desktop.codex_routing, "route_pre_tool_use", lambda *args, **kwargs: None
        )
    stream = io.StringIO()
    assert (
        _run(
            payload, monkeypatch, capsys, diagnostics=desktop.AdapterDiagnostics(stream), **options
        )
        is None
    )
    assert any(
        row.get("hook_reason") == reason and row.get("success") is False
        for row in _hook_records(stream)
    )
    assert "private-" not in stream.getvalue()
    assert str(home) not in stream.getvalue()
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "category",
    [
        "stale_policy",
        "stale_managed",
        "stale_hooks",
        "stale_system",
        "stale_user_config",
        "stale_config",
    ],
)
def test_stale_hook_records_identify_fixed_file_category_without_paths(
    home, personal, monkeypatch, category
):
    desktop.configure(opt_in=True)
    payload = _payload(home)
    transcript = Path(payload["transcript_path"])
    record = json.loads(transcript.read_text())
    if category == "stale_config":
        record["payload"]["timestamp"] = "2100-01-01T00:00:00"
    else:
        record["payload"]["timestamp"] = "2000-01-01T00:00:00Z"
    transcript.write_text(json.dumps(record) + "\n")
    paths = {
        "stale_policy": home.parent / "private-policy.toml",
        "stale_managed": home.parent / "private-managed.toml",
        "stale_hooks": home / "hooks.json",
        "stale_system": home.parent / "private-system.toml",
        "stale_user_config": home / "config.toml",
    }
    monkeypatch.setattr(codex_admin, "policy_path", lambda: paths["stale_policy"])
    monkeypatch.setattr(codex, "codex_managed_config_path", lambda: paths["stale_managed"])
    monkeypatch.setattr(codex, "codex_system_config_path", lambda: paths["stale_system"])
    active = category == "stale_config"
    for reason, path in paths.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text("")
        if reason == category:
            active = True
        stamp = 1_000_000_000 if active else 1
        os.utime(path, (stamp, stamp))
    stream = io.StringIO()
    assert desktop._desktop_spawn(payload, diagnostics=desktop.AdapterDiagnostics(stream)) is False
    rows = _hook_records(stream)
    assert rows[-1]["stage"] == "preflight"
    assert rows[-1]["hook_reason"] == category
    assert str(home) not in stream.getvalue()
    assert "private-" not in stream.getvalue()


@pytest.mark.parametrize("prefill", [0, 60])
def test_managed_desktop_handoff_shares_one_bounded_recorder_and_reads_stdin_once(
    home, gateway, monkeypatch, capsys, prefill
):
    _install_machine_policy(home, monkeypatch, True)
    payload = _payload(home)
    stream = io.StringIO()
    recorder = desktop.AdapterDiagnostics(stream)
    for _ in range(prefill):
        recorder.emit("spawn_hook", stage="entry", hook_reason="other")
    monkeypatch.setattr(
        desktop, "AdapterDiagnostics", Mock(side_effect=AssertionError("recorder reset"))
    )
    updated = _run(payload, monkeypatch, capsys, managed=True, diagnostics=recorder)
    assert updated == {**payload["tool_input"], "model": MODEL}
    rows = _hook_records(stream)
    assert [row["sequence"] for row in rows] == list(range(1, len(rows) + 1))
    assert recorder.count == len(rows) <= 64
    if prefill:
        assert rows[-1] == {"event": "limit", "sequence": 64}
    else:
        assert sum(row.get("stage") == "entry" for row in rows) == 2
        assert any(row.get("stage") == "selection" for row in rows)
    assert gateway


@pytest.mark.parametrize(
    "failure",
    [
        "state_changed",
        "policy_changed",
        "settings_changed",
        "models_changed",
        "managed_scope",
        "budget_expired",
    ],
)
def test_hook_final_guard_tags_do_not_apply_declined_selection(
    home, personal, gateway, monkeypatch, capsys, failure
):
    desktop.configure(opt_in=True)
    payload = _payload(home)
    selected = False
    configuration = desktop._configuration

    def current_configuration(*args, **kwargs):
        settings, models, managed = configuration(*args, **kwargs)
        if selected and failure == "models_changed":
            models = [*models, "different-model"]
        if selected and failure == "managed_scope":
            managed = not managed
        return settings, models, managed

    monkeypatch.setattr(desktop, "_configuration", current_configuration)
    clock = time.monotonic

    def selection(*args, **kwargs):
        nonlocal selected
        selected = True
        if failure == "state_changed":
            state.save_state({**state.load_state(), "profile": "private-changed-profile"})
        elif failure == "policy_changed":
            _publish(False)
        elif failure == "settings_changed":
            _rewrite_native_after_start(home, payload, {"notify": ["private-notify"]})
        elif failure == "budget_expired":
            monkeypatch.setattr(desktop.time, "monotonic", lambda: clock() + 10000)
        return {"hookSpecificOutput": {"updatedInput": {**payload["tool_input"], "model": MODEL}}}

    monkeypatch.setattr(desktop.codex_routing, "route_pre_tool_use", selection)
    stream = io.StringIO()
    assert (
        _run(payload, monkeypatch, capsys, diagnostics=desktop.AdapterDiagnostics(stream)) is None
    )
    assert selected
    assert any(
        row.get("stage") == "selection"
        and row.get("hook_reason") == failure
        and row.get("success") is False
        for row in _hook_records(stream)
    )
    assert "private-" not in stream.getvalue()
    assert str(home) not in stream.getvalue()


@pytest.mark.parametrize("remove_during_selection", [False, True])
def test_binding_failure_hook_tags_leave_root_controls_unchanged(
    integrated_desktop, home, gateway, monkeypatch, capsys, remove_during_selection
):
    from ucode.agents.desktop import codex_app_server

    controller, payload = integrated_desktop
    controls = codex_app_server.thread_controls(controller.root, payload["session_id"])
    proof = controls.with_name(desktop.BINDING_PROOF_FILE)
    before = controls.read_bytes()
    if remove_during_selection:
        select = routing.select_route

        def remove_then_select(*args, **kwargs):
            proof.unlink()
            return select(*args, **kwargs)

        monkeypatch.setattr(routing, "select_route", remove_then_select)
    else:
        proof.unlink()
    stream = io.StringIO()
    assert (
        _run(payload, monkeypatch, capsys, diagnostics=desktop.AdapterDiagnostics(stream)) is None
    )
    rows = _hook_records(stream)
    assert any(
        row.get("hook_reason") == "invalid_binding" and row.get("success") is False for row in rows
    )
    assert bool(gateway) is remove_during_selection
    assert controls.read_bytes() == before
    assert str(home) not in stream.getvalue()


@pytest.mark.parametrize("invalid", ["payload", "transcript"])
def test_managed_hook_payload_failure_reads_one_bounded_input_and_keeps_output_empty(
    home, personal, monkeypatch, capsys, invalid
):
    class CountedInput(io.BytesIO):
        reads = 0

        def read(self, size=-1):
            self.reads += 1
            return super().read(size)

    payload = _payload(home)
    payload["transcript_path"] = str(home.parent / "private-transcript.jsonl")
    raw = b"private-invalid-json" if invalid == "payload" else json.dumps(payload).encode()
    source = CountedInput(raw)
    monkeypatch.setattr(codex_admin.sys, "stdin", io.TextIOWrapper(source))
    monkeypatch.setattr(codex_admin.sys, "argv", ["codex_admin", "route-subagent", "/private/cli"])
    monkeypatch.delenv(codex_admin.LAUNCH_ENV, raising=False)
    monkeypatch.delenv(SESSION_ENV_VAR, raising=False)
    protected = Mock(side_effect=AssertionError("CLI guard must not run after payload failure"))
    monkeypatch.setattr(codex_admin, "_protected_cli", protected)
    stream = io.StringIO()
    codex_admin.main(diagnostics=desktop.AdapterDiagnostics(stream))
    assert source.reads == 1
    protected.assert_not_called()
    assert _hook_records(stream)[-1]["hook_reason"] == (
        "invalid_payload" if invalid == "payload" else "invalid_transcript"
    )
    assert "private-" not in stream.getvalue()
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize(
    "failure,reason,target",
    [
        ("root-path", "root_path", "root"),
        ("root-type", "path_type", "root"),
        ("thread-type", "path_type", "thread"),
        ("thread-id", "thread_id", None),
        ("parent-size", "parent_size", "parent"),
        ("parent-json", "parent_json", "parent"),
        ("parent-record-schema", "parent_schema", "parent"),
        ("parent-keys", "parent_schema", "parent"),
        ("parent-resolution", "parent_changed", "parent"),
        ("controls-missing", "controls_missing", "controls"),
        ("controls-environment", "controls_environment", "controls"),
        ("proof-record-schema", "proof_record_schema", "proof"),
        ("cwd-missing", "cwd_missing", None),
        ("configuration", "configuration", None),
    ],
)
def test_binding_value_guard_details_preserve_decline_and_hide_all_private_material(
    home, integrated_desktop, failure, reason, target, monkeypatch, capsys, gateway
):
    from tests.test_codex_desktop_controls import OTHER
    from ucode.agents.desktop import codex_app_server

    controller, payload = integrated_desktop
    controls = codex_app_server.thread_controls(controller.root, payload["session_id"])
    proof = controls.with_name(desktop.BINDING_PROOF_FILE)
    if failure == "root-path":
        monkeypatch.setenv(codex_app_server.SESSION_ROOT_ENV, "private-relative-root")
    elif failure == "root-type":
        monkeypatch.setenv(codex_app_server.SESSION_ROOT_ENV, str(controls))
    elif failure == "thread-type":
        private = codex_app_server.thread_controls(controller.root, OTHER).parent
        private.write_text("private-thread-path")
        payload["session_id"] = OTHER
    elif failure == "thread-id":
        payload["session_id"] = "private-invalid-thread"
    elif failure.startswith("parent-") and failure != "parent-resolution":
        mapping = controls.with_name("root.json")
        if failure == "parent-size":
            raw = "x" * 1025
        elif failure == "parent-json":
            raw = "private-invalid-parent-json"
        elif failure == "parent-record-schema":
            raw = "[]"
        else:
            raw = json.dumps({"root": payload["session_id"], "private-key": "private-value"})
        config_io.atomic_write_text(mapping, raw)
    elif failure == "parent-resolution":
        monkeypatch.setattr(
            codex_app_server,
            "controls_for_thread",
            lambda *args: codex_app_server.thread_controls(controller.root, OTHER),
        )
    elif failure == "controls-missing":
        controls.unlink()
    elif failure == "controls-environment":
        config_io.atomic_write_text(controls, "private-invalid-controls-json")
    elif failure == "proof-record-schema":
        config_io.atomic_write_text(proof, "[]")
    elif failure == "cwd-missing":
        payload["cwd"] = None
    else:
        config_io.atomic_write_text(home / "config.toml", "private-invalid-toml = [")
    before = {path: path.read_bytes() for path in controller.root.rglob("*") if path.is_file()}
    native = (home / "config.toml").read_bytes()
    stream = io.StringIO()
    assert (
        _run(payload, monkeypatch, capsys, diagnostics=desktop.AdapterDiagnostics(stream)) is None
    )
    rows = _hook_records(stream)
    assert any(
        row.get("stage") == "error"
        and row.get("hook_reason") == "invalid_binding"
        and row.get("binding_reason") == reason
        and row.get("binding_target") == target
        and row.get("success") is False
        for row in rows
    )
    assert not gateway
    assert {path: path.read_bytes() for path in before} == before
    assert (home / "config.toml").read_bytes() == native
    for private in (str(home), str(controller.root), "private-", MODEL, payload["session_id"]):
        assert private not in stream.getvalue()
    assert capsys.readouterr().err == ""


def test_private_binding_guard_reports_permissions_without_mode_or_owner_values(home, monkeypatch):
    from types import SimpleNamespace

    from ucode.agents.desktop.codex_diagnostics import record_spawn_hook

    path = home / "private-binding.json"
    config_io.atomic_write_text(path, "{}")
    owner = path.lstat().st_uid
    monkeypatch.setattr(desktop, "os", SimpleNamespace(name="posix", getuid=lambda: owner + 1))
    with pytest.raises(ValueError) as caught:
        desktop._private_binding_path(path, target="proof")
    assert str(caught.value) == "Desktop routing binding is not private."
    stream = io.StringIO()
    record_spawn_hook(
        desktop.AdapterDiagnostics(stream), "error", "invalid_binding", error=caught.value
    )
    row = _hook_records(stream)[0]
    assert row["binding_reason"] == "path_permissions"
    assert row["binding_target"] == "proof"
    assert str(path) not in stream.getvalue()
    assert "owner" not in stream.getvalue()
    assert "mode" not in stream.getvalue()


@pytest.mark.parametrize("target,reason", [("parent", "parent_json"), ("proof", "proof_json")])
def test_binding_json_diagnostics_preserve_original_decoder_exception(home, target, reason):
    path = home / "private-record.json"
    config_io.atomic_write_text(path, "private-invalid-json")
    stream = io.StringIO()
    with pytest.raises(json.JSONDecodeError):
        desktop._read_binding_file(
            path, target=target, diagnostics=desktop.AdapterDiagnostics(stream)
        )
    row = _hook_records(stream)[0]
    assert row["binding_reason"] == reason
    assert row["binding_target"] == target
    assert row["error_kind"] == "value"
    assert "private-" not in stream.getvalue()


@pytest.mark.parametrize("discovery", ["path", "argv"])
def test_saved_binding_survives_process_specific_auth_command_hydration(
    home, personal, gateway, monkeypatch, capsys, discovery
):
    from tests.test_codex_desktop_controls import ROOT, call, result, start
    from ucode.agents.desktop import codex_app_server

    monkeypatch.setattr(os, "environ", os.environ.copy())
    tools = home.parent / "adapter-tools"
    isolated = home.parent / "isolated-hook-tools"
    tools.mkdir()
    isolated.mkdir()
    launcher = tools / ("ug.exe" if os.name == "nt" else "ug")
    launcher.touch()
    launcher.chmod(0o755)
    monkeypatch.setenv("PATHEXT", ".EXE")
    monkeypatch.setenv("PATH", str(tools if discovery == "path" else isolated))
    monkeypatch.setattr(sys, "argv", [str(launcher) if discovery == "argv" else "adapter-entry"])
    state.save_state({"workspace": WS, "profile": "personal", "codex_models": [MODEL]})
    config_io.write_toml_file(home / "config.toml", codex.render_overlay(WS))
    desktop.configure(opt_in=True)
    adapter_hydrated = state.load_state()
    adapter_state = desktop._desktop_state()
    policy = managed_config.load_managed_state(WS) or {}
    settings, models, _ = desktop._configuration(adapter_state, policy)
    root = home.parent / "discovery-controls"
    root.mkdir(mode=0o700)
    controller = codex_app_server.DesktopControls(root, adapter_state, policy, settings, models)
    monkeypatch.setattr(controller, "validate", Mock(return_value={"routing_disabled": False}))
    asyncio.run(start(controller, home.parent))
    payload = _payload(home)
    payload["session_id"] = ROOT
    transcript = Path(payload["transcript_path"])
    record = json.loads(transcript.read_text())
    record["payload"].update(id=ROOT, cwd=payload["cwd"])
    transcript.write_text(json.dumps(record) + "\n")
    saved_before = state.STATE_PATH.read_bytes()
    native_before = (home / "config.toml").read_bytes()
    with monkeypatch.context() as hook:
        hook.setattr(os, "environ", os.environ.copy())
        hook.setenv("PATH", str(isolated))
        hook.setenv(codex_app_server.SESSION_ROOT_ENV, str(root))
        hook.setattr(sys, "argv", [desktop.__file__])
        hook_hydrated = state.load_state()
        hook_state = desktop._desktop_state()
        hook_policy = managed_config.load_managed_state(WS) or {}
        hook_settings, hook_models, _ = desktop._configuration(hook_state, hook_policy)
        observations = {
            "saved_state_equal": state.STATE_PATH.read_bytes() == saved_before,
            "hydrated_state_equal": hook_hydrated == adapter_hydrated,
            "derived_agents_equal": hook_hydrated["agents"] == adapter_hydrated["agents"],
            "other_state_equal": {k: v for k, v in hook_hydrated.items() if k != "agents"}
            == {k: v for k, v in adapter_hydrated.items() if k != "agents"},
            "policy_equal": hook_policy == policy,
            "critical_settings_equal": desktop.binding_settings(hook_settings)
            == desktop.binding_settings(settings),
            "models_equal": hook_models == models,
        }
        assert observations == {
            "saved_state_equal": True,
            "hydrated_state_equal": False,
            "derived_agents_equal": False,
            "other_state_equal": True,
            "policy_equal": True,
            "critical_settings_equal": True,
            "models_equal": True,
        }
        stream = io.StringIO()
        updated = _run(payload, hook, capsys, diagnostics=desktop.AdapterDiagnostics(stream))
        outcome = {
            "desktop_state_equal": hook_state == adapter_state,
            "digest_mismatch": any(
                row.get("binding_reason") == "digest_mismatch" for row in _hook_records(stream)
            ),
            "output_returned": updated is not None,
        }
        assert outcome == {
            "desktop_state_equal": True,
            "digest_mismatch": False,
            "output_returned": True,
        }
        assert updated is not None
        assert updated["model"] == MODEL
        assert updated["task_name"] == "worker__sr_on"
    assert state.STATE_PATH.read_bytes() == saved_before
    assert (home / "config.toml").read_bytes() == native_before
    assert result(asyncio.run(call(controller, "status")))["enabled"] is True
    assert gateway


@pytest.mark.parametrize(
    "field", ["agents", "base_urls", "managed_configs", "arbitrary_persisted_field"]
)
@pytest.mark.parametrize("boundary", ["start", "final"])
def test_saved_binding_keeps_every_persisted_field_bound_at_start_and_final(
    home, integrated_desktop, field, boundary, monkeypatch, capsys, gateway
):
    from ucode.agents.desktop import codex_app_server

    controller, payload = integrated_desktop
    controls = codex_app_server.thread_controls(controller.root, payload["session_id"])
    proof = controls.with_name(desktop.BINDING_PROOF_FILE)
    before = (controls.read_bytes(), proof.read_bytes())

    def mutate_saved():
        full = state.load_full_state()
        full["workspaces"][WS][field] = {"private-persisted-value": "changed"}
        config_io.atomic_write_json(state.STATE_PATH, full)

    if boundary == "start":
        mutate_saved()
    else:
        select = routing.select_route

        def select_after_change(*args, **kwargs):
            mutate_saved()
            return select(*args, **kwargs)

        monkeypatch.setattr(routing, "select_route", select_after_change)
    stream = io.StringIO()
    updated = _run(payload, monkeypatch, capsys, diagnostics=desktop.AdapterDiagnostics(stream))
    assert updated is None or "model" not in updated
    rows = _hook_records(stream)
    if boundary == "start":
        assert any(row.get("binding_reason") == "digest_mismatch" for row in rows)
    else:
        assert any(
            row.get("stage") == "selection" and row.get("hook_reason") == "state_changed"
            for row in rows
        )
    assert bool(gateway) is (boundary == "final")
    assert (controls.read_bytes(), proof.read_bytes()) == before
    assert "private-persisted-value" not in stream.getvalue()
    assert str(home) not in stream.getvalue()


@pytest.mark.parametrize("pinned", [False, True])
def test_saved_desktop_state_activates_canonical_workspace_selector_without_overriding_pin(
    home, pinned
):
    from ucode import workspace

    state.save_state({"workspace": WS, "workspace_id": "111", "codex_models": [MODEL]})
    if pinned:
        workspace.pin(WS, "222")
    else:
        workspace.activate(None, None)
    before = state.STATE_PATH.read_bytes()
    selected = desktop._desktop_state()
    assert selected["workspace"] == WS
    assert selected["workspace_id"] == "111"
    assert "alias_of" not in selected
    assert workspace.workspace_headers(WS) == workspace.selector_headers("222" if pinned else "111")
    assert state.STATE_PATH.read_bytes() == before


@pytest.mark.parametrize("saved", [False, True])
def test_saved_desktop_state_preserves_installed_workspace_fallback_and_activation(home, saved):
    from ucode import workspace

    installed = workspace.workspace_key(WS, "111")
    if saved:
        state.save_state(
            {"workspace": WS, "workspace_id": "111", "private_persisted_field": {"retained": True}}
        )
        state.save_state({"workspace": WS, "workspace_id": "222", "codex_models": [MODEL]})
    config_io.atomic_write_json(
        managed_config.MANAGED_CONFIG_PATH, {"workspace": installed, "config": {}}
    )
    before = state.load_full_state()
    selected = desktop._desktop_state()
    assert selected["workspace"] == WS
    assert selected["workspace_id"] == "111"
    if saved:
        assert selected["private_persisted_field"] == {"retained": True}
        assert workspace.workspace_headers(WS) == workspace.selector_headers("222")
    else:
        assert selected == {"workspace": WS, "workspace_id": "111"}
        assert workspace.workspace_headers(WS) == {}
    assert state.load_full_state() == before
