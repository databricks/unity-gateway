"""A deterministic subprocess at the agent boundary, not an LLM substitute in live tests."""

import json
import os
import sys
import time
from pathlib import Path

prompt = sys.stdin.read()
tags = json.loads(os.environ["UG_HEADERS"].partition(": ")[2])
arm = tags["demo_arm"]
session = "fixture-" + arm + "-" + tags["demo_task"]


def emit(event):
    print(json.dumps({"session_id": session, **event}), flush=True)


if "--startup-delay" in sys.argv:
    time.sleep(0.2)
if "--startup-markers" in sys.argv:
    markers = Path(sys.argv[sys.argv.index("--startup-markers") + 1])
    markers.mkdir(parents=True, exist_ok=True)
    (markers / arm).write_text("initialized")
plugins, agents = [], []
if arm == "on" and "--no-routing-proof" not in sys.argv:
    plugin = Path.cwd().parent / "claude-v2-fixture" / "plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "ug-smart-router"}))
    (plugin / "agents").mkdir()
    (plugin / "agents" / "worker.md").write_text("Fixture routing role.")
    disabled = "--routing-disabled" in sys.argv
    (plugin.parent / "env.json").write_text(
        json.dumps(
            {"ENABLE_SMART_ROUTING_V2": "0", "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0"}
            if disabled
            else {}
        )
    )
    (plugin.parent / "env.validation.json").write_text(json.dumps({"routing_disabled": disabled}))
    plugins, agents = [{"name": "ug-smart-router", "path": str(plugin)}], ["ug-smart-router:worker"]
emit(
    {
        "type": "system",
        "subtype": "init",
        "cwd": str(Path.cwd()),
        "plugins": plugins,
        "agents": agents,
    }
)
if (
    arm == "on"
    and plugins
    and "--loaded-only" not in sys.argv
    and "--routing-disabled" not in sys.argv
):
    canary = plugin.parent.parent / "claude-smart-routing-canary.json"
    canary.write_text(
        json.dumps({"session_id": session, "model": "system.ai.main", "at": time.time()})
    )
if "--barrier" in sys.argv:
    barrier = Path(sys.argv[sys.argv.index("--barrier") + 1])
    barrier.mkdir(parents=True, exist_ok=True)
    (barrier / arm).write_text("ready")
    deadline = time.monotonic() + 5
    while not (barrier / ("off" if arm == "on" else "on")).exists():
        if time.monotonic() > deadline:
            raise SystemExit("The two demo arms did not overlap.")
        time.sleep(0.01)
if "--silent" in sys.argv:
    time.sleep(30)
    raise SystemExit(0)
Path("answer.py").write_text("def answer():\n    return 42\n")
usage = {
    "input_tokens": 100,
    "output_tokens": 20,
    "cache_read_input_tokens": 10,
    "cache_creation_input_tokens": 15,
    "cache_creation": {"ephemeral_5m_input_tokens": 5, "ephemeral_1h_input_tokens": 10},
}
model = "system.ai.cheap" if arm == "on" else "system.ai.main"
if "--unpriced" in sys.argv:
    usage["mystery_tokens"] = 8
if "--expensive" in sys.argv:
    usage["output_tokens"] = 10000000
if "--partial-expensive" in sys.argv:
    emit(
        {
            "type": "stream_event",
            "event": {
                "type": "message_start",
                "message": {
                    "id": "root",
                    "model": "system.ai.main",
                    "usage": {**usage, "output_tokens": 1},
                },
            },
        }
    )
    emit(
        {
            "type": "stream_event",
            "event": {"type": "message_delta", "usage": {"output_tokens": 10000000}},
        }
    )
    time.sleep(60)

spawn = {
    "type": "tool_use",
    "id": "spawn-1",
    "name": "Agent",
    "input": {"subagent_type": "worker", "model": model, "description": "Fix the answer"},
}
emit(
    {
        "type": "assistant",
        "message": {
            "id": "root",
            "model": "system.ai.main",
            "usage": usage,
            "content": [spawn]
            if "--no-spawns" not in sys.argv
            else [{"type": "text", "text": "Fixed."}],
        },
    }
)
child = {
    "type": "assistant",
    "parent_tool_use_id": "spawn-1",
    "message": {
        "id": "child",
        "model": model,
        "usage": usage,
        "content": [{"type": "text", "text": "Fixed."}],
    },
}
if "--no-spawns" not in sys.argv:
    emit(child)
    emit(child)
    emit(
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "spawn-1",
                        "content": "Completed child task.",
                    }
                ]
            },
            "tool_use_result": {"status": "completed"},
        }
    )
model_usage = {}
for served_model in ["system.ai.main"] if "--no-spawns" in sys.argv else ["system.ai.main", model]:
    row = model_usage.setdefault(
        served_model,
        dict.fromkeys(
            ["inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens"], 0
        ),
    )
    for target, source in [
        ("inputTokens", "input_tokens"),
        ("outputTokens", "output_tokens"),
        ("cacheReadInputTokens", "cache_read_input_tokens"),
        ("cacheCreationInputTokens", "cache_creation_input_tokens"),
    ]:
        row[target] += usage.get(source, 0)
emit({"type": "result", "subtype": "success", "total_cost_usd": 999, "modelUsage": model_usage})
