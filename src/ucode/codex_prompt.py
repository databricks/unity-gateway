"""Recognize fresh native Codex prompts without changing forwarded arguments."""

from __future__ import annotations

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
            prompt = arg
        else:
            return None
    return prompt
