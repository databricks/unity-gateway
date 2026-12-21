"""Smart Router choices in interactive and scripted configure flows."""

import pytest
import typer
from typer.testing import CliRunner

from ucode import cli
from ucode.smart_routing import controls


@pytest.mark.parametrize(
    ("arguments", "interactive", "offered"),
    [
        ([], True, True),
        (["--user"], True, True),
        (["--global"], True, True),
        ([], False, False),
        (["--workspace", "https://example.test"], True, False),
        (["--agents", "claude"], True, False),
        (["--dry-run"], True, False),
        (["--preserve-sessions"], True, False),
    ],
)
def test_configure_offers_routing_only_in_interactive_setup(
    monkeypatch, arguments, interactive, offered
):
    calls = []
    monkeypatch.setattr(cli, "_stdin_is_interactive", lambda: interactive)
    monkeypatch.setattr(cli, "install_databricks_cli", lambda: None)
    monkeypatch.setattr(cli, "install_tool_binary", lambda *_a, **_k: True)
    monkeypatch.setattr(cli, "configure_workspace_command", lambda *a, **kw: calls.append(kw))
    monkeypatch.setattr(cli, "_configure_global_from_agent_config", lambda **kw: None)
    monkeypatch.setattr(cli, "_check_machine_wide_only_request", lambda **kw: None)
    monkeypatch.setattr(cli, "_parse_workspace_option", lambda url: [(url, "profile")])
    monkeypatch.setattr(cli, "prompt_yes_no", lambda *_a, **_k: False)
    result = CliRunner().invoke(cli.app, ["configure", *arguments])
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0].get("offer_smart_router_setup", False) is offered


@pytest.mark.parametrize("scope", [[], ["--user"], ["--global"], ["--global", "--user"]])
def test_configure_router_mixed_picker_obeys_scope(monkeypatch, scope):
    observed = []
    monkeypatch.setattr(
        controls, "interactive", lambda ctx, *, machine=False: observed.append(machine)
    )
    result = CliRunner().invoke(cli.app, ["configure", "smart-router", *scope])
    if len(scope) == 2:
        assert result.exit_code != 0
        assert not observed
    else:
        assert result.exit_code == 0, result.output
        assert observed == [("--global" in scope)]


def test_configure_router_action_and_targets_forwarded(monkeypatch):
    observed = []
    monkeypatch.setattr(controls, "change", lambda ctx, **kwargs: observed.append(kwargs))
    runner = CliRunner()
    result = runner.invoke(cli.app, ["configure", "smart-router", "enable", "claude,cowork"])
    assert result.exit_code == 0, result.output
    assert observed[-1] == {
        "action": "enable",
        "agents": None,
        "all_agents": False,
        "machine": False,
        "targets": ["claude,cowork"],
    }
    result = runner.invoke(cli.app, ["configure", "smart-router", "disable", "--all", "--global"])
    assert result.exit_code == 0, result.output
    assert observed[-1]["machine"] is True
    assert observed[-1]["action"] == "disable"
    assert observed[-1]["all_agents"] is True


def test_configure_router_honors_parent_scope_and_refuses_read_only(monkeypatch):
    observed = []
    monkeypatch.setattr(
        controls, "interactive", lambda ctx, *, machine=False: observed.append(machine)
    )
    runner = CliRunner()
    result = runner.invoke(cli.app, ["configure", "--global", "smart-router"])
    assert result.exit_code == 0, result.output
    assert observed == [True]
    for option in ("--dry-run", "--preserve-sessions"):
        result = runner.invoke(cli.app, ["configure", option, "smart-router"])
        assert result.exit_code != 0
    assert observed == [True]


def test_configure_router_rejects_target_without_action_and_invalid_action(monkeypatch):
    monkeypatch.setattr(controls, "interactive", lambda *_a, **_k: pytest.fail("no picker"))
    runner = CliRunner()
    for args in (["--agents", "claude"], ["bad-action"]):
        result = runner.invoke(cli.app, ["configure", "smart-router", *args])
        assert result.exit_code != 0


@pytest.mark.parametrize(
    ("selection", "action"), [(["install"], "install"), ([], None), (None, None)]
)
def test_configure_checkbox_changes_only_configured_targets(monkeypatch, selection, action):
    from ucode import ui

    applied = []
    monkeypatch.setattr(controls, "_install_targets", lambda: {"claude", "cowork"})
    monkeypatch.setattr(controls, "_installed", lambda: {"claude", "cowork"})
    prompts = []

    def select(prompt, options, preselected):
        prompts.append((options, preselected))
        return selection

    monkeypatch.setattr(ui, "prompt_for_multi_selection", select)
    monkeypatch.setattr(controls, "change", lambda ctx, **kwargs: applied.append(kwargs))
    ctx = object()
    controls.offer_installation(ctx, {"codex"})
    assert not prompts
    controls.offer_installation(ctx, {"claude"})
    assert prompts == [([("install", "Install Smart Router")], ["install"])]
    if action is None:
        assert not applied
    else:
        assert applied[0]["action"] == action
        assert set(applied[0]["agents"].split(",")) == {"claude", "cowork"}


def test_configure_picker_cancel_preserves_preferences(monkeypatch):
    monkeypatch.setattr(controls, "_installed", lambda: {"cowork"})
    monkeypatch.setattr(controls, "_select", lambda *_a, **_k: None)
    monkeypatch.setattr(controls, "change", lambda *_a, **_k: pytest.fail("cancel must not write"))
    controls.interactive(object())


@pytest.mark.parametrize("managed", [False, True])
def test_workspace_setup_offers_only_successful_agents(monkeypatch, managed):
    state = {
        "workspace": "https://example.test",
        "profile": "profile",
        "available_tools": ["claude"],
    }
    calls = []
    monkeypatch.setattr(
        cli, "_prompt_for_configuration", lambda *_: (state["workspace"], "profile")
    )
    monkeypatch.setattr(cli, "_configure_shared_workspace_states", lambda *_a, **_k: [dict(state)])
    monkeypatch.setattr(cli, "save_state", lambda *_: None)
    monkeypatch.setattr(cli, "load_state", lambda: dict(state))
    policy = {"enabled_agents": {"codex": {}, "claude": {}}} if managed else None
    monkeypatch.setattr(cli, "_refresh_configured_policy", lambda *_a: (policy, False))
    monkeypatch.setattr(cli, "_summarize_managed_config", lambda *_a: None)
    monkeypatch.setattr(cli, "refuse_user_scope_over_managed_files", lambda *_a: None)
    monkeypatch.setattr(cli, "_withdraw_kilo_native_config", lambda: None)
    monkeypatch.setattr(cli, "check_gateway_endpoint", lambda *_a: True)
    monkeypatch.setattr(cli, "prompt_for_tools", lambda *_a: ["codex", "claude"])
    monkeypatch.setattr(cli, "install_tool_binary", lambda *_a, **_k: True)
    monkeypatch.setattr(cli, "_maybe_select_provider_service", lambda _tool, s: s)
    monkeypatch.setattr(
        cli,
        "configure_selected_tools",
        lambda s, _tools, **_k: {**s, "last_configured_tools": ["codex"]},
    )
    monkeypatch.setattr(cli, "_configure_managed_mcp_servers", lambda *_a, **_k: None)
    monkeypatch.setattr(cli, "_configure_managed_skills", lambda *_a, **_k: None)
    monkeypatch.setattr(cli, "_restore_mcp_after_workspace_switch", lambda *_a: None)
    monkeypatch.setattr(
        cli, "_configure_smart_router_for_tools", lambda _ctx, tools: calls.append(tools)
    )
    context = typer.Context(typer.main.get_command(cli.app))
    assert (
        cli.configure_workspace_command(offer_smart_router_setup=True, smart_router_context=context)
        == 0
    )
    assert calls == [["codex"]]


def test_status_is_available_with_dry_run(monkeypatch):
    calls = []
    monkeypatch.setattr(controls, "status", lambda *, machine=False: calls.append(machine))
    result = CliRunner().invoke(cli.app, ["configure", "--dry-run", "smart-router", "status"])
    assert result.exit_code == 0, result.output
    assert calls == [False]


@pytest.mark.parametrize("selection", [[], ["install"]])
def test_machine_setup_leaves_unchecked_install_alone(monkeypatch, selection):
    from ucode import ui
    from ucode.smart_routing import managed_native_claude

    observed = []
    monkeypatch.setattr(managed_native_claude, "install_available", lambda: True)
    monkeypatch.setattr(managed_native_claude, "active_policy", lambda: {"managed": True})
    monkeypatch.setattr(ui, "prompt_for_multi_selection", lambda *a, **kw: selection)
    monkeypatch.setattr(
        controls, "change", lambda ctx, **kw: observed.append((kw["action"], kw["machine"]))
    )
    controls.offer_installation(None, {"claude"}, machine=True)
    assert observed == ([("install", True)] if selection else [])


def test_invalid_machine_installation_keeps_configure_successful(monkeypatch, capsys):
    from ucode.smart_routing import managed_native_claude

    def broken():
        raise ValueError("invalid model policy")

    monkeypatch.setattr(managed_native_claude, "install_available", lambda: True)
    monkeypatch.setattr(managed_native_claude, "active_policy", broken)
    controls.offer_installation(None, {"claude"}, machine=True)
    assert "invalid model policy" in capsys.readouterr().err


def test_optional_smart_router_failure_keeps_configured_agents(monkeypatch, capsys):
    def failed(*args, **kwargs):
        raise typer.Exit(1)

    monkeypatch.setattr(controls, "_install_targets", lambda: {"claude"})
    monkeypatch.setattr("ucode.ui.prompt_for_multi_selection", lambda *a, **kw: ["install"])
    monkeypatch.setattr(controls, "change", failed)
    cli._configure_smart_router_for_tools(
        typer.Context(typer.main.get_command(cli.app)), ["claude"]
    )
    captured = capsys.readouterr()
    assert "ug configure smart-router" in captured.out + captured.err


@pytest.mark.parametrize("policy", ["active", "absent", "invalid"])
def test_machine_picker_reads_policy_before_selection(monkeypatch, policy):
    from ucode.smart_routing import managed_native_claude

    def read():
        if policy == "invalid":
            raise ValueError("Broken policy")
        return {"workspace": "https://example.test"} if policy == "active" else None

    picks = []
    monkeypatch.setattr(managed_native_claude, "active_policy", read)
    monkeypatch.setattr(controls, "has_terminal", lambda: True)
    monkeypatch.setattr(
        "ucode.ui.prompt_for_multi_selection", lambda *a, preselected: picks.append(preselected)
    )
    result = CliRunner().invoke(cli.app, ["configure", "smart-router", "--global"])
    if policy == "invalid":
        assert result.exit_code == 1 and not picks
    else:
        assert result.exit_code == 0, result.output
        assert picks == [{"claude"} if policy == "active" else set()]
