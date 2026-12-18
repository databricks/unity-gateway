"""Session-local MCP footer for Codex's experimental status line providers."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, TextIO

from ucode.constants import AGENT_CODEX, ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR
from ucode.os_compatibility import subprocess_cross_os
from ucode.smart_routing import codex_savings
from ucode.smart_routing.config import subagent_model_visible
from ucode.smart_routing.session_env import (
    AUTO_MODEL,
    SESSION_ENV_VAR,
    auto_state_path,
    effective_environment,
    read_validation_result,
    session_routing_enabled,
    validation_dismissed_path,
    validation_result_path,
    validation_warning,
)

SERVER_NAME = "ug-smart-router-statusline"
TOOL_NAME = "statusline"
RESOURCE_URI = "ui://ug-smart-router/footer"
LOGS_DETAILS_HINT = "($smart-router logs for details)"
VALIDATION_PENDING_SECONDS = 11
STATE_META_KEY = "com.openai/codex-statusline-state"
TOOL = {
    "name": TOOL_NAME,
    "title": "Unity Gateway Smart Router",
    "description": "Show this session's Smart Router state in the Codex footer.",
    "inputSchema": {"type": "object", "properties": {}},
    "annotations": {"readOnlyHint": True},
    "_meta": {
        "ui": {"visibility": ["app"]},
        "openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": RESOURCE_URI}]},
    },
}


def launch_config(controls: Path) -> dict:
    env = {SESSION_ENV_VAR: str(controls)}
    if ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR in os.environ:
        env[ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR] = os.environ[
            ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR
        ]
    return {
        "features.tui_extensions_statusline": True,
        "tui.status_line_provider": {"server": SERVER_NAME, "tool": TOOL_NAME},
        "mcp_servers": {
            SERVER_NAME: {
                "command": sys.executable,
                "args": ["-P", "-X", "utf8", "-m", __name__],
                "env": env,
                "enabled": True,
            }
        },
    }


def tui_config(config: dict) -> dict:
    # The remote TUI forwards its whole features table, replacing the app-server's overrides.
    return {
        key: value
        for key, value in config.items()
        if key in ("features", "tui.status_line_provider") or key.startswith("features.")
    }


def _object(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value: str, color: str) -> dict:
    return {"type": "text", "props": {"color": color}, "children": [value]}


def _router_indicator(
    label: str | None, background: str = "#808080", notes: list[str] | None = None
) -> dict:
    if label == "UNKNOWN":
        return _text("smart router UNKNOWN", "yellow")
    children = [_text("smart router", "primary")]
    if label is not None:
        children.append(
            {
                "type": "row",
                "props": {"gap": 0, "background": background},
                "children": [
                    {
                        "type": "text",
                        "props": {"color": "black", "weight": "bold"},
                        "children": [f" {label} "],
                    }
                ],
            }
        )
    children += [_text(note, "yellow") for note in notes or []]
    return {"type": "row", "props": {"gap": 1}, "children": children}


def _validation_pending(result: dict[str, Any] | None, result_path: Path) -> bool:
    if result is None or result.get("pending") is not True:
        return False
    try:
        age = time.time() - result_path.stat().st_mtime
    except OSError:
        return False
    return age < VALIDATION_PENDING_SECONDS


def _validation_indicator(path: Path, enabled: bool) -> tuple[dict, bool]:
    """Return the routing indicator and whether its snapshot permits savings."""
    result = read_validation_result(path)
    if _validation_pending(result, validation_result_path(path)):
        return _router_indicator(None), False
    warning = validation_warning(result)
    shown = None if validation_dismissed_path(path).exists() else warning
    if warning is not None and result is not None and result.get("routing_disabled") is True:
        return (
            _router_indicator("ERROR", "yellow", [*([shown] if shown else []), LOGS_DETAILS_HINT]),
            False,
        )
    indicator = _router_indicator("ON", "green") if enabled else _router_indicator("OFF")
    return indicator, enabled and warning is None


def _savings_indicator(controls: Path, thread_id: object) -> dict | None:
    if codex_savings.enabled(controls) is not True:
        return None
    try:
        estimate = json.loads(codex_savings.footer_path(controls).read_text(encoding="utf-8"))
        if not isinstance(estimate, dict):
            return None
        expires = estimate.get("expires_at")
        if (
            estimate.get("thread_id") != thread_id
            or not isinstance(expires, (int, float))
            or not math.isfinite(expires)
            or expires <= time.time()
        ):
            return None
        segment = estimate["savings"]
        if (
            not isinstance(segment, dict)
            or type(segment.get("saved")) is not bool
            or not all(isinstance(segment.get(k), str) for k in ("amount", "percent"))
        ):
            return None
        saving = segment["saved"]
        label = "est. saved" if saving else "est. extra cost"
        return _text(
            f"{label} {segment['amount']} ({segment['percent']} vs main model)",
            "green" if saving else "yellow",
        )
    except (OSError, UnicodeError, ValueError, KeyError, TypeError):
        return None


def _subagents_indicator(controls: Path, thread_id: object) -> dict | None:
    if not isinstance(thread_id, str) or not thread_id:
        return None
    try:
        records = json.loads(controls.with_suffix(".subagents.json").read_text(encoding="utf-8"))
        if not isinstance(records, dict):
            return None
        rows = []
        for child in records.values():
            if (
                not isinstance(child, dict)
                or child.get("parent") != thread_id
                or child.get("running") is not True
            ):
                continue
            name, model, started = child.get("name"), child.get("model"), child.get("started")
            if (
                not isinstance(name, str)
                or not isinstance(started, (int, float))
                or not math.isfinite(started)
            ):
                continue
            elapsed = max(0, int(time.time() - started))
            rows.append(
                (
                    " ".join(name.split())[:24],
                    " ".join(model.split())[:80] if isinstance(model, str) and model else "",
                    f"{elapsed}s" if elapsed < 60 else f"{elapsed // 60}m",
                )
            )
        if rows:
            visible = subagent_model_visible(
                effective_environment(agent=AGENT_CODEX, strict=True, retry=False)
            )
            entries = [
                " ".join(filter(None, (name, model if visible else "", elapsed)))
                for name, model, elapsed in rows
            ]
            noun = "subagent" if len(entries) == 1 else "subagents"
            return _text(f"{len(entries)} {noun}: {', '.join(entries)}", "primary")
    except (OSError, UnicodeError, ValueError, TypeError, OverflowError):
        pass
    return None


def render(state: dict[str, Any]) -> dict:
    controls = os.environ.get(SESSION_ENV_VAR)
    enabled = False
    savings_allowed = False
    try:
        if not controls:
            raise ValueError("No session controls")
        path = Path(controls)
        enabled = session_routing_enabled(path, retry=False)
        indicator, savings_allowed = _validation_indicator(path, enabled)
    except (OSError, UnicodeError, ValueError):
        indicator = _router_indicator("UNKNOWN")

    thread = _object(_object(state).get("thread"))
    model = _object(thread.get("model"))
    model_name = model.get("display_name") or model.get("id") or "Codex"
    auto_active = False
    if controls and enabled:
        try:
            auto_state = json.loads(auto_state_path(Path(controls)).read_text())
            if isinstance(auto_state, dict):
                auto_active = True
                main = model.get("id")
                if main == AUTO_MODEL:
                    main = auto_state.get("model")
                model_name = f"Auto ({main})" if isinstance(main, str) and main else "Auto"
        except (OSError, ValueError):
            pass
    if model.get("reasoning_level") and not auto_active:
        model_name += " " + model["reasoning_level"]
    children = [indicator, _text(model_name, "status-model")]
    if controls and savings_allowed:
        estimate = _savings_indicator(Path(controls), thread.get("id"))
        if estimate is not None:
            children.insert(1, estimate)
    if controls:
        subagents = _subagents_indicator(Path(controls), thread.get("id"))
        if subagents is not None:
            children.append(subagents)
    cwd = _object(thread.get("workspace")).get("cwd")
    if cwd:
        path = PureWindowsPath(cwd) if "\\" in cwd else PurePosixPath(cwd)
        children.append(_text(path.name or str(path), "status-path"))
    used = _object(_object(thread.get("usage")).get("context")).get("used_percentage")
    if isinstance(used, (int, float)) and not isinstance(used, bool):
        remaining = max(0, min(100, round(100 - used)))
        children.append(_text(f"{remaining}% context left", "status-usage"))
    items = _object(_object(state).get("config")).get("statusline_items")
    if isinstance(items, list) and "git-branch" in items and isinstance(cwd, str) and cwd:
        try:
            git = shutil.which("git")
            if git:
                env = os.environ.copy()
                for key in (
                    "GIT_DIR",
                    "GIT_WORK_TREE",
                    "GIT_INDEX_FILE",
                    "GIT_COMMON_DIR",
                    "GIT_NAMESPACE",
                    "GIT_CEILING_DIRECTORIES",
                    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
                ):
                    env.pop(key, None)
                result = subprocess_cross_os.run(
                    [git, "rev-parse", "--abbrev-ref", "HEAD"],
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=0.5,
                    check=True,
                )
                branch = result.stdout.strip()
                if branch and branch != "HEAD":
                    children.append(_text(branch, "status-path"))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    separated: list = []
    for child in children:
        if separated:
            separated.append("·")
        separated.append(child)
    return {"type": "row", "props": {"gap": 1, "wrap": "wrap"}, "children": separated}


def respond(method: str, params: dict) -> dict:
    if method == "initialize":
        return {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": SERVER_NAME, "version": "1.0.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call":
        if params.get("name") != TOOL_NAME:
            raise ValueError("Unknown tool")
        return {"content": [{"type": "text", "text": f"Footer resource: {RESOURCE_URI}"}]}
    if method == "resources/list":
        return {
            "resources": [{"name": "footer", "uri": RESOURCE_URI, "mimeType": "application/json"}]
        }
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read":
        if params.get("uri") != RESOURCE_URI:
            raise ValueError("Unknown resource")
        state = params.get("_meta", {}).get(STATE_META_KEY, {})
        return {
            "contents": [
                {
                    "uri": RESOURCE_URI,
                    "mimeType": "application/json",
                    "text": json.dumps(render(state)),
                }
            ]
        }
    raise KeyError(method)


def serve(stdin: TextIO, stdout: TextIO) -> None:
    for line in stdin:
        reply: dict = {"jsonrpc": "2.0", "id": None}
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(request.get("method"), str):
                reply["error"] = {"code": -32600, "message": "Invalid request"}
            elif "id" not in request:
                continue
            else:
                reply["id"] = request["id"]
                reply["result"] = respond(request["method"], request.get("params", {}))
        except json.JSONDecodeError:
            reply["error"] = {"code": -32700, "message": "Parse error"}
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        except (TypeError, ValueError, AttributeError):
            reply["error"] = {"code": -32602, "message": "Invalid parameters"}
        stdout.write(json.dumps(reply) + "\n")
        stdout.flush()


if __name__ == "__main__":
    serve(sys.stdin, sys.stdout)
