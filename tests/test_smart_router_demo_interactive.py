"""Exercise the demo menu and real project setup without sending inference requests."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer
from typer.testing import CliRunner

from ucode import cli, managed_files, state
from ucode.smart_routing import config
from ucode.smart_routing.demo import cli as demo
from ucode.smart_routing.demo import interactive, preflight
from ucode.smart_routing.demo.content import git

WORKSPACE = "https://example.com"
DEMO = ["smart-router", "demo"]


@pytest.fixture
def terminal(monkeypatch):
    stream = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(demo, "sys", SimpleNamespace(stdin=stream, stdout=stream))
    monkeypatch.setattr(
        preflight,
        "WorkspaceGateway",
        lambda: SimpleNamespace(state={"workspace": WORKSPACE, "profile": "example"}),
    )
    monkeypatch.setattr(interactive, "on_routing_readiness", lambda project: (True, ""))


@pytest.mark.parametrize("args,answer", [([], "2\n"), (["--interactive"], "")])
@pytest.mark.parametrize("scope", [None, "global", "user"], ids=["bare", "global", "user"])
def test_interactive_demo_handoff(terminal, monkeypatch, tmp_path, args, answer, scope):
    monkeypatch.setattr(state, "load_full_state", lambda: {"config_scope": scope} if scope else {})
    root = Path(__file__).resolve().parents[1]
    if (root / "PKG-INFO").is_file() and not (root / "demo/smart-router").exists():
        pytest.skip("Demo content is excluded from source distributions.")
    monkeypatch.setattr(interactive.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_auto_v0")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SAVINGS", "0")
    monkeypatch.setenv("UG_HEADERS", "Databricks-Custom-Coding-Agent: parent\nX-Test: value")
    launches = []
    original = Path.cwd()

    def launch(agent, ctx, **kwargs):
        assert managed_files.config_scope() == (scope or managed_files.DEFAULT_CONFIG_SCOPE)
        assert agent == "claude" and kwargs["workspace_url"] == WORKSPACE
        assert kwargs["interactive_demo"] and kwargs["routing_already_chosen"]
        assert cli._has_explicit_prompt(ctx) and len(ctx.args) == 1
        assert "pagination" in ctx.args[0] and "subagent" in ctx.args[0]
        assert config.selected_version() == config.DEFAULT_ENABLED_VERSION
        assert os.environ["ENABLE_SMART_ROUTING_SAVINGS"] == "1"
        assert os.environ["UG_HEADERS"] == "X-Test: value"
        assert (Path.cwd() / "tinyledger/pagination.py").is_file()
        assert not (Path.cwd() / "solutions").exists()
        assert not (Path.cwd() / "verifiers").exists()
        assert git(Path.cwd(), "status", "--porcelain") == ""
        launches.append(Path.cwd())

    monkeypatch.setattr(cli, "_launch_tool", launch)
    result = CliRunner().invoke(cli.app, DEMO + args, input=answer)
    assert result.exit_code == 0, (result.output, result.exception)
    assert len(launches) == 1 and launches[0].is_relative_to(tmp_path.resolve())
    assert Path.cwd() == original
    assert os.environ["SMART_ROUTER_CONFIG_VERSION"] == "subagent_auto_v0"
    assert os.environ["ENABLE_SMART_ROUTING_SAVINGS"] == "0"
    assert "parent" in os.environ["UG_HEADERS"]


def test_menu_default_keeps_comparison(terminal, monkeypatch):
    began = []

    def begin(client, harnesses, **kwargs):
        began.append(harnesses)
        raise typer.Exit()

    monkeypatch.setattr(demo, "_begin_workspace", begin)
    result = CliRunner().invoke(cli.app, DEMO, input="invalid\n\n")
    assert result.exit_code == 0, (result.output, result.exception)
    assert began == [("claude",)]


@pytest.mark.parametrize(
    "flags",
    [["--all"], ["--json"], ["--codex"], ["--max-cost-per-arm", "5"], ["--open"], ["tasks"]],
)
def test_live_session_rejects_incompatible_options(terminal, flags):
    result = CliRunner().invoke(cli.app, [*DEMO, "--interactive", *flags])
    assert result.exit_code == 2 and "--interactive" in result.output


def test_interactive_requires_terminal():
    result = CliRunner().invoke(cli.app, [*DEMO, "--interactive"])
    assert result.exit_code == 2 and "terminal" in result.output
