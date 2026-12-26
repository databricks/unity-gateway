"""Assert completed Desktop tasks against their native session transcripts."""

import argparse
import hashlib
import json
import ntpath
import posixpath
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote_plus, urlparse

from ucode.agents.desktop.claude_config import PROFILE_ID

DATABRICKS_HOSTS = {"databricks.com", "www.databricks.com"}
MTIME_SLACK_S = 2.0


def content_blocks(content):
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, dict)]


def content_text(content):
    if isinstance(content, str):
        return content
    return "\n".join(
        block["text"]
        for block in content_blocks(content)
        if block.get("type") == "text" and isinstance(block.get("text"), str)
    )


def command_output(row, action):
    command = row.get("local_command_run") or row.get("commandRun") or {}
    if (
        not isinstance(command, dict)
        or command.get("command") not in {"smart-router", "ug:smart-router"}
        or command.get("args") != action
    ):
        return None
    message = row.get("message")
    if (
        row.get("type") == "assistant"
        and isinstance(message, dict)
        and message.get("model") == "<synthetic>"
    ):
        return content_text(message.get("content"))
    if row.get("type") == "system" and row.get("subtype") == "local_command":
        output = row.get("content")
        if (
            isinstance(output, str)
            and output.startswith("<local-command-stdout>")
            and output.endswith("</local-command-stdout>")
        ):
            return output.removeprefix("<local-command-stdout>").removesuffix(
                "</local-command-stdout>"
            )
    return None


def databricks_urls(text):
    """Official Databricks URLs without Markdown, trailing slashes, or search attribution."""
    urls = set()
    for url in re.findall(r"https?://[^\s)<>\]`*\"']+", text):
        url = url.rstrip(".,;:/")
        try:
            parsed = urlparse(url)
            hostname = parsed.hostname
        except ValueError:  # e.g. an unclosed IPv6 bracket in search text
            continue
        if hostname in DATABRICKS_HOSTS:
            query = "&".join(
                part
                for part in parsed.query.split("&")
                if unquote_plus(part.partition("=")[0]).lower() != "utm_source"
            )
            urls.add(parsed._replace(path=parsed.path.rstrip("/"), query=query).geturl())
    return urls


def offered_deferred_tools(records):
    """Tool names the session announced as deferred, or None when it announced none."""
    deltas = [
        record["attachment"]
        for record in records
        if isinstance(record, dict)
        and isinstance(record.get("attachment"), dict)
        and record["attachment"].get("type") == "deferred_tools_delta"
    ]
    if not deltas:
        return None
    return {
        name
        for delta in deltas
        for key in ("addedNames", "readdedNames")
        if isinstance(delta.get(key), list)
        for name in delta[key]
        if isinstance(name, str)
    }


def prompt_hook_contexts(records):
    """Context texts the parent's UserPromptSubmit hooks added, oldest first."""
    return [
        "\n".join(text for text in attachment["content"] if isinstance(text, str))
        for record in records
        if isinstance(record, dict)
        and record.get("isSidechain") is not True
        and isinstance(attachment := record.get("attachment"), dict)
        and attachment.get("type") == "hook_additional_context"
        and attachment.get("hookEvent") == "UserPromptSubmit"
        and isinstance(attachment.get("content"), list)
    ]


def orchestrator_context_error(records, task):
    # The evaluator runs in the runtime the hook runs in, so the skill directory in the
    # generated text matches; Cowork records carry no context id marker to match instead.
    from ucode.agents.desktop.cowork_routing import active_orchestrator_context
    from ucode.smart_routing.orchestrator import DISABLED_CONTEXT

    active = active_orchestrator_context()
    if active is None:
        return "Could not build the expected orchestrator context"
    contexts = prompt_hook_contexts(records)
    delivered_active = any(active in text for text in contexts)
    if task["routingEnabled"]:
        return None if delivered_active else "Parent prompt lacks the active orchestrator context"
    if delivered_active:
        return "Disabled routing still delivered the active orchestrator context"
    # A fresh routing-off task has no prompt hook; same-task off keeps it and supersedes.
    if task.get("followup") and not (contexts and contexts[-1] == DISABLED_CONTEXT):
        return "Same-task off did not deliver the disabled orchestrator context"
    return None


def evaluate_mcp(answer, calls, results, task, blocks, records):
    # Desktop names connector tools mcp__<connector>__<tool>.
    tool_name = f"mcp__{task['mcpServer']}__{task['mcpTool']}"
    offered = offered_deferred_tools(records)
    attempted = any(
        block.get("type") == "tool_use" and block.get("name") == tool_name for block in blocks
    )
    if offered is not None and tool_name not in offered and not attempted:
        # Desktop can start a session without a connector that is connecting at the same time.
        return {
            "status": "failed",
            "error": f"{task['mcpServer']} connector not attached to session (Desktop race)",
            "connectorAttached": False,
            "answer": answer,
        }
    searches = [
        call
        for call in calls
        if call.get("name") == tool_name
        and isinstance(call["input"].get("query"), str)
        and call["input"]["query"].strip()
    ]
    found = {
        call["id"]: databricks_urls(content_text(results[call["id"]].get("content", [])))
        for call in searches
    }
    if not any(found.values()):
        return {
            "status": "failed",
            "error": "No successful MCP web search returned an official Databricks URL",
            "answer": answer,
        }
    answer_urls = databricks_urls(answer)
    search = next((call for call in searches if answer_urls & found[call["id"]]), None)
    if search is None:
        return {
            "status": "failed",
            "error": "Completed answer does not repeat a Databricks URL from the search",
            "answer": answer,
        }
    shared = sorted(answer_urls & found[search["id"]])
    return {
        "status": "passed",
        "answer": answer,
        "mcpToolId": search["id"],
        "mcpToolName": search["name"],
        "url": shared[0],
    }


def matches_task_prompt(records, task):
    return any(
        isinstance(record, dict)
        and isinstance(message := record.get("message"), dict)
        and message.get("role") == "user"
        and task["prompt"] in content_text(message.get("content", []))
        for record in records
    )


def task_work_complete(records, task):
    prompt_index = next(
        (
            index
            for index, record in enumerate(records)
            if isinstance(record, dict)
            and isinstance(message := record.get("message"), dict)
            and message.get("role") == "user"
            and task["prompt"] in content_text(message.get("content", []))
        ),
        None,
    )
    if prompt_index is None:
        return False
    finished_turns = [
        index
        for index, record in enumerate(records[prompt_index + 1 :], prompt_index + 1)
        if isinstance(record, dict)
        and isinstance(message := record.get("message"), dict)
        and message.get("role") == "assistant"
        and message.get("model") != SYNTHETIC_MODEL
        and message.get("stop_reason") == "end_turn"
        and content_text(message.get("content")).strip()
    ]
    if not finished_turns:
        return False

    finished_turn = finished_turns[-1]
    task_records = records[prompt_index:]
    last_activity = prompt_index
    calls = {}
    results = set()
    receipts = {}
    for index, record in enumerate(task_records, prompt_index):
        message = record.get("message") if isinstance(record, dict) else None
        if isinstance(message, dict) and message.get("role") in {"assistant", "user"}:
            last_activity = index
        if isinstance(record, dict) and (
            "toolUseResult" in record
            or record.get("subtype") == "local_command"
            or "local_command_run" in record
            or "commandRun" in record
        ):
            last_activity = index
        blocks = content_blocks(message.get("content") if isinstance(message, dict) else None)
        for block in blocks:
            if block.get("type") == "tool_result":
                tool_use_id = block.get("tool_use_id")
                if not isinstance(tool_use_id, str) or not tool_use_id:
                    return False
                results.add(tool_use_id)
                receipt = record.get("toolUseResult")
                if isinstance(receipt, dict):
                    receipts[tool_use_id] = receipt
            if block.get("type") == "tool_use":
                tool_use_id = block.get("id")
                if not isinstance(tool_use_id, str) or not tool_use_id:
                    return False
                if (
                    block.get("name") not in {"Agent", "Task"}
                    and isinstance(block.get("input"), dict)
                    and block["input"].get("run_in_background") is True
                ):
                    return False
                calls[tool_use_id] = block
    if last_activity != finished_turn:
        return False
    if calls.keys() - results:
        return False
    if results - calls.keys():
        return False
    return all(
        calls[tool_use_id].get("name") not in {"Agent", "Task"}
        or receipts.get(tool_use_id, {}).get("status") == "completed"
        for tool_use_id in calls
    )


def model_keyword(model):
    if not isinstance(model, str):
        return ""
    from ucode.smart_routing.routing import unwrap_anthropic_gateway_model

    model = unwrap_anthropic_gateway_model(model, hosted_only=False).casefold()
    if model.startswith("system.ai."):
        model = model.removeprefix("system.ai.").removesuffix("[1m]").removesuffix("[200k]")
    return re.sub(r"(?<=\d)\.(?=\d)", "-", model)


def response_matches_model(response, expected, candidates):
    # This matters especially for OSS models that Cowork filters out: the lane must
    # not pass after silently running a different model.
    response = model_keyword(response)
    expected = model_keyword(expected)
    known = {model_keyword(candidate) for candidate in candidates}
    if not expected or expected not in known:
        return False
    matched = {
        name
        for name in known
        if name and re.search(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", response)
    }
    return expected in matched and not any(
        name.startswith(expected + "-") for name in matched if name != expected
    )


def successful_tool_calls(blocks):
    results = {
        block["tool_use_id"]: block
        for block in blocks
        if block.get("type") == "tool_result"
        and isinstance(block.get("tool_use_id"), str)
        and block["tool_use_id"]
    }
    return [
        (block, results[block["id"]])
        for block in blocks
        if block.get("type") == "tool_use"
        and isinstance(block.get("id"), str)
        and block["id"] in results
        and isinstance(block.get("input"), dict)
        and not results[block["id"]].get("is_error")
    ]


def evaluate(records, task, children=None):
    paths = posixpath if task.get("platform") == "macos" else ntpath
    messages = [
        record["message"]
        for record in records
        if isinstance(record, dict) and isinstance(record.get("message"), dict)
    ]
    if not matches_task_prompt(records, task):
        return {"status": "pending"}
    answers = [
        content_text(message.get("content", []))
        for message in messages
        if message.get("role") == "assistant" and message.get("stop_reason") == "end_turn"
    ]
    answers = [answer for answer in answers if answer.strip()]
    if not answers:
        return {"status": "pending"}
    answer = answers[-1].strip()
    expected_model = task.get("expectedModel")
    if expected_model:
        assistant_models = [
            message.get("model")
            for message in messages
            if message.get("role") == "assistant" and message.get("model") != "<synthetic>"
        ]
        if not completed_reply(model_replies(messages)):
            return {
                "status": "failed",
                "error": "No completed non-empty native assistant reply",
                "assistantModels": assistant_models,
            }
        if any(
            not response_matches_model(model, expected_model, task.get("candidates", []))
            for model in assistant_models
        ):
            return {
                "status": "failed",
                "error": "Native assistant response does not match the pinned model",
                "assistantModels": assistant_models,
            }
    blocks = [block for message in messages for block in content_blocks(message.get("content"))]
    tool_calls = successful_tool_calls(blocks)
    if task["capability"] == "mcp":
        calls = [call for call, _ in tool_calls]
        results = {call["id"]: result for call, result in tool_calls}
        result = evaluate_mcp(answer, calls, results, task, blocks, records)
        if expected_model:
            result["assistantModels"] = assistant_models
        return result
    if answer != task["expected"]:
        return {
            "status": "failed",
            "error": "Completed answer does not match the file",
            "answer": answer,
        }
    # A completed delegation can own the Read; its handback alone is not tool evidence.
    delegations = {call["id"] for call, _ in tool_calls if call.get("name") in {"Agent", "Task"}}
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("toolUseResult"), dict):
            continue
        receipt = record["toolUseResult"]
        agent_id = receipt.get("agentId")
        if receipt.get("status") != "completed" or not isinstance(agent_id, str):
            continue
        if not any(
            block.get("type") == "tool_result"
            and isinstance(block.get("tool_use_id"), str)
            and block["tool_use_id"] in delegations
            for block in content_blocks((record.get("message") or {}).get("content"))
        ):
            continue
        child = (children or {}).get(agent_id, [])
        if first_api_error(child):
            continue
        if expected_model:
            child_models = [
                row["message"].get("model")
                for row in child
                if isinstance(row.get("message"), dict)
                and row["message"].get("role") == "assistant"
                and row["message"].get("model") != SYNTHETIC_MODEL
            ]
            assistant_models.extend(child_models)
            if any(
                not response_matches_model(model, expected_model, task.get("candidates", []))
                for model in child_models
            ):
                return {
                    "status": "failed",
                    "error": "Delegated assistant response does not match the pinned model",
                    "assistantModels": assistant_models,
                }
        child_blocks = [
            block
            for row in child
            if isinstance(row.get("message"), dict)
            for block in content_blocks(row["message"].get("content"))
        ]
        tool_calls.extend(successful_tool_calls(child_blocks))
    read = next(
        (
            call
            for call, result in tool_calls
            if call.get("name") == "Read"
            and isinstance(call["input"].get("file_path"), str)
            and paths.normcase(paths.normpath(call["input"]["file_path"]))
            == paths.normcase(paths.normpath(task["expectedFile"]))
            and task["expected"] in content_text(result.get("content", []))
        ),
        None,
    )
    if read is None:
        return {"status": "failed", "error": "No successful Read of the expected file and contents"}
    skill = next(
        (
            call
            for call, _ in tool_calls
            if call.get("name") == "Skill" and call["input"].get("skill") == task.get("skill")
        ),
        None,
    )
    if task["capability"] == "skill" and skill is None:
        return {"status": "failed", "error": "No successful invocation of the expected skill"}
    return {
        "status": "passed",
        **({"assistantModels": assistant_models} if expected_model else {}),
        "answer": answer,
        "file": read["input"]["file_path"],
        "readToolId": read["id"],
        "skillToolId": skill["id"] if skill else None,
    }


SYNTHETIC_MODEL = "<synthetic>"


def api_error(row):
    """Describe a failed inference call that Claude Code recorded in a transcript row.

    Claude Code stores a failed request as a synthetic assistant message flagged
    `isApiErrorMessage`, with text starting "API Error" and, when known, `apiErrorStatus`.
    """
    message = row.get("message") if isinstance(row.get("message"), dict) else {}
    if message.get("role") != "assistant" and row.get("type") != "assistant":
        return None
    status = row.get("apiErrorStatus")
    flagged = row.get("isApiErrorMessage") is True or status is not None
    if not flagged and message.get("model") != SYNTHETIC_MODEL:
        return None
    text = content_text(message.get("content")).strip()
    if not flagged and not text.startswith("API Error"):
        return None
    return f"HTTP {status}: {text}" if status is not None else text or "unknown API error"


def first_api_error(rows):
    return next(
        (error for row in rows if isinstance(row, dict) and (error := api_error(row))), None
    )


def model_replies(messages):
    """Return assistant messages produced by a real model, not Claude Code itself."""
    return [
        message
        for message in messages
        if message.get("role") == "assistant"
        and message.get("model")
        and message["model"] != SYNTHETIC_MODEL
    ]


def completed_reply(replies):
    """Return whether model replies include a finished, non-empty turn."""
    return any(
        message.get("stop_reason") == "end_turn" and content_text(message.get("content")).strip()
        for message in replies
    )


def evaluate_routing(records, children, decisions, task):
    # Reply wording is model behavior; routing evidence requires completed inference and delegation.
    if error := first_api_error(records):
        return {"status": "failed", "error": f"Parent inference call failed: {error}"}
    messages = [row["message"] for row in records if isinstance(row.get("message"), dict)]
    replies = model_replies(messages)
    if not completed_reply(replies):
        return {"status": "pending"}
    failure = {"status": "failed"}
    models = {message["model"] for message in replies}
    parent_model = task["parentModel"]
    if any(not response_matches_model(model, parent_model, task["candidates"]) for model in models):
        return {**failure, "error": "Parent response does not match the expected model"}
    if error := orchestrator_context_error(records, task):
        return {**failure, "error": error}
    calls = {
        block["id"]: block
        for message in messages
        for block in content_blocks(message.get("content"))
        if block.get("type") == "tool_use" and block.get("name") in {"Agent", "Task"}
    }
    delegation_results = {
        block["tool_use_id"]: block
        for message in messages
        for block in content_blocks(message.get("content"))
        if block.get("type") == "tool_result" and block.get("tool_use_id") in calls
    }
    receipts = {
        block["tool_use_id"]: row["toolUseResult"]
        for row in records
        if isinstance(row.get("toolUseResult"), dict)
        for block in content_blocks(row.get("message", {}).get("content"))
        if block.get("tool_use_id") in calls
    }
    incomplete = {
        tool_id
        for tool_id, result in delegation_results.items()
        if result.get("is_error")
        or (
            isinstance(status := receipts.get(tool_id, {}).get("status"), str)
            and status
            and status != "completed"
        )
    }
    completed = {
        tool_id: receipt
        for tool_id, receipt in receipts.items()
        if receipt.get("status") == "completed"
        and tool_id in delegation_results
        and tool_id not in incomplete
    }
    if not completed:
        return {**failure, "error": "No completed native delegation receipt"}
    if task["routingEnabled"] and not decisions:
        return {**failure, "error": "No real Smart Router decision for the native session"}
    if not task["routingEnabled"] and decisions:
        return {**failure, "error": "Disabled routing produced a classifier decision"}
    if not task["routingEnabled"]:
        for tool_id, call in calls.items():
            agent_types = (
                receipts.get(tool_id, {}).get("agentType", ""),
                call.get("input", {}).get("subagent_type", ""),
            )
            if any(str(name).startswith("ug:") for name in agent_types):
                return {**failure, "error": "Disabled routing still selected a UG routing role"}
    completed_decisions = []
    for decision in decisions:
        tool_id = decision.get("tool_use_id")
        if tool_id not in calls or decision.get("selected_model") not in task["candidates"]:
            return {**failure, "error": "Routing decision does not match a completed offered route"}
        if decision.get("requested_model") != decision["selected_model"]:
            return {**failure, "error": "UG requested model differs from the selected route"}
        call_prompt = calls[tool_id].get("input", {}).get("prompt", "")
        digest = hashlib.sha256(call_prompt.encode()).hexdigest()
        if decision.get("prompt", {}).get("sha256") != digest:
            return {**failure, "error": "Classifier assignment differs from native delegation"}
        if tool_id in incomplete:
            continue
        if tool_id not in completed:
            return {
                **failure,
                "error": "Routing decision has no completed or failed native outcome",
            }
        receipt = completed[tool_id]
        if receipt.get("resolvedModel") != decision["selected_model"]:
            return {**failure, "error": "Native child silently used a different model"}
        completed_decisions.append(decision)
    routed_tools = {decision["tool_use_id"] for decision in completed_decisions}
    if task["routingEnabled"] and not routed_tools:
        return {**failure, "error": "No routed delegation completed"}
    child_models = []
    for tool_id, receipt in completed.items():
        rows = children.get(receipt.get("agentId"), [])
        if not rows:
            return {**failure, "error": "Missing native child transcript"}
        # Failed or incomplete attempts are never scanned: native recovery may replace them.
        if error := first_api_error(rows):
            return {
                **failure,
                "error": f"Child {receipt.get('agentId')} inference call failed: {error}",
            }
        expected_model = next(
            (d["selected_model"] for d in completed_decisions if d.get("tool_use_id") == tool_id),
            receipt.get("resolvedModel"),
        )
        assistant = model_replies(row.get("message", {}) for row in rows)
        # Non-Claude child transcripts can omit stop_reason even after a native handback.
        handed_back = content_text(receipt.get("content")).strip()
        matching_handback = (
            assistant
            and assistant[-1].get("stop_reason") is None
            and handed_back
            and content_text(assistant[-1].get("content")).strip() == handed_back
            and not any(
                block.get("type") == "tool_use"
                for block in content_blocks(assistant[-1].get("content"))
            )
        )
        if not completed_reply(assistant) and not matching_handback:
            return {**failure, "error": "Child has no completed non-empty assistant reply"}
        if any(
            not response_matches_model(message.get("model"), expected_model, task["candidates"])
            for message in assistant
        ):
            return {
                **failure,
                "error": "Child response does not match the selected model",
            }
        child_models.append(expected_model)
    return {
        "status": "passed",
        "parentModels": sorted(models),
        "childModels": child_models,
        "routingDecisions": completed_decisions,
        "incompleteDelegations": sorted(incomplete),
    }


def read_records(path):
    records = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            records.append(row)
    return records


def transcript_checkpoint(path):
    for row in reversed(read_records(path)):
        checkpoint = row.get("uuid")
        if isinstance(checkpoint, str) and checkpoint.strip():
            return checkpoint
    raise RuntimeError("Native transcript has no valid UUID checkpoint")


def mtime_is_current(modified, started):
    # Filesystem mtimes can trail the wall clock by a few ms; the prompt nonce rejects stale files.
    return modified >= started - MTIME_SLACK_S


def inspect_sessions(root, task):
    started = datetime.fromisoformat(task["startedAfter"]).timestamp()
    if task.get("expectedModel") and not task.get("candidates"):
        profile = root.parent / "configLibrary" / f"{PROFILE_ID}.json"
        try:
            inventory = json.loads(profile.read_text(encoding="utf-8-sig"))["inferenceModels"]
            candidates = [entry["name"] for entry in inventory]
            if not candidates or any(not isinstance(name, str) or not name for name in candidates):
                raise ValueError("invalid model inventory")
        except (OSError, ValueError, TypeError, KeyError):
            return {
                "status": "failed",
                "error": "UG Desktop model inventory is missing or unreadable",
            }
        task = {**task, "candidates": candidates}
    paths = []
    for path in root.glob("**/projects/session/*.jsonl"):
        try:
            modified = path.stat().st_mtime
        except FileNotFoundError:
            continue
        if mtime_is_current(modified, started):
            paths.append((modified, path))
    pending = {"status": "pending"}
    for _, path in sorted(paths, reverse=True):
        try:
            records = read_records(path)
        except FileNotFoundError:
            continue
        if task.get("sessionId") and path.stem != task["sessionId"]:
            continue
        if anchor := task.get("afterParentUuid"):
            index = next((i for i, row in enumerate(records) if row.get("uuid") == anchor), None)
            if index is None:
                return {
                    "status": "failed",
                    "error": "Follow-up transcript checkpoint is missing",
                    "transcript": str(path),
                }
            records = records[index + 1 :]
        children = {}
        child_paths = []
        if matches_task_prompt(records, task):
            for child_path in (path.parent / path.stem).glob("subagents/*.jsonl"):
                try:
                    child = read_records(child_path)
                except FileNotFoundError:
                    continue
                for row in child:
                    if row.get("agentId"):
                        children[row["agentId"]] = child
                        child_paths.append(str(child_path))
                        break
        if task["capability"] == "routing" and matches_task_prompt(records, task):
            log = Path(task["routerLogDirectory"]) / f"cowork-{path.stem}.jsonl"
            history = read_records(log) if log.exists() else []
            history = history[task.get("routingHistoryOffset", 0) :]
            decisions = [row for row in history if row.get("type") == "decision"]
            result = evaluate_routing(records, children, decisions, task)
            result["childTranscripts"] = child_paths
            result["routingHistory"] = history
        else:
            result = evaluate(records, task, children)
            if child_paths:
                result["childTranscripts"] = child_paths
        if result["status"] != "pending":
            return {
                **result,
                "workComplete": task_work_complete(records, task),
                "transcript": str(path),
            }
        if "transcript" not in pending and matches_task_prompt(records, task):
            pending = {**result, "transcript": str(path)}
    return pending


_DESKTOP_LOG_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) \[(\w+)\] (.*)$")
_INFERENCE = re.compile(r"(?i)(?:\binference\b|/v1/messages\b)")
_REQUEST = re.compile(r"(?i)\b(?:request|request_start|sending|sent)\b")
_RESPONSE = re.compile(r"(?i)\b(?:response|response_start|received)\b")
_NO_RESPONSE = re.compile(r"(?i)\b(?:no|without)\s+response\b")
_INFERENCE_ERROR = re.compile(r"(?i)\b(?:error|failed|failure|timeout)\b")
_HTTP_STATUS = re.compile(r"(?i)\b(?:HTTP|status(?:_code)?)\s*[=: ]\s*([45]\d\d)\b")
_LOG_COMPONENTS = ("process-memory", "EventLogging", "VM:start", "VM:proxy", "custom-3p")
_TRANSPORT_ERROR = re.compile(
    r"(?i)(?:\b(?:http|transport|network|connection|socket|tls|timeout)\b.*"
    r"\b(?:error|failed|failure|timeout|reset|refused)\b|"
    r"\b(?:error|failed|failure|timeout|reset|refused)\b.*"
    r"\b(?:http|transport|network|connection|socket|tls)\b|"
    r"\b(?:HTTP|status(?:_code)?)\s*[=: ]\s*[45]\d\d\b)"
)


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    # Desktop log timestamps are local to the runner; session timestamps are UTC.
    return parsed.astimezone(UTC)


def summarize_progress(records, logs_dir, started_after, ended_at, tail_lines=40):
    """Summarize observed signals, without copying transcript or arbitrary log content."""
    start = _timestamp(started_after)
    end = _timestamp(ended_at)
    if start is None or end is None:
        raise ValueError("Invalid progress window")
    tool_times = []
    assistant_times = []
    for row in records:
        timestamp = _timestamp(row.get("timestamp"))
        message = row.get("message")
        if timestamp is None or not start <= timestamp <= end or not isinstance(message, dict):
            continue
        if any(
            block.get("type") == "tool_result" for block in content_blocks(message.get("content"))
        ):
            tool_times.append(timestamp)
        if message.get("role") == "assistant":
            assistant_times.append(timestamp)
    last_tool = max(tool_times, default=None)
    after_tool_assistant = min(
        (t for t in assistant_times if last_tool and t > last_tool), default=None
    )
    events = []
    requests = []
    responses = []
    errors = []
    log_paths = sorted(logs_dir.glob("*-logs-*.log")) if logs_dir else []
    for path in log_paths:
        try:
            lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            match = _DESKTOP_LOG_LINE.match(line)
            if not match:
                continue
            timestamp = _timestamp(match[1])
            if timestamp is None or not start <= timestamp <= end:
                continue
            message = match[3]
            inference = bool(_INFERENCE.search(message))
            response = (
                inference and bool(_RESPONSE.search(message)) and not _NO_RESPONSE.search(message)
            )
            transport_error = bool(_TRANSPORT_ERROR.search(message))
            inference_error = inference and bool(_INFERENCE_ERROR.search(message))
            error = transport_error or inference_error
            request = inference and bool(_REQUEST.search(message)) and not response and not error
            if request:
                requests.append(timestamp)
            if response:
                responses.append(timestamp)
            status = _HTTP_STATUS.search(message)
            if error and last_tool and timestamp >= last_tool.replace(microsecond=0):
                errors.append(
                    (
                        timestamp,
                        status.group(1) if status else None,
                        inference_error,
                        transport_error,
                    )
                )
            # Retain only controlled labels; Desktop logs can contain prompts, credentials,
            # or model thinking in arbitrary messages even after ordinary token redaction.
            labels = [
                name
                for name, present in (
                    ("inference request", request),
                    ("inference response", response),
                    ("inference error", inference_error),
                    ("HTTP/transport error", transport_error),
                )
                if present
            ]
            component = next((name for name in _LOG_COMPONENTS if f"[{name}]" in message), None)
            if component:
                labels.insert(0, f"[{component}]")
            if status:
                labels.append(f"HTTP status {status.group(1)}")
            level = (
                match[2].lower()
                if match[2].lower() in {"info", "warn", "error", "debug"}
                else "other"
            )
            text = f"{match[1]} [{level}] " + ", ".join([*labels, "[message redacted]"])
            if not last_tool or timestamp >= last_tool.replace(microsecond=0):
                events.append((timestamp, path.name, text))
    events.sort()

    def stamp(t):
        return t.isoformat().replace("+00:00", "Z") if t else None

    request_after_tool = bool(last_tool and any(t > last_tool for t in requests))
    if last_tool and not request_after_tool and last_tool.replace(microsecond=0) in requests:
        # Whole-second log timestamps cannot order events within the tool result's second.
        request_after_tool = None
    return {
        "lastToolResultAt": stamp(last_tool),
        "assistantOutputAfterToolAt": stamp(after_tool_assistant),
        "lastInferenceRequestAt": stamp(max(requests, default=None)),
        "lastInferenceResponseAt": stamp(max(responses, default=None)),
        "inferenceRequestObservedAfterTool": request_after_tool,
        "inferenceOrTransportErrorsAfterTool": [
            {
                "timestamp": stamp(t),
                "httpStatus": status,
                "inference": inference_error,
                "transport": transport_error,
            }
            for t, status, inference_error, transport_error in sorted(
                errors, key=lambda item: item[0]
            )[-tail_lines:]
        ],
        "desktopLogFiles": len(log_paths),
        "desktopLogTail": [f"{name}: {text}" for _, name, text in events[-tail_lines:]],
        "limitations": (
            "Log signals are not session-correlated; absence does not prove no request was sent. "
            "Log timestamps have one-second precision; same-second events may precede the tool result."
        ),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--sessions-root", type=Path, required=True)
    parser.add_argument("--progress", action="store_true")
    parser.add_argument("--transcript", type=Path)
    parser.add_argument("--logs-dir", type=Path)
    parser.add_argument("--ended-at")
    args = parser.parse_args()
    task = json.loads(args.task.read_text(encoding="utf-8-sig"))
    if args.progress:
        records = read_records(args.transcript) if args.transcript else []
        print(
            json.dumps(
                summarize_progress(records, args.logs_dir, task["startedAfter"], args.ended_at)
            )
        )
    else:
        print(json.dumps(inspect_sessions(args.sessions_root, task)))
