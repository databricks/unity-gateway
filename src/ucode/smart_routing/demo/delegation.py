"""One explicit worker per ticket followed by the same main-model review on each side."""

from __future__ import annotations

from ucode.smart_routing.demo.content import DemoTask, executable


def agent_command(harness: str, model: str, task: DemoTask, *, review: bool) -> list[str]:
    # Use the installed UG profile as-is. Native startup cannot race a configure
    # process in another arm. Nested delegation would make the comparison ambiguous.
    if harness == "claude":
        from ucode.agents.claude import CLAUDE_SETTINGS_PATH
        from ucode.smart_routing.routing import claude_discovery_model_id

        return [
            executable("claude"),
            "-p",
            "--settings",
            str(CLAUDE_SETTINGS_PATH),
            "--model",
            claude_discovery_model_id(model),
            "--effort",
            "low",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--output-format",
            "stream-json",
            "--include-partial-messages",
            "--verbose",
            "--max-turns",
            str(10 if review else task.max_turns),
            "--permission-mode",
            "acceptEdits",
            "--tools",
            "Read,Edit,Write,Glob,Grep,Bash",
            "--allowedTools",
            "Bash(python:*)",
            "Bash(python3:*)",
            "Bash(git diff:*)",
            "Bash(git status:*)",
        ]
    if harness == "codex":
        return [
            executable("codex"),
            "exec",
            "--profile",
            "ucode",
            "--model",
            model,
            "--json",
            "--ephemeral",
            "--sandbox",
            "workspace-write",
            "-c",
            "features.multi_agent=false",
            "-c",
            "features.multi_agent_v2=false",
            "-c",
            'model_reasoning_effort="low"',
            "-",
        ]
    raise ValueError(f"Unsupported agent: {harness}")


def combine_usage(first: dict, second: dict) -> dict:
    models: dict = {}
    cost = first["known_cost_usd"] + second["known_cost_usd"]
    for stage in (first, second):
        for model, usage in stage["models"].items():
            entry = models.setdefault(model, {"tokens": {}, "known_cost_usd": 0.0})
            entry["known_cost_usd"] += usage["known_cost_usd"]
            for key, value in usage["tokens"].items():
                entry["tokens"][key] = entry["tokens"].get(key, 0) + value
    partial = first["partial"] or second["partial"]
    return {
        "known_cost_usd": cost,
        "cost_usd": None if partial else cost,
        "models": models,
        "partial": partial,
        "warnings": first["warnings"] + second["warnings"],
        "unpriced": first["unpriced"] + second["unpriced"],
        "tokens": first["tokens"] + second["tokens"],
        "accounting_source": "worker_and_review",
    }
