"""Declarative per-test turn script and rule engine for MockLlmEngine.

Tests can register ordered turn scripts or predicate-matched rules either in-process
or over the loopback control API (`POST /__ug_mock/script`, `POST /__ug_mock/rules`,
`POST /__ug_mock/reset`), without editing any central heuristic code.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from typing import Any

from scripts.mock_llm.default_rules import (
    _clean_file_tool_output,
    _wrap_with_subagent_handback,
)
from scripts.mock_llm.default_rules import (
    plan_action as _default_plan_action,
)
from scripts.mock_llm.wire import Action, PlannedToolCall, TurnContext


@dataclass(frozen=True)
class TurnMatcher:
    """Declarative predicate matching a normalized TurnContext."""

    protocol: str | None = None
    model_contains: str | None = None
    model_regex: str | None = None
    user_contains: str | None = None
    user_regex: str | None = None
    system_contains: str | None = None
    system_regex: str | None = None
    has_tool: str | None = None
    tool_result_from: str | None = None
    tool_result_contains: str | None = None
    tool_result_regex: str | None = None
    has_tool_results: bool | None = None
    tool_results_count: int | None = None

    def match(self, ctx: TurnContext) -> dict[str, str] | None:
        """Return template captures dict if ctx matches, else None."""
        if self.protocol and ctx.protocol != self.protocol:
            return None
        if self.model_contains and self.model_contains.lower() not in ctx.model.lower():
            return None
        if self.model_regex and not re.search(self.model_regex, ctx.model):
            return None

        user_text = ctx.latest_user_prompt
        captures: dict[str, str] = {}
        if self.user_contains and self.user_contains.lower() not in user_text.lower():
            return None
        if self.user_regex:
            m = re.search(self.user_regex, user_text, flags=re.DOTALL)
            if not m:
                return None
            for idx, grp in enumerate(m.groups(), start=1):
                captures[f"group_{idx}"] = grp or ""
            for k, v in m.groupdict().items():
                captures[k] = v or ""

        if self.system_contains and self.system_contains.lower() not in ctx.system_text.lower():
            return None
        if self.system_regex and not re.search(self.system_regex, ctx.system_text, flags=re.DOTALL):
            return None

        if self.has_tool and ctx.tool_by_name(self.has_tool) is None:
            return None

        if self.has_tool_results is not None and bool(ctx.tool_results) != self.has_tool_results:
            return None
        if self.tool_results_count is not None and len(ctx.tool_results) != self.tool_results_count:
            return None

        last_tr = ctx.tool_results[-1] if ctx.tool_results else None
        if self.tool_result_from:
            if last_tr is None or last_tr.tool_name.lower() != self.tool_result_from.lower():
                return None
        if self.tool_result_contains:
            if last_tr is None or self.tool_result_contains.lower() not in last_tr.content.lower():
                return None
        if self.tool_result_regex:
            if last_tr is None:
                return None
            m_tr = re.search(self.tool_result_regex, last_tr.content, flags=re.DOTALL)
            if not m_tr:
                return None
            for idx, grp in enumerate(m_tr.groups(), start=1):
                captures[f"tr_group_{idx}"] = grp or ""
            for k, v in m_tr.groupdict().items():
                captures[k] = v or ""

        return captures

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> TurnMatcher:
        if not isinstance(raw, dict):
            return cls()
        allowed = set(cls.__dataclass_fields__.keys())
        return cls(**{k: v for k, v in raw.items() if k in allowed})


def _interpolate(value: Any, variables: dict[str, str]) -> Any:
    if isinstance(value, str):
        out = value
        for k, v in variables.items():
            out = out.replace("{" + k + "}", v)
        return out
    if isinstance(value, dict):
        return {k: _interpolate(v, variables) for k, v in value.items()}
    if isinstance(value, list):
        return [_interpolate(v, variables) for v in value]
    return value


@dataclass(frozen=True)
class TurnActionSpec:
    """Declarative response specification resolved against a matched TurnContext."""

    kind: str = "reply"  # "reply" | "tool_calls" | "custom_tool_call" | "reply_from_tool_result"
    text: str | None = None
    tool_calls: tuple[dict[str, Any], ...] = ()
    strip_line_numbers: bool = True
    wrap_subagent_handback: bool = True

    def resolve(self, ctx: TurnContext, captures: dict[str, str], rule_name: str) -> Action:
        last_raw = ctx.tool_results[-1].content if ctx.tool_results else ""
        cleaned = _clean_file_tool_output(last_raw) if self.strip_line_numbers else last_raw.strip()
        variables = {
            "last_tool_result": last_raw,
            "cleaned_tool_result": cleaned,
            "model": ctx.model,
            **captures,
        }

        if self.kind == "reply_from_tool_result":
            action = Action(text=cleaned or "OK", rule=rule_name)
        elif self.kind in ("tool_calls", "custom_tool_call"):
            planned: list[PlannedToolCall] = []
            for spec in self.tool_calls:
                name = str(spec["name"])
                tool_def = ctx.tool_by_name(name)
                ns = spec.get("namespace") or (tool_def.namespace if tool_def else None)
                ttype = str(
                    spec.get("tool_type")
                    or (
                        "custom"
                        if self.kind == "custom_tool_call"
                        else (tool_def.tool_type if tool_def else "function")
                    )
                )
                args = _interpolate(spec.get("arguments") or {}, variables)
                custom_in = (
                    _interpolate(spec.get("custom_input"), variables)
                    if spec.get("custom_input") is not None
                    else None
                )
                planned.append(
                    PlannedToolCall(
                        name=name,
                        arguments=args if isinstance(args, dict) else {},
                        namespace=ns,
                        tool_type=ttype,
                        custom_input=str(custom_in) if custom_in is not None else None,
                    )
                )
            action = Action(tool_calls=planned, rule=rule_name)
        else:
            rendered = _interpolate(self.text if self.text is not None else "OK", variables)
            action = Action(text=str(rendered), rule=rule_name)

        if self.wrap_subagent_handback:
            return _wrap_with_subagent_handback(ctx, action)
        return action

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "text": self.text,
            "tool_calls": [dict(c) for c in self.tool_calls],
            "strip_line_numbers": self.strip_line_numbers,
            "wrap_subagent_handback": self.wrap_subagent_handback,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TurnActionSpec:
        calls = tuple(dict(c) for c in (raw.get("tool_calls") or []) if isinstance(c, dict))
        return cls(
            kind=str(raw.get("kind") or ("tool_calls" if calls else "reply")),
            text=raw.get("text"),
            tool_calls=calls,
            strip_line_numbers=bool(raw.get("strip_line_numbers", True)),
            wrap_subagent_handback=bool(raw.get("wrap_subagent_handback", True)),
        )


@dataclass(frozen=True)
class DeclarativeRule:
    """One declarative turn rule (matcher + action)."""

    name: str
    matcher: TurnMatcher
    action: TurnActionSpec
    once: bool = False
    priority: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "matcher": self.matcher.to_dict(),
            "action": self.action.to_dict(),
            "once": self.once,
            "priority": self.priority,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DeclarativeRule:
        return cls(
            name=str(raw.get("name") or "custom_rule"),
            matcher=TurnMatcher.from_dict(raw.get("matcher")),
            action=TurnActionSpec.from_dict(raw.get("action") or {}),
            once=bool(raw.get("once", False)),
            priority=int(raw.get("priority", 0)),
        )


@dataclass
class RuleEngine:
    """Layered turn planner: 1) per-test ordered script queue, 2) per-test rules, 3) optional defaults."""

    use_defaults: bool = True
    _script_queue: list[DeclarativeRule] = field(default_factory=list)
    _rules: list[DeclarativeRule] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def reset(self, *, use_defaults: bool | None = None) -> None:
        with self._lock:
            self._script_queue.clear()
            self._rules.clear()
            if use_defaults is not None:
                self.use_defaults = use_defaults

    def enqueue_script(self, steps: list[DeclarativeRule]) -> int:
        with self._lock:
            self._script_queue.extend(steps)
            return len(self._script_queue)

    def add_rule(self, rule: DeclarativeRule) -> int:
        with self._lock:
            self._rules.append(rule)
            self._rules.sort(key=lambda r: -r.priority)
            return len(self._rules)

    def snapshot_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "use_defaults": self.use_defaults,
                "script_queue_len": len(self._script_queue),
                "script_queue": [r.to_dict() for r in self._script_queue],
                "rules_count": len(self._rules),
                "rules": [r.to_dict() for r in self._rules],
            }

    def plan(self, ctx: TurnContext) -> Action:
        with self._lock:
            # 1. Ordered per-test script queue (head step matches -> pop and execute)
            if self._script_queue:
                head = self._script_queue[0]
                captures = head.matcher.match(ctx)
                if captures is not None:
                    self._script_queue.pop(0)
                    return head.action.resolve(ctx, captures, f"script:{head.name}")

            # 2. Per-test declarative rules (sorted by descending priority)
            for idx, rule in enumerate(self._rules):
                captures = rule.matcher.match(ctx)
                if captures is not None:
                    if rule.once:
                        self._rules.pop(idx)
                    return rule.action.resolve(ctx, captures, f"rule:{rule.name}")

            use_defaults = self.use_defaults

        # 3. Fallback composable default rules for legacy unmodified CI tests
        if use_defaults:
            return _wrap_with_subagent_handback(ctx, _default_plan_action(ctx))

        return Action(
            text="Error: no mock rule or script matched this turn.",
            rule="unmatched_strict_rule",
        )
