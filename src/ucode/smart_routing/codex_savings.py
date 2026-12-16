"""Account for native Codex responses off the terminal's forwarding path.

The context counter is not a billing record. Only ``rawResponse/completed``
contains the provider's usage for an identified response. Missing events, usage,
or spawn attribution hide the estimate; they never become zero-cost work.
"""

from __future__ import annotations

import hashlib
import json
import queue
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from ucode.config_io import atomic_write_json
from ucode.constants import (
    ENABLE_SMART_ROUTING_ENV_VAR,
    ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR,
    ENABLE_SUBAGENT_ROUTING_ENV_VAR,
)
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock, release_file_lock
from ucode.smart_routing import savings
from ucode.smart_routing.pricing import model_key
from ucode.smart_routing.session_env import SESSION_ENV_VAR, _read

_DISPLAY_LIFETIME_SECONDS = 3
_REQUEST_HISTORY_LIMIT = 200
_DEFERRED_EVENT_LIMIT = 1024
_USAGE_EVENTS = ("turn/started", "rawResponse/completed", "turn/completed", "error")
USAGE_UNAVAILABLE = (
    "A Smart Routing usage estimate is not available yet. "
    "It requires savings enabled in a fresh session, complete usage and current endpoint prices."
)
_NO_COMPLETED_REQUESTS_BODY = "No completed requests yet. Run a task to see costs and savings."
NO_COMPLETED_REQUESTS = (
    "Smart Routing usage\nCompleted turns; current command excluded.\n"
    + _NO_COMPLETED_REQUESTS_BODY
)
NO_COMPLETED_REQUESTS_MARKDOWN = f"Smart Routing usage\n\n{_NO_COMPLETED_REQUESTS_BODY}"


def config_path(controls: Path) -> Path:
    return controls.with_suffix(".savings-config.json")


def footer_path(controls: Path) -> Path:
    return controls.with_suffix(".savings.json")


def enabled(controls: Path, *, at_ns: int | None = None) -> bool | None:
    """Read overrides without retries; this adapter exists only on opted-in launches."""
    try:
        before = controls.stat() if at_ns is not None else None
        values = _read(controls)
        if at_ns is not None and before is not None:
            after = controls.stat()
            # A delayed worker cannot attribute an earlier event to newer controls.
            if (
                before.st_mtime_ns > at_ns
                or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ino != after.st_ino
            ):
                return None
        return (
            not all(
                values.get(key) == "0"
                for key in (ENABLE_SMART_ROUTING_ENV_VAR, ENABLE_SUBAGENT_ROUTING_ENV_VAR)
            )
            and values.get(ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR) != "0"
        )
    except (OSError, UnicodeError, ValueError):
        return None


def _spawn_path(controls: Path, thread: str, call: str) -> Path:
    key = hashlib.sha256(json.dumps([thread, call]).encode()).hexdigest()
    return controls.parent / "savings-spawns" / f"{key}.json"


def record_spawn(payload: dict, output: dict | None, environment: dict[str, str]) -> None:
    """Retain the hook's actual decision, including a routing bypass, by native call ID."""
    if _object(_object(output).get("hookSpecificOutput")).get("permissionDecision") == "deny":
        return
    marker = environment.get(SESSION_ENV_VAR)
    thread = payload.get("agent_id") or payload.get("session_id")
    call = payload.get("tool_use_id")
    if not marker or not isinstance(thread, str) or not isinstance(call, str):
        return
    controls = Path(marker)
    # The launcher creates this only for an opted-in terminal. Keep recording OFF
    # spawns too, so turning routing back on cannot claim their cost as a saving.
    if not config_path(controls).is_file():
        return
    with suppress(OSError, RuntimeError, ValueError):
        selected = _object(_object(output).get("hookSpecificOutput")).get("updatedInput")
        atomic_write_json(
            _spawn_path(controls, thread, call),
            {
                "thread": thread,
                "call": call,
                "routed": output is not None,
                "model": _text(_object(selected).get("model")),
            },
            create_parent=False,
        )


def message_usage(raw: object) -> dict[str, int] | None:
    """Normalize native Responses counts to the shared pricer's token classes."""
    if not isinstance(raw, dict):
        return None
    keys = ("inputTokens", "cachedInputTokens", "outputTokens", "reasoningOutputTokens")
    if any(type(raw.get(key)) is not int or raw[key] < 0 for key in keys):
        return None
    if raw["cachedInputTokens"] > raw["inputTokens"]:
        return None
    if raw["reasoningOutputTokens"] > raw["outputTokens"]:
        return None
    # Native Codex drops the cache-write TTL. Retain its counts until pricing can
    # resolve the billing model; a custom service's metadata may arrive later.
    writes = raw.get("cacheWriteInputTokens", 0)
    if (
        type(writes) is not int
        or writes < 0
        or raw["cachedInputTokens"] + writes > raw["inputTokens"]
    ):
        return None
    usage = {
        "input_tokens": raw["inputTokens"] - raw["cachedInputTokens"] - writes,
        "cache_read_input_tokens": raw["cachedInputTokens"],
        "output_tokens": raw["outputTokens"],
    }
    if writes:
        usage["cache_creation_input_tokens"] = writes
    return usage


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _report_cost(value: object) -> str:
    amount = Decimal(str(value))
    if 0 < abs(amount) < Decimal("0.000001"):
        return ("-" if amount < 0 else "") + "<$0.000001"
    precision = 6 if 0 < abs(amount) < Decimal("0.01") else 4
    amount = amount.quantize(Decimal(1).scaleb(-precision), rounding=ROUND_HALF_UP)
    return f"{'-' if amount < 0 else ''}${abs(amount):,.{precision}f}"


def render_usage_report(report: dict[str, object], *, markdown: bool = False) -> str:
    """Render a usage report for the terminal or a Markdown chat."""
    from ucode.smart_routing.session_log import _age, _clean

    usage, segment = _object(report.get("usage")), _object(report.get("savings"))
    if not usage or not segment:
        reason = report.get("reason")
        return (
            f"{USAGE_UNAVAILABLE}\nDebug: {reason}"
            if isinstance(reason, str)
            else USAGE_UNAVAILABLE
        )
    label = "saved" if segment["saved"] else "extra cost"
    estimate = f"Est. {label}: {segment['amount']} ({segment['percent']})"
    actual, baseline = _report_cost(usage["actual"]), _report_cost(usage["baseline"])
    requests = [
        (
            _age(row["at"], time.time()),
            row["model"],
            row["baseline_model"],
            _report_cost(row["baseline"]),
            _report_cost(row["actual"]),
            _report_cost(row["saved"]),
        )
        for row in usage["requests"]
    ]
    models = [
        (
            row["model"],
            _report_cost(row["cost"]),
            f"{row['tokens']['input']:,}",
            f"{row['tokens']['output']:,}",
            f"{row['tokens']['cache_read']:,}",
            f"{row['tokens']['cache_write_5m'] + row['tokens']['cache_write_1h']:,}",
        )
        for row in usage["models"]
    ]
    if markdown:
        from ucode.smart_routing.session_log import _markdown_table, _markdown_text

        sections = [
            "Smart Routing usage",
            f"**{_markdown_text(estimate)}**",
            f"Actual estimated cost:   {_markdown_text(actual)}",
            f"Baseline estimated cost: {_markdown_text(baseline)}",
            "**Requests**",
            _markdown_table(
                ("WHEN", "MODEL", "BASELINE", "WOULD COST", "ACTUAL", "SAVED"), requests
            ),
        ]
        if not usage["request_history_complete"]:
            sections.append(
                "Older or unavailable requests are omitted; totals include retained usage."
            )
        sections.extend(
            [
                "**Usage by model**",
                _markdown_table(
                    ("MODEL", "COST", "INPUT", "OUTPUT", "CACHE READ", "CACHE WRITE"), models
                ),
            ]
        )
        return "\n\n".join(sections)

    from io import StringIO

    from rich.console import Console
    from rich.table import Table
    from rich.text import Text

    stream = StringIO()
    console = Console(file=stream, width=80, color_system=None)
    console.print("Smart Routing usage")
    console.print("Completed turns; current command excluded.")
    console.print(f"Actual estimated cost:   {actual}")
    console.print(f"Baseline estimated cost: {baseline}")
    console.print(estimate)
    console.print()
    console.print("Requests (newest last)")
    table = Table(box=None, padding=(0, 1), collapse_padding=True, show_edge=False)
    for header in ("When", "Model", "Baseline", "Would cost", "Actual", "Saved"):
        table.add_column(header, overflow="fold", no_wrap=header not in ("Model", "Baseline"))
    for row in requests:
        table.add_row(*(Text(_clean(cell)) for cell in row))
    console.print(table)
    if not usage["request_history_complete"]:
        console.print("Older or unavailable requests are omitted; totals include retained usage.")
    console.print()
    console.print("Usage by model")
    for model, cost, input_tokens, output_tokens, cache_read, cache_write in models:
        console.print(Text(f"{_clean(model)} ({cost})"))
        console.print(
            f"  {input_tokens} input, {output_tokens} output, "
            f"{cache_read} cache read, {cache_write} cache write"
        )
    return stream.getvalue().rstrip()


@dataclass
class _Turn:
    model: str | None
    baseline: str | None
    enabled: bool | None
    responses: list[tuple[str, dict | None, bool | None, float]] = field(default_factory=list)
    compaction_response: bool = False
    completed: bool = False


@dataclass
class _DeferredEvent:
    message: dict
    enabled: bool | None
    at: float
    baselines: dict[str, str | None]


def _disabled_usage_event(message: dict, enabled: bool | None) -> bool:
    # Disabled model and parentage updates still govern later enabled work.
    return enabled is False and message.get("method") in _USAGE_EVENTS


class Accounting:
    """One connection's native session ledgers. Called only by its background worker."""

    def __init__(self, controls: Path, config: dict):
        self.controls = controls
        self.directory = Path(config["usage_directory"])
        self.price_cache = Path(config["price_cache"])
        self.first_prompt = config["first_prompt"] is True
        self.roots: dict[str, dict] = {}
        self.threads: dict[str, dict] = {}
        self.turns: dict[tuple[str, str], _Turn] = {}
        # Threads between a compaction item's start and completion; their responses
        # in that window are compaction work and stay out of the totals.
        self.compacting: set[str] = set()
        self.deferred: dict[str, list[_DeferredEvent]] = {}
        self.requests: dict[str | int, str] = {}
        self.selected: str | None = None
        self.locks: dict[str, Any] = {}
        self.unwritable: set[str] = set()
        self.unsaved: set[str] = set()

    def _path(self, root: str) -> Path:
        return self.directory / f"{hashlib.sha256(root.encode()).hexdigest()}.json"

    def _open(self, root: str, model: str | None, *, resumed: bool) -> None:
        self.selected = root
        if root in self.roots:
            self._model(root, model)
            return
        document: dict = {
            "version": 2,
            "session_id": root,
            "entries": [],
            "requests": [],
            "request_history_complete": True,
            "incomplete_usage": False,
            "pending_steps": 0,
            "codex": {
                "version": 1,
                "model": model,
                "start_model": model,
                "first_prompt_seen": False,
                "user_switched": False,
                "threads": {},
                "responses": {},
            },
        }
        self.roots[root] = document
        self.threads[root] = {"root": root, "model": model, "routed": False}
        if resumed:
            # Cold resume cannot enable exact response events on Codex 0.171.0
            # or prove there was no unobserved work between launches. Leave its
            # saved accounting untouched; only a new session gets an estimate.
            self.unwritable.add(root)
            return
        path = self._path(root)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            lock = path.with_suffix(".lock").open("a")
            try:
                acquire_exclusive_file_lock(lock, timeout=0)
            except BaseException:
                lock.close()
                raise
            self.locks[root] = lock
            # Native thread/start creates a new identity. Never replace an
            # existing session's accounting when that contract is violated.
            if path.exists():
                self.unwritable.add(root)
        except (OSError, RuntimeError, ValueError):
            self.unwritable.add(root)

    def _root(self, thread: str) -> dict | None:
        root = self.threads.get(thread, {}).get("root")
        return self.roots.get(root)

    def _baseline(self, document: dict) -> str | None:
        native = document["codex"]
        if self.first_prompt and not native["user_switched"]:
            return _text(native["start_model"])
        return _text(native["model"])

    def _model(self, thread: str, model: str | None, *, routed: bool = False) -> None:
        document = self._root(thread)
        if document is None or model is None:
            return
        details = self.threads[thread]
        previous = details.get("model")
        details["model"] = model
        if previous and model_key(previous) == model_key(model):
            return
        if previous and any(
            pending.enabled is not False and tid == thread
            for (tid, _), pending in self.turns.items()
        ):
            # A live model switch has no per-response request-start event. Its
            # in-flight model/baseline is ambiguous, even with complete tokens.
            document["incomplete_usage"] = True
            document.setdefault("incomplete_reason", "model switched mid-turn")
        if thread == document["session_id"]:
            native = document["codex"]
            if not routed and native["first_prompt_seen"]:
                native["user_switched"] = True
            if not native["first_prompt_seen"]:
                native["start_model"] = model
            native["model"] = model

    def tui(self, message: dict) -> None:
        method, params = _text(message.get("method")), _object(message.get("params"))
        request = message.get("id")
        if method in ("thread/start", "thread/resume") and isinstance(request, (str, int)):
            self.requests[request] = method
        thread = _text(params.get("threadId"))
        if method == "turn/start" and thread and (document := self._root(thread)):
            self.selected = document["session_id"]
            self._model(thread, _text(params.get("model")))
            native = document["codex"]
            native["first_prompt_seen"] = True

    def route(self, thread: str, model: str) -> None:
        self._model(thread, model, routed=True)

    def engine(
        self,
        message: dict,
        enabled: bool | None,
        at: float | None = None,
        *,
        baselines: dict[str, str | None] | None = None,
    ) -> None:
        method = message.get("method")
        params, result = _object(message.get("params")), _object(message.get("result"))
        request = message.get("id")
        requested = (
            self.requests.pop(request, None)
            if method is None and type(request) in (str, int)
            else None
        )
        thread_info = _object(result.get("thread") or params.get("thread"))
        tid = _text(thread_info.get("id"))
        parent = _text(thread_info.get("parentThreadId"))
        if parent and tid and (document := self._root(parent)):
            details = self.threads.setdefault(tid, {"root": document["session_id"], "routed": None})
            selected = details.get("selected")
            model = _text(thread_info.get("model"))
            if selected and model and model_key(selected) != model_key(model):
                document["incomplete_usage"] = True
                document.setdefault("incomplete_reason", "subagent model differs from selected")
            self._model(tid, _text(thread_info.get("model")))
            self._replay(tid)
        elif requested and tid and not parent:
            self._open(
                tid,
                _text(result.get("model") or thread_info.get("model")),
                resumed=requested == "thread/resume",
            )
        thread = _text(params.get("threadId")) or (parent if tid else None)
        if not thread:
            return
        document = self._root(thread)
        if document is None:
            # A child's turn can arrive before its parent's spawn notification.
            # Keep the original controls and baseline. Usage holds possibly
            # affected roots pending until native parentage and the hook receipt agree.
            if self.roots and method in (
                "thread/started",
                "turn/started",
                "rawResponse/completed",
                "turn/completed",
                "thread/settings/updated",
                "item/started",
                "item/completed",
                "model/rerouted",
                "error",
            ):
                if sum(map(len, self.deferred.values())) >= _DEFERRED_EVENT_LIMIT:
                    # Only disabled usage can be lost without invalidating totals;
                    # missing metadata could misprice later enabled work.
                    if not _disabled_usage_event(message, enabled) or any(
                        not _disabled_usage_event(event.message, event.enabled)
                        for events in self.deferred.values()
                        for event in events
                    ):
                        for doc in self.roots.values():
                            doc["incomplete_usage"] = True
                            doc.setdefault(
                                "incomplete_reason", "usage event deferred while savings toggled"
                            )
                    self.deferred.clear()
                else:
                    self.deferred.setdefault(thread, []).append(
                        _DeferredEvent(
                            message,
                            enabled,
                            time.time() if at is None else at,
                            {root: self._baseline(doc) for root, doc in self.roots.items()},
                        )
                    )
            return
        if method == "thread/settings/updated":
            self._model(thread, _text(_object(params.get("threadSettings")).get("model")))
        elif method in ("item/started", "item/completed"):
            if _object(params.get("item")).get("type") == "contextCompaction":
                # Compaction runs a request whose model the native events do not
                # identify, so its responses are skipped instead of poisoning the
                # whole session's totals.
                if method == "item/started":
                    self.compacting.add(thread)
                else:
                    self.compacting.discard(thread)
            else:
                self._spawn(params, document)
        elif method == "model/rerouted" and enabled is not False:
            document["incomplete_usage"] = True
            document.setdefault("incomplete_reason", "server rerouted the model")
        elif method == "turn/started":
            turn = _text(_object(params.get("turn")).get("id"))
            if turn:
                self.threads[thread]["observed"] = True
                self.turns.setdefault(
                    (thread, turn),
                    _Turn(
                        self.threads[thread].get("model"),
                        self._baseline(document)
                        if baselines is None
                        else baselines.get(document["session_id"]),
                        enabled,
                    ),
                )
        elif method == "rawResponse/completed":
            self._response(params, enabled, document, time.time() if at is None else at)
        elif method == "turn/completed":
            turn = _object(params.get("turn"))
            turn_id = _text(turn.get("id"))
            if turn_id is None:
                return
            # An interrupted compaction never completes its item; the turn's end bounds it.
            self.compacting.discard(thread)
            key = (thread, turn_id)
            pending = self.turns.get(key)
            if pending:
                pending.completed = True
                if pending.enabled is not False and (
                    turn.get("status") != "completed"
                    or not (pending.responses or pending.compaction_response)
                ):
                    document["incomplete_usage"] = True
                    document.setdefault(
                        "incomplete_reason", "turn not completed or had no responses"
                    )
                self._finish(key)
        elif method == "error" and enabled is not False:
            document["incomplete_usage"] = True
            document.setdefault("incomplete_reason", "error event")

    def _replay(self, thread: str) -> None:
        for event in self.deferred.pop(thread, []):
            self.engine(event.message, event.enabled, event.at, baselines=event.baselines)

    def _spawn(self, params: dict, document: dict) -> None:
        item = _object(params.get("item"))
        if item.get("type") == "subAgentActivity" and item.get("kind") == "started":
            # Native v2 retains the hook call ID on the parent's activity item.
            sender = _text(params.get("threadId"))
            children = [item.get("agentThreadId")]
        elif item.get("type") == "collabAgentToolCall" and item.get("tool") == "spawnAgent":
            sender = _text(item.get("senderThreadId"))
            children = item.get("receiverThreadIds")
        else:
            return
        if not isinstance(children, list) or not children:
            return
        call = _text(item.get("id"))
        routed = None
        selected = None
        try:
            if sender and sender == params.get("threadId") and call:
                record = json.loads(_spawn_path(self.controls, sender, call).read_text())
                if (
                    isinstance(record, dict)
                    and record.get("thread") == sender
                    and record.get("call") == call
                    and type(record.get("routed")) is bool
                ):
                    routed = record["routed"]
                    selected = _text(record.get("model"))
        except (OSError, ValueError):
            pass
        for value in children:
            child = _text(value)
            if child is None:
                continue
            details = self.threads.setdefault(child, {"root": document["session_id"]})
            requested = _text(item.get("model"))
            # Replay can supply the native model before its first turn. Keep
            # completed turns pending until that model agrees with this receipt.
            details.update(routed=None, model=details.get("model") or requested, selected=selected)
            self._replay(child)
            actual = details.get("model")
            child_routed = routed
            if child_routed and (
                not selected
                or not requested
                or not actual
                or model_key(selected) != model_key(requested)
                or model_key(selected) != model_key(actual)
            ):
                child_routed = None
            details["routed"] = child_routed
            for key in list(self.turns):
                if key[0] == child:
                    self._finish(key)

    def _response(self, params: dict, enabled: bool | None, document: dict, at: float) -> None:
        thread, turn, response = (
            params.get("threadId"),
            params.get("turnId"),
            _text(params.get("responseId")),
        )
        pending = self.turns.get((thread, turn))
        if response is None:
            if enabled is not False and (pending is None or pending.enabled is not False):
                document["incomplete_usage"] = True
                document.setdefault("incomplete_reason", "response without an id")
            return
        usage = message_usage(params.get("usage"))
        seen = document["codex"]["responses"]
        key = json.dumps([thread, response])
        digest = hashlib.sha256(json.dumps([turn, usage], sort_keys=True).encode()).hexdigest()
        if key in seen:
            if seen[key] != digest:
                document["incomplete_usage"] = True
                document.setdefault("incomplete_reason", "duplicate response with different usage")
            return
        if thread in self.compacting:
            # Keep identities for replays, but never price the unidentified model.
            seen[key] = digest
            if pending is not None:
                pending.compaction_response = True
            return
        if pending is None:
            if enabled is not False:
                document["incomplete_usage"] = True
                document.setdefault("incomplete_reason", "response outside a tracked turn")
            return
        seen[key] = digest
        pending.responses.append((response, usage, enabled, at))

    def _finish(self, key: tuple[str, str]) -> None:
        pending = self.turns[key]
        thread = key[0]
        details = self.threads[thread]
        if not pending.completed:
            return
        if pending.enabled is False or not any(
            active is not False for _, _, active, _ in pending.responses
        ):
            del self.turns[key]
            return
        document = self.roots[details["root"]]
        routed = details.get("routed")
        if routed is None:
            # A fast child can finish before its parent's spawn receipt arrives.
            # Leave it pending until that receipt supplies the exact call identity.
            return
        for _, usage, enabled, at in pending.responses:
            if enabled is False:
                continue
            model = pending.model or details.get("model")
            baseline = pending.baseline if routed or thread == document["session_id"] else model
            if (
                enabled is None
                or pending.enabled is None
                or usage is None
                or not model
                or not baseline
            ):
                document["incomplete_usage"] = True
                document.setdefault(
                    "incomplete_reason", "response missing usage, model or baseline"
                )
                continue
            agent = "main" if thread == document["session_id"] else thread
            entry: dict | None = next(
                (
                    e
                    for e in document["entries"]
                    if (e["agent"], e["served"], e["baseline"], e["routed"])
                    == (agent, model, baseline, routed)
                ),
                None,
            )
            if entry is None:
                entry = {
                    "agent": agent,
                    "served": model,
                    "baseline": baseline,
                    "routed": routed,
                    "native_responses": True,
                    "usage": {},
                }
                document["entries"].append(entry)
            for name, value in usage.items():
                entry["usage"][name] = entry["usage"].get(name, 0) + value
            counts: dict = dict(usage)
            document["requests"].append({"entry": {**entry, "usage": counts}, "at": at})
        # Responses from overlapping turns can be accounted in a different order.
        document["requests"].sort(key=lambda row: row["at"])
        if len(document["requests"]) > _REQUEST_HISTORY_LIMIT:
            del document["requests"][:-_REQUEST_HISTORY_LIMIT]
            document["request_history_complete"] = False
        del self.turns[key]

    def _pending_steps(self, root: str, excluding: tuple[str, str] | None = None) -> int:
        return (
            sum(
                self.threads.get(key[0], {}).get("root") == root and key != excluding
                for key in self.turns
            )
            + sum(
                details.get("root") == root and tid != root and not details.get("observed")
                for tid, details in self.threads.items()
            )
            + sum(
                # Metadata alone need not belong to an observed session.
                any(
                    event.enabled is not False
                    and event.message.get("method") in _USAGE_EVENTS
                    and root in event.baselines
                    for event in events
                )
                for events in self.deferred.values()
            )
        )

    def usage_report(self, thread: str, turn: str) -> str:
        """Show completed work, excluding only the root turn requesting this report."""
        key = (thread, turn)
        pending = self.turns.get(key)
        document = self.roots.get(thread)
        if (
            document is None
            or thread != self.selected
            or thread in self.unwritable
            or thread in self.unsaved
            or pending is None
            or pending.completed
            or pending.enabled is not True
        ):
            return USAGE_UNAVAILABLE
        before = self.controls.stat()
        if enabled(self.controls) is not True:
            return USAGE_UNAVAILABLE
        snapshot = {**document, "pending_steps": self._pending_steps(thread, excluding=key)}
        if (
            not snapshot["entries"]
            and not snapshot["incomplete_usage"]
            and not snapshot["pending_steps"]
        ):
            report = NO_COMPLETED_REQUESTS
        else:
            report = render_usage_report(
                savings.usage_summary(snapshot, price_cache=self.price_cache)
            )
        after = self.controls.stat()
        if (before.st_ino, before.st_mtime_ns) != (after.st_ino, after.st_mtime_ns):
            return USAGE_UNAVAILABLE
        return report

    def publish(self, *, save: bool = True) -> None:
        display: dict = {"savings": None}
        if save:
            self.unsaved.update(self.roots)
        for root, document in self.roots.items():
            if root in self.unwritable:
                continue
            document["pending_steps"] = self._pending_steps(root)
            document["codex"]["threads"] = {
                tid: details for tid, details in self.threads.items() if details.get("root") == root
            }
            if root in self.unsaved:
                try:
                    savings.write_usage(self._path(root), document)
                except (OSError, RuntimeError, ValueError):
                    if save:
                        raise
                    continue
                self.unsaved.discard(root)
            # An idle refresh must not revive an older snapshot after a newer
            # pending or incomplete state failed to save.
            if (
                root == self.selected
                and not document["incomplete_usage"]
                and not document["pending_steps"]
            ):
                computed = savings.usage_savings(
                    self._path(root),
                    price_cache=self.price_cache,
                    baseline_session_start=self.first_prompt,
                )
                if computed is not None:
                    saved, baseline, expiry = computed
                    display = {
                        "thread_id": root,
                        "savings": savings.savings_segment(saved, baseline),
                        "expires_at": min(expiry, time.time() + _DISPLAY_LIFETIME_SECONDS),
                    }
        atomic_write_json(footer_path(self.controls), display, create_parent=False)

    def invalidate(self) -> None:
        for document in self.roots.values():
            document["incomplete_usage"] = True
            document.setdefault("incomplete_reason", "invalidated after controls changed")
        self.deferred.clear()
        # A lost startup response cannot establish a complete new session either.
        self.requests.clear()

    def close(self) -> None:
        for lock in self.locks.values():
            with suppress(OSError):
                try:
                    release_file_lock(lock)
                finally:
                    lock.close()
        self.locks.clear()


class Collector:
    """Bounded, nonblocking event handoff; price reads and writes stay in one worker."""

    def __init__(self, controls: Path, config: dict, log: Callable[[str], None]):
        self.controls = controls
        self.events: queue.Queue = queue.Queue(maxsize=1024)
        self.stopping = threading.Event()
        self.sequence = 0
        self.overflow_at = 0
        self.worker = threading.Thread(
            target=self._run, args=(config, log), daemon=True, name="ug-codex-savings"
        )
        self.worker.start()

    def submit(self, kind: str, message: dict) -> None:
        message = self._event(kind, message)
        if not message:
            return
        received_at = time.time_ns()
        self.sequence += 1
        try:
            self.events.put_nowait((kind, message, received_at, self.sequence))
        except queue.Full:
            self.overflow_at = self.sequence

    def usage_report(self, thread: str, turn: str) -> str:
        """Wait only for an explicit usage tool call, never on a forwarding path."""
        result: queue.Queue[str] = queue.Queue(maxsize=1)
        try:
            if self.stopping.is_set() or not self.worker.is_alive():
                return USAGE_UNAVAILABLE
            self.events.put_nowait(("usage", (thread, turn, result), 0, 0))
            return result.get(timeout=5)
        except (queue.Empty, queue.Full):
            return USAGE_UNAVAILABLE

    @staticmethod
    def _event(kind: str, message: dict) -> dict:
        """Keep only accounting fields, never prompts, tool results or streamed text."""
        if kind == "route":
            return dict(message)
        method = message.get("method")
        if method not in (
            None,
            "thread/start",
            "thread/resume",
            "turn/start",
            "thread/started",
            "thread/settings/updated",
            "model/rerouted",
            "turn/started",
            "turn/completed",
            "rawResponse/completed",
            "item/started",
            "item/completed",
            "error",
        ):
            return {}
        result: dict = {"id": message.get("id"), "method": method}
        for section in ("params", "result"):
            source = _object(message.get(section))
            selected = {
                key: source[key]
                for key in ("threadId", "turnId", "responseId", "model", "usage")
                if key in source
            }
            for key, fields in (
                ("thread", ("id", "parentThreadId", "model")),
                ("turn", ("id", "status")),
                ("threadSettings", ("model",)),
                (
                    "item",
                    (
                        "id",
                        "type",
                        "tool",
                        "senderThreadId",
                        "receiverThreadIds",
                        "model",
                        "kind",
                        "agentThreadId",
                    ),
                ),
            ):
                value = _object(source.get(key))
                if value:
                    if key == "item":
                        # Only spawns and compaction affect accounting. Progress,
                        # waits and other activity can otherwise fill the deferred
                        # queue for a thread that never belongs to this session.
                        item_type = value.get("type")
                        if not (
                            item_type == "contextCompaction"
                            or (item_type == "subAgentActivity" and value.get("kind") == "started")
                            or (
                                item_type == "collabAgentToolCall"
                                and value.get("tool") == "spawnAgent"
                            )
                        ):
                            return {}
                    selected[key] = {name: value[name] for name in fields if name in value}
            result[section] = selected
        # Decouple mutable protocol objects from the background reader.
        return json.loads(json.dumps(result))

    def _run(self, config: dict, log: Callable[[str], None]) -> None:
        accounting = None
        handled_overflow = 0
        refresh_at = 0.0

        def unavailable(exc: Exception) -> None:
            log(f"[SAVINGS] Unavailable: {type(exc).__name__}")
            with suppress(OSError, RuntimeError):
                atomic_write_json(
                    footer_path(self.controls), {"savings": None}, create_parent=False
                )

        try:
            accounting = Accounting(self.controls, config)
            while not self.stopping.is_set() or not self.events.empty():
                try:
                    kind, message, received_at, sequence = self.events.get(timeout=0.5)
                except queue.Empty:
                    kind = "idle"
                if self.overflow_at > handled_overflow:
                    accounting.invalidate()
                    handled_overflow = self.overflow_at
                if kind == "usage":
                    thread, turn, result = message
                    report = USAGE_UNAVAILABLE
                    try:
                        accounting.publish()
                    except Exception as exc:  # noqa: BLE001 - failed saves must hide stale estimates
                        unavailable(exc)
                    else:
                        try:
                            report = accounting.usage_report(thread, turn)
                        except Exception as exc:  # noqa: BLE001 - a report cannot break accounting
                            log(f"[SAVINGS] Usage report unavailable: {type(exc).__name__}")
                    result.put_nowait(report)
                    continue
                try:
                    if kind == "tui":
                        accounting.tui(message)
                    elif kind == "route":
                        accounting.route(message["thread"], message["model"])
                    elif kind == "engine":
                        accounting.engine(
                            message, enabled(self.controls, at_ns=received_at), received_at / 1e9
                        )
                    if kind != "idle" and sequence <= self.overflow_at:
                        accounting.invalidate()
                except Exception as exc:  # noqa: BLE001 - optional accounting cannot fail inference
                    accounting.invalidate()
                    unavailable(exc)
                if not accounting.roots or not self.events.empty():
                    continue
                if kind == "idle" and time.monotonic() < refresh_at:
                    continue
                try:
                    accounting.publish(save=kind != "idle")
                except Exception as exc:  # noqa: BLE001 - retry publication without losing usage
                    unavailable(exc)
                refresh_at = time.monotonic() + _DISPLAY_LIFETIME_SECONDS - 1
        except Exception as exc:  # noqa: BLE001 - startup failures must hide stale estimates too
            unavailable(exc)
        finally:
            if accounting is not None:
                accounting.close()

    def stop(self) -> None:
        self.stopping.set()
        self.worker.join(timeout=1)


def start(controls: Path | None, log: Callable[[str], None]) -> Collector | None:
    if controls is None:
        return None
    try:
        config = json.loads(config_path(controls).read_text())
        if (
            not isinstance(config, dict)
            or not all(_text(config.get(k)) for k in ("usage_directory", "price_cache"))
            or type(config.get("first_prompt")) is not bool
        ):
            return None
        return Collector(controls, config, log)
    except (OSError, RuntimeError, ValueError):
        return None
