"""Build a Codex Desktop usage snapshot from native rollout records."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from ucode.smart_routing import codex_savings, pricing, routing


def _rows(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def _service(model: str, models: list[str]) -> str:
    if model in models:
        return model
    matches = [
        candidate
        for candidate in models
        if pricing.model_key(candidate) == pricing.model_key(model)
    ]
    if len(matches) > 1:
        raise ValueError("Ambiguous model source")
    return matches[0] if matches else model


def snapshot(
    transcript: Path, sessions: Path, decisions: Path, current_turn: str, models: list[str]
) -> dict:
    """Read observed responses, including responses from children still running."""
    root_rows = _rows(transcript)
    root = root_rows[0]["payload"]["id"]
    records = {root: root_rows}
    for path in sessions.rglob("*.jsonl"):
        if path.resolve() == transcript.resolve():
            continue
        if not path.resolve().is_relative_to(sessions.resolve()):
            continue
        try:
            with path.open(encoding="utf-8") as stream:
                meta = json.loads(stream.readline()).get("payload", {})
        except (OSError, ValueError, AttributeError):
            continue
        if meta.get("session_id") == root and meta.get("id") != root:
            if not isinstance(meta.get("id"), str) or meta["id"] in records:
                raise ValueError("Ambiguous child session")
            records[meta["id"]] = _rows(path)

    decisions_by_call = {}
    if decisions.exists():
        for decision in _rows(decisions):
            if decision.get("session_id") == root and decision.get("tool_use_id"):
                decisions_by_call[decision["tool_use_id"]] = decision

    contexts: dict[str, dict[str, str]] = {}
    spawns, requested = {}, {}
    for thread, rows in records.items():
        contexts[thread] = {}
        for row in rows:
            payload = row.get("payload", {})
            if row.get("type") == "turn_context":
                turn, model = payload.get("turn_id"), payload.get("model")
                if isinstance(turn, str) and isinstance(model, str):
                    model = _service(model, models)
                    if turn in contexts[thread] and contexts[thread][turn] != model:
                        raise ValueError("Ambiguous turn model")
                    contexts[thread][turn] = model
            if row.get("type") == "response_item" and payload.get("type") == "function_call":
                if payload.get("name", "").endswith("spawn_agent"):
                    arguments = json.loads(payload.get("arguments", "{}"))
                    requested[payload.get("call_id")] = arguments.get("model")
            if row.get("type") != "event_msg" or payload.get("type") not in (
                "item_started",
                "item_completed",
            ):
                continue
            item = payload.get("item", {})
            if item.get("type") == "CollabAgentToolCall" and item.get("tool") == "spawn_agent":
                if item.get("sender_thread_id") not in (None, thread):
                    continue
                children = item.get("receiver_thread_ids", [])
            elif item.get("type") == "SubAgentActivity" and item.get("kind") == "started":
                children = [item.get("agent_thread_id")]
            else:
                continue
            if not isinstance(children, list):
                raise ValueError("Invalid spawn receipt")
            for child in children:
                if child:
                    spawn = (thread, item.get("id"), item.get("model"))
                    if child in spawns and spawns[child] != spawn:
                        raise ValueError("Ambiguous child spawn")
                    spawns[child] = spawn

    entries, requests, seen = [], [], {}
    for thread, rows in records.items():
        if thread != root and thread not in spawns:
            raise ValueError("Missing child spawn receipt")
        if thread != root:
            parent, call, selected = spawns[thread]
            if parent not in records:
                raise ValueError("Missing parent session")
        count = 0
        for row in rows:
            if row.get("type") != "token_usage_record":
                continue
            payload = row["payload"]
            if payload.get("thread_id") != thread:
                if payload.get("thread_id") in records:
                    continue  # Child rollouts can repeat inherited parent history.
                raise ValueError("Missing response thread")
            if payload.get("session_id") != root:
                raise ValueError("Response belongs to another session")
            turn = payload.get("turn_id")
            if thread == root and turn == current_turn:
                continue
            response = payload.get("response_id")
            if not isinstance(response, str) or not response:
                raise ValueError("Missing response identity")
            key = (thread, response)
            observed = (turn, payload.get("root_turn_id"), payload.get("usage"))
            if key in seen:
                if seen[key] != observed:
                    raise ValueError("Conflicting response usage")
                continue
            seen[key] = observed
            model = contexts[thread].get(turn)
            baseline = contexts[root].get(payload.get("root_turn_id"))
            raw = payload.get("usage", {})
            usage = codex_savings.message_usage(
                {
                    "inputTokens": raw.get("input_tokens"),
                    "cachedInputTokens": raw.get("cached_input_tokens"),
                    "cacheWriteInputTokens": raw.get("cache_write_input_tokens", 0),
                    "outputTokens": raw.get("output_tokens"),
                    "reasoningOutputTokens": raw.get("reasoning_output_tokens"),
                }
            )
            if not model or not baseline or usage is None:
                raise ValueError("Missing response model or usage")
            decision = decisions_by_call.get(call) if thread != root else None
            routed = bool(
                decision
                and pricing.model_key(decision.get("requested_model", ""))
                == pricing.model_key(selected or model)
                == pricing.model_key(model)
            )
            if (
                thread != root
                and not routed
                and pricing.model_key(model) != pricing.model_key(baseline)
                and not routing.explicit_spawn_model(requested.get(call))
            ):
                raise ValueError("Cannot identify child routing")
            entry = {
                "agent": "main" if thread == root else thread,
                "served": model,
                "baseline": baseline if thread == root or routed else model,
                "routed": routed,
                "native_responses": True,
                "usage": usage,
            }
            at = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
            entries.append(entry)
            requests.append({"entry": entry, "at": at})
            count += 1
        if thread != root and not count:
            raise ValueError("Child usage is not available yet")
    if any(child not in records for child in spawns):
        raise ValueError("Child rollout is not available yet")
    return {
        "version": 2,
        "entries": entries,
        "requests": requests,
        "request_history_complete": True,
        "incomplete_usage": False,
        "pending_steps": 0,
    }
