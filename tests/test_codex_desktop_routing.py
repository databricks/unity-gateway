"""Desktop routing exercises native-shaped files; network calls are isolated."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import runpy
import shlex
import stat
import subprocess
import sys
import threading
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import tomlkit
from typer.testing import CliRunner

from ucode import cli, config_io
from ucode.agents.desktop import codex_routing as desktop
from ucode.smart_routing import codex_routing as routing

WS = "https://workspace.example"
PARENT = "system.ai.glm-5-3-flash"
CHILD = "system.ai.kimi-k3-1-pro"


def diagnostic_report(device, test_file, parent=PARENT):
    script = Path(__file__).resolve().parents[1] / "scripts" / "diagnose_codex_desktop_routing.py"
    return runpy.run_path(str(script))["build_report"](test_file, parent, device.state)


@pytest.mark.parametrize(
    "enabled,trust", [(True, "untrusted"), (True, "trusted"), (False, "trusted")]
)
def test_native_admission_report_preserves_effective_status_and_redacts_commands(enabled, trust):
    script = (
        Path(__file__).resolve().parents[1] / "scripts" / "diagnose_codex_desktop_hook_admission.py"
    )
    report = runpy.run_path(str(script))["hook_report"]
    command = "/private/python -m ucode.cli --secret-value"
    native_result = {
        "data": [
            {
                "cwd": "/private/workspace",
                "warnings": ["private warning contents"],
                "errors": [{"message": "private error contents"}],
                "hooks": [
                    {
                        "handlerType": "command",
                        "command": command,
                        "eventName": "preToolUse",
                        "matcher": "^spawn_agent$",
                        "enabled": enabled,
                        "trustStatus": trust,
                        "isManaged": False,
                        "sourcePath": "/private/hooks.json",
                        "currentHash": "private-hash",
                    },
                    {
                        "handlerType": "command",
                        "command": "/foreign/command",
                        "enabled": True,
                        "trustStatus": "managed",
                    },
                ],
            }
        ]
    }
    result = report(native_result, command)
    assert result["owned_handler_found"]
    assert result["owned_handlers"] == [
        {
            "eventName": "preToolUse",
            "matcher": "^spawn_agent$",
            "enabled": enabled,
            "trustStatus": trust,
            "isManaged": False,
        }
    ]
    assert result["discovery_warning_count"] == result["discovery_error_count"] == 1
    assert "private" not in json.dumps(result)
    assert "foreign" not in json.dumps(result)


def test_native_admission_report_does_not_treat_other_hooks_as_owned():
    script = (
        Path(__file__).resolve().parents[1] / "scripts" / "diagnose_codex_desktop_hook_admission.py"
    )
    report = runpy.run_path(str(script))["hook_report"]
    result = report(
        {
            "data": [
                {
                    "hooks": [
                        {"handlerType": "mcpTool", "server": "private", "tool": "private"},
                    ]
                }
            ]
        },
        "/expected/command",
    )
    assert not result["owned_handler_found"]
    assert result["owned_handlers"] == []


def test_read_only_diagnostic_reports_spawn_timing_and_redacts_content(device, routed):
    payload = transcript(device, version="v2")
    path = Path(payload["transcript_path"])
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[0]["payload"]["cwd"] = str(device.work)
    test_file = device.work / "input.txt"
    test_file.write_text("SECRET FILE CONTENTS")
    secret = "SECRET PROMPT TOKEN"
    rows.extend(
        [
            {
                "type": "response_item",
                "payload": {"type": "message", "content": f"{test_file} {secret}"},
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-14T22:00:00Z",
                "payload": {
                    "type": "function_call",
                    "name": "spawn_agent",
                    "arguments": json.dumps(
                        {"message": secret, "model": CHILD, "task_name": "read"}
                    ),
                    "encrypted_function_args": ["message"],
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "input": f"spawn_agent({secret})",
                },
            },
            {
                "type": "event_msg",
                "payload": {
                    "type": "hook_completed",
                    "run": {
                        "event_name": "PreToolUse",
                        "status": "failed",
                        "status_message": "Routing subagent model",
                        "entries": [{"kind": "error", "text": f"ImportError {secret}"}],
                    },
                },
            },
        ]
    )
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    routing.DECISIONS_PATH.write_text(
        json.dumps(
            {
                "session_id": "s",
                "at": test_file.stat().st_mtime - 20,
                "task_name": secret,
                "requested_model": CHILD,
                "rationale": secret,
            }
        )
        + "\n"
    )
    watched = [desktop.RECORD_PATH, desktop.hooks_path(), path, test_file, routing.DECISIONS_PATH]
    before = [(file.read_bytes(), file.stat().st_mtime_ns) for file in watched]
    report = diagnostic_report(device, test_file)
    rendered = json.dumps(report)
    assert secret not in rendered
    assert "SECRET FILE CONTENTS" not in rendered
    assert report["session"]["mentions_test_file_in_read_window"]
    events = report["session"]["events"]
    spawn = next(event for event in events if event.get("name") == "spawn_agent")
    assert spawn["explicit_model"] == CHILD
    assert spawn["argument_keys"] == ["message", "model", "task_name"]
    assert spawn["encrypted_function_args_present"]
    assert next(event for event in events if event.get("name") == "exec")[
        "code_contains_spawn_agent"
    ]
    assert events[-1]["failure_signals"] == ["ImportError"]
    assert report["decisions"]["matching_session"][0]["before_test_file_mtime"] is True
    assert report["guards_now"]["installed_runtime_accepts_reconstructed_payload"] is True
    assert before == [(file.read_bytes(), file.stat().st_mtime_ns) for file in watched]


def test_read_only_diagnostic_reports_stale_thread_and_absent_spawns(device, routed):
    payload = transcript(device, created_at=datetime.now(UTC) - timedelta(days=1))
    test_file = device.work / "input.txt"
    test_file.write_text("not read by diagnostic")
    report = diagnostic_report(device, test_file)
    assert report["session"]["id"] == payload["session_id"]
    assert report["session"]["tool_call_counts"] == {}
    assert "session_after_enable" in report["guards_now"]["blocked_checks"]
    assert report["guards_now"]["installed_runtime_accepts_reconstructed_payload"] is False
    assert report["recorded_children"] == []


def test_read_only_diagnostic_reports_custom_parent_managed_catalog_and_saved_trust(device, routed):
    parent = "ai_devtools_prod.default.gpt-6-1-sol"
    write_config(device.home, models=[parent, CHILD])
    device.state["codex_models"] = [CHILD]
    desktop.configure(device.state)
    payload = transcript(device, model=parent, version="v2")
    path = Path(payload["transcript_path"])
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[0]["payload"]["cwd"] = str(device.work)
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    catalog = device.home / "models.json"
    document = json.loads(catalog.read_bytes())
    document["models"][0].update(
        multi_agent_version="v2",
        tool_mode="code_mode_only",
        multi_agent_tools_in_code_mode=False,
    )
    catalog.write_text(json.dumps(document))
    key = f"{desktop.hooks_path()}:pre_tool_use:0:0"
    (device.root / "managed.toml").write_text(
        tomlkit.dumps(
            {
                "model_catalog_json": str(catalog),
                "hooks": {"state": {key: {"enabled": False, "trusted_hash": "not-a-secret"}}},
            }
        )
    )
    report = diagnostic_report(device, device.work / "absent.txt", parent)
    assert report["session"]["latest_context_model"] == parent
    assert report["catalog_parent_rows"][0]["multi_agent_tools_in_code_mode"] is False
    assert report["configuration"]["catalog_layers"][-1]["scope"] == "managed"
    assert report["configuration"]["hook_state"][0]["enabled"] is False
    assert report["guards_now"]["installed_runtime_accepts_reconstructed_payload"] is True
    assert "not-a-secret" not in json.dumps(report)


def test_read_only_diagnostic_preserves_evidence_when_catalog_is_malformed(device, routed):
    transcript(device)
    (device.home / "models.json").write_text("invalid json")
    report = diagnostic_report(device, device.work / "absent.txt")
    assert report["installed"]["python"]
    assert report["session"]["found"]
    assert report["configuration"]["native_catalog_read_error"] == "NativeConfigError"
    assert report["catalog_read_error"] == "JSONDecodeError"


def test_diagnostic_discovers_actual_parent_beyond_twelve_and_excludes_child_markers(
    device, routed
):
    actual = "system.ai.gpt-6-1-sol"
    write_config(device.home, models=[actual, CHILD])
    catalog = device.home / "models.json"
    document = json.loads(catalog.read_bytes())
    document["models"][0].update(
        multi_agent_version="v2", tool_mode="code_mode_only", multi_agent_tools_in_code_mode=True
    )
    catalog.write_text(json.dumps(document))
    desktop.configure(device.state)
    payload = transcript(device, model=actual, version="v2")
    path = Path(payload["transcript_path"])
    test_file = device.work / "test.txt"
    test_file.write_text("PRIVATE FILE CONTENT")
    cutoff = test_file.stat().st_mtime
    at = datetime.fromtimestamp(cutoff + 1, UTC).isoformat()
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows.append(
        {
            "type": "response_item",
            "timestamp": at,
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": f"PRIVATE PROMPT {test_file}"}],
            },
        }
    )
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    os.utime(path, (1, 1))
    for index in range(40):
        other = copy.deepcopy(rows[:2])
        other[0]["payload"]["id"] = f"other-{index}"
        other.append(
            {
                "type": "response_item",
                "timestamp": datetime.fromtimestamp(cutoff + 3, UTC).isoformat(),
                "payload": {
                    "type": "function_call",
                    "name": "spawn_agent",
                    "arguments": json.dumps({"message": f"PRIVATE TOOL {test_file}"}),
                },
            }
        )
        other_path = path.parent / f"other-{index}.jsonl"
        other_path.write_text("\n".join(json.dumps(row) for row in other) + "\n")
        os.utime(other_path, (100 + index, 100 + index))
    child = copy.deepcopy(rows)
    child[0]["payload"].update(
        id="child", source={"subagent": {"thread_spawn": {"parent_thread_id": "s"}}}
    )
    child_path = path.parent / "child.jsonl"
    child_path.write_text("\n".join(json.dumps(row) for row in child) + "\n")
    os.utime(child_path, (500, 500))
    routing.DECISIONS_PATH.write_text(
        json.dumps({"session_id": "s", "at": cutoff + 1, "requested_model": CHILD}) + "\n"
    )
    filtered = diagnostic_report(device, test_file, parent="gpt-6.1-sol")
    assert filtered["session"] == {"found": False}
    assert filtered["search"]["actual_parent_models"] == {actual: 41}
    assert filtered["decisions"]["since_test_file_mtime"][0]["session_id"] == "s"
    mode = next(row for row in filtered["catalog_candidates_by_mode"] if actual in row["models"])
    assert mode["multi_agent_tools_in_code_mode"] is True
    report = diagnostic_report(device, test_file, parent=None)
    assert report["search"]["headers_examined"] == 42
    assert report["search"]["parent_tail_reads"] == 41
    assert report["search"]["skipped_child_sessions"] == 1
    assert report["search"]["files_outside_scan_limit"] == 0
    assert report["session"]["id"] == "s"
    assert report["session"]["latest_context_model"] == actual
    assert report["session"]["user_marker_after_test_file_mtime"] is True
    assert report["session"]["test_file_user_message_times"] == [at]
    assert "PRIVATE" not in json.dumps(report)


def test_diagnostic_no_parent_keeps_catalog_and_recent_decisions(device, routed):
    payload = transcript(device, origin="Codex CLI")
    test_file = device.work / "test.txt"
    test_file.write_text("PRIVATE CONTENT")
    routing.DECISIONS_PATH.write_text(
        json.dumps(
            {"at": test_file.stat().st_mtime + 1, "session_id": "other", "rationale": "PRIVATE"}
        )
        + "\n"
    )
    report = diagnostic_report(device, test_file, parent=None)
    assert report["session"] == {"found": False}
    assert report["catalog_candidates_by_mode"]
    assert report["decisions"]["since_test_file_mtime"][0]["session_id"] == "other"
    assert report["search"]["parent_tail_reads"] == 0
    assert Path(payload["transcript_path"]).is_file()
    assert "PRIVATE" not in json.dumps(report)


def test_diagnostic_distinguishes_historical_user_marker_from_latest_context(device, routed):
    payload = transcript(device)
    path = Path(payload["transcript_path"])
    test_file = device.work / "test.txt"
    test_file.write_text("PRIVATE")
    cutoff = test_file.stat().st_mtime
    old = datetime.fromtimestamp(cutoff - 120, UTC).isoformat()
    new = datetime.fromtimestamp(cutoff + 1, UTC).isoformat()
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows.extend(
        [
            {
                "type": "event_msg",
                "timestamp": old,
                "payload": {"type": "user_message", "message": str(test_file)},
            },
            {
                "type": "turn_context",
                "timestamp": new,
                "payload": {"model": CHILD, "multi_agent_version": "v2"},
            },
        ]
    )
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    report = diagnostic_report(device, test_file, parent=None)
    assert report["session"]["latest_context_model"] == CHILD
    assert report["session"]["latest_context_recorded_at"] == new
    assert report["session"]["test_file_user_message_times"] == [old]
    assert report["session"]["user_marker_after_test_file_mtime"] is False
    assert report["session"]["selection_reason"] == "historical_or_undated_user_marker"


def write_config(home, workspace=WS, models=None):
    home.mkdir(parents=True, exist_ok=True)
    catalog = home / "models.json"
    catalog.write_text(
        json.dumps(
            {
                "models": [
                    {"slug": model, "visibility": "list"} for model in (models or [PARENT, CHILD])
                ]
            }
        )
    )
    (home / "config.toml").write_text(
        tomlkit.dumps(
            {
                "model_provider": "Databricks",
                "model_catalog_json": str(catalog),
                "model_providers": {
                    "Databricks": {
                        "base_url": workspace + "/ai-gateway/codex/v1",
                        "http_headers": {"X-Databricks-Workspace-Id": "123"},
                    }
                },
            }
        )
    )


@pytest.fixture
def device(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    write_config(home)
    work = tmp_path / "project"
    work.mkdir()
    state = {
        "workspace": WS,
        "workspace_id": "123",
        "profile": "eng",
        "codex_models": [CHILD, "system.ai.gpt-6-1-sol"],
    }
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(desktop, "RECORD_PATH", tmp_path / "ug" / "desktop-routing.json")
    monkeypatch.setattr(desktop, "codex_managed_config_path", lambda: tmp_path / "managed.toml")
    monkeypatch.setattr(desktop, "codex_system_config_path", lambda: tmp_path / "system.toml")
    # Hook/runtime cases use an authoritative catalog; setup cases remove this layer.
    (tmp_path / "managed.toml").write_text(
        tomlkit.dumps({"model_catalog_json": str(home / "models.json")})
    )
    monkeypatch.setattr(cli, "load_state", lambda: copy.deepcopy(state))
    return SimpleNamespace(home=home, work=work, state=state, root=tmp_path)


@pytest.fixture
def routing_clock(monkeypatch):
    clock = SimpleNamespace(now=datetime.now(UTC).timestamp())
    monkeypatch.setattr(desktop.time, "time", lambda: clock.now)
    return clock


def installed_hook_argv():
    document = json.loads(desktop.hooks_path().read_bytes())
    commands = [
        hook["command"]
        for group in document["hooks"]["PreToolUse"]
        for hook in group["hooks"]
        if desktop.HOOK_MARKER in hook.get("command", "")
    ]
    assert len(commands) == 1
    return shlex.split(commands[0])


def installed_hook_models():
    argv = installed_hook_argv()
    return [argv[index + 1] for index, arg in enumerate(argv) if arg == "--model"]


def command(action, *args):
    return CliRunner().invoke(cli.app, ["codex-desktop-smart-routing", action, *args])


def root_dry_run_command(action):
    return CliRunner().invoke(cli.app, ["--dry-run", "codex-desktop-smart-routing", action])


@pytest.fixture
def missing_catalog(device, monkeypatch):
    from ucode.agents import codex, codex_catalog

    (device.root / "managed.toml").unlink(missing_ok=True)
    path = device.home / "config.toml"
    document = tomlkit.parse(path.read_text())
    document.pop("model_catalog_json")
    document["model"] = PARENT
    document["user_setting"] = "preserved"
    path.write_text(tomlkit.dumps(document))
    device.state["codex_models"] = [PARENT, CHILD, "system.ai.gpt-6-1-sol"]
    target = device.root / "ug" / "codex-model-catalog.json"
    monkeypatch.setattr(codex, "CODEX_MODEL_CATALOG_PATH", target)
    monkeypatch.setattr(desktop.shutil, "which", lambda name: str(device.root / "bin" / name))
    calls = []
    bundled = {
        "models": [
            {
                "slug": "gpt-6.1-sol",
                "display_name": "GPT 6.1 Sol",
                "tool_mode": "code_mode_only",
                "multi_agent_version": "v2",
                "priority": 0,
                "visibility": "list",
                "base_instructions": "native 6.1 metadata",
            },
            {
                "slug": "gpt-6.3-astra",
                "display_name": "GPT 6.3 Astra",
                "tool_mode": None,
                "priority": 1,
                "visibility": "list",
            },
        ]
    }

    def native(binary, args, home):
        assert Path(binary).is_absolute()
        assert Path(home) != device.home
        calls.append((binary, args))
        if args[0] == "-c":
            candidate = Path(json.loads(args[1].split("=", 1)[1]))
            assert json.loads(candidate.read_text())["models"]
        return subprocess.CompletedProcess([binary, *args], 0, json.dumps(bundled), "")

    monkeypatch.setattr(codex_catalog, "_run_catalog_command", native)
    monkeypatch.setattr(
        desktop, "launch_token", lambda *a, **k: pytest.fail("hosted catalog fetched a token")
    )
    return SimpleNamespace(target=target, calls=calls, bundled=bundled)


@pytest.fixture
def leaked_standard_catalog(device, missing_catalog):
    path = device.home / "config.toml"
    document = tomlkit.parse(path.read_text())
    document["model_catalog_json"] = str(missing_catalog.target)
    path.write_text(tomlkit.dumps(document))
    names = [PARENT, CHILD, "system.ai.gpt-6-1-sol"]
    catalog = {
        "models": [
            *copy.deepcopy(missing_catalog.bundled["models"]),
            *[{"slug": name, "visibility": "list"} for name in names],
            {"slug": "gpt-6.1-sol", "visibility": "hide"},
        ]
    }
    missing_catalog.target.parent.mkdir(parents=True, exist_ok=True)
    missing_catalog.target.write_text(json.dumps(catalog))
    return SimpleNamespace(
        config_path=path,
        config_before=path.read_bytes(),
        catalog_before=missing_catalog.target.read_bytes(),
    )


def write_policy(state, model_config=None, *, enabled=True):
    from ucode import managed_config

    raw = {
        "spec_version": 1,
        "enabled_agents": [
            {"agent": "CODING_AGENT_CODEX", "config": {"models": model_config or {}}}
        ]
        if enabled
        else [],
    }
    path = managed_config.MANAGED_CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"workspace": desktop.workspace.state_workspace_key(state), "config": raw})
    )
    return path


def test_on_prepares_and_validates_missing_catalog_without_changing_parent(device, missing_catalog):
    original = tomlkit.parse((device.home / "config.toml").read_text()).unwrap()
    result = command("on")
    assert result.exit_code == 0, result.output
    settings = tomlkit.parse((device.home / "config.toml").read_text()).unwrap()
    assert settings == {**original, "model_catalog_json": str(missing_catalog.target)}
    assert missing_catalog.calls
    assert any(args[0] == "-c" for _, args in missing_catalog.calls)
    assert desktop.status() == (True, True)
    assert "gpt-6.1-sol" in desktop.configured_native_models()
    assert "gpt-6.3-astra" not in desktop.configured_native_models()
    entries = json.loads(missing_catalog.target.read_bytes())["models"]
    assert all(entry["multi_agent_tools_in_code_mode"] is True for entry in entries)
    gpt = next(entry for entry in entries if entry["slug"] == "gpt-6.1-sol")
    assert gpt["multi_agent_version"] == "v2"
    assert gpt["tool_mode"] == "code_mode_only"
    before = missing_catalog.target.read_bytes()
    missing_catalog.calls.clear()
    assert command("on").exit_code == 0
    assert not missing_catalog.calls
    assert missing_catalog.target.read_bytes() == before


def test_on_upgrades_matching_owned_catalog_without_discovery_and_off_restores_it(
    device, missing_catalog, monkeypatch, routing_clock
):
    assert command("on").exit_code == 0
    previous_since = json.loads(desktop.RECORD_PATH.read_bytes())["enabled_since"]
    payload = transcript(device, version="v2")
    binding = {
        "host": WS,
        "profile": "eng",
        "workspace_id": "123",
        "models": installed_hook_models(),
    }
    assert desktop.runtime_models(payload, device.state, **binding)
    document = json.loads(missing_catalog.target.read_bytes())
    for entry in document["models"]:
        entry.pop("multi_agent_tools_in_code_mode")
    missing_catalog.target.write_text(json.dumps(document))
    baseline = missing_catalog.target.read_bytes()
    missing_catalog.calls.clear()
    monkeypatch.setattr(desktop.shutil, "which", lambda name: None)
    routing_clock.now += 10
    assert command("on").exit_code == 0
    upgraded = json.loads(missing_catalog.target.read_bytes())
    assert all(entry["multi_agent_tools_in_code_mode"] is True for entry in upgraded["models"])
    assert not missing_catalog.calls
    assert json.loads(desktop.RECORD_PATH.read_bytes())["enabled_since"] > previous_since
    assert desktop.runtime_models(payload, device.state, **binding) == []
    assert command("off").exit_code == 0
    assert missing_catalog.target.read_bytes() == baseline


def test_on_preserves_managed_catalog_collaboration_settings(device, missing_catalog):
    assert command("on").exit_code == 0
    catalog = json.loads(missing_catalog.target.read_bytes())
    for entry in catalog["models"]:
        entry["multi_agent_tools_in_code_mode"] = False
    missing_catalog.target.write_text(json.dumps(catalog))
    before = missing_catalog.target.read_bytes()
    (device.root / "managed.toml").write_text(
        tomlkit.dumps({"model_catalog_json": str(missing_catalog.target)})
    )
    missing_catalog.calls.clear()
    assert command("on").exit_code == 0
    assert missing_catalog.target.read_bytes() == before
    assert not missing_catalog.calls


@pytest.mark.parametrize("action", ["on", "off"])
def test_missing_catalog_dry_run_does_not_prepare_or_write(device, missing_catalog, action):
    before = (device.home / "config.toml").read_bytes()
    result = root_dry_run_command(action)
    assert result.exit_code == 0, result.output
    assert (device.home / "config.toml").read_bytes() == before
    assert not missing_catalog.calls
    assert not missing_catalog.target.exists()
    assert not desktop.hooks_path().exists()


def test_refresh_respects_catalog_removed_by_configure(device, missing_catalog):
    assert command("on").exit_code == 0
    path = device.home / "config.toml"
    document = tomlkit.parse(path.read_text())
    document.pop("model_catalog_json")
    path.write_text(tomlkit.dumps(document))
    missing_catalog.target.unlink()
    missing_catalog.calls.clear()
    desktop.refresh(device.state)
    assert not missing_catalog.calls
    assert "model_catalog_json" not in tomlkit.parse(path.read_text())
    assert not missing_catalog.target.exists()
    assert desktop.status() == (False, False)


@pytest.mark.parametrize("edit_unrelated_setting", [False, True])
def test_off_restores_discovery_and_preserves_native_settings(
    device, missing_catalog, edit_unrelated_setting
):
    path = device.home / "config.toml"
    original = tomlkit.parse(path.read_text()).unwrap()
    assert command("on").exit_code == 0
    assert command("on").exit_code == 0
    if edit_unrelated_setting:
        document = tomlkit.parse(path.read_text())
        document["user_setting"] = "edited while routing"
        path.write_text(tomlkit.dumps(document))
        original["user_setting"] = "edited while routing"
    result = command("off")
    assert result.exit_code == 0, result.output
    assert tomlkit.parse(path.read_text()).unwrap() == original
    assert not missing_catalog.target.exists()
    assert desktop.status() == (False, False)


def test_off_restores_repaired_catalog_bytes(device, missing_catalog, leaked_standard_catalog):
    assert command("on").exit_code == 0
    assert missing_catalog.target.read_bytes() != leaked_standard_catalog.catalog_before
    assert command("on").exit_code == 0
    result = command("off")
    assert result.exit_code == 0, result.output
    assert missing_catalog.target.read_bytes() == leaked_standard_catalog.catalog_before
    assert leaked_standard_catalog.config_path.read_bytes() == leaked_standard_catalog.config_before


def test_off_removes_only_config_created_for_catalog(device, missing_catalog):
    path = device.home / "config.toml"
    system = device.root / "system.toml"
    system.write_bytes(path.read_bytes())
    path.unlink()
    original = system.read_bytes()
    assert command("on").exit_code == 0
    assert set(tomlkit.parse(path.read_text())) == {"model_catalog_json"}
    assert command("off").exit_code == 0
    assert not path.exists()
    assert not missing_catalog.target.exists()
    assert system.read_bytes() == original


def test_clean_revert_restores_unreferenced_catalog_file(device, missing_catalog):
    missing_catalog.target.parent.mkdir(parents=True, exist_ok=True)
    original = b'{"models": [], "unreferenced_metadata": "preserved"}\n'
    missing_catalog.target.write_bytes(original)
    assert command("on").exit_code == 0
    assert desktop.remove(forget=True)
    assert missing_catalog.target.read_bytes() == original
    assert "model_catalog_json" not in tomlkit.parse((device.home / "config.toml").read_text())
    assert not desktop.RECORD_PATH.exists()


@pytest.mark.parametrize("change", ["catalog", "reference", "provider", "policy"])
def test_off_preserves_later_catalog_and_configuration_choices(
    device, missing_catalog, monkeypatch, change
):
    assert command("on").exit_code == 0
    path = device.home / "config.toml"
    if change == "catalog":
        document = json.loads(missing_catalog.target.read_text())
        document["user_metadata"] = "preserved"
        missing_catalog.target.write_text(json.dumps(document))
    elif change == "policy":
        write_policy(device.state, {"sources": [CHILD]})
    else:
        document = tomlkit.parse(path.read_text())
        if change == "reference":
            document["model_catalog_json"] = "/user/catalog.json"
        else:
            document["model_providers"]["Databricks"]["base_url"] = "https://other.example"
        path.write_text(tomlkit.dumps(document))
    before = path.read_bytes(), missing_catalog.target.read_bytes()
    result = command("off")
    assert result.exit_code == 0, result.output
    assert (path.read_bytes(), missing_catalog.target.read_bytes()) == before
    assert "preserving" in result.stdout.lower()
    assert desktop.status() == (False, False)


def test_restore_failure_keeps_disabled_backup_for_retry(device, missing_catalog, monkeypatch):
    assert command("on").exit_code == 0
    path = device.home / "config.toml"
    installed = path.read_bytes(), missing_catalog.target.read_bytes()
    write = desktop._atomic_bytes

    def fail_hook_removal(target, data, *args):
        if target == desktop.hooks_path():
            raise OSError("hook removal unavailable")
        write(target, data, *args)

    with monkeypatch.context() as failure:
        failure.setattr(desktop, "_atomic_bytes", fail_hook_removal)
        result = command("off")
    assert result.exit_code == 1
    assert (path.read_bytes(), missing_catalog.target.read_bytes()) == installed
    assert desktop.status().enabled is False
    assert command("off").exit_code == 0
    assert "model_catalog_json" not in tomlkit.parse(path.read_text())
    assert not missing_catalog.target.exists()


@pytest.mark.parametrize("policy_source", ["machine", "user"])
def test_policy_change_during_catalog_restore_rolls_back_cleanup(
    device, missing_catalog, monkeypatch, policy_source
):
    from ucode import managed_config

    policy = write_policy(device.state, {"sources": [PARENT, CHILD]})
    if policy_source == "user":
        managed_config.USER_MANAGED_CONFIG_PATH.write_bytes(policy.read_bytes())
        policy.unlink()
        policy = managed_config.USER_MANAGED_CONFIG_PATH
        monkeypatch.setattr(managed_config, "_machine_policy_installable", lambda: False)
    assert desktop._catalog_candidates(device.state) == [PARENT, CHILD]
    assert command("on").exit_code == 0
    path = device.home / "config.toml"
    installed = path.read_bytes(), missing_catalog.target.read_bytes()
    write = desktop._atomic_bytes
    changed = []

    def update_policy(target, data, *args):
        if target == missing_catalog.target and not changed:
            new_policy = write_policy(device.state, {"sources": [CHILD]})
            if policy_source == "user":
                policy.write_bytes(new_policy.read_bytes())
                new_policy.unlink()
            changed.append(policy)
        write(target, data, *args)

    monkeypatch.setattr(desktop, "_atomic_bytes", update_policy)
    result = command("off")
    assert result.exit_code == 1
    assert changed and changed[0].exists()
    assert (path.read_bytes(), missing_catalog.target.read_bytes()) == installed
    assert desktop.status().enabled is False
    monkeypatch.setattr(desktop, "_atomic_bytes", write)
    original_policy = write_policy(device.state, {"sources": [PARENT, CHILD]})
    if policy_source == "user":
        policy.write_bytes(original_policy.read_bytes())
        original_policy.unlink()
    assert command("off").exit_code == 0
    assert "model_catalog_json" not in tomlkit.parse(path.read_text())
    assert not missing_catalog.target.exists()


@pytest.mark.parametrize("disable_first", [False, True])
def test_policy_change_does_not_rebase_stale_catalog_backup(
    device, missing_catalog, leaked_standard_catalog, monkeypatch, disable_first
):
    from ucode.agents import codex

    write_policy(device.state, {"sources": [PARENT, CHILD]})
    assert command("on").exit_code == 0
    installed = missing_catalog.target.read_bytes()
    write_policy(device.state, {"sources": [CHILD]})
    if disable_first:
        assert command("off").exit_code == 0
    result = command("on")
    assert result.exit_code == 1
    assert "policy changed" in result.output.lower()
    assert command("off").exit_code == 0
    assert missing_catalog.target.read_bytes() == installed
    assert command("on").exit_code == 1

    device.state["codex_models"] = device.state["codex_static_models"] = [CHILD]
    monkeypatch.setitem(codex.SPEC, "binary", str(device.root / "bin" / "codex"))
    monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", device.home / "ucode.config.toml")
    monkeypatch.setattr(codex, "agent_version", lambda *a, **k: "0.177.1")
    monkeypatch.setattr(codex, "_explicit_configure", True)
    codex.write_tool_config(copy.deepcopy(device.state))
    configured = missing_catalog.target.read_bytes()
    assert configured != installed
    assert command("on").exit_code == 0
    assert command("off").exit_code == 0
    assert missing_catalog.target.read_bytes() == configured


def test_policy_change_with_same_candidates_releases_stale_backup(
    device, missing_catalog, leaked_standard_catalog
):
    assert command("on").exit_code == 0
    installed = missing_catalog.target.read_bytes()
    write_policy(device.state, {"sources": device.state["codex_models"]})
    assert command("on").exit_code == 0
    assert command("off").exit_code == 0
    assert missing_catalog.target.read_bytes() == installed


def test_normal_configure_releases_disabled_backup_after_workspace_change(
    device, missing_catalog, monkeypatch
):
    from ucode.agents import codex

    write_policy(device.state, {"sources": device.state["codex_models"]})
    assert command("on").exit_code == 0
    installed = missing_catalog.target.read_bytes()
    device.state["workspace"] = "https://other.example"
    write_policy(device.state, {"sources": device.state["codex_models"]})
    assert command("off").exit_code == 0
    path = device.home / "config.toml"
    document = tomlkit.parse(path.read_text())
    document["model_providers"]["Databricks"]["base_url"] = (
        device.state["workspace"] + "/ai-gateway/codex/v1"
    )
    path.write_text(tomlkit.dumps(document))
    device.state["codex_static_models"] = device.state["codex_models"]
    monkeypatch.setitem(codex.SPEC, "binary", str(device.root / "bin" / "codex"))
    monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", device.home / "ucode.config.toml")
    monkeypatch.setattr(codex, "agent_version", lambda *a, **k: "0.177.1")
    monkeypatch.setattr(codex, "_explicit_configure", True)
    codex.write_tool_config(copy.deepcopy(device.state))
    configured = missing_catalog.target.read_bytes()
    expected = json.loads(installed)
    for model in expected["models"]:
        assert model.pop("multi_agent_tools_in_code_mode") is True
    assert json.loads(configured) == expected
    result = command("on")
    assert result.exit_code == 0, result.output
    assert command("off").exit_code == 0
    assert missing_catalog.target.read_bytes() == configured


def test_policy_change_during_catalog_preparation_preserves_files(
    device, missing_catalog, monkeypatch
):
    from ucode.agents import codex_catalog

    path = device.home / "config.toml"
    original = path.read_bytes()
    native = codex_catalog._run_catalog_command
    changed = []

    def update_policy(binary, args, home):
        result = native(binary, args, home)
        if args[0] == "-c" and not changed:
            changed.append(write_policy(device.state, {"sources": [CHILD]}))
        return result

    monkeypatch.setattr(codex_catalog, "_run_catalog_command", update_policy)
    result = command("on")
    assert result.exit_code == 1
    assert changed and changed[0].exists()
    assert path.read_bytes() == original
    assert not missing_catalog.target.exists()
    assert not desktop.RECORD_PATH.exists()


@pytest.mark.parametrize("static_catalog", [False, True])
def test_normal_codex_configure_controls_catalog_after_opt_in(
    device, missing_catalog, monkeypatch, static_catalog
):
    from ucode.agents import codex

    assert command("on").exit_code == 0
    state = copy.deepcopy(device.state)
    if static_catalog:
        state["codex_static_models"] = state["codex_models"]
    monkeypatch.setitem(codex.SPEC, "binary", str(device.root / "bin" / "codex"))
    monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", device.home / "ucode.config.toml")
    monkeypatch.setattr(codex, "agent_version", lambda *a, **k: "0.177.1")
    monkeypatch.setattr(codex, "_explicit_configure", True)
    codex.write_tool_config(state)
    path = device.home / "config.toml"
    if static_catalog:
        assert desktop.status() == (True, True)
        configured = path.read_bytes(), missing_catalog.target.read_bytes()
        assert command("off").exit_code == 0
        assert (path.read_bytes(), missing_catalog.target.read_bytes()) == configured
    else:
        assert desktop.status() == (False, False)
        assert "model_catalog_json" not in tomlkit.parse(path.read_text())
        assert not missing_catalog.target.exists()


def test_catalog_preparation_preserves_concurrent_native_edit(device, missing_catalog, monkeypatch):
    from ucode.agents import codex_catalog

    real = codex_catalog._run_catalog_command
    path = device.home / "config.toml"
    edits = []

    def native(binary, args, home):
        result = real(binary, args, home)
        if args[0] == "-c":
            document = tomlkit.parse(path.read_text())
            document["model_catalog_json"] = "/user/new-catalog.json"
            path.write_text(tomlkit.dumps(document))
            edits.append(path.read_bytes())
        return result

    monkeypatch.setattr(codex_catalog, "_run_catalog_command", native)
    result = command("on")
    assert result.exit_code == 1, result.output
    assert edits and path.read_bytes() == edits[-1]
    assert not missing_catalog.target.exists()
    assert not desktop.RECORD_PATH.exists()


def test_explicit_on_selects_ug_candidates_without_changing_foreign_source(device, missing_catalog):
    path = device.home / "config.toml"
    document = tomlkit.parse(path.read_text())
    foreign = device.home / "user-models.json"
    foreign.write_text(json.dumps({"models": [{"slug": CHILD, "visibility": "list"}]}))
    document["model_catalog_json"] = str(foreign)
    path.write_text(tomlkit.dumps(document))
    before = path.read_bytes(), foreign.read_bytes(), foreign.stat().st_mtime_ns
    assert command("on").exit_code == 0
    assert tomlkit.parse(path.read_text())["model_catalog_json"] == str(missing_catalog.target)
    assert foreign.read_bytes() == before[1]
    assert foreign.stat().st_mtime_ns == before[2]
    expected = [PARENT, CHILD, "system.ai.gpt-6-1-sol", "gpt-6.1-sol"]
    rows = json.loads(missing_catalog.target.read_bytes())["models"]
    assert [row["slug"] for row in rows] == expected
    assert all(row["multi_agent_tools_in_code_mode"] is True for row in rows)
    assert missing_catalog.calls
    assert command("on").exit_code == 0
    assert command("off").exit_code == 0
    assert path.read_bytes() == before[0]
    assert foreign.read_bytes() == before[1]
    assert not missing_catalog.target.exists()


@pytest.fixture
def foreign_reference(device, missing_catalog):
    path = device.home / "config.toml"
    foreign = device.home / "foreign-models.json"
    parent = "custom_catalog.custom_schema.gpt-6-1-sol"
    foreign.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": parent,
                        "visibility": "list",
                        "multi_agent_version": "v2",
                        "tool_mode": "code_mode_only",
                        "multi_agent_tools_in_code_mode": None,
                    }
                ]
            }
        )
    )
    document = tomlkit.parse(path.read_text())
    document["model_catalog_json"] = foreign.name
    document["model"] = parent
    path.write_text(tomlkit.dumps(document))
    return SimpleNamespace(path=path, source=foreign, parent=parent, before=path.read_bytes())


def test_foreign_reference_upgrade_selects_only_configured_ug_models(
    device, missing_catalog, foreign_reference, routing_clock
):
    device.state["codex_models"] = [PARENT, CHILD, "system.ai.gpt-6-1-sol"]
    source_before = (
        foreign_reference.source.read_bytes(),
        foreign_reference.source.stat().st_mtime_ns,
    )
    # The installed legacy hook can be enabled without preparing its foreign catalog.
    with desktop._locked():
        device.state["codex_models"].append(foreign_reference.parent)
        desktop._configure_locked(device.state, prepare_catalog=False)
    device.state["codex_models"].remove(foreign_reference.parent)
    since = desktop._record()["enabled_since"]
    routing_clock.now += 60
    result = command("on", "--user")
    assert result.exit_code == 0, result.output
    assert "select an available UG model" in result.output
    assert foreign_reference.parent in result.output
    assert desktop._native_config(device.home)["model"] == foreign_reference.parent
    assert desktop._record()["enabled_since"] > since
    rows = json.loads(missing_catalog.target.read_bytes())["models"]
    assert [row["slug"] for row in rows] == [PARENT, CHILD, "system.ai.gpt-6-1-sol", "gpt-6.1-sol"]
    assert foreign_reference.parent not in desktop.configured_native_models()
    gpt = next(row for row in rows if row["slug"] == "gpt-6.1-sol")
    assert (gpt["multi_agent_version"], gpt["tool_mode"]) == ("v2", "code_mode_only")
    assert all(row["multi_agent_tools_in_code_mode"] is True for row in rows)
    record = desktop._record()
    assert record["catalog_restore"]["reference_before"] == foreign_reference.source.name
    assert command("on").exit_code == 0
    assert desktop._record()["enabled_since"] == record["enabled_since"]
    assert command("off").exit_code == 0
    assert foreign_reference.path.read_bytes() == foreign_reference.before
    assert (
        foreign_reference.source.read_bytes(),
        foreign_reference.source.stat().st_mtime_ns,
    ) == source_before


@pytest.mark.parametrize("action", ["on", "refresh"])
def test_foreign_source_edits_do_not_change_selected_ug_catalog(
    device, missing_catalog, foreign_reference, action
):
    assert command("on").exit_code == 0
    before = missing_catalog.target.read_bytes()
    since = desktop._record()["enabled_since"]
    foreign_reference.source.write_text("foreign owner changed or removed its models")
    if action == "on":
        assert command("on").exit_code == 0
    else:
        desktop.refresh(device.state)
    assert missing_catalog.target.read_bytes() == before
    assert desktop._record()["enabled_since"] == since
    # Ordinary configure releases opt-in restoration history; explicit on retains it.
    if action == "on":
        assert command("off").exit_code == 0
        assert foreign_reference.path.read_bytes() == foreign_reference.before
    assert foreign_reference.source.read_text() == "foreign owner changed or removed its models"


@pytest.mark.parametrize("change", ["catalog", "reference", "unrelated"])
def test_foreign_reference_off_preserves_user_edits(
    device, missing_catalog, foreign_reference, change
):
    assert command("on").exit_code == 0
    if change == "catalog":
        missing_catalog.target.write_text("user edited UG catalog")
    else:
        document = tomlkit.parse(foreign_reference.path.read_text())
        document["model_catalog_json" if change == "reference" else "unrelated"] = "user edit"
        foreign_reference.path.write_text(tomlkit.dumps(document))
    before = foreign_reference.path.read_bytes(), missing_catalog.target.read_bytes()
    assert command("off").exit_code == 0
    if change in {"catalog", "reference"}:
        assert foreign_reference.path.read_bytes() == before[0]
        assert missing_catalog.target.read_bytes() == before[1]
    else:
        document = tomlkit.parse(foreign_reference.path.read_text())
        assert document["unrelated"] == "user edit"
        assert document["model_catalog_json"] == foreign_reference.source.name
        assert not missing_catalog.target.exists()


def test_standard_ug_reference_ignores_unrelated_foreign_files(device, missing_catalog):
    assert command("on").exit_code == 0
    before = missing_catalog.target.read_bytes(), (device.home / "config.toml").read_bytes()
    unrelated = device.home / "foreign-models.json"
    unrelated.write_text("not even valid JSON")
    missing_catalog.calls.clear()
    assert command("on").exit_code == 0
    assert (
        missing_catalog.target.read_bytes(),
        (device.home / "config.toml").read_bytes(),
    ) == before
    assert not missing_catalog.calls
    assert unrelated.read_text() == "not even valid JSON"


def test_normal_configure_preserves_foreign_reference_until_explicit_routing_on(
    device, missing_catalog, foreign_reference, monkeypatch
):
    from ucode.agents import codex

    device.state["codex_static_models"] = list(device.state["codex_models"])
    monkeypatch.setitem(codex.SPEC, "binary", str(device.root / "bin" / "codex"))
    monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", device.home / "ucode.config.toml")
    monkeypatch.setattr(codex, "agent_version", lambda *args, **kwargs: "0.177.1")
    monkeypatch.setattr(codex, "_explicit_configure", True)
    source_before = foreign_reference.source.read_bytes()
    codex.write_tool_config(copy.deepcopy(device.state))
    assert foreign_reference.path.read_bytes() == foreign_reference.before
    configured_catalog = missing_catalog.target.read_bytes()
    assert command("on").exit_code == 0
    assert desktop._native_config(device.home)["model_catalog_json"] == str(missing_catalog.target)
    assert foreign_reference.source.read_bytes() == source_before
    assert command("off").exit_code == 0
    assert foreign_reference.path.read_bytes() == foreign_reference.before
    assert missing_catalog.target.read_bytes() == configured_catalog


def test_foreign_reference_unreadable_config_keeps_disabled_backup_for_retry(
    device, missing_catalog, foreign_reference
):
    assert command("on").exit_code == 0
    selected = foreign_reference.path.read_bytes()
    foreign_reference.path.write_text("invalid = [")
    assert command("off").exit_code == 0
    assert desktop._record()["enabled"] is False
    assert "catalog_restore" in desktop._record()
    foreign_reference.path.write_bytes(selected)
    assert command("off").exit_code == 0
    assert foreign_reference.path.read_bytes() == foreign_reference.before
    assert not missing_catalog.target.exists()


def test_managed_reference_remains_authoritative_over_foreign_user_selection(
    device, missing_catalog, foreign_reference
):
    managed = device.root / "managed-models.json"
    managed.write_text(json.dumps({"models": [{"slug": CHILD, "visibility": "list"}]}))
    (device.root / "managed.toml").write_text(tomlkit.dumps({"model_catalog_json": str(managed)}))
    before = managed.read_bytes(), foreign_reference.source.read_bytes()
    assert command("on").exit_code == 0
    assert foreign_reference.path.read_bytes() == foreign_reference.before
    assert desktop.configured_native_models() == [CHILD]
    assert before == (managed.read_bytes(), foreign_reference.source.read_bytes())
    assert not missing_catalog.target.exists()
    assert not missing_catalog.calls


def test_legitimate_exact_custom_ug_candidate_is_not_remapped(
    device, missing_catalog, foreign_reference, monkeypatch
):
    from ucode.agents import codex_catalog

    monkeypatch.setattr(desktop, "launch_token", lambda *args: "synthetic-token")
    monkeypatch.setattr(
        codex_catalog,
        "get_model_service",
        lambda *args, **kwargs: (
            {
                "config": {
                    "routing": {
                        "destinations": [
                            {"external_model_config": {"target": {"model": "gpt-6.1-sol"}}}
                        ]
                    }
                }
            },
            None,
        ),
    )
    device.state["codex_models"] = [foreign_reference.parent, CHILD]
    result = command("on")
    assert result.exit_code == 0, result.output
    assert "select an available UG model" not in result.output
    assert [row["slug"] for row in json.loads(missing_catalog.target.read_bytes())["models"]] == [
        foreign_reference.parent,
        CHILD,
    ]


def test_ug_selected_catalog_v2_routes_at_http_boundary(
    device, missing_catalog, foreign_reference, routed
):
    rows = json.loads(missing_catalog.target.read_bytes())["models"]
    parent = next(row for row in rows if row["slug"] == "gpt-6.1-sol")
    assert parent["multi_agent_tools_in_code_mode"] is True
    payload = transcript(device, model=parent["slug"], version=parent["multi_agent_version"])
    payload["tool_name"] = "spawn_agent"
    original = {
        "message": "Read /tmp/ug-desktop-routing-test.txt with a tool and return its contents.",
        "task_name": "read_file",
        "fork_turns": "none",
    }
    payload["tool_input"] = original
    result = CliRunner().invoke(cli.app, installed_hook_argv()[3:], input=json.dumps(payload))
    assert result.exit_code == 0, result.output
    updated = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]
    assert_visible_spawn(updated, original, CHILD)
    assert routed[0]["body"]["task"] == {"prompt": original["message"]}
    assert routed[0]["headers"]["x-databricks-workspace-id"] == "123"
    assert {option["model"] for option in routed[0]["body"]["route_options"]} == {
        PARENT,
        CHILD,
        "system.ai.gpt-6-1-sol",
    }
    assert json.loads(routing.DECISIONS_PATH.read_text())["requested_model"] == CHILD
    assert foreign_reference.parent not in desktop.configured_native_models()


def test_hidden_native_alias_is_usable_for_routed_gpt(device, routed, monkeypatch):
    catalog = device.home / "models.json"
    document = json.loads(catalog.read_text())
    document["models"] += [
        {"slug": "system.ai.gpt-6-1-sol", "visibility": "list"},
        {"slug": "gpt-6.1-sol", "visibility": "hide"},
    ]
    catalog.write_text(json.dumps(document))
    assert command("on").exit_code == 0
    assert "system.ai.gpt-6-1-sol" in installed_hook_models()
    requests = []

    def choose(*args, **kwargs):
        requests.append((args, kwargs))
        return routing.RoutingDecision(
            model="system.ai.gpt-6-1-sol", rationale="selected", raw_rationale="selected"
        ), None

    monkeypatch.setattr(routing, "request_routing_decision", choose)
    argv = installed_hook_argv()
    result = CliRunner().invoke(cli.app, argv[3:], input=json.dumps(transcript(device)))
    assert result.exit_code == 0, result.output
    assert requests
    output = json.loads(result.stdout)
    updated = output["hookSpecificOutput"]["updatedInput"]
    assert updated["model"] == "gpt-6.1-sol"
    assert updated["message"].splitlines()[0] == "Smart Router · Selected: gpt-6.1-sol"
    assert "gpt-6.1-sol" in output["systemMessage"]


@pytest.mark.parametrize("model_list_key", ["sources", "model_services"])
def test_on_uses_policy_allowlist_instead_of_cached_inventory(
    device, missing_catalog, model_list_key
):
    write_policy(device.state, {model_list_key: [CHILD]})
    result = command("on")
    assert result.exit_code == 0, result.output
    assert desktop.configured_native_models() == [CHILD]
    assert installed_hook_models() == [CHILD]


def test_on_repairs_ug_catalog_to_candidates_and_aliases(
    device, missing_catalog, leaked_standard_catalog
):
    before_settings = tomlkit.parse(leaked_standard_catalog.config_before.decode()).unwrap()
    result = command("on")
    assert result.exit_code == 0, result.output

    rows = json.loads(missing_catalog.target.read_text())["models"]
    visible = [row["slug"] for row in rows if row.get("visibility") == "list"]
    hidden = [row["slug"] for row in rows if row.get("visibility") == "hide"]
    assert visible == [PARENT, CHILD, "system.ai.gpt-6-1-sol"]
    assert hidden == ["gpt-6.1-sol"]
    assert "gpt-6.3-astra" not in {row["slug"] for row in rows}
    gpt = next(row for row in rows if row["slug"] == "system.ai.gpt-6-1-sol")
    assert gpt["base_instructions"] == "native 6.1 metadata"
    assert desktop.configured_native_models() == [*visible, *hidden]
    assert installed_hook_models() == [PARENT, CHILD, "system.ai.gpt-6-1-sol"]
    assert (
        tomlkit.parse(leaked_standard_catalog.config_path.read_text()).unwrap() == before_settings
    )

    repaired = missing_catalog.target.read_bytes()
    missing_catalog.calls.clear()
    assert command("on").exit_code == 0
    assert not missing_catalog.calls
    assert missing_catalog.target.read_bytes() == repaired


def test_repairing_ug_catalog_rolls_back_on_record_failure(
    device, missing_catalog, leaked_standard_catalog, monkeypatch
):
    write = desktop._atomic_bytes

    def reject_record(path, *args):
        if path == desktop.RECORD_PATH:
            raise OSError("record write failed")
        write(path, *args)

    monkeypatch.setattr(desktop, "_atomic_bytes", reject_record)
    result = command("on")
    assert result.exit_code == 1, result.output
    assert missing_catalog.target.read_bytes() == leaked_standard_catalog.catalog_before
    assert leaked_standard_catalog.config_path.read_bytes() == leaked_standard_catalog.config_before
    assert not desktop.hooks_path().exists()
    assert not desktop.RECORD_PATH.exists()


def test_repairing_ug_catalog_rolls_back_on_concurrent_config_edit(
    device, missing_catalog, leaked_standard_catalog, monkeypatch
):
    write = desktop._atomic_bytes
    edited_config = leaked_standard_catalog.config_before + b"\n# concurrent edit\n"

    def edit_config_before_catalog_write(path, data, *args):
        if path == missing_catalog.target:
            leaked_standard_catalog.config_path.write_bytes(edited_config)
        write(path, data, *args)

    monkeypatch.setattr(desktop, "_atomic_bytes", edit_config_before_catalog_write)
    result = command("on")

    assert result.exit_code == 1, result.output
    assert missing_catalog.target.read_bytes() == leaked_standard_catalog.catalog_before
    assert leaked_standard_catalog.config_path.read_bytes() == edited_config
    assert not desktop.hooks_path().exists()
    assert not desktop.RECORD_PATH.exists()


@pytest.mark.parametrize("scope", ["dry-run", "global"])
def test_nonwriting_scope_leaves_leaked_ug_catalog_untouched(
    device, missing_catalog, leaked_standard_catalog, scope
):
    result = root_dry_run_command("on") if scope == "dry-run" else command("on", "--global")
    assert result.exit_code == (0 if scope == "dry-run" else 2), result.output
    assert leaked_standard_catalog.config_path.read_bytes() == leaked_standard_catalog.config_before
    assert missing_catalog.target.read_bytes() == leaked_standard_catalog.catalog_before
    assert not missing_catalog.calls


@pytest.mark.parametrize(
    "failure", ["workspace", "missing-policy", "disabled", "provider", "schema", "wildcard"]
)
def test_missing_catalog_respects_managed_workspace_and_source(device, missing_catalog, failure):
    path = write_policy(device.state, {"sources": [CHILD]})
    if failure in {"workspace", "missing-policy"}:
        document = json.loads(path.read_text())
        if failure == "workspace":
            document["workspace"] = "https://managed.example"
        else:
            document.pop("config")
        path.write_text(json.dumps(document))
    elif failure == "disabled":
        write_policy(device.state, enabled=False)
    else:
        key, value = {
            "provider": ("model_provider_service", "main.models.provider"),
            "schema": ("unity_catalog_location", "main.models"),
            "wildcard": ("sources", ["system.ai.*"]),
        }[failure]
        write_policy(device.state, {key: value})
    before = (device.home / "config.toml").read_bytes()
    result = command("on")
    assert result.exit_code == 1, result.output
    assert (device.home / "config.toml").read_bytes() == before
    assert not missing_catalog.calls
    assert not missing_catalog.target.exists()
    assert not desktop.RECORD_PATH.exists()


@pytest.mark.parametrize("failure", ["validation", "record"])
def test_missing_catalog_failure_preserves_all_user_files(
    device, missing_catalog, monkeypatch, failure
):
    from ucode.agents import codex_catalog

    before = (device.home / "config.toml").read_bytes()
    if failure == "validation":

        def reject(binary, args, home):
            raise subprocess.CalledProcessError(1, [binary, *args])

        monkeypatch.setattr(codex_catalog, "_run_catalog_command", reject)
    else:
        write = desktop._atomic_bytes

        def reject_record(path, *args):
            if path == desktop.RECORD_PATH:
                raise OSError("record write failed")
            write(path, *args)

        monkeypatch.setattr(desktop, "_atomic_bytes", reject_record)
    result = command("on")
    assert result.exit_code == 1, result.output
    assert (device.home / "config.toml").read_bytes() == before
    assert not missing_catalog.target.exists()
    assert not desktop.hooks_path().exists()
    assert not desktop.RECORD_PATH.exists()


@pytest.mark.parametrize("model_list_key", ["sources", "model_services"])
def test_runtime_stops_before_auth_when_policy_model_list_changes(
    device, routed, monkeypatch, model_list_key
):
    payload = transcript(device)
    write_policy(device.state, {model_list_key: [PARENT]})
    monkeypatch.setattr(
        cli, "_router_hook_token", lambda *a: pytest.fail("stale policy authenticated")
    )
    result = invoke_hook(payload)
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert not routed


def transcript(
    device,
    *,
    origin="Codex Desktop",
    version="v1",
    provider="Databricks",
    session="s",
    created_at=None,
    model=PARENT,
):
    path = device.home / "sessions" / "rollout.jsonl"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        "\n".join(
            json.dumps(record)
            for record in [
                {
                    "type": "session_meta",
                    "payload": {
                        "id": session,
                        "timestamp": (created_at or datetime.now(UTC)).isoformat(),
                        "originator": origin,
                        "model_provider": provider,
                    },
                },
                {
                    "type": "turn_context",
                    "payload": {
                        "model": model,
                        "multi_agent_version": version,
                    },
                },
            ]
        )
        + "\n"
    )
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "spawn_agent",
        "tool_input": {"message": "Read a file", "fork_context": False},
        "tool_use_id": "call",
        "session_id": "s",
        "model": model,
        "transcript_path": str(path),
        "cwd": str(device.work),
    }


def invoke_hook(payload, *, model=CHILD, profile="eng", workspace=WS, workspace_id="123"):
    return CliRunner().invoke(
        cli.app,
        [
            "codex-router-hook",
            "route-subagent",
            "--desktop-routing-v1",
            "--host",
            workspace,
            "--workspace-id",
            workspace_id,
            "--profile",
            profile,
            "--model",
            model,
        ],
        input=json.dumps(payload),
    )


def invoke_installed_hook_process(payload, *, env=None):
    from ucode.os_compatibility.subprocess_cross_os import run

    return run(
        installed_hook_argv(),
        input=json.dumps(payload),
        capture_output=True,
        env=env,
        text=True,
        timeout=15,
    )


@pytest.mark.parametrize("flags", [[], ["--user"]])
def test_enable_idempotent_preserves_parent_and_other_hooks(device, flags):
    path = desktop.hooks_path()
    original = {
        "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}], "SessionStart": []},
        "user": {"keep": True},
    }
    path.write_text(json.dumps(original))
    path.chmod(0o640)
    original_mode = stat.S_IMODE(path.stat().st_mode)
    parent = (device.home / "config.toml").read_bytes()
    assert command("on", *flags).exit_code == 0
    first = path.read_bytes()
    assert command("on", *flags).exit_code == 0
    assert path.read_bytes() == first
    assert (device.home / "config.toml").read_bytes() == parent
    assert stat.S_IMODE(path.stat().st_mode) == original_mode
    document = json.loads(first)
    assert document["user"] == original["user"]
    assert document["hooks"]["SessionStart"] == []
    assert document["hooks"]["PreToolUse"][0] == original["hooks"]["PreToolUse"][0]
    assert len(document["hooks"]["PreToolUse"]) == 2
    assert desktop.status() == (True, True)


@pytest.mark.parametrize("action", ["on", "off", "status"])
def test_global_rejected_without_files(device, action):
    result = command(action, "--global")
    assert result.exit_code == 2
    assert not desktop.RECORD_PATH.exists()
    assert not desktop.hooks_path().exists()


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("action", ["on", "off"])
def test_root_dry_run_preserves_routing_files(device, enabled, action):
    if enabled:
        desktop.configure(device.state)
    paths = [desktop.hooks_path(), desktop.RECORD_PATH]
    before = [path.read_bytes() if path.exists() else None for path in paths]
    result = root_dry_run_command(action)
    assert result.exit_code == 0, result.output
    assert [path.read_bytes() if path.exists() else None for path in paths] == before
    status = desktop.status()
    assert status.enabled is enabled
    assert status.hook_installed is enabled


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("action", ["on", "off"])
def test_control_reports_unchanged_when_global_writes_are_disabled(
    device, monkeypatch, enabled, action
):
    from ucode import managed_files

    if enabled:
        desktop.configure(device.state)
    paths = [desktop.hooks_path(), desktop.RECORD_PATH]
    before = [path.read_bytes() if path.exists() else None for path in paths]
    monkeypatch.setattr(managed_files, "_machine_wide_only", True)
    result = command(action)
    assert result.exit_code == 0, result.output
    assert "unchanged" in result.stdout.lower()
    assert [path.read_bytes() if path.exists() else None for path in paths] == before
    assert desktop.status() == (enabled, enabled)


def test_off_works_without_workspace_and_is_idempotent(device, monkeypatch):
    assert command("on").exit_code == 0
    monkeypatch.setattr(cli, "load_state", lambda: pytest.fail("off must not require workspace"))
    assert command("off").exit_code == 0
    already_off = command("off")
    assert already_off.exit_code == 0
    assert "already off" in already_off.stdout
    assert desktop.status() == (False, False)
    assert "off" in command("status").stdout
    assert desktop.RECORD_PATH.exists()


@pytest.mark.parametrize("field", ["command_windows", "timeout", "matcher"])
def test_edited_hooks_survive_but_cannot_route_or_duplicate(device, monkeypatch, field):
    desktop.configure(device.state)
    path = desktop.hooks_path()
    doc = json.loads(path.read_bytes())
    group = doc["hooks"]["PreToolUse"][0]
    if field == "matcher":
        group[field] = "changed"
    else:
        group["hooks"][0][field] = "changed"
    path.write_text(json.dumps(doc))
    edited = path.read_bytes()
    assert command("off").exit_code == 0
    assert path.read_bytes() == edited
    assert desktop.status() == (False, False)
    assert command("on").exit_code == 1
    monkeypatch.setattr(
        cli, "_router_hook_token", lambda *a: pytest.fail("disabled hook authenticated")
    )
    result = invoke_hook(transcript(device))
    assert result.exit_code == 0 and result.stdout == ""


def test_unowned_marker_hook_is_never_deleted(device):
    path = desktop.hooks_path()
    original = {"hooks": {"PreToolUse": [{"hooks": [{"command": "foreign --desktop-routing-v1"}]}]}}
    path.write_text(json.dumps(original))
    before = path.read_bytes()
    assert command("off").exit_code == 0
    assert command("on").exit_code == 1
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "contents", ["no json", "[]", '{"hooks":[]}', '{"hooks":{"PreToolUse":{}}}']
)
def test_bad_hooks_are_not_overwritten(device, contents):
    path = desktop.hooks_path()
    path.write_text(contents)
    assert command("on").exit_code == 1
    assert path.read_text() == contents
    assert not desktop.RECORD_PATH.exists()


def test_state_write_failure_restores_exact_hooks(device, monkeypatch):
    path = desktop.hooks_path()
    before = b'{ "user" : true }\n'
    path.write_bytes(before)
    path.chmod(0o640)
    original_mode = stat.S_IMODE(path.stat().st_mode)
    real = desktop._atomic_bytes

    def fail_record(target, *args):
        if target == desktop.RECORD_PATH:
            raise OSError("disk full")
        real(target, *args)

    monkeypatch.setattr(desktop, "_atomic_bytes", fail_record)
    assert command("on").exit_code == 1
    assert path.read_bytes() == before
    assert stat.S_IMODE(path.stat().st_mode) == original_mode
    assert not desktop.RECORD_PATH.exists()


def test_rollback_preserves_concurrent_user_edit(device, monkeypatch):
    real = desktop._atomic_bytes
    external = b'{"user": "new edit"}'

    def fail_record(target, *args):
        if target == desktop.RECORD_PATH:
            desktop.hooks_path().write_bytes(external)
            raise OSError("write failed")
        real(target, *args)

    monkeypatch.setattr(desktop, "_atomic_bytes", fail_record)
    assert command("on").exit_code == 1
    assert desktop.hooks_path().read_bytes() == external


def test_moving_home_removes_only_previous_owned_hook(device, monkeypatch):
    desktop.configure(device.state)
    old = desktop.hooks_path()
    home = device.root / "second-home"
    write_config(home)
    monkeypatch.setenv("CODEX_HOME", str(home))
    desktop.configure(device.state)
    assert json.loads(old.read_bytes())["hooks"]["PreToolUse"] == []
    assert len(json.loads(desktop.hooks_path().read_bytes())["hooks"]["PreToolUse"]) == 1
    assert command("off").exit_code == 0


def test_workspace_change_disables_without_enabling_new_workspace(device, capsys):
    desktop.configure(device.state)
    other = {**device.state, "workspace": "https://other.example"}
    desktop.refresh(other)
    assert desktop.status() == (False, False)
    assert "ug codex-desktop-smart-routing on" in " ".join(capsys.readouterr().out.split())
    write_config(device.home, other["workspace"])
    desktop.configure(other)
    assert desktop.status() == (True, True)
    assert "other.example" in desktop.hooks_path().read_text()


def test_dry_run_refresh_preserves_hooks_and_preference(device, monkeypatch):
    desktop.configure(device.state)
    before = desktop.hooks_path().read_bytes()
    preference = desktop.RECORD_PATH.read_bytes()
    monkeypatch.setattr(config_io, "_dry_run", True)
    desktop.refresh({**device.state, "workspace": "https://other.example"})
    assert desktop.hooks_path().read_bytes() == before
    assert desktop.RECORD_PATH.read_bytes() == preference


def test_native_catalog_precedence_excludes_cli_profile(device):
    for name, model in [("system", "system.ai.system"), ("managed", "system.ai.managed")]:
        catalog = device.root / f"{name}.json"
        catalog.write_text(json.dumps({"models": [{"slug": model, "visibility": "list"}]}))
        (device.root / f"{name}.toml").write_text(
            tomlkit.dumps({"model_catalog_json": str(catalog)})
        )
    (device.home / "ucode.config.toml").write_text('model_catalog_json = "wrong.json"')
    assert desktop.configured_native_models() == ["system.ai.managed"]
    (device.root / "managed.toml").unlink()
    assert desktop.configured_native_models() == [PARENT, CHILD]
    (device.home / "config.toml").unlink()
    assert desktop.configured_native_models() == ["system.ai.system"]


def test_native_ids_are_exact_after_mapping():
    configured = ["system.ai.gpt-6-1-sol", CHILD]
    assert desktop.native_compatible_models(configured, ["gpt-6.1-sol"]) == [configured[0]]
    assert desktop.native_compatible_models(configured, [configured[0]]) == []
    assert desktop.native_compatible_models(configured, [CHILD]) == [CHILD]


class _RoutingResponse:
    def __init__(self, payload: dict):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


@pytest.fixture
def routed(device, monkeypatch):
    desktop.configure(device.state)
    requests = []

    def urlopen(request, timeout):
        requests.append(
            {
                "url": request.full_url,
                "headers": {name.lower(): value for name, value in request.header_items()},
                "body": json.loads(request.data),
                "timeout": timeout,
            }
        )
        return _RoutingResponse(
            {
                "route_selection": [{"route_option": {"model": CHILD, "harness": "codex"}}],
                "rationale": "selected",
            }
        )

    monkeypatch.setattr(cli, "_router_hook_token", lambda *args: "synthetic-token")
    monkeypatch.setattr(routing.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(routing, "DECISIONS_PATH", device.root / "decisions.jsonl")
    # Session logging has its own separately tested writer; keep this component in its temp home.
    from ucode.smart_routing import session_log

    monkeypatch.setattr(session_log, "append_decision", lambda *args, **kwargs: None)
    return requests


def test_real_native_payload_routes_using_transcript_and_preserves_input(
    device, routed, monkeypatch
):
    monkeypatch.setenv("ROUTER_POLICIES_VERSION", "parent_policy")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    payload = transcript(device)
    parent = (device.home / "config.toml").read_bytes()
    result = invoke_hook(payload)
    assert result.exit_code == 0, result.output
    updated = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]
    assert_visible_spawn(updated, payload["tool_input"], CHILD)
    assert len(routed) == 1
    request = routed[0]
    assert request["url"] == WS + routing.ROUTING_PATH
    assert request["headers"]["authorization"] == "Bearer synthetic-token"
    assert request["headers"]["x-databricks-workspace-id"] == "123"
    assert request["body"] == {
        "route_options": [{"model": CHILD, "harness": "codex"}],
        "task": {"prompt": payload["tool_input"]["message"]},
        "route_selector": {"router_name": routing.routing.ROUTER_NAME},
    }
    assert (device.home / "config.toml").read_bytes() == parent


@pytest.mark.parametrize(
    ("parent", "version", "tool"),
    [
        (PARENT, "v1", "multi_agent_v1.spawn_agent"),
        ("gpt-6.1-sol", "v2", "spawn_agent"),
        ("ai_devtools_prod.default.gpt-6-1-sol", "v2", "spawn_agent"),
        ("system.ai.gpt-6-1-sol", "v2", "collaborationspawn_agent"),
    ],
)
def test_native_protocols_route_at_http_boundary(device, routed, parent, version, tool):
    write_config(device.home, models=[parent, CHILD])
    device.state["codex_models"] = [CHILD]
    desktop.configure(device.state)
    payload = transcript(device, version=version, model=parent)
    payload["tool_name"] = tool
    original = {
        "message": "Read the project manifest and report its package name.",
        "task_name": "read_manifest",
        "agent_type": "research",
        "fork_turns": "none",
        "environment_ids": ["opaque-native-environment-id"],
    }
    if version == "v1":
        original.pop("fork_turns")
        original.pop("environment_ids")
        original["fork_context"] = False
    payload["tool_input"] = original
    result = invoke_hook(payload)
    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    assert_visible_spawn(output["hookSpecificOutput"]["updatedInput"], original, CHILD)
    assert output["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert CHILD in output["systemMessage"]
    assert len(routed) == 1
    assert routed[0]["body"]["task"] == {"prompt": original["message"]}
    assert routed[0]["body"]["route_options"] == [{"model": CHILD, "harness": "codex"}]
    assert routed[0]["headers"]["authorization"] == "Bearer synthetic-token"
    assert routed[0]["headers"]["x-databricks-workspace-id"] == "123"
    decision = json.loads(routing.DECISIONS_PATH.read_text())
    assert decision["requested_model"] == CHILD
    assert payload["model"] == parent


def test_hook_diagnostic_records_native_guard_without_prompt_or_session_id(device, routed):
    payload = transcript(device, origin="Codex CLI", session="private-session-id")
    payload["session_id"] = "private-session-id"
    payload["tool_name"] = "collaborationspawn_agent"
    payload["tool_input"]["message"] = "PRIVATE PROMPT CONTENT"
    hooks_before = desktop.hooks_path().read_bytes()
    result = invoke_installed_hook_process(payload)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert desktop.hooks_path().read_bytes() == hooks_before

    diagnostic = CliRunner().invoke(cli.app, ["codex-desktop-routing-diagnostics"])
    assert diagnostic.exit_code == 0, diagnostic.output
    report = json.loads(diagnostic.stdout)
    assert report["events"][-1]["stage"] == "runtime_guard"
    assert report["events"][-1]["reason"] == "routing_binding_or_ownership_mismatch"
    assert report["events"][-1]["tool"] == "collaborationspawn_agent"
    assert report["events"][-1]["session"] == hashlib.sha256(b"private-session-id").hexdigest()[:12]
    assert "private-session-id" not in diagnostic.stdout
    assert "PRIVATE PROMPT CONTENT" not in diagnostic.stdout


def test_hook_diagnostic_records_error_type_only_and_bounds_history(device, routed, monkeypatch):
    payload = transcript(device, session="private-session-id")
    payload["session_id"] = "private-session-id"
    payload["tool_name"] = "collaborationspawn_agent"
    payload["tool_input"]["message"] = "PRIVATE PROMPT CONTENT"

    def token_failure(*args, **kwargs):
        raise RuntimeError("PRIVATE TOKEN VALUE")

    monkeypatch.setattr(cli, "_router_hook_token", token_failure)
    result = invoke_hook(payload)
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    error_event = desktop.hook_diagnostics()["events"][-1]
    assert error_event["stage"] == "authentication", error_event
    assert error_event["outcome"] == "error"
    assert error_event["reason"] == "exception"
    assert error_event["exception"] == "RuntimeError"

    for _ in range(desktop.HOOK_DIAGNOSTIC_LIMIT + 2):
        desktop._append_hook_diagnostic(
            {}, stage="router", outcome="fallback", reason="router_returned_no_selection"
        )
    diagnostic = CliRunner().invoke(cli.app, ["codex-desktop-routing-diagnostics"])
    assert diagnostic.exit_code == 0, diagnostic.output
    report = json.loads(diagnostic.stdout)
    assert len(report["events"]) == desktop.HOOK_DIAGNOSTIC_LIMIT
    assert report["events"][-1]["stage"] == "router"
    assert "PRIVATE TOKEN VALUE" not in diagnostic.stdout
    assert "PRIVATE PROMPT CONTENT" not in diagnostic.stdout
    if os.name != "nt":
        assert desktop._hook_diagnostics_path().stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("choice", ["absent", "null", "explicit", "off", "http-error"])
def test_namespaced_v2_hook_routes_through_loopback_http(device, monkeypatch, choice):
    """Source-derived native 0.177.4 payload, not a captured native transport replay."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from ucode.smart_routing import session_log

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            requests.append(
                {
                    "path": self.path,
                    "body": json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                    "authorization": self.headers.get("Authorization"),
                    "workspace_id": self.headers.get("X-Databricks-Workspace-Id"),
                }
            )
            response = json.dumps(
                {
                    "route_selection": [{"route_option": {"model": CHILD, "harness": "codex"}}],
                    "rationale": "selected",
                }
            ).encode()
            self.send_response(503 if choice == "http-error" else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        workspace = f"http://127.0.0.1:{server.server_port}"
        parent = "system.ai.gpt-6-1-sol"
        write_config(device.home, workspace=workspace, models=[parent, CHILD])
        device.state.update(workspace=workspace, codex_models=[CHILD])
        desktop.configure(device.state)
        payload = transcript(device, version="v2", model=parent)
        payload["tool_name"] = "collaborationspawn_agent"
        payload["tool_input"] = {
            "task_name": "read_manifest",
            "message": "Read the project manifest.",
            "fork_turns": "none",
        }
        if choice in {"null", "explicit"}:
            payload["tool_input"]["model"] = CHILD if choice == "explicit" else None
        group = json.loads(desktop.hooks_path().read_bytes())["hooks"]["PreToolUse"][0]
        assert re.fullmatch(group["matcher"], payload["tool_name"])
        before = copy.deepcopy(payload)
        parent_config = (device.home / "config.toml").read_bytes()
        monkeypatch.setattr(cli, "_router_hook_token", lambda *args: "local-fixture-token")
        monkeypatch.setattr(routing, "DECISIONS_PATH", device.root / "decisions.jsonl")
        # Session logging is independently covered; the real route writer stays enabled.
        monkeypatch.setattr(session_log, "append_decision", lambda *args, **kwargs: None)
        if choice == "off":
            desktop.remove()
        result = invoke_hook(payload, workspace=workspace)
        assert result.exit_code == 0, result.output
        assert payload == before
        assert (device.home / "config.toml").read_bytes() == parent_config
        if choice in {"explicit", "off", "http-error"}:
            assert result.stdout == ""
            assert not routing.DECISIONS_PATH.exists()
        else:
            updated = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]
            assert_visible_spawn(updated, payload["tool_input"], CHILD)
            decision = json.loads(routing.DECISIONS_PATH.read_text())
            assert decision["requested_model"] == CHILD
            assert decision["session_id"] == payload["session_id"]
        assert len(requests) == (0 if choice in {"explicit", "off"} else 1)
        for request in requests:
            assert request["path"] == routing.ROUTING_PATH
            assert request["authorization"] == "Bearer local-fixture-token"
            assert request["workspace_id"] == "123"
            assert request["body"]["task"] == {"prompt": payload["tool_input"]["message"]}
            assert request["body"]["route_options"] == [{"model": CHILD, "harness": "codex"}]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


@pytest.mark.parametrize("layer", ["user", "managed"])
@pytest.mark.parametrize(
    ("namespace", "tool_name"),
    [("team_agents", "team_agentsspawn_agent"), ("multi_agent_v1", "spawn_agent")],
)
def test_v2_hook_uses_effective_native_namespace_without_accepting_other_prefixes(
    device, routed, layer, namespace, tool_name
):
    path = device.home / "config.toml" if layer == "user" else device.root / "managed.toml"
    document = tomlkit.parse(path.read_text())
    document["features"] = {"multi_agent_v2": {"tool_namespace": namespace}}
    path.write_text(tomlkit.dumps(document))
    desktop.configure(device.state)
    payload = transcript(device, version="v2")
    payload["tool_name"] = tool_name
    group = json.loads(desktop.hooks_path().read_bytes())["hooks"]["PreToolUse"][0]
    assert re.fullmatch(group["matcher"], payload["tool_name"])
    assert not re.fullmatch(group["matcher"], "collaborationspawn_agent")
    if namespace == "multi_agent_v1":
        assert not re.fullmatch(group["matcher"], "multi_agent_v1spawn_agent")
    result = invoke_hook(payload)
    assert result.exit_code == 0, result.output
    updated = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]
    assert_visible_spawn(updated, payload["tool_input"], CHILD)
    assert routed


@pytest.mark.parametrize(
    "tool",
    [
        "mcp__customspawn_agent",
        "otherspawn_agent",
        "collaboration.spawn_agent",
        "collaboration__spawn_agent",
    ],
)
def test_v2_hook_rejects_unconfigured_spawn_names_before_auth(device, routed, monkeypatch, tool):
    payload = transcript(device, version="v2")
    payload["tool_name"] = tool
    monkeypatch.setattr(
        cli, "_router_hook_token", lambda *args: pytest.fail("unconfigured tool authenticated")
    )
    result = invoke_hook(payload)
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert not routed
    assert not routing.DECISIONS_PATH.exists()


def test_v2_namespace_edit_during_selection_preserves_native_input(device, routed, monkeypatch):
    payload = transcript(device, version="v2")
    payload["tool_name"] = "collaborationspawn_agent"
    urlopen = routing.urllib.request.urlopen

    def select_then_change_namespace(request, timeout):
        response = urlopen(request, timeout=timeout)
        path = device.home / "config.toml"
        document = tomlkit.parse(path.read_text())
        document["features"] = {"multi_agent_v2": {"tool_namespace": "different"}}
        path.write_text(tomlkit.dumps(document))
        return response

    monkeypatch.setattr(routing.urllib.request, "urlopen", select_then_change_namespace)
    original = copy.deepcopy(payload)
    result = invoke_hook(payload)
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert len(routed) == 1
    assert payload == original
    assert not routing.DECISIONS_PATH.exists()


def test_upgrade_replaces_owned_v1_only_matcher_without_changing_native_approval(device, routed):
    path = desktop.hooks_path()
    hooks = json.loads(path.read_bytes())
    old_group = hooks["hooks"]["PreToolUse"][0]
    old_group["matcher"] = "^spawn_agent$|^multi_agent_v1\\.spawn_agent$"
    path.write_text(json.dumps(hooks))
    record = json.loads(desktop.RECORD_PATH.read_bytes())
    record["group"] = old_group
    desktop.RECORD_PATH.write_text(json.dumps(record))
    config_path = device.home / "config.toml"
    config = tomlkit.parse(config_path.read_text())
    saved_approval = {"native-handler-key": {"enabled": True, "trusted_hash": "native-owned"}}
    config["hooks"] = {"state": saved_approval}
    config_path.write_text(tomlkit.dumps(config))
    desktop.configure(device.state)
    group = json.loads(path.read_bytes())["hooks"]["PreToolUse"][0]
    assert re.fullmatch(group["matcher"], "collaborationspawn_agent")
    assert tomlkit.parse(config_path.read_text())["hooks"]["state"].unwrap() == saved_approval
    assert desktop.status().hook_installed


@pytest.mark.parametrize(
    ("selected", "native"),
    [
        ("system.ai.gpt-6-1-sol", "gpt-6.1-sol"),
        ("ai_devtools_prod.default.gpt-6-1-sol", "ai_devtools_prod.default.gpt-6-1-sol"),
    ],
)
def test_v2_routes_selected_model_with_exact_native_identity(
    device, routed, monkeypatch, selected, native
):
    parent = "ai_devtools_prod.default.parent"
    write_config(device.home, models=[parent, native])
    device.state["codex_models"] = [selected]
    desktop.configure(device.state)
    payload = transcript(device, version="v2", model=parent)
    payload["tool_input"] = {
        "message": "Read the project manifest.",
        "task_name": "read_manifest",
        "fork_turns": "none",
    }
    requests = []

    def select(request, timeout):
        requests.append(json.loads(request.data))
        return _RoutingResponse(
            {
                "route_selection": [{"route_option": {"model": selected, "harness": "codex"}}],
                "rationale": "selected",
            }
        )

    monkeypatch.setattr(routing.urllib.request, "urlopen", select)
    result = invoke_hook(payload, model=selected)
    assert result.exit_code == 0, result.output
    updated = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]
    assert_visible_spawn(updated, payload["tool_input"], native)
    assert requests[0]["route_options"] == [{"model": selected, "harness": "codex"}]
    decision = json.loads(routing.DECISIONS_PATH.read_text())
    assert decision["router_model"] == selected
    assert decision["requested_model"] == native


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize("fallback", ["ciphertext", "explicit", "off", "http-error"])
def test_native_protocol_fallback_preserves_spawn(device, routed, monkeypatch, version, fallback):
    from urllib.error import HTTPError

    payload = transcript(device, version=version)
    payload["tool_input"] = {
        "message": "Read the project manifest.",
        "task_name": "read_manifest",
        **({"fork_turns": "none"} if version == "v2" else {"fork_context": False}),
    }
    if fallback == "ciphertext":
        payload["tool_input"]["message"] = "gAAAAAnative_opaque_ciphertext=="
    elif fallback == "explicit":
        payload["tool_input"]["model"] = CHILD
    elif fallback == "off":
        desktop.remove()
    else:

        def unavailable(request, timeout):
            raise HTTPError(request.full_url, 503, "unavailable", {}, None)

        monkeypatch.setattr(routing.urllib.request, "urlopen", unavailable)
    original = copy.deepcopy(payload)
    result = invoke_hook(payload)
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert not routing.DECISIONS_PATH.exists()
    assert payload == original
    assert not routed


def test_routed_desktop_notice_is_compact_and_reason_stays_logged(device, routed):
    payload = transcript(device)
    payload["tool_input"]["message"] = "Read /tmp/日本語.txt.\nReturn only its contents: café.\n"
    original = copy.deepcopy(payload["tool_input"])
    result = invoke_hook(payload)
    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    notice = output["systemMessage"]
    assert notice == f"Smart Router · Selected: {CHILD}"
    assert "\n" not in notice
    assert all(border not in notice for border in "┌┐└┘│─")
    assert output["hookSpecificOutput"]["permissionDecisionReason"] == notice
    assert_visible_spawn(output["hookSpecificOutput"]["updatedInput"], original, CHILD)
    assert payload["tool_input"] == original
    decision = json.loads(routing.DECISIONS_PATH.read_text())
    assert decision["rationale"] == "selected"
    assert decision["task_sha256"] == hashlib.sha256(original["message"].encode()).hexdigest()
    assert decision["task_length"] == len(original["message"])


def assert_visible_spawn(updated, original, model):
    label, separator, assignment = updated["message"].partition("\n\n")
    assert label == f"Smart Router · Selected: {model}"
    assert separator and assignment == original["message"]
    assert {k: v for k, v in updated.items() if k != "message"} == {
        **{k: v for k, v in original.items() if k != "message"},
        "model": model,
    }


def test_explicit_child_model_keeps_native_choice_without_classification(device, routed):
    payload = transcript(device)
    payload["tool_input"]["model"] = PARENT
    parent = (device.home / "config.toml").read_bytes()
    result = invoke_hook(payload)
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert not routed
    assert (device.home / "config.toml").read_bytes() == parent


def test_desktop_routing_is_independent_of_cli_model_pins(device, routed, monkeypatch):
    from ucode.smart_routing import orchestrator

    monkeypatch.setattr(
        orchestrator,
        "pinned_pick",
        lambda *a, **k: routing.RoutingDecision(
            model=PARENT, rationale="CLI pin", raw_rationale="CLI pin"
        ),
    )
    payload = transcript(device)
    result = invoke_hook(payload)
    assert result.exit_code == 0, result.output
    updated = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]
    assert_visible_spawn(updated, payload["tool_input"], CHILD)
    assert routed


@pytest.mark.parametrize(
    "change",
    [
        "cli",
        "cli-malformed-config",
        "v3",
        "session",
        "provider",
        "model",
        "missing",
        "corrupt",
        "project",
        "workspace",
        "profile",
        "encoded",
        "catalog",
        "off",
        "argv-host",
        "argv-profile",
        "argv-workspace-id",
        "argv-model",
    ],
)
def test_unsupported_contexts_never_authenticate(device, monkeypatch, change):
    desktop.configure(device.state)
    payload = transcript(device)
    if change in {"cli", "cli-malformed-config", "v3", "session", "provider"}:
        options = {
            "cli": {"origin": "codex_cli_rs"},
            "cli-malformed-config": {"origin": "codex_cli_rs"},
            "v3": {"version": "v3"},
            "session": {"session": "other"},
            "provider": {"provider": "OpenAI"},
        }
        payload = transcript(device, **options[change])
        if change == "cli-malformed-config":
            (device.home / "config.toml").write_text("invalid = [")
    elif change == "model":
        payload["model"] = "unknown"
    elif change == "missing":
        Path(payload["transcript_path"]).unlink()
    elif change == "corrupt":
        Path(payload["transcript_path"]).write_text("bad json")
    elif change == "project":
        (device.work / ".codex").mkdir()
        (device.work / ".codex" / "config.toml").write_text('model_provider = "Other"')
    elif change == "workspace":
        device.state["workspace"] = "https://other.example"
    elif change == "profile":
        device.state["profile"] = "other"
    elif change == "encoded":
        payload["tool_input"] = {"message": {"ciphertext": "encrypted"}, "task_name": "unchanged"}
    elif change == "catalog":
        (device.home / "models.json").write_text("bad")
    elif change == "off":
        desktop.remove()
    argv_overrides = {
        "argv-host": {"workspace": "https://other.example"},
        "argv-profile": {"profile": "other"},
        "argv-workspace-id": {"workspace_id": "456"},
        "argv-model": {"model": PARENT},
    }
    monkeypatch.setattr(cli, "_router_hook_token", lambda *a: pytest.fail("unexpected auth"))
    result = invoke_hook(payload, **argv_overrides.get(change, {}))
    assert result.exit_code == 0, result.output
    assert result.stdout == ""


def test_router_failure_does_not_stamp_or_rewrite_input(device, routed, monkeypatch):
    payload = transcript(device)
    payload["tool_input"]["task_name"] = "original"
    calls = []

    def unavailable(*args, **kwargs):
        calls.append((args, kwargs))
        return None, "unavailable"

    monkeypatch.setattr(routing, "request_routing_decision", unavailable)
    result = invoke_hook(payload)
    assert result.exit_code == 0 and result.stdout == ""
    assert calls
    assert payload["tool_input"]["task_name"] == "original"
    original = copy.deepcopy(payload["tool_input"])
    assert (
        routing.route_pre_tool_use(
            payload,
            workspace=WS,
            token="synthetic-token",
            available_models=[CHILD],
            native_models=[PARENT, CHILD],
            subagent_only=True,
        )
        is None
    )
    assert payload["tool_input"] == original


def test_router_cannot_emit_native_unknown_model(device, routed, monkeypatch):
    calls = []

    def choose(*args, **kwargs):
        calls.append((args, kwargs))
        return routing.RoutingDecision(
            model="system.ai.gpt-6-1-sol",
            rationale="selected",
            raw_rationale="selected",
            route_options=((CHILD, "codex"),),
        ), None

    monkeypatch.setattr(routing, "request_routing_decision", choose)
    result = invoke_hook(transcript(device))
    assert result.exit_code == 0 and result.stdout == ""
    assert calls


def test_selector_reaches_token_request(device, routed, monkeypatch):
    from ucode.workspace import workspace_headers

    calls = []

    def token(host, *args):
        calls.append(host)
        assert workspace_headers(host)["X-Databricks-Workspace-Id"] == "123"
        return "synthetic-token"

    monkeypatch.setattr(cli, "_router_hook_token", token)
    assert invoke_hook(transcript(device)).exit_code == 0
    assert calls


@pytest.mark.parametrize("flags", [[], ["--user"], ["--global"]])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("switch_workspace", [False, True])
def test_configure_scope_preserves_opt_in_boundary(
    device, monkeypatch, flags, enabled, switch_workspace
):
    from ucode import managed_config, managed_files, published_agent_config
    from ucode.agents import codex

    managed_path = device.root / "managed-config.toml"
    monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)
    monkeypatch.setattr(codex, "managed_writes_allowed", lambda: True)
    monkeypatch.setattr(managed_files, "managed_files_supported", lambda: True)
    monkeypatch.setattr(managed_files, "managed_writes_allowed", lambda **k: True)

    def install(path, text):
        assert path.is_relative_to(device.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    monkeypatch.setattr(managed_files, "_privileged_replace", install)
    if enabled:
        desktop.configure(device.state)
    new_state = copy.deepcopy(device.state)
    if switch_workspace:
        new_state["workspace"] = "https://other.example"
    else:
        new_state["codex_models"] = [PARENT]
    policy_token_requests = []

    def policy_token(host, profile):
        policy_token_requests.append((host, profile))
        return "synthetic-token"

    def external_process(*args, **kwargs):
        pytest.fail(f"configure attempted an external process: {args}")

    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(subprocess, "Popen", external_process)
    monkeypatch.setattr(managed_config, "get_databricks_token", policy_token)
    monkeypatch.setattr(managed_config, "get_managed_config", lambda *a: (None, None))
    monkeypatch.setattr(cli, "install_databricks_cli", lambda: None)
    monkeypatch.setattr(cli, "ensure_bootstrap_dependencies", lambda *a, **k: None)
    monkeypatch.setattr(cli, "configure_shared_state", lambda *a, **k: copy.deepcopy(new_state))
    monkeypatch.setattr(cli, "check_gateway_endpoint", lambda *a, **k: True)
    monkeypatch.setattr(cli, "install_tool_binary", lambda *a, **k: True)
    monkeypatch.setattr(published_agent_config, "sign_in", lambda *a, **k: "synthetic-token")
    monkeypatch.setattr(published_agent_config, "fetch_published", lambda *a, **k: None)
    monkeypatch.setattr(codex, "agent_version", lambda *a, **k: "0.171.0")
    result = CliRunner().invoke(
        cli.app, ["configure", "--agents", "codex", "--workspace", WS, *flags]
    )
    assert result.exit_code == 0, result.output + "".join(
        traceback.format_exception(result.exception)
    )
    from ucode.state import load_state

    assert "codex" in load_state().get("available_tools", [])
    assert policy_token_requests
    assert all(request == (new_state["workspace"], "eng") for request in policy_token_requests)
    if not enabled:
        assert not desktop.RECORD_PATH.exists()
        assert not desktop.hooks_path().exists()
    else:
        stays_enabled = not switch_workspace or flags == ["--global"]
        assert desktop.status() == ((True, True) if stays_enabled else (False, False))
        if stays_enabled:
            group = json.loads(desktop.hooks_path().read_bytes())["hooks"]["PreToolUse"][0]
            argv = shlex.split(group["hooks"][0]["command"])
            offered = [argv[index + 1] for index, arg in enumerate(argv) if arg == "--model"]
            assert offered == ([CHILD] if flags == ["--global"] else [PARENT])


def test_revert_desktop_disables_and_removes_hook(device, monkeypatch):
    from ucode.agents.desktop import setup

    desktop.configure(device.state)
    for name in ("revert_claude_code_plugin", "revert_claude_cowork", "revert_claude_desktop_mdm"):
        monkeypatch.setattr(setup, name, lambda: "unchanged")
    monkeypatch.setattr(setup, "claude_desktop_directory", lambda: None)
    assert setup.revert_desktop() == "removed"
    assert desktop.status() == (False, False)
    assert not desktop.RECORD_PATH.exists()


def test_revert_desktop_retains_disabled_record_for_an_edited_hook(device, monkeypatch):
    from ucode.agents.desktop import setup

    desktop.configure(device.state)
    for name in ("revert_claude_code_plugin", "revert_claude_cowork", "revert_claude_desktop_mdm"):
        monkeypatch.setattr(setup, name, lambda: "unchanged")
    monkeypatch.setattr(setup, "claude_desktop_directory", lambda: None)
    hooks_path = desktop.hooks_path()
    document = json.loads(hooks_path.read_bytes())
    document["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"] = 99
    hooks_path.write_text(json.dumps(document))
    edited_hooks = hooks_path.read_bytes()

    assert setup.revert_desktop() == "removed"
    assert desktop.status() == (False, False)
    assert desktop.RECORD_PATH.exists()
    assert hooks_path.read_bytes() == edited_hooks


def test_revert_desktop_cleanup_failure_keeps_disabled_record_for_retry(device, monkeypatch):
    from ucode.agents.desktop import setup

    desktop.configure(device.state)
    for name in ("revert_claude_code_plugin", "revert_claude_cowork", "revert_claude_desktop_mdm"):
        monkeypatch.setattr(setup, name, lambda: "unchanged")
    monkeypatch.setattr(setup, "claude_desktop_directory", lambda: None)
    hooks_path = desktop.hooks_path()
    owned_hooks = hooks_path.read_bytes()
    hooks_path.write_text("invalid JSON")

    assert setup.revert_desktop() == "failed"
    assert desktop.RECORD_PATH.exists()
    monkeypatch.setattr(
        cli, "_router_hook_token", lambda *a: pytest.fail("disabled hook authenticated")
    )
    result = invoke_hook(transcript(device))
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    hooks_path.write_bytes(owned_hooks)
    assert setup.revert_desktop() == "removed"
    assert not desktop.RECORD_PATH.exists()


def test_saved_native_profile_is_rejected_without_writes(device):
    with (device.home / "config.toml").open("a") as output:
        output.write('\n[profiles.special]\nmodel = "other"\n')
    document = tomlkit.parse((device.home / "config.toml").read_text())
    document["profile"] = "special"
    (device.home / "config.toml").write_text(tomlkit.dumps(document))
    assert command("on").exit_code == 1
    assert not desktop.hooks_path().exists()


def test_missing_recent_context_does_not_authenticate(device, monkeypatch):
    desktop.configure(device.state)
    payload = transcript(device)
    with Path(payload["transcript_path"]).open("a") as output:
        output.write(
            json.dumps({"type": "event_msg", "payload": "x" * desktop.TRANSCRIPT_TAIL_LIMIT})
        )
    monkeypatch.setattr(
        cli, "_router_hook_token", lambda *a: pytest.fail("missing context authenticated")
    )
    result = invoke_hook(payload)
    assert result.exit_code == 0 and result.stdout == ""


def test_old_thread_cannot_route_to_new_workspace_configuration(device, monkeypatch):
    payload = transcript(device)
    path = Path(payload["transcript_path"])
    lines = path.read_text().splitlines()
    document = json.loads(lines[0])
    document["payload"]["timestamp"] = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    path.write_text("\n".join([json.dumps(document), *lines[1:]]) + "\n")
    desktop.configure(device.state)
    monkeypatch.setattr(
        cli, "_router_hook_token", lambda *a: pytest.fail("old thread authenticated")
    )
    result = invoke_hook(payload)
    assert result.exit_code == 0 and result.stdout == ""


def test_enabled_but_missing_hook_status_offers_recovery(device):
    desktop.configure(device.state)
    desktop.hooks_path().unlink()
    result = command("status")
    assert result.exit_code == 0
    assert "preference: on" in result.stdout
    assert "absent or edited" in result.stdout
    output = " ".join(result.stdout.split())
    assert "Run ug codex-desktop-smart-routing on" in output


@pytest.mark.parametrize("dynamic_workspace", ["123", "456"])
def test_dynamic_workspace_selector_refuses_configure_without_writes(
    device, monkeypatch, dynamic_workspace
):
    document = tomlkit.parse((device.home / "config.toml").read_text())
    provider = document["model_providers"]["Databricks"]
    provider["env_http_headers"] = {"X-Databricks-Workspace-Id": "CODEX_WORKSPACE"}
    (device.home / "config.toml").write_text(tomlkit.dumps(document))
    monkeypatch.setenv("CODEX_WORKSPACE", dynamic_workspace)
    paths = [desktop.hooks_path(), desktop.RECORD_PATH]
    before = [path.read_bytes() if path.exists() else None for path in paths]
    result = command("on")
    assert result.exit_code == 1
    assert [path.read_bytes() if path.exists() else None for path in paths] == before


def test_ambiguous_workspace_selector_refuses_configure(device):
    document = tomlkit.parse((device.home / "config.toml").read_text())
    document["model_providers"]["Databricks"]["http_headers"] = {
        "X-Databricks-Workspace-Id": "123",
        "x-databricks-workspace-id": "123",
    }
    (device.home / "config.toml").write_text(tomlkit.dumps(document))
    result = command("on")
    assert result.exit_code == 1
    assert not desktop.RECORD_PATH.exists()
    assert not desktop.hooks_path().exists()


def test_selector_refuses_configure_without_saved_workspace_id(device, monkeypatch):
    document = tomlkit.parse((device.home / "config.toml").read_text())
    document["model_providers"]["Databricks"]["http_headers"] = {"X-Databricks-Org-Id": "456"}
    (device.home / "config.toml").write_text(tomlkit.dumps(document))
    state = dict(device.state)
    state.pop("workspace_id")
    monkeypatch.setattr(cli, "load_state", lambda: state)
    result = command("on")
    assert result.exit_code == 1
    assert not desktop.RECORD_PATH.exists()
    assert not desktop.hooks_path().exists()


def test_unrelated_dynamic_token_header_remains_supported(device):
    document = tomlkit.parse((device.home / "config.toml").read_text())
    document["model_providers"]["Databricks"]["env_http_headers"] = {"Authorization": "CODEX_TOKEN"}
    (device.home / "config.toml").write_text(tomlkit.dumps(document))
    assert command("on").exit_code == 0


def test_runtime_rejects_dynamic_workspace_selector_without_auth(device, monkeypatch):
    desktop.configure(device.state)
    payload = transcript(device)
    document = tomlkit.parse((device.home / "config.toml").read_text())
    document["model_providers"]["Databricks"]["env_http_headers"] = {
        "X-Databricks-Workspace-Id": "CODEX_WORKSPACE"
    }
    (device.home / "config.toml").write_text(tomlkit.dumps(document))
    monkeypatch.setenv("CODEX_WORKSPACE", "456")
    monkeypatch.setattr(
        cli, "_router_hook_token", lambda *a: pytest.fail("dynamic selector authenticated")
    )
    result = invoke_hook(payload)
    assert result.exit_code == 0 and result.stdout == ""


def test_catalog_change_requires_explicit_reconfigure(device, monkeypatch):
    desktop.configure(device.state)
    payload = transcript(device)
    write_config(device.home, models=[PARENT, CHILD, "system.ai.glm-5-3"])
    monkeypatch.setattr(
        cli, "_router_hook_token", lambda *a: pytest.fail("changed catalog authenticated")
    )
    result = invoke_hook(payload)
    assert result.exit_code == 0 and result.stdout == ""


@pytest.mark.parametrize(
    "failure",
    [
        None,
        RuntimeError("auth unavailable"),
        OSError("auth failed"),
        KeyError("malformed auth state"),
        AttributeError("malformed auth response"),
    ],
)
def test_auth_failure_preserves_native_request(device, routed, monkeypatch, failure):
    calls = []

    def token(*args):
        calls.append(args)
        if failure is not None:
            raise failure
        return None

    monkeypatch.setattr(cli, "_router_hook_token", token)
    result = invoke_hook(transcript(device))
    assert result.exit_code == 0 and result.stdout == ""
    assert calls
    assert not routed


@pytest.mark.parametrize("missing", ["client_id", "redirect_url", "scopes"])
def test_malformed_custom_oauth_preserves_native_delegation(device, monkeypatch, missing):
    from ucode import custom_oauth

    device.state["custom_oauth"] = {
        "profile": "eng",
        "client_id": "test-client",
        "redirect_url": "http://localhost:8020/callback",
        "scopes": ["all-apis"],
    }
    device.state["custom_oauth"].pop(missing)
    desktop.configure(device.state)
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.delenv("OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "load_full_state", lambda: {"workspaces": {WS: device.state}})
    monkeypatch.setattr(
        custom_oauth,
        "get_custom_client_token",
        lambda *a, **k: pytest.fail("malformed OAuth attempted authentication"),
    )
    token_loader = cli._router_hook_token
    token_calls = []

    def token(*args):
        token_calls.append(args)
        return token_loader(*args)

    monkeypatch.setattr(cli, "_router_hook_token", token)
    result = invoke_hook(transcript(device))
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert result.stderr == ""
    assert token_calls


@pytest.mark.parametrize("stage", ["state", "route"])
def test_unexpected_helper_failure_preserves_native_request(device, routed, monkeypatch, stage):
    calls = []

    def broken(*args, **kwargs):
        calls.append(stage)
        raise AttributeError("private helper detail")

    if stage == "state":
        monkeypatch.setattr(cli, "load_state", broken)
    else:
        monkeypatch.setattr(desktop, "route_pre_tool_use", broken)
    result = invoke_hook(transcript(device))
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert result.stderr == ""
    assert calls == [stage]


def test_changed_refresh_announces_fresh_conversation_and_rejects_old_thread(
    device, routing_clock, monkeypatch, capsys
):
    desktop.configure(device.state)
    payload = transcript(device, created_at=datetime.fromtimestamp(routing_clock.now, UTC))
    new_model = "system.ai.glm-5-3"
    device.state["codex_models"].append(new_model)
    write_config(device.home, models=[PARENT, CHILD, new_model])
    routing_clock.now += 60
    desktop.refresh(device.state)
    assert "fresh conversation" in capsys.readouterr().out.lower()
    monkeypatch.setattr(
        cli, "_router_hook_token", lambda *a: pytest.fail("old thread authenticated after refresh")
    )
    argv = installed_hook_argv()
    result = CliRunner().invoke(cli.app, argv[3:], input=json.dumps(payload))
    assert result.exit_code == 0, result.output
    assert result.stdout == ""


def test_unchanged_refresh_keeps_existing_threads_without_restart_notice(
    device, routing_clock, routed, capsys
):
    payload = transcript(device, created_at=datetime.fromtimestamp(routing_clock.now, UTC))
    routing_clock.now += 60
    desktop.refresh(device.state)
    assert "fresh conversation" not in capsys.readouterr().out.lower()
    result = invoke_hook(payload)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["model"] == CHILD
    assert routed


@pytest.mark.parametrize("change", ["provider", "no-candidates", "profile", "toml", "catalog"])
def test_refresh_disables_incompatible_native_configuration(device, capsys, change):
    desktop.configure(device.state)
    if change == "provider":
        write_config(device.home, workspace="https://other.example")
    elif change == "no-candidates":
        write_config(device.home, models=[PARENT])
    elif change == "catalog":
        (device.home / "models.json").write_text("bad json")
    elif change == "toml":
        (device.home / "config.toml").write_text("invalid = [")
    else:
        doc = tomlkit.parse((device.home / "config.toml").read_text())
        doc["profile"] = "special"
        (device.home / "config.toml").write_text(tomlkit.dumps(doc))
    desktop.refresh(device.state)
    assert desktop.status() == (False, False)
    assert "ug codex-desktop-smart-routing on" in " ".join(capsys.readouterr().out.split())
    assert command("on").exit_code == 1


@pytest.mark.parametrize("failure", ["record", "hooks", "lock", "profile", "no-candidates"])
def test_real_codex_configure_survives_routing_refresh_failure(
    device, monkeypatch, capsys, failure
):
    from ucode.agents import codex
    from ucode.state import load_state

    desktop.configure(device.state)
    if failure == "record":
        desktop.RECORD_PATH.write_text("invalid json")
    elif failure == "hooks":
        desktop.hooks_path().write_text("invalid json")
    elif failure == "lock":

        def locked(*args, **kwargs):
            raise TimeoutError("routing lock busy")

        monkeypatch.setattr(desktop, "acquire_exclusive_file_lock", locked)
    elif failure == "profile":
        doc = tomlkit.parse((device.home / "config.toml").read_text())
        doc["profile"] = "special"
        (device.home / "config.toml").write_text(tomlkit.dumps(doc))
    else:
        device.state["codex_models"] = ["system.ai.unknown"]
    before = desktop.hooks_path().read_bytes()
    assert command("on").exit_code == 1
    monkeypatch.setattr(codex, "agent_version", lambda *a, **k: "0.171.0")
    monkeypatch.setattr(codex, "_explicit_configure", True)
    result = codex.write_tool_config(copy.deepcopy(device.state))
    assert result["workspace"] == WS
    assert load_state()["workspace"] == WS
    captured = capsys.readouterr()
    warning = " ".join((captured.out + captured.err).split())
    assert "ug codex-desktop-smart-routing on" in warning
    if failure in {"record", "hooks", "lock"}:
        assert desktop.hooks_path().read_bytes() == before
    else:
        assert desktop.status() == (False, False)


def test_refresh_does_not_hide_unexpected_native_failure(device, monkeypatch):
    desktop.configure(device.state)

    def broken(*args):
        raise TypeError("unexpected implementation failure")

    monkeypatch.setattr(desktop, "_native_config", broken)
    with pytest.raises(TypeError, match="unexpected implementation failure"):
        desktop.refresh(device.state)


@pytest.mark.parametrize("hook_state", ["edited", "missing"])
def test_refresh_disables_routing_when_owned_hook_is_edited_or_missing(
    device, monkeypatch, capsys, hook_state
):
    desktop.configure(device.state)
    path = desktop.hooks_path()
    document = json.loads(path.read_bytes())
    if hook_state == "edited":
        document["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"] = 99
    else:
        document["hooks"]["PreToolUse"].clear()
    path.write_text(json.dumps(document))
    user_hooks = path.read_bytes()
    monkeypatch.setattr(
        cli, "_router_hook_token", lambda *a: pytest.fail("unowned hook authenticated")
    )
    monkeypatch.setattr(
        routing,
        "request_routing_decision",
        lambda *a, **k: pytest.fail("unowned hook requested routing"),
    )

    result = invoke_hook(transcript(device))

    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert path.read_bytes() == user_hooks
    assert desktop.RECORD_PATH.exists()
    desktop.refresh(device.state)
    assert desktop.status() == (False, False)
    assert path.read_bytes() == user_hooks
    assert desktop.RECORD_PATH.exists()
    assert "ug codex-desktop-smart-routing on" in " ".join(capsys.readouterr().out.split())


def test_refresh_and_off_are_serialized_by_the_ownership_lock(device, monkeypatch):
    desktop.configure(device.state)
    eligibility_started = threading.Event()
    continue_refresh = threading.Event()
    off_lock_attempted = threading.Event()
    off_finished = threading.Event()
    refresh_finished = threading.Event()
    failures = []
    actual_provider_match = desktop._provider_matches
    actual_acquire = desktop.acquire_exclusive_file_lock

    def pause_refresh_eligibility(*args, **kwargs):
        if (
            threading.current_thread().name == "desktop-refresh"
            and not eligibility_started.is_set()
        ):
            eligibility_started.set()
            if not continue_refresh.wait(timeout=5):
                raise TimeoutError("refresh coordination timed out")
        return actual_provider_match(*args, **kwargs)

    def coordinate_lock_acquisition(handle, timeout=5):
        thread_name = threading.current_thread().name
        if thread_name == "desktop-off":
            off_lock_attempted.set()
        elif thread_name == "desktop-refresh" and eligibility_started.is_set():
            # The pre-serialization implementation reaches configure's lock here.
            if not off_finished.wait(timeout=5):
                raise TimeoutError("off did not complete before refresh reacquired its lock")
        return actual_acquire(handle, timeout=timeout)

    def run_refresh():
        try:
            desktop.refresh(device.state)
        except BaseException as exc:
            failures.append(exc)
        finally:
            refresh_finished.set()

    def run_off():
        try:
            desktop.remove()
        except BaseException as exc:
            failures.append(exc)
        finally:
            off_finished.set()

    monkeypatch.setattr(desktop, "_provider_matches", pause_refresh_eligibility)
    monkeypatch.setattr(desktop, "acquire_exclusive_file_lock", coordinate_lock_acquisition)
    refresh_thread = threading.Thread(target=run_refresh, name="desktop-refresh")
    off_thread = threading.Thread(target=run_off, name="desktop-off")
    refresh_thread.start()
    assert eligibility_started.wait(timeout=5)
    off_thread.start()
    assert off_lock_attempted.wait(timeout=5)
    continue_refresh.set()
    refresh_thread.join(timeout=5)
    off_thread.join(timeout=5)

    assert refresh_finished.is_set()
    assert off_finished.is_set()
    assert not refresh_thread.is_alive()
    assert not off_thread.is_alive()
    assert not failures
    assert desktop.status() == (False, False)


@pytest.mark.parametrize("layer", ["system", "user", "managed"])
def test_bom_native_toml_is_accepted_by_configure_runtime_and_refresh(device, monkeypatch, layer):
    native_config = (device.home / "config.toml").read_bytes()
    if layer == "system":
        path = desktop.codex_system_config_path()
    elif layer == "managed":
        path = desktop.codex_managed_config_path()
    else:
        path = device.home / "config.toml"
    path.write_bytes(b"\xef\xbb\xbf" + native_config)
    decisions = device.root / "decisions.jsonl"
    monkeypatch.setattr(cli, "_router_hook_token", lambda *a: "synthetic-token")
    monkeypatch.setattr(
        routing,
        "request_routing_decision",
        lambda *a, **k: (
            routing.RoutingDecision(
                model=CHILD,
                rationale="selected",
                raw_rationale="selected",
                route_options=((CHILD, "codex"),),
            ),
            None,
        ),
    )
    monkeypatch.setattr(routing, "DECISIONS_PATH", decisions)
    from ucode.smart_routing import session_log

    monkeypatch.setattr(session_log, "append_decision", lambda *a, **k: None)

    desktop.configure(device.state)
    assert desktop.status() == (True, True)
    result = invoke_hook(transcript(device))
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["model"] == CHILD
    desktop.refresh(device.state)
    assert desktop.status() == (True, True)


@pytest.mark.parametrize(
    "change",
    ["off", "off-on", "catalog", "workspace", "corrupt-record", "edited-hook", "missing-hook"],
)
def test_pending_route_cannot_audit_or_rewrite_after_invalidation(
    device, routed, monkeypatch, change
):
    from ucode.smart_routing import session_log

    payload = transcript(device)
    payload["tool_input"]["task_name"] = "original"
    session_decisions = []
    requests = []
    post_selection_hook_bytes = []
    monkeypatch.setattr(
        session_log, "append_decision", lambda *a, **k: session_decisions.append((a, k))
    )

    def select(*args, **kwargs):
        requests.append((args, kwargs))
        if change == "off":
            desktop.remove()
        elif change == "off-on":
            desktop.remove()
            next_opt_in = datetime.now(UTC).timestamp() + 1
            with monkeypatch.context() as clock:
                clock.setattr(desktop.time, "time", lambda: next_opt_in)
                desktop.configure(device.state)
        elif change == "catalog":
            write_config(device.home, models=[PARENT, CHILD, "system.ai.glm-5-3"])
        elif change == "workspace":
            device.state["workspace"] = "https://other.example"
        elif change in {"edited-hook", "missing-hook"}:
            hooks_path = desktop.hooks_path()
            hooks = json.loads(hooks_path.read_bytes())
            if change == "edited-hook":
                hooks["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"] = 99
            else:
                hooks["hooks"]["PreToolUse"].clear()
            hooks_path.write_text(json.dumps(hooks))
            post_selection_hook_bytes.append(hooks_path.read_bytes())
        else:
            desktop.RECORD_PATH.write_text("malformed json")
        return routing.RoutingDecision(
            model=CHILD,
            rationale="selected",
            raw_rationale="selected",
            route_options=((CHILD, "codex"),),
        ), None

    monkeypatch.setattr(routing, "request_routing_decision", select)
    result = invoke_hook(payload)
    assert requests
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert not routing.DECISIONS_PATH.exists()
    assert not session_decisions
    assert payload["tool_input"]["task_name"] == "original"
    if change in {"edited-hook", "missing-hook"}:
        assert desktop.hooks_path().read_bytes() == post_selection_hook_bytes[0]


@pytest.mark.parametrize(
    ("tool_name", "version"),
    [
        ("spawn_agent", "v1"),
        ("multi_agent_v1.spawn_agent", "v1"),
        ("collaborationspawn_agent", "v2"),
    ],
)
@pytest.mark.parametrize("state", ["enabled", "off", "router-failure"])
def test_installed_hook_dispatch_preserves_native_fallback(
    device, routed, monkeypatch, tool_name, version, state
):
    payload = transcript(device, version=version)
    payload["tool_name"] = tool_name
    group = json.loads(desktop.hooks_path().read_bytes())["hooks"]["PreToolUse"][0]
    assert re.fullmatch(group["matcher"], tool_name)
    argv = shlex.split(group["hooks"][0]["command"])
    assert Path(argv[0]) == Path(sys.executable).absolute()
    assert argv[1:3] == ["-m", "ucode.cli"]
    requests = []

    def unavailable(*args, **kwargs):
        requests.append((args, kwargs))
        return None, "unavailable"

    if state == "off":
        desktop.remove()
        monkeypatch.setattr(
            cli, "_router_hook_token", lambda *a: pytest.fail("disabled hook authenticated")
        )
    elif state == "router-failure":
        monkeypatch.setattr(routing, "request_routing_decision", unavailable)
    result = CliRunner().invoke(cli.app, argv[3:], input=json.dumps(payload))
    assert result.exit_code == 0, result.output
    if state == "enabled":
        assert routed
        updated = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]
        assert_visible_spawn(updated, payload["tool_input"], CHILD)
    else:
        assert result.stdout == ""
        assert not routed
        if state == "router-failure":
            assert requests
