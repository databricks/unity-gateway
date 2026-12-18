"""Exercise the demo menu and real project setup without sending inference requests."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.text import Text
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


def invoke_with_keys(args, keys):
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        # Cancel if a regression leaves the picker waiting for another key.
        pipe.send_text(keys + "\x03")
        return CliRunner().invoke(cli.app, DEMO + args)


@pytest.fixture
def sample_project(monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[1]
    if (root / "PKG-INFO").is_file() and not (root / "demo/smart-router").exists():
        pytest.skip("Demo content is excluded from source distributions.")
    monkeypatch.setattr(interactive.tempfile, "tempdir", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize("args,keys", [([], "\x1b[B\r"), (["--interactive"], "")])
@pytest.mark.parametrize("scope", [None, "global", "user"], ids=["bare", "global", "user"])
def test_interactive_demo_handoff(terminal, monkeypatch, sample_project, args, keys, scope):
    monkeypatch.setattr(state, "load_full_state", lambda: {"config_scope": scope} if scope else {})
    monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_auto_v0")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SAVINGS", "0")
    monkeypatch.setenv("UG_HEADERS", "Databricks-Custom-Coding-Agent: parent\nX-Test: value")
    launches = []
    original = Path.cwd()

    def launch(agent, ctx, **kwargs):
        assert managed_files.config_scope() == (scope or managed_files.DEFAULT_CONFIG_SCOPE)
        assert agent == "claude" and kwargs["workspace_url"] == WORKSPACE
        assert kwargs["on_demo_started"] and kwargs["routing_already_chosen"]
        assert cli._has_explicit_prompt(ctx) and len(ctx.args) == 1
        assert "pagination" in ctx.args[0] and "subagent" in ctx.args[0]
        assert config.selected_version() == config.DEFAULT_ENABLED_VERSION
        assert os.environ["ENABLE_SMART_ROUTING_SAVINGS"] == "1"
        assert os.environ["UG_HEADERS"] == "X-Test: value"
        assert (Path.cwd() / "tinyledger/pagination.py").is_file()
        assert not (Path.cwd() / "solutions").exists()
        assert not (Path.cwd() / "verifiers").exists()
        assert git(Path.cwd(), "status", "--porcelain") == ""
        kwargs["on_demo_started"]()
        launches.append(Path.cwd())

    monkeypatch.setattr(cli, "_launch_tool", launch)
    result = invoke_with_keys(args, keys)
    assert result.exit_code == 0, (result.output, result.exception)
    assert (
        len(launches) == 1
        and launches[0].is_relative_to(sample_project.resolve())
        and launches[0].is_dir()
    )
    assert Path.cwd() == original
    assert os.environ["SMART_ROUTER_CONFIG_VERSION"] == "subagent_auto_v0"
    assert os.environ["ENABLE_SMART_ROUTING_SAVINGS"] == "0"
    assert "parent" in os.environ["UG_HEADERS"]


@pytest.mark.parametrize("keys", ["\r", "\x1b[B\x1b[A\r"], ids=["enter", "down-up-enter"])
def test_menu_selects_comparison(terminal, monkeypatch, keys):
    began = []

    def begin(client, harnesses, **kwargs):
        began.append(harnesses)
        raise typer.Exit()

    monkeypatch.setattr(demo, "_begin_workspace", begin)
    result = invoke_with_keys([], keys)
    assert result.exit_code == 0, (result.output, result.exception)
    assert began == [("claude",)]


def test_cancel_menu_stops_before_workspace_access(terminal, monkeypatch):
    monkeypatch.setattr(preflight, "WorkspaceGateway", lambda: pytest.fail("accessed workspace"))
    result = invoke_with_keys([], "\x03")
    assert result.exit_code != 0


@pytest.mark.parametrize(
    "flags",
    [
        ["--yes"],
        ["--all"],
        ["--json"],
        ["--codex"],
        ["--max-cost-per-arm", "5"],
        ["--open"],
        ["tasks"],
    ],
)
def test_live_session_rejects_incompatible_options(terminal, flags):
    result = CliRunner().invoke(cli.app, [*DEMO, "--interactive", *flags])
    assert result.exit_code == 2
    assert "--interactive" in Text.from_ansi(result.output).plain


def test_interactive_requires_terminal():
    result = CliRunner().invoke(cli.app, [*DEMO, "--interactive"])
    assert result.exit_code == 2 and "terminal" in result.output


@pytest.mark.parametrize("failure", ["copy", "readiness"])
def test_failed_preparation_removes_sample_project(terminal, monkeypatch, sample_project, failure):
    def fail_copy(*args):
        raise OSError("copy failed")

    if failure == "copy":
        monkeypatch.setattr(interactive, "prepare_workdir", fail_copy)
    else:
        monkeypatch.setattr(interactive, "on_routing_readiness", lambda project: (False, "blocked"))
    monkeypatch.setattr(cli, "_launch_tool", lambda *a, **kw: pytest.fail("unexpected launch"))
    result = invoke_with_keys(["--interactive"], "")
    assert result.exit_code == 1, result.output
    assert not list(sample_project.glob("ug-tinyledger-*"))


@pytest.mark.parametrize("feature", ["smart_routing_enabled", "savings_enabled"])
def test_live_demo_requires_routing_and_savings_before_agent_setup(
    terminal, monkeypatch, sample_project, feature
):
    monkeypatch.setattr(cli.smart_routing_v2, feature, lambda *a, **kw: False)
    monkeypatch.setattr(cli, "_launch_tool", lambda *a, **kw: pytest.fail("unexpected setup"))
    result = invoke_with_keys(["--interactive"], "")
    assert result.exit_code == 1 and "Smart Routing" in result.output
    assert not list(sample_project.glob("ug-tinyledger-*"))


@pytest.mark.parametrize("started", [False, True])
def test_launch_error_preserves_only_started_projects(
    terminal, monkeypatch, sample_project, started
):
    def launch(agent, ctx, *, on_demo_started, **kwargs):
        if started:
            on_demo_started()
            Path("work.txt").write_text("my edits")
        raise RuntimeError("launch interrupted")

    monkeypatch.setattr(cli, "_launch_tool", launch)
    result = invoke_with_keys(["--interactive"], "")
    assert result.exit_code == 1, result.output
    projects = list(sample_project.glob("ug-tinyledger-*"))
    if started:
        assert (projects[0] / "tinyledger/work.txt").read_text() == "my edits"
    else:
        assert not projects
