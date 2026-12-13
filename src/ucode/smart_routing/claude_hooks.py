"""Claude Code hook configuration for smart subagent routing.

Written into ``~/.claude/ucode-settings.json`` under Claude Code's hook events.
The native Claude mod routes subagent calls. ``SessionStart`` and
``SubagentStart`` hooks drive the canary/audit trail, and the
``PreToolUse``/``PostToolUse`` poll-hold hooks keep routed subagents from
re-reading a running background task's output every few seconds.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shlex
import socket
import sys
from pathlib import Path

from ucode.databricks import build_auth_token_argv
from ucode.smart_routing import claude_poll_hold, hooks
from ucode.workspace import workspace_id_args

ROUTING_HOOK_COMMAND_MARKER = "claude-router-hook"
ROUTE_FIRST_PROMPT_EVENT = "route-first-prompt"
ROUTE_SUBAGENT_MOD_EVENT = "route-subagent-mod"
ROUTE_VALIDATION_MOD_EVENT = "route-validation-mod"
MOD_EVENTS = frozenset({ROUTE_SUBAGENT_MOD_EVENT, ROUTE_VALIDATION_MOD_EVENT})
FIRST_PROMPT_HOOK_MARKER = f"{ROUTING_HOOK_COMMAND_MARKER} {ROUTE_FIRST_PROMPT_EVENT}"
FIRST_PROMPT_SOCKET_ENV = "UCODE_CLAUDE_V2_SOCKET"
HOLD_PENDING = "pending"
HOLD_FAILED = "failed"
# The module hook's ownership question over the hold's own socket: the hold is the
# single authority on which events it owns, so the hook never guesses from state.
OWNS_EVENT_METHOD = "owns_event"
# A hold that cannot answer inside this window does not own the event; the query
# rides inside the routing budget, which is absolute.
OWNS_EVENT_TIMEOUT_S = 0.5


def sync_smart_routing_hooks(doc: dict, state: dict, *, enabled: bool) -> None:
    """Synchronize ucode-managed lifecycle hooks, removing legacy routing hooks."""
    groups = _routing_hook_groups(state) if enabled else {}
    hooks.sync_managed_hooks(doc, ROUTING_HOOK_COMMAND_MARKER, groups)


def remove_smart_routing_hooks(doc: dict) -> bool:
    """Remove only ucode-managed smart-routing hooks."""
    return hooks.remove_managed_hooks(doc, ROUTING_HOOK_COMMAND_MARKER)


def sync_first_prompt_hook(doc: dict, executable: str) -> None:
    """Add the first-prompt hook to a per-launch settings document."""
    groups = {
        "UserPromptSubmit": [
            {
                "hooks": [
                    _routing_command_hook(
                        [executable, ROUTING_HOOK_COMMAND_MARKER, ROUTE_FIRST_PROMPT_EVENT],
                        status="Selecting a model with Smart Routing",
                    )
                ]
            }
        ]
    }
    hooks.sync_managed_hooks(doc, FIRST_PROMPT_HOOK_MARKER, groups)


def held_prompt_record(socket_path: Path) -> Path:
    """The hold's record of the prompt it blocked, empty once its replay is submitted."""
    return socket_path.with_name(socket_path.name + ".held")


def held_prompt_digest(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def first_prompt_hold_active() -> bool:
    """Whether the launch's first-prompt hold socket is live, whatever its record says.

    Ownership of a prompt is decided per event, not per text: the module hook claims
    the session's first UserPromptSubmit for itself and defers it only while this
    socket is live. The hold's record stays the serve loop's own protocol state.
    """
    socket_path = os.environ.get(FIRST_PROMPT_SOCKET_ENV)
    if not socket_path:
        return False
    path = Path(socket_path)
    if not path.exists():
        return False
    if not hasattr(socket, "AF_UNIX"):
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.setblocking(False)
            return probe.connect_ex(str(path)) in (
                0,
                errno.EAGAIN,
                errno.EWOULDBLOCK,
                errno.EINPROGRESS,
            )
    except OSError:
        return False


def first_prompt_hold_owns_event(payload: dict) -> bool:
    """Ask the live first-prompt hold whether it owns this prompt event.

    The hold answers for the event it blocked and that event's replay, and for
    nothing else — not a ``/command`` it never claimed, not a failed route, not any
    later prompt. A missing or dead socket, or a query that errors or times out,
    answers no, so the prompt routes normally.
    """
    if not first_prompt_hold_active():
        return False
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return False
    request = {
        "method": OWNS_EVENT_METHOD,
        "prompt": prompt,
        "session_id": payload.get("session_id"),
    }
    for key in ("turn_id", "prompt_id"):
        value = payload.get(key)
        if isinstance(value, (str, int)) and str(value):
            request[key] = value
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(OWNS_EVENT_TIMEOUT_S)
        with client:
            client.connect(os.environ[FIRST_PROMPT_SOCKET_ENV])
            client.sendall((json.dumps(request) + "\n").encode())
            with client.makefile("rb") as stream:
                raw = stream.readline()
        response = json.loads(raw) if raw else None
    except (OSError, ValueError):
        return False
    return isinstance(response, dict) and response.get("owns") is True


def first_prompt_hold_owns(prompt: object) -> bool:
    """Whether this prompt is being routed by the launch's first-prompt hold."""
    socket_path = os.environ.get(FIRST_PROMPT_SOCKET_ENV)
    if (
        not socket_path
        or not isinstance(prompt, str)
        or not prompt.strip()
        or prompt.lstrip().startswith("/")
    ):
        return False
    try:
        digest = held_prompt_digest(prompt)
    except UnicodeError:
        return False
    path = Path(socket_path)
    if not path.exists():
        return False
    try:
        record = held_prompt_record(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        record = HOLD_PENDING
    except (OSError, UnicodeError):
        return False
    if record != HOLD_PENDING and record != digest:
        return False
    # A stale socket and digest can survive failed cleanup; only a live hold owns a
    # prompt, and liveness is the one probe every ownership check shares.
    return first_prompt_hold_active()


def _routing_hook_groups(state: dict) -> dict[str, list[dict]]:
    session_argv = routing_hook_argv(state, "session-start")
    subagent_argv = routing_hook_argv(state, "record-subagent")
    hold_argv = _poll_hook_argv(claude_poll_hold.HOLD_EVENT)
    recorder = _routing_command_hook(_poll_hook_argv(claude_poll_hold.RECORD_EVENT))
    # The recorder only writes state, so it runs in the background: a tool call
    # never waits on it. The hold hook must block, and exits fast for any call
    # that is not a subagent's poll of a running task.
    recorder["async"] = True
    return {
        "PreToolUse": [
            {
                "matcher": claude_poll_hold.POLL_TOOL_MATCHER,
                "hooks": [
                    # No status message: every Read and Bash call runs this hook and
                    # nearly all exit at once, so any text would flash on ordinary calls.
                    _routing_command_hook(hold_argv, timeout=claude_poll_hold.HOOK_TIMEOUT_SECONDS)
                ],
            }
        ],
        "PostToolUse": [
            {
                "matcher": claude_poll_hold.POLL_TOOL_MATCHER,
                "hooks": [recorder],
            }
        ],
        "SessionStart": [
            {
                "matcher": "startup|resume|clear",
                "hooks": [_routing_command_hook(session_argv)],
            }
        ],
        "SubagentStart": [
            {
                "hooks": [_routing_command_hook(subagent_argv)],
            }
        ],
    }


def _poll_hook_argv(event: str) -> list[str]:
    """The poll hook command: the hold module run directly, not through the ug CLI.

    Run directly to avoid per-call CLI import overhead. ``-P`` keeps a ``ucode``
    package in the project's working directory from shadowing the installed one.
    """
    return [
        sys.executable,
        "-P",
        "-m",
        claude_poll_hold.__name__,
        ROUTING_HOOK_COMMAND_MARKER,
        event,
    ]


def routing_hook_argv(state: dict, event: str) -> list[str]:
    """Build the shared CLI command for a lifecycle hook or native mod request."""
    workspace = str(state.get("workspace") or "")
    argv = [
        build_auth_token_argv(workspace, state.get("profile"), use_pat=bool(state.get("use_pat")))[
            0
        ],
        ROUTING_HOOK_COMMAND_MARKER,
        event,
    ]
    if event not in MOD_EVENTS:
        return argv
    argv += ["--host", workspace, *workspace_id_args(workspace)]
    profile = state.get("profile")
    if isinstance(profile, str) and profile:
        argv += ["--profile", profile]
    if state.get("use_pat"):
        argv.append("--use-pat")
    provider = state.get("_claude_launch_provider")
    if isinstance(provider, str) and provider:
        argv += ["--provider", provider]
    # The route-subagent hook resolves the router's chosen arm back to a routable
    # workspace id, so it needs the discovered claude model ids.
    claude_models = state.get("claude_models")
    if isinstance(claude_models, dict):
        for model in claude_models.values():
            if isinstance(model, str) and model:
                argv += ["--model", model]
    return argv


def _routing_command_hook(argv: list[str], *, timeout: int = 35, status: str | None = None) -> dict:
    hook = {
        "type": "command",
        "command": shlex.join(argv),
        "timeout": timeout,
    }
    if status:
        hook["statusMessage"] = status
    return hook
