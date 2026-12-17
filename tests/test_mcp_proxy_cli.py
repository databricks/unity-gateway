"""Component checks for the proxy's lightweight console-script dispatch."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest
import typer
from typer.testing import CliRunner

from ucode.cli import mcp_proxy_cmd


@pytest.mark.parametrize("command", ["ug", "ucode"])
@pytest.mark.parametrize("workspace_id", [None, "123"])
def test_proxy_entrypoint_skips_agent_cli(tmp_path, command, workspace_id):
    state = tmp_path / ".ucode" / "state.json"
    state.parent.mkdir(exist_ok=True)
    saved = {
        "state_version": 3,
        "current_workspace": "https://saved.example",
        "workspaces": {"https://saved.example": {"profile": "saved", "use_pat": True}},
    }
    if workspace_id:
        key = f"https://saved.example?w={workspace_id}"
        saved["current_workspace_key"] = key
        saved["workspaces"][key] = {
            "profile": "saved",
            "use_pat": True,
            "workspace_id": workspace_id,
        }
    state.write_text(json.dumps(saved))
    probe = f"""
import sys, json
sys.argv = [{command!r}, "mcp-proxy", "--url", "https://endpoint.example/mcp"]
from ucode import mcp_proxy_runtime
calls = []
mcp_proxy_runtime.serve = lambda *args, **kwargs: calls.append([args, kwargs])
from ucode.entrypoint import main
try:
    main()
except SystemExit as exc:
    assert exc.code == 0
print(json.dumps({{"calls": calls, "loaded": [name for name in
    ("ucode.cli", "ucode.agents", "ucode.smart_routing.v2", "ucode.mcp", "typer", "mcp", "httpx", "ucode.state", "questionary", "ucode.ui")
    if name in sys.modules]}}))
"""
    result = subprocess.run(
        [sys.executable, "-c", probe],
        env={**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "calls": [
            [
                ["https://endpoint.example/mcp", "https://saved.example", "saved"],
                {"use_pat": True, **({"workspace_id": workspace_id} if workspace_id else {})},
            ]
        ],
        "loaded": [],
    }


def test_proxy_explicit_workspace_and_profile(monkeypatch):
    from ucode import mcp_proxy_runtime

    calls = []
    monkeypatch.setattr(
        mcp_proxy_runtime,
        "load_proxy_state",
        lambda **_: {"workspace": "saved", "profile": "saved"},
    )
    monkeypatch.setattr(
        mcp_proxy_runtime, "serve", lambda *args, **kwargs: calls.append((args, kwargs))
    )
    app = typer.Typer()
    app.command()(mcp_proxy_cmd)
    result = CliRunner().invoke(
        app,
        [
            "--url",
            "https://endpoint",
            "--host",
            "https://explicit",
            "--profile",
            "explicit",
            "--use-pat",
        ],
    )
    assert result.exit_code == 0, result.output
    assert calls == [(("https://endpoint", "https://explicit", "explicit"), {"use_pat": True})]


def test_proxy_missing_workspace_reports_error(monkeypatch):
    from ucode import mcp_proxy_runtime

    monkeypatch.setattr(mcp_proxy_runtime, "load_proxy_state", lambda **_: {})
    app = typer.Typer()
    app.command()(mcp_proxy_cmd)
    result = CliRunner().invoke(app, ["--url", "https://endpoint"])
    assert result.exit_code == 1
    assert "No workspace configured" in result.stderr
    assert result.stdout == ""


def _invoke_proxy_with_profiles(monkeypatch, state, profiles, args):
    from ucode import databricks, mcp_proxy_runtime

    calls = []
    monkeypatch.setattr(mcp_proxy_runtime, "load_proxy_state", lambda **_: state)
    monkeypatch.setattr(databricks, "list_profile_entries", lambda **_: profiles)
    monkeypatch.setattr(
        mcp_proxy_runtime, "serve", lambda *args, **kwargs: calls.append((args, kwargs))
    )
    app = typer.Typer()
    app.command()(mcp_proxy_cmd)
    return CliRunner().invoke(app, ["--url", "https://endpoint", *args]), calls


def test_proxy_profile_supplies_workspace_when_host_is_omitted(monkeypatch):
    result, calls = _invoke_proxy_with_profiles(
        monkeypatch,
        {},
        [{"name": "prod", "host": "https://prod.example/"}],
        ["--profile", "prod"],
    )
    assert result.exit_code == 0, result.output
    assert calls == [(("https://endpoint", "https://prod.example", "prod"), {"use_pat": False})]


def test_proxy_profile_host_overrides_saved_workspace(monkeypatch):
    result, calls = _invoke_proxy_with_profiles(
        monkeypatch,
        {"workspace": "https://saved.example", "profile": "saved", "workspace_id": "9"},
        [{"name": "prod", "host": "https://prod.example"}],
        ["--profile", "prod"],
    )
    assert result.exit_code == 0, result.output
    assert calls == [(("https://endpoint", "https://prod.example", "prod"), {"use_pat": False})]


def test_proxy_profile_supplies_its_workspace_id(monkeypatch):
    result, calls = _invoke_proxy_with_profiles(
        monkeypatch,
        {},
        [{"name": "prod", "host": "https://prod.example", "workspace_id": "123"}],
        ["--profile", "prod"],
    )
    assert result.exit_code == 0, result.output
    assert calls == [
        (
            ("https://endpoint", "https://prod.example", "prod"),
            {"use_pat": False, "workspace_id": "123"},
        )
    ]


def test_proxy_unknown_profile_reports_error(monkeypatch):
    result, calls = _invoke_proxy_with_profiles(
        monkeypatch,
        {"workspace": "https://saved.example"},
        [{"name": "prod", "host": "https://prod.example"}],
        ["--profile", "missing"],
    )
    assert result.exit_code == 1
    assert "missing" in result.stderr
    assert calls == []


def test_proxy_drops_the_app_runtimes_trace_exporter_env(monkeypatch):
    import os

    from ucode import mcp_proxy_runtime

    for name in ("OTEL_EXPORTER_OTLP_ENDPOINT", "COPILOT_OTEL_ENABLED", "UG_KEEP"):
        monkeypatch.setenv(name, "1")
    seen = []
    monkeypatch.setattr(
        mcp_proxy_runtime, "load_proxy_state", lambda **_: {"workspace": "https://saved"}
    )
    monkeypatch.setattr(
        mcp_proxy_runtime, "serve", lambda *args, **kwargs: seen.append(dict(os.environ))
    )

    mcp_proxy_runtime.run_proxy("https://endpoint")

    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in seen[0]
    assert "COPILOT_OTEL_ENABLED" not in seen[0]
    assert seen[0]["UG_KEEP"] == "1"
