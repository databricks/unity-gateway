"""Deliver accepted child answers at Claude's headless subprocess boundary."""

from __future__ import annotations

import errno
import hashlib
import html
import json
import re
import subprocess
import sys
import threading
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryFile
from typing import IO, Any

from ucode import metrics
from ucode.config_io import atomic_write_json
from ucode.launcher import (
    EndingSignal,
    end_child,
    hold_ending_signals,
    pass_on_interrupt,
    passing_on_interrupts,
    wait_through_interrupts,
)
from ucode.os_compatibility import subprocess_cross_os

CAPABILITY_FILE = "claude-answer-delivery"
AVAILABLE_CONTEXT = (
    "This UG print session supports explicit answer delivery. After reviewing the full "
    "caller requirements and completed child answers, end with exactly "
    '{"use_agent_answer":"<actual agentId>"}, or with exactly '
    '{"answer_parts":["literal text",{"use_agent_answer":"<actual agentId>"}]} to join '
    "literal text and complete child answers in order. Select only completed owned children. "
    "Otherwise answer normally."
)
UNAVAILABLE_CONTEXT = (
    "Explicit child-answer selection is unavailable on this output surface. Deliver a normal "
    "complete parent-written answer; do not return use_agent_answer or answer_parts directives."
)

_NATIVE_DELEGATION_TOOLS = frozenset({"Agent", "Task"})


def parse_selection(final_text: str) -> tuple[object | None, str | None]:
    """Read an explicit terminal answer selection after any parent-authored review."""
    duplicate_keys: list[str] = []

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                duplicate_keys.append(key)
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    prefix = ""
    try:
        selection = json.loads(final_text, object_pairs_hook=unique_object)
    except (TypeError, json.JSONDecodeError, ValueError):
        duplicate_reserved = set(duplicate_keys) & {"use_agent_answer", "answer_parts"}
        if duplicate_reserved:
            return None, "answer selection contains duplicate JSON keys"
        prefix, _, terminal_line = final_text.rstrip().rpartition("\n")
        try:
            selection = json.loads(terminal_line, object_pairs_hook=unique_object)
        except (TypeError, json.JSONDecodeError, ValueError):
            duplicate_reserved = set(duplicate_keys) & {"use_agent_answer", "answer_parts"}
            if duplicate_reserved:
                return None, "answer selection contains duplicate JSON keys"
            if any(
                text.lstrip().startswith("{")
                and any(f'"{key}"' in text for key in ("use_agent_answer", "answer_parts"))
                for text in (terminal_line, final_text)
            ):
                return None, "malformed parent answer selection JSON"
            return None, None
    if not isinstance(selection, dict):
        return None, None

    reserved = {"use_agent_answer", "answer_parts"} & set(selection)
    if not reserved:
        return None, None
    for line in prefix.splitlines():
        try:
            preceding = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(preceding, dict) and ({"use_agent_answer", "answer_parts"} & set(preceding)):
            return None, "parent answer selection is ambiguous across multiple blocks"

    if reserved == {"use_agent_answer"}:
        if set(selection) != {"use_agent_answer"}:
            return None, "use_agent_answer selection must contain exactly one key"
        agent_id = selection["use_agent_answer"]
        if not isinstance(agent_id, str) or not agent_id or agent_id.strip() != agent_id:
            return None, "use_agent_answer must name a nonempty exact agentId"
        return agent_id, None

    if reserved != {"answer_parts"} or set(selection) != {"answer_parts"}:
        return None, "answer_parts selection must contain exactly one key"
    parts = selection["answer_parts"]
    if not isinstance(parts, list):
        return None, "answer_parts must be a list"
    child_ids: list[str] = []
    for part in parts:
        if isinstance(part, str):
            continue
        if not isinstance(part, dict) or set(part) != {"use_agent_answer"}:
            return (
                None,
                "answer_parts entries must be literal text or exact use_agent_answer references",
            )
        agent_id = part["use_agent_answer"]
        if not isinstance(agent_id, str) or not agent_id or agent_id.strip() != agent_id:
            return None, "use_agent_answer must name a nonempty exact agentId"
        child_ids.append(agent_id)
    if not child_ids and not "".join(parts).strip():
        return None, "answer_parts must contain visible text or a child reference"
    return selection, None


def _content(event: dict) -> list[dict]:
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return (
        [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
    )


def _text_blocks(event: dict) -> list[str] | None:
    blocks = [block for block in _content(event) if block.get("type") == "text"]
    if not blocks or any(not isinstance(block.get("text"), str) for block in blocks):
        return None
    return [block["text"] for block in blocks]


def _text(event: dict) -> str | None:
    blocks = _text_blocks(event)
    return None if blocks is None else "".join(blocks)


def _is_root(event: dict, session_id: str) -> bool:
    return (
        event.get("type") == "assistant"
        and event.get("session_id") == session_id
        and event.get("parent_tool_use_id") is None
    )


# Literal formats of the notes native Claude (2.1.309, 2.1.325) adds when it builds a background
# child's task_notification summary: notes, report blocks and harness tail joined with "\n".
_NEUTRALIZED_MARKER = "[harness: subagent output matched instruction-shaped pattern(s): "
_TURN_LIMIT_NOTE = "NOTE: this agent stopped at its "
# Case names recorded in a receipt's summary_match as normalized-<case>[+<case>...].
_SUMMARY_CASES = {
    "A": "report text blocks joined with a newline",
    "B": "whitespace-only last turn skipped",
    "D": "control tags neutralized, with or without the preamble",
    "E": "saved-files harness note appended",
    "F": "report cut to a prefix, with its harness note",
    "G": "harness note prepended",
    "G-partial": "turn-limit note prepended: the report is partial",
    "H": "hand-back pointer variant",
}
_PREPENDED_NOTES = {
    _NEUTRALIZED_MARKER: "D",
    _TURN_LIMIT_NOTE: "G-partial",
    "\u26a0 ": "G",  # "This agent switched to <model> ..." and model refusal fallback notices
    "<artifact-content-authored-by-others/>\n": "G",
}
_HARNESS_TAIL = "\n[Harness note, not part of the agent's report: "
_REPORT_CUT = _HARNESS_TAIL + "the subagent's report was cut from "
_HAND_BACK_POINTER = re.compile(
    r'This agent\'s report was delivered to you as a message from "(?P<sender>[^"\n]*)" \(its '
    r"SubagentHandback call\)(?P<flagged>, under a SECURITY WARNING from auto mode \u2014 the "
    r"warning above the report says why)?\. Read it there; it is not repeated here\.\n?"
)
_LATER_REPORT_REFUSED = "This agent called SubagentHandback again after that report"


def _match_summary(
    summary: str, blocks: list[str], agent_id: str, senders: set[str]
) -> tuple[list[str], str | None] | None:
    """Undo native's documented summary transforms (cases A, D-H).

    Returns the cases applied and the matching child text (None for a hand-back pointer), or
    None when the summary is not this child's report.
    """
    # A report may itself start like a note, so try it whole before stripping notes.
    for join, case in (("", []), ("\n", ["A"])):
        if blocks and summary == join.join(blocks):
            return case, summary
    cases: list[str] = []
    text = summary
    while (note := next((n for n in _PREPENDED_NOTES if text.startswith(n)), None)) and (
        end := text.find("\n\n")
    ) >= 0:
        cases.append(_PREPENDED_NOTES[note])
        text = text[end + 2 :]
    if (pointer := _HAND_BACK_POINTER.match(text)) and pointer["sender"] in senders:
        rest = text[pointer.end() :].lstrip("\n")
        if rest and not rest.startswith(_LATER_REPORT_REFUSED):
            return None
        if pointer["flagged"] or pointer["sender"] != agent_id or rest:
            cases.append("H")
        return cases, None
    cut = False
    if (tail := text.find(_HARNESS_TAIL)) >= 0:
        cut = text.startswith(_REPORT_CUT, tail)
        cases.append("F" if cut else "E")
        text = text[:tail]
    for join, case in (("", []), ("\n", ["A"])):
        child = join.join(blocks)
        # The control-tag neutralizer escapes `<` as `<\`.
        for escaped in (False, True):
            report = text.replace("<\\", "<") if escaped else text
            if report and (child.startswith(report) if cut else child == report):
                return [*cases, *case, *(["D"] if escaped else [])], child
    return None


def _summary_match(cases: list[str]) -> str:
    """The normalized-<case> label, naming only cases listed in _SUMMARY_CASES."""
    if unnamed := set(cases) - _SUMMARY_CASES.keys():
        raise ValueError(f"unnamed summary cases {sorted(unnamed)}")
    return "normalized-" + "+".join(dict.fromkeys(cases))


def _missing_hand_back(agent_id: str) -> str:
    return f"hand-back pointer for {agent_id} but no SubagentHandback captured"


def _resolve_child(
    agent_id: str, events: list[dict], calls: dict[str, dict], session_id: str
) -> tuple[str, dict]:
    def owned_start(event: dict, tool_id: str) -> bool:
        return (
            event.get("session_id") == session_id
            and type(event.get("spawn_depth")) is int
            and event["spawn_depth"] == 1
            and event.get("task_type") == "local_agent"
            and event.get("owned_by_subagent") is not True
            and event.get("parent_tool_use_id") in (None, tool_id)
        )

    starts = [
        (index, event)
        for index, event in enumerate(events)
        if event.get("type") == "system"
        and event.get("subtype") == "task_started"
        and event.get("task_id") == agent_id
        and isinstance(event.get("tool_use_id"), str)
        and event["tool_use_id"] in calls
    ]
    if len(starts) != 1:
        raise ValueError("selected agent is not a uniquely owned direct child")
    start_index, start = starts[0]
    root_tool_id = start["tool_use_id"]
    if not owned_start(start, root_tool_id):
        raise ValueError("selected agent is not an owned direct local_agent")
    tool_input = calls[root_tool_id].get("input")
    if not isinstance(tool_input, dict):
        tool_input = {}
    background = tool_input.get("run_in_background") is True
    description = tool_input.get("description")
    senders = {agent_id}
    if isinstance(tool_input.get("name"), str):
        senders.add(html.escape(tool_input["name"], quote=False))
    tool_id = root_tool_id
    pending_resume = None
    resumed, started, failed, blank_tail, partial = False, True, False, False, False
    verified = True
    answer = hand_back = None
    child_blocks: list[str] = []
    source = match = ""

    for event in events[start_index + 1 :]:
        if _is_root(event, session_id):
            for block in _content(event):
                if (
                    block.get("type") == "tool_use"
                    and block.get("name") == "SendMessage"
                    and isinstance(block.get("id"), str)
                    and isinstance(block.get("input"), dict)
                    and block["input"].get("to") == agent_id
                ):
                    pending_resume = block["id"]
                    answer = hand_back = None
                    child_blocks, blank_tail, partial = [], False, False
                    resumed, started, background = True, False, True
        if event.get("type") == "system" and event.get("task_id") == agent_id:
            if event.get("subtype") == "task_started":
                if (
                    pending_resume is None
                    or event.get("tool_use_id") != pending_resume
                    or not owned_start(event, root_tool_id)
                ):
                    raise ValueError("selected child resume is not an owned root SendMessage")
                tool_id, pending_resume = pending_resume, None
                answer = hand_back = None
                child_blocks, blank_tail, partial = [], False, False
                started, failed = True, False
            elif (
                event.get("subtype") == "task_notification"
                and event.get("session_id") == session_id
                and event.get("tool_use_id") == tool_id
            ):
                if event.get("status") != "completed":
                    answer, failed = None, True
                elif background and not failed:
                    if not started:
                        raise ValueError("selected child notification arrived before it started")
                    summary, verified = event.get("summary"), True
                    if not isinstance(summary, str):
                        summary = ""
                    matched = (
                        _match_summary(summary, child_blocks, agent_id, senders)
                        if summary
                        else None
                    )
                    partial = (
                        "G-partial" in matched[0]
                        if matched is not None
                        # Native escapes this note inside reports, so it is never report text.
                        else _TURN_LIMIT_NOTE in summary
                    )
                    if matched is not None and matched[1] is None and hand_back is None:
                        raise ValueError(_missing_hand_back(agent_id))
                    if matched is not None:
                        cases, child_answer = matched
                        if blank_tail and child_answer is not None:
                            cases.append("B")
                        match = _summary_match(cases) if cases else "exact"
                        # A child that reports through SubagentHandback gets a notice that
                        # points at the hand-back message instead of repeating it.
                        answer, source = (
                            (hand_back, "background_subagent_handback")
                            if child_answer is None
                            else (child_answer, "background_task_notification")
                        )
                    elif hand_back is not None and (
                        reported := _match_summary(summary, [hand_back], agent_id, senders)
                    ):
                        match = _summary_match(reported[0]) if reported[0] else "exact"
                        answer, source = hand_back, "background_subagent_handback"
                    elif hand_back is not None or child_blocks:
                        # The child's own report is the source of truth when native's summary
                        # differs in a way the documented transforms do not explain. A plain-text
                        # summary prefers the child's latest text over an unconfirmed hand-back.
                        match = "child_text_fallback" if summary else "summary_missing"
                        verified = False
                        answer, source = (
                            ("".join(child_blocks), "background_task_notification_unverified")
                            if child_blocks and (summary or hand_back is None)
                            else (hand_back, "background_subagent_handback_unverified")
                        )
                    else:
                        repeats = " (its notification repeats the Agent description)"
                        raise ValueError(
                            "selected child ended without a text report"
                            + (repeats if summary and summary == description else "")
                        )
                    if partial:
                        # A turn-limit note marks the report as cut short by the turn limit.
                        source += "_partial"
        if event.get("type") == "user":
            result = event.get("tool_use_result")
            if not isinstance(result, dict) or result.get("agentId") != agent_id:
                continue
            linked = event.get("session_id") == session_id and (
                event.get("parent_tool_use_id") == root_tool_id
                or result.get("tool_use_id") == root_tool_id
                or any(
                    block.get("type") == "tool_result" and block.get("tool_use_id") == root_tool_id
                    for block in _content(event)
                )
            )
            if not linked:
                raise ValueError(
                    "selected foreground result is not linked to its root Agent/Task call"
                )
            if result.get("isAsync") is True and result.get("status") == "async_launched":
                background = True
                continue
            if result.get("status") != "completed":
                answer, failed = None, True
            # Native Claude can recover partial text with status=completed after a failed task.
            if failed:
                continue
            content = result.get("content")
            if (
                resumed
                or not started
                or not isinstance(content, list)
                or not content
                or any(
                    not isinstance(block, dict)
                    or block.get("type") != "text"
                    or not isinstance(block.get("text"), str)
                    for block in content
                )
            ):
                raise ValueError("selected foreground result is stale, empty, or non-text")
            answer = "".join(block["text"] for block in content)
            if not answer:
                raise ValueError("selected foreground result is empty")
            source = "foreground_tool_result"
            # A foreground child that reports through SubagentHandback returns a pointer to the
            # hand-back message, in native's "\n"-joined report format, instead of repeating it.
            pointer = "\n".join(block["text"] for block in content)
            if _match_summary(pointer, [], agent_id, senders) is not None:
                if hand_back is None:
                    raise ValueError(_missing_hand_back(agent_id))
                answer, source = hand_back, "foreground_subagent_handback"
            # Native escapes this note inside reports, so it is never report text.
            if partial := _TURN_LIMIT_NOTE in pointer:
                source += "_partial"
        if (
            event.get("type") == "assistant"
            and event.get("session_id") == session_id
            and event.get("parent_tool_use_id") == root_tool_id
            and started
        ):
            if background and (blocks := _text_blocks(event)) is not None:
                answer = None
                # Native skips a whitespace-only last turn and reports the latest real text.
                if "".join(blocks).strip():
                    child_blocks, blank_tail = blocks, False
                else:
                    blank_tail = True
            for block in _content(event):
                tool_input = block.get("input")
                if (
                    block.get("type") == "tool_use"
                    and block.get("name") == "SubagentHandback"
                    and isinstance(tool_input, dict)
                    and isinstance(tool_input.get("message"), str)
                    and tool_input["message"]
                ):
                    # Native accepts one hand-back per run and refuses any later call.
                    if hand_back is None:
                        hand_back = tool_input["message"]
                    if background:
                        answer = None
    if failed or not answer:
        raise ValueError("selected child has no successfully completed answer")
    return answer, {
        "status": "selected",
        "source": source,
        "source_agent_id": agent_id,
        "source_tool": calls[root_tool_id]["name"],
        "source_tool_use_id": root_tool_id,
        "source_session_id": session_id,
        "answer_sha256": _sha256(answer),
        **({"summary_match": match} if match else {}),
        **({"partial": True} if partial else {}),
        # False when native's summary did not confirm the delivered report.
        "verified": verified,
    }


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _resolve_selection(selection: Any, events: list[dict], session_id: str) -> tuple[str, dict]:
    calls = {
        block["id"]: block
        for event in events
        if _is_root(event, session_id)
        for block in _content(event)
        if block.get("type") == "tool_use"
        and isinstance(block.get("name"), str)
        and block["name"] in _NATIVE_DELEGATION_TOOLS
        and isinstance(block.get("id"), str)
        and block["id"]
    }
    if isinstance(selection, str):
        return _resolve_child(selection, events, calls, session_id)
    parts = selection["answer_parts"]
    child_ids = [part["use_agent_answer"] for part in parts if isinstance(part, dict)]
    children = {
        agent_id: _resolve_child(agent_id, events, calls, session_id)
        for agent_id in dict.fromkeys(child_ids)
    }
    answer = "".join(
        part if isinstance(part, str) else children[part["use_agent_answer"]][0] for part in parts
    )
    return answer, {
        "status": "selected",
        "source": "answer_composition",
        "source_agent_ids": child_ids,
        "source_session_id": session_id,
        "answer_sha256": _sha256(answer),
        "components": [
            {"type": "literal", "text_sha256": _sha256(part)}
            if isinstance(part, str)
            else {
                "type": "child_answer",
                "source_agent_id": part["use_agent_answer"],
                **{
                    key: children[part["use_agent_answer"]][1][key]
                    for key in ("source", "answer_sha256", "summary_match", "partial", "verified")
                    if key in children[part["use_agent_answer"]][1]
                },
            }
            for part in parts
        ],
        **(
            {"partial": True} if any(child[1].get("partial") for child in children.values()) else {}
        ),
        "verified": all(child[1]["verified"] for child in children.values()),
    }


def unfinished_helpers(events: list[dict]) -> list[str]:
    """Direct leader-spawned helpers with no terminal notification or result before exit."""
    session_id = next(
        (
            event["session_id"]
            for event in reversed(events)
            if event.get("type") == "result" and isinstance(event.get("session_id"), str)
        ),
        None,
    )
    if session_id is None:
        return []
    running: set[str] = set()
    for event in events:
        if event.get("session_id") != session_id:
            continue
        if event.get("type") == "system":
            if (
                event.get("subtype") == "task_started"
                and isinstance(event.get("task_id"), str)
                and type(event.get("spawn_depth")) is int
                and event["spawn_depth"] == 1
                and event.get("task_type") == "local_agent"
                and event.get("owned_by_subagent") is not True
            ):
                running.add(event["task_id"])
            elif event.get("subtype") == "task_notification" and isinstance(
                event.get("task_id"), str
            ):
                running.discard(event["task_id"])
        elif event.get("type") == "user":
            result = event.get("tool_use_result")
            if (
                isinstance(result, dict)
                and isinstance(result.get("agentId"), str)
                and result.get("status") != "async_launched"
            ):
                running.discard(result["agentId"])
    return sorted(running)


def has_streaming_input(arguments: list[str]) -> bool:
    """Stream-json input needs native control responses before stdin reaches EOF."""
    input_format = "text"
    args = iter(arguments)
    for arg in args:
        if arg == "--":
            break
        if arg == "--input-format":
            input_format = next(args, "")
        elif arg.startswith("--input-format="):
            input_format = arg.partition("=")[2]
    return input_format == "stream-json"


def stream_arguments(arguments: list[str]) -> tuple[list[str], str, bool]:
    """Capture native events without changing tools, models, permissions or sampling."""
    output_format = "text"
    verbose = False
    rewritten: list[str] = []
    index = 0
    while index < len(arguments):
        arg = arguments[index]
        if arg == "--":
            break
        if arg == "--output-format":
            if index + 1 == len(arguments):
                raise ValueError("--output-format requires text, json, or stream-json")
            index += 1
            output_format = arguments[index]
        elif arg.startswith("--output-format="):
            output_format = arg.partition("=")[2]
        else:
            verbose = verbose or arg == "--verbose"
            rewritten.append(arg)
        index += 1
    if output_format not in {"text", "json", "stream-json"}:
        raise ValueError("--output-format requires text, json, or stream-json")
    rewritten.extend(["--output-format", "stream-json"])
    if not verbose:
        rewritten.append("--verbose")
    rewritten.extend(arguments[index:])
    return rewritten, output_format, verbose


def _empty_notification_turn(result: dict) -> bool:
    origin = result.get("origin")
    return (
        isinstance(origin, dict)
        and origin.get("kind") == "task-notification"
        and result.get("result") == ""
    )


def deliver_events(stdout: str) -> tuple[list[dict], list[dict], bool]:
    """Resolve the terminal answer from one parsed transcript, then rewrite its output."""
    events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    if any(not isinstance(event, dict) for event in events):
        raise ValueError("Claude stream contains a non-object event")
    result_index = next(
        (i for i in reversed(range(len(events))) if events[i].get("type") == "result"), None
    )
    if result_index is None:
        raise ValueError("Claude emitted no terminal result")
    terminal = events[result_index]
    if terminal.get("is_error"):
        return events, [], True
    if _empty_notification_turn(terminal):
        # The root already answered; a background child's later completion notice started a
        # turn with no text, which would otherwise hand the user an empty answer.
        answered = next(
            (
                event
                for event in reversed(events[:result_index])
                if event.get("type") == "result"
                and event.get("session_id") == terminal.get("session_id")
                and not _empty_notification_turn(event)
            ),
            None,
        )
        if answered is not None and not answered.get("is_error"):
            terminal["result"] = answered.get("result")
    final_text, session_id = terminal.get("result"), terminal.get("session_id")
    if not isinstance(final_text, str):
        raise ValueError("Claude terminal result is missing its answer text")
    root_index = next(
        (
            i
            for i in reversed(range(len(events)))
            if _is_root(events[i], session_id) and _text(events[i]) is not None
        ),
        None,
    )
    root_text = _text(events[root_index]) if root_index is not None else None
    try:
        selection, error = parse_selection(root_text if root_text is not None else final_text)
        if selection is None and error is None:
            selection, error = parse_selection(final_text)
        if error is not None:
            raise ValueError(error)
        if selection is None:
            return events, [], False
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("parent terminal result has no session_id")
        if root_index is None or root_index >= result_index or root_text != final_text:
            raise ValueError(
                "parent answer selection does not match the latest root text and terminal result"
            )
        answer, receipt = _resolve_selection(selection, events[:root_index], session_id)
    except ValueError as exc:
        error = str(exc)
        answer, receipt = None, {"status": "rejected", "reason": error}
        terminal.update(is_error=True, subtype="error_during_execution", result="", errors=[error])
    else:
        terminal["result"] = answer
    terminal["ug_answer_delivery"] = receipt
    if root_index is not None:
        events[root_index]["message"]["content"] = [
            block for block in _content(events[root_index]) if block.get("type") != "text"
        ] + [{"type": "text", "text": answer or f"Answer delivery rejected: {error}"}]
    return events, [receipt], error is not None


def _emit(event: dict) -> None:
    print(json.dumps(event, ensure_ascii=False), file=sys.__stdout__, flush=True)


def _stream_live(stdout: IO[bytes], captured: IO[bytes]) -> int:
    """Emit events as they arrive, holding the last root text, and return how many were emitted.

    The last root text may be rewritten, so it is held until a later event (for text without
    a directive) or a later root text (for a directive) shows it is not the final answer.
    Every raw line is also captured for deliver_events.
    """
    emitted = 0
    held: list[dict] = []
    held_free = False
    session_id: str | None = None
    parsing = True
    for raw in stdout:
        captured.write(raw)
        if not parsing:
            continue
        try:
            lines = raw.decode("utf-8").splitlines()
        except UnicodeError:
            parsing = False
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except ValueError:
                parsing = False
                break
            if not isinstance(event, dict) or event.get("type") == "result":
                parsing = False
                break
            if (
                session_id is None
                and isinstance(event.get("session_id"), str)
                and event["session_id"]
            ):
                session_id = event["session_id"]
            try:
                root_text = (
                    _text(event) if session_id is not None and _is_root(event, session_id) else None
                )
                if held and (held_free or root_text is not None):
                    for pending in held:
                        _emit(pending)
                    emitted += len(held)
                    held = []
                if held:
                    held.append(event)
                elif root_text is not None:
                    held, held_free = [event], parse_selection(root_text) == (None, None)
                else:
                    _emit(event)
                    emitted += 1
            except OSError as exc:
                # Windows reports a closed pipe as EINVAL, as _write_stdin also handles.
                if not isinstance(exc, BrokenPipeError) and exc.errno != errno.EINVAL:
                    raise
                # The reader is gone; keep capturing so the child runs to completion and is reaped.
                parsing = False
                break
    return emitted


def _write_stdin(pipe: IO[bytes], prompt: bytes, failures: list[OSError]) -> None:
    # Like subprocess.communicate, a child that exits before reading its prompt is not an error.
    try:
        with pipe:
            pipe.write(prompt)
    except BrokenPipeError:
        pass
    except OSError as exc:
        if exc.errno != errno.EINVAL:
            failures.append(exc)


def _relay_live(proc: Any, stdin_prompt: bytes | None, captured: IO[bytes]) -> int:
    # Writing the prompt on its own thread keeps a large prompt from blocking on a full stdout pipe.
    writer = None
    failures: list[OSError] = []
    if stdin_prompt is not None:
        writer = threading.Thread(
            target=_write_stdin, args=(proc.stdin, stdin_prompt, failures), daemon=True
        )
        writer.start()
    try:
        emitted = _stream_live(proc.stdout, captured)
    except Exception:
        # Nothing reads the child's output any more, so stop it rather than leave it running.
        proc.kill()
        proc.wait()
        raise
    proc.stdout.close()
    if writer is not None:
        writer.join()
    proc.wait()
    if failures:
        raise failures[0]
    return emitted


def run(argv: list[str], *, session_path: Path, stdin_prompt: bytes | None) -> int:
    """Validate the selection, then render the requested format.

    Stream-json output is relayed live except for the events deliver_events may still rewrite;
    text and json output are buffered until the child exits.
    """
    buffered = not has_streaming_input(argv)
    output_format, verbose = "text", False
    if buffered:
        argv, output_format, verbose = stream_arguments(argv)
    live = buffered and output_format == "stream-json"
    marker = session_path.parent / CAPABILITY_FILE
    if buffered:
        marker.touch()
    try:
        with TemporaryFile() as captured:
            metrics.agent_handoff()
            release = hold_ending_signals()
            try:
                proc = subprocess_cross_os.popen(
                    argv,
                    stdin=subprocess.PIPE if stdin_prompt is not None else None,
                    stdout=subprocess.PIPE if live else (captured if buffered else None),
                )
            except BaseException:
                release()  # Claude didn't start, so a signal held meanwhile ends ug alone.
                raise
            emitted = 0
            try:
                release()  # Claude is held now, so a signal held while it started ends it.
                if live:
                    emitted = _relay_live(proc, stdin_prompt, captured)
                else:
                    proc.communicate(input=stdin_prompt)
            except EndingSignal as ended:
                if live:
                    _start_discarding(proc.stdout)
                end_child(proc, ended)
                raise
            except KeyboardInterrupt:
                # Claude decides whether a Ctrl+C ends it, so ug waits for it, and still ends it
                # if an ending signal lands meanwhile.
                try:
                    pass_on_interrupt(proc)
                    with passing_on_interrupts(proc):
                        if live:
                            _start_discarding(proc.stdout)
                        wait_through_interrupts(proc)
                except EndingSignal as ended:
                    end_child(proc, ended)
                    raise
                return _exit_status(proc.returncode) or 130
            if not buffered:
                return _exit_status(proc.returncode)
            captured.seek(0)
            try:
                transcript = captured.read().decode("utf-8")
                events, receipts, failed = deliver_events(transcript)
            except (ValueError, UnicodeError) as exc:
                print(f"Claude answer delivery failed: {exc}", file=sys.stderr)
                # A nonzero code is Claude's own failure, already counted as the child's
                # exit; only ug's own delivery failures are recorded here.
                if proc.returncode == 0:
                    metrics.failure(metrics.CLAUDE_ANSWER_DELIVERY_OPERATION, exc)
                return _exit_status(proc.returncode) or 1
        for receipt in receipts:
            if receipt.get("status") == "rejected":
                metrics.failure(metrics.CLAUDE_ANSWER_DELIVERY_OPERATION, receipt["reason"])
            unverified = [
                part
                for part in receipt.get("components", [receipt])
                if part.get("verified") is False
            ]
            if unverified:
                # Names and match labels only: the answer text never reaches logs or metrics.
                print(
                    "Claude answer delivery: native summary did not confirm "
                    + ", ".join(
                        f"{p['source_agent_id']} ({p['summary_match']})" for p in unverified
                    ),
                    file=sys.stderr,
                )
                metrics.failure(
                    metrics.CLAUDE_ANSWER_DELIVERY_OPERATION,
                    "answer delivered unverified",
                    continued_with_fallback=True,
                )
        atomic_write_json(session_path.parent / "claude-answer-delivery-receipts.json", receipts)
        unfinished = unfinished_helpers(events)
        if unfinished:
            # Helpers the native wait could not cover: exit 0 must not read as complete work.
            print(
                f"incomplete: {len(unfinished)} helper(s) still running: {', '.join(unfinished)}",
                file=sys.stderr,
                flush=True,
            )
        results = [event for event in events if event.get("type") == "result"]
        if output_format == "stream-json":
            if emitted:
                # A released root text that delivery then rewrote, as when a rejected result
                # replaces its text, is emitted again carrying the receipt, so consumers can
                # tell the replacement from a new message.
                released = [json.loads(line) for line in transcript.splitlines() if line.strip()]
                for event, original in zip(events[:emitted], released[:emitted], strict=True):
                    if event != original:
                        _emit({**event, "ug_answer_delivery": {**receipts[0], "replaces": True}})
            for event in events[emitted:]:
                _emit(event)
        elif output_format == "json":
            print(
                json.dumps(events if verbose else results[-1], ensure_ascii=False),
                file=sys.__stdout__,
                flush=True,
            )
        else:
            result = results[-1]
            if result.get("is_error"):
                print(
                    "Claude answer delivery failed: " + str(result.get("errors", [])),
                    file=sys.stderr,
                )
            else:
                print(result.get("result", ""), file=sys.__stdout__, flush=True)
        return _exit_status(proc.returncode) or (1 if (failed or unfinished) else 0)
    finally:
        if buffered:
            marker.unlink(missing_ok=True)


def _start_discarding(output: IO[bytes] | None) -> None:
    """Read and drop the rest of Claude's output on a daemon thread, so a Claude that waits on a
    full pipe can still exit, and one that never closes its output can't hold ug up."""
    if output is not None and not output.closed:
        threading.Thread(target=_discard, args=(output,), daemon=True).start()


def _discard(output: IO[bytes]) -> None:
    """Read a stopping child's output to its end: a child writing during cleanup mustn't block on
    a full pipe, and closing the pipe would turn its writes into EPIPE."""
    with suppress(OSError, ValueError):
        while output.read(65536):
            pass


def _exit_status(returncode: int) -> int:
    # subprocess uses negative signal numbers; sys.exit needs a shell status.
    return 128 - returncode if returncode < 0 else returncode
