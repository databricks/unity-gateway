"""Thin MockLlmEngine facade wiring pure protocol wire codecs (`wire.py`) to `RuleEngine` (`rules.py`).

Tests can drive `MockLlmEngine` declaratively via `engine.rules` (or over HTTP via
`MockLlmClient`), while existing unmodified E2E tests continue to fall back to the
composable default rule pack (`default_rules.py`) unless `use_defaults=False`.
"""

from __future__ import annotations

import json
from typing import Any

from scripts.mock_llm.default_rules import (
    _clean_file_tool_output,
    _extract_file_path_from_prompt,
    plan_action,
)
from scripts.mock_llm.rules import DeclarativeRule, RuleEngine, TurnActionSpec, TurnMatcher
from scripts.mock_llm.wire import (
    Action,
    MockResponse,
    PlannedToolCall,
    ToolCallRecord,
    ToolResultRecord,
    ToolSpec,
    TurnContext,
    classify_inference_endpoint,
    parse_request,
    render_response,
)

__all__ = [
    "Action",
    "DeclarativeRule",
    "MockLlmEngine",
    "MockResponse",
    "PlannedToolCall",
    "RuleEngine",
    "ToolCallRecord",
    "ToolResultRecord",
    "ToolSpec",
    "TurnActionSpec",
    "TurnContext",
    "TurnMatcher",
    "_clean_file_tool_output",
    "_extract_file_path_from_prompt",
    "classify_inference_endpoint",
    "plan_action",
]


class MockLlmEngine:
    """Handles LLM wire requests across Anthropic, OpenAI Responses/Chat, and Gemini."""

    def __init__(
        self,
        *,
        rules: RuleEngine | None = None,
        use_defaults: bool = True,
    ) -> None:
        self.rules = rules if rules is not None else RuleEngine(use_defaults=use_defaults)

    def handle(
        self,
        protocol: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> MockResponse:
        if protocol == "anthropic_count_tokens":
            approx = max(16, len(body) // 4)
            return MockResponse(
                status_code=200,
                headers=[("Content-Type", "application/json")],
                body=json.dumps({"input_tokens": approx}).encode(),
                summary={"protocol": protocol, "input_tokens": approx},
            )

        try:
            payload: dict[str, Any] = json.loads(body.decode("utf-8")) if body else {}
            if not isinstance(payload, dict):
                payload = {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {}

        ctx = parse_request(protocol, path, payload, headers)
        if ctx is None:
            return MockResponse(
                status_code=501,
                headers=[("Content-Type", "application/json")],
                body=json.dumps({"error": f"Unsupported mock protocol: {protocol}"}).encode(),
                summary={"protocol": protocol, "error": "unsupported"},
            )

        action = self.rules.plan(ctx)
        resp = render_response(protocol, ctx, action, payload, headers)
        resp.summary.update(
            {
                "model": ctx.model,
                "tool_count": len(ctx.tools),
                "tool_names": [t.name for t in ctx.tools[:8]],
                "tool_results_count": len(ctx.tool_results),
                "planned_tools": [c.name for c in action.tool_calls],
                "reply_preview": (action.text or "")[:120],
            }
        )
        return resp
