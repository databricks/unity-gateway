"""Native thread/turn evidence for commands submitted through the Desktop composer."""

import json
import time
from datetime import UTC, datetime

from .evidence import agent_sessions, is_child_session, read_jsonl


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def root_id_for_answer(session, answer: str) -> str:
    roots = []
    for path, records in agent_sessions(session, "codex").items():
        if is_child_session("codex", path, records):
            continue
        metadata = next(
            (row["payload"] for row in records if row.get("type") == "session_meta"), {}
        )
        if metadata.get("originator") not in ("Codex Desktop", "codex_work_desktop"):
            continue
        if any(
            row.get("type") == "event_msg"
            and row.get("payload", {}).get("type") == "task_complete"
            and row["payload"].get("last_agent_message", "").strip() == answer
            for row in records
        ):
            assert metadata.get("model_provider") == "Databricks", metadata
            roots.append(metadata["id"])
    assert len(roots) == 1, f"Expected one Desktop root with a completed answer, got {roots}"
    return roots[0]


def thread_records(session, thread_id: str) -> list[dict]:
    for records in agent_sessions(session, "codex").values():
        if any(
            row.get("type") == "session_meta" and row.get("payload", {}).get("id") == thread_id
            for row in records
        ):
            return records
    return []


def completed_turn_ids(records: list[dict]) -> set[str]:
    return {
        row["payload"]["turn_id"]
        for row in records
        if row.get("type") == "event_msg"
        and row.get("payload", {}).get("type") == "task_complete"
        and isinstance(row["payload"].get("turn_id"), str)
    }


def command_evidence(records: list[dict], prompt: str, previous_turns: set[str]) -> dict | None:
    action = prompt.split()[1]
    current_turn = None
    command_turns = set()
    calls: dict[str, list[dict]] = {}
    answers = {}
    models: dict[str, set[str]] = {}
    for row in records:
        payload = row.get("payload", {})
        kind = payload.get("type")
        if row.get("type") == "turn_context":
            current_turn = payload.get("turn_id")
            if current_turn and isinstance(payload.get("model"), str):
                models.setdefault(current_turn, set()).add(payload["model"])
        if row.get("type") == "event_msg":
            if kind == "task_started":
                current_turn = payload.get("turn_id")
            elif kind == "user_message" and payload.get("message", "").strip() == prompt:
                if current_turn:
                    command_turns.add(current_turn)
            elif kind == "task_complete":
                answers[payload.get("turn_id")] = payload.get("last_agent_message")
            elif kind == "item_completed":
                item = payload.get("item", {})
                if item.get("type") == "DynamicToolCall" and item.get("tool") == "ug_smart_router":
                    calls.setdefault(payload.get("turn_id"), []).append(item)
        if (
            row.get("type") == "response_item"
            and kind == "message"
            and payload.get("role") == "user"
        ):
            if current_turn and any(
                part.get("type") == "input_text" and part.get("text", "").strip() == prompt
                for part in payload.get("content", [])
            ):
                command_turns.add(current_turn)
    new_turns = command_turns - previous_turns
    completed = new_turns & answers.keys()
    if not completed:
        return None
    assert len(completed) == 1, f"Command was completed more than once: {completed}"
    turn = next(iter(completed))
    matching = [
        item for item in calls.get(turn, []) if item.get("arguments", {}).get("action") == action
    ]
    assert matching, f"Completed {prompt!r} without its native tool result"
    results = []
    for item in matching:
        assert item.get("status") == "completed" and item.get("success") is True, item
        content = item.get("content_items")
        assert isinstance(content, list) and len(content) == 1, item
        assert content[0].get("type") == "inputText", item
        result = json.loads(content[0]["text"])
        assert isinstance(result, dict), item
        if action == "logs":
            report = result.get("report")
            assert isinstance(report, str) and report, result
            assert answers[turn].strip() == f"```text\n{report}\n```", answers[turn]
        results.append(result)
    assert isinstance(answers[turn], str) and answers[turn].strip(), answers
    return {
        "turn_id": turn,
        "prompt": prompt,
        "results": results,
        "models": sorted(models.get(turn, set())),
    }


def wait_for_command(session, thread_id, prompt, previous_turns, *, timeout=300) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        records = thread_records(session, thread_id)
        evidence = command_evidence(records, prompt, previous_turns)
        if evidence is not None:
            return {**evidence, "thread_id": thread_id, "completed_at": utc_now()}
        if time.monotonic() >= deadline:
            session.record(
                "smart-router-command-timeout.json",
                {"thread_id": thread_id, "prompt": prompt, "records": records},
            )
            raise AssertionError(f"Desktop never completed {prompt!r} in thread {thread_id}")
        time.sleep(1)


def routing_decisions(session, thread_id: str) -> list[dict]:
    return [
        row
        for row in read_jsonl(session.home / ".ucode/codex-smart-routing-decisions.jsonl")
        if row.get("session_id") == thread_id
    ]
