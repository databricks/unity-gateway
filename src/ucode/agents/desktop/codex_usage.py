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
    matches = [name for name in models if pricing.model_key(name) == pricing.model_key(model)]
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
        if path.resolve() == transcript.resolve() or not path.resolve().is_relative_to(
            sessions.resolve()
        ):
            continue
        try:
            with path.open(encoding="utf-8") as stream:
                meta = json.loads(stream.readline())["payload"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if meta.get("session_id") == root and meta.get("id") != root:
            child = meta["id"]
            if not isinstance(child, str) or child in records:
                raise ValueError("Ambiguous child session")
            records[child] = _rows(path)

    decisions_by_call = {
        row["tool_use_id"]: row
        for row in (_rows(decisions) if decisions.exists() else [])
        if row.get("session_id") == root and row.get("tool_use_id")
    }
    contexts, spawns, requested = {}, {}, {}
    for thread, rows in records.items():
        contexts[thread] = {}
        for row in rows:
            payload = row.get("payload", {})
            if (
                row.get("type") == "turn_context"
                and isinstance(payload.get("turn_id"), str)
                and isinstance(payload.get("model"), str)
            ):
                turn, model = payload["turn_id"], _service(payload["model"], models)
                if turn in contexts[thread] and contexts[thread][turn] != model:
                    raise ValueError("Ambiguous turn model")
                contexts[thread][turn] = model
            elif row.get("type") == "response_item" and payload.get("type") == "function_call":
                if payload.get("name", "").endswith("spawn_agent"):
                    requested[payload.get("call_id")] = json.loads(
                        payload.get("arguments", "{}")
                    ).get("model")
            elif row.get("type") == "event_msg" and payload.get("type") in (
                "item_started",
                "item_completed",
            ):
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
                for child in filter(None, children):
                    spawn = (thread, item.get("id"), item.get("model"))
                    if child in spawns and spawns[child] != spawn:
                        raise ValueError("Ambiguous child spawn")
                    spawns[child] = spawn

    entries, requests, seen = [], [], {}
    for thread, rows in records.items():
        if thread != root:
            _, call, selected = spawns[thread]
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
            turn = payload["turn_id"]
            if thread == root and turn == current_turn:
                continue
            response = payload["response_id"]
            if not isinstance(response, str) or not response:
                raise ValueError("Missing response identity")
            key = (thread, response)
            observed = (turn, payload["root_turn_id"], payload["usage"])
            if key in seen:
                if seen[key] != observed:
                    raise ValueError("Conflicting response usage")
                continue
            seen[key] = observed
            model = contexts[thread][turn]
            baseline = contexts[root][payload["root_turn_id"]]
            raw = payload["usage"]
            usage = codex_savings.message_usage(
                {
                    "inputTokens": raw.get("input_tokens"),
                    "cachedInputTokens": raw.get("cached_input_tokens"),
                    "cacheWriteInputTokens": raw.get("cache_write_input_tokens", 0),
                    "outputTokens": raw.get("output_tokens"),
                    "reasoningOutputTokens": raw.get("reasoning_output_tokens"),
                }
            )
            if usage is None:
                raise ValueError("Missing response usage")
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
            entries.append(entry)
            at = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
            requests.append({"entry": entry, "at": at})
            count += 1
        if thread != root and not count:
            raise ValueError("Child usage is not available yet")
    if spawns.keys() - records.keys():
        raise ValueError("Child rollout is not available yet")
    return {
        "version": 2,
        "entries": entries,
        "requests": requests,
        "request_history_complete": True,
    }
