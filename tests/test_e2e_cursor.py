"""End-to-end tests for Cursor CLI (`ug cursor --experimental`) and Cursor IDE (`ug cursor-ide --experimental`).

Offline E2E tests always run via real `python -m ucode.cli` subprocesses against isolated
HOME directories with simulated Cursor CLI / IDE binaries that execute the generated
`CURSOR_LLM_GATEWAY_API_KEY_HELPER` wrapper script end-to-end.

Live workspace-backed E2E tests run when `UCODE_TEST_WORKSPACE` is set:
    UCODE_TEST_WORKSPACE=https://your-workspace.cloud.databricks.com \
      uv run pytest tests/test_e2e_cursor.py -v
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

from ucode.agents import cursor
from ucode.agents.desktop import cursor_ide
from ucode.state_file import STATE_VERSION
from ucode.ui import normalize_workspace_url

WS = "https://example.cloud.databricks.com"


def _ws() -> str:
    raw = os.environ.get("UCODE_TEST_WORKSPACE", "").strip().rstrip("/")
    return normalize_workspace_url(raw) if raw else ""


def _run_ug(
    *args: str,
    home: Path,
    extra_env: dict[str, str] | None = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    # Inherit OS essentials (e.g. SYSTEMROOT/COMSPEC on Windows for asyncio/Winsock) while
    # stripping Databricks/Cursor/UG variables for clean test isolation.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("DATABRICKS_", "CURSOR_LLM_GATEWAY_", "UG_", "UCODE_"))
    }
    env.update(
        {
            "HOME": os.fspath(home),
            "USERPROFILE": os.fspath(home),
            "UG_SKIP_OS_SETTINGS": "1",
            "DATABRICKS_BEARER": "synthetic-cursor-e2e-token",
        }
    )
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [os.path.abspath(sys.executable), "-m", "ucode.cli", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _write_state(home: Path, workspace: str = WS) -> None:
    app_dir = home / ".ucode"
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "state.json").write_text(
        json.dumps(
            {
                "state_version": STATE_VERSION,
                "current_workspace": workspace,
                "workspaces": {workspace: {"workspace": workspace}},
            }
        ),
        encoding="utf-8",
    )


def _write_fake_cursor_agent(bin_dir: Path, version: str, out_json: Path) -> Path:
    """Create an executable fake cursor-agent that reports `version` and invokes the helper."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / ("cursor-agent.cmd" if sys.platform == "win32" else "cursor-agent")
    py = os.path.abspath(sys.executable)
    runner = bin_dir / "fake_cursor_agent.py"
    runner.write_text(
        "import json, os, subprocess, sys\n"
        f"VERSION = {version!r}\n"
        f"OUT = {os.fspath(out_json)!r}\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print(VERSION)\n"
        "    raise SystemExit(0)\n"
        "helper = os.environ.get('CURSOR_LLM_GATEWAY_API_KEY_HELPER')\n"
        "ttl = os.environ.get('CURSOR_LLM_GATEWAY_API_KEY_HELPER_TTL_MS')\n"
        "token_out = None\n"
        "helper_rc = None\n"
        "if helper:\n"
        "    r = subprocess.run(['/bin/sh', '-c', helper] if os.name != 'nt' else [helper], capture_output=True, text=True, timeout=20)\n"
        "    helper_rc = r.returncode\n"
        "    token_out = r.stdout\n"
        "with open(OUT, 'w', encoding='utf-8') as f:\n"
        "    json.dump({'argv': sys.argv[1:], 'helper': helper, 'ttl': ttl, 'helper_rc': helper_rc, 'token': token_out}, f)\n",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        script.write_text(f'@echo off\r\n"{py}" "{runner}" %*\r\n', encoding="utf-8")
    else:
        script.write_text(f'#!/bin/sh\nexec "{py}" "{runner}" "$@"\n', encoding="utf-8")
        os.chmod(script, stat.S_IRWXU)
    return script


def _write_fake_cursor_ide(app_dir: Path, version: str, out_json: Path) -> Path:
    """Create an executable fake Cursor IDE binary with sibling resources/app/package.json."""
    app_dir.mkdir(parents=True, exist_ok=True)
    pkg = app_dir / "resources" / "app" / "package.json"
    pkg.parent.mkdir(parents=True, exist_ok=True)
    pkg.write_text(json.dumps({"name": "cursor", "version": version}), encoding="utf-8")

    py = os.path.abspath(sys.executable)
    runner = app_dir / "fake_cursor_ide.py"
    runner.write_text(
        "import json, os, subprocess, sys\n"
        f"OUT = {os.fspath(out_json)!r}\n"
        "helper = os.environ.get('CURSOR_LLM_GATEWAY_API_KEY_HELPER')\n"
        "ttl = os.environ.get('CURSOR_LLM_GATEWAY_API_KEY_HELPER_TTL_MS')\n"
        "token_out = None\n"
        "helper_rc = None\n"
        "if helper:\n"
        "    r = subprocess.run(['/bin/sh', '-c', helper] if os.name != 'nt' else [helper], capture_output=True, text=True, timeout=20)\n"
        "    helper_rc = r.returncode\n"
        "    token_out = r.stdout\n"
        "with open(OUT, 'w', encoding='utf-8') as f:\n"
        "    json.dump({'argv': sys.argv[1:], 'helper': helper, 'ttl': ttl, 'helper_rc': helper_rc, 'token': token_out}, f)\n",
        encoding="utf-8",
    )
    binary = app_dir / ("CursorFake.cmd" if sys.platform == "win32" else "CursorFake")
    if sys.platform == "win32":
        binary.write_text(f'@echo off\r\n"{py}" "{runner}" %*\r\n', encoding="utf-8")
    else:
        binary.write_text(f'#!/bin/sh\nexec "{py}" "{runner}" "$@"\n', encoding="utf-8")
        os.chmod(binary, stat.S_IRWXU)
    return binary


class TestCursorCliOfflineE2E:
    def test_default_ug_cursor_preserves_existing_behavior_without_experimental(self, tmp_path):
        home = tmp_path / "home"
        _write_state(home)
        bin_dir = tmp_path / "bin"
        out_json = tmp_path / "out.json"
        _write_fake_cursor_agent(bin_dir, "2026.12.04-old", out_json)

        result = _run_ug(
            "cursor",
            "--resume",
            home=home,
            extra_env={"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"},
        )

        assert result.returncode == 0, result.stdout + result.stderr
        recorded = json.loads(out_json.read_text(encoding="utf-8"))
        assert recorded["argv"] == ["--resume"]
        assert recorded["helper"] is None
        assert recorded["ttl"] is None
        assert not cursor.gateway_helper_path(home / ".ucode").exists()

    def test_experimental_ug_cursor_rejects_old_version_and_runs_helper_on_latest(self, tmp_path):
        home = tmp_path / "home"
        _write_state(home)
        old_bin = tmp_path / "old-bin"
        old_out = tmp_path / "old-out.json"
        _write_fake_cursor_agent(old_bin, "2026.12.13-old", old_out)

        rejected = _run_ug(
            "cursor",
            "--experimental",
            home=home,
            extra_env={"PATH": f"{old_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
        )
        assert rejected.returncode == 1
        assert "2026.12.14" in (rejected.stdout + rejected.stderr)
        assert not old_out.exists()

        new_bin = tmp_path / "new-bin"
        new_out = tmp_path / "new-out.json"
        _write_fake_cursor_agent(new_bin, "2026.12.15-99da7c2", new_out)

        launched = _run_ug(
            "cursor",
            "--experimental",
            "--",
            "--model",
            "system.ai.claude-sonnet-5-5",
            home=home,
            extra_env={"PATH": f"{new_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
        )
        assert launched.returncode == 0, launched.stdout + launched.stderr
        recorded = json.loads(new_out.read_text(encoding="utf-8"))
        assert "--experimental" not in recorded["argv"]
        assert recorded["argv"] == ["--model", "system.ai.claude-sonnet-5-5"]
        assert recorded["helper"] == os.fspath(cursor.gateway_helper_path(home / ".ucode"))
        assert recorded["ttl"] == str(cursor.CURSOR_GATEWAY_HELPER_TTL_MS)
        assert recorded["helper_rc"] == 0
        assert recorded["token"].strip() == "synthetic-cursor-e2e-token"
        assert "\n" not in recorded["token"].strip()

        reverted = _run_ug("revert", home=home)
        assert reverted.returncode == 0, reverted.stdout + reverted.stderr
        assert not cursor.gateway_helper_path(home / ".ucode").exists()


class TestCursorIdeOfflineE2E:
    def test_ug_cursor_ide_requires_experimental_enforces_3_34_and_runs_helper(self, tmp_path):
        home = tmp_path / "home"
        _write_state(home)

        missing_flag = _run_ug("cursor-ide", home=home)
        assert missing_flag.returncode == 1
        assert "--experimental" in (missing_flag.stdout + missing_flag.stderr)

        old_out = tmp_path / "old-ide-out.json"
        old_ide = _write_fake_cursor_ide(tmp_path / "old-ide", "3.33.9", old_out)
        rejected = _run_ug(
            "cursor-ide",
            "--experimental",
            home=home,
            extra_env={cursor_ide.CURSOR_IDE_BIN_ENV: os.fspath(old_ide)},
        )
        assert rejected.returncode == 1
        assert "3.34" in (rejected.stdout + rejected.stderr)
        assert not old_out.exists()

        new_out = tmp_path / "new-ide-out.json"
        new_ide = _write_fake_cursor_ide(tmp_path / "new-ide", "3.35.11", new_out)
        launched = _run_ug(
            "cursor-ide",
            "--experimental",
            "/tmp/workspace",
            home=home,
            extra_env={cursor_ide.CURSOR_IDE_BIN_ENV: os.fspath(new_ide)},
        )
        assert launched.returncode == 0, launched.stdout + launched.stderr
        recorded = json.loads(new_out.read_text(encoding="utf-8"))
        assert recorded["argv"] == ["/tmp/workspace"]
        assert recorded["helper"] == os.fspath(cursor.gateway_helper_path(home / ".ucode"))
        assert recorded["ttl"] == str(cursor.CURSOR_GATEWAY_HELPER_TTL_MS)
        assert recorded["helper_rc"] == 0
        assert recorded["token"].strip() == "synthetic-cursor-e2e-token"

        reverted = _run_ug("revert", home=home)
        assert reverted.returncode == 0, reverted.stdout + reverted.stderr
        assert not cursor.gateway_helper_path(home / ".ucode").exists()


class TestCursorLiveE2E:
    """Live workspace-backed E2E tests for Cursor CLI and Cursor IDE.

    Run on a machine logged into Cursor (with LLM Gateway enabled) and Databricks:
        UCODE_TEST_WORKSPACE=https://your-workspace.cloud.databricks.com \
          uv run pytest tests/test_e2e_cursor.py -k TestCursorLiveE2E -v
    """

    def test_live_cursor_cli_experimental_models_inference_and_mcp(self):
        ws = _ws()
        if not ws:
            pytest.skip("Set UCODE_TEST_WORKSPACE=https://... to run live Cursor E2E tests")
        cursor_bin = shutil.which(cursor.CURSOR_BINARY)
        if not cursor_bin:
            pytest.skip(f"`{cursor.CURSOR_BINARY}` not installed on PATH")
        version = cursor.require_gateway_cli_version(cursor_bin)
        assert version >= cursor.MINIMUM_GATEWAY_CLI_VERSION

        ug_cmd = [os.path.abspath(sys.executable), "-m", "ucode.cli"]

        models = subprocess.run(
            [*ug_cmd, "cursor", "--experimental", "models"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert models.returncode == 0, models.stdout + models.stderr
        assert "system.ai." in models.stdout, f"No system.ai.* models discovered:\n{models.stdout}"

        chat = subprocess.run(
            [
                *ug_cmd,
                "cursor",
                "--experimental",
                "-p",
                "--trust",
                "--model",
                "system.ai.claude-sonnet-5-5",
                "Reply with exactly: CURSOR_CLI_E2E_OK",
            ],
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert chat.returncode == 0, chat.stdout + chat.stderr
        assert "CURSOR_CLI_E2E_OK" in chat.stdout

        auto_chat = subprocess.run(
            [
                *ug_cmd,
                "cursor",
                "--experimental",
                "-p",
                "--trust",
                "--model",
                "auto",
                "Reply with exactly: CURSOR_AUTO_OK",
            ],
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert auto_chat.returncode == 0, auto_chat.stdout + auto_chat.stderr
        assert "CURSOR_AUTO_OK" in auto_chat.stdout

    def test_live_cursor_helper_script_discovers_models(self, tmp_path):
        ws = _ws()
        if not ws:
            pytest.skip("Set UCODE_TEST_WORKSPACE=https://... to run live Cursor E2E tests")

        from ucode.state import load_state

        state = load_state()
        if not state.get("workspace"):
            state = {"workspace": ws}
        helper = cursor.write_gateway_helper(state, app_dir=tmp_path)
        proc = subprocess.run(
            ["/bin/sh", "-c", os.fspath(helper)] if os.name != "nt" else [os.fspath(helper)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        token = proc.stdout.strip()
        assert token and "\n" not in token

        req = urllib.request.Request(
            f"{normalize_workspace_url(state['workspace']).rstrip('/')}/ai-gateway/v1/models",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            assert resp.status == 200
            payload = json.loads(resp.read().decode("utf-8"))
        assert isinstance(payload.get("data"), list) and len(payload["data"]) > 0

    def test_live_cursor_ide_installed_version_meets_minimum(self):
        if not _ws():
            pytest.skip("Set UCODE_TEST_WORKSPACE=https://... to run live Cursor IDE E2E tests")
        ide_bin = cursor_ide.find_cursor_ide_binary()
        if ide_bin is None or cursor_ide.cursor_ide_version(ide_bin) is None:
            pytest.skip("Local Cursor IDE desktop app not installed on this machine")
        version = cursor_ide.require_gateway_ide_version(ide_bin)
        assert version[:2] >= cursor_ide.MINIMUM_GATEWAY_IDE_VERSION
