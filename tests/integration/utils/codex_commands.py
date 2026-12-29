"""Native thread/turn evidence for commands submitted through the Desktop composer."""

import json
import re
import time
import tomllib
from contextlib import suppress
from datetime import UTC, datetime

from .evidence import agent_sessions, is_child_session, read_jsonl

# Only published schema names may label private settings in artifacts.
# https://github.com/openai/codex/blob/c40729ea5cf8e947481b130c59807273eda2f8e9/codex-rs/core/config.schema.json
# https://github.com/openai/codex/blob/f70b6e7ccc663fff004ce597cfd863d7c40590d1/codex-rs/core/config.schema.json
_PUBLIC_CODEX_ROOTS = frozenset(
    {
        "agents",
        "allow_login_shell",
        "allow_symlinked_codex_home",
        "analytics",
        "approval_policy",
        "approvals_reviewer",
        "apps",
        "apps_mcp_product_sku",
        "audio",
        "auto_review",
        "background_terminal_max_timeout",
        "browser_use",
        "chatgpt_base_url",
        "check_for_update_on_startup",
        "cli_auth_credentials_store",
        "cloud",
        "code_mode",
        "compact_prompt",
        "computer_use",
        "daybreak",
        "default_permissions",
        "desktop",
        "developer_instructions",
        "disable_paste_burst",
        "experimental_compact_prompt_file",
        "experimental_realtime_start_instructions",
        "experimental_realtime_webrtc_call_base_url",
        "experimental_realtime_ws_backend_prompt",
        "experimental_realtime_ws_base_url",
        "experimental_realtime_ws_model",
        "experimental_realtime_ws_startup_context",
        "experimental_thread_store",
        "experimental_use_unified_exec_tool",
        "features",
        "feedback",
        "file_opener",
        "forced_chatgpt_workspace_id",
        "forced_login_method",
        "ghost_snapshot",
        "goals",
        "hide_agent_reasoning",
        "history",
        "hooks",
        "include_apps_instructions",
        "include_collaboration_mode_instructions",
        "include_environment_context",
        "include_environment_context_time",
        "include_permissions_instructions",
        "instructions",
        "log_dir",
        "marketplaces",
        "mcp_enterprise_managed_auth",
        "mcp_oauth_callback_port",
        "mcp_oauth_callback_url",
        "mcp_oauth_credentials_store",
        "mcp_optional_startup_grace_ms",
        "mcp_servers",
        "memories",
        "model",
        "model_auto_compact_token_limit",
        "model_auto_compact_token_limit_scope",
        "model_catalog_json",
        "model_context_window",
        "model_instructions_file",
        "model_post_turn_compact_threshold_percent",
        "model_provider",
        "model_providers",
        "model_reasoning_effort",
        "model_reasoning_summary",
        "model_verbosity",
        "notice",
        "notify",
        "openai_base_url",
        "orchestrator",
        "oss_provider",
        "otel",
        "permissions",
        "personality",
        "plan_mode_reasoning_effort",
        "plugins",
        "profile",
        "profiles",
        "project_doc_fallback_filenames",
        "project_doc_max_bytes",
        "project_root_markers",
        "projects",
        "realtime",
        "responses",
        "responses_api_metadata",
        "review_model",
        "rollout_trace",
        "sandbox_mode",
        "sandbox_workspace_write",
        "service_tier",
        "shell_environment_policy",
        "show_raw_agent_reasoning",
        "skills",
        "sqlite_home",
        "suppress_unstable_features_warning",
        "thread_unload_delay_secs",
        "tool_output_token_limit",
        "tool_suggest",
        "tools",
        "tui",
        "web_search",
        "windows",
    }
)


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


def task_diagnostics(
    sessions: dict[str, list[dict]], root_id: str, prompt: str, answer: str
) -> dict:
    def metadata(records):
        return next((row["payload"] for row in records if row.get("type") == "session_meta"), {})

    def user_text(payload):
        if payload.get("type") == "user_message":
            message = payload.get("message")
            return message if isinstance(message, str) else ""
        if payload.get("type") == "message" and payload.get("role") == "user":
            return "\n".join(
                part["text"]
                for part in payload.get("content", [])
                if part.get("type") == "input_text" and isinstance(part.get("text"), str)
            )
        return ""

    def public_turns(records, selected):
        turns = {}
        calls = {}
        current = None
        for row in records[-2000:]:
            payload = row.get("payload", {})
            kind = payload.get("type")
            if row.get("type") == "turn_context" or kind == "task_started":
                current = payload.get("turn_id")
            turn_id = payload.get("turn_id", current)
            if turn_id not in selected:
                continue
            if payload.get("channel") == "analysis" or kind in {"reasoning", "agent_reasoning"}:
                continue
            turn = turns.setdefault(
                turn_id,
                {
                    "turn_id": turn_id,
                    "completed": False,
                    "aborted": False,
                    "tool_calls": [],
                    "tool_calls_truncated": False,
                },
            )
            if row.get("type") == "turn_context" and isinstance(payload.get("model"), str):
                turn["model"] = payload["model"][:512]
            if row.get("type") == "event_msg":
                if kind == "task_complete":
                    turn["completed"] = True
                    final = payload.get("last_agent_message")
                    if isinstance(final, str):
                        turn["final_answer"] = final[:4000]
                        turn["final_answer_truncated"] = len(final) > 4000
                        turn["expected_answer_in_final"] = answer in final
                elif kind == "turn_aborted":
                    turn["aborted"] = True
                elif kind == "error":
                    turn["error_event_seen"] = True
            if (
                row.get("type") == "response_item"
                and kind == "message"
                and payload.get("role") == "assistant"
                and (payload.get("channel") == "final" or payload.get("phase") == "final_answer")
            ):
                text = "\n".join(
                    part["text"]
                    for part in payload.get("content", [])
                    if part.get("type") == "output_text" and isinstance(part.get("text"), str)
                )
                turn["public_final_message"] = text[:4000]
                turn["public_final_message_truncated"] = len(text) > 4000
            if row.get("type") == "response_item" and kind == "function_call":
                if len(turn["tool_calls"]) >= 32:
                    turn["tool_calls_truncated"] = True
                    continue
                name = str(payload.get("name", "")).rsplit(".", 1)[-1]
                call = {
                    "tool": name
                    if name in {"spawn_agent", "wait", "wait_agent", "close_agent"}
                    else "other"
                }
                if isinstance(payload.get("call_id"), str):
                    call["call_id"] = payload["call_id"][:500]
                    if call["tool"] != "other":
                        calls[payload["call_id"]] = call
                turn["tool_calls"].append(call)
            if kind == "function_call_output" and payload.get("call_id") in calls:
                call = calls[payload["call_id"]]
                call["output_recorded"] = True
                output = payload.get("output")
                if isinstance(output, str) and len(output) <= 8192:
                    try:
                        output = json.loads(output)
                    except ValueError:
                        output = None
                if isinstance(output, dict):
                    call["error_present"] = bool(output.get("error"))
                    if isinstance(output.get("timed_out"), bool):
                        call["timed_out"] = output["timed_out"]
                    agent_id = output.get("agent_id")
                    if isinstance(agent_id, str) and re.fullmatch(r"[A-Za-z0-9-]{1,100}", agent_id):
                        call["agent_id"] = agent_id
                    statuses = output.get("status")
                    if isinstance(statuses, dict):
                        call["child_statuses"] = {
                            key: next(
                                (
                                    name
                                    for name in ("completed", "errored", "interrupted")
                                    if name in value
                                ),
                                "other",
                            )
                            for key, value in list(statuses.items())[:8]
                            if isinstance(key, str)
                            and re.fullmatch(r"[A-Za-z0-9-]{1,100}", key)
                            and isinstance(value, dict)
                        }
        return list(turns.values())[-16:]

    root_records = next(
        (records for records in sessions.values() if metadata(records).get("id") == root_id), []
    )
    current = None
    task_turns = set()
    for row in root_records[-2000:]:
        payload = row.get("payload", {})
        if row.get("type") == "turn_context" or payload.get("type") == "task_started":
            current = payload.get("turn_id")
        if current and user_text(payload).strip() == prompt:
            task_turns.add(current)
    parent_turns = {
        row["payload"]["turn_id"]
        for row in root_records
        if row.get("type") == "turn_context" and isinstance(row["payload"].get("turn_id"), str)
    }
    children = []
    for records in sessions.values():
        meta = metadata(records)
        source = meta.get("source")
        subagent = source.get("subagent") if isinstance(source, dict) else None
        spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
        parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
        child_id = meta.get("id")
        if (
            not isinstance(child_id, str)
            or parent != root_id
            or not any(answer in user_text(row.get("payload", {})) for row in records[-2000:])
        ):
            continue
        own_turns = {
            row["payload"]["turn_id"]
            for row in records[-2000:]
            if row.get("type") == "turn_context" and isinstance(row["payload"].get("turn_id"), str)
        } - parent_turns
        children.append(
            {
                "thread_id": child_id[:500],
                "parent_thread_id": root_id,
                "turns": public_turns(records, own_turns),
                "turns_truncated": len(own_turns) > 16,
                "records_truncated": len(records) > 2000,
            }
        )
    return {
        "thread_id": root_id,
        "matching_turn_count": len(task_turns),
        "turns": public_turns(root_records, task_turns),
        "turns_truncated": len(task_turns) > 16,
        "records_truncated": len(root_records) > 2000,
        "children": children[:8],
        "children_truncated": len(children) > 8,
    }


def record_task_failure(session, root_id: str, prompt: str, answer: str, phase: str) -> None:
    session.record(
        f"smart-router-task-failure-{phase}.json",
        {
            "phase": phase,
            "captured_at": utc_now(),
            **task_diagnostics(agent_sessions(session, "codex"), root_id, prompt, answer),
        },
    )


def wait_for_native_settings(session, adapter_pids: set[int], timeout: float = 180) -> None:
    from .macos_app import codex_adapter_file_diagnostics

    assert adapter_pids, "Desktop adapter process was not observed"
    started = time.monotonic()
    deadline = started + timeout
    observed_pending = False
    maximum_pending = 0
    while True:
        evidence = codex_adapter_file_diagnostics(session.home)
        selected = [p for p in evidence["processes"] if p["pid"] in adapter_pids]
        snapshots = []
        valid = not evidence["read_errors"] and len(selected) == len(adapter_pids)
        for process in selected:
            valid = valid and not (
                process["file_truncated"]
                or process["invalid_count"]
                or process["truncated"]
                or any(r["event"] == "limit" for r in process["records"])
            )
            activity = [r for r in process["records"] if r["event"] == "settings_activity"]
            if not activity:
                valid = False
                continue
            current = activity[-1]
            snapshots.append({"pid": process["pid"], **current})
            pending = current.get("pending_count")
            valid = valid and type(pending) is int and current.get("tracking_complete") is True
            if type(pending) is int:
                observed_pending |= pending > 0
                maximum_pending = max(maximum_pending, pending)
        ready = valid and all(r.get("pending_count") == 0 for r in snapshots)
        session.record(
            "desktop-settings-startup.json",
            {
                "at": utc_now(),
                "elapsed_ms": round((time.monotonic() - started) * 1000),
                "ready": ready,
                "tracking_complete": valid,
                "observed_pending": observed_pending,
                "maximum_pending": maximum_pending,
                "processes": snapshots,
            },
        )
        assert valid or time.monotonic() < deadline, (
            "Desktop native settings activity could not be verified"
        )
        if ready:
            return
        assert time.monotonic() < deadline, "Desktop native settings writes did not finish"
        time.sleep(0.25)


def settings_diagnostics(before: dict, after: dict) -> list[dict]:
    critical = {
        "model_provider",
        "model_providers",
        "profile",
        "profiles",
        "hooks",
        "model_catalog_json",
        "responses_api_metadata",
        "features",
        "allow_managed_hooks_only",
        "permissions",
        "approval_policy",
        "sandbox_mode",
        "sandbox_workspace_write",
    }
    known = critical | _PUBLIC_CODEX_ROOTS
    result = []
    for path in dict.fromkeys([*before, *after]):
        old, new = before.get(path), after.get(path)
        role = {"config.toml": "codex_config", "hooks.json": "codex_hooks"}.get(path.name, "other")
        row = {
            "file_role": role,
            "before_present": old is not None,
            "after_present": new is not None,
            "bytes_equal": old == new,
            "parsed": False,
        }
        result.append(row)
        if role == "other" or any(
            not isinstance(value, bytes) or len(value) > 1_048_576 for value in (old, new)
        ):
            continue
        try:
            parse = tomllib.loads if role == "codex_config" else json.loads
            left, right = (parse(value.decode("utf-8-sig")) for value in (old, new))
        except (UnicodeError, ValueError):
            continue
        if not isinstance(left, dict) or not isinstance(right, dict):
            continue
        changed = {
            key
            for key in left.keys() | right.keys()
            if key not in left or key not in right or left[key] != right[key]
        }
        row.update(
            {
                "parsed": True,
                "values_equal": left == right,
                "root_order_equal": list(left) == list(right),
                "changed_root_labels": sorted(
                    {key if key in known else "other" for key in changed}
                ),
            }
        )
        if role == "codex_config":
            row["critical_roots_equal"] = not bool(changed & critical)
            row["changed_critical_roots"] = sorted(changed & critical)
    return result


def desktop_settings_preserved(before: dict, after: dict) -> bool:
    desktop_owned_roots = {"marketplaces", "plugins"}
    return all(
        (
            row.get("parsed") is True
            and row.get("critical_roots_equal") is True
            and set(row.get("changed_root_labels", [])) <= desktop_owned_roots
            if row["file_role"] == "codex_config"
            else row.get("bytes_equal") is True
        )
        for row in settings_diagnostics(before, after)
    )


def command_evidence(records: list[dict], prompt: str, previous_turns: set[str]) -> dict | None:
    prompt_parts = prompt.split()
    action = prompt_parts[1]
    requested_decision = (
        prompt_parts[prompt_parts.index("--id") + 1]
        if action == "logs" and "--id" in prompt_parts
        else None
    )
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
    if requested_decision is not None:
        assert any(
            item.get("arguments", {}).get("decision") == requested_decision for item in matching
        ), f"Detail command did not request {requested_decision}"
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
            if requested_decision is not None:
                assert requested_decision in report, (
                    "Detail report did not match the requested decision"
                )
            assert answers[turn].strip() == f"```text\n{report}\n```", answers[turn]
        results.append(result)
    assert isinstance(answers[turn], str) and answers[turn].strip(), answers
    return {
        "turn_id": turn,
        "prompt": prompt,
        "results": results,
        "models": sorted(models.get(turn, set())),
    }


def command_diagnostics(records: list[dict]) -> list[dict]:
    router_names = {"ug_smart_router", "functions.ug_smart_router"}
    recent = records[-200:]
    router_calls = {
        row["payload"].get("call_id")
        for row in recent
        if row.get("type") == "response_item"
        and row.get("payload", {}).get("name") in router_names
        and isinstance(row["payload"].get("call_id"), str)
    }
    result = []
    for row in recent:
        payload = row.get("payload", {})
        kind = payload.get("type")
        if kind in {"reasoning", "agent_reasoning"} or payload.get("channel") == "analysis":
            continue
        entry = {"record_type": row.get("type"), "type": kind, "keys": sorted(payload)}
        for key in (
            "turn_id",
            "thread_id",
            "call_id",
            "id",
            "name",
            "tool",
            "role",
            "channel",
            "model",
        ):
            if isinstance(payload.get(key), str):
                entry[key] = payload[key][:500]
        if kind in {"task_complete", "user_message"}:
            for key in ("last_agent_message", "message"):
                if isinstance(payload.get(key), str):
                    entry[key] = payload[key][:4000]
        elif kind == "message" and payload.get("role") in {"user", "assistant"}:
            entry["content"] = [
                {"type": part.get("type"), "text": part["text"][:4000]}
                for part in payload.get("content", [])
                if part.get("type") in {"input_text", "output_text"}
                and isinstance(part.get("text"), str)
            ]
        elif payload.get("name") in router_names:
            entry["arguments"] = payload.get("arguments")
        elif kind == "function_call_output" and payload.get("call_id") in router_calls:
            entry["output"] = payload.get("output")
        item = payload.get("item")
        if isinstance(item, dict):
            entry["item_keys"] = sorted(item)
            entry["item"] = {
                key: item[key]
                for key in (
                    "type",
                    "tool",
                    "name",
                    "id",
                    "call_id",
                    "namespace",
                    "status",
                    "success",
                )
                if key in item
            }
            if item.get("tool") in router_names or item.get("name") in router_names:
                entry["item"].update(
                    {
                        key: item[key]
                        for key in ("arguments", "content_items", "contentItems")
                        if key in item
                    }
                )
        result.append(entry)
    return result


def wait_for_command(session, thread_id, prompt, previous_turns, *, timeout=300) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        records = thread_records(session, thread_id)
        try:
            evidence = command_evidence(records, prompt, previous_turns)
        except AssertionError:
            with suppress(OSError, ValueError):
                session.record(
                    "smart-router-command-failure.json",
                    {
                        "thread_id": thread_id,
                        "prompt": prompt,
                        "records": command_diagnostics(records),
                    },
                )
            raise
        if evidence is not None:
            return {**evidence, "thread_id": thread_id, "completed_at": utc_now()}
        if time.monotonic() >= deadline:
            session.record(
                "smart-router-command-timeout.json",
                {"thread_id": thread_id, "prompt": prompt, "records": command_diagnostics(records)},
            )
            raise AssertionError(f"Desktop never completed {prompt!r} in thread {thread_id}")
        time.sleep(1)


def routing_decisions(session, thread_id: str) -> list[dict]:
    return [
        row
        for row in read_jsonl(session.home / ".ucode/codex-smart-routing-decisions.jsonl")
        if row.get("session_id") == thread_id
    ]


def latest_log_id(report: str) -> str:
    ids = re.findall(r"(?m)^[ \t]*│[ \t]*([0-9a-f]{4,32})[ \t]+", report)
    assert ids, "Native logs table contained no decision ID"
    return ids[-1]
