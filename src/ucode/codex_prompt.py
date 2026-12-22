"""Recognize fresh native Codex prompts without changing forwarded arguments."""

from __future__ import annotations

import re
import subprocess
from functools import lru_cache

from ucode.os_compatibility import subprocess_cross_os

_COMMANDS = {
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
}
_VALUE_OPTIONS = {
    "-c",
    "--config",
    "-m",
    "--model",
    "-p",
    "--profile",
    "-s",
    "--sandbox",
    "-a",
    "--ask-for-approval",
    "-C",
    "--cd",
    "--add-dir",
    "--enable",
    "--disable",
    "-i",
    "--image",
}
_SWITCHES = {
    "--search",
    "--approve-for-me",
    "--full-auto",
    "--strict-config",
    "--no-alt-screen",
    "--no-daemon",
    "--worktree",
    "--dangerously-bypass-approvals-and-sandbox",
    "--dangerously-bypass-hook-trust",
}


@lru_cache(maxsize=1)
def _native_commands() -> frozenset[str] | None:
    try:
        result = subprocess_cross_os.run(
            ["codex", "--help"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    commands = result.stdout.partition("Commands:\n")[2].partition("\nArguments:")[0]
    if result.returncode or not commands:
        return None
    names = set(re.findall(r"^  ([a-z][a-z0-9-]*)\s", commands, re.MULTILINE))
    for aliases in re.findall(r"\[aliases: ([^]]+)\]", commands):
        names.update(alias.strip() for alias in aliases.split(","))
    return frozenset(names) if names else None


def codex_initial_prompt(tool_args: list[str]) -> str | None:
    """Return a fresh TUI prompt; decline commands and ambiguous/unsupported options."""
    prompt = None
    index = 0
    while index < len(tool_args):
        arg = tool_args[index]
        index += 1
        if arg == "--":
            remaining = tool_args[index:]
            return remaining[0] if prompt is None and len(remaining) == 1 else None
        if arg.startswith("-"):
            flag, separator, value = arg.partition("=")
            if flag in _VALUE_OPTIONS:
                if separator:
                    if not value:
                        return None
                else:
                    if index == len(tool_args) or tool_args[index].startswith("-"):
                        return None
                    index += 1
                if flag in {"-i", "--image"}:
                    while index < len(tool_args) and not tool_args[index].startswith("-"):
                        index += 1
            elif not arg.startswith("--") and len(arg) > 2 and arg[:2] in _VALUE_OPTIONS:
                if arg[:2] == "-i":
                    while index < len(tool_args) and not tool_args[index].startswith("-"):
                        index += 1
            elif arg not in _SWITCHES:
                return None
        elif prompt is None:
            if arg in _COMMANDS:
                return None
            if not any(char.isspace() for char in arg):
                commands = _native_commands()
                if commands is None or arg in commands:
                    return None
            prompt = arg
        else:
            return None
    return prompt


def codex_server_options(tool_args: list[str]) -> tuple[list[str], list[str]]:
    """Forward CLI config to the engine; native TUI still owns runtime/profile options."""
    overrides = []
    switches = []
    index = 0
    while index < len(tool_args):
        arg = tool_args[index]
        if arg == "--":
            break
        start = index
        index += 1
        flag, separator, value = arg.partition("=")
        if flag in _VALUE_OPTIONS:
            if not separator:
                if index == len(tool_args):
                    break
                value = tool_args[index]
                index += 1
        elif arg.startswith("-c") and not arg.startswith("--") and len(arg) > 2:
            flag, value = "-c", arg[2:].removeprefix("=")
        elif arg == "--dangerously-bypass-hook-trust":
            switches.append(arg)
            continue
        elif arg == "--strict-config":
            overrides.append(arg)
            continue
        else:
            continue
        if flag in {"-c", "--config"} and value.partition("=")[0].strip() != "profile":
            overrides.extend(tool_args[start:index])
        elif flag in {"--enable", "--disable"}:
            overrides.extend(tool_args[start:index])
    return switches, overrides


def codex_local_tui_options(tool_args: list[str]) -> set[str]:
    """Options native Codex rejects when attaching its TUI to a remote engine."""
    local = set()
    index = 0
    while index < len(tool_args):
        arg = tool_args[index]
        if arg == "--":
            break
        index += 1
        flag, separator, _ = arg.partition("=")
        if flag in {"--worktree", "--add-dir"}:
            local.add(flag)
        if flag in _VALUE_OPTIONS and not separator:
            index += 1
    return local


def codex_remote_tui_args(tool_args: list[str]) -> list[str]:
    """UG already starts a dedicated engine, so its remote TUI needs no daemon selector."""
    forwarded = []
    index = 0
    while index < len(tool_args):
        arg = tool_args[index]
        if arg == "--":
            forwarded.extend(tool_args[index:])
            break
        index += 1
        if arg != "--no-daemon":
            forwarded.append(arg)
        flag, separator, _ = arg.partition("=")
        if flag in _VALUE_OPTIONS and not separator and index < len(tool_args):
            forwarded.append(tool_args[index])
            index += 1
    return forwarded
