"""Native initial prompt classification, without rewriting argv."""

import shutil

import pytest

from tests.conftest import isolate_cli_env, write_fake_executable
from ucode import codex_prompt
from ucode.agents.args import explicit_model_arg_value, has_explicit_model_arg
from ucode.codex_prompt import codex_initial_prompt
from ucode.smart_routing.codex_launch import CodexLaunch


@pytest.fixture
def native_commands(monkeypatch):
    monkeypatch.setattr(
        codex_prompt, "_native_commands", lambda: frozenset({"exec", "help", "future-command"})
    )


@pytest.mark.parametrize(
    "args,prompt",
    [
        (["summarize the diff"], "summarize the diff"),
        (["--dangerously-bypass-hook-trust", "--approve-for-me", "hi"], "hi"),
        (["-c", "developer_instructions=exec", "hi"], "hi"),
        (["--config=model=exec", "--model", "review", "hi"], "hi"),
        (["-cmodel=exec", "-mreview", "hi"], "hi"),
        (["-p", "exec", "-C", "review", "hi"], "hi"),
        (["--sandbox=workspace-write", "--ask-for-approval", "never", "hi"], "hi"),
        (["hi", "--search"], "hi"),
        (["--", "exec"], "exec"),
        (["--search", "--", "--help"], "--help"),
        (["--", "--model=literal"], "--model=literal"),
        (["--image", "a.png", "b.png", "--", "hi"], "hi"),
        (["--image=a.png", "b.png", "--", "hi"], None),
        (["-ia.png", "b.png", "--", "hi"], None),
        (["-ia.png", "b.png"], "b.png"),
        (["--image=a.png", "summarize the diagram"], "summarize the diagram"),
        (["-i=a.png", "hi"], "hi"),
        (["--image=a.png", "exec"], None),
        ([], None),
        (["--search"], None),
        (["hi", "extra"], None),
        (["--remote=ws://localhost:1", "hi"], None),
        (["--remote", "ws://localhost:1", "hi"], None),
        (["--cloud", "hi"], None),
        (["--oss", "hi"], None),
        (["--unknown", "hi"], None),
        (["--unknown=value", "hi"], None),
        (["hi", "--help"], None),
        (["hi", "-V"], None),
        (["--model"], None),
        (["--model="], None),
        (["--model", "--", "hi"], None),
        (["-"], None),
        (["--image", "a.png", "b.png"], None),
    ],
)
@pytest.mark.usefixtures("native_commands")
def test_native_prompt(args, prompt):
    before = args.copy()
    assert codex_initial_prompt(args) == prompt
    assert args == before


def test_single_word_prompt_checks_installed_commands(tmp_path, monkeypatch):
    write_fake_executable(
        tmp_path,
        "codex",
        'assert sys.argv[1:] == ["--help"]\n'
        'print("Commands:\\n  future-command  Example [aliases: fc]\\n\\nArguments:")',
    )
    isolate_cli_env(monkeypatch, tmp_path)
    # The default unit fixture disables Windows .cmd lookup.
    monkeypatch.setattr(codex_prompt.subprocess_cross_os, "shutil", shutil)
    codex_prompt._native_commands.cache_clear()
    try:
        assert codex_initial_prompt(["hi"]) == "hi"
        assert codex_initial_prompt(["future-command"]) is None
        assert codex_initial_prompt(["fc"]) is None
        assert codex_initial_prompt(["--", "fc"]) == "fc"
    finally:
        codex_prompt._native_commands.cache_clear()


@pytest.mark.parametrize(
    "command",
    [
        "agents",
        "exec",
        "e",
        "review",
        "login",
        "logout",
        "mcp",
        "mcp-server",
        "plugin",
        "app",
        "app-server",
        "remote-control",
        "completion",
        "update",
        "doctor",
        "sandbox",
        "debug",
        "resume",
        "queue",
        "archive",
        "delete",
        "migrate-rollouts",
        "migrate-nfs-db",
        "unarchive",
        "fork",
        "exec-server",
        "features",
        "help",
        "cloud",
        "apply",
        "a",
    ],
)
def test_native_command_is_not_a_prompt(command):
    assert codex_initial_prompt(["-c", "developer_instructions=x", command]) is None
    assert codex_initial_prompt(["--", command]) == command


@pytest.mark.parametrize("commands", [None, frozenset({"future-command"})])
def test_unknown_native_command_is_not_assumed_to_be_a_prompt(monkeypatch, commands):
    monkeypatch.setattr(codex_prompt, "_native_commands", lambda: commands)
    assert codex_initial_prompt(["future-command"]) is None
    assert codex_initial_prompt(["--", "future-command"]) == "future-command"


@pytest.mark.parametrize("model_arg", ["-mpinned", "-m=pinned", "--model=pinned"])
def test_attached_model_values_pin_the_launch(model_arg):
    args = [model_arg, "initial prompt"]
    assert has_explicit_model_arg(args)
    assert explicit_model_arg_value(args) == "pinned"
    assert not has_explicit_model_arg(["--", model_arg])
    assert explicit_model_arg_value(["--", model_arg]) is None


def test_server_options_respect_option_values_and_literal_prompt():
    args = [
        "-c",
        "--dangerously-bypass-hook-trust",
        "--profile",
        "team",
        "-c",
        'profile="team"',
        "-cmodel=pinned",
        "--enable",
        "hooks",
        "--",
        "--dangerously-bypass-hook-trust",
    ]
    launch = CodexLaunch.parse(args)
    assert launch.server_switches == []
    assert launch.server_args == [
        "-c",
        "--dangerously-bypass-hook-trust",
        "-cmodel=pinned",
        "--enable",
        "hooks",
    ]
    assert CodexLaunch.parse(
        ["--dangerously-bypass-hook-trust", "initial prompt"]
    ).server_switches == ["--dangerously-bypass-hook-trust"]


def test_no_daemon_selector_moves_to_ug_owned_engine_without_changing_input():
    args = ["--no-daemon", "-c", "--no-daemon", "initial prompt", "--", "--no-daemon"]
    before = args.copy()
    assert CodexLaunch.parse(args).tui_args == [
        "-c",
        "--no-daemon",
        "initial prompt",
        "--",
        "--no-daemon",
    ]
    assert args == before
    assert CodexLaunch.parse(["--worktree", "initial prompt"]).tui_args == [
        "--worktree",
        "initial prompt",
    ]
