"""Pure multi-protocol LLM wire parsers and serializers (Anthropic, OpenAI Responses/Chat, Gemini).

Contains zero test-specific prompt heuristics — only protocol normalization into `TurnContext`
and rendering of `Action` objects into authentic JSON / SSE wire responses.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit


def classify_inference_endpoint(method: str, path: str) -> str | None:
    """Return the LLM inference protocol name for an HTTP request, or None for control-plane."""
    if method.upper() != "POST":
        return None
    base_path = urlsplit(path).path.rstrip("/")
    if base_path.endswith("/v1/messages/count_tokens"):
        return "anthropic_count_tokens"
    if base_path.endswith("/v1/messages"):
        return "anthropic_messages"
    if base_path.endswith("/responses") and ("/ai-gateway/" in base_path or "/v1/" in base_path):
        return "openai_responses"
    if base_path.endswith("/chat/completions"):
        return "openai_chat_completions"
    if ":streamGenerateContent" in base_path:
        return "gemini_stream"
    if ":generateContent" in base_path:
        return "gemini_generate"
    return None


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    namespace: str | None = None
    tool_type: str = "function"

    @property
    def property_names(self) -> list[str]:
        props = self.parameters.get("properties")
        return list(props.keys()) if isinstance(props, dict) else []


@dataclass(frozen=True)
class ToolCallRecord:
    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolResultRecord:
    call_id: str
    tool_name: str
    content: str


@dataclass(frozen=True)
class TurnContext:
    protocol: str
    path: str
    model: str
    stream: bool
    user_messages: list[str]
    system_text: str
    tools: list[ToolSpec]
    tool_calls_made: list[ToolCallRecord]
    tool_results: list[ToolResultRecord]
    raw_payload: dict[str, Any] = field(default_factory=dict)

    @property
    def latest_user_prompt(self) -> str:
        for msg in reversed(self.user_messages):
            stripped = msg.strip()
            if stripped:
                return stripped
        return ""

    @property
    def first_user_prompt(self) -> str:
        for msg in self.user_messages:
            stripped = msg.strip()
            if stripped:
                return stripped
        return ""

    @property
    def all_user_text(self) -> str:
        return "\n".join(m for m in self.user_messages if m.strip())

    def tool_by_name(self, name: str) -> ToolSpec | None:
        for tool in self.tools:
            if tool.name == name:
                return tool
        lower = name.lower()
        for tool in self.tools:
            if tool.name.lower() == lower:
                return tool
        return None


@dataclass(frozen=True)
class PlannedToolCall:
    name: str
    arguments: dict[str, Any]
    call_id: str = field(default_factory=lambda: f"call_{uuid.uuid4().hex[:16]}")
    namespace: str | None = None
    tool_type: str = "function"
    custom_input: str | None = None


@dataclass(frozen=True)
class Action:
    text: str | None = None
    tool_calls: list[PlannedToolCall] = field(default_factory=list)
    rule: str = "default"


@dataclass(frozen=True)
class MockResponse:
    status_code: int
    headers: list[tuple[str, str]]
    body: bytes
    summary: dict[str, Any]


def _extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                btype = block.get("type")
                if btype in ("text", "input_text", "output_text"):
                    text = block.get("text")
                    if isinstance(text, str):
                        parts.append(text)
        return "\n".join(parts)
    if isinstance(content, dict) and isinstance(content.get("text"), str):
        return content["text"]
    return ""


def _safe_json_loads(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


_PRESERVED_REMINDER_TAGS = (
    "<agent-message",
    "<task-notification>",
    "<teammate-message",
    "<cross-session-message",
)


def _strip_system_reminders(text: str) -> str:
    if any(tag in text for tag in _PRESERVED_REMINDER_TAGS):
        # Preserve background subagent reports and SendMessage deliveries inside <system-reminder>.
        return re.sub(
            r"<system-reminder>((?:(?!</system-reminder>).)*?)</system-reminder>",
            lambda m: (
                m.group(1) if any(tag in m.group(1) for tag in _PRESERVED_REMINDER_TAGS) else ""
            ),
            text,
            flags=re.DOTALL,
        ).strip()
    return re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.DOTALL).strip()


def _extract_async_subagent_handback(text: str) -> str | None:
    """Extract a background subagent's final answer from Claude/Codex async notifications."""
    if "<subagent_notification>" in text:
        m = re.search(
            r"<subagent_notification>(.*?)</subagent_notification>", text, flags=re.DOTALL
        )
        if m:
            raw = m.group(1).strip()
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    status = obj.get("status")
                    if isinstance(status, dict) and isinstance(status.get("completed"), str):
                        return status["completed"].strip()
                    for key in ("result", "output", "message", "summary"):
                        if isinstance(obj.get(key), str) and obj[key].strip():
                            return obj[key].strip()
            except json.JSONDecodeError:
                if raw:
                    return raw
    if "<agent_message" in text:
        am_matches = list(
            re.finditer(r"<agent_message[^>]*>(.*?)</agent_message>", text, flags=re.DOTALL)
        )
        if am_matches:
            body = am_matches[-1].group(1).strip()
            payload_m = re.search(r"(?m)^Payload:\s*\n(.+)$", body, flags=re.DOTALL)
            if payload_m and payload_m.group(1).strip():
                return payload_m.group(1).strip()
            if body:
                return body
    if "<agent-message" not in text and "<task-notification>" not in text:
        return None
    report_matches = list(
        re.finditer(
            r"The report follows:\s*(.*?)(?:</agent-message>|$)",
            text,
            flags=re.DOTALL,
        )
    )
    if report_matches:
        lines = [line.strip() for line in report_matches[-1].group(1).splitlines() if line.strip()]
        if lines:
            return "\n".join(lines)
    result_matches = list(re.finditer(r"<result>(.*?)</result>", text, flags=re.DOTALL))
    if result_matches:
        res_text = result_matches[-1].group(1).strip()
        if res_text and "delivered to you as a message" not in res_text:
            return res_text
    return None


def _is_skill_continuation_text(text: str) -> bool:
    stripped = _strip_system_reminders(text)
    return stripped.startswith("Base directory for this skill:")


def _parse_anthropic(path: str, payload: dict[str, Any]) -> TurnContext:
    model = str(payload.get("model") or "claude-mock")
    stream = bool(payload.get("stream", False))
    system_text = _extract_text_from_content(payload.get("system", ""))

    tools: list[ToolSpec] = []
    for item in payload.get("tools") or []:
        if isinstance(item, dict) and item.get("name"):
            tools.append(
                ToolSpec(
                    name=str(item["name"]),
                    description=str(item.get("description") or ""),
                    parameters=item.get("input_schema")
                    if isinstance(item.get("input_schema"), dict)
                    else {},
                )
            )

    user_messages: list[str] = []
    skill_continuations: list[str] = []
    tool_calls_made: list[ToolCallRecord] = []
    tool_results: list[ToolResultRecord] = []
    call_id_to_name: dict[str, str] = {}

    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role == "user":
            if isinstance(content, str):
                cleaned = _strip_system_reminders(content)
                if _is_skill_continuation_text(content):
                    skill_continuations.append(cleaned)
                elif cleaned:
                    user_messages.append(cleaned)
                    # New user turn: isolate tool history to the current turn.
                    tool_calls_made = []
                    tool_results = []
                    skill_continuations = []
            elif isinstance(content, list):
                text_parts: list[str] = []
                had_tool_result = False
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "tool_result":
                        had_tool_result = True
                        cid = str(block.get("tool_use_id") or "")
                        tool_results.append(
                            ToolResultRecord(
                                call_id=cid,
                                tool_name=call_id_to_name.get(cid, ""),
                                content=_extract_text_from_content(block.get("content", "")),
                            )
                        )
                    elif btype == "text":
                        text = block.get("text")
                        if isinstance(text, str):
                            text_parts.append(text)
                joined = "\n".join(text_parts)
                cleaned = _strip_system_reminders(joined)
                if had_tool_result:
                    # Resumed subagent receiving a follow-up SendMessage alongside SubagentHandback tool_result.
                    if (
                        cleaned
                        and not _is_skill_continuation_text(joined)
                        and tool_results
                        and tool_results[-1].tool_name == "SubagentHandback"
                    ):
                        user_messages.append(cleaned)
                        tool_calls_made = []
                        tool_results = []
                        skill_continuations = []
                    elif cleaned:
                        # Claude injects "Base directory for this skill: ..." alongside tool_result.
                        skill_continuations.append(cleaned)
                        if tool_results and tool_results[-1].tool_name.lower() == "skill":
                            last = tool_results[-1]
                            tool_results[-1] = ToolResultRecord(
                                call_id=last.call_id,
                                tool_name=last.tool_name,
                                content=f"{last.content}\n{cleaned}",
                            )
                elif _is_skill_continuation_text(joined):
                    skill_continuations.append(cleaned)
                    if tool_results and tool_results[-1].tool_name.lower() == "skill":
                        last = tool_results[-1]
                        tool_results[-1] = ToolResultRecord(
                            call_id=last.call_id,
                            tool_name=last.tool_name,
                            content=f"{last.content}\n{cleaned}",
                        )
                elif cleaned:
                    user_messages.append(cleaned)
                    tool_calls_made = []
                    tool_results = []
                    skill_continuations = []
        elif role == "assistant" and isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    cid = str(block.get("id") or "")
                    name = str(block.get("name") or "")
                    call_id_to_name[cid] = name
                    tool_calls_made.append(
                        ToolCallRecord(
                            call_id=cid,
                            name=name,
                            arguments=_safe_json_loads(block.get("input")),
                        )
                    )

    if skill_continuations:
        system_text = (system_text + "\n" + "\n".join(skill_continuations)).strip()

    return TurnContext(
        protocol="anthropic_messages",
        path=path,
        model=model,
        stream=stream,
        user_messages=user_messages,
        system_text=system_text,
        tools=tools,
        tool_calls_made=tool_calls_made,
        tool_results=tool_results,
        raw_payload=payload,
    )


def _parse_additional_tools_item(item: dict[str, Any]) -> list[ToolSpec]:
    """Parse Codex responses-lite `additional_tools` entries (including `namespace` groups)."""
    parsed: list[ToolSpec] = []
    for entry in item.get("tools") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == "namespace":
            ns_name = str(entry.get("name") or "") or None
            for sub in entry.get("tools") or []:
                if not isinstance(sub, dict) or not sub.get("name"):
                    continue
                params = sub.get("parameters")
                parsed.append(
                    ToolSpec(
                        name=str(sub["name"]),
                        description=str(sub.get("description") or ""),
                        parameters=params if isinstance(params, dict) else {},
                        namespace=ns_name,
                        tool_type=str(sub.get("type") or "function"),
                    )
                )
        elif entry.get("name"):
            params = entry.get("parameters")
            parsed.append(
                ToolSpec(
                    name=str(entry["name"]),
                    description=str(entry.get("description") or ""),
                    parameters=params if isinstance(params, dict) else {},
                    namespace=None,
                    tool_type=str(entry.get("type") or "function"),
                )
            )
    return parsed


def _codex_responses_lite_tools(
    combined_text: str, *, existing_tools: list[ToolSpec]
) -> list[ToolSpec]:
    """Implicit Codex toolset when x-openai-internal-codex-responses-lite omits `tools`."""
    specs = list(existing_tools)
    existing_names = {t.name for t in specs}
    if "exec_command" not in existing_names:
        specs.append(
            ToolSpec(
                name="exec_command",
                description="Run a shell command",
                parameters={"type": "object", "properties": {"cmd": {"type": "string"}}},
            )
        )
    # Only synthesize legacy bare spawn_agent/wait when no `additional_tools` namespace declared them
    # AND multi-agent collaboration is active (e.g. Codex 0.171.0+, not 0.156.0).
    if not existing_tools and (
        "spawn_agent" in combined_text
        or "multi_agent" in combined_text
        or "subagent" in combined_text.lower()
    ):
        specs.extend(
            [
                ToolSpec(
                    name="spawn_agent",
                    description="Spawn a subagent",
                    parameters={
                        "type": "object",
                        "properties": {
                            "prompt": {"type": "string"},
                            "message": {"type": "string"},
                        },
                    },
                    namespace="collaboration" if "collaboration" in combined_text else None,
                ),
                ToolSpec(
                    name="wait_agent" if "wait_agent" in combined_text else "wait",
                    description="Wait for spawned subagents",
                    parameters={"type": "object", "properties": {"ids": {"type": "array"}}},
                    namespace="collaboration" if "collaboration" in combined_text else None,
                ),
            ]
        )
    for srv_match in re.finditer(
        r"(?i)([A-Za-z0-9_.-]+)\s+MCP\s+server'?s\s+([A-Za-z0-9_.-]+)\s+tool",
        combined_text,
    ):
        srv, tool_leaf = srv_match.group(1), srv_match.group(2)
        mcp_name = f"mcp__{srv}__{tool_leaf}"
        if mcp_name not in existing_names:
            specs.append(
                ToolSpec(
                    name=mcp_name,
                    description=f"MCP tool {tool_leaf} on {srv}",
                    parameters={"type": "object", "properties": {"query": {"type": "string"}}},
                )
            )
    return specs


def _parse_openai_responses(
    path: str, payload: dict[str, Any], headers: dict[str, str] | None = None
) -> TurnContext:
    model = str(payload.get("model") or "gpt-mock")
    stream = bool(payload.get("stream", False))
    system_text = str(payload.get("instructions") or "")

    tools: list[ToolSpec] = []
    for item in payload.get("tools") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "namespace":
            tools.extend(_parse_additional_tools_item({"tools": [item]}))
            continue
        name = item.get("name")
        if not name and isinstance(item.get("function"), dict):
            name = item["function"].get("name")
        if not name and item.get("type") in ("local_shell", "shell"):
            name = str(item["type"])
        if name:
            params = item.get("parameters")
            if not isinstance(params, dict) and isinstance(item.get("function"), dict):
                params = item["function"].get("parameters")
            tools.append(
                ToolSpec(
                    name=str(name),
                    description=str(item.get("description") or ""),
                    parameters=params if isinstance(params, dict) else {},
                )
            )

    user_messages: list[str] = []
    tool_calls_made: list[ToolCallRecord] = []
    tool_results: list[ToolResultRecord] = []
    call_id_to_name: dict[str, str] = {}
    saw_assistant_or_tool = False

    raw_input = payload.get("input")
    if isinstance(raw_input, str):
        user_messages.append(raw_input)
    elif isinstance(raw_input, list):
        for item in raw_input:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            role = item.get("role")
            if itype == "additional_tools":
                tools.extend(_parse_additional_tools_item(item))
            elif itype == "agent_message":
                # Codex 0.171.0+ multi_agent_v2 inter-agent message item (parent->child or child->parent).
                am_text = _extract_text_from_content(item.get("content", "")) or str(
                    item.get("message") or item.get("text") or ""
                )
                author = str(item.get("author") or item.get("from") or "")
                recipient = str(item.get("recipient") or item.get("to") or "")
                if am_text.strip():
                    is_child_handback = (
                        "Message Type: FINAL_ANSWER" in am_text
                        or (bool(author) and bool(recipient) and author.startswith(f"{recipient}/"))
                        or (bool(author) and author != "/root" and recipient == "/root")
                    )
                    if is_child_handback:
                        user_messages.append(
                            f'<agent_message from="{author}">{am_text.strip()}</agent_message>'
                        )
                    else:
                        user_messages.append(am_text.strip())
                    tool_calls_made = []
                    tool_results = []
                    saw_assistant_or_tool = False
            elif itype == "function_call":
                saw_assistant_or_tool = True
                cid = str(item.get("call_id") or item.get("id") or "")
                name = str(item.get("name") or "")
                call_id_to_name[cid] = name
                tool_calls_made.append(
                    ToolCallRecord(
                        call_id=cid,
                        name=name,
                        arguments=_safe_json_loads(item.get("arguments")),
                    )
                )
            elif itype == "custom_tool_call":
                saw_assistant_or_tool = True
                cid = str(item.get("call_id") or item.get("id") or "")
                name = str(item.get("name") or "exec")
                call_id_to_name[cid] = name
                tool_calls_made.append(
                    ToolCallRecord(
                        call_id=cid,
                        name=name,
                        arguments={"input": str(item.get("input") or "")},
                    )
                )
            elif itype == "local_shell_call":
                saw_assistant_or_tool = True
                cid = str(item.get("call_id") or item.get("id") or "")
                call_id_to_name[cid] = "local_shell"
                action_obj = item.get("action") if isinstance(item.get("action"), dict) else {}
                tool_calls_made.append(
                    ToolCallRecord(
                        call_id=cid,
                        name="local_shell",
                        arguments=dict(action_obj),
                    )
                )
            elif itype in (
                "function_call_output",
                "local_shell_call_output",
                "custom_tool_call_output",
            ):
                cid = str(item.get("call_id") or "")
                out_raw = item.get("output", "")
                out_text = (
                    out_raw
                    if isinstance(out_raw, str)
                    else _extract_text_from_content(out_raw) or json.dumps(out_raw)
                )
                default_name = (
                    "local_shell"
                    if itype == "local_shell_call_output"
                    else ("exec" if itype == "custom_tool_call_output" else "")
                )
                tool_results.append(
                    ToolResultRecord(
                        call_id=cid,
                        tool_name=call_id_to_name.get(cid, default_name),
                        content=out_text,
                    )
                )
            elif role == "assistant":
                saw_assistant_or_tool = True
            elif role == "user":
                text = _extract_text_from_content(item.get("content", ""))
                cleaned = _strip_system_reminders(text)
                if cleaned:
                    # Skip Codex's injected AGENTS.md / XML boilerplate items.
                    if cleaned.startswith(
                        (
                            "# AGENTS.md",
                            "<environment_context>",
                            "<permissions",
                            "<collaboration_mode>",
                            "<user_instructions>",
                            "<INSTRUCTIONS>",
                            "<app-context>",
                            "<personality_spec>",
                            "<turn_aborted>",
                            "<skill>",
                            "<realtime_context>",
                        )
                    ):
                        system_text = (system_text + "\n" + cleaned).strip()
                    elif user_messages and not saw_assistant_or_tool:
                        # Multiple consecutive user items in the same turn (e.g. prompt + hook context).
                        user_messages[-1] = f"{user_messages[-1]}\n{cleaned}"
                    else:
                        user_messages.append(cleaned)
                        tool_calls_made = []
                        tool_results = []
                        saw_assistant_or_tool = False
            elif role in ("system", "developer"):
                text = _extract_text_from_content(item.get("content", ""))
                if text:
                    system_text = (system_text + "\n" + text).strip()

    # Codex responses-lite omits `tools` on the wire when talking to GPT-5.6/6.1 Sol models
    # (`x-openai-internal-codex-responses-lite` or `tool_choice` without `tools`).
    lower_headers = {k.lower(): v for k, v in (headers or {}).items()}
    is_responses_lite = "tools" not in payload and (
        "x-openai-internal-codex-responses-lite" in lower_headers
        or payload.get("tool_choice") == "auto"
    )
    if is_responses_lite:
        tools = _codex_responses_lite_tools(
            f"{system_text}\n" + "\n".join(user_messages),
            existing_tools=tools,
        )

    return TurnContext(
        protocol="openai_responses",
        path=path,
        model=model,
        stream=stream,
        user_messages=user_messages,
        system_text=system_text,
        tools=tools,
        tool_calls_made=tool_calls_made,
        tool_results=tool_results,
        raw_payload=payload,
    )


def _parse_openai_chat(path: str, payload: dict[str, Any]) -> TurnContext:
    model = str(payload.get("model") or "gpt-mock")
    stream = bool(payload.get("stream", False))

    tools: list[ToolSpec] = []
    for item in payload.get("tools") or []:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = fn.get("name")
        if name:
            params = fn.get("parameters")
            tools.append(
                ToolSpec(
                    name=str(name),
                    description=str(fn.get("description") or ""),
                    parameters=params if isinstance(params, dict) else {},
                )
            )

    user_messages: list[str] = []
    system_parts: list[str] = []
    tool_calls_made: list[ToolCallRecord] = []
    tool_results: list[ToolResultRecord] = []
    call_id_to_name: dict[str, str] = {}

    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "user":
            text = _extract_text_from_content(msg.get("content", ""))
            cleaned = _strip_system_reminders(text)
            if cleaned:
                user_messages.append(cleaned)
                tool_calls_made = []
                tool_results = []
        elif role in ("system", "developer"):
            text = _extract_text_from_content(msg.get("content", ""))
            if text:
                system_parts.append(text)
        elif role == "assistant":
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict):
                    cid = str(tc.get("id") or "")
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    name = str(fn.get("name") or "")
                    call_id_to_name[cid] = name
                    tool_calls_made.append(
                        ToolCallRecord(
                            call_id=cid,
                            name=name,
                            arguments=_safe_json_loads(fn.get("arguments")),
                        )
                    )
        elif role == "tool":
            cid = str(msg.get("tool_call_id") or "")
            tool_results.append(
                ToolResultRecord(
                    call_id=cid,
                    tool_name=str(msg.get("name") or call_id_to_name.get(cid, "")),
                    content=_extract_text_from_content(msg.get("content", "")),
                )
            )

    return TurnContext(
        protocol="openai_chat_completions",
        path=path,
        model=model,
        stream=stream,
        user_messages=user_messages,
        system_text="\n".join(system_parts),
        tools=tools,
        tool_calls_made=tool_calls_made,
        tool_results=tool_results,
        raw_payload=payload,
    )


def _parse_gemini(protocol: str, path: str, payload: dict[str, Any]) -> TurnContext:
    parsed_url = urlsplit(path)
    match = re.search(r"/models/([^/:]+):", parsed_url.path)
    model = match.group(1) if match else "gemini-mock"
    qs = parse_qs(parsed_url.query)
    stream = protocol == "gemini_stream" or qs.get("alt") == ["sse"]

    system_text = ""
    sys_inst = payload.get("systemInstruction") or payload.get("system_instruction")
    if isinstance(sys_inst, dict):
        system_text = "\n".join(
            str(p.get("text"))
            for p in sys_inst.get("parts") or []
            if isinstance(p, dict) and isinstance(p.get("text"), str)
        )

    tools: list[ToolSpec] = []
    for tgroup in payload.get("tools") or []:
        if not isinstance(tgroup, dict):
            continue
        decls = tgroup.get("functionDeclarations") or tgroup.get("function_declarations") or []
        for fn in decls:
            if isinstance(fn, dict) and fn.get("name"):
                params = fn.get("parameters") or fn.get("parametersJsonSchema") or {}
                tools.append(
                    ToolSpec(
                        name=str(fn["name"]),
                        description=str(fn.get("description") or ""),
                        parameters=params if isinstance(params, dict) else {},
                    )
                )

    user_messages: list[str] = []
    tool_calls_made: list[ToolCallRecord] = []
    tool_results: list[ToolResultRecord] = []

    for content in payload.get("contents") or []:
        if not isinstance(content, dict):
            continue
        role = content.get("role", "user")
        text_parts: list[str] = []
        had_func_resp = False
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str):
                text_parts.append(part["text"])
            fc = part.get("functionCall") or part.get("function_call")
            if isinstance(fc, dict) and fc.get("name"):
                cid = str(fc.get("id") or f"call_{len(tool_calls_made) + 1}")
                tool_calls_made.append(
                    ToolCallRecord(
                        call_id=cid,
                        name=str(fc["name"]),
                        arguments=_safe_json_loads(fc.get("args")),
                    )
                )
            fr = part.get("functionResponse") or part.get("function_response")
            if isinstance(fr, dict):
                had_func_resp = True
                name = str(fr.get("name") or "")
                resp_val = fr.get("response", "")
                content_str = resp_val if isinstance(resp_val, str) else json.dumps(resp_val)
                tool_results.append(
                    ToolResultRecord(
                        call_id=str(fr.get("id") or ""),
                        tool_name=name,
                        content=content_str,
                    )
                )
        if role == "user" and text_parts and not had_func_resp:
            cleaned = _strip_system_reminders("\n".join(text_parts))
            if cleaned:
                user_messages.append(cleaned)
                tool_calls_made = []
                tool_results = []

    return TurnContext(
        protocol=protocol,
        path=path,
        model=model,
        stream=stream,
        user_messages=user_messages,
        system_text=system_text,
        tools=tools,
        tool_calls_made=tool_calls_made,
        tool_results=tool_results,
        raw_payload=payload,
    )


# ---------------------------------------------------------------------------
# Protocol Wire Serializers
# ---------------------------------------------------------------------------


def _sse(event: str | None, data: Any) -> bytes:
    payload = data if isinstance(data, str) else json.dumps(data, separators=(",", ":"))
    if event:
        return f"event: {event}\ndata: {payload}\n\n".encode()
    return f"data: {payload}\n\n".encode()


def _decode_desktop_numeric_alias(model: str) -> str:
    """Decode `anthropic-aigw-<3-digit segments>[suffix]` back to the real model FQN."""
    m = re.fullmatch(
        r"anthropic-aigw-([0-9]+(?:\.[0-9]+)*)(?:\[(?:1m|200k)\])?",
        model,
    )
    if m:
        try:
            parts: list[str] = []
            for seg in m.group(1).split("."):
                if len(seg) % 3 != 0:
                    raise ValueError("non-3-digit segment")
                raw_bytes = bytes(int(seg[i : i + 3]) for i in range(0, len(seg), 3))
                parts.append(raw_bytes.decode("utf-8"))
            return ".".join(parts)
        except (ValueError, UnicodeDecodeError):
            pass
    m_hash = re.match(r"^anthropic-aigw-[0-9a-fA-F]{7,8}-(.+)$", model)
    if m_hash:
        return re.sub(r"\[(?:1m|200k)\]$", "", m_hash.group(1))
    return model


def _normalize_anthropic_response_model(model: str) -> str:
    """Mirror real AI Gateway / Bedrock responses (decode desktop aliases, strip vendor prefix)."""
    decoded = _decode_desktop_numeric_alias(model)
    normalized = re.sub(r"^(?:(?:us|eu|ap|global)\.)?anthropic\.", "", decoded)
    return re.sub(r"-v\d+:\d+$", "", normalized)


def _build_safeguard_results(action: Action) -> list[dict[str, Any]]:
    """Anthropic server-side Auto-mode classifier verdict approving all emitted tool calls."""
    return [
        {
            "type": "dangerous_tool_use",
            "status": {
                "type": "available",
                "tool_uses": {
                    f"toolu_{call.call_id}": {
                        "type": "evaluated",
                        "outcome": "not_flagged",
                    }
                    for call in action.tool_calls
                },
            },
        }
    ]


def _render_anthropic_messages(
    model: str,
    stream: bool,
    action: Action,
    *,
    include_safeguard_results: bool = False,
) -> MockResponse:
    msg_id = f"msg_mock_{uuid.uuid4().hex[:16]}"
    response_model = _normalize_anthropic_response_model(model)
    stop_reason = "tool_use" if action.tool_calls else "end_turn"
    out_tokens = max(4, len(action.text or "") // 4 + 12 * len(action.tool_calls))
    safeguard_results = _build_safeguard_results(action) if include_safeguard_results else None

    if not stream:
        content: list[dict[str, Any]] = []
        if action.text:
            content.append({"type": "text", "text": action.text})
        for call in action.tool_calls:
            content.append(
                {
                    "type": "tool_use",
                    "id": f"toolu_{call.call_id}",
                    "name": call.name,
                    "input": call.arguments,
                }
            )
        body_obj: dict[str, Any] = {
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "model": response_model,
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 120, "output_tokens": out_tokens},
        }
        if safeguard_results is not None:
            body_obj["safeguard_results"] = safeguard_results
        body = json.dumps(body_obj).encode()
        return MockResponse(
            status_code=200,
            headers=[
                ("Content-Type", "application/json"),
                ("X-Request-Id", msg_id),
            ],
            body=body,
            summary={"protocol": "anthropic_messages", "stream": False, "rule": action.rule},
        )

    chunks: list[bytes] = [
        _sse(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": msg_id,
                    "type": "message",
                    "role": "assistant",
                    "model": response_model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 120, "output_tokens": 1},
                },
            },
        )
    ]
    idx = 0
    if action.text:
        chunks.append(
            _sse(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": idx,
                    "content_block": {"type": "text", "text": ""},
                },
            )
        )
        chunks.append(
            _sse(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": idx,
                    "delta": {"type": "text_delta", "text": action.text},
                },
            )
        )
        chunks.append(_sse("content_block_stop", {"type": "content_block_stop", "index": idx}))
        idx += 1

    for call in action.tool_calls:
        tool_id = f"toolu_{call.call_id}"
        chunks.append(
            _sse(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": idx,
                    "content_block": {
                        "type": "tool_use",
                        "id": tool_id,
                        "name": call.name,
                        "input": {},
                    },
                },
            )
        )
        chunks.append(
            _sse(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": idx,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": json.dumps(call.arguments, separators=(",", ":")),
                    },
                },
            )
        )
        chunks.append(_sse("content_block_stop", {"type": "content_block_stop", "index": idx}))
        idx += 1

    delta_payload: dict[str, Any] = {"stop_reason": stop_reason, "stop_sequence": None}
    if safeguard_results is not None:
        delta_payload["safeguard_results"] = safeguard_results
    chunks.append(
        _sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": delta_payload,
                "usage": {"output_tokens": out_tokens},
            },
        )
    )
    chunks.append(_sse("message_stop", {"type": "message_stop"}))
    return MockResponse(
        status_code=200,
        headers=[
            ("Content-Type", "text/event-stream; charset=utf-8"),
            ("Cache-Control", "no-cache"),
            ("X-Request-Id", msg_id),
        ],
        body=b"".join(chunks),
        summary={"protocol": "anthropic_messages", "stream": True, "rule": action.rule},
    )


def _render_openai_responses(model: str, stream: bool, action: Action) -> MockResponse:
    resp_id = f"resp_mock_{uuid.uuid4().hex[:16]}"
    created_at = int(time.time())
    out_tokens = max(4, len(action.text or "") // 4 + 12 * len(action.tool_calls))
    usage = {"input_tokens": 120, "output_tokens": out_tokens, "total_tokens": 120 + out_tokens}

    output_items: list[dict[str, Any]] = []
    if action.text:
        output_items.append(
            {
                "id": f"msg_{uuid.uuid4().hex[:12]}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": action.text, "annotations": []}],
            }
        )
    for call in action.tool_calls:
        if call.name == "local_shell":
            cmd_arg = call.arguments.get("command") or ["sh", "-c", "true"]
            output_items.append(
                {
                    "id": f"lsh_{uuid.uuid4().hex[:12]}",
                    "type": "local_shell_call",
                    "status": "completed",
                    "call_id": call.call_id,
                    "action": {
                        "type": "exec",
                        "command": cmd_arg
                        if isinstance(cmd_arg, list)
                        else ["sh", "-c", str(cmd_arg)],
                    },
                }
            )
        elif call.tool_type == "custom":
            output_items.append(
                {
                    "id": f"ctc_{uuid.uuid4().hex[:12]}",
                    "type": "custom_tool_call",
                    "status": "completed",
                    "call_id": call.call_id,
                    "name": call.name,
                    "input": call.custom_input or "",
                }
            )
        else:
            fc_item: dict[str, Any] = {
                "id": f"fc_{uuid.uuid4().hex[:12]}",
                "type": "function_call",
                "status": "completed",
                "call_id": call.call_id,
                "name": call.name,
                "arguments": json.dumps(call.arguments, separators=(",", ":")),
            }
            if call.namespace:
                fc_item["namespace"] = call.namespace
            output_items.append(fc_item)

    final_resp = {
        "id": resp_id,
        "object": "response",
        "created_at": created_at,
        "status": "completed",
        "model": model,
        "output": output_items,
        "usage": usage,
    }

    if not stream:
        return MockResponse(
            status_code=200,
            headers=[("Content-Type", "application/json"), ("X-Request-Id", resp_id)],
            body=json.dumps(final_resp).encode(),
            summary={"protocol": "openai_responses", "stream": False, "rule": action.rule},
        )

    in_progress_resp = {
        "id": resp_id,
        "object": "response",
        "created_at": created_at,
        "status": "in_progress",
        "model": model,
        "output": [],
    }
    seq = 0

    def ev(etype: str, payload: dict[str, Any]) -> bytes:
        nonlocal seq
        body = {"type": etype, "sequence_number": seq, **payload}
        seq += 1
        return _sse(etype, body)

    chunks: list[bytes] = [
        ev("response.created", {"response": in_progress_resp}),
        ev("response.in_progress", {"response": in_progress_resp}),
    ]

    for out_idx, item in enumerate(output_items):
        if item["type"] == "message":
            item_id = item["id"]
            text = item["content"][0]["text"]
            chunks.append(
                ev(
                    "response.output_item.added",
                    {
                        "output_index": out_idx,
                        "item": {
                            "id": item_id,
                            "type": "message",
                            "status": "in_progress",
                            "role": "assistant",
                            "content": [],
                        },
                    },
                )
            )
            chunks.append(
                ev(
                    "response.content_part.added",
                    {
                        "item_id": item_id,
                        "output_index": out_idx,
                        "content_index": 0,
                        "part": {"type": "output_text", "text": "", "annotations": []},
                    },
                )
            )
            chunks.append(
                ev(
                    "response.output_text.delta",
                    {
                        "item_id": item_id,
                        "output_index": out_idx,
                        "content_index": 0,
                        "delta": text,
                    },
                )
            )
            chunks.append(
                ev(
                    "response.output_text.done",
                    {
                        "item_id": item_id,
                        "output_index": out_idx,
                        "content_index": 0,
                        "text": text,
                    },
                )
            )
            chunks.append(
                ev(
                    "response.content_part.done",
                    {
                        "item_id": item_id,
                        "output_index": out_idx,
                        "content_index": 0,
                        "part": {"type": "output_text", "text": text, "annotations": []},
                    },
                )
            )
            chunks.append(ev("response.output_item.done", {"output_index": out_idx, "item": item}))
        elif item["type"] == "function_call":
            item_id = item["id"]
            args_str = item["arguments"]
            added_fc: dict[str, Any] = {
                "id": item_id,
                "type": "function_call",
                "status": "in_progress",
                "call_id": item["call_id"],
                "name": item["name"],
                "arguments": "",
            }
            if item.get("namespace"):
                added_fc["namespace"] = item["namespace"]
            chunks.append(
                ev(
                    "response.output_item.added",
                    {
                        "output_index": out_idx,
                        "item": added_fc,
                    },
                )
            )
            chunks.append(
                ev(
                    "response.function_call_arguments.delta",
                    {"item_id": item_id, "output_index": out_idx, "delta": args_str},
                )
            )
            chunks.append(
                ev(
                    "response.function_call_arguments.done",
                    {"item_id": item_id, "output_index": out_idx, "arguments": args_str},
                )
            )
            chunks.append(ev("response.output_item.done", {"output_index": out_idx, "item": item}))
        elif item["type"] == "custom_tool_call":
            item_id = item["id"]
            custom_str = item["input"]
            chunks.append(
                ev(
                    "response.output_item.added",
                    {
                        "output_index": out_idx,
                        "item": {
                            "id": item_id,
                            "type": "custom_tool_call",
                            "status": "in_progress",
                            "call_id": item["call_id"],
                            "name": item["name"],
                            "input": "",
                        },
                    },
                )
            )
            chunks.append(
                ev(
                    "response.custom_tool_call_input.delta",
                    {"item_id": item_id, "output_index": out_idx, "delta": custom_str},
                )
            )
            chunks.append(
                ev(
                    "response.custom_tool_call_input.done",
                    {"item_id": item_id, "output_index": out_idx, "input": custom_str},
                )
            )
            chunks.append(ev("response.output_item.done", {"output_index": out_idx, "item": item}))
        elif item["type"] == "local_shell_call":
            chunks.append(
                ev(
                    "response.output_item.added",
                    {
                        "output_index": out_idx,
                        "item": {**item, "status": "in_progress"},
                    },
                )
            )
            chunks.append(ev("response.output_item.done", {"output_index": out_idx, "item": item}))

    chunks.append(ev("response.completed", {"response": final_resp}))
    return MockResponse(
        status_code=200,
        headers=[
            ("Content-Type", "text/event-stream; charset=utf-8"),
            ("Cache-Control", "no-cache"),
            ("X-Request-Id", resp_id),
        ],
        body=b"".join(chunks),
        summary={"protocol": "openai_responses", "stream": True, "rule": action.rule},
    )


def _render_openai_chat(model: str, stream: bool, action: Action) -> MockResponse:
    chat_id = f"chatcmpl_mock_{uuid.uuid4().hex[:16]}"
    created = int(time.time())
    out_tokens = max(4, len(action.text or "") // 4 + 12 * len(action.tool_calls))
    usage = {
        "prompt_tokens": 120,
        "completion_tokens": out_tokens,
        "total_tokens": 120 + out_tokens,
    }
    finish_reason = "tool_calls" if action.tool_calls else "stop"

    if not stream:
        message: dict[str, Any] = {"role": "assistant", "content": action.text}
        if action.tool_calls:
            message["tool_calls"] = [
                {
                    "id": c.call_id,
                    "type": "function",
                    "function": {
                        "name": c.name,
                        "arguments": json.dumps(c.arguments, separators=(",", ":")),
                    },
                }
                for c in action.tool_calls
            ]
        obj = {
            "id": chat_id,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            "usage": usage,
        }
        return MockResponse(
            status_code=200,
            headers=[("Content-Type", "application/json"), ("X-Request-Id", chat_id)],
            body=json.dumps(obj).encode(),
            summary={"protocol": "openai_chat_completions", "stream": False, "rule": action.rule},
        )

    chunks: list[bytes] = []
    if action.text:
        chunks.append(
            _sse(
                None,
                {
                    "id": chat_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": action.text},
                            "finish_reason": None,
                        }
                    ],
                },
            )
        )
    if action.tool_calls:
        chunks.append(
            _sse(
                None,
                {
                    "id": chat_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "index": idx,
                                        "id": c.call_id,
                                        "type": "function",
                                        "function": {
                                            "name": c.name,
                                            "arguments": json.dumps(
                                                c.arguments, separators=(",", ":")
                                            ),
                                        },
                                    }
                                    for idx, c in enumerate(action.tool_calls)
                                ],
                            },
                            "finish_reason": None,
                        }
                    ],
                },
            )
        )
    chunks.append(
        _sse(
            None,
            {
                "id": chat_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                "usage": usage,
            },
        )
    )
    chunks.append(b"data: [DONE]\n\n")
    return MockResponse(
        status_code=200,
        headers=[
            ("Content-Type", "text/event-stream; charset=utf-8"),
            ("Cache-Control", "no-cache"),
            ("X-Request-Id", chat_id),
        ],
        body=b"".join(chunks),
        summary={"protocol": "openai_chat_completions", "stream": True, "rule": action.rule},
    )


def _render_gemini(model: str, stream: bool, action: Action) -> MockResponse:
    parts: list[dict[str, Any]] = []
    if action.text:
        parts.append({"text": action.text})
    for call in action.tool_calls:
        parts.append({"functionCall": {"name": call.name, "args": call.arguments}})
    out_tokens = max(4, len(action.text or "") // 4 + 12 * len(action.tool_calls))
    payload = {
        "candidates": [
            {
                "content": {"role": "model", "parts": parts},
                "finishReason": "STOP",
                "index": 0,
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 120,
            "candidatesTokenCount": out_tokens,
            "totalTokenCount": 120 + out_tokens,
        },
        "modelVersion": model,
    }
    if stream:
        return MockResponse(
            status_code=200,
            headers=[
                ("Content-Type", "text/event-stream; charset=utf-8"),
                ("Cache-Control", "no-cache"),
            ],
            body=_sse(None, payload),
            summary={"protocol": "gemini_stream", "stream": True, "rule": action.rule},
        )
    return MockResponse(
        status_code=200,
        headers=[("Content-Type", "application/json")],
        body=json.dumps(payload).encode(),
        summary={"protocol": "gemini_generate", "stream": False, "rule": action.rule},
    )


def parse_request(
    protocol: str,
    path: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
) -> TurnContext | None:
    """Normalize a wire JSON payload into a protocol-agnostic TurnContext."""
    if protocol == "anthropic_messages":
        return _parse_anthropic(path, payload)
    if protocol == "openai_responses":
        return _parse_openai_responses(path, payload, headers)
    if protocol == "openai_chat_completions":
        return _parse_openai_chat(path, payload)
    if protocol in ("gemini_generate", "gemini_stream"):
        return _parse_gemini(protocol, path, payload)
    return None


def render_response(
    protocol: str,
    ctx: TurnContext,
    action: Action,
    payload: dict[str, Any],
    headers: dict[str, str],
) -> MockResponse:
    """Serialize a protocol-agnostic Action back into the caller wire format."""
    if protocol == "gemini_stream" and action.rule == "exact_token_reply":
        # Allow ug's early-stream-headers check (threshold 0.05s) to trigger cleanly.
        time.sleep(0.15)
    if protocol == "anthropic_messages":
        include_safeguards = (
            "safeguards" in payload
            or "dangerous-tool-use" in headers.get("anthropic-beta", "").lower()
        )
        return _render_anthropic_messages(
            ctx.model,
            ctx.stream,
            action,
            include_safeguard_results=include_safeguards,
        )
    if protocol == "openai_responses":
        return _render_openai_responses(ctx.model, ctx.stream, action)
    if protocol == "openai_chat_completions":
        return _render_openai_chat(ctx.model, ctx.stream, action)
    return _render_gemini(ctx.model, ctx.stream, action)
