"""Shared Unity Gateway routing helpers for coding-agent sessions and subagents.

Both the Codex and Claude Code integrations route through the workspace's
configured router at ``/ai-gateway/routing/v1/routes:select``. The
harness-agnostic mechanics live here — the gateway call, the decision shape,
and the canary/audit/decision bookkeeping. Each harness supplies its own route
options, spawn-tool detector, model-id translation, and artifact paths.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import textwrap
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ucode import metrics
from ucode.constants import (
    CODEX_HOSTED_MODELS,
    GPT_FALLBACK_EFFORTS,
    MODEL_PROVIDER_SERVICE_HEADER,
    PRE_REASONING_GPT_PREFIXES,
    ROUTER_POLICIES_VERSION_ENV_VAR,
    has_non_version_dot,
    match_codex_hosted_model,
)
from ucode.os_compatibility.file_lock_cross_os import (
    acquire_exclusive_file_lock,
    release_file_lock,
)
from ucode.smart_routing.deadline import (
    MissOwner,
    commit,
    miss_owner,
    report_selection,
    run_with_deadline,
)
from ucode.smart_routing.rationale import format_rationale
from ucode.string_utils import unqualified_model_name
from ucode.ug_headers import parse_header_line, ug_headers

ROUTER_NAME = "stable"
ROUTER_NAME_ENV_VAR = "SMART_ROUTER_NAME"
ROUTING_PATH = "/ai-gateway/routing/v1/routes:select"
VALIDATION_PATH = "/ai-gateway/routing/v1/routes:validate"
MAX_ROUTE_OPTIONS = 128
REQUEST_TIMEOUT_S = 30.0
# The router answers 503 TASK_PROFILING_UNAVAILABLE (and gateways 429) while its profiler is
# briefly throttled; a short retry inside the same timeout usually routes the task instead of
# falling back to native.
ROUTE_MAX_RETRIES = 2
ROUTE_RETRYABLE_STATUS_CODES = frozenset({429, 503})
ROUTE_RETRY_MIN_ATTEMPT_S = 5.0
# Observed router 429 Retry-After is 60 s. Retry-After is honored up to that ceiling; a wait
# that would overrun the caller's timeout skips the retry and fails open.
ROUTE_RETRY_AFTER_MAX_SECONDS = 60.0
# One spawn's whole routing wait: auth, attachment context and selection share it. A route that
# misses it falls back as a failed selection does.
SPAWN_ROUTE_BUDGET_S = 10.0
SPAWN_ROUTE_TIMED_OUT_REASON = "router request timed out"
# The decision a bounded call returns once its budget is spent. Compared by identity, so no
# other decision can be mistaken for a timeout.
BUDGET_SPENT: tuple[None, str] = (None, SPAWN_ROUTE_TIMED_OUT_REASON)
# Effort levels the router may ask the client to apply. Anything else — including the
# "provider_default" sentinel the server sends when a policy sets no effort — leaves the
# spawn or turn on its own effort.
ROUTER_EFFORT_LEVELS = ("high", "max")
ROUTER_EFFORT_NONE_VALUE = "provider_default"
# Every effort level the gate ranks for clamping; the mod validates the forwarded
# level against the same ladder.
CLAUDE_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
_EFFORT_RANK = {level: rank for rank, level in enumerate(CLAUDE_EFFORT_LEVELS)}


def nearest_effort(effort: str, supported: tuple[str, ...]) -> str | None:
    """The reported level closest to the router's: the highest at or below it, else
    the lowest above it. None when the model reports no level this mapping knows."""
    if effort in supported:
        return effort
    rank = _EFFORT_RANK.get(effort)
    ranked = sorted((_EFFORT_RANK[level], level) for level in supported if level in _EFFORT_RANK)
    if rank is None or not ranked:
        return None
    at_or_below = [level for level_rank, level in ranked if level_rank <= rank]
    return at_or_below[-1] if at_or_below else ranked[0][1]


def routed_effort_level(
    effort: str | None,
    model: str,
    *,
    read_catalog: bool = True,
    claude_route: bool = False,
) -> str | None:
    """The routed level the selected model takes, or None when it accepts none.

    The model's levels come from its catalog entry (skipped for ``read_catalog``
    false — the Claude route must not read Codex's catalog, which lists claude
    models with none), else the hosted-model table, else family defaults: gateway
    GPT models take ``low``, ``medium`` and ``high``, and a claude model on the
    Claude route (``claude_route``) the same three, so a routed ``xhigh`` or
    ``max`` clamps to ``high``. Any other model gets none: a custom UC service or
    Foundry name establishes no model, even when it fronts Claude. A level the
    model lacks clamps to the nearest one by rank.
    """
    if effort is None:
        return None
    return nearest_effort(
        effort, _model_effort_levels(model, read_catalog=read_catalog, claude_route=claude_route)
    )


def _model_effort_levels(model: str, *, read_catalog: bool, claude_route: bool) -> tuple[str, ...]:
    """Levels the model accepts, from its catalog entry, the hosted table, or family."""
    # Claude Code names routed models by their gateway alias with a context suffix.
    model = unwrap_anthropic_gateway_model(model).removesuffix("[1m]")
    if read_catalog:
        levels = codex_catalog_efforts(model)
        if levels is not None:
            return levels
    hosted = match_codex_hosted_model(model, CODEX_HOSTED_MODELS)
    if hosted is not None:
        levels = hosted.efforts
        # Claude Code's routed spawns are only proven on `low`, `medium` and `high`.
        return (
            tuple(level for level in levels if level in GPT_FALLBACK_EFFORTS)
            if claude_route
            else levels
        )
    # A custom endpoint named like a family model is no family model: dots that
    # are not version separators, as in `gpt.prod.chat`, name a service path.
    stripped = model.removeprefix("system.ai.").removeprefix("databricks-")
    if has_non_version_dot(stripped):
        return ()
    key = codex_model_key(model)
    # Claude Code's routed spawns are only proven on `low`, `medium` and `high`.
    if key.startswith("gpt-") and not key.startswith(PRE_REASONING_GPT_PREFIXES):
        return GPT_FALLBACK_EFFORTS
    if key.startswith("claude-") and claude_route:
        return GPT_FALLBACK_EFFORTS
    return ()


def session_catalog_path(session_env_file: str | Path) -> Path:
    """The `.models.json` model catalog a launch leaves beside its session env file."""
    return Path(session_env_file).with_suffix(".models.json")


def codex_catalog_efforts(model: str) -> tuple[str, ...] | None:
    """Reasoning levels the session-side then configured Codex catalog lists for
    ``model``; None when neither lists it, ``()`` for a listed entry with no levels."""
    # Imported here, not at module scope: session_env imports this module first.
    from ucode.codex_config import custom_catalog_path
    from ucode.smart_routing.session_env import SESSION_ENV_VAR

    candidates: list[Path] = []
    session = os.environ.get(SESSION_ENV_VAR, "").strip()
    if session:
        candidates.append(session_catalog_path(session))
    configured = custom_catalog_path()
    if configured is not None:
        candidates.append(configured)
    for path in candidates:
        try:
            catalog = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        entries = catalog.get("models") if isinstance(catalog, dict) else None
        if not isinstance(entries, list):
            continue
        key = codex_model_key(model)
        # An exact slug wins; the normalized key is the fallback for prefixed ids.
        by_slug = {
            candidate["slug"]: candidate
            for candidate in entries
            if isinstance(candidate, dict) and isinstance(candidate.get("slug"), str)
        }
        entry = by_slug.get(model) or next(
            (
                candidate
                for slug, candidate in by_slug.items()
                if slug != model and codex_model_key(slug) == key
            ),
            None,
        )
        if entry is None:
            continue
        levels = entry.get("supported_reasoning_levels")
        if not isinstance(levels, list):
            # A malformed entry resolves nothing here; a further catalog may list the model.
            continue
        efforts = tuple(
            level["effort"]
            for level in levels
            if isinstance(level, dict)
            and isinstance(level.get("effort"), str)
            and level["effort"]
            and level["effort"] != "none"
        )
        return efforts
    return None


def codex_model_key(model: str) -> str:
    """The catalog's key for a model: its service prefix dropped, dots as dashes."""
    return model.removeprefix("system.ai.").removeprefix("databricks-").replace(".", "-")


SUBAGENT_ROUTING_DISCLAIMER = (
    "Spawned subagents are routed independently based on their own complexity."
)
ROUTING_BOX_WIDTH = 73
_ANTHROPIC_AIGW_MODEL_RE = re.compile(r"^anthropic-aigw-[0-9a-fA-F]{7,8}-(.+)$")
_ANTHROPIC_AIGW_DESKTOP_MODEL_RE = re.compile(
    r"anthropic-aigw-([0-9]+(?:\.[0-9]+)*)(\[(?:1m|200k)\])?"
)
_FERNET_TOKEN_RE = re.compile(r"^gAAAAA[A-Za-z0-9_-]+={0,2}$")
_EXPLANATION_MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,159}")


def format_switch_message(model: str, reason: str | None, effort: str | None = None) -> str:
    """Format the first-prompt routed-model notice."""
    lines = [
        "Using Unity Gateway Smart Router.",
        f"Selected Model : {model}",
        *([f"Effort : {effort}"] if effort else []),
        *([f"Reason : {reason}"] if reason else []),
        SUBAGENT_ROUTING_DISCLAIMER,
    ]
    return _format_box(lines)


def format_subagent_message(
    model: str,
    reason: str | None,
    *,
    subagent_name: str | None = None,
    prompt: str | None = None,
    effort: str | None = None,
) -> str:
    """Format a routed-subagent notice without the first-prompt disclaimer."""
    lines = [
        "Using Unity Gateway Smart Router - Subagent",
        *(
            [f"Subagent : {subagent_name}"]
            if subagent_name
            else [f"Prompt : {prompt}"]
            if prompt
            else []
        ),
        f"Selected Model : {model}",
        *([f"Effort : {effort}"] if effort else []),
        *([f"Reason : {reason}"] if reason else []),
    ]
    return _format_box(lines)


def _format_box(lines: list[str]) -> str:
    return draw_box(
        [
            wrapped
            for line in lines
            for wrapped in (textwrap.wrap(line, width=ROUTING_BOX_WIDTH) or [""])
        ]
    )


def draw_box(fitted_lines: list[str]) -> str:
    """Draw lines already no wider than ROUTING_BOX_WIDTH in the routing-card box."""
    border = "─" * (ROUTING_BOX_WIDTH + 2)
    return "\n".join(
        [
            f"┌{border}┐",
            *(f"│ {line:<{ROUTING_BOX_WIDTH}} │" for line in fitted_lines),
            f"└{border}┘",
        ]
    )


@dataclass(frozen=True)
class RoutingDecision:
    """One model selection returned by the Unity Gateway router."""

    model: str
    rationale: str = ""
    route_options: tuple[tuple[str, str | None], ...] = ()
    router_name: str = ""
    raw_rationale: str | None = None
    explanation: dict[str, Any] | None = None
    # Effort the router asked to apply to this spawn or turn; None everywhere
    # until a server that sends reasoning_effort returns one.
    reasoning_effort: str | None = None
    # The router's canonical model id for the pick (routes:select `params.canonical_model`);
    # None from a server that does not send it, so displays fall back to ``model``.
    canonical_model: str | None = None

    def display_message(
        self,
        model_label: str | None = None,
        *,
        is_subagent: bool = False,
        subagent_name: str | None = None,
        prompt: str | None = None,
    ) -> str:
        """Return the boxed smart-routing notice with the router's rationale.

        Used by both the launch-time notice and the subagent-routing hook so the
        "what" (model) and the "why" (rationale) are surfaced consistently.
        ``model_label`` overrides the shown model id (e.g. a harness-translated
        id); defaults to ``model``.
        """
        if is_subagent:
            return format_subagent_message(
                model_label or self.model,
                self.rationale,
                subagent_name=subagent_name,
                prompt=prompt,
                effort=self.reasoning_effort,
            )
        return format_switch_message(
            model_label or self.model, self.rationale, self.reasoning_effort
        )


@dataclass(frozen=True)
class SpawnRoute:
    tool_input: dict[str, Any]
    task: str
    decision: RoutingDecision
    routed_model: str


@dataclass(frozen=True)
class SubagentNoticeConfig:
    """Harness-specific fields and model formatting for subagent notices."""

    name_field: str
    prompt_field: str
    display_model_mapper: Callable[[str], str] | None = None
    leading_newline: bool = False
    name_suffix: str = ""
    show_message: bool = True

    def name(self, tool_input: dict[str, Any]) -> str | None:
        return _nonempty_string(tool_input.get(self.name_field))

    def prompt(self, tool_input: dict[str, Any]) -> str | None:
        return _nonempty_string(tool_input.get(self.prompt_field))

    def display_model(self, decision_model: str, routed_model: str) -> str:
        if self.display_model_mapper is None:
            return routed_model
        display_model = self.display_model_mapper(decision_model)
        return display_model if display_model != decision_model else routed_model

    def message(
        self,
        decision: RoutingDecision,
        routed_model: str,
        tool_input: dict[str, Any],
    ) -> str:
        subagent_name = self.name(tool_input)
        if self.name_suffix:
            subagent_name = f"{subagent_name or 'subagent'}{self.name_suffix}"
        message = decision.display_message(
            model_label=decision.canonical_model
            or self.display_model(decision.model, routed_model),
            is_subagent=True,
            subagent_name=subagent_name,
            prompt=self.prompt(tool_input),
        )
        return f"\n{message}" if self.leading_newline else message


def _nonempty_string(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def plaintext_string(value: Any) -> str | None:
    text = _nonempty_string(value)
    if text is None or _FERNET_TOKEN_RE.fullmatch(text):
        return None
    return text


def claude_discovery_model_id(model_id: str) -> str:
    """Match the reversible model IDs returned by Claude Code's gateway discovery."""
    if "claude" in model_id.lower() or "anthropic" in model_id.lower():
        return model_id
    checksum = hashlib.sha256(model_id.encode("utf-8")).hexdigest()[:8]
    return f"anthropic-aigw-{checksum}-{model_id}"


def claude_desktop_model_id(model_id: str) -> str:
    """Encode non-Claude system.ai IDs for Desktop, preserving all other routing IDs."""
    return claude_desktop_model(model_id)[0]


def claude_desktop_model(model_id: str) -> tuple[str, bool]:
    """Return the Desktop ID and its GPT context preference together."""
    from ucode.databricks import maybe_add_gpt_1m_suffix

    original = unwrap_anthropic_gateway_model(model_id)
    if not original.startswith("system.ai."):
        return model_id, False
    name = unqualified_model_name(original).lower().removeprefix("databricks-")
    if name.startswith(("claude-", "claude_")):
        return model_id, False

    model = maybe_add_gpt_1m_suffix(original)
    hint = re.search(r"\[(?:1m|200k)\]$", model)
    suffix = ""
    if hint:
        model, suffix = model[: hint.start()], hint.group()
    prefers_1m = suffix == "[1m]" and maybe_add_gpt_1m_suffix(model) == model + suffix
    return encode_anthropic_gateway_model(model) + suffix, prefers_1m


def encode_anthropic_gateway_model(model: str) -> str:
    """Encode a literal routing ID; callers own any context hints."""
    return "anthropic-aigw-" + ".".join(
        "".join(f"{byte:03d}" for byte in part.encode("utf-8")) for part in model.split(".")
    )


def unwrap_anthropic_gateway_model(model: str, *, hosted_only: bool = True) -> str:
    """Decode aliases; hosted_only=False also decodes numeric custom/provider IDs.

    Outer context hints apply only to system.ai; custom brackets belong inside the payload.
    """
    if match := _ANTHROPIC_AIGW_DESKTOP_MODEL_RE.fullmatch(model):
        payload, suffix = match.groups()
        parts = payload.split(".")
        if any(len(part) % 3 for part in parts):
            return model
        try:
            original = ".".join(
                bytes(int(part[index : index + 3]) for index in range(0, len(part), 3)).decode(
                    "utf-8"
                )
                for part in parts
            )
        except ValueError:
            return model
        if (
            (hosted_only and not original.startswith("system.ai."))
            or not original.removeprefix("system.ai.")
            or not original.isprintable()
            or any(character.isspace() for character in original)
        ):
            return model
        if original.startswith("system.ai."):
            return original + (suffix or "")
        return original
    if match := _ANTHROPIC_AIGW_MODEL_RE.fullmatch(model):
        return match.group(1)
    return model


def _explanation_model_id(model: str) -> str:
    model = unwrap_anthropic_gateway_model(model)
    if model.startswith("system.ai."):
        return model.removeprefix("system.ai.").removesuffix("[1m]")
    # Brackets can be part of a catalog-qualified custom service name.
    return model if len(model.split(".")) >= 3 else model.removesuffix("[1m]")


def launches_as_bare_twin(model: str, offered: list[str]) -> bool:
    """Whether ``model`` is a literal catalog ``<name>[1m]`` offered beside ``<name>``, which
    Claude Code launches as ``<name>`` because it drops a trailing [1m] as a context tag."""
    model_id = _explanation_model_id(model)
    bare = model_id.removesuffix("[1m]")
    return bare != model_id and bare in {_explanation_model_id(name) for name in offered}


def _explanation_model_aliases(models: list[str]) -> dict[str, str]:
    """Map explanation IDs to offered IDs; a catalog name's trailing [1m] is Claude Code's
    1M-context hint, which the gateway omits, but an exact name always wins."""
    ids = [_explanation_model_id(model) for model in models]
    aliases = {model: model for model in ids}
    for model in ids:
        aliases.setdefault(model.removesuffix("[1m]"), model)
    return aliases


def _safe_explanation_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    clean = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value)
    clean = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()[:limit]
    return clean or None


def _valid_explanation_number(value: Any, *, non_negative: bool = False) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and abs(value) <= 1e12
        and math.isfinite(value)
        and (not non_negative or value >= 0)
    )


def _valid_explanation_details(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and len(value) <= 8
        and all(
            isinstance(key, str)
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9_. -]{0,63}", key)
            and _valid_explanation_number(number)
            for key, number in value.items()
        )
    )


def _parse_routing_explanation(
    value: Any,
    routed_model: str,
    offered_routes: tuple[tuple[str, str | None], ...],
) -> dict[str, Any] | None:
    if isinstance(value, str):
        try:
            if len(value.encode("utf-8")) > 65536:
                return None
            value = json.loads(value)
        except (UnicodeEncodeError, ValueError, RecursionError):
            return None
    if not isinstance(value, dict) or len(value) > 32:
        return None
    try:
        if len(json.dumps(value, allow_nan=False).encode("utf-8")) > 65536:
            return None
    except (TypeError, ValueError, UnicodeEncodeError, RecursionError):
        return None

    selected_model = value.get("selected_model")
    summary = _safe_explanation_text(value.get("summary"), 2000)
    task_understanding = value.get("task_understanding")
    models = value.get("models")
    if not isinstance(task_understanding, list) or len(task_understanding) > 8:
        return None
    normalized_task_understanding = []
    for item in task_understanding:
        text = _safe_explanation_text(item, 240)
        if not text:
            return None
        normalized_task_understanding.append(text)
    aliases = _explanation_model_aliases([routed_model, *(model for model, _ in offered_routes)])
    if (
        not isinstance(selected_model, str)
        or not _EXPLANATION_MODEL_ID_RE.fullmatch(selected_model)
        or aliases.get(selected_model) != _explanation_model_id(routed_model)
        or not summary
        or not isinstance(models, list)
        or len(models) < 1
    ):
        return None

    offered_models = {_explanation_model_id(model) for model, _ in offered_routes}
    model_ids: list[str] = []
    selected_ids: list[str] = []
    numeric_fields = {
        "quality_estimate": False,
        "estimated_cost_usd": True,
        "routing_score": False,
    }
    detail_fields = ("components", "difference_from_winner")
    normalized_models = []
    for candidate in models:
        if not isinstance(candidate, dict):
            return None
        model_id = candidate.get("id")
        name = _safe_explanation_text(candidate.get("name"), 128)
        reason = _safe_explanation_text(candidate.get("reason"), 1200)
        selected = candidate.get("selected")
        considered = candidate.get("considered")
        if (
            not isinstance(model_id, str)
            or not _EXPLANATION_MODEL_ID_RE.fullmatch(model_id)
            or not name
            or not reason
            or not isinstance(selected, bool)
            or not isinstance(considered, bool)
            or (selected and not considered)
        ):
            return None
        model_ids.append(model_id)
        if selected:
            selected_ids.append(model_id)
        if any(
            field in candidate
            and not _valid_explanation_number(candidate[field], non_negative=non_negative)
            for field, non_negative in numeric_fields.items()
        ):
            return None
        if any(
            field in candidate and not _valid_explanation_details(candidate[field])
            for field in detail_fields
        ):
            return None
        normalized_candidate = {
            "id": model_id,
            "name": name,
            "selected": selected,
            "considered": considered,
            "reason": reason,
        }
        normalized_candidate.update(
            {field: candidate[field] for field in numeric_fields if field in candidate}
        )
        normalized_candidate.update(
            {field: dict(candidate[field]) for field in detail_fields if field in candidate}
        )
        normalized_models.append(normalized_candidate)

    resolved_ids = {aliases.get(model_id) for model_id in model_ids}
    if (
        len(model_ids) != len(offered_models)
        or resolved_ids != offered_models
        or len(model_ids) != len(set(model_ids))
        or selected_ids != [selected_model]
    ):
        return None
    normalized = {
        "selected_model": selected_model,
        "summary": summary,
        "task_understanding": normalized_task_understanding,
        "models": normalized_models,
    }
    if "formula" in value:
        formula = _safe_explanation_text(value["formula"], 500)
        if not formula:
            return None
        normalized["formula"] = formula

    identity_fields = ("session_id", "tool_use_id")
    evidence = value.get("evidence")
    normalized_evidence = {}
    for source, destination in ((value, normalized), (evidence, normalized_evidence)):
        if not isinstance(source, dict):
            continue
        for field in identity_fields:
            if field not in source:
                continue
            identity = source[field]
            if identity is None:
                destination[field] = None
                continue
            if (
                not isinstance(identity, str)
                or len(identity.encode("utf-16-le", errors="surrogatepass")) // 2 > 256
                or re.search(r"[\x00-\x1f\x7f-\x9f]", identity)
            ):
                return None
            destination[field] = identity
    if normalized_evidence:
        normalized["evidence"] = normalized_evidence
    return normalized


def _explanation_matches_request_ids(explanation: dict[str, Any], payload: dict[str, Any]) -> bool:
    """Reject explanation identities that do not describe this spawn request."""
    evidence = explanation.get("evidence")
    sources = (explanation, evidence) if isinstance(evidence, dict) else (explanation,)
    for field in ("session_id", "tool_use_id"):
        identities = [
            source[field] for source in sources if field in source and source[field] is not None
        ]
        if not identities:
            continue
        expected = payload.get(field)
        if (
            not isinstance(expected, str)
            or not expected
            or any(identity != expected for identity in identities)
        ):
            return False
    return True


def stored_explanation(value: Any, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Re-validate a persisted pick's explanation for the reading request.

    The returned dict is built from an explicit allowlist — summary,
    selected_model and well-formed models entries — so a pick file's unknown
    fields never reach the receipt or the session log, and an invalid name or
    reason is dropped rather than stored as None."""
    if not isinstance(value, dict):
        return None
    summary = _safe_explanation_text(value.get("summary"), 2000)
    if not summary or not _explanation_matches_request_ids(value, payload):
        return None
    cleaned: dict[str, Any] = {"summary": summary}
    selected_model = _safe_explanation_text(value.get("selected_model"), 128)
    if selected_model:
        cleaned["selected_model"] = selected_model
    models = value.get("models")
    sanitized_models = []
    for model in models if isinstance(models, list) else ():
        model_id = _safe_explanation_text(model.get("id"), 128) if isinstance(model, dict) else None
        if not model_id:
            sanitized_models = None
            break
        entry: dict[str, Any] = {"id": model_id}
        for field, limit in (("name", 128), ("reason", 1200)):
            text = _safe_explanation_text(model.get(field), limit) if field in model else None
            if text:
                entry[field] = text
        for flag in ("selected", "considered"):
            if isinstance(model.get(flag), bool):
                entry[flag] = model[flag]
        sanitized_models.append(entry)
    if sanitized_models:
        cleaned["models"] = sanitized_models
    return cleaned


def configured_router_name() -> str:
    """Return the environment-selected router, falling back to ``stable``."""
    return os.environ.get(ROUTER_NAME_ENV_VAR, "").strip() or ROUTER_NAME


def configured_policy_version(env: Mapping[str, str] | None = None) -> str:
    """The preset-selected routing policy version; blank or "0" sends today's requests.

    ROUTER_POLICIES_VERSION is internal, set by the SMART_ROUTER_CONFIG_VERSION
    presets. "0" comes from the flag-style clears that turn routing off wholesale.
    ``env`` lets a caller pass a preset-resolved environment (Cowork captures the
    policy at configure time, before any launch applied the selector).
    """
    source = os.environ if env is None else env
    value = source.get(ROUTER_POLICIES_VERSION_ENV_VAR, "").strip()
    return "" if value == "0" else value


# The router needs the user's latest intent, not a pasted document; this stays well
# inside server request limits. Pasted documents usually put the actual instruction
# after them, so the tail is kept. The byte bound backs the character cap for
# wide scripts, where 8192 characters would exceed the advertised size.
MAX_USER_INSTRUCTION_CHARS = 8192
MAX_USER_INSTRUCTION_BYTES = 8192


def capped_user_instruction(text: str) -> str:
    """Bound the latest-user instruction, keeping the tail where the instruction lives."""
    tail = text[-MAX_USER_INSTRUCTION_CHARS:]
    # Transcripts can carry lone surrogates (a pasted half-emoji from JSON);
    # "replace" keeps the encode from raising and failing the routing call.
    encoded = tail.encode("utf-8", errors="replace")
    if len(encoded) > MAX_USER_INSTRUCTION_BYTES:
        # Byte-slicing can split a codepoint; the ignored partial is dropped.
        tail = encoded[-MAX_USER_INSTRUCTION_BYTES:].decode("utf-8", errors="ignore")
    return tail


def route_selector(
    router_name: str,
    *,
    policy_version: str | None = None,
    latest_user_instruction: str | None = None,
    attachment_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the ``route_selector`` request field.

    Subagent-spawn and first-prompt callers opt into the shared policy layer by
    passing ``policy_version``; every other request keeps today's selector shape.
    ``latest_user_instruction`` is the human's most recent message — never subagent
    task text — and is user content, so callers must not log it unredacted.
    ``attachment_context`` is the resolver hook's payload and rides on every
    first-prompt and spawn call regardless of ``policy_version``; it is user
    content too and must never be logged.
    """
    selector: dict[str, Any] = {"router_name": router_name}
    if policy_version or attachment_context is not None:
        smart_router: dict[str, Any] = {}
        if policy_version:
            smart_router["policy_version"] = policy_version
            if isinstance(latest_user_instruction, str) and latest_user_instruction.strip():
                smart_router["latest_user_instruction"] = capped_user_instruction(
                    latest_user_instruction
                )
        if attachment_context is not None:
            smart_router["attachment_context"] = attachment_context
        selector["config"] = {"smart_router": smart_router}
    return selector


def route_options_for(models: Iterable[str], harness: str) -> list[tuple[str, str]]:
    """Return one ``(model, harness)`` option per distinct model id, unchanged and in order."""
    return [(model, harness) for model in dict.fromkeys(models)]


def capped_route_models(models: list[str]) -> list[str]:
    """Keep a model list at or below MAX_ROUTE_OPTIONS, preferring Claude families.

    Over the limit, the highest-versioned Claude of each family comes first so
    routing keeps working. Aliases are decoded only to recognize the family; the
    original ids are returned, so lists at or below the limit keep their order.
    """
    if len(models) <= MAX_ROUTE_OPTIONS:
        return models
    from ucode.databricks import map_claude_family_models

    original_by_decoded: dict[str, str] = {}
    for model in models:
        original_by_decoded.setdefault(
            unwrap_anthropic_gateway_model(model, hosted_only=False), model
        )
    preferred = [
        original_by_decoded[decoded]
        for decoded in map_claude_family_models(list(original_by_decoded)).values()
    ]
    return list(dict.fromkeys([*preferred, *models]))[:MAX_ROUTE_OPTIONS]


# Per-harness session and subagent header names that AI Gateway reads.
_SESSION_HEADER_NAMES = {
    "claude": ("x-claude-code-session-id", "x-claude-code-agent-id"),
    "codex": ("session-id", "thread-id"),
}


def attribution_headers(
    harness: str,
    *,
    session_id: Any = None,
    agent_id: Any = None,
    harness_headers: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Headers that attribute a routing call to the harness session and subagent that made it.

    ``harness_headers`` are the custom headers the harness sends on its own inference requests;
    without a User-Agent there, it names ucode. Session and agent IDs come from the hook payload.
    Absent or unsendable values are omitted, never sent empty.
    """
    from ucode.telemetry import ucode_user_agent, ug_version

    session_name, agent_name = _SESSION_HEADER_NAMES[harness]
    ids = {session_name: session_id, agent_name: agent_id}
    headers: dict[str, tuple[str, str]] = {}
    for name, value in [*(harness_headers or {}).items(), *ids.items()]:
        parsed = parse_header_line(f"{name}: {value}") if isinstance(value, str) else None
        if parsed:
            headers[parsed[0].casefold()] = parsed
    headers.setdefault("user-agent", ("User-Agent", ucode_user_agent(ug_version())))
    return dict(headers.values())


def _post_route(
    request: urllib.request.Request, workspace: str, timeout: float, attempt: int
) -> tuple[Any, str | None, str | None]:
    """One ``routes:select`` attempt: ``(payload, reason, retry_after)``.

    ``retry_after`` is set (possibly empty) only for a retryable status.
    """
    request_started = time.perf_counter()
    status = None
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", None)
            return json.loads(response.read().decode("utf-8")), None, None
    except urllib.error.HTTPError as exc:
        status = exc.code
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace").strip()
        except OSError:
            pass
        reason = f"router returned HTTP {exc.code}"
        if detail:
            reason = f"{reason}: {detail[:300]}"
        retry_after = None
        if exc.code in ROUTE_RETRYABLE_STATUS_CODES:
            retry_after = (exc.headers.get("Retry-After") if exc.headers else None) or ""
        return None, reason, retry_after
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        return None, f"router request failed: {exc}", None
    finally:
        metrics.record(
            metrics.HTTP_REQUEST_DURATION_MS,
            (time.perf_counter() - request_started) * 1000,
            workspace=workspace,
            api_operation=metrics.api_operation(request.full_url),
            http_method="POST",
            http_status_code=status,
            attempt=attempt,
        )
        metrics.annotate(http_status_code=status)


SelectionResult = tuple[RoutingDecision | None, str | None]


def _select_route(
    workspace: str,
    token: str,
    task: str,
    route_options: Iterable[tuple[str, str | None]],
    *,
    router_name: str,
    provider: str | None = None,
    timeout: float = REQUEST_TIMEOUT_S,
    attribution_headers: Mapping[str, str] | None = None,
    policy_version: str | None = None,
    latest_user_instruction: str | None = None,
    attachment_context: dict[str, Any] | None = None,
    accept_reasoning_effort: bool = False,
) -> tuple[RoutingDecision | None, str | None]:
    """POST one ``routes:select`` request and return the router's pick.

    ``route_options`` are ``(model, harness)`` pairs sent as given. The gateway
    canonicalizes model names itself and returns the option it was sent, so a
    pick that was not offered is rejected. Returns ``(decision, error)``; a
    failed call yields ``(None, reason)`` so callers can fail open.
    """
    # Import cost, not a cycle: ucode.workspace loads the UI stack the audit hook skips.
    from ucode.workspace import workspace_headers

    metrics.annotate(routing_trigger=metrics.routing_trigger())
    offered_routes = tuple(route_options)
    body = {
        "route_options": [
            {"model": model, "harness": harness} for model, harness in offered_routes
        ],
        "task": {"prompt": task},
        "route_selector": route_selector(
            router_name,
            policy_version=policy_version,
            latest_user_instruction=latest_user_instruction,
            attachment_context=attachment_context,
        ),
    }
    request = urllib.request.Request(
        workspace.rstrip("/") + ROUTING_PATH,
        data=json.dumps(body).encode("utf-8"),
        headers={
            **(attribution_headers or {}),
            **ug_headers(),
            **workspace_headers(workspace),
            **({MODEL_PROVIDER_SERVICE_HEADER: provider} if provider else {}),
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    deadline = time.perf_counter() + timeout
    attempt = 1
    while True:
        payload, reason, retry_after = _post_route(
            request,
            workspace,
            timeout if attempt == 1 else deadline - time.perf_counter(),
            attempt,
        )
        if retry_after is None or attempt > ROUTE_MAX_RETRIES:
            break
        from ucode.databricks import http_retry_delay

        delay = http_retry_delay(
            retry_after or None,
            attempt - 1,
            retry_after_max_seconds=ROUTE_RETRY_AFTER_MAX_SECONDS,
        )
        # A retry only runs while it still has time for a full answer within the caller's bound.
        if time.perf_counter() + delay + ROUTE_RETRY_MIN_ATTEMPT_S > deadline:
            break
        metrics.record(
            metrics.HTTP_RETRY_COUNT,
            1,
            api_operation=metrics.api_operation(request.full_url),
            http_method="POST",
        )
        time.sleep(delay)
        attempt += 1
    if reason is not None:
        return None, reason

    model = _selected_model(payload)
    if model is None:
        return None, "router returned no model selection"
    if model not in {offered for offered, _ in offered_routes}:
        return None, f"router selected a model it was not offered: {model!r}"
    raw_rationale = payload.get("rationale")
    raw_rationale = raw_rationale if isinstance(raw_rationale, str) else ""
    rationale = format_rationale(payload["route_selection"][0], raw_rationale)
    params = payload["route_selection"][0].get("params")
    raw_explanation = params.get("routing_explanation") if isinstance(params, dict) else None
    explanation = _parse_routing_explanation(raw_explanation, model, offered_routes)
    if raw_explanation is not None and explanation is None:
        logging.getLogger(__name__).debug(
            "Discarded routing explanation: invalid schema or offered-model identities"
        )
    reasoning_effort = _router_reasoning_effort(params) if accept_reasoning_effort else None
    canonical_model = (
        _safe_explanation_text(params.get("canonical_model"), 160)
        if isinstance(params, dict)
        else None
    )
    return (
        RoutingDecision(
            model=model,
            rationale=rationale,
            route_options=offered_routes,
            router_name=router_name,
            raw_rationale=raw_rationale if rationale != raw_rationale else None,
            explanation=explanation,
            reasoning_effort=reasoning_effort,
            canonical_model=canonical_model,
        ),
        None,
    )


_timed_select_route = metrics.timed(
    metrics.ROUTING_DECISION_DURATION_MS, reason_result=True, continued_with_fallback=True
)(_select_route)


def select_route(
    workspace: str,
    token: str,
    task: str,
    route_options: Iterable[tuple[str, str | None]],
    **kwargs: Any,
) -> SelectionResult:
    """POST one ``routes:select`` request, bounded by the caller's miss owner when there is one.

    Under a bounded call the selection's outcome is handed to its boundary whether the request
    returns or raises, so the boundary publishes one observation with the labels it captured.
    """
    owner = miss_owner.get()
    if owner is None:
        return _timed_select_route(workspace, token, task, route_options, **kwargs)
    if not owner.begin_selection():
        return BUDGET_SPENT
    if workspace and token:
        metrics.bind(workspace, token)
    labels: dict[str, Any] = {}
    reason: str | None = None
    try:
        with metrics.capture_labels() as labels:
            result = _select_route(workspace, token, task, route_options, **kwargs)
        reason = result[1]
        return result
    finally:
        owner.finish_selection(
            reason,
            labels=labels,
            workspace=metrics.destination(workspace) if workspace else None,
        )


def _router_reasoning_effort(params: Any) -> str | None:
    """Return the routed effort level; anything unrecognized is None so an older
    server or policy never disturbs the session."""
    if not isinstance(params, dict):
        return None
    raw_effort = params.get("reasoning_effort")
    if raw_effort in ROUTER_EFFORT_LEVELS:
        return raw_effort
    if (
        isinstance(raw_effort, str)
        and raw_effort.strip()
        and raw_effort != ROUTER_EFFORT_NONE_VALUE
    ):
        logging.getLogger(__name__).debug("Discarded routed reasoning effort: %r", raw_effort)
    return None


def spawn_assignment(tool_input: dict[str, Any]) -> str | None:
    return next(
        (
            value
            for field in ("prompt", "description", "message")
            if (value := plaintext_string(tool_input.get(field))) is not None and value.strip()
        ),
        None,
    )


def explicit_spawn_model(value: Any) -> str | None:
    """A caller-named model on a spawn input, or None when routing should choose.

    Blank values and ``inherit`` name no model (``inherit`` defers to the
    session's model), so those spawns still route.
    """
    if not isinstance(value, str):
        return None
    model = value.strip()
    if not model or model.lower() == "inherit":
        return None
    return model


def report_spawn_timeout(started: float, owner: MissOwner | None = None) -> None:
    """Publish a spawn's timeout: its fallback failure, and its duration if a selection ran."""
    report_selection(started, SPAWN_ROUTE_TIMED_OUT_REASON, clock=time.monotonic, owner=owner)


def run_within[T](deadline: float, fn: Callable[[], T]) -> T | None:
    """Use the shared deadline worker; the spawn boundary owns timeout telemetry."""
    return run_with_deadline(fn, deadline, message=None, clock=time.monotonic)


def resolve_spawn_route(
    payload: dict[str, Any],
    *,
    is_spawn_agent: Callable[[Any], bool],
    decision_fn: Callable[[str], tuple[RoutingDecision | None, str | None]],
    model_id_mapper: Callable[[str], str],
    deadline: float | None = None,
    settled: Callable[[str | None], None] | None = None,
) -> SpawnRoute | None:
    """Resolve one subagent-spawn payload to a routed model.

    ``deadline`` is the spawn's absolute routing deadline. Selection runs inside it, and a
    pick that arrives after it is never applied: the spawn gets the same fallback as a
    failed selection. ``settled``, once the boundary has decided, receives the reason the
    spawn settled on: the timeout reason for a miss, otherwise the selection's own reason.
    """
    if not is_spawn_agent(payload.get("tool_name")):
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    # A model the caller named is an explicit choice; keep it instead of routing.
    if (named_model := explicit_spawn_model(tool_input.get("model"))) is not None:
        logging.getLogger(__name__).debug(
            "Smart Router skipped subagent: caller named model %r", named_model
        )
        return None
    # Agent names and encrypted messages carry no assignment the router can judge.
    task = spawn_assignment(tool_input)
    if task is None:
        logging.getLogger(__name__).debug(
            "Smart Router skipped subagent: no plaintext assignment text"
        )
        return None
    with metrics.subagent_routing():
        if deadline is None:
            decision, reason = decision_fn(task)
        else:
            started = time.monotonic()
            owner = MissOwner(deadline, clock=time.monotonic)
            scope = miss_owner.set(owner)
            try:
                bounded = run_within(deadline, lambda: decision_fn(task))
            finally:
                miss_owner.reset(scope)
            # The boundary publishes this spawn's one observation: a settled result's outcome,
            # or the timeout for a result that missed the deadline.
            if bounded is None or bounded is BUDGET_SPENT:
                reason = SPAWN_ROUTE_TIMED_OUT_REASON
                decision = None
                report_spawn_timeout(started, owner)
            else:
                decision, reason = bounded
                # A reason from a decision that never selected is not a routing failure.
                report_selection(
                    started,
                    reason if owner.selection_started else None,
                    clock=time.monotonic,
                    owner=owner,
                )
        if settled is not None:
            settled(reason)
    if decision is None:
        logging.getLogger(__name__).debug(
            "Smart Router could not route subagent: %s", reason or "no routing decision"
        )
        http_status = re.match(r"router returned HTTP ([1-5]\d\d)(?::|$)", reason or "")
        if http_status:
            safe_reason = f"router returned HTTP {http_status[1]}"
        elif reason and reason.startswith("router request failed:"):
            safe_reason = "router request failed"
        elif reason == "router returned no model selection":
            safe_reason = reason
        elif reason and reason.startswith("router selected a model it was not offered:"):
            safe_reason = "router selected a model it was not offered"
        else:
            safe_reason = "routing failed"
        logging.getLogger(__name__).warning(
            "Smart Router could not route subagent: %s; using the original model", safe_reason
        )
        return None
    if decision.explanation is not None and not _explanation_matches_request_ids(
        decision.explanation, payload
    ):
        logging.getLogger(__name__).debug(
            "Discarded routing explanation: session or tool-call identity does not match request"
        )
        decision = replace(decision, explanation=None)
    if decision.reasoning_effort is not None and any(
        _nonempty_string(tool_input.get(field)) for field in ("effort", "reasoning_effort")
    ):
        # An effort the spawn already carries wins over the router's, so the
        # decision does not propose a routed override for this call.
        decision = replace(decision, reasoning_effort=None)
    routed_model = model_id_mapper(decision.model)
    return SpawnRoute(tool_input, task, decision, routed_model)


def route_spawn_tool(
    payload: dict[str, Any],
    *,
    is_spawn_agent: Callable[[Any], bool],
    decision_fn: Callable[[str], tuple[RoutingDecision | None, str | None]],
    model_id_mapper: Callable[[str], str],
    notice_config: SubagentNoticeConfig,
    record_decision: Callable[[dict[str, Any], str, RoutingDecision, str, float | None], None]
    | None = None,
    deadline: float | None = None,
) -> dict[str, Any] | None:
    """Route one subagent-spawn call, omitting the notice when the config hides it."""
    route = resolve_spawn_route(
        payload,
        is_spawn_agent=is_spawn_agent,
        decision_fn=decision_fn,
        model_id_mapper=model_id_mapper,
        deadline=deadline,
    )
    if route is None:
        return None
    if route.decision.reasoning_effort is not None:
        # Codex names the override `reasoning_effort` and denies unknown fields, so
        # the level is resolved against the selected model; records and notices
        # show the level actually applied.
        route = replace(
            route,
            decision=replace(
                route.decision,
                reasoning_effort=routed_effort_level(
                    route.decision.reasoning_effort, route.routed_model
                ),
            ),
        )

    updated_input: dict[str, Any] = {**route.tool_input, "model": route.routed_model}
    if route.decision.reasoning_effort:
        updated_input["reasoning_effort"] = route.decision.reasoning_effort
    output: dict[str, Any] = {
        "hookEventName": "PreToolUse",
        "permissionDecision": "allow",
        "updatedInput": updated_input,
    }
    result: dict[str, Any] = {"hookSpecificOutput": output}
    if notice_config.show_message:
        # Include the same routing notice in both hook response fields.
        routing_message = notice_config.message(
            route.decision,
            route.routed_model,
            route.tool_input,
        )
        output["permissionDecisionReason"] = routing_message
        result["systemMessage"] = routing_message

    def record(_result: dict[str, Any], deadline_s: float | None) -> None:
        if record_decision is not None:
            record_decision(payload, route.task, route.decision, route.routed_model, deadline_s)

    # The native caller discards a pick past the cutoff, so the hook records and prints nothing
    # for one that lands after its own deadline either.
    return commit(deadline, lambda: result, record=record)


def record_session_start(canary_path: Path, payload: dict[str, Any]) -> None:
    """Write a canary proving the harness trusted and ran the routing hooks."""
    _write_json(
        canary_path,
        {
            "session_id": payload.get("session_id"),
            "model": payload.get("model"),
            "at": time.time(),
        },
    )


def record_subagent_start(
    decisions_path: Path,
    audit_path: Path,
    payload: dict[str, Any],
    *,
    claim_notice: bool = True,
) -> dict[str, Any]:
    """Record a native start; model equality alone cannot identify its call."""
    record = {
        "event": "subagent_start",
        "agent_id": payload.get("agent_id"),
        "agent_type": payload.get("agent_type"),
        "model": payload.get("model"),
        "tool_use_id": payload.get("tool_use_id"),
        "session_id": payload.get("session_id"),
        "at": time.time(),
    }
    if not claim_notice:
        # Native activity already renders its model; leave hook notices available.
        record["verification_notice_claimed"] = False
    return _record_subagent_event(decisions_path, audit_path, record)


def record_subagent_result(
    decisions_path: Path, audit_path: Path, payload: dict[str, Any]
) -> dict[str, Any] | None:
    """Use the native tool result to bind a routing decision to its child."""
    failed = payload.get("hook_event_name") == "PostToolUseFailure"
    response = payload.get("tool_response")
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except ValueError:
            if not failed:
                return None
            response = {}
    if not failed and not isinstance(response, dict):
        return None
    response = response if isinstance(response, dict) else {}
    agent_id = response.get("agentId") or response.get("agent_id")
    if not failed and (not isinstance(agent_id, str) or not agent_id):
        return None
    record = {
        "event": "subagent_failure" if failed else "subagent_result",
        "agent_id": None if failed else agent_id,
        # The hook's top-level model belongs to the parent, not this child.
        "model": None if failed else response.get("resolvedModel"),
        "tool_use_id": payload.get("tool_use_id"),
        "session_id": payload.get("session_id"),
        "at": time.time(),
    }
    return _record_subagent_event(decisions_path, audit_path, record)


def subagent_hook_output(
    record: dict[str, Any] | None, *, agent_name: str, show_model: bool
) -> dict[str, str] | None:
    if record is None:
        return None
    matched = record.get("matches_router_decision")
    if (
        matched is True
        and show_model
        and record.get("verification_notice_claimed", True)
        and not record.get("verification_already_recorded")
    ):
        return {
            "systemMessage": f"Smart Routing verified. Subagent is using {record.get('model')}."
        }
    if matched is False:
        logging.getLogger(__name__).debug(
            "Smart Routing mismatch: router requested %s, but %s started %s",
            record.get("requested_model"),
            agent_name,
            record.get("model"),
        )
    return None


# Each hook reads under the 1 s audit lock and the files only shrink on revert, so
# correlation reads only the newest rows; a spawn's decision, start and result are recent.
# ponytail: an older decision stays unknown; prune per session if one call outlives the window.
AUDIT_READ_WINDOW_BYTES = 4 * 1024 * 1024


def audit_lock_path(audit_path: Path) -> Path:
    return audit_path.with_suffix(".lock")


def _record_subagent_event(
    decisions_path: Path, audit_path: Path, record: dict[str, Any]
) -> dict[str, Any]:
    try:
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        # Starts and results can arrive in either order, in different processes.
        with audit_lock_path(audit_path).open("a+b") as lock:
            acquire_exclusive_file_lock(lock, timeout=1.0)
            try:
                _correlate_subagent_event(
                    record,
                    _read_jsonl(decisions_path, max_bytes=AUDIT_READ_WINDOW_BYTES),
                    _read_jsonl(audit_path, max_bytes=AUDIT_READ_WINDOW_BYTES),
                )
                _append_jsonl(audit_path, record)
            finally:
                release_file_lock(lock)
    except OSError as exc:
        # Audit storage must not prevent the agent from running.
        logging.getLogger(__name__).debug(
            "Subagent audit event was not saved: %s", type(exc).__name__
        )
    return record


def _correlate_subagent_event(
    record: dict[str, Any], decisions: list[dict[str, Any]], audit: list[dict[str, Any]]
) -> None:
    session_id, tool_id, agent_id = (
        record.get(key) for key in ("session_id", "tool_use_id", "agent_id")
    )
    if not isinstance(session_id, str) or not session_id:
        return
    candidates = []
    if isinstance(tool_id, str) and tool_id:
        candidates = [
            row
            for row in decisions
            if row.get("session_id") == session_id and row.get("tool_use_id") == tool_id
        ]
    elif record["event"] == "subagent_start" and isinstance(agent_id, str) and agent_id:
        # Codex starts carry the child's session ID; results carry the parent's.
        bindings = {
            (row.get("session_id"), row.get("decision_id"))
            for row in audit
            if row.get("event") == "subagent_result"
            and row.get("agent_id") == agent_id
            and session_id in (row.get("session_id"), agent_id)
            and isinstance(row.get("decision_id"), str)
            and isinstance(row.get("session_id"), str)
        }
        if len(bindings) == 1:
            binding = next(iter(bindings))
            candidates = [
                row
                for row in decisions
                if (row.get("session_id"), row.get("decision_id")) == binding
            ]
    if len(candidates) != 1:
        return
    decision = candidates[0]
    if record["event"] == "subagent_result" and record["model"] is None:
        models = {
            row["model"]
            for row in audit
            if row.get("event", "subagent_start") == "subagent_start"
            and row.get("agent_id") == agent_id
            and row.get("session_id") in (session_id, agent_id)
            and isinstance(row.get("model"), str)
            and row["model"]
        }
        if len(models) == 1:
            record["model"] = models.pop()
            record["model_source"] = "subagent_start"
    actual_model = record["model"]
    record.update(
        decision_id=decision.get("decision_id"),
        router_model=decision.get("router_model"),
        requested_model=decision.get("requested_model"),
        matches_router_decision=(
            decision.get("requested_model") == actual_model
            if isinstance(actual_model, str) and actual_model
            else None
        ),
    )
    if record["matches_router_decision"] is True:
        # Both hooks may confirm the same spawn. Claim its notice under the audit lock.
        record["verification_already_recorded"] = any(
            row.get("decision_id") == record["decision_id"]
            and row.get("matches_router_decision") is True
            and row.get("verification_notice_claimed", True)
            for row in audit
        )


def write_decision_record(
    decisions_path: Path,
    payload: dict[str, Any],
    task_name: str,
    decision: RoutingDecision,
    requested_model: str,
    *,
    include_task_text: bool = True,
) -> None:
    """Record a routing decision so a later SubagentStart can reconcile it."""
    tool_input = payload.get("tool_input")
    original_input = tool_input if isinstance(tool_input, dict) else {}
    task_fields = (
        {"task_name": task_name}
        if include_task_text
        else {
            "task_sha256": hashlib.sha256(task_name.encode("utf-8")).hexdigest(),
            "task_length": len(task_name),
        }
    )
    _append_jsonl(
        decisions_path,
        {
            "decision_id": uuid.uuid4().hex,
            "session_id": payload.get("session_id"),
            "tool_use_id": payload.get("tool_use_id"),
            "original_model": original_input.get("model"),
            "original_subagent_type": original_input.get("subagent_type"),
            **task_fields,
            "router_model": decision.model,
            "requested_model": requested_model,
            **({"effort": decision.reasoning_effort} if decision.reasoning_effort else {}),
            "route_options": [
                {"model": model, "harness": harness} for model, harness in decision.route_options
            ],
            "router_name": decision.router_name,
            **(
                {"explanation": decision.explanation}
                if include_task_text and decision.explanation is not None
                else {}
            ),
            # Persisted for diagnosis: an empty value means the gateway returned
            # no rationale (vs. a placement bug in how we surface it).
            "rationale": decision.rationale,
            "raw_rationale": decision.raw_rationale
            if decision.raw_rationale is not None
            else decision.rationale,
            "at": time.time(),
        },
    )


def clear_artifacts(paths: Iterable[Path]) -> None:
    """Remove ucode-owned routing canary/audit/decision files."""
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            continue


def _selected_model(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    selections = payload.get("route_selection")
    if not isinstance(selections, list) or not selections:
        return None
    selection = selections[0]
    if not isinstance(selection, dict):
        return None
    option = selection.get("route_option")
    if not isinstance(option, dict):
        return None
    model = option.get("model")
    return model if isinstance(model, str) and model else None


def _read_jsonl(path: Path, *, max_bytes: int | None = None) -> list[dict[str, Any]]:
    try:
        with path.open("rb") as handle:
            if max_bytes is not None and handle.seek(0, os.SEEK_END) > max_bytes:
                handle.seek(-max_bytes, os.SEEK_END)
                handle.readline()  # Drop the row the window starts inside.
            else:
                handle.seek(0)
            lines = handle.read().decode("utf-8").splitlines()
    except OSError:
        return []
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload) + "\n")
    except OSError:
        return


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
    except OSError:
        return
