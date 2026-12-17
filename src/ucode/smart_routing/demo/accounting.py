"""Gateway pricing from terminal whole-tree usage, with a live stream cross-check."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, cast

from ucode.smart_routing.pricing import ModelPrice, TokenUsage, model_key, token_cost

TOKEN_FIELDS = {
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
}


def event_from_line(line: str) -> dict:
    try:
        event = json.loads(line)
        return event if isinstance(event, dict) else {}
    except ValueError:
        return {}


def activity(event: dict) -> str | None:
    message = event.get("message")
    if isinstance(message, dict):
        blocks = message.get("content")
        valid_blocks = (
            [block for block in blocks if isinstance(block, dict)]
            if isinstance(blocks, list)
            else []
        )
        tools = [block for block in valid_blocks if block.get("type") == "tool_use"]
        for block in tools[-1:] or valid_blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                name, args = block.get("name", "tool"), block.get("input", {})
                args = args if isinstance(args, dict) else {}
                if name in {"Agent", "Task", "spawn_agent"}:
                    return (
                        f"→ {args.get('subagent_type', args.get('agent_type', 'agent'))} "
                        f"on {args.get('model', 'default')}: "
                        f"{args.get('description', args.get('message', ''))}"
                    )[:240]
                detail = args.get("command", args.get("file_path", ""))
                return f"{name}: {str(detail)[:180]}"
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                return block["text"].replace("\n", " ")[:200]
    item = event.get("item")
    if isinstance(item, dict):
        if item.get("type") == "reasoning":
            return None
        if item.get("type") == "error":
            return (
                None
                if item.get("severity") == "warning"
                else str(item.get("message", "Agent error"))[:170]
            )
        return str(item.get("command") or item.get("text") or item.get("type", ""))[:200]
    if event.get("type") == "result":
        return f"Result: {event.get('subtype', 'completed')}"
    return None


def transcript_lines(event: dict) -> list[str]:
    message = event.get("message")
    blocks = message.get("content") if isinstance(message, dict) else None
    if not isinstance(blocks, list):
        rendered = activity(event)
        return [rendered] if rendered else []
    lines = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            lines.append(block["text"])
        elif block.get("type") == "tool_use":
            rendered = activity({"message": {"content": [block]}})
            if rendered:
                lines.append(rendered)
    return lines


def usage_bearing_event(event: dict) -> bool:
    if event.get("type") in {"result", "turn.completed"}:
        return True
    if event.get("type") == "assistant":
        message = event.get("message")
        return isinstance(message, dict) and isinstance(message.get("usage"), dict)
    payload = event.get("event")
    return (
        event.get("type") == "stream_event"
        and isinstance(payload, dict)
        and payload.get("type") == "message_delta"
        and isinstance(payload.get("usage"), dict)
    )


@dataclass
class StreamAccounting:
    prices: dict[str, ModelPrice]
    harness: str = "claude"
    main_model: str | None = None
    # Snapshot replacement handles Claude's multiple content blocks for a single message id.
    messages: dict[str, tuple[str, TokenUsage, dict[str, int]]] = field(default_factory=dict)
    reference_cost_usd: float | None = None
    session_id: str | None = None
    warnings: set[str] = field(default_factory=set)
    terminal_model_usage: dict[str, dict] | None = None
    subagent_stats: dict | None = None
    spawned_tools: set[str] = field(default_factory=set)
    completed_tools: set[str] = field(default_factory=set)
    background_agents: dict[str, str] = field(default_factory=dict)
    completed: bool = False
    succeeded: bool = False
    pinned_worker: bool = False
    _codex_turn: int = 0
    _active_streams: dict[str, dict] = field(default_factory=dict)
    _final_output_ids: set[str] = field(default_factory=set)

    def _observed_key(self, model: str) -> str:
        # Messages can report the serving deployment instead of the requested
        # service. Only match observed spellings to their exact pinned service.
        key = model_key(model)
        service = {
            "glm-5-3-flash-on-sp-v1": "system.ai.glm-5-3-flash",
            "kimi-k3-1-pro-highspeed-on-sp-v1": "system.ai.kimi-k3-1-pro",
        }.get(key)
        if self.pinned_worker and service and self.main_model == service:
            return model_key(service)
        return key

    def add(self, event: dict[str, Any]) -> None:
        self._track_children(event)
        session = event.get("session_id") or event.get("thread_id")
        if isinstance(session, str) and (
            self.session_id is None
            or event.get("type") == "result"
            or event.get("type") == "system"
            and event.get("subtype") == "init"
        ):
            self.session_id = session
        if self.harness == "codex":
            self._add_codex(event)
            return
        if event.get("type") == "stream_event":
            self._add_partial(event)
            return
        if (
            event.get("type") == "system"
            and event.get("subtype") == "task_notification"
            and event.get("status") == "stopped"
        ):
            self.warnings.add(
                "Background work was stopped; terminal usage can omit late subagent spend."
            )
        if event.get("type") == "result":
            cost = event.get("total_cost_usd")
            if isinstance(cost, int | float) and not isinstance(cost, bool):
                self.reference_cost_usd = cost
            stats = event.get("subagent_stats")
            self.subagent_stats = stats if isinstance(stats, dict) else None
            if stats is not None and not isinstance(stats, dict):
                self.warnings.add("Invalid terminal subagent_stats; child accounting is partial.")
            raw = event.get("modelUsage")
            self.terminal_model_usage = raw if isinstance(raw, dict) else None
            self.completed = True
            self.succeeded = event.get("subtype") == "success" and not event.get("is_error", False)
        message = event.get("message")
        if event.get("type") != "assistant" or not isinstance(message, dict):
            return
        usage = message.get("usage")
        if not isinstance(usage, dict):
            return
        identifier = message.get("id")
        if not isinstance(identifier, str):
            self.warnings.add("Assistant usage without a message id cannot be deduplicated.")
            return
        model = message.get("model") or "unknown"
        if not isinstance(model, str):
            model = "unknown"
        unknown = {
            key: value
            for key, value in usage.items()
            if key.endswith("_tokens")
            and key not in TOKEN_FIELDS
            and type(value) is int
            and value > 0
        }
        creation = usage.get("cache_creation")
        breakdown = creation if isinstance(creation, dict) else {}
        unknown.update(
            {
                f"cache_creation.{key}": value
                for key, value in breakdown.items()
                if key not in {"ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"}
                and type(value) is int
                and value > 0
            }
        )
        tokens = TokenUsage.from_message_usage(usage)
        covered = sum(
            value
            for key in ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
            if type(value := breakdown.get(key)) is int and value > 0
        )
        total_creation = usage.get("cache_creation_input_tokens", 0)
        uncovered = max(0, total_creation - covered) if type(total_creation) is int else 0
        # The Messages adapter can emit a single cache-write counter for
        # non-Claude services with one creation tariff. TokenUsage already puts
        # these in the default creation bucket. Never infer a Claude TTL split.
        if (
            uncovered
            and self.pinned_worker
            and self.main_model
            and not self.main_model.startswith("system.ai.claude-")
        ):
            price = self.prices.get(self._observed_key(model))
            if price and price.cache_write_5m is not None and price.cache_write_1h is None:
                uncovered = 0
        if uncovered:
            # A stream without the TTL breakdown cannot establish a 5m vs 1h write rate.
            unknown["cache_write_unknown_ttl"] = uncovered
            tokens = tokens._replace(cache_write_5m=max(0, tokens.cache_write_5m - uncovered))
        previous = self.messages.get(identifier)
        if previous is not None:
            old_model, old_tokens, old_unknown = previous
            if self._observed_key(old_model) != self._observed_key(model):
                self.warnings.add(f"Conflicting models for message {identifier}.")
            tokens = TokenUsage(*(max(a, b) for a, b in zip(tokens, old_tokens, strict=True)))
            # Later snapshots may add counters or resolve a previously unknown cache TTL.
            merged_unknown = {
                key: max(old_unknown.get(key, 0), unknown.get(key, 0))
                for key in old_unknown.keys() | unknown.keys()
            }
            if covered or "cache_creation_input_tokens" in usage:
                merged_unknown.pop("cache_write_unknown_ttl", None)
                if uncovered:
                    merged_unknown["cache_write_unknown_ttl"] = uncovered
            unknown = merged_unknown
        self.messages[identifier] = (model, tokens, unknown)

    def _track_children(self, event: dict) -> None:
        message = event.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        metadata = event.get("tool_use_result")
        for block in blocks if isinstance(blocks, list) else []:
            if not isinstance(block, dict):
                continue
            identifier = block.get("id")
            if (
                event.get("type") == "assistant"
                and block.get("type") == "tool_use"
                and str(block.get("name", "")).lower() in {"agent", "task"}
                and isinstance(identifier, str)
            ):
                self.spawned_tools.add(identifier)
            if (
                event.get("type") == "user"
                and block.get("type") == "tool_result"
                and isinstance(block.get("tool_use_id"), str)
            ):
                identifier = block["tool_use_id"]
                status = (
                    metadata.get("status") if isinstance(metadata, dict) else block.get("status")
                )
                background = status in {
                    "async_launched",
                    "pending",
                    "running",
                    "paused",
                } or "Async agent launched successfully" in str(block.get("content", ""))
                if background:
                    if isinstance(metadata, dict):
                        for name in ("agentId", "task_id", "agent_id"):
                            if isinstance(metadata.get(name), str):
                                self.background_agents[metadata[name]] = identifier
                else:
                    self.completed_tools.add(identifier)
        if event.get("type") == "system" and event.get("subtype") in {
            "task_notification",
            "task_updated",
        }:
            status = event.get("status")
            if status in {"stopped", "killed"}:
                self.warnings.add(
                    "A subagent was stopped or killed; terminal usage may be incomplete."
                )
            if status in {"completed", "failed"}:
                identifier = event.get("tool_use_id") or self.background_agents.get(
                    str(event.get("task_id") or event.get("agent_id"))
                )
                if isinstance(identifier, str):
                    self.completed_tools.add(identifier)

    @property
    def spawn_count(self) -> int:
        count = self.subagent_stats.get("spawned", 0) if self.subagent_stats else 0
        # Native stats count actual starts; a refused Agent invocation still has a tool_use.
        return (
            count
            if self.subagent_stats is not None and type(count) is int and count >= 0
            else len(self.spawned_tools)
        )

    def _child_warnings(self) -> list[str]:
        warnings = []
        if self.spawned_tools - self.completed_tools:
            warnings.append(
                "Spawned Agent/Task calls have no matching completed tool_result or task completion; child accounting is partial."
            )
        stats = self.subagent_stats
        if stats is not None:
            counts = [stats.get(name) for name in ("spawned", "completed", "failed")]
            killed = stats.get("killed", {})
            killed_counts = list(killed.values()) if isinstance(killed, dict) else [killed]
            if any(type(value) is not int or value < 0 for value in [*counts, *killed_counts]):
                warnings.append(
                    "Invalid terminal subagent_stats counters; child accounting is partial."
                )
            else:
                stopped = sum(killed_counts)
                if stopped or any(
                    type(stats.get(name)) is int and stats[name] > 0
                    for name in ("stopped", "unfinished", "running")
                ):
                    warnings.append(
                        "Terminal subagent_stats reports killed, stopped or unfinished children; accounting is partial."
                    )
                spawned, completed, failed = cast(tuple[int, int, int], tuple(counts))
                if spawned > completed + failed + stopped:
                    warnings.append(
                        "Terminal subagent_stats has unfinished children; accounting is partial."
                    )
        return warnings

    def _add_partial(self, event: dict) -> None:
        payload = event.get("event")
        if not isinstance(payload, dict):
            return
        key = str(event.get("parent_tool_use_id") or "root")
        if payload.get("type") == "message_start":
            message = payload.get("message")
            if isinstance(message, dict) and isinstance(message.get("id"), str):
                previous = self._active_streams.get(key)
                if previous is not None and previous.get("id") != message["id"]:
                    self.warnings.add(
                        "Overlapping partial message streams cannot be correlated completely."
                    )
                self._active_streams[key] = message
        elif payload.get("type") == "message_delta":
            message = self._active_streams.get(key)
            delta_usage = payload.get("usage")
            if message is not None and isinstance(delta_usage, dict):
                starting = message.get("usage")
                usage = {**(starting if isinstance(starting, dict) else {}), **delta_usage}
                self.add({"type": "assistant", "message": {**message, "usage": usage}})
                if type(delta_usage.get("output_tokens")) is int:
                    self._final_output_ids.add(message["id"])
        elif payload.get("type") == "message_stop":
            self._active_streams.pop(key, None)

    def _add_codex(self, event: dict) -> None:
        if not self.pinned_worker:
            self.warnings.add(
                "Codex exec JSON does not guarantee complete subagent usage/model attribution; accounting is partial."
            )
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") in {
            "collab_tool_call",
            "collab_agent_tool_call",
        }:
            self.warnings.add("Unexpected Codex delegation; usage may exclude children.")
        if event.get("type") == "turn.failed":
            self.completed = True
        if event.get("type") != "turn.completed":
            return
        usage = event.get("usage")
        self.completed = True
        self.succeeded = True
        if not isinstance(usage, dict):
            self.warnings.add("Codex turn completed without usage.")
            return

        def count(key: str) -> int:
            value = usage.get(key)
            return value if type(value) is int and value > 0 else 0

        model = event.get("model") or self.main_model or "unknown"
        if not event.get("model") and not self.pinned_worker:
            self.warnings.add(
                "Codex usage has no model; attributed to the preflight main model (not verified)."
            )
        if any(
            type(usage.get(k)) is not int or usage[k] < 0
            for k in ("input_tokens", "cached_input_tokens", "output_tokens")
        ) or count("input_tokens") < count("cached_input_tokens"):
            self.warnings.add("Invalid Codex usage counters.")
        # Codex reports cache writes within input and reasoning within output.
        tokens = TokenUsage(
            input=max(0, count("input_tokens") - count("cached_input_tokens")),
            cache_read=count("cached_input_tokens"),
            output=count("output_tokens"),
        )
        unknown = {
            key: value
            for key, value in usage.items()
            if key
            not in {
                "input_tokens",
                "cached_input_tokens",
                "output_tokens",
                "reasoning_output_tokens",
                "cache_write_input_tokens",
            }
            and key.endswith("_tokens")
            and type(value) is int
            and value > 0
        }
        self._codex_turn += 1
        self.messages[f"codex-{self._codex_turn}"] = (model, tokens, unknown)

    def _whole_tree_usage(
        self,
    ) -> tuple[list[tuple[str, TokenUsage, dict[str, int]]], list[str], dict]:
        stream: dict[str, tuple[TokenUsage, dict[str, int]]] = {}
        final_output_by_model: dict[str, bool] = {}
        for identifier, (model, tokens, unknown) in self.messages.items():
            key = self._observed_key(model)
            final_output_by_model[key] = (
                final_output_by_model.get(key, True) and identifier in self._final_output_ids
            )
            before, extra = stream.get(key, (TokenUsage(), {}))
            stream[key] = (
                TokenUsage(*(a + b for a, b in zip(before, tokens, strict=True))),
                {
                    name: extra.get(name, 0) + unknown.get(name, 0)
                    for name in extra.keys() | unknown.keys()
                },
            )
        if self.harness != "claude":
            return list(self.messages.values()), [], {}
        warnings = []
        terminal = self.terminal_model_usage
        if not self.completed or not terminal:
            warnings.append("Final result modelUsage is missing; whole-tree accounting is partial.")
            return (
                list(self.messages.values()),
                warnings,
                {"matches": False, "reason": "missing terminal modelUsage"},
            )
        totals: dict[str, dict[str, int]] = {}
        fields = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")
        for model, usage in terminal.items():
            if (
                not isinstance(model, str)
                or not isinstance(usage, dict)
                or any(type(usage.get(name)) is not int or usage[name] < 0 for name in fields)
            ):
                warnings.append(
                    "Final result modelUsage has invalid token counters; accounting is partial."
                )
                return (
                    list(self.messages.values()),
                    warnings,
                    {"matches": False, "reason": "invalid terminal modelUsage"},
                )
            row = totals.setdefault(self._observed_key(model), dict.fromkeys(fields, 0))
            for name in fields:
                row[name] += usage[name]
            if usage.get("webSearchRequests", 0):
                warnings.append(
                    "modelUsage includes web search requests; non-token fees are not priced."
                )
            if (
                (self.main_model or "").startswith("system.ai.claude-")
                and "cacheCreationEphemeral5mInputTokens" in usage
                and "cacheCreationEphemeral1hInputTokens" in usage
                and usage["cacheCreationEphemeral5mInputTokens"]
                + usage["cacheCreationEphemeral1hInputTokens"]
                != usage["cacheCreationInputTokens"]
            ):
                warnings.append("Cache write duration counters disagree with total.")
            for name, value in usage.items():
                if (
                    name.endswith("Tokens")
                    # These are breakdowns of output and cache creation already charged above.
                    and name
                    not in (
                        *fields,
                        "maxOutputTokens",
                        "thinkingTokens",
                        "cacheCreationEphemeral5mInputTokens",
                        "cacheCreationEphemeral1hInputTokens",
                    )
                    and type(value) is int
                    and value > 0
                ):
                    row[name] = row.get(name, 0) + value
        records = []
        differences = []
        for key in sorted(totals.keys() | stream.keys()):
            usage = totals.get(key, dict.fromkeys(fields, 0))
            observed, unknown = stream.get(key, (TokenUsage(), {}))
            unknown = dict(unknown)
            observed_creation = (
                observed.cache_write_5m
                + observed.cache_write_1h
                + unknown.pop("cache_write_unknown_ttl", 0)
            )
            for name, captured, authoritative in (
                ("input", observed.input, usage["inputTokens"]),
                ("cache_read", observed.cache_read, usage["cacheReadInputTokens"]),
                ("cache_creation", observed_creation, usage["cacheCreationInputTokens"]),
            ):
                if captured != authoritative:
                    differences.append(
                        {
                            "model": key,
                            "token_class": name,
                            "stream": captured,
                            "modelUsage": authoritative,
                        }
                    )
            # Claude documents assistant output counts as message_start placeholders. A smaller
            # stream output is expected, but an excess cannot match the cumulative result.
            if observed.output > usage["outputTokens"] or (
                final_output_by_model.get(key) is True and observed.output != usage["outputTokens"]
            ):
                differences.append(
                    {
                        "model": key,
                        "token_class": "output",
                        "stream": observed.output,
                        "modelUsage": usage["outputTokens"],
                    }
                )
            creation = usage["cacheCreationInputTokens"]
            split_known = creation == observed.cache_write_5m + observed.cache_write_1h
            if creation and not split_known:
                unknown["cache_write_unknown_ttl"] = creation
            for name, value in usage.items():
                if name not in fields and value > 0:
                    unknown[name] = value
            records.append(
                (
                    key,
                    TokenUsage(
                        input=usage["inputTokens"],
                        output=usage["outputTokens"],
                        cache_read=usage["cacheReadInputTokens"],
                        cache_write_5m=observed.cache_write_5m if split_known else 0,
                        cache_write_1h=observed.cache_write_1h if split_known else 0,
                    ),
                    unknown,
                )
            )
        if differences:
            warnings.append(
                "Stream/modelUsage token totals differ; some root or subagent messages may be missing. Accounting is partial."
            )
        return (
            records,
            warnings,
            {
                "matches": not differences,
                "differences": differences,
                "output_check": "Assistant output counters are placeholders; terminal modelUsage supplies final output totals.",
            },
        )

    def summary(self) -> dict:
        records, completeness_warnings, crosscheck = self._whole_tree_usage()
        models: dict[str, dict] = {}
        unpriced: list[dict[str, Any]] = []
        known_cost = Decimal(0)
        for model, tokens, unknown in records:
            key = self._observed_key(model)
            price = self.prices.get(key, ModelPrice())
            row = models.setdefault(
                key, {"tokens": dict.fromkeys(TokenUsage._fields, 0), "known_cost_usd": 0.0}
            )
            for name, count in tokens._asdict().items():
                row["tokens"][name] += count
                if count and getattr(price, name) is None:
                    unpriced.append({"model": model, "token_class": name, "tokens": count})
            for name, count in unknown.items():
                unpriced.append({"model": model, "token_class": name, "tokens": count})
            priced_tokens = TokenUsage(
                *(
                    count if getattr(price, name) is not None else 0
                    for name, count in tokens._asdict().items()
                )
            )
            cost = token_cost(price, priced_tokens) or Decimal(0)
            row["known_cost_usd"] += float(cost)
            known_cost += cost
        warnings = set(self.warnings) | set(completeness_warnings) | set(self._child_warnings())
        if not records:
            warnings.add("No token usage captured.")
        if not self.completed:
            warnings.add("No final usage/result event; interrupted accounting is partial.")
        partial = bool(unpriced or warnings)
        total = None if partial else float(known_cost)
        for row in models.values():
            row["share_of_known_cost_pct"] = (
                100 * row["known_cost_usd"] / float(known_cost) if known_cost else 0
            )
        return {
            "cost_usd": total,
            "known_cost_usd": float(known_cost),
            "tokens": sum(sum(row["tokens"].values()) for row in models.values())
            + sum(u["tokens"] for u in unpriced if u["token_class"] not in TokenUsage._fields),
            "models": models,
            "unpriced": unpriced,
            "partial": partial,
            "warnings": sorted(warnings),
            "accounting_source": "terminal_modelUsage"
            if self.completed and self.terminal_model_usage
            else "stream_preview",
            "usage_crosscheck": crosscheck,
            "terminal_model_usage": self.terminal_model_usage,
            "harness_reference_cost_usd": self.reference_cost_usd,
            "session_id": self.session_id,
            "subagent_stats": self.subagent_stats,
            "spawn_count": self.spawn_count,
            "unfinished_tool_use_ids": sorted(self.spawned_tools - self.completed_tools),
        }
