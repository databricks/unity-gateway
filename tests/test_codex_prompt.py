"""Native initial prompt classification, without rewriting argv."""

import pytest

from ucode.codex_prompt import codex_initial_prompt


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
        (["--image=a.png", "b.png", "--", "hi"], "hi"),
        (["-ia.png", "b.png", "--", "hi"], "hi"),
        (["-ia.png", "b.png"], None),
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
def test_native_prompt(args, prompt):
    before = args.copy()
    assert codex_initial_prompt(args) == prompt
    assert args == before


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
