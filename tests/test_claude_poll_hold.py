"""Tests for the routed-subagent background-task poll hold.

Covers the hold decision (fake clock, temp task files), the runaway
backstop, managed-hook installation, CLI event handling, and an offline
replay of synthetic subagent transcripts.
"""

from __future__ import annotations

import builtins
import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ucode.cli import app
from ucode.smart_routing import claude_hooks
from ucode.smart_routing import claude_poll_hold as hold

runner = CliRunner()

FIXTURES = Path(__file__).parent / "fixtures" / "poll_hold"
SESSION_ID = "session-1"
AGENT_ID = "agent-1"


class FakeClock:
    """A clock that only advances when something sleeps, tracking the total."""

    def __init__(self, start: float = 1000.0):
        self._now = start
        self.slept = 0.0

    def now(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        self._now += seconds
        self.slept += seconds


class TaskClock(FakeClock):
    """A fake clock that grows a background task's output file as time passes."""

    def __init__(self, task_file: Path, *, interval: float, duration: float, line: str):
        super().__init__(start=0.0)
        self._task_file = task_file
        self._interval = interval
        self._duration = duration
        self._line = line
        self._written = 0
        self._exited = False

    def sleep(self, seconds: float) -> None:
        super().sleep(seconds)
        self._grow()

    def _grow(self) -> None:
        while (self._written + 1) * self._interval <= min(self._now, self._duration):
            self._written += 1
            with open(self._task_file, "a", encoding="utf-8") as handle:
                handle.write(f"{self._line} {self._written}\n")
        if not self._exited and self._now >= self._duration:
            self._exited = True
            with open(self._task_file, "a", encoding="utf-8") as handle:
                handle.write("\n[exited with code 0]\n")


def _task_file(tmp_path: Path, task_id: str = "bench1", content: str = "build started\n") -> Path:
    tasks = tmp_path / SESSION_ID / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    path = tasks / f"{task_id}.output"
    path.write_text(content, encoding="utf-8")
    return path


def _payload(path: Path, **overrides) -> dict:
    payload = {
        "session_id": SESSION_ID,
        "agent_id": AGENT_ID,
        "hook_event_name": "PreToolUse",
        "tool_name": "Read",
        "tool_input": {"file_path": str(path)},
    }
    payload.update(overrides)
    return payload


def _seed_state(state_path: Path, *, tasks: dict | None = None, agents: dict | None = None) -> None:
    state = {"tasks": tasks or {}, "agents": agents or {}, "task_dirs": {}}
    state_path.write_text(json.dumps(state), encoding="utf-8")


def _read_state(state_path: Path) -> dict:
    return json.loads(state_path.read_text(encoding="utf-8"))


def _single_task_entry(state_path: Path) -> dict:
    (entry,) = _read_state(state_path)["tasks"].values()
    return entry


# --- Hook decision -----------------------------------------------------------


def test_root_session_call_is_never_held(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    clock = FakeClock()

    output = hold.decide(
        _payload(path, agent_id=None), now=clock.now, sleep=clock.sleep, state_path=state_path
    )

    assert output is None
    assert clock.slept == 0
    assert not state_path.exists()


@pytest.mark.parametrize(
    ("tool_name", "tool_input"),
    [
        ("Edit", {"file_path": "src/app/parser.py", "old_string": "a", "new_string": "b"}),
        ("Bash", {"command": "pytest -q tests/app/test_parser.py"}),
        ("Read", {"file_path": "src/app/parser.py"}),
        ("Bash", {"command": "make test 2>&1 | tail -20"}),
        ("Grep", {"pattern": "ready", "path": "src/app"}),
    ],
)
def test_non_poll_calls_allow_with_no_delay(tmp_path, tool_name, tool_input):
    state_path = tmp_path / "env.poll-holds.json"
    clock = FakeClock()

    output = hold.decide(
        {
            "session_id": SESSION_ID,
            "agent_id": AGENT_ID,
            "tool_name": tool_name,
            "tool_input": tool_input,
        },
        now=clock.now,
        sleep=clock.sleep,
        state_path=state_path,
    )

    assert output is None
    assert clock.slept == 0
    assert not state_path.exists()


def test_unchanged_running_task_poll_held_to_max_hold(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    clock = FakeClock()

    # The first poll of a task has no earlier observation, so it passes and
    # records one; the loop starts from the second poll.
    first = hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)
    assert first is None
    assert clock.slept == 0

    second = hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)

    assert second is None
    assert (
        hold.MAX_HOLD_SECONDS <= clock.slept <= hold.MAX_HOLD_SECONDS + hold.CHECK_INTERVAL_SECONDS
    )
    entry = _single_task_entry(state_path)
    assert entry["last_size"] == path.stat().st_size
    assert entry["last_release"] == clock.now()


def test_poll_released_as_soon_as_task_exits_even_inside_min_hold(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    hold.decide(
        _payload(path),
        now=lambda: 1000.0,
        sleep=lambda seconds: None,
        state_path=state_path,
    )

    class ExitingClock(FakeClock):
        def sleep(self, seconds: float) -> None:
            super().sleep(seconds)
            if self._now >= 1003.0 and not path.read_text(encoding="utf-8").endswith("]\n"):
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write("\n[exited with code 0]\n")

    clock = ExitingClock()
    output = hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)

    assert output is None
    assert clock.slept < hold.MIN_HOLD_SECONDS


def test_changed_output_releases_at_min_hold(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    hold.decide(
        _payload(path),
        now=lambda: 1000.0,
        sleep=lambda seconds: None,
        state_path=state_path,
    )

    # The task produced new output 10 s after the previous released poll; the
    # next poll may not see it until min_hold has fully elapsed.
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("build progress line\n")
    clock = FakeClock(start=1010.0)

    output = hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)

    assert output is None
    assert (
        hold.MIN_HOLD_SECONDS - 10
        <= clock.slept
        <= hold.MIN_HOLD_SECONDS - 10 + hold.CHECK_INTERVAL_SECONDS
    )
    assert clock.slept < hold.MAX_HOLD_SECONDS


@pytest.mark.parametrize(
    ("tool_name", "tool_input", "expected_key"),
    [
        ("TaskOutput", {"task_id": "bench1"}, "bench1"),
        ("BashOutput", {"task_id": "bench1"}, "bench1"),
        ("BashOutput", {"bash_id": "bash-9"}, "bash-9"),
        ("BashOutput", {"shell_id": "shell-9"}, "shell-9"),
        ("Read", {"file_path": "/tmp/harness/session-1/tasks/bench1.output"}, "bench1#-"),
        (
            "Read",
            {"file_path": "/tmp/harness/session-1/tasks/bench1.output", "offset": 0, "limit": 500},
            "bench1#0-500",
        ),
        (
            "Bash",
            {"command": "cat /tmp/harness/session-1/tasks/bench1.output"},
            "bench1#cat /tmp/harness/session-1/tasks/bench1.output",
        ),
        (
            "Bash",
            {"command": "tail -n 5 /tmp/harness/session-1/tasks/bench1.output"},
            "bench1#tail -n 5 /tmp/harness/session-1/tasks/bench1.output",
        ),
        (
            "Bash",
            {"command": "head /tmp/harness/session-1/tasks/bench1.output"},
            "bench1#head /tmp/harness/session-1/tasks/bench1.output",
        ),
        (
            "Bash",
            {"command": "wc -l /tmp/harness/session-1/tasks/bench1.output"},
            "bench1#wc -l /tmp/harness/session-1/tasks/bench1.output",
        ),
        (
            "Bash",
            {"command": "sleep 3 && tail -n 20 /tmp/harness/session-1/tasks/bench1.output"},
            "bench1#sleep 3 && tail -n 20 /tmp/harness/session-1/tasks/bench1.output",
        ),
        (
            "Bash",
            {"command": "sleep 3; cat /tmp/harness/session-1/tasks/bench1.output"},
            "bench1#sleep 3; cat /tmp/harness/session-1/tasks/bench1.output",
        ),
        (
            "Bash",
            {"command": "sleep 2 && sleep 4 && cat /tmp/harness/session-1/tasks/bench1.output"},
            "bench1#sleep 2 && sleep 4 && cat /tmp/harness/session-1/tasks/bench1.output",
        ),
        (
            "Bash",
            # Windows harness paths arrive with backslashes, which shlex eats as escapes.
            {"command": "sleep 3 && tail -n 20 C:\\harness\\session-1\\tasks\\bench1.output"},
            "bench1#sleep 3 && tail -n 20 C:\\harness\\session-1\\tasks\\bench1.output",
        ),
    ],
)
def test_poll_matcher_recognises_every_shape(tool_name, tool_input, expected_key):
    poll = hold.match_poll(tool_name, tool_input, SESSION_ID)

    assert poll is not None
    assert poll[0] == expected_key
    # Task-id polls carry no path; file polls carry the exact file.
    if tool_name in ("Read", "Bash"):
        assert poll[1] is not None
        assert poll[1].name == "bench1.output"
    else:
        assert poll[1] is None


@pytest.mark.parametrize(
    ("tool_name", "tool_input"),
    [
        ("Unknown", {"anything": True}),
        ("Read", {"file_path": "/repo/tests/fixtures/tasks/case.output"}),
        ("Bash", {"command": "cat /repo/tests/fixtures/tasks/case.output"}),
        ("Bash", {"command": "tail -n 5 /tmp/harness/session-1/tasks/bench1.output && make test"}),
        ("Bash", {"command": "cat /tmp/harness/session-1/tasks/bench1.output && echo done"}),
        (
            "Bash",
            {
                "command": "cat /tmp/harness/session-1/tasks/a.output /tmp/harness/session-1/tasks/b.output"
            },
        ),
        ("Bash", {"command": "grep ready /tmp/harness/session-1/tasks/bench1.output"}),
        ("Bash", {"command": "tail -f /tmp/harness/session-1/tasks/bench1.output"}),
        ("Bash", {"command": "sleep 3"}),
        ("Read", {"file_path": "src/app/parser.py"}),
        ("TaskOutput", {}),
        ("Bash", None),
    ],
)
def test_poll_matcher_ignores_calls_that_do_other_work(tool_name, tool_input):
    assert hold.match_poll(tool_name, tool_input, SESSION_ID) is None


def test_windows_style_backslash_paths_still_hold(tmp_path):
    """A Bash poll naming the task file with backslashes (a Windows harness path)."""
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    backslash_command = f"tail -n 5 {str(path).replace(os.sep, chr(92))}"

    def poll() -> dict:
        return {
            "session_id": SESSION_ID,
            "agent_id": AGENT_ID,
            "tool_name": "Bash",
            "tool_input": {"command": backslash_command},
        }

    clock = FakeClock()
    first = hold.decide(poll(), now=clock.now, sleep=clock.sleep, state_path=state_path)
    assert first is None
    assert clock.slept == 0
    entry = _single_task_entry(state_path)
    assert entry["path"] == str(path)

    second = hold.decide(poll(), now=clock.now, sleep=clock.sleep, state_path=state_path)
    assert second is None
    assert clock.slept >= hold.MAX_HOLD_SECONDS


def test_task_id_poll_holds_once_the_session_learned_the_task_dir(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    clock = FakeClock()

    def task_output_poll() -> dict:
        return {
            "session_id": SESSION_ID,
            "agent_id": AGENT_ID,
            "tool_name": "TaskOutput",
            "tool_input": {"task_id": "bench1"},
        }

    # A file poll teaches the session where its task outputs live, so the
    # task-id poll resolves the same output file.
    hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)
    first = hold.decide(task_output_poll(), now=clock.now, sleep=clock.sleep, state_path=state_path)
    assert first is None
    assert clock.slept == 0

    second = hold.decide(
        task_output_poll(), now=clock.now, sleep=clock.sleep, state_path=state_path
    )

    assert second is None
    assert (
        hold.MAX_HOLD_SECONDS <= clock.slept <= hold.MAX_HOLD_SECONDS + hold.CHECK_INTERVAL_SECONDS
    )
    assert _read_state(state_path)["tasks"][f"{SESSION_ID}/{AGENT_ID}/bench1"]["path"] == str(path)


def test_task_id_poll_ignores_another_sessions_recorded_path(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    # A different session recorded this task id's path; it must not resolve one
    # for this session.
    _seed_state(
        state_path,
        tasks={
            "other-session/other-agent/bench1": {
                "last_release": 1000.0,
                "last_size": path.stat().st_size,
                "path": str(path),
            }
        },
    )
    clock = FakeClock()

    output = hold.decide(
        {
            "session_id": SESSION_ID,
            "agent_id": AGENT_ID,
            "tool_name": "TaskOutput",
            "tool_input": {"task_id": "bench1"},
        },
        now=clock.now,
        sleep=clock.sleep,
        state_path=state_path,
    )

    assert output is None
    assert clock.slept == 0
    assert set(_read_state(state_path)["tasks"]) == {"other-session/other-agent/bench1"}


def test_paging_through_a_running_task_is_not_held(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    clock = FakeClock()

    def read(offset: int | None, limit: int | None) -> dict:
        tool_input = {"file_path": str(path)}
        if offset is not None:
            tool_input["offset"] = offset
        if limit is not None:
            tool_input["limit"] = limit
        return {
            "session_id": SESSION_ID,
            "agent_id": AGENT_ID,
            "tool_name": "Read",
            "tool_input": tool_input,
        }

    # The first window passes and is recorded; each new window is a different
    # read, so paging through the task's output is never held.
    assert (
        hold.decide(read(0, 500), now=clock.now, sleep=clock.sleep, state_path=state_path) is None
    )
    assert (
        hold.decide(read(500, 500), now=clock.now, sleep=clock.sleep, state_path=state_path) is None
    )
    assert (
        hold.decide(read(1000, 500), now=clock.now, sleep=clock.sleep, state_path=state_path)
        is None
    )
    assert clock.slept == 0

    # Re-reading the same window is a poll and holds.
    assert (
        hold.decide(read(0, 500), now=clock.now, sleep=clock.sleep, state_path=state_path) is None
    )
    assert (
        hold.MAX_HOLD_SECONDS <= clock.slept <= hold.MAX_HOLD_SECONDS + hold.CHECK_INTERVAL_SECONDS
    )


def test_backstop_never_denies_a_finished_tasks_output(tmp_path):
    tasks = tmp_path / SESSION_ID / "tasks"
    tasks.mkdir(parents=True)
    finished = tasks / "bench1.output"
    finished.write_text("build finished\n\n[exited with code 0]\n", encoding="utf-8")
    state_path = tmp_path / "env.poll-holds.json"
    _seed_state(
        state_path,
        agents={
            f"{SESSION_ID}/{AGENT_ID}": {
                "identical": hold.IDENTICAL_DENY_THRESHOLD,
                "poll_turns": hold.POLL_TURN_LIMIT,
            }
        },
    )
    clock = FakeClock()

    output = hold.decide(
        _payload(finished), now=clock.now, sleep=clock.sleep, state_path=state_path
    )

    assert output is None
    assert clock.slept == 0


def test_bash_poll_with_other_commands_is_not_held(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    # A prior poll of the same task exists, so a matched poll would be held.
    hold.decide(
        _payload(path),
        now=lambda: 1000.0,
        sleep=lambda seconds: None,
        state_path=state_path,
    )
    clock = FakeClock(start=1000.0)

    output = hold.decide(
        {
            "session_id": SESSION_ID,
            "agent_id": AGENT_ID,
            "tool_name": "Bash",
            "tool_input": {"command": f"tail -n 5 {path} && pytest -q tests/app/test_parser.py"},
        },
        now=clock.now,
        sleep=clock.sleep,
        state_path=state_path,
    )

    assert output is None
    assert clock.slept == 0


def test_fail_open_allows_immediately(tmp_path):
    state_path = tmp_path / "env.poll-holds.json"
    missing = tmp_path / SESSION_ID / "tasks" / "gone.output"
    clock = FakeClock()

    # A poll of a task file that does not exist.
    assert (
        hold.decide(_payload(missing), now=clock.now, sleep=clock.sleep, state_path=state_path)
        is None
    )
    # Malformed hook JSON shapes.
    assert hold.decide("not an object", now=clock.now, sleep=clock.sleep) is None
    assert (
        hold.decide(
            {"session_id": SESSION_ID, "agent_id": AGENT_ID, "tool_name": "Read"},
            now=clock.now,
            sleep=clock.sleep,
        )
        is None
    )
    # An unknown tool name.
    assert (
        hold.decide(
            {
                "session_id": SESSION_ID,
                "agent_id": AGENT_ID,
                "tool_name": "MysteryTool",
                "tool_input": {"task_id": "bench1"},
            },
            now=clock.now,
            sleep=clock.sleep,
            state_path=state_path,
        )
        is None
    )
    # Unreadable state.
    state_path.write_text("{not json", encoding="utf-8")
    path = _task_file(tmp_path, task_id="other1")
    assert (
        hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path) is None
    )
    assert clock.slept == 0


def test_task_id_poll_past_the_backstop_with_unknown_output_fails_open(tmp_path):
    # A TaskOutput-only subagent never establishes an output path, so a finished
    # task cannot be told from a running one; the call must not be denied.
    state_path = tmp_path / "env.poll-holds.json"
    _seed_state(
        state_path,
        agents={
            f"{SESSION_ID}/{AGENT_ID}": {
                "identical": hold.IDENTICAL_DENY_THRESHOLD,
                "poll_turns": hold.POLL_TURN_LIMIT,
            }
        },
    )
    clock = FakeClock()

    output = hold.decide(
        {
            "session_id": SESSION_ID,
            "agent_id": AGENT_ID,
            "tool_name": "TaskOutput",
            "tool_input": {"task_id": "bench1"},
        },
        now=clock.now,
        sleep=clock.sleep,
        state_path=state_path,
    )

    assert output is None
    assert clock.slept == 0


def test_task_outputs_outside_a_session_directory_are_never_held(tmp_path):
    # A fixture under some other ``tasks`` folder is ordinary data: a second
    # identical read must not wait for an exit marker that never comes.
    fixture = tmp_path / "repo" / "tests" / "fixtures" / "tasks" / "case.output"
    fixture.parent.mkdir(parents=True)
    fixture.write_text("expected output\n", encoding="utf-8")
    state_path = tmp_path / "env.poll-holds.json"
    clock = FakeClock()

    assert (
        hold.decide(_payload(fixture), now=clock.now, sleep=clock.sleep, state_path=state_path)
        is None
    )
    assert (
        hold.decide(_payload(fixture), now=clock.now, sleep=clock.sleep, state_path=state_path)
        is None
    )
    assert clock.slept == 0


def test_unreadable_task_output_fails_open_despite_a_prior_observation(tmp_path, monkeypatch):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    stat = path.stat()
    _seed_state(
        state_path,
        tasks={
            f"{SESSION_ID}/{AGENT_ID}/bench1#-": {
                "last_release": 0.0,
                "last_size": stat.st_size,
                "last_mtime": stat.st_mtime,
                "path": str(path),
            }
        },
    )
    # The file is stat-able but cannot be opened, so its state is unknown.
    real_open = builtins.open

    def open_denied(file, *args, **kwargs):
        if str(file) == str(path):
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_denied)
    clock = FakeClock()

    output = hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)

    assert output is None
    assert clock.slept == 0


@pytest.mark.parametrize(
    "controls_after",
    [
        json.dumps({"ENABLE_SMART_ROUTING_V2": "0", "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0"}),
        "{not json",
    ],
    ids=["switched-off", "unreadable"],
)
def test_routing_change_mid_hold_releases_the_poll(tmp_path, monkeypatch, controls_after):
    path = _task_file(tmp_path)
    controls = tmp_path / "env.json"
    controls.write_text(json.dumps({"ENABLE_SMART_ROUTING_V2": "1"}), encoding="utf-8")
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(controls))
    state_path = tmp_path / "env.poll-holds.json"
    stat = path.stat()
    _seed_state(
        state_path,
        tasks={
            f"{SESSION_ID}/{AGENT_ID}/bench1#-": {
                "last_release": 0.0,
                "last_size": stat.st_size,
                "last_mtime": stat.st_mtime,
                "path": str(path),
            }
        },
    )
    clock = FakeClock()

    def sleep_then_change_controls(seconds: float) -> None:
        clock.sleep(seconds)
        controls.write_text(controls_after, encoding="utf-8")

    # Routing is turned off (or its controls become unreadable) while the hold
    # is waiting on a task that is still running, so the poll is released.
    output = hold.decide(
        _payload(path), now=clock.now, sleep=sleep_then_change_controls, state_path=state_path
    )

    assert output is None
    assert clock.slept <= hold.CHECK_INTERVAL_SECONDS


def test_concurrent_subagents_keep_independent_state(tmp_path):
    task_a = _task_file(tmp_path, task_id="taska")
    task_b = _task_file(tmp_path, task_id="taskb")
    state_path = tmp_path / "env.poll-holds.json"

    hold.decide(
        _payload(task_a, agent_id="agent-a"),
        now=lambda: 1000.0,
        sleep=lambda seconds: None,
        state_path=state_path,
    )
    hold.decide(
        _payload(task_b, agent_id="agent-b"),
        now=lambda: 1000.0,
        sleep=lambda seconds: None,
        state_path=state_path,
    )

    # Two subagents polling different tasks hold on their own schedule.
    clock_a = FakeClock(start=1000.0)
    clock_b = FakeClock(start=1000.0)
    hold.decide(
        _payload(task_a, agent_id="agent-a"),
        now=clock_a.now,
        sleep=clock_a.sleep,
        state_path=state_path,
    )
    hold.decide(
        _payload(task_b, agent_id="agent-b"),
        now=clock_b.now,
        sleep=clock_b.sleep,
        state_path=state_path,
    )
    assert clock_a.slept >= hold.MAX_HOLD_SECONDS
    assert clock_b.slept >= hold.MAX_HOLD_SECONDS

    # Two subagents polling the same task also hold independently: the first
    # poll of a task per subagent is never held, so agent-c passes at once.
    clock_c = FakeClock(start=1000.0)
    hold.decide(
        _payload(task_a, agent_id="agent-c"),
        now=clock_c.now,
        sleep=clock_c.sleep,
        state_path=state_path,
    )
    assert clock_c.slept == 0

    state = _read_state(state_path)
    assert set(state["tasks"]) == {
        f"{SESSION_ID}/agent-a/taska#-",
        f"{SESSION_ID}/agent-b/taskb#-",
        f"{SESSION_ID}/agent-c/taska#-",
    }


def test_hold_never_exceeds_the_configured_hook_timeout(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    hold.decide(
        _payload(path),
        now=lambda: 1000.0,
        sleep=lambda seconds: None,
        state_path=state_path,
    )
    clock = FakeClock(start=1000.0)

    hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)

    assert clock.slept < hold.HOOK_TIMEOUT_SECONDS
    assert hold.MAX_HOLD_SECONDS < hold.HOOK_TIMEOUT_SECONDS


# --- Runaway backstop --------------------------------------------------------


@pytest.mark.parametrize(
    ("identical", "poll_turns", "denies"),
    [
        (hold.IDENTICAL_DENY_THRESHOLD - 1, 0, False),
        (hold.IDENTICAL_DENY_THRESHOLD, 0, True),
        (0, hold.POLL_TURN_LIMIT - 1, False),
        (0, hold.POLL_TURN_LIMIT, True),
    ],
)
def test_backstop_denies_past_the_threshold_not_before(tmp_path, identical, poll_turns, denies):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    _seed_state(
        state_path,
        agents={f"{SESSION_ID}/{AGENT_ID}": {"identical": identical, "poll_turns": poll_turns}},
    )
    clock = FakeClock()

    output = hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)

    if denies:
        assert output == hold.deny_output()
        assert output["hookSpecificOutput"]["permissionDecisionReason"] == hold.DENY_REASON
    else:
        assert output is None
    # The deny arrives before any hold.
    assert clock.slept == 0


def test_differing_result_resets_the_identical_counter(tmp_path):
    state_path = tmp_path / "env.poll-holds.json"
    payload = {
        "session_id": SESSION_ID,
        "agent_id": AGENT_ID,
        "tool_name": "Read",
        "tool_input": {"file_path": "/tmp/harness/session-1/tasks/bench1.output"},
    }

    hold.record({**payload, "tool_response": {"stdout": "line 1"}}, state_path=state_path)
    hold.record({**payload, "tool_response": {"stdout": "line 1"}}, state_path=state_path)
    agent = _read_state(state_path)["agents"][f"{SESSION_ID}/{AGENT_ID}"]
    assert agent["identical"] == 2
    assert agent["poll_turns"] == 2

    hold.record({**payload, "tool_response": {"stdout": "line 2"}}, state_path=state_path)
    agent = _read_state(state_path)["agents"][f"{SESSION_ID}/{AGENT_ID}"]
    assert agent["identical"] == 1
    assert agent["poll_turns"] == 3


def test_timestamps_and_durations_do_not_defeat_identity_detection(tmp_path):
    state_path = tmp_path / "env.poll-holds.json"
    payload = {
        "session_id": SESSION_ID,
        "agent_id": AGENT_ID,
        "tool_name": "Bash",
        "tool_input": {"command": "tail -n 5 /tmp/harness/session-1/tasks/bench1.output"},
    }

    hold.record(
        {**payload, "tool_response": {"stdout": "2026-12-04T10:00:01Z done in 3.2s"}},
        state_path=state_path,
    )
    hold.record(
        {**payload, "tool_response": {"stdout": "2026-12-04T10:00:04Z done in 4.1s"}},
        state_path=state_path,
    )

    agent = _read_state(state_path)["agents"][f"{SESSION_ID}/{AGENT_ID}"]
    assert agent["identical"] == 2


def test_unusable_result_digest_resets_the_identical_counter(tmp_path):
    state_path = tmp_path / "env.poll-holds.json"
    payload = {
        "session_id": SESSION_ID,
        "agent_id": AGENT_ID,
        "tool_name": "Read",
        "tool_input": {"file_path": "/tmp/harness/session-1/tasks/bench1.output"},
    }

    hold.record({**payload, "tool_response": {"stdout": "line 1"}}, state_path=state_path)
    # A response no JSON round trip can produce has no digest, so the run of
    # identical results cannot continue through it.
    hold.record({**payload, "tool_response": object()}, state_path=state_path)
    hold.record({**payload, "tool_response": {"stdout": "line 1"}}, state_path=state_path)

    agent = _read_state(state_path)["agents"][f"{SESSION_ID}/{AGENT_ID}"]
    assert agent["identical"] == 1
    assert agent["last_digest"] == _digest({"stdout": "line 1"})
    assert agent["poll_turns"] == 3


def _digest(tool_response: object) -> str:
    return hold._result_digest(tool_response)


# --- Installation ------------------------------------------------------------


def _hold_groups(doc: dict) -> list[dict]:
    return doc.get("hooks", {}).get("PreToolUse", [])


def test_enabling_installs_marker_hooks_and_disabling_removes_only_them():
    doc = {
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": "user-policy"}]},
                {
                    "matcher": "Agent|Task",
                    "hooks": [
                        {"type": "command", "command": "ug claude-router-hook route-subagent"}
                    ],
                },
            ],
            "PostToolUse": [{"hooks": [{"type": "command", "command": "user-post-tool"}]}],
        }
    }

    claude_hooks.sync_smart_routing_hooks(doc, {"workspace": "https://example.com"}, enabled=True)

    pretooluse = doc["hooks"]["PreToolUse"]
    assert pretooluse[0] == {
        "matcher": "Bash",
        "hooks": [{"type": "command", "command": "user-policy"}],
    }
    assert len(pretooluse) == 2
    hold_group = pretooluse[1]
    assert hold_group["matcher"] == hold.POLL_TOOL_MATCHER
    hold_handler = hold_group["hooks"][0]
    assert f"claude-router-hook {hold.HOLD_EVENT}" in hold_handler["command"]
    assert hold_handler["timeout"] == hold.HOOK_TIMEOUT_SECONDS
    record_handlers = [group["hooks"][0] for group in doc["hooks"]["PostToolUse"]]
    assert [handler["command"] for handler in record_handlers] == [
        "user-post-tool",
        hold_handler["command"].replace(hold.HOLD_EVENT, hold.RECORD_EVENT),
    ]
    # The recorder only writes state, so it never blocks the tool call.
    assert record_handlers[0].get("async") is None
    assert record_handlers[1]["async"] is True
    assert "session-start" in str(doc["hooks"]["SessionStart"])
    assert "record-subagent" in str(doc["hooks"]["SubagentStart"])

    claude_hooks.sync_smart_routing_hooks(doc, {"workspace": "https://example.com"}, enabled=False)

    assert doc["hooks"]["PreToolUse"] == [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "user-policy"}]}
    ]
    assert doc["hooks"]["PostToolUse"] == [
        {"hooks": [{"type": "command", "command": "user-post-tool"}]}
    ]
    assert "SessionStart" not in doc["hooks"]
    assert "SubagentStart" not in doc["hooks"]


def test_resync_is_idempotent():
    doc = {}

    claude_hooks.sync_smart_routing_hooks(doc, {"workspace": "https://example.com"}, enabled=True)
    claude_hooks.sync_smart_routing_hooks(doc, {"workspace": "https://example.com"}, enabled=True)
    claude_hooks.sync_smart_routing_hooks(doc, {"workspace": "https://example.com"}, enabled=True)

    for event in (hold.HOLD_EVENT, hold.RECORD_EVENT, "session-start", "record-subagent"):
        assert str(doc).count(event) == 1
    commands = [
        handler["command"]
        for groups in doc["hooks"].values()
        for group in groups
        for handler in group["hooks"]
    ]
    assert len(commands) == len(set(commands))


def test_routing_off_launch_installs_no_hold_hook():
    doc = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "TaskOutput|BashOutput|Read|Bash",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "ug claude-router-hook hold-background-poll",
                        }
                    ],
                }
            ]
        }
    }

    claude_hooks.sync_smart_routing_hooks(doc, {"workspace": "https://example.com"}, enabled=False)

    assert "hooks" not in doc
    assert hold.HOLD_EVENT not in json.dumps(doc)


def test_hook_command_line_and_timeout_match_the_cli_handler(tmp_path, monkeypatch):
    argv = claude_hooks.routing_hook_argv({"workspace": "https://example.com"}, hold.HOLD_EVENT)
    assert argv[1:] == ["claude-router-hook", hold.HOLD_EVENT]

    controls = tmp_path / "env.json"
    controls.write_text(json.dumps({"ENABLE_SMART_ROUTING_V2": "1"}), encoding="utf-8")
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(controls))

    # The installed handler carries the documented hold timeout.
    groups = claude_hooks._routing_hook_groups({"workspace": "https://example.com"})
    installed = groups["PreToolUse"][0]["hooks"][0]
    assert installed["timeout"] == hold.HOOK_TIMEOUT_SECONDS
    assert "statusMessage" not in installed

    tasks = tmp_path / SESSION_ID / "tasks"
    tasks.mkdir(parents=True)
    task = tasks / "bench1.output"
    task.write_text("build finished\n\n[exited with code 0]\n", encoding="utf-8")

    # A poll of a finished task passes through the real CLI silently.
    result = runner.invoke(
        app,
        argv[1:],
        input=json.dumps(
            {
                "session_id": SESSION_ID,
                "agent_id": AGENT_ID,
                "tool_name": "Read",
                "tool_input": {"file_path": str(task)},
            }
        ),
    )
    assert result.exit_code == 0, result.output
    assert result.output == ""

    # The recorder accepts its own command line and writes the backstop state.
    record_argv = claude_hooks.routing_hook_argv(
        {"workspace": "https://example.com"}, hold.RECORD_EVENT
    )
    assert record_argv[1:] == ["claude-router-hook", hold.RECORD_EVENT]
    result = runner.invoke(
        app,
        record_argv[1:],
        input=json.dumps(
            {
                "session_id": SESSION_ID,
                "agent_id": AGENT_ID,
                "tool_name": "Read",
                "tool_input": {"file_path": str(task)},
                "tool_response": {"stdout": "build finished"},
            }
        ),
    )
    assert result.exit_code == 0, result.output
    assert result.output == ""
    agent = _read_state(hold.hold_state_path(controls))["agents"][f"{SESSION_ID}/{AGENT_ID}"]
    assert agent["poll_turns"] == 1
    assert agent["identical"] == 1

    # A tripped backstop denies a running task's poll through the same CLI
    # surface; the finished task's read above stays allowed either way.
    running = tasks / "bench2.output"
    running.write_text("build step 1\n", encoding="utf-8")
    state_path = hold.hold_state_path(controls)
    state = _read_state(state_path)
    state["agents"][f"{SESSION_ID}/{AGENT_ID}"]["identical"] = hold.IDENTICAL_DENY_THRESHOLD
    state_path.write_text(json.dumps(state), encoding="utf-8")
    result = runner.invoke(
        app,
        argv[1:],
        input=json.dumps(
            {
                "session_id": SESSION_ID,
                "agent_id": AGENT_ID,
                "tool_name": "Read",
                "tool_input": {"file_path": str(running)},
            }
        ),
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == hold.deny_output()


def test_session_controls_off_stop_holds_through_the_cli(tmp_path, monkeypatch):
    argv = claude_hooks.routing_hook_argv({"workspace": "https://example.com"}, hold.HOLD_EVENT)
    argv = argv[1:]
    tasks = tmp_path / SESSION_ID / "tasks"
    tasks.mkdir(parents=True)
    running = tasks / "bench1.output"
    running.write_text("build step 1\n", encoding="utf-8")
    controls = tmp_path / "env.json"
    controls.write_text(
        json.dumps({"ENABLE_SMART_ROUTING_V2": "0", "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(controls))
    # A released poll exists, so an ungated hold would release on the changed
    # file and rewrite the state; turning routing off must leave it untouched.
    running.write_text("build step 1\nbuild step 2\n", encoding="utf-8")
    state_path = hold.hold_state_path(controls)
    state_path.write_text(
        json.dumps(
            {
                "tasks": {
                    f"{SESSION_ID}/{AGENT_ID}/bench1#-": {
                        "last_release": 0.0,
                        "last_size": 13,
                        "last_mtime": 1.0,
                        "path": str(running),
                    }
                },
                "agents": {},
                "task_dirs": {},
            }
        ),
        encoding="utf-8",
    )
    before = state_path.read_text(encoding="utf-8")

    result = runner.invoke(
        app,
        argv,
        input=json.dumps(
            {
                "session_id": SESSION_ID,
                "agent_id": AGENT_ID,
                "tool_name": "Read",
                "tool_input": {"file_path": str(running)},
            }
        ),
    )

    assert result.exit_code == 0, result.output
    assert result.output == ""
    assert state_path.read_text(encoding="utf-8") == before


# --- Regression replay -------------------------------------------------------


def _tail(path: Path, lines: int) -> str:
    return "".join(path.read_text(encoding="utf-8").splitlines(keepends=True)[-lines:])


def _replay_poll_loop(tmp_path: Path, *, held: bool) -> tuple[int, str]:
    fixture = json.loads((FIXTURES / "poll_loop.json").read_text(encoding="utf-8"))
    tasks = tmp_path / fixture["subagent"]["session_id"] / "tasks"
    tasks.mkdir(parents=True)
    task = tasks / f"{fixture['task']['id']}.output"
    task.write_text("", encoding="utf-8")
    state_path = tmp_path / "env.poll-holds.json"
    clock = TaskClock(
        task,
        interval=fixture["task"]["write_interval_seconds"],
        duration=fixture["task"]["duration_seconds"],
        line=fixture["task"]["line"],
    )
    decide = hold.decide if held else (lambda payload, **kwargs: None)
    poll = fixture["poll"]
    payload = {
        "session_id": fixture["subagent"]["session_id"],
        "agent_id": fixture["subagent"]["agent_id"],
        "tool_name": poll["tool_name"],
        "tool_input": {
            "command": poll["command"].replace("<tasks>", str(tasks)),
        },
    }
    turns = 0
    last_result = None
    while clock.now() < fixture["task"]["duration_seconds"] + 5:
        output = decide(payload, now=clock.now, sleep=clock.sleep, state_path=state_path)
        assert output is None, output
        last_result = _tail(task, poll["tail_lines"])
        hold.record({**payload, "tool_response": {"stdout": last_result}}, state_path=state_path)
        turns += 1
        clock.sleep(poll["every_seconds"])
    return turns, last_result or ""


def test_replay_poll_loop_cuts_poll_turns_and_keeps_the_final_result(tmp_path):
    unheld_turns, unheld_final = _replay_poll_loop(tmp_path / "unheld", held=False)
    held_turns, held_final = _replay_poll_loop(tmp_path / "held", held=True)

    # Every 3 s for a simulated hour, minus at least 90% of the calls.
    assert unheld_turns >= 1000
    assert held_turns <= unheld_turns // 10
    assert held_final == unheld_final
    assert held_final.endswith("[exited with code 0]\n")


def _replay_normal_subagent(tmp_path: Path) -> tuple[float, dict]:
    transcript = [
        json.loads(line)
        for line in (FIXTURES / "normal_subagent.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    tasks = tmp_path / SESSION_ID / "tasks"
    tasks.mkdir(parents=True)
    state_path = tmp_path / "env.poll-holds.json"
    clock = FakeClock()

    for turn in transcript:
        if "task" in turn:
            # The harness finished the background task before the next turn.
            finished = tasks / f"{turn['task']['id']}.output"
            finished.write_text(
                turn["task"]["output"] + f"\n[exited with code {turn['task']['exit_code']}]\n",
                encoding="utf-8",
            )
        tool_input = {
            key: value.replace("<tasks>", str(tasks)) if isinstance(value, str) else value
            for key, value in turn["tool_input"].items()
        }
        payload = {
            "session_id": SESSION_ID,
            "agent_id": AGENT_ID,
            "tool_name": turn["tool_name"],
            "tool_input": tool_input,
        }
        output = hold.decide(payload, now=clock.now, sleep=clock.sleep, state_path=state_path)
        assert output is None, (turn["tool_name"], output)
        hold.record({**payload, "tool_response": turn["tool_response"]}, state_path=state_path)

    return clock.slept, _read_state(state_path).get("agents", {}).get(
        f"{SESSION_ID}/{AGENT_ID}", {}
    )


def test_replay_normal_subagent_produces_no_holds_and_no_denials(tmp_path):
    slept, agent = _replay_normal_subagent(tmp_path)

    assert slept == 0
    assert agent.get("identical", 0) < hold.IDENTICAL_DENY_THRESHOLD
    assert agent.get("poll_turns", 0) < hold.POLL_TURN_LIMIT
