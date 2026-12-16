"""Price coding-agent token sums into a smart-routing savings estimate.

Each routed child's tokens are compared with the main model selected when it ran.
Unrouted children add their actual cost to both totals, without a routing saving.
First-prompt routing uses the pre-routing main model for main and routed-child work
until a manual model switch. Unknown usage or child attribution hides the estimate.

The mod persists cumulative usage after each turn. Keep imports lightweight because
it runs this module in a fresh process to price each snapshot.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from itertools import chain
from pathlib import Path

from ucode.constants import AGENT_CLAUDE, ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR
from ucode.smart_routing.pricing import (
    _PRICE_CACHE_MAX_AGE_SECONDS,
    ModelPrice,
    TokenUsage,
    model_key,
    read_price_cache_with_expiry,
    token_cost,
    workspace_digest,
)

MODULE = "ucode.smart_routing.savings"
USAGE_FILENAME = "savings-usage.json"
_USAGE_VERSION = 2
_USAGE_RETENTION_SECONDS = 30 * 24 * 3600
_REQUEST_HISTORY_LIMIT = 200
_CENT = Decimal("0.01")


def usage_directory(app_dir: Path, workspace: str, *, agent: str = AGENT_CLAUDE) -> Path:
    """Durable native-session snapshots for one fully selected workspace."""
    return app_dir / f"{agent}-savings" / workspace_digest(workspace)


def _write_usage(path: Path, document: dict) -> None:
    from ucode.config_io import atomic_write_json
    from ucode.os_compatibility.file_lock_cross_os import (
        acquire_exclusive_file_lock,
        release_file_lock,
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    # Serialize expiry with saves so cleanup cannot delete another session's fresh snapshot.
    with (path.parent / ".usage.lock").open("a") as lock:
        acquire_exclusive_file_lock(lock, timeout=5)
        try:
            atomic_write_json(path, document)
            cutoff = time.time() - _USAGE_RETENTION_SECONDS
            for previous in chain(path.parent.glob("*.json"), path.parent.glob(".*.json.*.tmp")):
                try:
                    if (
                        previous != path
                        and not previous.is_symlink()
                        and previous.is_file()
                        and previous.stat().st_mtime < cutoff
                    ):
                        previous.unlink()
                except OSError:
                    # Retention failure must not discard the snapshot just saved.
                    pass
        finally:
            release_file_lock(lock)


write_usage = _write_usage


def _valid_token_usage(usage: object) -> bool:
    if not isinstance(usage, dict):
        return False

    def counts(source: dict, keys: tuple[str, ...]) -> bool:
        return all(
            key not in source or (type(source[key]) is int and source[key] >= 0) for key in keys
        )

    token_keys = (
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
    )
    if not counts(usage, token_keys):
        return False
    has_counts = any(key in usage for key in token_keys)
    if "cache_creation" not in usage:
        return has_counts
    split = usage["cache_creation"]
    split_keys = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
    return (
        isinstance(split, dict)
        and counts(split, split_keys)
        and (has_counts or any(key in split for key in split_keys))
        and (
            "cache_creation_input_tokens" not in usage
            or sum(split.get(key, 0) for key in split_keys) <= usage["cache_creation_input_tokens"]
        )
    )


def uses_base_cache_writes(model: str, *, native_responses: bool = False) -> bool:
    """Recognize hosted GPT Responses models, including verified Claude aliases."""
    if native_responses:
        original = f"system.ai.{model_key(model)}"
    else:
        prefix = "anthropic-aigw-"
        if not model.startswith(prefix):
            return False
        checksum, _, original = model.removesuffix("[1m]")[len(prefix) :].partition("-")
        if checksum != hashlib.sha256(original.encode("utf-8")).hexdigest()[:8]:
            return False
    return original in {
        "system.ai.gpt-5-6-luna",
        "system.ai.gpt-5-6-sol",
        "system.ai.gpt-5-6-terra",
        "system.ai.gpt-6-astra",
        "system.ai.gpt-6-luna",
        "system.ai.gpt-6-sol",
        "system.ai.gpt-6-1-sol",
        "system.ai.gpt-6-1-terra",
    }


def pricer_argv(*, python: str, price_cache: Path, baseline_session_start: bool) -> list[str]:
    """The command the Claude mod runs (plus ``--usage PATH``) to price its token sums."""
    # -P keeps the launch directory off sys.path, so a project file can't shadow a stdlib module.
    argv = [python, "-P", "-m", MODULE, "--price-cache", str(price_cache)]
    if baseline_session_start:
        argv.append("--baseline-session-start")
    return argv


def _snapshot_fields(document: object) -> tuple[list, int | None]:
    if (
        not isinstance(document, dict)
        or type(document.get("version")) is not int
        or document["version"] not in (1, _USAGE_VERSION)
        or not isinstance(document.get("entries"), list)
    ):
        raise ValueError("unsupported savings usage snapshot")
    pending = document.get("pending_steps", 0)
    return document["entries"], pending if type(pending) is int and pending >= 0 else None


snapshot_fields = _snapshot_fields


def usage_savings(
    usage_path: Path, *, price_cache: Path, baseline_session_start: bool
) -> tuple[Decimal, Decimal, float] | None:
    """The ``(saved, baseline, expires_at)`` estimate, or None with nothing to claim.

    Dollar totals expire at the earliest Unix expiry time of the rates they use.

    None until routing changed some model, and whenever an entry is malformed, baseline-less or
    unpriced: an undercounted figure would be worse than none. A file that can't be read as the
    mod's format at all is an error, not an empty estimate.
    """
    # The launch flag still tells the mod which baseline to capture for new requests.
    # It cannot reinterpret a saved request after a preset change.
    _ = baseline_session_start
    result = _read_usage_price(usage_path, price_cache=price_cache)
    return (result.saved, result.baseline, result.expires_at) if result else None


@dataclass(frozen=True)
class _UsagePrice:
    """Priced usage and the expiry of the rates used."""

    actual: Decimal
    baseline: Decimal
    expires_at: float
    models: dict[str, tuple[Decimal, TokenUsage]]
    requests: list[dict[str, object]]
    request_history_complete: bool

    @property
    def saved(self) -> Decimal:
        return self.baseline - self.actual


@dataclass(frozen=True)
class _EntryPrice:
    """One validated comparison, shared by cumulative totals and request rows."""

    actual: Decimal
    baseline_cost: Decimal
    baseline_model: str
    expires_at: float
    rerouted: bool
    served_model: str
    tokens: TokenUsage


def _price_usage_entry(
    document: dict, entry: object, cached: dict[str, tuple[ModelPrice, float]]
) -> _EntryPrice | None:
    if not isinstance(entry, dict):
        return None
    usage, served, agent = entry.get("usage"), entry.get("served"), entry.get("agent")
    if not isinstance(agent, str) or not agent or not isinstance(served, str) or not served:
        return None
    if not isinstance(usage, dict) or not _valid_token_usage(usage):
        return None
    native_responses = entry.get("native_responses", False)
    if type(native_responses) is not bool:
        return None
    if native_responses and usage.get("cache_creation_input_tokens"):
        priced_model = cached.get(model_key(served))
        if priced_model is None or not uses_base_cache_writes(
            priced_model[0].billing_model or served, native_responses=True
        ):
            # Responses lacks a cache-write TTL. Only a confirmed hosted GPT
            # backing model establishes base writes, including for a custom service.
            return None
    # Hosted GPT translations bill base cache writes. Preserve explicit TTL splits.
    tokens = TokenUsage.from_message_usage(
        usage, uncovered_writes_1h=not (native_responses or uses_base_cache_writes(served))
    )
    routed = entry.get("routed")
    if agent != "main" and not isinstance(routed, bool):
        return None
    baseline = served if agent != "main" and routed is False else entry.get("baseline")
    if not any(tokens):
        return _EntryPrice(
            actual=Decimal(0),
            baseline_cost=Decimal(0),
            baseline_model=(
                model_key(baseline) if isinstance(baseline, str) and baseline else model_key(served)
            ),
            expires_at=float("inf"),
            rerouted=False,
            served_model=model_key(served),
            tokens=tokens,
        )
    if (
        (agent == "main" or routed)
        and document["version"] == 1
        and entry.get("before_user_switch") is not False
        and baseline != document.get("start_model")
    ):
        return None
    if not isinstance(baseline, str) or not baseline:
        return None
    served_key, baseline_key = model_key(served), model_key(baseline)
    served_price, baseline_price = cached.get(served_key), cached.get(baseline_key)
    if served_price is None or baseline_price is None:
        return None
    actual = token_cost(served_price[0], tokens)
    would_cost = token_cost(baseline_price[0], tokens)
    if actual is None or would_cost is None:
        return None
    return _EntryPrice(
        actual=actual,
        baseline_cost=would_cost,
        baseline_model=baseline_key,
        expires_at=min(served_price[1], baseline_price[1]),
        rerouted=served_key != baseline_key,
        served_model=served_key,
        tokens=tokens,
    )


def _read_usage_price(
    usage_path: Path, *, price_cache: Path, require_change: bool = True
) -> _UsagePrice | None:
    document = json.loads(usage_path.read_text(encoding="utf-8"))
    return _price_usage(document, price_cache=price_cache, require_change=require_change)


def _price_usage(
    document: dict, *, price_cache: Path, require_change: bool = True
) -> _UsagePrice | None:
    entries, pending = _snapshot_fields(document)
    if document.get("incomplete_usage") is True or pending != 0:
        return None
    cached = read_price_cache_with_expiry(price_cache)
    if cached is None:
        return None
    actual_total = baseline_total = Decimal(0)
    expires_at = float("inf")
    rerouted = False
    models: dict[str, tuple[Decimal, TokenUsage]] = {}
    for entry in entries:
        result = _price_usage_entry(document, entry, cached)
        if result is None:
            return None
        if not any(result.tokens):
            continue
        actual_total += result.actual
        baseline_total += result.baseline_cost
        expires_at = min(expires_at, result.expires_at)
        rerouted = rerouted or result.rerouted
        cost, previous = models.get(result.served_model, (Decimal(0), TokenUsage()))
        models[result.served_model] = (
            cost + result.actual,
            TokenUsage(*(a + b for a, b in zip(previous, result.tokens, strict=True))),
        )
    if (require_change and not rerouted) or baseline_total <= 0:
        return None
    # Read and price history from these same snapshots. Missing old rows never become
    # fabricated requests, and retaining only recent rows never reduces session totals.
    history = document.get("requests")
    requests: list[dict[str, object]] = []
    complete = document.get("request_history_complete") is True
    if not isinstance(history, list) or not history:
        complete = False
    else:
        complete &= len(history) <= _REQUEST_HISTORY_LIMIT
        for request in history[-_REQUEST_HISTORY_LIMIT:]:
            if not isinstance(request, dict):
                complete = False
                continue
            at = request.get("at")
            if at is not None and (type(at) not in (int, float) or not math.isfinite(at) or at < 0):
                complete = False
                continue
            result = _price_usage_entry(document, request.get("entry"), cached)
            if result is None:
                complete = False
                continue
            expires_at = min(expires_at, result.expires_at)
            requests.append(
                {
                    "at": at,
                    "model": result.served_model,
                    "baseline_model": result.baseline_model,
                    "actual": str(result.actual),
                    "baseline": str(result.baseline_cost),
                    "saved": str(result.baseline_cost - result.actual),
                }
            )
    requests.sort(
        key=lambda row: float(row["at"]) if isinstance(row["at"], (int, float)) else float("inf")
    )
    return _UsagePrice(actual_total, baseline_total, expires_at, models, requests, complete)


def savings_segment(saved: Decimal, baseline: Decimal) -> dict[str, object]:
    """The estimate's parts, for the mod to style: a saving, or an honest cost increase."""
    percent = (abs(saved) / baseline * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    magnitude = abs(saved)
    amount = (
        "<$0.01"
        if 0 < magnitude < _CENT
        else f"${magnitude.quantize(_CENT, rounding=ROUND_HALF_UP):,}"
    )
    return {"saved": saved >= 0, "amount": amount, "percent": f"{percent}%"}


def _cache_has_expired_rows(price_cache: Path) -> bool:
    """Whether any cached row aged out, which drops its model from the usable prices."""
    try:
        payload = json.loads(price_cache.read_text(encoding="utf-8"))
        models = payload.get("models") if isinstance(payload, dict) else None
        return isinstance(models, dict) and any(
            isinstance(row, dict)
            and isinstance(row.get("fetched_at"), (int, float))
            and time.time() - row["fetched_at"] >= _PRICE_CACHE_MAX_AGE_SECONDS
            for row in models.values()
        )
    except (OSError, ValueError):
        return False


def _unusable_cache_reason(price_cache: Path) -> str:
    """Why the price cache yielded nothing, distinguishing expiry from absence."""
    if not price_cache.is_file():
        return f"no price cache at {price_cache}"
    if _cache_has_expired_rows(price_cache):
        return "cached prices expired"
    return f"no usable prices at {price_cache}"


def _missing_estimate_reason(document: dict, price_cache: Path) -> str:
    """Why `usage_summary` has no estimate; the mod shows it as a debug line."""
    try:
        entries, pending = _snapshot_fields(document)
    except ValueError:
        return "unsupported usage snapshot"
    try:
        if document.get("incomplete_usage") is True:
            why = document.get("incomplete_reason")
            return f"usage incomplete: {why}" if isinstance(why, str) else "usage incomplete"
        if pending:
            return f"{pending} request(s) still pending"
        cached = read_price_cache_with_expiry(price_cache)
        if cached is None:
            return _unusable_cache_reason(price_cache)
        # Zero-token entries price at zero without cached rates, so only billable ones
        # establish which keys the cache must hold.
        missing: set[str] = set()
        billable = False
        native_cache_writes = False
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            usage, served = entry.get("usage"), entry.get("served")
            if not isinstance(usage, dict) or not isinstance(served, str) or not served:
                continue
            tokens = TokenUsage.from_message_usage(usage, uncovered_writes_1h=True)
            if not any(tokens):
                continue
            billable = True
            keys = {model_key(served)}
            baseline = entry.get("baseline")
            if isinstance(baseline, str) and baseline:
                keys.add(model_key(baseline))
            missing |= keys - set(cached)
            if entry.get("native_responses") is True and usage.get("cache_creation_input_tokens"):
                price = cached.get(model_key(served))
                if price is not None and not uses_base_cache_writes(
                    price[0].billing_model or served, native_responses=True
                ):
                    native_cache_writes = True
        if missing:
            # A row that aged out drops its model from the usable prices, so expiry is the
            # cause even though the key is simply absent here.
            if _cache_has_expired_rows(price_cache):
                return "cached prices expired"
            known = sorted(cached)
            return "no cached price for: {} (cached: {}{})".format(
                ", ".join(sorted(missing)),
                ", ".join(known[:10]),
                ", …" if len(known) > 10 else "",
            )
        if native_cache_writes:
            return (
                "an entry could not be priced (native cache writes need a confirmed hosted GPT "
                "billing model)"
            )
        if not billable:
            return "no billable tokens yet"
        return "an entry could not be priced"
    except Exception:  # noqa: BLE001 - a debug reason must never break the estimate line
        return "an entry could not be priced"


def usage_summary(document: dict, *, price_cache: Path) -> dict[str, object]:
    """Price one accepted usage snapshot without refreshing endpoint prices."""
    output: dict[str, object] = {"savings": None}
    try:
        computed = _price_usage(document, price_cache=price_cache, require_change=False)
        if computed is not None:
            valid_for_ms = int((computed.expires_at - time.time()) * 1000)
            if valid_for_ms > 0:
                return {
                    "savings": savings_segment(computed.saved, computed.baseline),
                    "valid_for_ms": valid_for_ms,
                    "usage": {
                        "actual": str(computed.actual),
                        "baseline": str(computed.baseline),
                        "models": [
                            {"model": model, "cost": str(cost), "tokens": tokens._asdict()}
                            for model, (cost, tokens) in computed.models.items()
                        ],
                        "requests": computed.requests,
                        "request_history_complete": computed.request_history_complete,
                    },
                }
            output["reason"] = "estimate expired"
            return output
    except Exception:  # noqa: BLE001
        pass
    output["reason"] = _missing_estimate_reason(document, price_cache)
    return output


def usage_output(usage_path: Path, *, price_cache: Path, baseline_session_start: bool) -> str:
    """Savings and the matching usage breakdown, priced from one cache snapshot."""
    _ = baseline_session_start
    # The mod must get a parseable line whatever goes wrong.
    try:
        document = json.loads(usage_path.read_text(encoding="utf-8"))
        return json.dumps(usage_summary(document, price_cache=price_cache))
    except (OSError, UnicodeError, ValueError):
        return json.dumps({"savings": None, "reason": f"usage unreadable at {usage_path}"})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=MODULE, description="Price the Claude mod's token sums as a JSON line."
    )
    parser.add_argument("--usage", type=Path, required=True)
    parser.add_argument(
        "--write-usage", action="store_true", help="Save the JSON snapshot on stdin."
    )
    parser.add_argument(
        "--no-price", action="store_true", help="Skip the optional savings estimate."
    )
    parser.add_argument("--price-cache", type=Path, required=True)
    parser.add_argument("--baseline-session-start", action="store_true")
    args = parser.parse_args(argv)
    if args.write_usage:
        try:
            document = json.loads(sys.stdin.buffer.read())
            entries, pending = _snapshot_fields(document)
            if pending is None or any(
                not isinstance(entry, dict) or not _valid_token_usage(entry.get("usage"))
                for entry in entries
            ):
                raise ValueError("unsupported savings usage snapshot")
            _write_usage(args.usage, document)
        except Exception:  # noqa: BLE001 - keep the snapshot in the mod for a later write
            print(json.dumps({"savings": None}))
            return 1
    if args.no_price:
        print(json.dumps({"savings": None}))
        return 0

    from ucode.smart_routing.session_env import effective_environment

    enabled = (
        effective_environment(agent=AGENT_CLAUDE).get(ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR) == "1"
    )
    line = (
        usage_output(
            args.usage,
            price_cache=args.price_cache,
            baseline_session_start=args.baseline_session_start,
        )
        if enabled
        else json.dumps(
            {
                "savings": None,
                "reason": (
                    f"savings estimate disabled ({ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR} not set)"
                ),
            }
        )
    )
    print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
