"""Execute Desktop's generated hook through Codex's default Windows command shell."""

from __future__ import annotations

import base64
import json
import os
import shlex
import subprocess
import sys
import sysconfig
import threading
import venv
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
        prefix, encoded = command.rsplit(" ", 1)
        script = base64.b64decode(encoded).decode("utf-16-le")
        script = script.replace("; exit $LASTEXITCODE", " '--help'; exit $LASTEXITCODE")
        command = prefix + " " + base64.b64encode(script.encode("utf-16-le")).decode("ascii")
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
    directory = tmp_path_factory.mktemp("desktop hook") / "Python runtime R&D %PATH% ^ '"
    venv.EnvBuilder(with_pip=False).create(directory)
    python = directory / "Scripts" / "python.exe"
    assert python.is_file()
    assert " " in str(python)
    return python


@pytest.fixture
def windows_hook(tmp_path, spaced_python):
    home = tmp_path / "User home R&D %PATH% ^ '"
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


def test_enabled_windows_hook_routes_through_generated_command(windows_hook):
    requests = []

    class Router(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            requests.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "body": json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                }
            )
            body = json.dumps(
                {"route_selection": [{"route_option": {"model": MODEL, "harness": "codex"}}]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Router)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        workspace = f"http://127.0.0.1:{server.server_port}"
        write_json(
            windows_hook.state_path,
            {
                "state_version": 3,
                "current_workspace": workspace,
                "workspaces": {workspace: {"profile": PROFILE, "codex_models": [MODEL]}},
            },
        )
        config = windows_hook.home / ".codex" / "config.toml"
        config.write_text(
            config.read_text(encoding="utf-8").replace(WORKSPACE, workspace), encoding="utf-8"
        )
        windows_hook.env["DATABRICKS_BEARER"] = "synthetic-token"
        configured = run_python(
            windows_hook, "-m", "ucode.cli", "codex-desktop-smart-routing", "on"
        )
        assert configured.returncode == 0, configured.stdout + configured.stderr
        group = json.loads(
            (windows_hook.home / ".codex" / "hooks.json").read_text(encoding="utf-8")
        )["hooks"]["PreToolUse"][0]
        windows_hook.handler = group["hooks"][0]
        transcript = Path(windows_hook.payload["transcript_path"])
        records = [json.loads(line) for line in transcript.read_text(encoding="utf-8").splitlines()]
        records[0]["payload"]["timestamp"] = datetime.now(UTC).isoformat()
        transcript.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
        direct_args = shlex.split(group["hooks"][0]["command"])[1:]
        binding = json.loads(direct_args[direct_args.index("--desktop-binding") + 1])
        probe = run_python(
            windows_hook,
            "-c",
            "import json,sys; from pathlib import Path; "
            "from ucode.agents.desktop import codex_routing as d; "
            "from ucode.state import load_state; "
            "v=json.load(sys.stdin); p=v['payload']; b=v['binding']; s=load_state(); "
            "c=d._configuration(s); m,t=d._session_context(p,d.hooks_path().parent); "
            "print(json.dumps({'installed_matches':d._installed_binding()==b, "
            "'binding_matches':all(b.get(k)==x for k,x in d._binding_configuration(c).items()), "
            "'metadata':m,'context':t,'enabled_since':b['enabled_since'], "
            "'project_configs':[str(a) for a in (Path(p['cwd']),*Path(p['cwd']).parents) "
            "if a/'.codex'!=d.hooks_path().parent and (a/'.codex/config.toml').exists()], "
            "'eligible':d.runtime_configuration(p,s,b) is not None}))",
            input_text=json.dumps({"payload": windows_hook.payload, "binding": binding}),
        )
        assert probe.returncode == 0, probe.stderr
        assert json.loads(probe.stdout)["eligible"], probe.stdout
        direct = run_python(windows_hook, *direct_args, input_text=json.dumps(windows_hook.payload))
        assert direct.returncode == 0, direct.stderr
        if not direct.stdout:
            trace = run_python(
                windows_hook,
                "-c",
                "import logging,runpy,sys\n"
                "def trace(frame,event,arg):\n"
                " if event=='exception' and arg[0].__name__=='JSONDecodeError' "
                "and 'ucode' in frame.f_code.co_filename:\n"
                "  print(frame.f_code.co_filename,frame.f_lineno,file=sys.stderr)\n"
                " return trace\n"
                "logging.basicConfig(level=logging.DEBUG)\n"
                "sys.settrace(trace)\n"
                "sys.argv=['ucode.cli',*sys.argv[1:]]\n"
                "runpy.run_module('ucode.cli',run_name='__main__')",
                *direct_args[2:],
                input_text=json.dumps(windows_hook.payload),
            )
            pytest.fail(f"Dispatcher produced no output: {trace.stderr}; requests={requests}")
        assert json.loads(direct.stdout)["hookSpecificOutput"]["updatedInput"]["model"] == MODEL
        assert len(requests) == 1
        requests.clear()
        result = run_windows_hook(windows_hook, windows_hook.payload)
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout, {"stderr": result.stderr, "requests": requests}
        assert json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["model"] == MODEL
        assert len(requests) == 1
        assert requests[0]["path"] == "/ai-gateway/routing/v1/routes:select"
        assert requests[0]["auth"] == "Bearer synthetic-token"
        assert (
            requests[0]["body"]["task"]["prompt"] == windows_hook.payload["tool_input"]["message"]
        )
        assert requests[0]["body"]["route_options"] == [{"model": MODEL, "harness": "codex"}]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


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
