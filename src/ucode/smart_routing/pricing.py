"""Per-token model prices and the cost of coding-agent token usage.

The launcher fetches rates from the AI Gateway's endpoint-rates API (``prices_from_endpoint_rates``)
and keeps a launch-specific cache (``price_cache_path``) for the savings pricer to read; this module
defines that cache and the arithmetic. A token class with no rate makes a response unpriceable, and
the pricer drops the estimate rather than undercount it. The API returns per-million-token
dollar rates for input, output, and cache tokens (5-minute and 1-hour writes, and reads), which the
estimate needs because fixed multipliers don't hold across models (Opus 5.5 cache reads bill at
0.05x input, Opus 4.8's at 0.1x). A model whose org has no DBU-to-dollar conversion stays unpriced.

Stdlib-only on purpose: the savings pricer imports this in a fresh process after every turn, and the
CLI's usual imports (Rich, Typer, the Databricks SDK, even ``urllib.request``) take about a second.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, fields
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, NamedTuple

from ucode.os_compatibility.file_lock_cross_os import (
    acquire_exclusive_file_lock,
    release_file_lock,
)

# Older caches can contain colliding keys for numeric UC namespaces.
_PRICE_CACHE_VERSION = 3
# Launches refresh rates; failed refreshes may use each model's last rates for one day.
_PRICE_CACHE_MAX_AGE_SECONDS = 24 * 60 * 60
_MILLION = Decimal(1_000_000)
_CONTEXT_SUFFIX_RE = re.compile(r"\[[^\]]*\]$")
_ANTHROPIC_AIGW_PREFIX_RE = re.compile(r"^anthropic-aigw-[0-9a-f]{7,8}-")
# The gateway reports some served models by their provider id, e.g. Bedrock's
# `anthropic.claude-haiku-4-5-20251001-v1:0` for a request to `system.ai.claude-haiku-4-5`.
_PROVIDER_PREFIX_RE = re.compile(r"^(?:(?:us|eu|apac|au|jp|global)\.)?anthropic\.")
_PROVIDER_SUFFIX_RE = re.compile(r"(?:-20\d{6})?(?:-v\d+(?::\d+)?)?$")
# Other served models are reported by a deployment id that drifts from the model service name:
# `glm-5.3-flash` for `system.ai.glm-5-3-flash`, `glm-5-3-colo-on-sp-v1` for `system.ai.glm-5-3`.
_DEPLOYMENT_SUFFIX_RE = re.compile(r"-colo-on-[a-z0-9]+(?:-v\d+(?::\d+)?)?$")
# Only known native version spellings override a possible UC namespace.
_DEPLOYMENT_VERSION_RE = re.compile(
    r"(?:databricks-)?(?:gpt|claude-(?:opus|sonnet|haiku))-\d+(?:\.\d+){2}(?:-[\w-]+)?$"
)


def model_key(model: str) -> str:
    """Collapse the spellings of one model id that Claude Code and the gateway use.

    Mirrors ``routing.unwrap_anthropic_gateway_model`` + ``routing.normalize_model`` without
    importing ``routing``, whose ``urllib.request`` import alone costs ~0.2s of pricer startup.
    Also drops a ``[1m]`` context-window selector (a window, not a price), and known provider
    prefixes and deployment suffixes. Otherwise a three-part name retains its UC namespace:
    ``glm-5.3.1-flash`` can be a custom service with different prices from
    ``system.ai.glm-5-3-1-flash``. Native accounting uses the requested service identity;
    an ambiguous response spelling alone cannot establish its hosted billing identity.
    """
    name = _CONTEXT_SUFFIX_RE.sub("", (model or "").strip().lower())
    name = _ANTHROPIC_AIGW_PREFIX_RE.sub("", name).rsplit("/", 1)[-1]
    if (
        not name.startswith("system.ai.")
        and not _PROVIDER_PREFIX_RE.match(name)
        and not _DEPLOYMENT_VERSION_RE.fullmatch(name)
        and re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", name)
    ):
        # Preserve UC namespaces, including numeric schemas, while normalizing served
        # version IDs such as gpt-5.1.2-codex to the hosted model's dashed spelling.
        return name
    for prefix in ("system.ai.", "databricks-"):
        if name.startswith(prefix):
            name = name[len(prefix) :]
    name, provider = _PROVIDER_PREFIX_RE.subn("", name)
    name = name.split("@", 1)[0]
    if provider:
        name = _PROVIDER_SUFFIX_RE.sub("", name)
    name = _DEPLOYMENT_SUFFIX_RE.sub("", name)
    # Model service names spell versions with dashes.
    return name.replace(".", "-")


@dataclass(frozen=True)
class ModelPrice:
    """USD per million tokens by token class; ``None`` where the gateway reports no rate."""

    input: Decimal | None = None
    output: Decimal | None = None
    cache_read: Decimal | None = None
    cache_write_5m: Decimal | None = None
    cache_write_1h: Decimal | None = None
    # Set only after resolving every destination of a custom service to this hosted model.
    billing_model: str | None = None
    native_responses_base_cache_writes: bool = False


_RATE_FIELDS = tuple(
    field.name
    for field in fields(ModelPrice)
    if field.name not in ("billing_model", "native_responses_base_cache_writes")
)


class TokenUsage(NamedTuple):
    """One model response's billed tokens, split by the classes that are priced separately."""

    input: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    cache_read: int = 0
    output: int = 0

    @classmethod
    def from_message_usage(
        cls, usage: Mapping[str, Any], *, uncovered_writes_1h: bool = False
    ) -> TokenUsage:
        """Read an Anthropic Messages ``usage`` object as Claude Code records it in transcripts.

        Cache writes are split by TTL because a 1-hour write bills at twice the input rate and a
        5-minute write at 1.25x; ug enables 1-hour caching. Writes the breakdown doesn't cover are
        billed as 5-minute writes, the API's default TTL. A caller whose usage never carries the
        breakdown, but whose session ran with 1-hour caching, sets ``uncovered_writes_1h`` so those
        writes aren't undercounted at the 5-minute rate.
        """
        creation = usage.get("cache_creation")
        creation = creation if isinstance(creation, Mapping) else {}
        write_1h = _count(creation.get("ephemeral_1h_input_tokens"))
        write_5m = _count(creation.get("ephemeral_5m_input_tokens"))
        uncovered = max(_count(usage.get("cache_creation_input_tokens")) - write_1h - write_5m, 0)
        if uncovered_writes_1h:
            write_1h += uncovered
        else:
            write_5m += uncovered
        return cls(
            input=_count(usage.get("input_tokens")),
            cache_write_5m=write_5m,
            cache_write_1h=write_1h,
            cache_read=_count(usage.get("cache_read_input_tokens")),
            output=_count(usage.get("output_tokens")),
        )


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def token_cost(price: ModelPrice, tokens: TokenUsage) -> Decimal | None:
    """USD cost of one response, or None when a token class it used has no rate.

    Returning None rather than pricing a missing rate at zero keeps callers from showing a figure
    that silently undercounts.
    """
    total = Decimal(0)
    for count, rate in (
        (tokens.input, price.input),
        (tokens.cache_write_5m, price.cache_write_5m),
        (tokens.cache_write_1h, price.cache_write_1h),
        (tokens.cache_read, price.cache_read),
        (tokens.output, price.output),
    ):
        if count <= 0:
            continue
        if rate is None:
            return None
        total += Decimal(count) * rate
    return total / _MILLION


def _rate(raw: object) -> Decimal | None:
    if isinstance(raw, bool) or not isinstance(raw, int | float | str) or not str(raw).strip():
        return None
    try:
        rate = Decimal(str(raw).strip())
    except InvalidOperation:
        return None
    return rate if rate.is_finite() and rate >= 0 else None


def _dump_price(price: ModelPrice) -> dict[str, str | bool]:
    values: dict[str, str | bool] = {
        name: str(value) for name in _RATE_FIELDS if (value := getattr(price, name)) is not None
    }
    if price.billing_model is not None:
        values["billing_model"] = price.billing_model
    if price.native_responses_base_cache_writes:
        values["native_responses_base_cache_writes"] = True
    return values


def load_price(raw: object) -> ModelPrice | None:
    """Read one model's rates from a price-cache entry shape."""
    if not isinstance(raw, Mapping):
        return None
    billing_model = raw.get("billing_model")
    if billing_model is not None and not isinstance(billing_model, str):
        return None
    return ModelPrice(
        **{name: _rate(raw.get(name)) for name in _RATE_FIELDS},
        billing_model=billing_model,
        native_responses_base_cache_writes=raw.get("native_responses_base_cache_writes") is True,
    )


# The endpoint-rates API groups each model's costs by unit; the estimate is in dollars.
_DOLLARS_UNIT = "USD"
# `TokenType` enum names → the ``ModelPrice`` field each bills. CACHE_CREATION is the API's default
# 5-minute cache write; CACHE_CREATION_1H is the 1-hour write ug enables.
_TOKEN_TYPE_FIELDS = {
    "TOKEN_TYPE_INPUT": "input",
    "TOKEN_TYPE_OUTPUT": "output",
    "TOKEN_TYPE_CACHE_CREATION": "cache_write_5m",
    "TOKEN_TYPE_CACHE_CREATION_1H": "cache_write_1h",
    "TOKEN_TYPE_CACHE_READ": "cache_read",
}


def prices_from_endpoint_rates(rates: Iterable[object]) -> dict[str, ModelPrice]:
    """Map endpoint-rates ``EndpointRate`` entries to prices keyed by their model service.

    Reads the ``USD`` group of each entry's ``costs`` (a per-million-token ``cost`` per
    ``token_type``). The API omits the dollar group when the org has no DBU-to-dollar conversion
    configured; those models are left unpriced rather than shown in DBUs.
    """
    prices: dict[str, ModelPrice] = {}
    for rate in rates:
        if not isinstance(rate, Mapping):
            continue
        service = rate.get("model_service")
        costs = rate.get("costs")
        if not isinstance(service, str) or not service or not isinstance(costs, list):
            continue
        dollars = next(
            (c for c in costs if isinstance(c, Mapping) and c.get("unit") == _DOLLARS_UNIT), None
        )
        token_costs = dollars.get("token_costs") if isinstance(dollars, Mapping) else None
        if not isinstance(token_costs, list):
            continue
        rate_fields: dict[str, Decimal] = {}
        for entry in token_costs:
            if not isinstance(entry, Mapping):
                continue
            token_type = entry.get("token_type")
            field = _TOKEN_TYPE_FIELDS.get(token_type) if isinstance(token_type, str) else None
            value = _rate(entry.get("cost"))
            if field is not None and value is not None:
                rate_fields[field] = value
        price = ModelPrice(
            input=rate_fields.get("input"),
            output=rate_fields.get("output"),
            cache_read=rate_fields.get("cache_read"),
            cache_write_5m=rate_fields.get("cache_write_5m"),
            cache_write_1h=rate_fields.get("cache_write_1h"),
        )
        if price.input is not None or price.output is not None:
            prices[service] = price
    return prices


def workspace_digest(workspace: str) -> str:
    """Keep workspace selectors distinct without putting the host in filenames."""
    key = workspace.strip().lower().removeprefix("https://").rstrip("/")
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def price_cache_path(directory: Path, workspace: str) -> Path:
    """Rates for a full workspace key within the caller's cache directory."""
    return directory / f"model-prices-{workspace_digest(workspace)}.json"


class _PriceEntry(NamedTuple):
    price: ModelPrice | None
    fetched_at: float
    # Unlike an authoritative unpriced result, invalidation must allow a retry.
    invalidated: bool = False


def _dump_price_entry(entry: _PriceEntry) -> dict:
    if entry.invalidated:
        payload = {"invalidated": True}
    elif entry.price is None:
        payload = {"unpriced": True}
    else:
        payload = _dump_price(entry.price)
    return {**payload, "fetched_at": entry.fetched_at}


def _merge_price_entries(
    target: Path,
    incoming: dict[str, _PriceEntry],
    *,
    newer_wins: bool = False,
) -> None:
    """Merge validated entries into a cache under its lock.

    A refresh replaces each model's entry; with ``newer_wins`` (the copy path)
    an entry replaces the target's only when its fetch time is newer or an
    invalidation wins a timestamp tie. The
    target is read inside the lock, so a concurrent writer's entries survive
    the replace. Errors propagate so a late refresh still reports failure.
    """
    with target.with_name(f"{target.name}.lock").open("a") as lock:
        acquire_exclusive_file_lock(lock, timeout=5)
        try:
            merged = _read_price_entries(target, now=time.time())
            for model, entry in incoming.items():
                if not newer_wins:
                    merged[model] = entry
                    continue
                existing = merged.get(model)
                if existing is None or (entry.fetched_at, entry.invalidated) > (
                    existing.fetched_at,
                    existing.invalidated,
                ):
                    merged[model] = entry
            payload = {
                "version": _PRICE_CACHE_VERSION,
                "models": {model: _dump_price_entry(entry) for model, entry in merged.items()},
            }
            fd, temporary = tempfile.mkstemp(
                dir=target.parent, prefix=f".{target.name}.", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, separators=(",", ":"))
                os.replace(temporary, target)
            except BaseException:
                Path(temporary).unlink(missing_ok=True)
                raise
        finally:
            release_file_lock(lock)


def copy_fresh_price_entries(source: Path, target: Path) -> None:
    """Copy another cache's fresh entries into this one, keeping the newer
    fetch time per model so stale source entries never overwrite fresh target
    rates. Retryable invalidations travel with the entries so an older copy
    cannot restore a price invalidated by a later refresh.

    Reading goes through the same validated entries every consumer uses, and
    writing through the one shared locked writer. A failed copy leaves the
    target unchanged.
    """
    entries = _read_price_entries(source, now=time.time())
    if not entries:
        return
    with suppress(OSError, RuntimeError, ValueError):
        target.parent.mkdir(parents=True, exist_ok=True)
        _merge_price_entries(target, entries, newer_wins=True)


def write_price_cache(
    path: Path,
    prices: Mapping[str, ModelPrice],
    *,
    refreshed_models: Iterable[str] = (),
    invalidated_models: Iterable[str] = (),
    now: float | None = None,
    create_parent: bool = True,
) -> None:
    """Replace successfully refreshed models while preserving other models' fresh rates.

    Models requested but absent from ``prices`` are recorded as unpriced until the same
    expiry as priced models. They remain absent from the prices returned to consumers.
    Invalidated models retain a timestamped marker that prevents older copies from
    restoring the price. Readers exclude them from fresh keys, allowing a retry.
    """
    if create_parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    fetched_at = time.time() if now is None else now
    entries = {
        model_key(model): _PriceEntry(None, fetched_at, invalidated=True)
        for model in invalidated_models
    }
    entries.update({model_key(model): _PriceEntry(None, fetched_at) for model in refreshed_models})
    entries.update(
        {model_key(model): _PriceEntry(price, fetched_at) for model, price in prices.items()}
    )
    _merge_price_entries(path, entries)


def _read_price_entries(path: Path, *, now: float) -> dict[str, _PriceEntry]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != _PRICE_CACHE_VERSION:
        return {}
    models = payload.get("models")
    if not isinstance(models, dict):
        return {}
    entries = {}
    for key, raw in models.items():
        if not isinstance(key, str) or not isinstance(raw, dict):
            continue
        fetched_at = raw.get("fetched_at")
        if (
            not isinstance(fetched_at, (int, float))
            or isinstance(fetched_at, bool)
            or not 0 <= now - fetched_at < _PRICE_CACHE_MAX_AGE_SECONDS
        ):
            continue
        if raw.get("invalidated") is True:
            entries[key] = _PriceEntry(None, fetched_at, invalidated=True)
        elif raw.get("unpriced") is True:
            entries[key] = _PriceEntry(None, fetched_at)
        else:
            price = load_price(raw)
            if price is not None and (price.input is not None or price.output is not None):
                entries[key] = _PriceEntry(price, fetched_at)
    return entries


def read_price_cache_keys(path: Path, *, now: float | None = None) -> set[str]:
    """Return fresh priced and explicitly unpriced model keys."""
    entries = _read_price_entries(path, now=time.time() if now is None else now)
    return {key for key, entry in entries.items() if not entry.invalidated}


def read_price_cache_with_expiry(
    path: Path, *, now: float | None = None
) -> dict[str, tuple[ModelPrice, float]] | None:
    """Load unexpired prices and their Unix expiry times from the same cache snapshot."""
    entries = _read_price_entries(path, now=time.time() if now is None else now)
    return {
        key: (entry.price, entry.fetched_at + _PRICE_CACHE_MAX_AGE_SECONDS)
        for key, entry in entries.items()
        if entry.price is not None
    } or None


def read_price_cache(path: Path, *, now: float | None = None) -> dict[str, ModelPrice] | None:
    """Load unexpired prices keyed by ``model_key``; unknown ages are not usable."""
    entries = read_price_cache_with_expiry(path, now=now)
    return {key: price for key, (price, _) in entries.items()} if entries else None
