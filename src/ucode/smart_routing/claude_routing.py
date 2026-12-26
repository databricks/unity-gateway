"""Claude Code smart-routing hook helpers.

Claude-specific configuration on top of the shared
:mod:`ucode.smart_routing.routing` core: the spawn-tool detector, the subagent
notice, and the artifact paths. :mod:`ucode.smart_routing.v2` builds the requests.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ucode.config_io import APP_DIR
from ucode.smart_routing import routing, session_log

# Claude Code's subagent-spawn tool (renamed Task -> Agent); match both.
SPAWN_AGENT_TOOL_NAMES = ("Agent", "Task")
CANARY_PATH = APP_DIR / "claude-smart-routing-canary.json"
AUDIT_PATH = APP_DIR / "claude-smart-routing-audit.jsonl"
DECISIONS_PATH = APP_DIR / "claude-smart-routing-decisions.jsonl"
SUBAGENT_NOTICE_CONFIG = routing.SubagentNoticeConfig(
    name_field="subagent_type",
    prompt_field="prompt",
    display_model_mapper=routing.unwrap_anthropic_gateway_model,
    leading_newline=True,
)


# Claude Code CLI options that consume a following value (from `claude --help`);
# their values must not be mistaken for the seed prompt. Options whose value is
# optional (`-c`/`-d`/`-r`/`-w`) are intentionally omitted — treating them as
# booleans is safe here (we only skip the flag, never a following positional).
CLAUDE_VALUE_OPTIONS = frozenset(
    {
        "-n",
        "--name",
        "-m",
        "--model",
        "--add-dir",
        "--agent",
        "--agents",
        "--allowed-tools",
        "--disallowed-tools",
        "--tools",
        "--append-system-prompt",
        "--system-prompt",
        "--betas",
        "--debug-file",
        "--effort",
        "--fallback-model",
        "--file",
        "--input-format",
        "--output-format",
        "--json-schema",
        "--max-budget-usd",
        "--mcp-config",
        "--permission-mode",
        "--plugin-dir",
        "--plugin-url",
        "--remote-control-session-name-prefix",
        "--session-id",
        "--setting-sources",
        "--settings",
    }
)


def is_spawn_agent_tool(tool_name: Any) -> bool:
    """Return whether a hook payload names Claude Code's subagent spawn tool."""
    if not isinstance(tool_name, str):
        return False
    return tool_name.strip().lower() in (name.lower() for name in SPAWN_AGENT_TOOL_NAMES)


# Hooks run on every spawn and transcripts grow unbounded, so only the tail is read.
TRANSCRIPT_TAIL_BYTES = 2 * 1024 * 1024
_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
# Human actions whose newest turn carries no model instruction: the backward
# scan stops here instead of replaying an older message.
_STOP_PREFIXES = (
    "<command-name>",
    "<command-message>",
    "<bash-input>",
    "<bash-stdout>",
    "<bash-stderr>",
)
# Harness-generated output that arrives as user-type entries or queued
# commands; the human's own message before them is still their latest
# instruction, so these only skip.
_HARNESS_PREFIXES = (
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<task-notification>",
    "<agent-message",
    "[Request interrupted",
)


# session_id arrives from outside this module; only a UUID-like run of hex digits
# and dashes may become a path, so separators and glob metacharacters never do.
_SESSION_ID_RE = re.compile(r"[0-9a-fA-F-]{1,128}")


def _session_transcript_path(session_id: Any) -> str | None:
    """The session transcript derived from its id, or None.

    The native mod's spawn payload carries no ``transcript_path``, but Claude
    stores transcripts at ``<config dir>/projects/<munged cwd>/<session id>.jsonl``.
    The munged cwd is unknown, so the projects tree is globbed; session ids are
    unique, so at most one file matches.
    """
    if not isinstance(session_id, str):
        return None
    session_id = session_id.strip()
    if not _SESSION_ID_RE.fullmatch(session_id):
        return None
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    try:
        for match in (Path(config_dir) / "projects").glob(f"*/{session_id}.jsonl"):
            return str(match)
    except OSError:
        return None
    return None


def latest_user_instruction(payload: dict[str, Any]) -> str | None:
    """The human's most recent message in the hook's session transcript, or None.

    Reads only the transcript tail and keeps only the user's own words: tool
    results, meta and compact summaries, subagent (sidechain) turns, and harness
    wrappers are skipped, and system-reminder blocks are stripped. A queued
    mid-turn message (an ``attachment/queued_command`` entry) counts as the
    newest words. When the newest human turn itself carries no usable text — a
    slash command or an image-only turn — the scan stops instead of falling back
    to an older message, so a stale model preference is never replayed. Nested
    subagent transcripts hold only sidechain entries, so they yield None. Any
    failure omits the field; routing must never break on this.
    """
    for line in reversed(_transcript_tail_lines(payload)):
        text = _user_message_text(line)
        if text is _STOP_SCAN:
            return None
        if isinstance(text, str) and text:
            return routing.capped_user_instruction(text)
    return None


def _transcript_tail_lines(payload: dict[str, Any]) -> list[str]:
    """The tail lines of the hook's session transcript, or [] when unreadable."""
    path = payload.get("transcript_path")
    if not isinstance(path, str) or not path:
        path = _session_transcript_path(payload.get("session_id"))
    if not path:
        return []
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - TRANSCRIPT_TAIL_BYTES))
            return handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


class _StopScan:
    """Sentinel: the newest human turn exists but carries no usable instruction."""


_STOP_SCAN = _StopScan()


def _classify_text(text: str) -> str | None | _StopScan:
    """Classify one human-authored raw text for the backward scan.

    Shared by user entries and queued commands so the wrapper treatment
    cannot drift: harness output skips, stop wrappers (slash commands, bash
    lines) stop the scan, anything else is the instruction.
    """
    text = _SYSTEM_REMINDER_RE.sub("", text).strip()
    if any(text.startswith(prefix) for prefix in _HARNESS_PREFIXES):
        # Harness-generated output (task notifications, command output, interrupt
        # markers): not a human turn, so the user's message before it stands.
        return None
    if not text or any(text.startswith(prefix) for prefix in _STOP_PREFIXES):
        return _STOP_SCAN
    return text


def _content_text(content: object) -> str | None:
    """The plain text of one message content, or None when it is not text-bearing.

    A tool_result block marks the turn as a tool reply, not user words.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        blocks = [block for block in content if isinstance(block, dict)]
        if any(block.get("type") == "tool_result" for block in blocks):
            return None
        return "\n".join(block["text"] for block in blocks if isinstance(block.get("text"), str))
    return None


def _user_message_text(line: str) -> str | None | _StopScan:
    """The user-authored text of one transcript entry.

    Returns the text, None for entries that are not a human turn (harness
    noise, tool replies, subagent turns, other entry types), or ``_STOP_SCAN``
    for a genuine human turn whose text is unusable, so the caller stops
    instead of replaying an older message.
    """
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    if not isinstance(entry, dict):
        return None
    if entry.get("isMeta") or entry.get("isCompactSummary") or entry.get("isSidechain"):
        return None
    if entry.get("type") == "attachment":
        # A message typed mid-turn is recorded as a queued_command attachment
        # rather than a user entry; its prompt is the human's newest words.
        # Task notifications and agent hand-backs also queue as queued_command
        # attachments (their prompts are wrapper text), so the same wrapper
        # treatment as user entries applies. A pasted block list (image + text)
        # is handled like user content.
        attachment = entry.get("attachment")
        if isinstance(attachment, dict) and attachment.get("type") == "queued_command":
            if _is_peer_queued_command(attachment):
                return None
            prompt = _content_text(attachment.get("prompt"))
            if prompt is not None:
                return _classify_text(prompt)
        return None
    if entry.get("type") != "user":
        return None
    message = entry.get("message")
    if not isinstance(message, dict):
        return None
    text = _content_text(message.get("content"))
    if text is None:
        return None
    return _classify_text(text)


def _is_peer_queued_command(attachment: dict[str, Any]) -> bool:
    """A queued command another session sent (nested isMeta or a peer origin)."""
    origin = attachment.get("origin")
    return bool(attachment.get("isMeta")) or (
        isinstance(origin, dict) and origin.get("kind") == "peer"
    )


def is_queued_peer_prompt(payload: dict[str, Any]) -> bool:
    """Match a prompt against a queued peer entry since the last real user turn."""
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.startswith("<cross-session-message "):
        return False
    for line in reversed(_transcript_tail_lines(payload)):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        attachment = entry.get("attachment")
        if entry.get("type") == "attachment" and isinstance(attachment, dict):
            # Several commands can queue before the hook runs, so unrelated queued
            # commands are skipped; the newest one carrying this exact text decides.
            if (
                attachment.get("type") == "queued_command"
                and _content_text(attachment.get("prompt")) == prompt
            ):
                return _is_peer_queued_command(attachment)
            continue
        if entry.get("type") == "user" and _user_message_text(line) is not None:
            return False
    return False


def record_session_start(payload: dict[str, Any]) -> None:
    """Write a canary proving Claude Code trusted and ran the routing hooks."""
    routing.record_session_start(CANARY_PATH, payload)


def record_subagent_start(payload: dict[str, Any]) -> dict[str, Any]:
    """Append the model Claude Code actually selected for a routed subagent."""
    from ucode.smart_routing import orchestrator

    # The child's <agent-message> hand-back names this agent_id; recording it here lets
    # the prompt hooks treat that hand-back as the current turn, not a new request.
    orchestrator.note_subagent_start(payload, agent=orchestrator.AGENT_CLAUDE)
    return routing.record_subagent_start(DECISIONS_PATH, AUDIT_PATH, payload)


def record_subagent_result(payload: dict[str, Any]) -> dict[str, Any] | None:
    if not is_spawn_agent_tool(payload.get("tool_name")):
        return None
    return routing.record_subagent_result(DECISIONS_PATH, AUDIT_PATH, payload)


def record_subagent_hook_output(
    event: str, payload: dict[str, Any], environment: Mapping[str, str]
) -> dict[str, str] | None:
    from ucode.smart_routing.config import subagent_model_visible

    record = (
        record_subagent_start(payload)
        if event == "record-subagent"
        else record_subagent_result(payload)
    )
    return routing.subagent_hook_output(
        record, agent_name="Claude Code", show_model=subagent_model_visible(environment)
    )


def main(argv: list[str]) -> None:
    """Record a result without loading the CLI or launch-time routing code.

    This hook only reads local controls and writes the audit; it makes no network
    requests and does not initialize TLS.
    """
    if not argv or argv[-1] != "record-subagent-result":
        return
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return
    if not isinstance(payload, dict) or not is_spawn_agent_tool(payload.get("tool_name")):
        return
    from ucode.constants import AGENT_CLAUDE
    from ucode.smart_routing.config import smart_routing_enabled
    from ucode.smart_routing.session_env import effective_environment

    environment = effective_environment(agent=AGENT_CLAUDE)
    if not smart_routing_enabled(environment, default=False, agent=AGENT_CLAUDE):
        return
    output = record_subagent_hook_output(argv[-1], payload, environment)
    if output is not None:
        sys.stdout.write(json.dumps(output))


def clear_routing_artifacts() -> None:
    """Remove ucode-owned routing canary, audit, lock, decision, and session log files."""
    routing.clear_artifacts(
        (CANARY_PATH, AUDIT_PATH, routing.audit_lock_path(AUDIT_PATH), DECISIONS_PATH)
    )
    session_log.clear_logs()


if __name__ == "__main__":
    main(sys.argv[1:])
