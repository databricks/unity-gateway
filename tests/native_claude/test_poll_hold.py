"""Native Claude runs of the subagent background-task poll hold.

The installed PreToolUse and PostToolUse commands run inside a real Claude
session. A scripted model has a subagent start a background command and poll its
output file, so the hook payloads, the output path, and the exit marker are the
harness's own rather than hand-written fixtures.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from tests.native_claude.messages_api import messages_api
from tests.native_claude.session import Session
from ucode.smart_routing import claude_hooks
from ucode.smart_routing import claude_poll_hold as hold

TASK_OUTPUT_PATH = re.compile(r"/[^\s\"\\]+/tasks/[^\s\"\\]+\.output")
ROUTING_ON = {"ENABLE_SMART_ROUTING_V2": "1"}
ROUTING_OFF = {"ENABLE_SMART_ROUTING_V2": "0", "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0"}
RECORDER_DEADLINE_SECONDS = 10
# The build outlives the recorder wait, so the poll issued after it still finds the task running.
BUILD_SECONDS = RECORDER_DEADLINE_SECONDS + 10


def _tool(name: str, tool_input: dict, index: int) -> dict:
    return {"type": "tool_use", "id": f"toolu_{index}", "name": name, "input": tool_input}


def _reply(*blocks: dict) -> dict:
    return {"content": list(blocks), "usage": {"input_tokens": 10, "output_tokens": 5}}


def _is_tool_result(message: dict) -> bool:
    content = message["content"]
    return isinstance(content, list) and any(
        block.get("type") == "tool_result" for block in content
    )


def _await_recorder(state_path: Path) -> bool:
    """Whether the asynchronous recorder wrote the subagent's counters within a deadline."""
    deadline = time.monotonic() + RECORDER_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        if state_path.exists() and json.loads(state_path.read_text(encoding="utf-8"))["agents"]:
            return True
        time.sleep(0.1)
    return False


def _scripted_model(
    request: dict,
    subagent_requests: list[tuple[str, int, float, list]],
    *,
    state_path: Path,
    recorder_checks: list[bool],
) -> dict:
    messages = request["messages"]
    first = json.dumps(messages[0])
    if "poll-marker" not in first:
        # The parent delegates each phase to one subagent and then ends its turn.
        last = messages[-1]
        if last["role"] == "user" and not _is_tool_result(last):
            phase = "off" if "PHASE-OFF" in json.dumps(last) else "on"
            prompt = f"poll-marker {phase}: start a background build and poll its output."
            return _reply(
                _tool(
                    "Agent",
                    {
                        "description": "poll",
                        "prompt": prompt,
                        "subagent_type": "general-purpose",
                        "run_in_background": False,
                    },
                    len(messages),
                )
            )
        return _reply({"type": "text", "text": "done"})

    phase = "off" if "poll-marker off:" in first else "on"
    step = sum(1 for message in messages if message["role"] == "assistant")
    subagent_requests.append((phase, step, time.monotonic(), messages))
    if step == 0:
        # The build outlives the second poll, which the model issues within a second of the first.
        return _reply(
            _tool(
                "Bash",
                {
                    "command": f"sleep {BUILD_SECONDS} && echo build step 1",
                    "description": "background build",
                    "run_in_background": True,
                },
                step,
            )
        )
    reads = 3 if phase == "on" else 2
    if phase == "on" and step == 2:
        # The first running-task read has completed; its recorder entry must land before the next poll.
        recorder_checks.append(_await_recorder(state_path))
    if step <= reads:
        match = TASK_OUTPUT_PATH.search(json.dumps(messages))
        if match is None:
            # Ending the subagent here fails the step-count assertions instead of hanging the session.
            return _reply({"type": "text", "text": "no task output path in the transcript"})
        return _reply(_tool("Read", {"file_path": match.group(0)}, step))
    return _reply({"type": "text", "text": "finished"})


def _last_result(messages: list[dict]) -> str:
    return json.dumps(messages[-1]["content"])


def _settled_state_text(state_path: Path) -> str:
    """The poll-hold state once the background recorder has reset the subagent's counters.

    The recorder runs asynchronously, so the session can return before it writes the
    finished read's reset.
    """
    assert state_path.exists(), "the poll hooks never wrote their state"
    deadline = time.monotonic() + 30
    text = state_path.read_text(encoding="utf-8")
    while json.loads(text)["agents"] and time.monotonic() < deadline:
        time.sleep(0.1)
        text = state_path.read_text(encoding="utf-8")
    return text


def _times(requests: list[tuple[str, int, float, list]], phase: str) -> dict[int, float]:
    return {step: at for name, step, at, _ in requests if name == phase}


def _messages(requests: list[tuple[str, int, float, list]], phase: str, step: int) -> list[dict]:
    return next(messages for name, s, _, messages in requests if name == phase and s == step)


def test_native_subagent_poll_is_held_until_exit_and_passes_once_routing_is_off(
    native_binary, tmp_path
):
    doc: dict = {}
    claude_hooks.sync_smart_routing_hooks(doc, {"workspace": "https://example.com"}, enabled=True)
    hooks = {event: doc["hooks"][event] for event in ("PreToolUse", "PostToolUse")}
    controls = tmp_path / "controls" / "env.json"
    controls.parent.mkdir()
    controls.write_text(json.dumps(ROUTING_ON), encoding="utf-8")
    state_path = hold.hold_state_path(controls)
    env = {"UCODE_SESSION_ENV_FILE": str(controls), **ROUTING_ON}
    subagent_requests: list[tuple[str, int, float, list]] = []
    recorder_checks: list[bool] = []

    def model(request: dict) -> dict:
        return _scripted_model(
            request,
            subagent_requests,
            state_path=state_path,
            recorder_checks=recorder_checks,
        )

    with (
        messages_api(model) as (api, _),
        Session(
            native_binary,
            tmp_path / "session",
            env,
            api=api,
            hooks=hooks,
            tools=("Agent", "Bash", "Read"),
        ) as session,
    ):
        session.send("PHASE-ON: delegate the background build to a subagent.", timeout=120)
        after_on = _settled_state_text(state_path)
        controls.write_text(json.dumps(ROUTING_OFF), encoding="utf-8")
        session.send("PHASE-OFF: delegate the background build to a subagent.", timeout=120)

    # The recorder must have written the first read before the second poll was issued.
    assert recorder_checks == [True]
    # Routing on: the second poll is held until the harness appends the exit marker,
    # which the next model request then carries. Release at the exit, not at the
    # 540 s ceiling, is what the upper bound checks.
    on_times = _times(subagent_requests, "on")
    assert sorted(on_times) == [0, 1, 2, 3, 4]
    assert 3 <= on_times[3] - on_times[2] < 60, on_times
    assert "[exited with code 0]" in _last_result(_messages(subagent_requests, "on", 3))
    # The finished read reached the recorder, which lifts the subagent's counters.
    after_on_state = json.loads(after_on)
    assert after_on_state["agents"] == {}
    (task_entry,) = after_on_state["tasks"].values()
    assert task_entry["path"].endswith(".output")

    # Routing off: the poll of a still-running task returns at once, unheld and unrecorded.
    off_times = _times(subagent_requests, "off")
    assert sorted(off_times) == [0, 1, 2, 3]
    assert off_times[3] - off_times[2] < 10, off_times
    assert "[exited with code" not in _last_result(_messages(subagent_requests, "off", 3))
    assert state_path.read_text(encoding="utf-8") == after_on
