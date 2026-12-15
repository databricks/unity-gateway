"""Execute Desktop's generated hook through Codex's default Windows command shell."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import sysconfig
import venv
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Native Windows hook shell")

WORKSPACE = "https://desktop-hook.invalid"
PROFILE = "Windows hook profile"
MODEL = "system.ai.kimi-k3-1-pro"
REPOSITORY = Path(__file__).resolve().parents[1]


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def run_python(device, *args: str, input_text: str = ""):
    return subprocess.run(
        [str(device.python), *args],
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=device.env,
        cwd=device.work,
        timeout=35,
    )


def run_windows_hook(device, payload: dict | str, *, help_requested: bool = False):
    command = device.handler["command_windows"]
    if help_requested:
        command += " --help"
    shell = device.env["COMSPEC"]
    # Codex command_runner.rs uses /C followed by raw_arg(format!(r#""{command_line}""#)).
    return subprocess.run(
        f'"{shell}" /C "{command}"',
        executable=shell,
        input=payload if isinstance(payload, str) else json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=device.env,
        cwd=device.work,
        creationflags=subprocess.CREATE_NO_WINDOW,
        timeout=35,
    )


@pytest.fixture(scope="module")
def spaced_python(tmp_path_factory):
    directory = tmp_path_factory.mktemp("desktop hook") / "Python runtime with spaces"
    venv.EnvBuilder(with_pip=False).create(directory)
    python = directory / "Scripts" / "python.exe"
    assert python.is_file()
    assert " " in str(python)
    return python


@pytest.fixture
def windows_hook(tmp_path, spaced_python):
    home = tmp_path / "User home with spaces"
    work = tmp_path / "Project with spaces"
    work.mkdir()
    temporary = tmp_path / "Temporary files"
    temporary.mkdir()
    system_root = os.environ["SystemRoot"]
    shell = Path(system_root) / "System32" / "cmd.exe"
    assert shell.is_file()
    env = {
        "SystemRoot": system_root,
        "WINDIR": system_root,
        "COMSPEC": str(shell),
        "PATH": str(spaced_python.parent),
        "USERPROFILE": str(home),
        "HOME": str(home),
        "APPDATA": str(home / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(home / "AppData" / "Local"),
        "ProgramData": str(tmp_path / "ProgramData"),
        "TEMP": str(temporary),
        "TMP": str(temporary),
        "CODEX_HOME": str(home / ".codex"),
        "DATABRICKS_CONFIG_FILE": str(home / ".databrickscfg"),
        "PYTHONPATH": os.pathsep.join(
            dict.fromkeys(
                [
                    str(REPOSITORY / "src"),
                    sysconfig.get_path("purelib"),
                    sysconfig.get_path("platlib"),
                ]
            )
        ),
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "NO_COLOR": "1",
        "TERM": "dumb",
        "COLUMNS": "120",
    }
    state_path = home / ".ucode" / "state.json"
    write_json(
        state_path,
        {
            "state_version": 3,
            "current_workspace": WORKSPACE,
            "workspaces": {WORKSPACE: {"profile": PROFILE, "codex_models": [MODEL]}},
        },
    )
    codex_home = home / ".codex"
    catalog = codex_home / "user-models.json"
    write_json(catalog, {"models": [{"slug": MODEL, "visibility": "list"}]})
    (codex_home / "config.toml").write_text(
        'model_provider = "Databricks"\n'
        f"model_catalog_json = {json.dumps(str(catalog))}\n"
        "[model_providers.Databricks]\n"
        f'base_url = "{WORKSPACE}/ai-gateway/codex/v1"\n',
        encoding="utf-8",
    )
    managed = Path(env["ProgramData"]) / "OpenAI" / "Codex" / "requirements.toml"
    managed.parent.mkdir(parents=True, exist_ok=True)
    managed.write_text(f"model_catalog_json = {json.dumps(str(catalog))}\n", encoding="utf-8")
    device = SimpleNamespace(
        python=spaced_python, env=env, work=work, home=home, state_path=state_path
    )
    result = run_python(device, "-m", "ucode.cli", "codex-desktop-smart-routing", "on")
    assert result.returncode == 0, result.stdout + result.stderr
    group = json.loads((codex_home / "hooks.json").read_text(encoding="utf-8"))["hooks"][
        "PreToolUse"
    ][0]
    device.handler = group["hooks"][0]
    transcript = codex_home / "sessions" / "rollout.jsonl"
    transcript.parent.mkdir()
    records = [
        {
            "type": "session_meta",
            "payload": {
                "id": "windows-hook",
                "timestamp": datetime.now(UTC).isoformat(),
                "originator": "Codex Desktop",
                "model_provider": "Databricks",
            },
        },
        {"type": "turn_context", "payload": {"model": MODEL, "multi_agent_version": "v1"}},
    ]
    transcript.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    device.payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "multi_agent_v1.spawn_agent",
        "tool_input": {"message": "Read the assigned file", "fork_context": False},
        "tool_use_id": "windows-call",
        "session_id": "windows-hook",
        "model": MODEL,
        "transcript_path": str(transcript),
        "cwd": str(work),
    }
    return device


def test_generated_windows_hook_executes_real_cli_from_spaced_python(windows_hook):
    result = run_windows_hook(windows_hook, {}, help_requested=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "codex-router-hook" in result.stdout
    assert "--host" in result.stdout
    assert "--profile" in result.stdout
    assert result.stderr == ""


def test_disabled_windows_hook_preserves_native_fallback(windows_hook):
    result = run_python(windows_hook, "-m", "ucode.cli", "codex-desktop-smart-routing", "off")
    assert result.returncode == 0, result.stdout + result.stderr
    status = run_python(windows_hook, "-m", "ucode.cli", "codex-desktop-smart-routing", "status")
    assert status.returncode == 0, status.stdout + status.stderr
    assert "preference: off" in " ".join(status.stdout.lower().split())
    result = run_windows_hook(windows_hook, windows_hook.payload)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == result.stderr == ""


def test_windows_hook_preserves_native_fallback_for_malformed_input(windows_hook):
    result = run_windows_hook(windows_hook, "{invalid JSON")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == result.stderr == ""


@pytest.mark.parametrize("missing", ["client_id", "redirect_url", "scopes"])
def test_windows_hook_preserves_native_fallback_for_malformed_auth(windows_hook, missing):
    state = json.loads(windows_hook.state_path.read_text(encoding="utf-8"))
    oauth = {
        "profile": PROFILE,
        "client_id": "component-client",
        "redirect_url": "http://localhost:8020/callback",
        "scopes": ["all-apis"],
    }
    oauth.pop(missing)
    state["workspaces"][WORKSPACE]["custom_oauth"] = oauth
    write_json(windows_hook.state_path, state)
    eligible = run_python(
        windows_hook,
        "-c",
        "import json,sys; from ucode.agents.desktop.codex_routing import runtime_models; "
        "from ucode.state import load_state; "
        "print(json.dumps(runtime_models(json.load(sys.stdin), load_state(), "
        "host=sys.argv[1], profile=sys.argv[2], workspace_id=None, models=[sys.argv[3]])))",
        WORKSPACE,
        PROFILE,
        MODEL,
        input_text=json.dumps(windows_hook.payload),
    )
    assert eligible.returncode == 0, eligible.stdout + eligible.stderr
    assert json.loads(eligible.stdout) == [MODEL]
    result = run_windows_hook(windows_hook, windows_hook.payload)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == result.stderr == ""
