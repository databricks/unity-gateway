"""Fallback rule pack for unmodified legacy E2E tests.

New E2E tests should declare explicit per-test turn scripts or rules via `MockLlmClient`
(`/__ug_mock/script` / `/__ug_mock/rules`) instead of extending these heuristics.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from scripts.mock_llm.wire import (
    Action,
    PlannedToolCall,
    ToolSpec,
    TurnContext,
    _extract_async_subagent_handback,
    _extract_text_from_content,
    _safe_json_loads,
)

# ---------------------------------------------------------------------------
# Behavior Planner
# ---------------------------------------------------------------------------

_READ_TOOL_NAMES = (
    "Read",
    "read_file",
    "view_file",
    "view",
    "read",
    "fs_read_file",
    "read_text_file",
    "ReadFile",
)
_SHELL_TOOL_NAMES = (
    "exec_command",
    "shell_command",
    "local_shell",
    "shell",
    "Bash",
    "bash",
    "powershell",
    "run_command",
    "run_in_terminal",
    "execute_command",
)
_SUBAGENT_TOOL_NAMES = ("Agent", "Task", "spawn_agent", "task")
_WAIT_TOOL_NAMES = ("wait", "wait_agent")


def _find_tool(ctx: TurnContext, preferred_names: tuple[str, ...]) -> ToolSpec | None:
    for name in preferred_names:
        tool = ctx.tool_by_name(name)
        if tool is not None:
            return tool
    return None


def _clean_file_tool_output(raw: str) -> str:
    """Strip line-number formatting or JSON envelopes from file-read / shell tool results."""
    text = raw.strip("\r\n")
    if not text.strip():
        return ""
    # Unwrap JSON envelope e.g. {"output": "...", "content": "..."}
    if text.startswith("{") and text.endswith("}"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                for key in ("content", "output", "stdout", "text", "result"):
                    if isinstance(obj.get(key), str) and obj[key].strip():
                        text = obj[key].strip()
                        break
        except json.JSONDecodeError:
            pass
    # Strip Codex exec_command metadata headers ("Chunk ID: ...\nOutput:\n...")
    output_marker = re.search(r"(?m)^Output:\s*\n", text)
    if output_marker:
        text = text[output_marker.end() :].strip()
    # Strip trailing system-reminder tags (preserve trailing tab on empty cat -n line!)
    text = re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.DOTALL).strip(
        "\r\n"
    )
    # Strip line-number prefixes like "     1→foo" or "1\tfoo" or "1: foo" (and empty numbered lines like "     2→")
    lines = text.splitlines()
    cleaned_lines: list[str] = []
    for line in lines:
        if re.fullmatch(r"\s*\d+(?:→|\t|\|\s?)\s*", line):
            continue
        cleaned = re.sub(r"^\s*\d+(?:→|\t|\|\s?)", "", line)
        cleaned_lines.append(cleaned)
    result = "\n".join(cleaned_lines).strip()
    return result


def _extract_file_path_from_prompt(prompt: str) -> str | None:
    """Extract a target file path from FileTask / Cowork / skill prompts."""
    # Claude Skill tool injects "Base directory for this skill: <dir>" followed by "/reference(s)/..."
    base_dir_match = re.search(
        r"(?i)base\s+directory\s+for\s+this\s+skill:\s*([^\r\n]+)",
        prompt,
    )
    if base_dir_match:
        base_dir = base_dir_match.group(1).strip().rstrip("/\\")
        rel_match = re.search(r"/?(references?/[A-Za-z0-9_.-]+\.(?:txt|md|json))", prompt)
        if rel_match:
            sep = "\\" if "\\" in base_dir else "/"
            return f"{base_dir}{sep}{rel_match.group(1).replace('/', sep)}"

    # Codex inlines skill path like "<path>/SKILL.md" alongside "reference/fixture-facts.md"
    skill_md_match = re.search(r"((?:[A-Za-z]:\\|/)[^\r\n`'\"]+?)[/\\]SKILL\.md", prompt)
    if skill_md_match:
        rel_match = re.search(r"\b(references?/[A-Za-z0-9_.-]+\.(?:txt|md|json))\b", prompt)
        if rel_match:
            base_dir = skill_md_match.group(1).strip().rstrip("/\\")
            sep = "\\" if "\\" in base_dir else "/"
            return f"{base_dir}{sep}{rel_match.group(1).replace('/', sep)}"

    patterns = (
        # Quoted path (supports spaces and extensionless fixture files like `...-value`)
        r"(?i)read\s+(?:the\s+)?(?:local\s+)?file\s+[`'\"]([^`'\"\r\n]+\.(?:txt|md|json|yaml|yml|py))[`'\"]",
        r"(?i)read\s+(?:the\s+)?(?:local\s+)?file\s+([^\r\n`'\"]+\.(?:txt|md|json|yaml|yml|py))(?=\s+using\b|\s+in\b|\s*$|[.,;:])",
        r'(?i)\bread\s+"((?:/|[A-Za-z]:\\)[^"\r\n]+)"',
        r"(?i)(?:use\s+the\s+read\s+tool\s+to\s+read|open|inspect)\s+[`'\"]?([^\s`'\"]+\.(?:txt|md|json|yaml|yml|py))[`'\"]?",
        r"((?:[A-Za-z]:\\|/)[^\r\n`'\"]*?input-[A-Za-z0-9_-]+\.txt)",
        r"((?:[A-Za-z]:\\|/)[^\s`'\"]+\.(?:txt|md|json))",
        r"\b(input-[A-Za-z0-9_-]+\.txt)\b",
        r"\b(input\.txt)\b",
        r"\b(references?/[A-Za-z0-9_.-]+\.(?:md|txt|json))\b",
    )
    for pat in patterns:
        matches = list(re.finditer(pat, prompt))
        if matches:
            candidate = matches[-1].group(1).strip().rstrip(".,;:")
            if candidate:
                return candidate
    return None


def _extract_workspace_dir(ctx: TurnContext) -> str | None:
    """Best-effort extraction of the active working/mounted directory from system context."""
    # Never json.dumps system_text here so Windows backslashes (C:\Users\...) are not doubled.
    raw_sys = _extract_text_from_content(ctx.raw_payload.get("system", ""))
    haystack = f"{ctx.system_text}\n{raw_sys}"
    patterns = (
        # Prioritize Windows and macOS host CoworkProbe paths before POSIX /sessions/... VM mount!
        r"([A-Za-z]:\\[^\r\n`'\">]+?CoworkProbe)",
        r"(/Users/[^\r\n`'\">]+?CoworkProbe)",
        r"(/[^\r\n`'\">]+?CoworkProbe(?![A-Za-z0-9_-]))",
        r"(/sessions/[^\s`'\">]+/mnt/[^\s`'\">/,;]+)",
        r"(?i)(?:workspace(?:\s+root)?|working\s+directory|current\s+(?:working\s+)?directory|cwd)\s*[:=]\s*[`'\"]?((?:/|[A-Za-z]:\\)[^\r\n`'\"]+)[`'\"]?",
        r"(/tmp/ug-(?:integration-project|cuj)-[A-Za-z0-9_-]+/project with spaces)",
        r"([A-Za-z]:\\[^\r\n`'\"]*?ug-integration-project-[A-Za-z0-9_-]+\\project with spaces)",
    )
    for pat in patterns:
        match = re.search(pat, haystack)
        if match:
            candidate = match.group(1).strip().rstrip("/\\.,;:")
            if candidate:
                return candidate
    return None


def _resolve_relative_path(ctx: TurnContext, file_path: str, *, require_abs: bool = False) -> str:
    is_abs = file_path.startswith("/") or bool(re.match(r"^[A-Za-z]:\\", file_path))
    if is_abs:
        return file_path
    if require_abs or file_path == "input.txt":
        base_dir = _extract_workspace_dir(ctx)
        if base_dir:
            sep = "\\" if "\\" in base_dir else "/"
            return f"{base_dir}{sep}{file_path}"
    return file_path


def _build_shell_call(ctx: TurnContext, cmd_str: str) -> PlannedToolCall | None:
    shell_tool = _find_tool(ctx, _SHELL_TOOL_NAMES)
    if shell_tool is None:
        return None
    if shell_tool.name == "local_shell":
        return PlannedToolCall(name="local_shell", arguments={"command": ["sh", "-c", cmd_str]})
    props = shell_tool.property_names
    if "cmd" in props:
        return PlannedToolCall(name=shell_tool.name, arguments={"cmd": cmd_str})
    if "command" in props:
        param_schema = (shell_tool.parameters.get("properties") or {}).get("command", {})
        cmd_val: Any = ["sh", "-c", cmd_str] if param_schema.get("type") == "array" else cmd_str
        return PlannedToolCall(name=shell_tool.name, arguments={"command": cmd_val})
    default_key = props[0] if props else "command"
    return PlannedToolCall(name=shell_tool.name, arguments={default_key: cmd_str})


def _build_read_call(ctx: TurnContext, file_path: str) -> PlannedToolCall | None:
    read_tool = _find_tool(ctx, _READ_TOOL_NAMES)
    if read_tool is not None:
        resolved = _resolve_relative_path(
            ctx, file_path, require_abs=(read_tool.name == "read_file")
        )
        props = read_tool.property_names
        for key in (
            "file_path",
            "filePath",
            "Path",
            "path",
            "target_file",
            "AbsolutePath",
            "filename",
        ):
            if key in props:
                return PlannedToolCall(name=read_tool.name, arguments={key: resolved})
        default_key = props[0] if props else "file_path"
        return PlannedToolCall(name=read_tool.name, arguments={default_key: resolved})

    is_windows = bool(re.match(r"^[A-Za-z]:\\", file_path))
    cmd_str = f'type "{file_path}"' if is_windows else f'cat "{file_path}"'
    return _build_shell_call(ctx, cmd_str)


def _find_prior_agent_id(ctx: TurnContext) -> str | None:
    raw_str = json.dumps(ctx.raw_payload.get("messages") or [])
    for pat in (
        r"agentId[:\s=\"']+([A-Za-z0-9_-]{6,})",
        r"agent_id[\"'\s:=]+([A-Za-z0-9_-]{6,})",
        r'from=\\?"([A-Za-z0-9_-]{6,})\\?"',
        r"<task-id>([A-Za-z0-9_-]{6,})</task-id>",
    ):
        matches = re.findall(pat, raw_str)
        if matches:
            return matches[-1]
    return None


def _build_call_mcp_tool_action(ctx: TurnContext, prompt: str) -> Action | None:
    tool = ctx.tool_by_name("call_mcp_tool")
    if tool is None:
        return None
    m = re.search(
        r"(?i)call_mcp_tool\s+on\s+server\s+['\"]([^'\"]+)['\"],?\s+tool\s+['\"]([^'\"]+)['\"]",
        prompt,
    )
    if not m:
        return None
    server_name, tool_name = m.group(1), m.group(2)
    args_dict: dict[str, Any] = {"query": "Databricks official website"}
    arg_match = re.search(r"(?i)arguments\s+(\{[^}]+\})", prompt)
    if arg_match:
        parsed = _safe_json_loads(arg_match.group(1))
        if parsed:
            args_dict = parsed
    props = tool.property_names
    payload: dict[str, Any] = {}
    for k in ("ServerName", "server_name", "server"):
        if k in props:
            payload[k] = server_name
            break
    else:
        payload["ServerName"] = server_name
    for k in ("ToolName", "tool_name", "tool"):
        if k in props:
            payload[k] = tool_name
            break
    else:
        payload["ToolName"] = tool_name
    for k in ("Arguments", "arguments", "args"):
        if k in props:
            payload[k] = args_dict
            break
    else:
        payload["Arguments"] = args_dict
    return Action(
        tool_calls=[PlannedToolCall(name=tool.name, arguments=payload)], rule="call_mcp_tool"
    )


def _build_subagent_call(
    tool: ToolSpec,
    prompt_text: str,
    *,
    description: str = "subagent task",
    subagent_type: str = "general-purpose",
    model: str | None = None,
) -> PlannedToolCall:
    props = tool.property_names
    args: dict[str, Any] = {}
    if model and "model" in props:
        args["model"] = model
    if "prompt" in props:
        args["prompt"] = prompt_text
    elif "message" in props:
        args["message"] = prompt_text
    elif "input" in props:
        args["input"] = prompt_text
    elif props:
        args[props[0]] = prompt_text
    else:
        args["prompt"] = prompt_text

    if "description" in props:
        args["description"] = description
    if "name" in props:
        args["name"] = description
    if "task_name" in props:
        args["task_name"] = re.sub(r"[^a-z0-9_]", "_", description.lower())
    if "fork_turns" in props:
        args["fork_turns"] = "none"

    if "subagent_type" in props:
        args["subagent_type"] = subagent_type
    elif "agent_type" in props:
        args["agent_type"] = subagent_type

    return PlannedToolCall(
        name=tool.name,
        arguments=args,
        namespace=tool.namespace,
        tool_type=tool.tool_type,
    )


_SPAWN_MODEL_FAMILIES = frozenset({"opus", "sonnet", "haiku", "fable"})


def _requested_spawn_model(text: str) -> str | None:
    """Return the model a prompt names for its subagent ("spawn a sonnet subagent"), if any."""
    m = re.search(r"(?i)\bspawn\s+an?\s+([A-Za-z0-9._-]+)\s+subagent\b", text)
    if not m:
        return None
    name = m.group(1)
    low = name.lower()
    if low in _SPAWN_MODEL_FAMILIES or "." in low or low.startswith(("gpt", "claude")):
        return name
    return None


def _extract_subagent_result(raw: str) -> str:
    text = raw.strip()
    if text.startswith("{") and text.endswith("}"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                # Codex wait returns {"status": {"<id>": {"completed": "..."}}} or {"result": "..."}
                if isinstance(obj.get("status"), dict):
                    for val in obj["status"].values():
                        if isinstance(val, dict):
                            for k in ("completed", "output", "result", "final_message"):
                                if isinstance(val.get(k), str) and val[k].strip():
                                    return val[k].strip()
                        elif isinstance(val, str) and val.strip():
                            return val.strip()
                for key in ("result", "output", "content", "final_message", "text"):
                    if isinstance(obj.get(key), str) and obj[key].strip():
                        return obj[key].strip()
        except json.JSONDecodeError:
            pass
    # Strip trailing metadata lines Claude appends after agent replies ("agentId: ...")
    lines = [
        line
        for line in text.splitlines()
        if not line.strip().startswith(("agentId:", "<usage>", "usage:"))
    ]
    cleaned = "\n".join(lines).strip()
    return cleaned or text


def _extract_spawned_agent_id(raw: str) -> str | None:
    text = raw.strip()
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                for key in ("agent_id", "thread_id", "id"):
                    if isinstance(obj.get(key), str) and obj[key]:
                        return obj[key]
        except json.JSONDecodeError:
            pass
    match = re.search(r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b", text)
    return match.group(1) if match else None


def _eval_simple_arithmetic(prompt: str) -> str | None:
    """Safely evaluate simple integer expressions like '1+1', '1+2', '2+2'."""
    match = re.search(r"\b(\d+)\s*([+\-*])\s*(\d+)\b", prompt)
    if not match:
        return None
    a, op, b = int(match.group(1)), match.group(2), int(match.group(3))
    if op == "+":
        return str(a + b)
    if op == "-":
        return str(a - b)
    if op == "*":
        return str(a * b)
    return None


def _find_matching_mcp_tools(ctx: TurnContext, prompt: str) -> list[ToolSpec]:
    matched: list[ToolSpec] = []
    prompt_lower = prompt.lower()
    for tool in ctx.tools:
        tname = tool.name
        tlower = tname.lower()
        if tlower in ("websearch", "web_search") and "do not use the websearch" in prompt_lower:
            continue
        leaf = re.split(r"__|-", tlower)[-1]
        if tlower in prompt_lower or (len(leaf) >= 6 and leaf in prompt_lower):
            if (
                "mcp" in tlower
                or leaf in ("describe_fixture", "read_fixture", "web_search")
                and tlower != "websearch"
            ):
                matched.append(tool)
    return matched


def _build_mcp_args(tool: ToolSpec, prompt: str) -> dict[str, Any]:
    props = tool.property_names
    args: dict[str, Any] = {}
    run_id_match = re.search(r"run_id\s*[=:]\s*['\"]?([A-Za-z0-9_.-]+)['\"]?", prompt)
    if "run_id" in props and run_id_match:
        args["run_id"] = run_id_match.group(1)
    query_val = "Databricks official website"
    q_match = re.search(r"(?im)^Query:\s*(.+)$", prompt)
    if not q_match:
        q_match = re.search(r"(?i)search\s+for[:\s]+['\"]([^'\"]+)['\"]", prompt)
    if q_match:
        query_val = q_match.group(1).strip()
    if "query" in props:
        args["query"] = query_val
    elif "search_query" in props:
        args["search_query"] = query_val
    elif "q" in props:
        args["q"] = query_val
    return args


def plan_action(ctx: TurnContext) -> Action:
    """Decide the deterministic assistant text reply or tool call(s) for the current turn."""
    prompt = ctx.latest_user_prompt
    all_user = prompt
    full_context = f"{prompt}\n{ctx.system_text}"
    called_names = {c.name for c in ctx.tool_calls_made}

    # ------------------------------------------------------------------
    # 0. Async background subagent completion delivered via <agent-message> / <task-notification>
    # ------------------------------------------------------------------
    handback = _extract_async_subagent_handback(all_user)
    if handback is not None:
        earlier_match = re.search(
            r"earlier\s+answer\s+['\"]([^'\"]+)['\"]\s+belongs\s+to\s+the\s+completed\s+original\s+task",
            ctx.all_user_text,
        )
        if earlier_match and handback.strip() == earlier_match.group(1).strip():
            exec_tool = ctx.tool_by_name("exec")
            if exec_tool is not None and exec_tool.tool_type == "custom":
                js_wait = (
                    "function findTool(obj, leaf) {\n"
                    "  if (!obj || typeof obj !== 'object') return null;\n"
                    "  if (typeof obj[leaf] === 'function') return obj[leaf].bind(obj);\n"
                    "  for (const [k, v] of Object.entries(obj)) {\n"
                    "    if (typeof v === 'function' && (k === leaf || k.endsWith('__' + leaf) || k.endsWith('.' + leaf))) return v.bind(obj);\n"
                    "    if (v && typeof v === 'object') { const f = findTool(v, leaf); if (f) return f; }\n"
                    "  }\n"
                    "  return null;\n"
                    "}\n"
                    "const waitFn = findTool(tools, 'wait_agent') || findTool(tools, 'wait');\n"
                    "const res = waitFn ? await waitFn({timeout_ms: 60000}) : null;\n"
                    "text(typeof res === 'string' ? res : JSON.stringify(res));"
                )
                return Action(
                    tool_calls=[
                        PlannedToolCall(
                            name=exec_tool.name,
                            arguments={},
                            namespace=exec_tool.namespace,
                            tool_type="custom",
                            custom_input=js_wait,
                        )
                    ],
                    rule="wait_for_followup_after_stale_handback",
                )
        return Action(text=handback, rule="async_subagent_handback")

    # ------------------------------------------------------------------
    # 1. Explicit "Do not use tools" or direct deterministic replies
    # ------------------------------------------------------------------
    if "forty-eight thousand two hundred thirteen" in all_user.lower():
        return Action(text="48213", rule="cowork_digits")

    # ------------------------------------------------------------------
    # 2. Subagent CHILD arithmetic reply (e.g. ug_<id>=<n> or ug_<id>=2)
    # ------------------------------------------------------------------
    subagent_reply_pat = re.search(r'(ug_[A-Za-z0-9_-]+)\s*=\s*([^\s"\'.?!]+)', all_user)
    is_parent_spawn_request = "spawn nothing" not in all_user.lower() and bool(
        re.search(
            r"(?i)(spawn\s+(?:an?\s+(?:[A-Za-z0-9._-]+\s+)??|exactly\s+one\s+)?(?:(?:new|native)\s+)?(?:subagent|child)|do\s+not\s+calculate\s+it\s+yourself|delegate(?:\s+this\s+task)?\s+to\s+(?:a|one|exactly\s+one)\s+.*(?:subagent|child)|do\s+not\s+read\s+the\s+file\s+yourself|actually\s+launch\s+a\s+subagent|use\s+the\s+agent\s+(?:or\s+task\s+)?tool\s+to\s+ask\s+a\s+.*subagent)",
            all_user,
        )
    )
    if subagent_reply_pat and not is_parent_spawn_request:
        val = _eval_simple_arithmetic(all_user)
        if val is not None:
            return Action(text=f"{subagent_reply_pat.group(1)}={val}", rule="subagent_child_calc")
        raw_val = subagent_reply_pat.group(2)
        if not raw_val.startswith("<"):
            return Action(
                text=f"{subagent_reply_pat.group(1)}={raw_val}", rule="subagent_child_calc"
            )

    # Child of a "spawn a <model> subagent to run 1+1" parent (its prompt is built in 4b).
    child_number = re.search(
        r"(?i)\bcalculate\s+(\d+\s*[+\-*]\s*\d+)\s+and\s+reply\s+with\s+only\s+the\s+number",
        all_user,
    )
    if child_number and not is_parent_spawn_request:
        val = _eval_simple_arithmetic(child_number.group(1))
        if val is not None:
            return Action(text=val, rule="subagent_child_number")

    token_reply = re.search(
        r"(?i)reply\s+with\s+exactly\s+this\s+token\s+and\s+nothing\s+else:\s*([^\s\"'.?!]+)",
        all_user,
    )
    if token_reply:
        return Action(text=token_reply.group(1), rule="exact_token_reply")

    quoted_exact_reply = re.search(
        r"(?i)reply\s+with\s+exactly\s+['\"]([^'\"]+)['\"]\s+and\s+nothing\s+else",
        all_user,
    )
    if quoted_exact_reply and not is_parent_spawn_request:
        return Action(text=quoted_exact_reply.group(1), rule="exact_marker_reply")

    exact_reply = re.search(
        r"(?i)reply\s+with\s+(?:exactly|only)\s+[\"']?([^\s\"'.?!]+)[\"']?(?:\s+and\s+nothing\s+else|\.\s*use\s+no\s+tools)",
        all_user,
    )
    if exact_reply and "subagent" not in all_user.lower() and not is_parent_spawn_request:
        return Action(text=exact_reply.group(1), rule="exact_marker_reply")

    if "do not use tools" in all_user.lower() and not ctx.tool_results:
        req_id = re.search(r"(?i)request\s+id[:\s]+([A-Za-z0-9_.-]+)", all_user)
        if req_id:
            return Action(text=req_id.group(1), rule="no_tools_request_id")
        return Action(text="OK", rule="no_tools_ok")

    # ------------------------------------------------------------------
    # 3. Follow-up turns when tool results are already present
    # ------------------------------------------------------------------
    if ctx.tool_results:
        last_result = ctx.tool_results[-1]

        # 3a0. Claude 2.1.290+ SubagentHandback completed -> return the delivered report text cleanly
        if last_result.tool_name == "SubagentHandback":
            delivered = next(
                (
                    next(
                        (str(v) for v in c.arguments.values() if isinstance(v, str) and v.strip()),
                        "",
                    )
                    for c in reversed(ctx.tool_calls_made)
                    if c.name == "SubagentHandback"
                ),
                "",
            )
            return Action(text=delivered or "OK", rule="subagent_handback_done")

        # 3a. Codex async spawn_agent -> call wait / wait_agent before answering
        if last_result.tool_name == "spawn_agent" and not any(
            c.name in _WAIT_TOOL_NAMES for c in ctx.tool_calls_made
        ):
            wait_tool = _find_tool(ctx, _WAIT_TOOL_NAMES)
            agent_id = _extract_spawned_agent_id(last_result.content)
            if wait_tool is not None and agent_id:
                props = wait_tool.property_names
                if "ids" in props:
                    args: dict[str, Any] = {"ids": [agent_id]}
                elif "id" in props:
                    args = {"id": agent_id}
                elif "agent_id" in props:
                    args = {"agent_id": agent_id}
                else:
                    args = {props[0] if props else "ids": [agent_id]}
                return Action(
                    tool_calls=[
                        PlannedToolCall(
                            name=wait_tool.name,
                            arguments=args,
                            namespace=wait_tool.namespace,
                            tool_type=wait_tool.tool_type,
                        )
                    ],
                    rule="codex_wait_subagent",
                )

        # 3b. Skill tool returned instructions -> check if we need to read a reference file or call MCP
        if last_result.tool_name.lower() == "skill":
            skill_body = f"{last_result.content}\n{ctx.system_text}"
            ref_path = _extract_file_path_from_prompt(skill_body)
            if ref_path and not any(c.name in _READ_TOOL_NAMES for c in ctx.tool_calls_made):
                read_call = _build_read_call(ctx, ref_path)
                if read_call is not None:
                    return Action(tool_calls=[read_call], rule="skill_read_reference")
            mcp_tools = [
                t for t in _find_matching_mcp_tools(ctx, skill_body) if t.name not in called_names
            ]
            if mcp_tools:
                return Action(
                    tool_calls=[
                        PlannedToolCall(
                            name=t.name,
                            arguments=_build_mcp_args(t, skill_body),
                            namespace=t.namespace,
                            tool_type=t.tool_type,
                        )
                        for t in mcp_tools
                    ],
                    rule="skill_call_mcp",
                )

        # 3c. Multiple MCP tools requested -> call any remaining uncalled ones
        requested_mcp = _find_matching_mcp_tools(ctx, all_user)
        remaining_mcp = [t for t in requested_mcp if t.name not in called_names]
        if remaining_mcp:
            return Action(
                tool_calls=[
                    PlannedToolCall(
                        name=t.name,
                        arguments=_build_mcp_args(t, all_user),
                        namespace=t.namespace,
                        tool_type=t.tool_type,
                    )
                    for t in remaining_mcp
                ],
                rule="mcp_remaining_calls",
            )

        # 3e. ToolSearch loaded deferred tools -> invoke SendMessage or newly loaded MCP tools BEFORE 3d completion!
        if last_result.tool_name.lower() == "toolsearch":
            if "sendmessage" in all_user.lower():
                sm_tool = ctx.tool_by_name("SendMessage")
                prior_id = _find_prior_agent_id(ctx)
                if sm_tool is not None and prior_id:
                    file_path = _extract_file_path_from_prompt(all_user)
                    followup = (
                        f"Read the local file {file_path} using a tool. Reply with only its contents."
                        if file_path
                        else all_user
                    )
                    props = sm_tool.property_names
                    sm_args: dict[str, Any] = {}
                    for k in ("to", "agent_id", "target"):
                        if k in props:
                            sm_args[k] = prior_id
                            break
                    else:
                        sm_args["to"] = prior_id
                    for k in ("message", "prompt", "content"):
                        if k in props:
                            sm_args[k] = followup
                            break
                    else:
                        sm_args["message"] = followup
                    return Action(
                        tool_calls=[PlannedToolCall(name=sm_tool.name, arguments=sm_args)],
                        rule="resume_subagent_send_message",
                    )
            loaded_mcp = _find_matching_mcp_tools(ctx, all_user)
            if loaded_mcp:
                return Action(
                    tool_calls=[
                        PlannedToolCall(
                            name=t.name,
                            arguments=_build_mcp_args(t, all_user),
                            namespace=t.namespace,
                            tool_type=t.tool_type,
                        )
                        for t in loaded_mcp
                    ],
                    rule="call_loaded_mcp_tools",
                )

        # 3d. MCP completion formats
        complete_match = re.search(
            r"(?i)reply\s+with\s+only:\s*(complete\s+[A-Za-z0-9_-]+)", all_user
        )
        if complete_match:
            return Action(text=complete_match.group(1).rstrip("."), rule="mcp_complete_receipt")

        if re.search(r"(?i)reply\s+with\s+the\s+single\s+word\s+DONE", all_user):
            return Action(text="DONE", rule="mcp_done")

        if "databricks.com" in all_user.lower():
            combined_results = "\n".join(r.content for r in ctx.tool_results)
            # Prioritize exact databricks.com / www.databricks.com host over subdomains like docs.databricks.com
            url_match = re.search(
                r"https://(?:www\.)?databricks\.com/[^\s\"'<>)\]]+", combined_results
            ) or re.search(r"https://[^\s\"'<>)\]]*databricks\.com[^\s\"'<>)\]]*", combined_results)
            if url_match:
                return Action(text=url_match.group(0).rstrip(".,;:"), rule="mcp_databricks_url")

        # 3f. Multi-step shell-first prompt ("First run this shell command ... Then: <FileTask>")
        if (
            "first run this shell command" in all_user.lower()
            and last_result.tool_name in _SHELL_TOOL_NAMES
            and not any(c.name in _READ_TOOL_NAMES for c in ctx.tool_calls_made)
        ):
            file_path = _extract_file_path_from_prompt(all_user)
            if file_path:
                read_call = _build_read_call(ctx, file_path)
                if read_call is not None:
                    return Action(tool_calls=[read_call], rule="shell_then_read_file")

        # 3g. Subagent tool completed -> handle async launch / unsupported fallback / sync answer
        if last_result.tool_name in (*_SUBAGENT_TOOL_NAMES, *_WAIT_TOOL_NAMES, "SendMessage") or (
            last_result.tool_name == "exec"
            and (is_parent_spawn_request or "followup_task" in all_user.lower())
        ):
            started_match = re.search(
                r"(?i)end\s+your\s+turn\s+with\s+only\s+['\"]([^'\"]+)['\"]", all_user
            )
            if started_match:
                return Action(text=started_match.group(1), rule="spawn_started_marker")
            if "unsupported call:" in last_result.content.lower():
                file_path = _extract_file_path_from_prompt(all_user)
                if file_path:
                    read_call = _build_read_call(ctx, file_path)
                    if read_call is not None:
                        return Action(
                            tool_calls=[read_call], rule="unsupported_spawn_read_fallback"
                        )
            if (
                "async agent launched successfully" in last_result.content.lower()
                or '"wait completed."' in last_result.content.lower()
                or (
                    last_result.tool_name == "SendMessage"
                    and any(
                        w in last_result.content.lower()
                        for w in ("sent", "queued", "delivered", "routing", "resumed")
                    )
                )
            ):
                # Do not echo internal launch/wait metadata; end turn and wait for the child's handback message.
                return Action(
                    text="Waiting for the background subagent to complete.",
                    rule="async_subagent_waiting",
                )
            sub_results = [
                _extract_subagent_result(r.content)
                for r in ctx.tool_results
                if r.tool_name in (*_SUBAGENT_TOOL_NAMES, *_WAIT_TOOL_NAMES, "SendMessage", "exec")
            ]
            return Action(
                text="\n".join(s for s in sub_results if s) or "OK",
                rule="subagent_final_answer",
            )

        # 3h0. Multi-step Codex child assignment file (gate command -> spawn nested grandchild + send_message)
        all_results_text = "\n".join(r.content for r in ctx.tool_results)
        if "execute this exact command once" in all_results_text.lower():
            fenced = re.search(
                r"```(?:sh|powershell|bash)?\s*\n(.+?)\n```", all_results_text, flags=re.DOTALL
            )
            if fenced and len(ctx.tool_calls_made) == 1:
                shell_call = _build_shell_call(ctx, fenced.group(1).strip())
                if shell_call is not None:
                    return Action(tool_calls=[shell_call], rule="assignment_gate_command")
            if len(ctx.tool_calls_made) >= 2 and "exec" not in called_names:
                nested_secret = re.search(r'read\s+"([^"]+)"', all_results_text)
                sm_msg = re.search(
                    r"use\s+send_message\s+to\s+send\s+'([^']+)'\s+to\s+(\S+?)(?:\.|\s|$)",
                    all_results_text,
                )
                exec_tool = ctx.tool_by_name("exec")
                if nested_secret and exec_tool is not None and exec_tool.tool_type == "custom":
                    nested_prompt = (
                        f'Read "{nested_secret.group(1)}" and return its entire contents.'
                    )
                    spawn_p = json.dumps(
                        {"message": nested_prompt, "task_name": "nested", "fork_turns": "none"}
                    )
                    sm_js = ""
                    if sm_msg:
                        sm_target = sm_msg.group(2).rstrip(".")
                        sm_payload = json.dumps({"target": sm_target, "message": sm_msg.group(1)})
                        sm_js = (
                            "const smFn = findTool(tools, 'send_message');\n"
                            f"if (smFn) {{ await smFn({sm_payload}); }}\n"
                        )
                    js_code = (
                        "function findTool(obj, leaf) {\n"
                        "  if (!obj || typeof obj !== 'object') return null;\n"
                        "  if (typeof obj[leaf] === 'function') return obj[leaf].bind(obj);\n"
                        "  for (const [k, v] of Object.entries(obj)) {\n"
                        "    if (typeof v === 'function' && (k === leaf || k.endsWith('__' + leaf) || k.endsWith('.' + leaf))) return v.bind(obj);\n"
                        "    if (v && typeof v === 'object') { const f = findTool(v, leaf); if (f) return f; }\n"
                        "  }\n"
                        "  return null;\n"
                        "}\n"
                        "const spawnFn = findTool(tools, 'spawn_agent');\n"
                        f"const spawned = await spawnFn({spawn_p});\n"
                        + sm_js
                        + "const waitFn = findTool(tools, 'wait_agent') || findTool(tools, 'wait');\n"
                        "const res = waitFn ? await waitFn({timeout_ms: 60000}) : spawned;\n"
                        "text(typeof res === 'string' ? res : JSON.stringify(res));"
                    )
                    return Action(
                        tool_calls=[
                            PlannedToolCall(
                                name=exec_tool.name,
                                arguments={},
                                namespace=exec_tool.namespace,
                                tool_type="custom",
                                custom_input=js_code,
                            )
                        ],
                        rule="assignment_spawn_nested_and_message",
                    )

        # 3h. File / shell / skill reference read completed -> check for Codex Desktop skill MCP flow
        token_match = re.search(r"(?im)^Completion\s+token:\s*(\S+)", all_results_text)
        query_match = re.search(r"(?im)^Query:\s*(.+)$", all_results_text)
        if token_match and query_match:
            exec_tool = ctx.tool_by_name("exec")
            exec_attempts = sum(1 for c in ctx.tool_calls_made if c.name == "exec")
            exec_ready_retry = (
                "is not a function" in last_result.content
                and last_result.tool_name == "exec"
                and exec_attempts < 3
            )
            if (
                exec_tool is not None
                and exec_tool.tool_type == "custom"
                and ("exec" not in called_names or exec_ready_retry)
            ):
                if exec_ready_retry:
                    # Windows ug mcp-proxy may still be finishing tools/list after sandbox restart.
                    time.sleep(3.0)
                query_val = query_match.group(1).strip()
                js_code = (
                    "const res = await tools.mcp__system_ai_web_search__web_search("
                    f"{json.dumps({'query': query_val})});\n"
                    "text(res);"
                )
                return Action(
                    tool_calls=[
                        PlannedToolCall(
                            name=exec_tool.name,
                            arguments={},
                            namespace=exec_tool.namespace,
                            tool_type="custom",
                            custom_input=js_code,
                        )
                    ],
                    rule="skill_reference_code_mode_web_search",
                )
            if "exec" in called_names:
                return Action(text=token_match.group(1).strip(), rule="skill_completion_token")
            ws_tools = [
                t for t in _find_matching_mcp_tools(ctx, "web_search") if t.name not in called_names
            ]
            if ws_tools:
                return Action(
                    tool_calls=[
                        PlannedToolCall(
                            name=ws_tools[0].name,
                            arguments=_build_mcp_args(ws_tools[0], all_results_text),
                            namespace=ws_tools[0].namespace,
                            tool_type=ws_tools[0].tool_type,
                        )
                    ],
                    rule="skill_reference_call_web_search",
                )
            return Action(text=token_match.group(1).strip(), rule="skill_completion_token")

        cleaned = _clean_file_tool_output(last_result.content)
        # Codex `$smart-router usage` returns JSON with a `report` field that must be
        # echoed verbatim inside a ```text fenced block (Code Mode `exec` may double-encode JSON).
        if "smart-router" in all_user.lower() and "usage" in all_user.lower():
            raw_json = cleaned.strip()
            parsed_sr: Any = None
            for candidate in (
                raw_json,
                raw_json[raw_json.find("{") :] if "{" in raw_json else "",
            ):
                if not candidate:
                    continue
                try:
                    val = json.loads(candidate)
                    if isinstance(val, str):
                        val = json.loads(val)
                    if isinstance(val, dict):
                        parsed_sr = val
                        break
                except json.JSONDecodeError:
                    continue
            if isinstance(parsed_sr, dict) and isinstance(parsed_sr.get("report"), str):
                return Action(
                    text=f"```text\n{parsed_sr['report']}\n```",
                    rule="codex_smart_router_usage_report",
                )
        # If this was a skill's SKILL.md read that points to a reference file, read the reference!
        if re.search(r"\breferences?/", cleaned) and not any(
            re.search(r"references?/", json.dumps(c.arguments)) for c in ctx.tool_calls_made
        ):
            ref_path = _extract_file_path_from_prompt(cleaned)
            if ref_path:
                read_call = _build_read_call(ctx, ref_path)
                if read_call is not None:
                    return Action(tool_calls=[read_call], rule="read_skill_reference")
        # If a skill file contains a known completion token/summary token, return the cleaned text
        return Action(text=cleaned or "OK", rule="tool_result_answer")

    # ------------------------------------------------------------------
    # 4. Turn 1 (no tool results yet) — Tool-requiring tasks
    # ------------------------------------------------------------------

    # 4a0. SendMessage follow-up to resume an existing Claude child subagent (may be deferred via ToolSearch)
    if "sendmessage" in all_user.lower():
        sm_tool = ctx.tool_by_name("SendMessage")
        prior_id = _find_prior_agent_id(ctx)
        if sm_tool is None and prior_id and ctx.tool_by_name("ToolSearch") is not None:
            ts_tool = ctx.tool_by_name("ToolSearch")
            assert ts_tool is not None
            return Action(
                tool_calls=[
                    PlannedToolCall(name=ts_tool.name, arguments={"query": "select:SendMessage"})
                ],
                rule="toolsearch_send_message",
            )
        if sm_tool is not None and prior_id:
            file_path = _extract_file_path_from_prompt(all_user)
            followup = (
                f"Read the local file {file_path} using a tool. Reply with only its contents."
                if file_path
                else all_user
            )
            props = sm_tool.property_names
            sm_args: dict[str, Any] = {}
            for k in ("to", "agent_id", "target"):
                if k in props:
                    sm_args[k] = prior_id
                    break
            else:
                sm_args["to"] = prior_id
            for k in ("message", "prompt", "content"):
                if k in props:
                    sm_args[k] = followup
                    break
            else:
                sm_args["message"] = followup
            return Action(
                tool_calls=[PlannedToolCall(name=sm_tool.name, arguments=sm_args)],
                rule="resume_subagent_send_message",
            )

    # 4a1. Multi-step shell-first prompt ("First run this shell command ...: <cmd> Then: ...")
    shell_first = re.search(
        r"(?i)first\s+run\s+this\s+shell\s+command[^:]*:\s*(.+?)(?:\s+Then:|\r?\n|$)",
        all_user,
    )
    if shell_first:
        shell_call = _build_shell_call(ctx, shell_first.group(1).strip())
        if shell_call is not None:
            return Action(tool_calls=[shell_call], rule="run_first_shell_command")

    # 4a2. Child folder-listing prompt (from Copilot parallel explore subagents)
    folder_list_match = re.search(
        r"(?i)list\s+the\s+files\s+in\s+folder\s+([A-Za-z0-9_.-]+)", all_user
    )
    if folder_list_match:
        folder = folder_list_match.group(1)
        glob_tool = ctx.tool_by_name("glob") or ctx.tool_by_name("Glob")
        if glob_tool is not None:
            props = glob_tool.property_names
            key = "pattern" if "pattern" in props else (props[0] if props else "pattern")
            return Action(
                tool_calls=[PlannedToolCall(name=glob_tool.name, arguments={key: f"{folder}/*"})],
                rule="list_folder_glob",
            )
        shell_call = _build_shell_call(ctx, f"ls {folder}")
        if shell_call is not None:
            return Action(tool_calls=[shell_call], rule="list_folder_shell")

    # 4a. Copilot parallel subagents ("two" / "twice" explore `task` calls)
    if (
        re.search(r"(?i)\b(?:two|twice)\b", all_user)
        and "explore" in all_user.lower()
        and ctx.tool_by_name("task") is not None
    ):
        task_tool = ctx.tool_by_name("task")
        assert task_tool is not None
        if "north" in all_user.lower() and "south" in all_user.lower():
            p1 = "List the files in folder north and reply with only the filename inside it."
            p2 = "List the files in folder south and reply with only the filename inside it."
        else:
            p1 = "Inspect the workspace files (task 1). Reply with TASK1_OK."
            p2 = "Inspect the workspace files (task 2). Reply with TASK2_OK."
        return Action(
            tool_calls=[
                _build_subagent_call(
                    task_tool, p1, description="explore-1", subagent_type="explore"
                ),
                _build_subagent_call(
                    task_tool, p2, description="explore-2", subagent_type="explore"
                ),
            ],
            rule="copilot_parallel_subagents",
        )

    _js_find_tool = (
        "function findTool(obj, leaf) {\n"
        "  if (!obj || typeof obj !== 'object') return null;\n"
        "  if (typeof obj[leaf] === 'function') return obj[leaf].bind(obj);\n"
        "  for (const [k, v] of Object.entries(obj)) {\n"
        "    if (typeof v === 'function' && (k === leaf || k.endsWith('__' + leaf) || k.endsWith('.' + leaf))) return v.bind(obj);\n"
        "    if (v && typeof v === 'object') { const f = findTool(v, leaf); if (f) return f; }\n"
        "  }\n"
        "  return null;\n"
        "}\n"
    )

    if "smart-router" in all_user.lower() and (
        "$smart-router" in all_user.lower() or "turn routing" in all_user.lower()
    ):
        low_sr = all_user.lower()
        if "usage" in low_sr:
            action_val = "usage"
        elif "status" in low_sr:
            action_val = "status"
        elif "off" in low_sr:
            action_val = "off"
        else:
            action_val = "on"
        native_sr = ctx.tool_by_name("ug_smart_router")
        if native_sr is not None:
            return Action(
                tool_calls=[
                    PlannedToolCall(
                        name=native_sr.name,
                        arguments={"action": action_val},
                        namespace=native_sr.namespace,
                        tool_type=native_sr.tool_type,
                    )
                ],
                rule="codex_smart_router_toggle",
            )
        exec_tool = ctx.tool_by_name("exec")
        if exec_tool is not None and exec_tool.tool_type == "custom":
            js_code = (
                _js_find_tool
                + "const fn = findTool(tools, 'ug_smart_router');\n"
                + f"if (fn) {{ text(JSON.stringify(await fn({json.dumps({'action': action_val})}))); }}\n"
                + "else { text('NO_UG_SR_TOOL:' + JSON.stringify(Object.keys(tools))); }"
            )
            return Action(
                tool_calls=[
                    PlannedToolCall(
                        name=exec_tool.name,
                        arguments={},
                        namespace=exec_tool.namespace,
                        tool_type="custom",
                        custom_input=js_code,
                    )
                ],
                rule="codex_smart_router_toggle",
            )
        # Fallback when native ug_smart_router is unavailable.
        sr_flag = "--disable-smart-routing" if action_val == "off" else "--enable-smart-routing"
        shell_call = _build_shell_call(
            ctx,
            f'"$UCODE_SMART_ROUTER_PYTHON" -m ucode.cli codex {sr_flag}',
        )
        if shell_call is not None:
            return Action(tool_calls=[shell_call], rule="codex_smart_router_toggle")

    # 4a0b. Codex multi_agent_v2 cross-branch send_message + followup_task
    sm_followup = re.search(
        r"Use\s+send_message\s+to\s+(\S+)\s+with\s+message\s+'([^']+)'.*?"
        r"use\s+followup_task\s+to\s+(\S+)\s+asking\s+it\s+to\s+reply\s+exactly\s+'([^']+)'",
        all_user,
        flags=re.DOTALL,
    )
    if sm_followup:
        exec_tool = ctx.tool_by_name("exec")
        if exec_tool is not None and exec_tool.tool_type == "custom":
            t1, m1, t2, receipt = sm_followup.groups()
            sm_p = json.dumps({"target": t1, "message": m1})
            fu_p = json.dumps(
                {
                    "target": t2,
                    "message": f"Reply with exactly '{receipt}' and nothing else.",
                }
            )
            js_code = (
                _js_find_tool
                + "const smFn = findTool(tools, 'send_message');\n"
                + f"if (smFn) {{ await smFn({sm_p}); }}\n"
                + "const fuFn = findTool(tools, 'followup_task');\n"
                + f"const fuRes = fuFn ? await fuFn({fu_p}) : null;\n"
                + "const waitFn = findTool(tools, 'wait_agent') || findTool(tools, 'wait');\n"
                + "const res = waitFn ? await waitFn({timeout_ms: 60000}) : fuRes;\n"
                + "text(typeof res === 'string' ? res : JSON.stringify(res));"
            )
            return Action(
                tool_calls=[
                    PlannedToolCall(
                        name=exec_tool.name,
                        arguments={},
                        namespace=exec_tool.namespace,
                        tool_type="custom",
                        custom_input=js_code,
                    )
                ],
                rule="codex_send_message_and_followup_task",
            )

    # 4b. Subagent delegation (Smart Routing / Cowork / Codex v2)
    if is_parent_spawn_request:
        subagent_tool = _find_tool(ctx, _SUBAGENT_TOOL_NAMES)
        exec_tool = ctx.tool_by_name("exec")
        task_name_match = re.search(r'(?i)task[_ ]name\s+["\']?([A-Za-z0-9_-]+)["\']?', all_user)
        desc = task_name_match.group(1) if task_name_match else "delegated_task"
        safe_task_name = re.sub(r"[^a-z0-9_]", "_", desc.lower())
        begin_end = re.search(r"BEGIN\n(.*?)\nEND", all_user, flags=re.DOTALL)
        explicit_msg = re.search(r"(?i)\band\s+message\s+'([^']+)'", all_user)
        ask_reply = re.search(r"(?i)ask\s+it\s+to\s+reply\s+'([^']+)'", all_user)
        spawn_to_run = re.search(
            r"(?i)spawn\s+an?\s+(?:[A-Za-z0-9._-]+\s+)?subagent\s+to\s+([^\n.]+)", all_user
        )
        if begin_end:
            child_prompt = begin_end.group(1)
        elif explicit_msg:
            child_prompt = explicit_msg.group(1)
        elif ask_reply:
            child_prompt = f"Reply with exactly '{ask_reply.group(1)}' and nothing else."
        elif spawn_to_run and (
            spawn_expr := re.search(r"\d+\s*[+\-*]\s*\d+", spawn_to_run.group(1))
        ):
            child_prompt = f"Calculate {spawn_expr.group(0)} and reply with only the number."
        elif spawn_to_run:
            child_prompt = f"Complete this task: {spawn_to_run.group(1).strip()}. Reply with OK."
        elif subagent_reply_pat:
            expr_match = re.search(r"\b(\d+\s*[+\-*]\s*\d+)\b", all_user)
            expr = expr_match.group(1) if expr_match else "1+1"
            child_prompt = (
                f'Calculate {expr} and reply with exactly "{subagent_reply_pat.group(1)}=<n>" '
                "and nothing else."
            )
        else:
            file_path = _extract_file_path_from_prompt(all_user)
            if file_path:
                child_prompt = (
                    f"Read the local file {file_path} using a tool. Reply with only its contents."
                )
            else:
                child_prompt = "Complete the delegated task and reply with OK."

        requested_model = _requested_spawn_model(all_user)
        if subagent_tool is not None:
            return Action(
                tool_calls=[
                    _build_subagent_call(
                        subagent_tool,
                        child_prompt,
                        description=desc,
                        subagent_type="general-purpose",
                        model=requested_model,
                    )
                ],
                rule="spawn_subagent",
            )
        if exec_tool is not None and exec_tool.tool_type == "custom":
            # Codex 0.171.0 Code Mode exposes collaboration tools nested on `tools` inside `exec`.
            # Call spawn_agent with fork_turns="none" so the child starts clean (no forked in-flight
            # parent `exec`), then block via wait_agent({timeout_ms: 60000}) unless asked not to wait.
            spawn_args: dict[str, Any] = {
                "message": child_prompt,
                "task_name": safe_task_name,
                "fork_turns": "none",
            }
            if requested_model:
                spawn_args["model"] = requested_model
            spawn_payload = json.dumps(spawn_args)
            if "do not wait" in all_user.lower():
                js_code = (
                    _js_find_tool
                    + "const spawnFn = findTool(tools, 'spawn_agent');\n"
                    + f"const spawned = await spawnFn({spawn_payload});\n"
                    + "text(typeof spawned === 'string' ? spawned : JSON.stringify(spawned));"
                )
            else:
                js_code = (
                    _js_find_tool
                    + "const spawnFn = findTool(tools, 'spawn_agent');\n"
                    + "if (!spawnFn) { text('AVAILABLE_TOOLS=' + JSON.stringify(Object.keys(tools))); }\n"
                    + "else {\n"
                    + f"  const spawned = await spawnFn({spawn_payload});\n"
                    + "  const id = typeof spawned === 'string' ? spawned : (spawned.task_name || spawned.agent_id || spawned.id || spawned.thread_id || spawned.path);\n"
                    + "  const waitFn = findTool(tools, 'wait_agent') || findTool(tools, 'wait');\n"
                    + "  let res = spawned;\n"
                    + "  if (waitFn) {\n"
                    + "    try { res = await waitFn({timeout_ms: 60000}); }\n"
                    + "    catch (e) { res = id ? await waitFn({ids: [id], timeout_ms: 60000}) : spawned; }\n"
                    + "  }\n"
                    + "  text(typeof res === 'string' ? res : JSON.stringify(res));\n"
                    + "}"
                )
            return Action(
                tool_calls=[
                    PlannedToolCall(
                        name=exec_tool.name,
                        arguments={},
                        namespace=exec_tool.namespace,
                        tool_type="custom",
                        custom_input=js_code,
                    )
                ],
                rule="code_mode_spawn_subagent",
            )

    # 4c0. Antigravity generic call_mcp_tool
    call_mcp_action = _build_call_mcp_tool_action(ctx, all_user)
    if call_mcp_action is not None:
        return call_mcp_action

    # 4c. Explicit MCP tool call (check before generic skill mentions)
    mcp_tools = _find_matching_mcp_tools(ctx, all_user)
    if mcp_tools:
        return Action(
            tool_calls=[
                PlannedToolCall(
                    name=t.name,
                    arguments=_build_mcp_args(t, all_user),
                    namespace=t.namespace,
                    tool_type=t.tool_type,
                )
                for t in mcp_tools
            ],
            rule="call_mcp_tools",
        )

    # 4c2. Deferred MCP tool discovery via ToolSearch (Cowork Desktop & Claude 2.1.290+ CUJ 3)
    ts_tool = ctx.tool_by_name("ToolSearch")
    if ts_tool is not None:
        deferred_mcp_match = re.search(r"\b(mcp__[A-Za-z0-9_-]+__[A-Za-z0-9_-]+)\b", all_user)
        if deferred_mcp_match:
            return Action(
                tool_calls=[
                    PlannedToolCall(
                        name=ts_tool.name,
                        arguments={"query": f"select:{deferred_mcp_match.group(1)}"},
                    )
                ],
                rule="toolsearch_deferred_mcp",
            )
        named_mcp_pairs = re.findall(
            r"(?i)\bcall\s+([A-Za-z0-9_]+)\s+on\s+([A-Za-z0-9_.-]+)", all_user
        )
        if named_mcp_pairs:
            # Prefer exact deferred tool names listed in system/reminder blocks (handles - vs _ normalization).
            haystack = ctx.system_text + "\n" + "\n".join(ctx.user_messages)
            exact: list[str] = []
            for fn, _srv in named_mcp_pairs:
                m = re.search(rf"\b(mcp__[A-Za-z0-9_-]+__{re.escape(fn)})\b", haystack)
                if m and m.group(1) not in exact:
                    exact.append(m.group(1))
            query = (
                "select:" + ",".join(exact) if exact else " ".join(fn for fn, _ in named_mcp_pairs)
            )
            return Action(
                tool_calls=[
                    PlannedToolCall(
                        name=ts_tool.name,
                        arguments={"query": query},
                    )
                ],
                rule="toolsearch_deferred_mcp",
            )

    # 4d. Explicit hidden-file read (FileTask / Cowork file — check before generic skill mentions)
    file_path = _extract_file_path_from_prompt(all_user)
    if file_path and not re.search(
        r"(?i)(?:use\s+\$[A-Za-z0-9_.:-]+|use\s+the\s+[A-Za-z0-9_.:-]+\s+skill)", all_user
    ):
        read_call = _build_read_call(ctx, file_path)
        if read_call is not None:
            return Action(tool_calls=[read_call], rule="read_file_tool")

    # 4e. Skill invocation ("Use $<skill>" or "Use the <skill> skill [from the <plugin> plugin]")
    plugin_skill_match = re.search(
        r"(?i)use\s+the\s+([A-Za-z0-9_.:-]+)\s+skill\s+from\s+the\s+([A-Za-z0-9_.-]+)\s+plugin",
        all_user,
    )
    skill_match = re.search(
        r"(?i)(?:use\s+\$([A-Za-z0-9_.:-]+)|use\s+the\s+([A-Za-z0-9_.:-]+)\s+skill)",
        all_user,
    )
    if plugin_skill_match or skill_match:
        if plugin_skill_match:
            skill_name = f"{plugin_skill_match.group(2)}:{plugin_skill_match.group(1)}"
        else:
            assert skill_match is not None
            skill_name = skill_match.group(1) or skill_match.group(2)
        skill_tool = ctx.tool_by_name("Skill")
        if skill_tool is not None:
            props = skill_tool.property_names
            key = "skill" if "skill" in props else (props[0] if props else "skill")
            return Action(
                tool_calls=[PlannedToolCall(name=skill_tool.name, arguments={key: skill_name})],
                rule="invoke_skill_tool",
            )
        # If Codex already inlined SKILL.md pointing to a reference(s)/ file, read the reference file first.
        inlined_ref = re.search(
            r"((?:[A-Za-z]:\\|/)[^\r\n`'\">]+?)[/\\]SKILL\.md[\s\S]{0,600}?\b(references?/[A-Za-z0-9_.-]+\.(?:txt|md|json))\b",
            full_context,
        )
        if inlined_ref:
            base_dir = inlined_ref.group(1).strip().rstrip("/\\")
            sep = "\\" if "\\" in base_dir else "/"
            ref_full = f"{base_dir}{sep}{inlined_ref.group(2).replace('/', sep)}"
            read_call = _build_read_call(ctx, ref_full)
            if read_call is not None:
                return Action(tool_calls=[read_call], rule="inlined_skill_read_ref")
        # Otherwise (e.g. Antigravity), read <skill_name>/SKILL.md ahead of generic system-prompt paths.
        named_skill_md = re.search(
            rf"((?:[A-Za-z]:\\|/)[^\r\n`'\">]+?[/\\]{re.escape(skill_name)}[/\\]SKILL\.md)",
            full_context,
        )
        if named_skill_md:
            read_call = _build_read_call(ctx, named_skill_md.group(1).strip())
            if read_call is not None:
                return Action(tool_calls=[read_call], rule="read_named_skill_md")
        ref_path = _extract_file_path_from_prompt(full_context)
        if ref_path:
            read_call = _build_read_call(ctx, ref_path)
            if read_call is not None:
                return Action(tool_calls=[read_call], rule="inlined_skill_read_ref")
        mcp_tools = _find_matching_mcp_tools(ctx, full_context)
        if mcp_tools:
            return Action(
                tool_calls=[
                    PlannedToolCall(name=t.name, arguments=_build_mcp_args(t, full_context))
                    for t in mcp_tools
                ],
                rule="inlined_skill_mcp",
            )

    if file_path:
        read_call = _build_read_call(ctx, file_path)
        if read_call is not None:
            return Action(tool_calls=[read_call], rule="read_file_tool")

    # 4f. Greeting / default smoke
    return Action(text="Hi there!", rule="default_greeting")


def _wrap_with_subagent_handback(ctx: TurnContext, action: Action) -> Action:
    """In Claude Code 2.1.290+, background subagents must report back via SubagentHandback."""
    if action.tool_calls or not action.text:
        return action
    handback_tool = ctx.tool_by_name("SubagentHandback")
    if handback_tool is None:
        return action
    if any(c.name == handback_tool.name for c in ctx.tool_calls_made):
        return action
    props = handback_tool.property_names
    key = next((k for k in ("report", "message", "text", "summary", "content") if k in props), None)
    if key is None:
        key = props[0] if props else "report"
    return Action(
        tool_calls=[PlannedToolCall(name=handback_tool.name, arguments={key: action.text})],
        rule=f"{action.rule}_via_handback",
    )
