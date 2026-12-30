"""Append-only, per-session records of subagent routing decisions."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import math
import os
import re
import shutil
import textwrap
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ucode.config_io import APP_DIR
from ucode.constants import COWORK_HARNESS
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock, release_file_lock
from ucode.smart_routing.routing import (
    ROUTING_BOX_WIDTH,
    RoutingDecision,
    UnselectedRoutingDecision,
    draw_box,
    unwrap_anthropic_gateway_model,
)

SCHEMA_VERSION = 1
DECISION_TYPE = "decision"
ROUTE_VALIDATION_TYPE = "route_validation"
ROUTE_VALIDATION_FIELDS = (
    "router_name",
    "routing_unsupported_reason",
    "validation_failed",
    "validation_failure_reason",
    "validation_diagnostics",
    "eligible_route_options",
    "ineligible_route_options",
    "available_route_options",
    "validation_ms",
    "routing_disabled",
)
LOG_DIR = APP_DIR / "smart-router" / "sessions"
LOG_LOCK_TIMEOUT_S = 0.1
logger = logging.getLogger(__name__)
RETENTION_SECONDS = 30 * 24 * 3600
PREVIEW_CHARS = 160
TABLE_MAX_ROWS = 20
TABLE_TASK_COLUMN = 2
TABLE_MODEL_COLUMN = 3
TABLE_COLUMN_GAP = 2
TABLE_MIN_TASK_WIDTH = 12
TABLE_EMPTY_CELL = "—"
# The model cell of a fail-closed denial row, which selected no model.
UNSELECTED_LABEL = "denied"
ID_PREFIX_CHARS = 8
MAX_EPOCH_SECONDS = 8.64e12  # largest time a JavaScript Date accepts
PROMPT_PLACEHOLDER = "(prompt not recorded)"
MIN_ID_PREFIX_CHARS = 4
DETAIL_LABEL_WIDTH = 17
ROUTE_VALIDATION_REASONS = {
    "insufficient_eligible_options": "At least two supported models are required. Please reach out to your workspace admin",
    "missing_required_tier_option": "Required models are missing from this list",
    "INCOMPLETE_REQUIRED_OPTIONS": "Required models are missing from this list",
    "harness_not_supported": "Harness not supported",
    "mixed_harnesses_not_supported": "Mixed harnesses not supported",
}
ROUTE_VALIDATION_GENERIC_REASON = "Smart Routing does not support this agent's model list."
MODEL_REASONS = {
    "model_not_supported": "Model source not supported",
    "model_not_in_recipe": "Not available in Smart Router",
    "excluded_by_policy": "Excluded by routing policy",
    "model_service_unresolved": "Model service unresolved",
    "model_provider_service_unresolved": "Model provider service unresolved",
    "harness_not_supported": "",
}
REASON_CODE = re.compile(r"[A-Za-z0-9_]+")


def session_log_path(harness: str, session_id: object) -> Path | None:
    if not isinstance(session_id, str) or not session_id:
        return None
    safe = (
        session_id
        if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id)
        else hashlib.sha256(session_id.encode("utf-8", errors="surrogatepass")).hexdigest()
    )
    return LOG_DIR / f"{harness}-{safe}.jsonl"


def receipt_fields(
    explanation: Mapping[str, Any] | None,
    decision_id: str | None,
) -> dict[str, str]:
    """Spawn-receipt fields, shared by the Claude and Codex hook responses.

    The summary appears only when the route kept an explanation; the decision
    id appears whenever its record write succeeded. The record's file stays
    unnamed: it holds the per-model reasoning the receipt deliberately keeps
    private, and the summary is what the parent needs to explain the pick."""
    fields: dict[str, str] = {}
    if explanation is not None:
        fields["explanation_summary"] = explanation["summary"]
    if decision_id:
        fields["decision_id"] = decision_id
    return fields


def append_decision(
    harness: str,
    payload: dict[str, Any],
    task_text: str,
    decision: RoutingDecision | UnselectedRoutingDecision,
    requested_model: str | None,
    *,
    routing_ms: int,
    display_model: str | None = None,
    candidate_display_names: Mapping[str, str] | None = None,
    deadline: float | None = None,
) -> str | None:
    """Write a decision without allowing filesystem failures to block routing."""
    try:
        path = session_log_path(harness, payload.get("session_id"))
        if path is None:
            return
        preview = next((line.strip() for line in task_text.splitlines() if line.strip()), None)
        if preview is not None and len(preview) > PREVIEW_CHARS:
            preview = preview[:PREVIEW_CHARS] + "…"
        original = payload.get("tool_input")
        original = original if isinstance(original, dict) else {}
        candidates = []
        for model, candidate_harness in decision.route_options:
            candidate = {"model": model, "harness": candidate_harness}
            candidate_display_name = (candidate_display_names or {}).get(model)
            if isinstance(candidate_display_name, str) and candidate_display_name.strip():
                candidate["display_model"] = candidate_display_name[:240]
            candidates.append(candidate)
        record = {
            "v": SCHEMA_VERSION,
            "type": DECISION_TYPE,
            "decision_id": uuid.uuid4().hex,
            "at": time.time(),
            "harness": harness,
            "kind": "subagent",
            "session_id": payload["session_id"],
            "tool_use_id": payload.get("tool_use_id"),
            **({"display_model": display_model[:240]} if display_model is not None else {}),
            "prompt": {
                "preview": preview,
                "sha256": hashlib.sha256(
                    task_text.encode("utf-8", errors="surrogatepass")
                ).hexdigest(),
                "length": len(task_text),
            },
            "original": {
                "model": original.get("model"),
                "subagent_type": original.get("subagent_type"),
            },
            "selected_model": decision.model,
            **({"unselected": True} if decision.model is None else {}),
            **({"canonical_model": decision.canonical_model} if decision.canonical_model else {}),
            "requested_model": requested_model,
            **({"effort": decision.reasoning_effort} if decision.reasoning_effort else {}),
            "candidates": candidates,
            **({"explanation": decision.explanation} if decision.explanation is not None else {}),
            "router_name": decision.router_name,
            "routing_ms": routing_ms,
            "rationale": decision.rationale,
            "raw_rationale": decision.raw_rationale,
        }
        _append(path, record, deadline)
        return record["decision_id"]
    except TimeoutError:
        # The plain lock cap (no deadline) has always skipped silently; warn only past a budget.
        if deadline is not None:
            logger.warning("Smart Router decision log locked past the routing budget; skipped it")
        return None
    except (OSError, TypeError, ValueError):
        return None


def _append(path: Path, record: dict[str, Any], deadline: float | None = None) -> None:
    line = (json.dumps(record, ensure_ascii=True) + "\n").encode("utf-8")
    LOG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags | os.O_EXCL, 0o600)
        created = True
    except FileExistsError:
        fd = os.open(path, flags, 0o600)
        created = False
    with os.fdopen(fd, "ab", buffering=0) as log:
        if created:
            for old in LOG_DIR.glob("*.jsonl"):
                try:
                    if old != path and old.stat().st_mtime < time.time() - RETENTION_SECONDS:
                        old.unlink()
                except OSError:
                    pass
        # Each write waits at most the per-write cap, and no longer than the deadline allows.
        wait = LOG_LOCK_TIMEOUT_S if deadline is None else deadline - time.monotonic()
        acquire_exclusive_file_lock(log, timeout=max(0.0, min(LOG_LOCK_TIMEOUT_S, wait)))
        try:
            os.write(log.fileno(), line)
        finally:
            release_file_lock(log)


def append_route_validation(harness: str, session_id: str, result: dict[str, Any]) -> None:
    """Record an unsupported or failed route validation; filesystem errors propagate to the caller."""
    path = session_log_path(harness, session_id)
    if path is None:
        raise ValueError("session id is required")
    _append(
        path,
        {
            "v": SCHEMA_VERSION,
            "type": ROUTE_VALIDATION_TYPE,
            "validation_id": uuid.uuid4().hex,
            "at": time.time(),
            "harness": harness,
            "session_id": session_id,
            **{key: result.get(key) for key in ROUTE_VALIDATION_FIELDS},
        },
    )


def append_cowork_display(payload: dict[str, Any], deadline: float | None = None) -> None:
    path = session_log_path(COWORK_HARNESS, payload.get("session_id"))
    tool = payload.get("tool_use_id")
    display = payload.get("display")
    if path is None or not isinstance(tool, str) or not 0 < len(tool) <= 128:
        return
    if not isinstance(display, dict):
        return
    record: dict[str, Any] = {
        "v": SCHEMA_VERSION,
        "type": "cowork_display",
        "at": time.time(),
        "harness": COWORK_HARNESS,
        "session_id": payload["session_id"],
        "tool_use_id": tool,
    }
    for key, choices in (
        ("phase", {"selected", "tool-completed"}),
        ("route_origin", {"stream", "tool-call"}),
        (
            "display_guard",
            {
                "rewrite-allowed",
                "server-review",
                "local-fallback-disabled",
                "guard-read-failed",
                "stream-not-observed",
            },
        ),
    ):
        value = display.get(key)
        if isinstance(value, str) and value in choices:
            record[key] = value
    for key in (
        "stream_label_produced",
        "native_call_has_label",
        "spawn_observed",
        "native_launch_reported",
        "tool_denied",
        "tool_error",
    ):
        if isinstance(value := display.get(key), bool):
            record[key] = value
    try:
        _append(path, record, deadline)
    except (OSError, TypeError, ValueError):
        pass


def read_decisions(harness: str, session_id: str) -> list[dict[str, Any]]:
    """Return a session's decision records in chronological file order."""
    return read_records(harness, session_id, DECISION_TYPE)


def read_history(harness: str, session_id: str) -> list[dict[str, Any]]:
    """Return a session's decision and route validation records in chronological file order."""
    return read_records(harness, session_id, (DECISION_TYPE, ROUTE_VALIDATION_TYPE))


def read_records(
    harness: str, session_id: str, record_type: str | tuple[str, ...]
) -> list[dict[str, Any]]:
    """Return a session's records of the given type or types in chronological file order."""
    record_types = (record_type,) if isinstance(record_type, str) else record_type
    path = session_log_path(harness, session_id)
    if path is None:
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        # A session without a log simply has no recorded decisions.
        return []
    # Other read failures (permissions, I/O) propagate: the caller must not
    # present an unreadable log as an empty history.
    records: list[dict[str, Any]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict):
            continue
        if record.get("v") != SCHEMA_VERSION or record.get("type") not in record_types:
            continue
        records.append(record)
    return records


def _is_unselected(record: dict[str, Any]) -> bool:
    """A fail-closed denial row: it names no model and says so explicitly."""
    return record.get("unselected") is True and record.get("selected_model") is None


def _selected_display(record: dict[str, Any]) -> str:
    if _is_unselected(record):
        return UNSELECTED_LABEL
    return _display_model(record.get("selected_model"), canonical=record.get("canonical_model"))


def overview(record: dict[str, Any]) -> dict[str, Any]:
    """Return the summary fields a UI pane shows for one decision record."""
    prompt = record.get("prompt")
    preview = prompt.get("preview") if isinstance(prompt, dict) else None
    return {
        "decision_id": record.get("decision_id"),
        "at": record.get("at"),
        "kind": record.get("kind"),
        "preview": preview,
        "selected_model": record.get("selected_model"),
        **({"unselected": True} if _is_unselected(record) else {}),
        "selected_model_display_name": _selected_display(record),
        **({"effort": record.get("effort")} if record.get("effort") else {}),
        "routing_ms": record.get("routing_ms"),
    }


def with_display_names(record: dict[str, Any]) -> dict[str, Any]:
    """Project decoded CLI names without changing stored IDs or Desktop profile labels."""
    projected = dict(record)
    if record.get("type") == DECISION_TYPE:
        projected["selected_model_display_name"] = _selected_display(record)
        if source := _model_source(record):
            projected["selected_model_source"] = source
    for key in (
        "candidates",
        "eligible_route_options",
        "ineligible_route_options",
        "available_route_options",
    ):
        options = record.get(key)
        if isinstance(options, list):
            projected[key] = [
                {**option, "display_name": _model_name(option.get("model"))}
                if isinstance(option, dict)
                else option
                for option in options
            ]
    return projected


def _age(at: object, now: float) -> str:
    if not isinstance(at, int | float) or not _is_number(at) or abs(at) > MAX_EPOCH_SECONDS:
        return "?"
    seconds = max(0, int(now - at))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _clean(text: str) -> str:
    """Replace control characters, so recorded text cannot drive the terminal."""
    return _CONTROL_CHARS.sub("\ufffd", text)


def _short_id(decision_id: object) -> str:
    return _clean(decision_id[:ID_PREFIX_CHARS]) if isinstance(decision_id, str) else "?"


def _truncate(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


def _model_name(model: object) -> str:
    if not isinstance(model, str):
        return "?"
    return _clean(unwrap_anthropic_gateway_model(model, hosted_only=False))


def _model_source(record: dict[str, Any]) -> str | None:
    """The selected service id, when the canonical id names the selection by another name."""
    canonical = record.get("canonical_model")
    if not isinstance(canonical, str) or not canonical.strip():
        return None
    source = _model_name(record.get("selected_model"))
    return source if source != _clean(canonical) else None


def _display_model(
    model: object,
    display_name: object = None,
    *,
    harness: object = None,
    canonical: object = None,
) -> str:
    """The router's canonical id when the record has one, else the model as recorded."""
    if isinstance(canonical, str) and canonical.strip():
        return _clean(canonical)
    if harness == COWORK_HARNESS and isinstance(display_name, str) and display_name.strip():
        return _clean(display_name)
    return _model_name(model)


def _is_number(value: object) -> bool:
    if not isinstance(value, int | float) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an integer too large for a float
        return False


def _is_listed(record: dict[str, Any]) -> bool:
    """Mirror the Claude logs pane's row filter so both harnesses list the same records."""
    summary = overview(record)
    decision_id = summary["decision_id"]
    preview = summary["preview"]
    return (
        isinstance(decision_id, str)
        and bool(decision_id)
        and _is_number(summary["at"])
        and abs(summary["at"]) <= MAX_EPOCH_SECONDS
        and (preview is None or isinstance(preview, str))
        and (isinstance(summary["selected_model"], str) or summary.get("unselected") is True)
        and _is_number(summary["routing_ms"])
    )


def _is_validation(record: dict[str, Any]) -> bool:
    return record.get("type") == ROUTE_VALIDATION_TYPE


def _is_validation_listed(record: dict[str, Any]) -> bool:
    validation_id = record.get("validation_id")
    return (
        isinstance(validation_id, str)
        and bool(validation_id)
        and _is_number(record.get("at"))
        and abs(record["at"]) <= MAX_EPOCH_SECONDS
        and _is_number(record.get("validation_ms"))
    )


def _validation_task(record: dict[str, Any]) -> str:
    if record.get("validation_failed") is True:
        return "Failed to validate smart routing."
    if record.get("routing_disabled") is False:
        return "Warning: unsupported model list."
    return "Failed to enable smart routing."


def _table_row(record: dict[str, Any], now: float) -> tuple[str, ...]:
    if _is_validation(record):
        return (
            _short_id(record["validation_id"]),
            _age(record["at"], now),
            _validation_task(record),
            TABLE_EMPTY_CELL,
            TABLE_EMPTY_CELL,
            f"{round(record['validation_ms'])} ms",
        )
    summary = overview(record)
    # The router's recorded level; a spawn that kept its own effort is reconciled
    # by the detail view's receipt, not by this row.
    effort = summary.get("effort")
    routed_effort = _clean(" ".join(effort.split())) if isinstance(effort, str) else ""
    return (
        _short_id(summary["decision_id"]),
        _age(summary["at"], now),
        _clean(" ".join((summary["preview"] or PROMPT_PLACEHOLDER).split())),
        UNSELECTED_LABEL
        if _is_unselected(record)
        else _display_model(
            summary["selected_model"],
            record.get("display_model"),
            harness=record.get("harness"),
            canonical=record.get("canonical_model"),
        ),
        routed_effort or TABLE_EMPTY_CELL,
        f"{round(summary['routing_ms'])} ms",
    )


def _fit_columns(rows: Sequence[tuple[str, ...]], headers: tuple[str, ...]) -> list[int]:
    """Column widths that fit the box: the task column shrinks first, then the model."""
    widths = [max(len(cell) for cell in column) for column in zip(headers, *rows, strict=True)]
    task, model = TABLE_TASK_COLUMN, TABLE_MODEL_COLUMN
    overflow = sum(widths) + TABLE_COLUMN_GAP * (len(widths) - 1) - ROUTING_BOX_WIDTH
    widths[task] = max(TABLE_MIN_TASK_WIDTH, widths[task] - max(overflow, 0))
    overflow = sum(widths) + TABLE_COLUMN_GAP * (len(widths) - 1) - ROUTING_BOX_WIDTH
    widths[model] = max(len(headers[model]), widths[model] - max(overflow, 0))
    return widths


def _markdown_text(text: str) -> str:
    plain = html.escape(" ".join(_clean(text).split()), quote=False)
    return re.sub(r"[\\`*_\[\]{}()!|~$]", lambda match: f"&#{ord(match[0])};", plain)


def _markdown_table(headers: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> str:
    return "\n".join(
        "| " + " | ".join(_markdown_text(cell) for cell in row) + " |"
        for row in (headers, tuple("---" for _ in headers), *rows)
    )


def render_table(
    records: list[dict[str, Any]], *, now: float | None = None, markdown: bool = False
) -> str:
    """Render recent decisions and validations for terminal or Markdown chat output."""
    records = [
        record
        for record in records
        if (_is_validation_listed(record) if _is_validation(record) else _is_listed(record))
    ]
    if not records:
        message = "No routed subagents recorded this session yet."
        return message if markdown else draw_box([message])
    now = time.time() if now is None else now
    shown = records[-TABLE_MAX_ROWS:]
    rows = [_table_row(record, now) for record in shown]
    decisions = sum(not _is_validation(record) and not _is_unselected(record) for record in records)
    headers = ("ID", "WHEN", "TASK", "MODEL", "EFFORT", "ROUTING")
    if markdown:
        return "\n\n".join(
            [
                f"{decisions} routed subagents this session (showing last {len(shown)})",
                _markdown_table(headers, rows),
                "Show one: `/smart-router logs --id <ID>`",
            ]
        )
    widths = _fit_columns(rows, headers)
    table = [
        (TABLE_COLUMN_GAP * " ").join(
            _truncate(cell, width).ljust(width) for cell, width in zip(row, widths, strict=True)
        )
        for row in (headers, *rows)
    ]
    return "\n".join(
        [
            f"{decisions} routed subagents this session (showing last {len(shown)})",
            "",
            draw_box(table),
            "Show one: $smart-router logs --id <ID>",
        ]
    )


def _record_id(record: dict[str, Any]) -> str | None:
    value = record.get("decision_id") or record.get("validation_id")
    return value if isinstance(value, str) else None


def find_decision(records: list[dict[str, Any]], query: str) -> dict[str, Any]:
    """Resolve an exact decision or validation id, else a unique prefix of at least four characters."""
    exact = next((r for r in records if _record_id(r) == query), None)
    if exact is not None:
        return exact
    if len(query) < MIN_ID_PREFIX_CHARS:
        raise LookupError(f"decision id must be at least {MIN_ID_PREFIX_CHARS} characters")
    matches = [r for r in records if (_record_id(r) or "").startswith(query)]
    if not matches:
        raise LookupError("decision not found")
    if len(matches) > 1:
        raise LookupError(f"decision id prefix {query!r} is ambiguous; use more characters")
    return matches[0]


def _is_object(value: object) -> bool:
    return isinstance(value, dict)


def _is_detail_record(record: dict[str, Any]) -> bool:
    """Mirror the Claude detail view's validation of a decision record."""
    prompt = record.get("prompt")
    original = record.get("original")
    candidates = record.get("candidates")
    return (
        (
            prompt is None
            or (_is_object(prompt) and isinstance(prompt.get("preview", 0), str | None))
        )
        and (
            original is None
            or (_is_object(original) and isinstance(original.get("subagent_type", 0), str | None))
        )
        and (isinstance(record.get("selected_model"), str) or _is_unselected(record))
        and _is_number(record.get("routing_ms"))
        and isinstance(record.get("rationale", 0), str | None)
        and isinstance(candidates, list)
        and all(_is_object(c) and isinstance(c.get("model"), str) for c in candidates)
    )


def _labeled(label: str, value: str) -> list[str]:
    return textwrap.wrap(
        value,
        width=ROUTING_BOX_WIDTH,
        initial_indent=label.ljust(DETAIL_LABEL_WIDTH),
        subsequent_indent=" " * DETAIL_LABEL_WIDTH,
        break_on_hyphens=False,
    ) or [label]


def _unwrap_parens(text: str) -> str:
    """Drop one pair of parentheses that encloses all of `text`, such as the no-pick marker."""
    if not (text.startswith("(") and text.endswith(")")):
        return text
    depth = 0
    for char in text[1:-1]:
        depth += (char == "(") - (char == ")")
        if depth < 0:
            return text
    return text[1:-1].strip() if depth == 0 else text


def render_detail(
    record: dict[str, Any], *, now: float | None = None, markdown: bool = False
) -> str:
    """Render one decision like the Claude logs detail view."""
    # Rows from releases before the `unselected` marker still render as denials.
    if record.get("selected_model") is None and _is_detail_record({**record, "selected_model": ""}):
        rationale = _unwrap_parens(_clean(" ".join((record.get("rationale") or "").split())))
        rationale = rationale.removeprefix("denied:").lstrip()  # the line already says denied
        return "denied: no model selected" + (f" ({rationale})" if rationale else "")
    if not _is_detail_record(record):
        raise ValueError("Could not load this routing decision.")
    now = time.time() if now is None else now
    prompt = record.get("prompt") or {}
    original = record.get("original") or {}
    preview = prompt.get("preview")
    subagent = original.get("subagent_type")
    if isinstance(subagent, str) and re.search(r"(^|:)ucode-route-", subagent):
        subagent = None  # names a model, not a task type, so it would contradict the selection
    selected = record["selected_model"]
    rationale = (record["rationale"] or "").strip() or "No rationale returned."
    title = (
        f"Routing decision {_short_id(record.get('decision_id'))} · {_age(record.get('at'), now)}"
    )
    fields = [
        (
            "Prompt preview:",
            _clean(" ".join(preview.split())) if isinstance(preview, str) else PROMPT_PLACEHOLDER,
        ),
    ]
    if isinstance(subagent, str):
        fields.append(("Agent type:", _clean(subagent)))
    fields += [
        (
            "Selected Model:",
            _display_model(
                selected,
                record.get("display_model"),
                harness=record.get("harness"),
                canonical=record.get("canonical_model"),
            ),
        ),
    ]
    if source := _model_source(record):
        fields.append(("Model Source:", source))
    fields.append(("Routing time:", f"{record['routing_ms'] / 1000:.1f}s"))
    # Only the router's effort request is shown; a spawn or turn that kept its own
    # level is reconciled by its receipt, not by this record.
    if isinstance(record.get("effort"), str) and record["effort"]:
        fields.append(("Selected effort:", _clean(" ".join(record["effort"].split()))))
    fields.append(("Rationale:", _clean(" ".join(rationale.split()))))
    if markdown:
        rows = [(label.removesuffix(":"), value) for label, value in fields]
        heading = (
            f"**{_markdown_text(title)}**"
            if record.get("harness") == COWORK_HARNESS
            else f"### {_markdown_text(title)}"
        )
        lines = [heading, "", _markdown_table(("Field", "Value"), rows)]
    else:
        lines = [title, "", *(line for label, value in fields for line in _labeled(label, value))]
    if record["candidates"]:
        lines += ["", "**Candidates**", ""] if markdown else ["", "Candidates"]
        for candidate in record["candidates"]:
            is_selected = candidate["model"] == selected
            suffix = "  (selected)" if is_selected else ""
            # Candidates name their service id as offered; canonical ids are not shown here.
            display_model = _model_name(candidate["model"])
            if markdown:
                lines.append(f"- {_markdown_text(display_model)}{suffix}")
                continue
            line = f"  {'●' if is_selected else '○'} {display_model}{suffix}"
            lines.append(_truncate(line, ROUTING_BOX_WIDTH))
    if markdown:
        return "\n".join([*lines, "", "Back to the list: `/smart-router logs`"])
    return "\n".join([draw_box(lines), "Back to the list: $smart-router logs"])


def _validation_reason(record: dict[str, Any]) -> str:
    if record.get("validation_failed") is True:
        failure = record.get("validation_failure_reason")
        text = failure.strip() if isinstance(failure, str) else ""
        return text or "Smart Router couldn't validate this agent's model list."
    reason = record.get("routing_unsupported_reason")
    if not isinstance(reason, str):
        return ROUTE_VALIDATION_GENERIC_REASON
    if reason in ROUTE_VALIDATION_REASONS:
        return ROUTE_VALIDATION_REASONS[reason]
    text = reason.strip()
    return text if text and not REASON_CODE.fullmatch(text) else ROUTE_VALIDATION_GENERIC_REASON


def _model_reason(reason: object) -> str:
    return (
        MODEL_REASONS[reason]
        if isinstance(reason, str) and reason in MODEL_REASONS
        else "Not eligible for routing"
    )


def _is_option_list(value: object, *, with_reason: bool = False) -> bool:
    return isinstance(value, list) and all(
        _is_object(option)
        and isinstance(option.get("model"), str)
        and (not with_reason or isinstance(option.get("reason", 0), str | None))
        for option in value
    )


def render_validation_detail(record: dict[str, Any], *, markdown: bool = False) -> str:
    """Render one route validation like the Claude logs detail view."""
    if not (
        _is_number(record.get("validation_ms"))
        and _is_option_list(record.get("eligible_route_options"))
        and _is_option_list(record.get("ineligible_route_options"), with_reason=True)
        and _is_option_list(record.get("available_route_options"))
    ):
        raise ValueError("Could not load this route validation.")
    fields = [
        ("Reason:", _clean(" ".join(_validation_reason(record).split()))),
        ("Validation Time:", f"{record['validation_ms'] / 1000:.1f}s"),
    ]
    if markdown:
        rows = [(label.removesuffix(":"), value) for label, value in fields]
        lines = [_markdown_table(("Field", "Value"), rows)]
    else:
        lines = [line for label, value in fields for line in _labeled(label, value)]
    eligible = record["eligible_route_options"]
    ineligible = record["ineligible_route_options"]
    if eligible or ineligible:
        lines += ["", "**Models**", ""] if markdown else ["", "Models"]
        lines += [
            f"- {_markdown_text(_model_name(option['model']))} (eligible)"
            if markdown
            else f"✓ {_model_name(option['model'])}"
            for option in eligible
        ]
        for option in ineligible:
            reason = _model_reason(option.get("reason"))
            suffix = f"  {reason}" if reason else ""
            markdown_suffix = f": {_markdown_text(reason)}" if reason else ""
            lines.append(
                f"- {_markdown_text(_model_name(option['model']))} (ineligible){markdown_suffix}"
                if markdown
                else f"✗ {_model_name(option['model'])}{suffix}"
            )
    if record["available_route_options"]:
        lines += ["", "**Supported models**", ""] if markdown else ["", "Supported models"]
        lines += [
            f"- {_markdown_text(_model_name(option['model']))}"
            if markdown
            else f"  {_model_name(option['model'])}"
            for option in record["available_route_options"]
        ]
    if markdown:
        return "\n".join([*lines, "", "Back to the list: `/smart-router logs`"])
    lines = [_truncate(_clean(line), ROUTING_BOX_WIDTH) for line in lines]
    return "\n".join([draw_box(lines), "Back to the list: $smart-router logs"])


def clear_logs() -> None:
    """Remove the session log directory. Best effort, like clear_artifacts."""
    shutil.rmtree(LOG_DIR, ignore_errors=True)
