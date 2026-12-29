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
import os
import shlex
import socket
import sys
from pathlib import Path

from ucode.databricks import build_auth_token_argv
from ucode.smart_routing import claude_poll_hold, claude_routing, hooks
from ucode.smart_routing.hooks import route_args

ROUTING_HOOK_COMMAND_MARKER = "claude-router-hook"
SPAWN_TOOL_MATCHER = "|".join(claude_routing.SPAWN_AGENT_TOOL_NAMES)
ROUTE_FIRST_PROMPT_EVENT = "route-first-prompt"
ROUTE_SUBAGENT_MOD_EVENT = "route-subagent-mod"
ROUTE_VALIDATION_MOD_EVENT = "route-validation-mod"
MOD_EVENTS = frozenset({ROUTE_SUBAGENT_MOD_EVENT, ROUTE_VALIDATION_MOD_EVENT})
FIRST_PROMPT_HOOK_MARKER = f"{ROUTING_HOOK_COMMAND_MARKER} {ROUTE_FIRST_PROMPT_EVENT}"
FIRST_PROMPT_SOCKET_ENV = "UCODE_CLAUDE_V2_SOCKET"
HOLD_PENDING = "pending"
HOLD_FAILED = "failed"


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
    # A stale socket and digest can survive failed cleanup; only a live hold owns a prompt.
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


def _routing_hook_groups(state: dict) -> dict[str, list[dict]]:
    session_argv = routing_hook_argv(state, "session-start")
    subagent_argv = routing_hook_argv(state, "record-subagent")
    result_argv = _module_hook_argv(claude_routing.__name__, "record-subagent-result")
    hold_argv = _module_hook_argv(claude_poll_hold.__name__, claude_poll_hold.HOLD_EVENT)
    recorder = _routing_command_hook(
        _module_hook_argv(claude_poll_hold.__name__, claude_poll_hold.RECORD_EVENT)
    )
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
            },
            {"matcher": SPAWN_TOOL_MATCHER, "hooks": [_routing_command_hook(result_argv)]},
        ],
        "PostToolUseFailure": [
            {"matcher": SPAWN_TOOL_MATCHER, "hooks": [_routing_command_hook(result_argv)]}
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


def _module_hook_argv(module: str, event: str) -> list[str]:
    """Build hook arguments that run ``module`` directly.

    Avoid per-call CLI import overhead. ``-P`` keeps a ``ucode``
    package in the project's working directory from shadowing the installed one.
    """
    return [
        sys.executable,
        "-P",
        "-m",
        module,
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
    # The route-subagent hook resolves the router's chosen arm back to a routable
    # workspace id, so it needs the discovered claude model ids; both agents' hooks
    # build their options with the one shared builder.
    claude_models = state.get("claude_models")
    models = (
        [model for model in claude_models.values() if isinstance(model, str) and model]
        if isinstance(claude_models, dict)
        else []
    )
    return [
        *argv,
        *route_args({**state, "launch_provider": state.get("_claude_launch_provider")}, models),
    ]


def _routing_command_hook(argv: list[str], *, timeout: int = 35, status: str | None = None) -> dict:
    hook = {
        "type": "command",
        "command": shlex.join(argv),
        "timeout": timeout,
    }
    if status:
        hook["statusMessage"] = status
    return hook
