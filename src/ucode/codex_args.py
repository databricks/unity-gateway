"""Codex option boundaries shared by launch policy and cloud transport."""

from __future__ import annotations

_CODEX_VALUE_OPTIONS = {
    "--model",
    "-m",
    "--config",
    "-c",
    "--profile",
    "-p",
    "--sandbox",
    "-s",
    "--ask-for-approval",
    "-a",
    "--cd",
    "-C",
    "--image",
    "-i",
    "--add-dir",
    "--enable",
    "--disable",
    "--local-provider",
    "--remote",
    "--env",
    "--remote-auth-token-env",
    # Options consumed by ug before forwarding to native Codex.
    "--provider",
    "--model-location",
    "--client-id",
    "--redirect-url",
    "--scopes",
    "--smart-router-feedback",
}

_CODEX_SWITCHES = {
    "--search",
    "--last",
    "--all",
    "--include-non-interactive",
    "--cloud",
    "--oss",
    "--full-auto",
    "--approve-for-me",
    "--strict-config",
    "--no-alt-screen",
    "--no-daemon",
    "--worktree",
    "--dangerously-bypass-approvals-and-sandbox",
    "--dangerously-bypass-hook-trust",
    "--refresh",
    "--skip-preflight",
    "--enable-smart-routing",
    "--disable-smart-routing",
}

_CODEX_EXEC_VALUE_OPTIONS = {
    "--color",
    "--output-schema",
    "-o",
    "--output-last-message",
    "--thread-source",
    "--cyber-access-program",
}


def codex_option_end(args: list[str], index: int, *, exec_options: bool = False) -> int | None:
    """Return the first token after a known value option, without changing argv."""
    arg = args[index]
    flag, separator, _ = arg.partition("=")
    value_options = _CODEX_VALUE_OPTIONS
    if exec_options:
        value_options = value_options | _CODEX_EXEC_VALUE_OPTIONS
    if flag in value_options:
        if separator:
            return index + 1
        if flag in {"--image", "-i"}:
            # Native clap consumes FILE... greedily only for the split form.
            end = index + 1
            while end < len(args) and (args[end] == "-" or not args[end].startswith("-")):
                end += 1
            return end
        return index + 2
    if not arg.startswith("--") and len(arg) > 2 and arg[:2] in value_options:
        return index + 1
    return None


def codex_command_index(args: list[str]) -> int | None:
    """Locate a command after known ug/Codex options, leaving ambiguous argv native."""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            return None
        if not arg.startswith("-"):
            return index
        end = codex_option_end(args, index)
        if end is not None:
            index = end
        elif arg in _CODEX_SWITCHES:
            index += 1
        else:
            return None  # Unknown options may consume the next token.
    return None
