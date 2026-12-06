"""Ergonomic Python client for the loopback Mock LLM & Offline Gateway control API.

Allows any integration or E2E test to declaratively script LLM turns, configure
offline workspace catalogs/configs/MCP tools, revoke PATs, and assert zero blocked
outbound network calls — using stdlib urllib over loopback 127.0.0.1.
"""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Any

from scripts.mock_llm.rules import DeclarativeRule, TurnActionSpec, TurnMatcher


class RuleBuilder:
    """Fluent builder for declarative turn rules."""

    def __init__(
        self,
        client: MockLlmClient | None,
        matcher: TurnMatcher,
        *,
        name: str = "test_rule",
        once: bool = False,
        priority: int = 10,
    ) -> None:
        self._client = client
        self._matcher = matcher
        self._name = name
        self._once = once
        self._priority = priority

    def _finish(self, action: TurnActionSpec) -> DeclarativeRule:
        rule = DeclarativeRule(
            name=self._name,
            matcher=self._matcher,
            action=action,
            once=self._once,
            priority=self._priority,
        )
        if self._client is not None:
            self._client.add_rule(rule)
        return rule

    def reply(self, text: str, *, wrap_subagent_handback: bool = True) -> DeclarativeRule:
        return self._finish(
            TurnActionSpec(
                kind="reply",
                text=text,
                wrap_subagent_handback=wrap_subagent_handback,
            )
        )

    def reply_from_tool_result(
        self,
        *,
        strip_line_numbers: bool = True,
        wrap_subagent_handback: bool = True,
    ) -> DeclarativeRule:
        return self._finish(
            TurnActionSpec(
                kind="reply_from_tool_result",
                strip_line_numbers=strip_line_numbers,
                wrap_subagent_handback=wrap_subagent_handback,
            )
        )

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        namespace: str | None = None,
    ) -> DeclarativeRule:
        call: dict[str, Any] = {"name": name, "arguments": arguments or {}}
        if namespace is not None:
            call["namespace"] = namespace
        return self._finish(TurnActionSpec(kind="tool_calls", tool_calls=(call,)))

    def call_tools(self, calls: list[dict[str, Any]]) -> DeclarativeRule:
        return self._finish(
            TurnActionSpec(kind="tool_calls", tool_calls=tuple(dict(c) for c in calls))
        )

    def call_custom_tool(
        self,
        name: str,
        custom_input: str,
        *,
        namespace: str | None = None,
    ) -> DeclarativeRule:
        call: dict[str, Any] = {"name": name, "custom_input": custom_input, "tool_type": "custom"}
        if namespace is not None:
            call["namespace"] = namespace
        return self._finish(TurnActionSpec(kind="custom_tool_call", tool_calls=(call,)))


def when(
    *,
    name: str = "step",
    once: bool = False,
    priority: int = 10,
    protocol: str | None = None,
    model_contains: str | None = None,
    model_regex: str | None = None,
    user_contains: str | None = None,
    user_regex: str | None = None,
    system_contains: str | None = None,
    system_regex: str | None = None,
    has_tool: str | None = None,
    tool_result_from: str | None = None,
    tool_result_contains: str | None = None,
    tool_result_regex: str | None = None,
    has_tool_results: bool | None = None,
    tool_results_count: int | None = None,
) -> RuleBuilder:
    """Build a standalone DeclarativeRule (useful inside `mock_llm.script(...)`)."""
    return RuleBuilder(
        None,
        TurnMatcher(
            protocol=protocol,
            model_contains=model_contains,
            model_regex=model_regex,
            user_contains=user_contains,
            user_regex=user_regex,
            system_contains=system_contains,
            system_regex=system_regex,
            has_tool=has_tool,
            tool_result_from=tool_result_from,
            tool_result_contains=tool_result_contains,
            tool_result_regex=tool_result_regex,
            has_tool_results=has_tool_results,
            tool_results_count=tool_results_count,
        ),
        name=name,
        once=once,
        priority=priority,
    )


class MockLlmClient:
    """HTTP control client targeting a running LoopbackMockLlmServer on 127.0.0.1."""

    def __init__(self, base_url: str | None = None) -> None:
        resolved = (base_url or os.environ.get("UG_MOCK_LLM_URL", "")).strip().rstrip("/")
        if not resolved:
            raise ValueError("MockLlmClient requires base_url or UG_MOCK_LLM_URL")
        self.base_url = resolved
        # Bypass any HTTPS_PROXY when talking to 127.0.0.1 control API.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        with self._opener.open(req, timeout=10.0) as resp:
            raw = resp.read()
            return json.loads(raw.decode("utf-8")) if raw else {}

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/__ug_mock_llm_health")

    def reset(
        self, *, use_defaults: bool | None = None, reset_catalog: bool = False
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"reset_catalog": reset_catalog}
        if use_defaults is not None:
            body["use_defaults"] = use_defaults
        return self._request("POST", "/__ug_mock/reset", body)

    def add_rule(self, rule: DeclarativeRule) -> dict[str, Any]:
        return self._request("POST", "/__ug_mock/rules", rule.to_dict())

    def script(self, *steps: DeclarativeRule) -> dict[str, Any]:
        return self._request("POST", "/__ug_mock/script", {"steps": [s.to_dict() for s in steps]})

    def when(
        self,
        *,
        name: str = "test_rule",
        once: bool = False,
        priority: int = 10,
        **matcher_kwargs: Any,
    ) -> RuleBuilder:
        return RuleBuilder(
            self,
            TurnMatcher(**matcher_kwargs),
            name=name,
            once=once,
            priority=priority,
        )

    def state(self) -> dict[str, Any]:
        return self._request("GET", "/__ug_mock/state")

    def calls(self, *, endpoint_group: str | None = None) -> list[dict[str, Any]]:
        data = self._request("GET", "/__ug_mock/calls")
        rows = data.get("calls") or []
        if endpoint_group:
            return [r for r in rows if r.get("endpoint_group") == endpoint_group]
        return rows

    def blocked_outbound_calls(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/__ug_mock/blocked")
        return data.get("blocked") or []

    def assert_no_blocked_outbound(self) -> None:
        blocked = self.blocked_outbound_calls()
        assert not blocked, f"Unexpected blocked outbound network attempts: {blocked}"

    def set_coding_agent_config(
        self, workspace_host: str, config: dict[str, Any] | None
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/__ug_mock/catalog/coding-agent-config",
            {"workspace_host": workspace_host, "config": config},
        )

    def set_mcp_tool_response(
        self, server_name: str, tool_name: str, response: Any
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/__ug_mock/catalog/mcp-tool",
            {"server_name": server_name, "tool_name": tool_name, "response": response},
        )

    def revoke_token(self, token: str) -> dict[str, Any]:
        return self._request("POST", "/__ug_mock/tokens/revoke", {"token": token})

    def allow_token(self, token: str) -> dict[str, Any]:
        return self._request("POST", "/__ug_mock/tokens/allow", {"token": token})
