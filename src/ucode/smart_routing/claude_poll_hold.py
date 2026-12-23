"""Hold routed-subagent polls of running background tasks, failing open on every error.

A hold ends when the task exits, its output changes, or ``MAX_HOLD_SECONDS``
elapses; that ceiling stays under ``HOOK_TIMEOUT_SECONDS``, so a hold never
gates a tool call on a timeout. Any unknown shape, unreadable file, or
unexpected error allows the call immediately.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from ucode.os_compatibility.file_io_cross_os import open_text_read_shared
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
# The ceiling counts checks and also reads the monotonic clock: the count cannot be
# extended by a wall clock that steps backwards, and the monotonic deadline covers
# per-check work, such as retried controls reads, that sleeping alone does not count.
MAX_HOLD_TICKS = round(MAX_HOLD_SECONDS / CHECK_INTERVAL_SECONDS)

IDENTICAL_DENY_THRESHOLD = 20
POLL_TURN_LIMIT = 300
# Recent reads kept per session; older ones are forgotten, so a long session that
# pages through logs keeps the state file, and each poll's rewrite, small.
TASK_ENTRY_LIMIT = 64
DENY_REASON = "background task poll results unchanged; wait for the completion notification"
DENY_REASON_UNCHANGED_OUTPUT = (
    "background task output unchanged across repeated polls; wait for the completion notification"
)

# The harness ends a task's output with "[killed]" for a stopped task, or with
# "[exited with code N]" where N is "unknown" when no exit code is recorded.
# Only a final-line trailer marks completion, including a trailer that is the whole
# file because the task printed nothing; marker text elsewhere is task output.
_TASK_DONE_MARKER = re.compile(rb"\n\[(?:killed|exited with code (?:-?\d+|unknown))\]\s*\Z")
_TASK_DONE_BYTES = 256
_READ_COMMANDS = frozenset({"cat", "head", "tail", "wc"})
# Options whose next token is a value, not a file: "tail -n 20" reads the last 20 lines.
_VALUE_OPTIONS = {"head": frozenset({"-n", "-c"}), "tail": frozenset({"-n", "-c"})}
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
        with open_text_read_shared(path) as handle:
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


def _write_state(path: Path, state: dict) -> None:
    # Imported on write: config_io loads tomlkit, which calls that never record state
    # (most Read and Bash calls in a routed session) should not pay for.
    from ucode.config_io import atomic_write_json

    atomic_write_json(path, state)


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


def _is_follow_flag(token: str) -> bool:
    """``-f``, ``-F``, ``--follow[=…]``, or a short-option cluster carrying either."""
    if token.startswith("--"):
        return token.startswith("--follow")
    return token.startswith("-") and ("f" in token[1:] or "F" in token[1:])


def _read_command_path(tokens: list[str], session_id: str) -> Path | None:
    """The task output path in a ``cat``/``tail``/``head``/``wc`` command, else None."""
    if not tokens or tokens[0] not in _READ_COMMANDS:
        return None
    if any(_is_follow_flag(token) for token in tokens[1:]):
        # `tail -f` blocks inside the tool call; it is waiting, not polling.
        return None
    value_options = _VALUE_OPTIONS.get(tokens[0], frozenset())
    paths: list[str] = []
    options_done = False
    remaining = iter(tokens[1:])
    for token in remaining:
        if not options_done and token == "--":
            # After "--" every token is an operand, even one that starts with "-".
            options_done = True
        elif not options_done and token in value_options:
            value = next(remaining, "")
            if not value.isdigit():
                return None
        elif not options_done and token.startswith("-"):
            continue
        elif _task_output_path(token, session_id) is None:
            # Any other file or number operand means the call does other work.
            return None
        else:
            paths.append(token)
    if len(paths) != 1:
        return None
    return _task_output_path(paths[0], session_id)


def _bash_poll(command: object, session_id: str) -> tuple[Path, str] | None:
    """The polled task path and its read commands, for a Bash command of only sleeps and task reads."""
    if not isinstance(command, str) or not command.strip():
        return None
    # Windows task paths arrive with backslashes, which shlex would eat as
    # escapes; normalize to forward slashes before tokenizing. POSIX task paths
    # never contain a backslash, so this cannot manufacture a match there.
    command = command.replace("\\", "/")
    path: Path | None = None
    reads: list[str] = []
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
        reads.append(segment.strip())
    return (path, "; ".join(reads)) if path is not None else None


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
        if name == "taskoutput" and tool_input.get("block") is not False:
            # A blocking TaskOutput waits inside the tool call and returns once, so
            # it is not a poll loop; only an explicit non-blocking read polls.
            return None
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
        poll = _bash_poll(tool_input.get("command"), session_id)
        if poll is None:
            return None
        path, reads = poll
        return (f"{path.stem}#{reads}", path)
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


def _poll_output_path(poll: tuple[str, Path | None], session_id: str, state: dict) -> Path | None:
    """The poll's output file: its own path, or one resolved from the task id."""
    key, path = poll
    return path if path is not None else _resolve_task_output_path(state, session_id, key)


def _task_done(path: Path) -> bool:
    """Whether the harness already appended the background task's exit marker.

    An unreadable output raises rather than reading as running: a file that
    cannot be opened has an unknown state, and the caller fails open.
    """
    with open(path, "rb") as handle:
        offset = max(0, path.stat().st_size - _TASK_DONE_BYTES)
        handle.seek(offset, os.SEEK_SET)
        tail = handle.read()
    # A read from the file's start begins a line, as if a newline preceded it.
    return _TASK_DONE_MARKER.search(b"\n" + tail if offset == 0 else tail) is not None


def _routing_enabled(*, strict: bool) -> bool:
    """Whether the session's controls enable smart routing, read live.

    The entrypoint gate and each tick of a running hold use this one check, so
    they cannot disagree. Without a controls file the launch-time settings still
    stand, so routing counts as on. A strict read raises on unreadable controls,
    which releases a hold; a lenient read falls back to the process environment.
    """
    # The flags are read through config, not v2's smart_routing_enabled: v2's import
    # chain costs most of a second, which every matched poll would pay.
    from ucode.constants import (
        AGENT_CLAUDE,
        ENABLE_SMART_ROUTING_ENV_VAR,
        ENABLE_SUBAGENT_ROUTING_ENV_VAR,
    )
    from ucode.smart_routing.config import resolve_environment
    from ucode.smart_routing.session_env import effective_environment, session_env_path

    try:
        session_env_path()
    except RuntimeError:
        return True
    environment = effective_environment(agent=AGENT_CLAUDE, strict=strict)
    source = resolve_environment(environment, agent=AGENT_CLAUDE)
    return "1" in (
        source.get(ENABLE_SMART_ROUTING_ENV_VAR),
        source.get(ENABLE_SUBAGENT_ROUTING_ENV_VAR),
    )


def _stat(path: Path) -> tuple[int, float] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_size, info.st_mtime)


def deny_output(reason: str = DENY_REASON) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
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
    poll_key, _ = poll
    state = _load_state(_state_path(state_path))
    # A task-id poll with no resolvable output has an unknown status, so the call
    # fails open below: the backstop only ever denies a poll of a known running task.
    path = _poll_output_path(poll, session_id, state)
    if path is None or not path.is_file():
        return None
    if _task_done(path):
        # A finished task's output is real information, not a poll of a running
        # one: it is never held, and the backstop never denies reading it.
        return None
    agent = state.get("agents", {}).get(_agent_key(session_id, agent_id), {})
    if not isinstance(agent, dict):
        agent = {}
    key = _task_key(session_id, agent_id, poll_key)
    prior = state.get("tasks", {}).get(key)
    waited = False
    # A task's first poll is never held or denied: there is no observation yet.
    if isinstance(prior, dict):
        reason = _backstop_reason(agent, poll_key, prior, path)
        if reason is not None:
            # Denials wait out the hold ceiling first: an instant denial would let a
            # looping subagent make model calls faster than the hold it replaces.
            baseline, min_deadline = _observed_release(prior) or (None, 0.0)
            if reason == DENY_REASON:
                # Identical results cannot change because the output grew, so this
                # denial always waits the full ceiling.
                baseline, min_deadline = None, 0.0
            _wait(path, baseline=baseline, min_deadline=min_deadline, now=now, sleep=sleep)
            if _task_done(path) or not _routing_enabled(strict=True):
                return None
            # Recheck against the output seen after the wait; growth that cleared an
            # unchanged-output denial lets the poll through and is recorded below.
            reason = _backstop_reason(agent, poll_key, prior, path)
            if reason is not None:
                return deny_output(reason)
            waited = True
    # The hold never holds the state lock: sibling subagents keep their own polls.
    if not waited:
        _hold(prior if isinstance(prior, dict) else None, path, now=now, sleep=sleep)
    with _locked_state(_state_path(state_path)) as fresh:
        released = _stat(path)
        if released is not None:
            tasks = fresh.setdefault("tasks", {})
            # Re-inserting moves the key to the end, so the oldest reads are the ones trimmed.
            tasks.pop(key, None)
            tasks[key] = {
                "last_release": now(),
                "last_size": released[0],
                "last_mtime": released[1],
                "path": str(path),
            }
            while len(tasks) > TASK_ENTRY_LIMIT:
                del tasks[next(iter(tasks))]
            fresh.setdefault("task_dirs", {})[session_id] = str(path.parent)
        _write_state(_state_path(state_path), fresh)
    return None


def _backstop_reason(agent: dict, poll_key: str, prior: dict, path: Path) -> str | None:
    """Why a running task's poll is denied, or None when the backstop does not trip.

    The subagent's counters describe its latest read, so they trip only a repeat of
    that read: a stuck task's polls never deny a poll of another task. Identical
    results trip on their own. Repeated polls trip only while the output is still
    the one the last release saw, so a chatty log that keeps growing is never denied
    for showing new output.
    """
    if agent.get("last_read") != poll_key:
        return None
    if agent.get("identical", 0) >= IDENTICAL_DENY_THRESHOLD:
        return DENY_REASON
    if agent.get("poll_turns", 0) >= POLL_TURN_LIMIT and (
        prior.get("last_size"),
        prior.get("last_mtime"),
    ) == _stat(path):
        return DENY_REASON_UNCHANGED_OUTPUT
    return None


def _observed_release(prior: dict | None) -> tuple[tuple, float] | None:
    """The output baseline and earliest release time of a prior observation, or None if incomplete."""
    if not isinstance(prior, dict):
        return None
    last_release = prior.get("last_release")
    size = prior.get("last_size")
    if not isinstance(last_release, (int, float)) or not isinstance(size, int):
        return None
    return (size, prior.get("last_mtime")), last_release + MIN_HOLD_SECONDS


def _hold(prior: dict | None, path: Path, *, now: Clock, sleep: Callable[[float], None]) -> None:
    """Block until the task exits, its output changes past ``min_hold``, ``max_hold``, or routing turns off.

    The first poll of a task is never held: there is no earlier observation to
    compare against, and the model may be reading the task's first lines.
    """
    observed = _observed_release(prior)
    if observed is None:
        return
    baseline, min_deadline = observed
    _wait(path, baseline=baseline, min_deadline=min_deadline, now=now, sleep=sleep)


def _wait(
    path: Path,
    *,
    baseline: tuple | None,
    min_deadline: float,
    now: Clock,
    sleep: Callable[[float], None],
) -> None:
    """Sleep until the task exits, or until its output changes after ``min_deadline``, within the ceiling.

    A ``None`` baseline never releases early, so the call waits the full ceiling.
    """
    deadline = time.monotonic() + MAX_HOLD_SECONDS
    for _ in range(MAX_HOLD_TICKS):
        if time.monotonic() >= deadline:
            return
        if _task_done(path) or not _routing_enabled(strict=True):
            return
        current = _stat(path)
        if current is None:
            return
        if baseline is not None and current != baseline and now() >= min_deadline:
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
        poll = match_poll(payload.get("tool_name"), payload.get("tool_input"), session_id)
        if poll is None:
            return
        digest = _result_digest(payload.get("tool_response"))
        with _locked_state(_state_path(state_path)) as state:
            agent_key = _agent_key(session_id, agent_id)
            output = _poll_output_path(poll, session_id, state)
            if output is not None and output.is_file() and _task_done(output):
                # Reading a finished task means the subagent stopped polling it, so
                # its backstop starts over. Denied polls skip this hook, so the
                # backstop lifts once the subagent reads the completed output.
                state.setdefault("agents", {}).pop(agent_key, None)
            else:
                agent = state.setdefault("agents", {}).setdefault(agent_key, {})
                if digest is not None and digest == agent.get("last_digest"):
                    agent["identical"] = agent.get("identical", 0) + 1
                else:
                    agent["identical"] = 1
                agent["last_digest"] = digest
                # Paging through a log reads a new window each time; only repeats of one read count as turns.
                same_read = agent.get("last_read") == poll[0]
                agent["poll_turns"] = agent.get("poll_turns", 0) + 1 if same_read else 1
                agent["last_read"] = poll[0]
            _write_state(_state_path(state_path), state)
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


def main(argv: list[str]) -> None:
    """Run one installed poll hook; its event is the last argument.

    Hooks run this module directly rather than through the ug CLI, whose import
    costs far more than a tool call should wait. Any call that is not a subagent
    poll exits before the routing gate loads. No HTTP request is made here, so the
    trust store is not selected: ``tls.apply()`` would add to every Read and Bash
    call in a routed session.
    """
    event = argv[-1] if argv else ""
    if event not in (HOLD_EVENT, RECORD_EVENT):
        return
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return
    if not isinstance(payload, dict):
        return
    agent_id = payload.get("agent_id")
    session_id = payload.get("session_id")
    if not isinstance(agent_id, str) or not agent_id or not isinstance(session_id, str):
        return
    if match_poll(payload.get("tool_name"), payload.get("tool_input"), session_id) is None:
        return
    from ucode.smart_routing.session_env import adopt_hook_session

    # Every later read of the controls, including each tick of a hold, is this session's.
    adopt_hook_session(payload)
    if not _routing_enabled(strict=False):
        return
    if event == HOLD_EVENT:
        output = decide(payload)
        if output is not None:
            sys.stdout.write(json.dumps(output))
    else:
        record(payload)


if __name__ == "__main__":
    main(sys.argv[1:])
