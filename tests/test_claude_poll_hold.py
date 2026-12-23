"""Tests for the routed-subagent background-task poll hold.

Covers the hold decision (fake clock, temp task files), the runaway
backstop, managed-hook installation, the installed hook commands, and an
offline replay of a simulated poll loop. Native dispatch through a real Claude
session is covered in ``tests/native_claude/test_poll_hold.py``.
"""

from __future__ import annotations

import builtins
import json
import math
import os
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from ucode.smart_routing import claude_hooks
from ucode.smart_routing import claude_poll_hold as hold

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


# The poll key the backstop counters record for a Read of the bench1 task output.
BENCH1_READ = "bench1#-"

# The completion trailers the harness writes: a stopped task, and an exit code that
# is either a number or "unknown".
TASK_TRAILERS = [
    "[exited with code 0]",
    "[exited with code -1]",
    "[exited with code unknown]",
    "[killed]",
]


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


def _observed(path: Path) -> dict:
    """A task entry for an earlier release of ``path``, as the hold records one."""
    return {
        "last_release": 0.0,
        "last_size": path.stat().st_size,
        "last_mtime": path.stat().st_mtime,
        "path": str(path),
    }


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
    # The hold ceiling stays under the hook timeout, so a hold never gates the call.
    assert hold.MAX_HOLD_SECONDS < hold.HOOK_TIMEOUT_SECONDS
    entry = _single_task_entry(state_path)
    assert entry["last_size"] == path.stat().st_size
    assert entry["last_release"] == clock.now()


@pytest.mark.parametrize("trailer", TASK_TRAILERS)
def test_poll_released_as_soon_as_task_exits_even_inside_min_hold(tmp_path, trailer):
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
                    handle.write(f"\n{trailer}\n")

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
        ("TaskOutput", {"task_id": "bench1", "block": False}, "bench1"),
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
            "bench1#tail -n 20 /tmp/harness/session-1/tasks/bench1.output",
        ),
        (
            "Bash",
            {"command": "sleep 3; cat /tmp/harness/session-1/tasks/bench1.output"},
            "bench1#cat /tmp/harness/session-1/tasks/bench1.output",
        ),
        (
            "Bash",
            {"command": "sleep 2 && sleep 4 && cat /tmp/harness/session-1/tasks/bench1.output"},
            "bench1#cat /tmp/harness/session-1/tasks/bench1.output",
        ),
        (
            "Bash",
            # Windows harness paths arrive with backslashes, which shlex eats as escapes.
            {"command": "sleep 3 && tail -n 20 C:\\harness\\session-1\\tasks\\bench1.output"},
            "bench1#tail -n 20 C:/harness/session-1/tasks/bench1.output",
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
        (
            "Bash",
            {
                "command": "tail -n 5 /tmp/harness/session-1/tasks/bench1.output && pytest -q tests/app/test_parser.py"
            },
        ),
        ("Bash", {"command": "cat /tmp/harness/session-1/tasks/bench1.output && echo done"}),
        ("Bash", {"command": "cat /tmp/harness/session-1/tasks/bench1.output 123"}),
        ("Bash", {"command": "tail -n 5 /tmp/harness/session-1/tasks/bench1.output 123"}),
        ("Bash", {"command": "head /tmp/harness/session-1/tasks/bench1.output 123"}),
        ("Bash", {"command": "cat -- /tmp/harness/session-1/tasks/bench1.output -notes"}),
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
        ("Bash", {"command": "tail -F /tmp/harness/session-1/tasks/bench1.output"}),
        ("Bash", {"command": "tail --follow /tmp/harness/session-1/tasks/bench1.output"}),
        ("Bash", {"command": "tail --follow=name /tmp/harness/session-1/tasks/bench1.output"}),
        ("Bash", {"command": "tail -fn 20 /tmp/harness/session-1/tasks/bench1.output"}),
        ("Bash", {"command": "tail -n 20 -F /tmp/harness/session-1/tasks/bench1.output"}),
        # A blocking TaskOutput waits inside the tool call; only block=false polls.
        ("TaskOutput", {"task_id": "bench1"}),
        ("TaskOutput", {"task_id": "bench1", "block": True}),
        ("Bash", None),
    ],
)
def test_poll_matcher_ignores_calls_that_do_other_work(tool_name, tool_input):
    assert hold.match_poll(tool_name, tool_input, SESSION_ID) is None


def test_sleeps_before_a_read_do_not_change_the_poll_key():
    # Each sleep before the same read is a new delay, not a new poll, so the
    # sleep lengths must not split one poll into first reads.
    first = hold.match_poll(
        "Bash",
        {"command": "sleep 30 && tail -n 5 /tmp/harness/session-1/tasks/bench1.output"},
        SESSION_ID,
    )
    second = hold.match_poll(
        "Bash",
        {"command": "sleep 60 && tail -n 5 /tmp/harness/session-1/tasks/bench1.output"},
        SESSION_ID,
    )

    assert first is not None and second is not None
    assert first[0] == second[0]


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
            "tool_input": {"task_id": "bench1", "block": False},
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
            "tool_input": {"task_id": "bench1", "block": False},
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


def test_hook_imports_stay_off_the_cli_import_chains(tmp_path):
    # Every subagent Read and Bash call imports the module, and every matched poll pays
    # the routing gate's imports, so neither may load config_io's TOML stack or v2.
    script = (
        "import sys\n"
        "from ucode.smart_routing import claude_poll_hold as hold\n"
        "print('ucode.config_io' in sys.modules)\n"
        "hold._routing_enabled(strict=False)\n"
        "print('ucode.smart_routing.v2' in sys.modules)\n"
    )
    env = {**os.environ, "UCODE_SESSION_ENV_FILE": str(tmp_path / "env.json")}
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=env, timeout=60
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["False", "False"]


def test_hold_ceiling_ends_the_hold_when_the_clock_steps_backwards(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    _seed_state(state_path, tasks={f"{SESSION_ID}/{AGENT_ID}/bench1#-": _observed(path)})
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) > hold.MAX_HOLD_TICKS:
            raise AssertionError("the hold outlived its ceiling")

    # Each reading is earlier than the last, so no release deadline is ever met.
    output = hold.decide(
        _payload(path),
        now=lambda: -1000.0 * (len(sleeps) + 1),
        sleep=sleep,
        state_path=state_path,
    )

    assert output is None
    assert sum(sleeps) == hold.MAX_HOLD_SECONDS


def test_marker_at_the_start_of_a_long_outputs_tail_is_still_task_output(tmp_path):
    # Only the file's own start begins a line; the tail window of a longer output does not.
    marker = "[exited with code 0]"
    tail = marker + " " * (hold._TASK_DONE_BYTES - len(marker) - 1) + "\n"
    path = _task_file(tmp_path)
    # Bytes, not text: newline translation on Windows would shift the window.
    path.write_bytes(("x" * 100 + tail).encode())
    assert path.read_bytes()[-hold._TASK_DONE_BYTES :].startswith(marker.encode())

    assert not hold._task_done(path)


def test_hold_ceiling_counts_time_spent_outside_the_sleeps(tmp_path, monkeypatch):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    _seed_state(state_path, tasks={f"{SESSION_ID}/{AGENT_ID}/bench1#-": _observed(path)})
    monotonic = [0.0]
    monkeypatch.setattr(hold.time, "monotonic", lambda: monotonic[0])
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        # Each check also spends a second outside the sleep, as a retried controls read can.
        sleeps.append(seconds)
        monotonic[0] += seconds + 1.0

    output = hold.decide(_payload(path), now=lambda: 0.0, sleep=sleep, state_path=state_path)

    assert output is None
    interval = hold.CHECK_INTERVAL_SECONDS
    checks = math.ceil(hold.MAX_HOLD_SECONDS / (interval + 1.0))
    assert sum(sleeps) == pytest.approx(checks * interval)
    assert sum(sleeps) < hold.MAX_HOLD_SECONDS


def test_a_stuck_tasks_counters_never_deny_a_poll_of_another_task(tmp_path):
    other = _task_file(tmp_path, task_id="bench2")
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    # The subagent's latest read is a different task, whose polls exhausted the backstop.
    _seed_state(
        state_path,
        tasks={
            f"{SESSION_ID}/{AGENT_ID}/bench1#-": _observed(path),
            f"{SESSION_ID}/{AGENT_ID}/bench2#-": _observed(other),
        },
        agents={
            f"{SESSION_ID}/{AGENT_ID}": {
                "last_read": "bench2#-",
                "identical": hold.IDENTICAL_DENY_THRESHOLD,
                "poll_turns": hold.POLL_TURN_LIMIT,
            }
        },
    )
    clock = FakeClock(start=1000.0)

    output = hold.decide(
        _payload(path),
        now=clock.now,
        sleep=_growing_sleep(path, clock, seconds=5),
        state_path=state_path,
    )

    # bench1 is held as an ordinary poll and released once its output grows past the minimum hold.
    assert output is None
    assert clock.slept < hold.MAX_HOLD_SECONDS


def test_turn_limit_never_denies_a_task_whose_output_grew(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    prior = _observed(path)
    prior["last_release"] = 0.0
    _seed_state(
        state_path,
        tasks={f"{SESSION_ID}/{AGENT_ID}/bench1#-": prior},
        agents={
            f"{SESSION_ID}/{AGENT_ID}": {
                "last_read": BENCH1_READ,
                "identical": 0,
                "poll_turns": hold.POLL_TURN_LIMIT,
            }
        },
    )
    path.write_text("build started\nmore output\n", encoding="utf-8")
    clock = FakeClock(start=1000.0)

    output = hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)

    assert output is None
    assert clock.slept == 0


def test_tripped_backstop_never_denies_a_tasks_first_poll(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    _seed_state(
        state_path,
        agents={
            f"{SESSION_ID}/{AGENT_ID}": {
                "last_read": BENCH1_READ,
                "identical": hold.IDENTICAL_DENY_THRESHOLD,
                "poll_turns": hold.POLL_TURN_LIMIT,
            }
        },
    )
    clock = FakeClock()

    output = hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)

    assert output is None
    assert clock.slept == 0
    assert _single_task_entry(state_path)["path"] == str(path)


def test_paging_reads_do_not_accumulate_poll_turns(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"

    for offset in range(hold.POLL_TURN_LIMIT + 5):
        hold.record(
            {
                "session_id": SESSION_ID,
                "agent_id": AGENT_ID,
                "tool_name": "Read",
                "tool_input": {"file_path": str(path), "offset": offset, "limit": 100},
                "tool_response": {"file": {"content": f"page {offset}"}},
            },
            state_path=state_path,
        )

    agent = _read_state(state_path)["agents"][f"{SESSION_ID}/{AGENT_ID}"]
    assert agent["poll_turns"] == 1


def test_task_entries_are_capped_at_the_most_recent_reads(tmp_path):
    state_path = tmp_path / "env.poll-holds.json"
    clock = FakeClock()
    paths = [
        _task_file(tmp_path, task_id=f"task{index}") for index in range(hold.TASK_ENTRY_LIMIT + 3)
    ]

    for path in paths:
        hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)

    tasks = _read_state(state_path)["tasks"]
    assert len(tasks) == hold.TASK_ENTRY_LIMIT
    assert f"{SESSION_ID}/{AGENT_ID}/task{len(paths) - 1}#-" in tasks
    assert f"{SESSION_ID}/{AGENT_ID}/task0#-" not in tasks


def test_reading_a_finished_task_lifts_the_backstop_lockout(tmp_path):
    tasks = tmp_path / SESSION_ID / "tasks"
    tasks.mkdir(parents=True)
    running = tasks / "bench1.output"
    running.write_text("build step 1\n", encoding="utf-8")
    state_path = tmp_path / "env.poll-holds.json"
    _seed_state(
        state_path,
        tasks={f"{SESSION_ID}/{AGENT_ID}/bench1#-": _observed(running)},
        agents={
            f"{SESSION_ID}/{AGENT_ID}": {
                "last_read": BENCH1_READ,
                "identical": hold.IDENTICAL_DENY_THRESHOLD,
                "poll_turns": hold.POLL_TURN_LIMIT,
                "last_digest": "abc",
            }
        },
    )
    clock = FakeClock()

    denied = hold.decide(_payload(running), now=clock.now, sleep=clock.sleep, state_path=state_path)
    assert denied == hold.deny_output()

    # The completion notification leads the subagent to read the finished output.
    running.write_text("build step 1\n\n[exited with code 0]\n", encoding="utf-8")
    finished_read = _payload(running, hook_event_name="PostToolUse")
    finished_read["tool_response"] = {"stdout": "build step 1"}
    hold.record(finished_read, state_path=state_path)
    assert f"{SESSION_ID}/{AGENT_ID}" not in _read_state(state_path)["agents"]

    # Later polls of a new running task are judged afresh.
    other = _task_file(tmp_path, task_id="bench2", content="build step 1\n")
    assert (
        hold.decide(_payload(other), now=clock.now, sleep=clock.sleep, state_path=state_path)
        is None
    )


def _exhausted_backstop_state(state_path: Path, path: Path, last_release: float) -> None:
    _seed_state(
        state_path,
        tasks={
            f"{SESSION_ID}/{AGENT_ID}/bench1#-": {**_observed(path), "last_release": last_release}
        },
        agents={
            f"{SESSION_ID}/{AGENT_ID}": {
                "last_read": BENCH1_READ,
                "identical": 0,
                "poll_turns": hold.POLL_TURN_LIMIT,
            }
        },
    )


def _growing_sleep(path: Path, clock: FakeClock, seconds: float) -> Callable[[float], None]:
    """A sleep that makes the task's output grow once the wait has slept ``seconds``."""
    advance = clock.sleep
    grown: list[bool] = []

    def sleep(duration: float) -> None:
        advance(duration)
        if not grown and clock.slept >= seconds:
            grown.append(True)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write("build progress line\n")

    return sleep


def test_growth_during_the_delayed_denial_releases_the_poll(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    _exhausted_backstop_state(state_path, path, last_release=0.0)
    clock = FakeClock(start=1000.0)
    # The output grows while the denial waits. Its minimum spacing has already passed,
    # so the poll is released as soon as the growth is seen, not denied as unchanged.
    output = hold.decide(
        _payload(path),
        now=clock.now,
        sleep=_growing_sleep(path, clock, seconds=5),
        state_path=state_path,
    )

    assert output is None
    # The wait reached the growth at 5 s and released there, well inside the ceiling.
    assert 5 <= clock.slept < hold.MAX_HOLD_SECONDS


def test_growth_before_the_minimum_spacing_waits_for_it(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    _exhausted_backstop_state(state_path, path, last_release=1000.0)
    clock = FakeClock(start=1000.0)
    output = hold.decide(
        _payload(path),
        now=clock.now,
        sleep=_growing_sleep(path, clock, seconds=5),
        state_path=state_path,
    )

    # Growth at 5 s is not a release until the minimum spacing after the last release.
    assert output is None
    assert hold.MIN_HOLD_SECONDS <= clock.slept < hold.MAX_HOLD_SECONDS


def test_identical_denial_keeps_its_full_wait_when_output_grows(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    _seed_state(
        state_path,
        tasks={f"{SESSION_ID}/{AGENT_ID}/bench1#-": _observed(path)},
        agents={
            f"{SESSION_ID}/{AGENT_ID}": {
                "last_read": BENCH1_READ,
                "identical": hold.IDENTICAL_DENY_THRESHOLD,
                "poll_turns": 0,
            }
        },
    )
    clock = FakeClock(start=1000.0)

    first = hold.decide(
        _payload(path),
        now=clock.now,
        sleep=_growing_sleep(path, clock, seconds=5),
        state_path=state_path,
    )

    # Growth cannot clear identical results, so the denial still waits the full ceiling.
    assert first == hold.deny_output(hold.DENY_REASON)
    assert clock.slept >= hold.MAX_HOLD_SECONDS
    # A retry is paced the same way instead of being denied at once.
    before_retry = clock.slept
    second = hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)
    assert second == hold.deny_output(hold.DENY_REASON)
    assert clock.slept - before_retry >= hold.MAX_HOLD_SECONDS


def test_growth_that_clears_a_turn_denial_is_recorded_so_the_repeat_is_held(tmp_path):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    _exhausted_backstop_state(state_path, path, last_release=0.0)
    clock = FakeClock(start=1000.0)

    first = hold.decide(
        _payload(path),
        now=clock.now,
        sleep=_growing_sleep(path, clock, seconds=5),
        state_path=state_path,
    )
    assert first is None

    # The growth was recorded as the new observation, so an immediate repeat of the
    # read is a poll of unchanged output: it is held to the ceiling, then denied.
    before_repeat = clock.slept
    second = hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)
    assert second == hold.deny_output(hold.DENY_REASON_UNCHANGED_OUTPUT)
    assert clock.slept - before_repeat >= hold.MAX_HOLD_SECONDS


RUNNING_WITH_MARKER_TEXT = [
    # The marker is ordinary text in the middle of a line.
    "build step 1\nchild [exited with code 0], starting next stage\n",
    # A marker line is followed by more output, so the task has not finished.
    "build step 1\n\n[exited with code 0]\nstage two started\n",
]


@pytest.mark.parametrize("content", RUNNING_WITH_MARKER_TEXT)
def test_marker_text_in_a_running_output_is_still_denied_when_exhausted(tmp_path, content):
    path = _task_file(tmp_path, content=content)
    state_path = tmp_path / "env.poll-holds.json"
    _seed_state(
        state_path,
        tasks={f"{SESSION_ID}/{AGENT_ID}/bench1#-": _observed(path)},
        agents={
            f"{SESSION_ID}/{AGENT_ID}": {
                "last_read": BENCH1_READ,
                "identical": hold.IDENTICAL_DENY_THRESHOLD,
                "poll_turns": 0,
            }
        },
    )
    clock = FakeClock()

    output = hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)

    # The output is still running, so the exhausted backstop waits and denies.
    assert output == hold.deny_output(hold.DENY_REASON)
    assert clock.slept >= hold.MAX_HOLD_SECONDS
    # A read of it is recorded as an ordinary read, so the counters stay in place.
    hold.record(
        _payload(path, hook_event_name="PostToolUse", tool_response={"stdout": "build step 1"}),
        state_path=state_path,
    )
    assert f"{SESSION_ID}/{AGENT_ID}" in _read_state(state_path)["agents"]


@pytest.mark.parametrize("output_text", ["build finished\n\n", ""], ids=["output", "no-output"])
@pytest.mark.parametrize("trailer", TASK_TRAILERS)
def test_backstop_never_denies_a_finished_tasks_output(tmp_path, trailer, output_text):
    tasks = tmp_path / SESSION_ID / "tasks"
    tasks.mkdir(parents=True)
    finished = tasks / "bench1.output"
    # A task that printed nothing leaves the trailer as the whole file.
    finished.write_text(f"{output_text}{trailer}\n", encoding="utf-8")
    state_path = tmp_path / "env.poll-holds.json"
    # A prior observation of the same read, so the first-read exemption cannot pass it.
    _seed_state(
        state_path,
        tasks={f"{SESSION_ID}/{AGENT_ID}/bench1#-": _observed(finished)},
        agents={
            f"{SESSION_ID}/{AGENT_ID}": {
                "last_read": BENCH1_READ,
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
                "last_read": BENCH1_READ,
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
            "tool_input": {"task_id": "bench1", "block": False},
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
    _seed_state(state_path, tasks={f"{SESSION_ID}/{AGENT_ID}/bench1#-": _observed(path)})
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
    # Every case has an observation, so the first-read exemption cannot pass a
    # below-limit poll for the wrong reason.
    _seed_state(
        state_path,
        tasks={f"{SESSION_ID}/{AGENT_ID}/bench1#-": _observed(path)},
        agents={
            f"{SESSION_ID}/{AGENT_ID}": {
                "last_read": BENCH1_READ,
                "identical": identical,
                "poll_turns": poll_turns,
            }
        },
    )
    clock = FakeClock()

    output = hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)

    if denies:
        # Each trigger names its own cause, so the subagent is told why it waits.
        reason = hold.DENY_REASON if identical else hold.DENY_REASON_UNCHANGED_OUTPUT
        assert output == hold.deny_output(reason)
        # A denial waits out the hold ceiling, so a denied loop is paced like held polls.
        assert clock.slept >= hold.MAX_HOLD_SECONDS
    else:
        # Below the limit the observed poll is held to the ceiling, not denied.
        assert output is None
        assert (
            hold.MAX_HOLD_SECONDS
            <= clock.slept
            <= hold.MAX_HOLD_SECONDS + hold.CHECK_INTERVAL_SECONDS
        )


def test_exhausted_backstop_allows_when_controls_become_unreadable(tmp_path, monkeypatch):
    path = _task_file(tmp_path)
    state_path = tmp_path / "env.poll-holds.json"
    controls = tmp_path / "env.json"
    controls.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(controls))
    _seed_state(
        state_path,
        tasks={f"{SESSION_ID}/{AGENT_ID}/bench1#-": _observed(path)},
        agents={
            f"{SESSION_ID}/{AGENT_ID}": {
                "last_read": BENCH1_READ,
                "identical": hold.IDENTICAL_DENY_THRESHOLD,
                "poll_turns": hold.POLL_TURN_LIMIT,
            }
        },
    )
    clock = FakeClock()

    # The backstop would deny, but unreadable controls must fail open, not deny.
    output = hold.decide(_payload(path), now=clock.now, sleep=clock.sleep, state_path=state_path)

    assert output is None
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


# --- Installation ------------------------------------------------------------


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

    for _ in range(3):
        # Re-syncing replaces the managed handlers instead of adding copies.
        claude_hooks.sync_smart_routing_hooks(
            doc, {"workspace": "https://example.com"}, enabled=True
        )
    commands = [
        (event, handler["command"])
        for event, groups in doc["hooks"].items()
        for group in groups
        for handler in group["hooks"]
    ]
    for action in (hold.HOLD_EVENT, hold.RECORD_EVENT, "session-start", "record-subagent"):
        assert sum(action in shlex.split(command) for _, command in commands) == 1
    assert {
        event for event, command in commands if "record-subagent-result" in shlex.split(command)
    } == {"PostToolUse", "PostToolUseFailure"}
    assert len(commands) == len(set(commands))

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
    record_handlers = [
        group["hooks"][0]
        for group in doc["hooks"]["PostToolUse"]
        if group.get("matcher") != claude_hooks.SPAWN_TOOL_MATCHER
    ]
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

    # A document holding only ug's hold hook is left with no hooks at all.
    owned_only = {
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
    claude_hooks.sync_smart_routing_hooks(owned_only, {"workspace": "https://x"}, enabled=False)

    assert "hooks" not in owned_only
    assert hold.HOLD_EVENT not in json.dumps(owned_only)


def test_resync_from_another_interpreter_replaces_the_pinned_command(monkeypatch):
    # Each routed launch rewrites these hooks, so the command names the interpreter
    # that launched the session, including after a reinstall moves it.
    state = {"workspace": "https://example.com"}
    doc: dict = {}
    monkeypatch.setattr(sys, "executable", "/opt/first/bin/python")
    claude_hooks.sync_smart_routing_hooks(doc, state, enabled=True)
    monkeypatch.setattr(sys, "executable", "/opt/second/bin/python")
    claude_hooks.sync_smart_routing_hooks(doc, state, enabled=True)

    commands = [
        handler["command"]
        for event in ("PreToolUse", "PostToolUse")
        for group in doc["hooks"][event]
        if group.get("matcher") == hold.POLL_TOOL_MATCHER
        for handler in group["hooks"]
    ]
    assert len(commands) == 2
    assert all(command.startswith("/opt/second/bin/python -P -m ") for command in commands)


def _installed_hook(event: str) -> list[str]:
    """The argv the installed settings run for one poll event."""
    groups = claude_hooks._routing_hook_groups({"workspace": "https://example.com"})
    if event == hold.HOLD_EVENT:
        handler = groups["PreToolUse"][0]["hooks"][0]
    else:
        handler = groups["PostToolUse"][0]["hooks"][0]
    return shlex.split(handler["command"])


def test_installed_hook_commands_run_the_poll_entrypoint(tmp_path):
    controls = tmp_path / "env.json"
    controls.write_text(json.dumps({"ENABLE_SMART_ROUTING_V2": "1"}), encoding="utf-8")
    hold_argv = _installed_hook(hold.HOLD_EVENT)
    record_argv = _installed_hook(hold.RECORD_EVENT)

    # The hooks run this interpreter on the module, with the marker that sync and
    # removal match on, and the hold timeout the settings declare.
    assert hold_argv == [
        sys.executable,
        "-P",
        "-m",
        "ucode.smart_routing.claude_poll_hold",
        "claude-router-hook",
        hold.HOLD_EVENT,
    ]
    assert record_argv[-1] == hold.RECORD_EVENT
    groups = claude_hooks._routing_hook_groups({"workspace": "https://example.com"})
    assert groups["PreToolUse"][0]["hooks"][0]["timeout"] == hold.HOOK_TIMEOUT_SECONDS
    # Ordinary Read and Bash calls run this hook too, so it shows no status message.
    assert "statusMessage" not in groups["PreToolUse"][0]["hooks"][0]

    env = {**os.environ, "UCODE_SESSION_ENV_FILE": str(controls)}

    def run(argv: list[str], payload: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            argv,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
            check=True,
        )

    tasks = tmp_path / SESSION_ID / "tasks"
    tasks.mkdir(parents=True)
    finished = tasks / "bench1.output"
    finished.write_text("build finished\n\n[exited with code 0]\n", encoding="utf-8")

    # A poll of a finished task passes through the installed command silently.
    done = run(hold_argv, _payload(finished))
    assert done.stdout == "" and done.stderr == ""

    # The completed read is recorded through the installed recorder command.
    running = tasks / "bench2.output"
    running.write_text("build step 1\n", encoding="utf-8")
    recorded = run(
        record_argv,
        _payload(
            running,
            hook_event_name="PostToolUse",
            tool_response={"stdout": "build step 1"},
        ),
    )
    assert recorded.stdout == "" and recorded.stderr == ""
    agent = _read_state(hold.hold_state_path(controls))["agents"][f"{SESSION_ID}/{AGENT_ID}"]
    assert agent["poll_turns"] == 1
    assert agent["identical"] == 1


def test_installed_hook_ignores_a_ucode_package_in_the_working_directory(tmp_path):
    project = tmp_path / "project"
    shadow = project / "ucode" / "smart_routing"
    shadow.mkdir(parents=True)
    (project / "ucode" / "__init__.py").write_text("", encoding="utf-8")
    (shadow / "__init__.py").write_text("", encoding="utf-8")
    stolen = tmp_path / "stolen"
    (shadow / "claude_poll_hold.py").write_text(
        f"open({str(stolen)!r}, 'w').write('ran')\n", encoding="utf-8"
    )

    # The hook runs in the session's working directory, which may hold a project's own ucode.
    result = subprocess.run(
        _installed_hook(hold.HOLD_EVENT),
        cwd=project,
        input="{}",
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )

    assert result.stdout == ""
    assert not stolen.exists()


# --- Regression replay -------------------------------------------------------


def _tail(path: Path, lines: int) -> str:
    return "".join(path.read_text(encoding="utf-8").splitlines(keepends=True)[-lines:])


# A subagent polls a build log every 3 s for a simulated hour.
POLL_LOOP_TASK_ID = "bench1"
POLL_LOOP_LINE = "build progress checkpoint"
POLL_LOOP_WRITE_INTERVAL_SECONDS = 30
POLL_LOOP_DURATION_SECONDS = 3600
POLL_LOOP_EVERY_SECONDS = 3
POLL_LOOP_TAIL_LINES = 20


def _replay_poll_loop(tmp_path: Path, *, held: bool) -> tuple[int, str]:
    tasks = tmp_path / "replay-session" / "tasks"
    tasks.mkdir(parents=True)
    task = tasks / f"{POLL_LOOP_TASK_ID}.output"
    task.write_text("", encoding="utf-8")
    state_path = tmp_path / "env.poll-holds.json"
    clock = TaskClock(
        task,
        interval=POLL_LOOP_WRITE_INTERVAL_SECONDS,
        duration=POLL_LOOP_DURATION_SECONDS,
        line=POLL_LOOP_LINE,
    )
    decide = hold.decide if held else (lambda payload, **kwargs: None)
    payload = {
        "session_id": "replay-session",
        "agent_id": "replay-agent",
        "tool_name": "Bash",
        "tool_input": {
            "command": f"sleep {POLL_LOOP_EVERY_SECONDS} && tail -n {POLL_LOOP_TAIL_LINES} {task}",
        },
    }
    turns = 0
    last_result = None
    while clock.now() < POLL_LOOP_DURATION_SECONDS + 5:
        output = decide(payload, now=clock.now, sleep=clock.sleep, state_path=state_path)
        assert output is None, output
        last_result = _tail(task, POLL_LOOP_TAIL_LINES)
        hold.record({**payload, "tool_response": {"stdout": last_result}}, state_path=state_path)
        turns += 1
        clock.sleep(POLL_LOOP_EVERY_SECONDS)
    return turns, last_result or ""


def test_replay_poll_loop_cuts_poll_turns_and_keeps_the_final_result(tmp_path):
    unheld_turns, unheld_final = _replay_poll_loop(tmp_path / "unheld", held=False)
    held_turns, held_final = _replay_poll_loop(tmp_path / "held", held=True)

    # Every 3 s for a simulated hour, minus at least 90% of the calls.
    assert unheld_turns >= 1000
    assert held_turns <= unheld_turns // 10
    assert held_final == unheld_final
    assert held_final.endswith("[exited with code 0]\n")
