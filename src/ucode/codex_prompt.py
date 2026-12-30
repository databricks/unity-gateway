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


def codex_initial_prompt(tool_args: list[str], *, before_bootstrap: bool = False) -> str | None:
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
                if flag in {"-i", "--image"} and not separator:
                    while index < len(tool_args) and not tool_args[index].startswith("-"):
                        index += 1
            elif len(arg) > 2 and arg[:2] in _VALUE_OPTIONS:
                continue
            elif arg not in _SWITCHES:
                return None
        elif prompt is None:
            if arg in _COMMANDS:
                return None
            if not before_bootstrap and not any(char.isspace() for char in arg):
                commands = _native_commands()
                if commands is None or arg in commands:
                    return None
            prompt = arg
        else:
            return None
    return prompt
