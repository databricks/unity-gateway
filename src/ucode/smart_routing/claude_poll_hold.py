"""Hold routed-subagent polls of running background tasks until they change.

Subagents that smart routing sends to non-Claude models routinely wait on a
long-running background command by re-reading its output every few seconds.
Every re-read is a full model call that re-sends the subagent's context, so a
quiet task can keep a subagent polling for hours. The tool descriptions and
the orchestrator workflow already tell the model to wait for the completion
notification; routed models keep polling anyway, so this is fixed
mechanically instead of by prompt: a PreToolUse hook holds a poll of a
*running* task until the task exits, its output file changes, or a hold
ceiling elapses. The model then receives exactly the tool result it would
have received, only at a moment when there is something new to read. A
per-subagent backstop denies polls of a running task whose recorded results stop
changing, for loops the file matcher cannot follow to an output file.

Every decision fails open: a root-session call (no ``agent_id``), an unknown
tool shape, an unreadable state or output file, a missing task file, a session
that has turned smart routing off, or any unexpected error lets the call through
immediately, and no hold outlives
``MAX_HOLD_SECONDS`` — which stays under the hook's configured timeout, so a
stalled hook can never gate the tool call.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from ucode.config_io import atomic_write_json
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock, release_file_lock

HOLD_EVENT = "hold-background-poll"
RECORD_EVENT = "record-background-poll"
# PreToolUse/PostToolUse matchers are regexes over the tool name; TaskOutput and
# BashOutput are gone from current Claude Code versions but older hosts still
# send them, and Read/Bash polls remain the dominant shapes.
POLL_TOOL_MATCHER = "TaskOutput|BashOutput|Read|Bash"

# Claude Code's default command-hook timeout is 600 s and no larger value is
# documented, so the hook asks for exactly that and every hold releases below
# it, leaving room to record state and exit.
HOOK_TIMEOUT_SECONDS = 600
MIN_HOLD_SECONDS = 60.0
MAX_HOLD_SECONDS = 540.0
CHECK_INTERVAL_SECONDS = 1.0

IDENTICAL_DENY_THRESHOLD = 20
POLL_TURN_LIMIT = 300
DENY_REASON = "background task output unchanged; wait for the completion notification"

_TASK_DONE_MARKER = re.compile(rb"\[exited with code -?\d+\]")
_TASK_DONE_BYTES = 256
_READ_COMMANDS = frozenset({"cat", "head", "tail", "wc"})
_SEGMENT_SPLIT = re.compile(r";|&&|\|\|")
# Output that differs only by wall-clock text still reads as unchanged.
_TIMESTAMP_TEXT = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
)
_DURATION_TEXT = re.compile(r"\d+(?:\.\d+)?\s?(?:ms|s)\b")

Clock = Callable[[], float]


def hold_state_path(controls: Path) -> Path:
    """The per-session hold state file, beside the smart-routing session controls."""
    return controls.with_suffix(".poll-holds.json")


def _state_path(state_path: Path | None) -> Path:
    if state_path is not None:
        return state_path
    from ucode.smart_routing.session_env import session_env_path

    return hold_state_path(session_env_path())


def _empty_state() -> dict:
    return {"tasks": {}, "agents": {}, "task_dirs": {}}


def _load_state(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
    except FileNotFoundError:
        return _empty_state()
    if not isinstance(state, dict) or not all(
        isinstance(state.get(section), dict) for section in ("tasks", "agents", "task_dirs")
    ):
        raise ValueError("poll-hold state is malformed")
    return state


@contextmanager
def _locked_state(path: Path, *, timeout: float = 10.0) -> Iterator[dict]:
    """Hold the state file's lock across one read-modify-write cycle.

    The lock sits on a sibling file that is never replaced, so an atomic
    state rewrite cannot strand the lock on a dead inode. A lock that cannot
    be acquired raises, and every caller fails open.
    """
    lock_path = path.parent / (path.name + ".lock")
    with open(lock_path, "a+b") as lock:
        acquire_exclusive_file_lock(lock, timeout=timeout)
        try:
            yield _load_state(path)
        finally:
            release_file_lock(lock)


def _task_key(session_id: str, agent_id: str, task_id: str) -> str:
    return f"{session_id}/{agent_id}/{task_id}"


def _agent_key(session_id: str, agent_id: str) -> str:
    return f"{session_id}/{agent_id}"


def _task_output_path(value: object, session_id: str) -> Path | None:
    """The harness's background-task output file: ``…/<session_id>/tasks/<id>.output``.

    Claude Code keeps each session's background-task output in a ``tasks``
    directory named for the session, so a ``tasks`` folder anywhere else is
    ordinary data and never held.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    path = Path(os.path.expanduser(value.strip()))
    if (
        path.parent.name == "tasks"
        and path.parent.parent.name == session_id
        and path.name.endswith(".output")
        and path.stem
    ):
        return path
    return None


def _sleep_segment(tokens: list[str]) -> bool:
    return len(tokens) == 2 and tokens[0] == "sleep" and _is_positive_number(tokens[1])


def _is_positive_number(value: str) -> bool:
    try:
        return float(value) > 0
    except ValueError:
        return False


def _read_command_path(tokens: list[str], session_id: str) -> Path | None:
    """The task output path in a ``cat``/``tail``/``head``/``wc`` command, else None."""
    if not tokens or tokens[0] not in _READ_COMMANDS or "-f" in tokens:
        # `tail -f` blocks inside the tool call; it is waiting, not polling.
        return None
    operands = [token for token in tokens[1:] if not token.startswith("-")]
    paths = [operand for operand in operands if _task_output_path(operand, session_id) is not None]
    others = [operand for operand in operands if _task_output_path(operand, session_id) is None]
    if len(paths) != 1 or any(not operand.isdigit() for operand in others):
        # Extra operands (another file, a glob) mean the call does other work.
        return None
    return _task_output_path(paths[0], session_id)


def _bash_poll_path(command: object, session_id: str) -> Path | None:
    """The polled task path in a Bash command built only from sleeps and task reads."""
    if not isinstance(command, str) or not command.strip():
        return None
    # Windows task paths arrive with backslashes, which shlex would eat as
    # escapes; normalize to forward slashes before tokenizing. POSIX task paths
    # never contain a backslash, so this cannot manufacture a match there.
    command = command.replace("\\", "/")
    path: Path | None = None
    for segment in _SEGMENT_SPLIT.split(command):
        if not segment.strip():
            continue
        try:
            tokens = shlex.split(segment)
        except ValueError:
            return None
        if _sleep_segment(tokens):
            continue
        segment_path = _read_command_path(tokens, session_id)
        if segment_path is None:
            return None
        if path is not None and path != segment_path:
            return None
        path = segment_path
    return path


def match_poll(
    tool_name: object, tool_input: object, session_id: str
) -> tuple[str, Path | None] | None:
    """Identify a poll of a background task: its state key, and output path if known.

    The key names the exact read — the read window for ``Read``, the command for
    ``Bash`` — so paging through one task's output is a series of first reads,
    each allowed at once, while repeating the same read is the poll the hold
    waits on. Task-id polls (``TaskOutput``/``BashOutput``) carry no path; the
    caller resolves one from the session's recorded paths or fails open.
    """
    if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
        return None
    name = tool_name.strip().lower()
    if name in ("taskoutput", "bashoutput"):
        task_id = (
            tool_input.get("task_id") or tool_input.get("bash_id") or tool_input.get("shell_id")
        )
        return (str(task_id), None) if isinstance(task_id, str) and task_id else None
    if name == "read":
        path = _task_output_path(tool_input.get("file_path"), session_id)
        if path is None:
            return None
        offset = tool_input.get("offset")
        limit = tool_input.get("limit")
        view = f"{offset if type(offset) is int else ''}-{limit if type(limit) is int else ''}"
        return (f"{path.stem}#{view}", path)
    if name == "bash":
        command = tool_input.get("command")
        path = _bash_poll_path(command, session_id)
        if path is None:
            return None
        return (f"{path.stem}#{command}", path)
    return None


def _resolve_task_output_path(state: dict, session_id: str, task_id: str) -> Path | None:
    """Resolve a task-id poll's output file from this session's recorded paths."""
    prefix = f"{session_id}/"
    for key, entry in state.get("tasks", {}).items():
        if not isinstance(entry, dict) or not key.startswith(prefix):
            continue
        path = Path(str(entry.get("path")))
        if path.stem == task_id and path.is_file():
            return path
    task_dir = state.get("task_dirs", {}).get(session_id)
    if isinstance(task_dir, str):
        candidate = Path(task_dir) / f"{task_id}.output"
        if candidate.is_file():
            return candidate
    # Older harnesses wrote background-task output under the home directory.
    candidate = Path.home() / ".claude" / "tasks" / f"{task_id}.output"
    return candidate if candidate.is_file() else None


def _task_done(path: Path) -> bool:
    """Whether the harness already appended the background task's exit marker.

    An unreadable output raises rather than reading as running: a file that
    cannot be opened has an unknown state, and the caller fails open.
    """
    with open(path, "rb") as handle:
        handle.seek(max(0, path.stat().st_size - _TASK_DONE_BYTES), os.SEEK_SET)
        return _TASK_DONE_MARKER.search(handle.read() or b"") is not None


def _session_routing_enabled() -> bool:
    """Whether the session's controls still enable smart routing, read live.

    The CLI gate checks the same controls once per hook call; a hold lasts up to
    minutes, so it rechecks them each tick. Unreadable controls raise, which
    releases the hold.
    """
    from ucode.constants import AGENT_CLAUDE
    from ucode.smart_routing.session_env import effective_environment, session_env_path
    from ucode.smart_routing.v2 import smart_routing_enabled

    try:
        session_env_path()
    except RuntimeError:
        return True
    environment = effective_environment(agent=AGENT_CLAUDE, strict=True)
    return smart_routing_enabled(environment, default=False, agent=AGENT_CLAUDE)


def _stat(path: Path) -> tuple[int, float] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_size, info.st_mtime)


def deny_output() -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": DENY_REASON,
        }
    }


def decide(
    payload: object,
    *,
    now: Clock = time.time,
    sleep: Callable[[float], None] = time.sleep,
    state_path: Path | None = None,
) -> dict | None:
    """The PreToolUse decision for one tool call; None lets the call proceed unchanged."""
    try:
        return _decide(payload, now=now, sleep=sleep, state_path=state_path)
    except Exception:
        # ponytail: holding must never become the failure mode; any error allows.
        return None


def _decide(
    payload: object,
    *,
    now: Clock,
    sleep: Callable[[float], None],
    state_path: Path | None,
) -> dict | None:
    if not isinstance(payload, dict):
        return None
    agent_id = payload.get("agent_id")
    session_id = payload.get("session_id")
    if not isinstance(agent_id, str) or not agent_id or not isinstance(session_id, str):
        # Root-session calls carry no agent_id; they are never held.
        return None
    poll = match_poll(payload.get("tool_name"), payload.get("tool_input"), session_id)
    if poll is None:
        return None
    poll_key, path = poll
    state = _load_state(_state_path(state_path))
    if path is None:
        # A task-id poll's file is resolved from this session's recorded paths.
        # Without one, the task's status is unknown, so the call fails open: the
        # backstop only ever denies a poll of a task known to be running.
        path = _resolve_task_output_path(state, session_id, poll_key)
    if path is None or not path.is_file():
        return None
    if _task_done(path):
        # A finished task's output is real information, not a poll of a running
        # one: it is never held, and the backstop never denies reading it.
        return None
    agent = state.get("agents", {}).get(_agent_key(session_id, agent_id), {})
    if not isinstance(agent, dict):
        agent = {}
    if (
        agent.get("identical", 0) >= IDENTICAL_DENY_THRESHOLD
        or agent.get("poll_turns", 0) >= POLL_TURN_LIMIT
    ):
        return deny_output()
    key = _task_key(session_id, agent_id, poll_key)
    prior = state.get("tasks", {}).get(key)
    # The hold never holds the state lock: sibling subagents keep their own polls.
    _hold(prior if isinstance(prior, dict) else None, path, now=now, sleep=sleep)
    with _locked_state(_state_path(state_path)) as fresh:
        released = _stat(path)
        if released is not None:
            fresh.setdefault("tasks", {})[key] = {
                "last_release": now(),
                "last_size": released[0],
                "last_mtime": released[1],
                "path": str(path),
            }
            fresh.setdefault("task_dirs", {})[session_id] = str(path.parent)
        atomic_write_json(_state_path(state_path), fresh)
    return None


def _hold(prior: dict | None, path: Path, *, now: Clock, sleep: Callable[[float], None]) -> None:
    """Block until the task exits, its output changes past ``min_hold``, ``max_hold``, or routing turns off.

    The first poll of a task is never held: there is no earlier observation to
    compare against, and the model may be reading the task's first lines.
    """
    if prior is None:
        return
    last_release = prior.get("last_release")
    baseline = (prior.get("last_size"), prior.get("last_mtime"))
    if not isinstance(last_release, (int, float)) or not isinstance(baseline[0], int):
        return
    min_deadline = last_release + MIN_HOLD_SECONDS
    started = now()
    while True:
        if _task_done(path) or not _session_routing_enabled():
            return
        current = _stat(path)
        if current is None:
            return
        if current != baseline and now() >= min_deadline:
            return
        if now() - started >= MAX_HOLD_SECONDS:
            return
        sleep(CHECK_INTERVAL_SECONDS)


def record(payload: object, *, state_path: Path | None = None) -> None:
    """Count one completed poll's result for the per-subagent backstop."""
    try:
        if not isinstance(payload, dict):
            return
        agent_id = payload.get("agent_id")
        session_id = payload.get("session_id")
        if not isinstance(agent_id, str) or not agent_id or not isinstance(session_id, str):
            return
        if match_poll(payload.get("tool_name"), payload.get("tool_input"), session_id) is None:
            return
        digest = _result_digest(payload.get("tool_response"))
        with _locked_state(_state_path(state_path)) as state:
            agent = state.setdefault("agents", {}).setdefault(_agent_key(session_id, agent_id), {})
            if digest is not None and digest == agent.get("last_digest"):
                agent["identical"] = agent.get("identical", 0) + 1
            else:
                agent["identical"] = 1
            agent["last_digest"] = digest
            agent["poll_turns"] = agent.get("poll_turns", 0) + 1
            atomic_write_json(_state_path(state_path), state)
    except Exception:
        # ponytail: recording is best-effort; the backstop must never break a run.
        return


def _result_digest(tool_response: object) -> str | None:
    """A digest of a poll result with wall-clock text stripped, or None if unusable."""
    try:
        canonical = json.dumps(tool_response, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return None
    canonical = _TIMESTAMP_TEXT.sub("", canonical)
    canonical = _DURATION_TEXT.sub("", canonical)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
