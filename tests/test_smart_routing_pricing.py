"""Tests for per-token model pricing used by the smart-routing savings estimate."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from ucode.smart_routing import pricing
from ucode.smart_routing.pricing import ModelPrice, TokenUsage
from ucode.workspace_key import workspace_key

# Catalog list prices (USD per million tokens) for the two Claude route arms.
OPUS = ModelPrice(
    input=Decimal("5"),
    output=Decimal("25"),
    cache_read=Decimal("0.5"),
    cache_write_5m=Decimal("6.25"),
    cache_write_1h=Decimal("10"),
)
SONNET_4 = ModelPrice(
    input=Decimal("3"),
    output=Decimal("15"),
    cache_read=Decimal("0.3"),
    cache_write_5m=Decimal("3.75"),
)


class TestModelKey:
    @pytest.mark.parametrize(
        "model",
        [
            "claude-opus-4-8",
            "system.ai.claude-opus-4-8",
            "system.ai.claude-opus-4-8[1m]",
            "databricks-claude-opus-4-8",
            "system.ai.databricks-claude-opus-4-8",
            "anthropic-aigw-1a2b3c4d-claude-opus-4-8",
            "anthropic-aigw-1a2b3c4-claude-opus-4-8",
            "anthropic-aigw-1A2B3C4-claude-opus-4-8[1m]",
            "SYSTEM.AI.Claude-Opus-4-8",
            "anthropic.claude-opus-4-8",
            "global.anthropic.claude-opus-4-8",
            "us.anthropic.claude-opus-4-8-20260101-v1:0",
            "claude-opus-4-8@default",
        ],
    )
    def test_collapses_gateway_spellings(self, model):
        assert pricing.model_key(model) == "claude-opus-4-8"

    @pytest.mark.parametrize("prefix", ["73ea02b", "73ea02b2"])
    def test_unwraps_non_claude_gateway_models(self, prefix):
        assert pricing.model_key(f"anthropic-aigw-{prefix}-system.ai.glm-5-2") == "glm-5-2"

    @pytest.mark.parametrize(
        ("served", "requested"),
        [
            ("anthropic.claude-haiku-4-5-20251001-v1:0", "system.ai.claude-haiku-4-5"),
            ("glm-5.3-flash", "system.ai.glm-5-3-flash"),
            ("gpt-5.1.2-codex", "system.ai.gpt-5-1-2-codex"),
            ("gpt-5.1.2-codex@default", "system.ai.gpt-5-1-2-codex"),
            ("glm-5.3.1-flash@default", "system.ai.glm-5-3-1-flash"),
            ("claude-sonnet-4.5.3", "system.ai.claude-sonnet-4-5-3"),
            ("databricks-gpt-5.1.2-codex", "system.ai.gpt-5-1-2-codex"),
            ("databricks-claude-sonnet-4.5.3", "system.ai.claude-sonnet-4-5-3"),
            ("glm-5-3-colo-on-sp-v1", "system.ai.glm-5-3"),
            ("kimi-k3-colo-on-sp-v1", "system.ai.kimi-k3"),
        ],
    )
    def test_matches_a_served_deployment_id_to_the_requested_model(self, served, requested):
        assert pricing.model_key(served) == pricing.model_key(requested)

    def test_keeps_distinct_models_distinct(self):
        assert pricing.model_key("system.ai.claude-sonnet-5") != pricing.model_key(
            "system.ai.claude-opus-4-8"
        )

    @pytest.mark.parametrize("model", ["deepseek-v3", "deepseek-v4", "custom-20261001"])
    def test_preserves_model_versions_outside_provider_ids(self, model):
        assert pricing.model_key(f"system.ai.{model}") == model


class TestTokenUsage:
    def test_splits_cache_writes_by_ttl(self):
        tokens = TokenUsage.from_message_usage(
            {
                "input_tokens": 2,
                "cache_creation_input_tokens": 6509,
                "cache_read_input_tokens": 143654,
                "output_tokens": 695,
                "cache_creation": {
                    "ephemeral_1h_input_tokens": 6000,
                    "ephemeral_5m_input_tokens": 9,
                },
            }
        )

        # The 500 writes the breakdown doesn't cover bill at the default 5-minute TTL.
        assert tokens == TokenUsage(
            input=2, cache_write_5m=509, cache_write_1h=6000, cache_read=143654, output=695
        )

    def test_treats_missing_breakdown_as_five_minute_writes(self):
        tokens = TokenUsage.from_message_usage({"cache_creation_input_tokens": 40})

        assert tokens == TokenUsage(cache_write_5m=40)

    def test_can_bill_writes_the_breakdown_does_not_cover_as_one_hour_writes(self):
        unsplit = {"cache_creation_input_tokens": 40}
        partial = {
            "cache_creation_input_tokens": 6509,
            "cache_creation": {"ephemeral_1h_input_tokens": 6000, "ephemeral_5m_input_tokens": 9},
        }

        assert TokenUsage.from_message_usage(unsplit, uncovered_writes_1h=True) == TokenUsage(
            cache_write_1h=40
        )
        # The breakdown's own 5-minute writes stay 5-minute; only the 500 uncovered move to 1-hour.
        assert TokenUsage.from_message_usage(partial, uncovered_writes_1h=True) == TokenUsage(
            cache_write_5m=9, cache_write_1h=6500
        )

    @pytest.mark.parametrize("bad", [None, -5, True, "12", 1.5])
    def test_ignores_non_count_values(self, bad):
        assert TokenUsage.from_message_usage({"input_tokens": bad, "output_tokens": 3}) == (
            TokenUsage(output=3)
        )


class TestTokenCost:
    def test_prices_every_token_class_at_its_own_rate(self):
        tokens = TokenUsage(
            input=1_000, cache_write_5m=2_000, cache_write_1h=3_000, cache_read=100_000, output=500
        )

        # 1k*5 + 2k*6.25 + 3k*10 + 100k*0.5 + 500*25 = 110,000 micro-dollars.
        assert pricing.token_cost(OPUS, tokens) == Decimal("0.11")

    def test_returns_none_when_a_used_class_has_no_rate(self):
        # SONNET_4 publishes no 1-hour write rate.
        assert pricing.token_cost(SONNET_4, TokenUsage(cache_write_1h=10)) is None

    def test_missing_rate_for_an_unused_class_is_fine(self):
        assert pricing.token_cost(SONNET_4, TokenUsage(input=100_000)) == Decimal("0.3")


class TestPriceCache:
    def test_custom_service_names_and_own_prices_survive_the_cache(self, tmp_path):
        path = tmp_path / "model-prices.json"
        prices = {
            "team.one-two.codegen": ModelPrice(input=Decimal(1)),
            "team-one.two.codegen": ModelPrice(input=Decimal(2)),
            "team.123.codegen": ModelPrice(input=Decimal(3)),
            "proj-1.2.3": ModelPrice(input=Decimal(4)),
            "ml-2.0.5-coder": ModelPrice(input=Decimal(5)),
        }
        pricing.write_price_cache(path, prices)
        assert pricing.read_price_cache(path) == prices

    def test_discards_legacy_alias_price_but_keeps_own_rate(self, tmp_path):
        path = tmp_path / "model-prices.json"
        pricing.write_price_cache(
            path, {"team.models.own": ModelPrice(input=Decimal(2))}, now=100.0
        )
        payload = json.loads(path.read_text())
        payload["models"]["team.models.alias"] = {
            "input": "1",
            "billing_model": "system.ai.model",
            "fetched_at": 100.0,
        }
        path.write_text(json.dumps(payload))
        assert pricing.read_price_cache(path, now=100.0) == {
            "team.models.own": ModelPrice(input=Decimal(2))
        }
        assert pricing.read_price_cache_keys(path, now=100.0) == {"team.models.own"}

    def test_round_trips_distinct_model_versions(self, tmp_path):
        path = tmp_path / "model-prices.json"
        prices = {
            "deepseek-v3": ModelPrice(input=Decimal("1"), output=Decimal("2")),
            "deepseek-v4": ModelPrice(input=Decimal("3"), output=Decimal("4")),
        }
        # Different launches can refresh disjoint model sets in the same workspace.
        with ThreadPoolExecutor(max_workers=2) as pool:
            writes = [
                pool.submit(pricing.write_price_cache, path, {model: price})
                for model, price in prices.items()
            ]
            for write in writes:
                write.result()

        cached = pricing.read_price_cache(path)

        assert cached is not None
        assert cached == prices

    @pytest.mark.parametrize(
        ("mps", "hosted"),
        [
            ("team.providers.example.model.v1", "system.ai.team-providers-example-model-v1"),
            (
                "main.default.my_mps.us.anthropic.claude-opus-5-5",
                "system.ai.us-anthropic-claude-opus-5-5",
            ),
        ],
    )
    def test_dotted_mps_and_hosted_lookalike_keep_distinct_prices(self, tmp_path, mps, hosted):
        path = tmp_path / "model-prices.json"
        assert pricing.model_key(mps) == mps
        assert pricing.model_key(mps) != pricing.model_key(hosted)
        pricing.write_price_cache(
            path, {mps: ModelPrice(input=Decimal(1)), hosted: ModelPrice(input=Decimal(9))}
        )
        cached = pricing.read_price_cache(path)
        assert cached is not None
        assert cached[pricing.model_key(mps)] != cached[pricing.model_key(hosted)]
        assert pricing.token_cost(
            cached[pricing.model_key(mps)], TokenUsage(input=1_000_000)
        ) == Decimal(1)
        assert pricing.token_cost(
            cached[pricing.model_key(hosted)], TokenUsage(input=1_000_000)
        ) == Decimal(9)

    def test_round_trips_prices_under_model_keys(self, tmp_path):
        path = tmp_path / "cache" / "model-prices.json"
        pricing.write_price_cache(
            path, {"system.ai.claude-opus-4-8": OPUS, "claude-sonnet-4": SONNET_4}, now=100.0
        )

        cached = pricing.read_price_cache(path, now=100.0)

        assert cached is not None
        assert cached == {"claude-opus-4-8": OPUS, "claude-sonnet-4": SONNET_4}
        assert {entry.name for entry in path.parent.iterdir()} == {
            "model-prices.json",
            "model-prices.json.lock",
        }

    @pytest.mark.parametrize(
        "content",
        [
            "not json",
            json.dumps({"version": 999, "models": {"claude-opus-4-8": {"input": "5"}}}),
            json.dumps({"version": 4, "models": {}}),
            json.dumps({"version": 4, "models": []}),
            json.dumps({"version": 4, "models": {"claude-opus-4-8": {"fetched_at": 100.0}}}),
            json.dumps(
                {
                    "version": 4,
                    "models": {"claude-opus-4-8": {"input": "invalid", "fetched_at": 100.0}},
                }
            ),
        ],
    )
    def test_unusable_cache_reads_as_absent(self, tmp_path, content):
        path = tmp_path / "model-prices.json"
        path.write_text(content)

        assert pricing.read_price_cache(path, now=100.0) is None

    def test_expires_models_independently(self, tmp_path, monkeypatch):
        path = tmp_path / "prices.json"
        clock = [100.0]
        monkeypatch.setattr(pricing.time, "time", lambda: clock[0])
        pricing.write_price_cache(path, {"opus": OPUS})
        clock[0] += 12 * 60 * 60
        pricing.write_price_cache(path, {"sonnet": SONNET_4})

        clock[0] = 100.0 + 24 * 60 * 60 - 1
        assert pricing.read_price_cache(path) == {"opus": OPUS, "sonnet": SONNET_4}
        clock[0] += 1
        assert pricing.read_price_cache(path) == {"sonnet": SONNET_4}
        clock[0] += 12 * 60 * 60
        assert pricing.read_price_cache(path) is None

    def test_does_not_migrate_legacy_cache_with_unknown_model_ages(self, tmp_path):
        path = tmp_path / "prices.json"
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "fetched_at": pricing.time.time(),
                    "models": {"opus": {"input": "5"}},
                }
            )
        )
        assert pricing.read_price_cache(path) is None

    def test_discards_legacy_cache_with_ambiguous_model_keys(self, tmp_path):
        path = tmp_path / "prices.json"
        # Version 2 collapsed proj-1.2.3-4 and proj-1-2.3.4 to the same key.
        path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "models": {
                        "proj-1-2-3-4": {
                            "input": "5",
                            "billing_model": "system.ai.gpt-6-sol",
                            "fetched_at": 100.0,
                        }
                    },
                }
            )
        )
        assert pricing.read_price_cache(path, now=100.0) is None
        assert pricing.read_price_cache_keys(path, now=100.0) == set()
        prices = {"proj-1.2.3-4": OPUS}
        pricing.write_price_cache(path, prices, now=100.0)
        assert pricing.read_price_cache(path, now=100.0) == prices

    def test_missing_cache_reads_as_absent(self, tmp_path):
        assert pricing.read_price_cache(tmp_path / "missing.json") is None


class TestEndpointRates:
    @staticmethod
    def _rate(service: str, *, usd: dict | None = None, dbu: dict | None = None) -> dict:
        """An ``EndpointRate`` entry: costs grouped by unit, each a token_type->cost (per 1M)."""
        costs = []
        for unit, table in (("DBU", dbu), ("USD", usd)):
            if table is not None:
                costs.append(
                    {
                        "unit": unit,
                        "token_costs": [
                            {"token_type": token_type, "cost": cost}
                            for token_type, cost in table.items()
                        ],
                    }
                )
        return {"model_service": service, "costs": costs}

    def test_reads_dollar_rates_keyed_by_model_service(self):
        rates = [
            self._rate(
                "system.ai.claude-fable-5",
                dbu={"TOKEN_TYPE_INPUT": 142.858},  # priced in USD; the DBU group is ignored
                usd={"TOKEN_TYPE_INPUT": 10.00006, "TOKEN_TYPE_OUTPUT": 50.00002},
            ),
            self._rate(
                "system.ai.glm-5-3",
                usd={"TOKEN_TYPE_INPUT": 1.4, "TOKEN_TYPE_OUTPUT": 4.3999998},
            ),
        ]

        assert pricing.prices_from_endpoint_rates(rates) == {
            "system.ai.claude-fable-5": ModelPrice(
                input=Decimal("10.00006"), output=Decimal("50.00002")
            ),
            "system.ai.glm-5-3": ModelPrice(input=Decimal("1.4"), output=Decimal("4.3999998")),
        }

    def test_reads_all_token_classes_including_cache(self):
        rates = [
            self._rate(
                "system.ai.claude-opus-4-8",
                usd={
                    "TOKEN_TYPE_INPUT": 5,
                    "TOKEN_TYPE_OUTPUT": 25,
                    "TOKEN_TYPE_CACHE_READ": 0.5,
                    "TOKEN_TYPE_CACHE_CREATION": 6.25,
                    "TOKEN_TYPE_CACHE_CREATION_1H": 10,
                },
            )
        ]

        assert pricing.prices_from_endpoint_rates(rates) == {
            "system.ai.claude-opus-4-8": ModelPrice(
                input=Decimal("5"),
                output=Decimal("25"),
                cache_read=Decimal("0.5"),
                cache_write_5m=Decimal("6.25"),
                cache_write_1h=Decimal("10"),
            )
        }

    def test_skips_models_without_a_dollar_group(self):
        rates = [
            # No USD group: the org has no DBU-to-dollar conversion, so we can't price it.
            self._rate("system.ai.glm-5-3", dbu={"TOKEN_TYPE_INPUT": 20}),
            self._rate("system.ai.kimi-k3", usd={}),  # dollar group present but empty
            {"model_service": "system.ai.no-costs"},  # no costs field
            {
                "costs": [
                    {"unit": "USD", "token_costs": [{"token_type": "TOKEN_TYPE_INPUT", "cost": 1}]}
                ]
            },
            "not-a-rate",
        ]

        assert pricing.prices_from_endpoint_rates(rates) == {}

    @pytest.mark.parametrize("token_type", [[], {}, None, 1, True, "UNKNOWN"])
    def test_malformed_token_type_preserves_neighboring_rates(self, token_type):
        rate = self._rate("system.ai.claude-opus-4-8", usd={"TOKEN_TYPE_INPUT": 5})
        rate["costs"][0]["token_costs"].extend(
            [
                {"token_type": token_type, "cost": 99},
                {"token_type": "TOKEN_TYPE_OUTPUT", "cost": 25},
            ]
        )
        neighbor = self._rate("system.ai.claude-haiku-4-5", usd={"TOKEN_TYPE_INPUT": 1})

        assert pricing.prices_from_endpoint_rates([rate, neighbor]) == {
            "system.ai.claude-opus-4-8": ModelPrice(input=Decimal("5"), output=Decimal("25")),
            "system.ai.claude-haiku-4-5": ModelPrice(input=Decimal("1")),
        }

    def test_endpoint_prices_survive_the_cache(self, tmp_path):
        path = tmp_path / "model-prices.json"
        prices = pricing.prices_from_endpoint_rates(
            [
                self._rate(
                    "system.ai.claude-haiku-4-5",
                    usd={"TOKEN_TYPE_INPUT": 1, "TOKEN_TYPE_OUTPUT": 5},
                )
            ]
        )
        pricing.write_price_cache(path, prices)

        cached = pricing.read_price_cache(path)

        assert cached is not None
        served = pricing.model_key("anthropic.claude-haiku-4-5-20251001-v1:0")
        assert cached[served] == ModelPrice(input=Decimal("1"), output=Decimal("5"))


class TestPriceCachePath:
    def test_is_stable_per_workspace_and_distinct_across_workspaces(self, tmp_path):
        first = pricing.price_cache_path(tmp_path, "https://A.cloud.databricks.com/")

        assert first == pricing.price_cache_path(tmp_path, "https://a.cloud.databricks.com")
        assert first != pricing.price_cache_path(tmp_path, "https://b.cloud.databricks.com")
        shared_host = "https://shared.cloud.databricks.com"
        assert pricing.price_cache_path(tmp_path, workspace_key(shared_host, "123")) != (
            pricing.price_cache_path(tmp_path, workspace_key(shared_host, "456"))
        )
        assert first.parent == tmp_path
        assert first.name.startswith("model-prices-") and first.suffix == ".json"


def _expires_at(path, model):
    """A cached price's expiry, read back through the public reader."""
    _, expires_at = pricing.read_price_cache_with_expiry(path)[model]
    return expires_at


def _unpriced(path, model):
    """Whether the cache holds a fresh unpriced marker for the model."""
    return model in pricing.read_price_cache_keys(path) and model not in (
        pricing.read_price_cache(path) or {}
    )


def test_copy_preserves_unpriced_markers(tmp_path):
    """A copy keeps the target's unpriced entries, not just priced ones."""
    source = tmp_path / "source.json"
    target = tmp_path / "target.json"
    # The source prices model-a, but the target's unpriced marker for it is newer.
    pricing.write_price_cache(source, {"model-a": OPUS, "model-b": OPUS}, now=time.time() - 600)
    pricing.write_price_cache(target, refreshed_models=["model-a"], prices={"model-b": OPUS})
    pricing.copy_fresh_price_entries(source, target)
    # The unpriced marker the target already carried survives the merge.
    assert _unpriced(target, "model-a")


def test_copy_preserves_original_fetched_at(tmp_path):
    """A copy keeps each entry's own fetch time, so stale rates stay stale."""
    source = tmp_path / "source.json"
    target = tmp_path / "target.json"
    old = time.time() - 3600
    pricing.write_price_cache(source, {"model-b": OPUS}, now=old)
    pricing.copy_fresh_price_entries(source, target)
    # The copy carries the source's original (stale) fetch time, not now.
    assert _expires_at(target, "model-b") == _expires_at(source, "model-b")


def test_copy_keeps_the_newer_entry_per_model(tmp_path):
    """A newer target entry survives an older source entry, and vice versa."""
    source = tmp_path / "source.json"
    target = tmp_path / "target.json"
    old = time.time() - 3600
    recent = time.time() - 60
    # The source has a stale entry; the target has a recent one for the same model.
    pricing.write_price_cache(source, {"claude-opus-5-5": OPUS}, now=old)
    pricing.write_price_cache(target, {"claude-opus-5-5": SONNET_4}, now=recent)
    pricing.copy_fresh_price_entries(source, target)
    # The target's newer entry survives the merge.
    assert pricing.read_price_cache(target)["claude-opus-5-5"] == SONNET_4


def test_merge_reads_the_target_inside_the_lock(tmp_path, monkeypatch):
    """A concurrent write that lands while the lock is held survives the merge.

    The injected write fires inside the lock's own acquire callback, proving
    the merge reads the target after taking the lock; a read outside it
    would miss the concurrent entry and the atomic replace would delete it.
    """
    target = tmp_path / "target.json"
    pricing.write_price_cache(target, {"claude-opus-5-5": OPUS})

    original_lock = pricing.acquire_exclusive_file_lock

    injected = []

    def concurrent_lock(*args, **kwargs):
        if not injected:
            injected.append(True)
            # A concurrent writer lands a newer entry between a would-be-outside
            # read and the lock acquisition.
            pricing.write_price_cache(target, {"claude-sonnet-5-5": OPUS}, create_parent=False)
        return original_lock(*args, **kwargs)

    monkeypatch.setattr(pricing, "acquire_exclusive_file_lock", concurrent_lock)
    pricing.write_price_cache(target, {"claude-haiku-5-5": OPUS}, create_parent=False)
    assert injected
    # All three entries survive: the original, the concurrent writer's, and the merge's.
    assert "claude-opus-5-5" in pricing.read_price_cache_keys(target)
    assert "claude-sonnet-5-5" in pricing.read_price_cache_keys(target)
    assert "claude-haiku-5-5" in pricing.read_price_cache_keys(target)


def test_write_price_cache_always_replaces(tmp_path):
    """A refresh's write replaces even when its stamp is older than the target's."""
    target = tmp_path / "target.json"
    old = time.time() - 3600
    # The target has a recent entry; the refresh stamps an older one.
    pricing.write_price_cache(target, {"claude-opus-5-5": OPUS})
    pricing.write_price_cache(target, {"claude-opus-5-5": SONNET_4}, now=old)
    # The refresh's entry replaced the target's, despite the older stamp.
    assert pricing.read_price_cache(target)["claude-opus-5-5"] == SONNET_4


def test_write_price_cache_replaces_unpriced_over_priced(tmp_path):
    """A refresh's unpriced marker replaces the target's priced entry."""
    target = tmp_path / "target.json"
    pricing.write_price_cache(target, {"claude-opus-5-5": OPUS})
    pricing.write_price_cache(
        target, {}, refreshed_models=["claude-opus-5-5"], now=time.time() - 3600
    )
    assert _unpriced(target, "claude-opus-5-5")


def test_copy_lets_a_newer_source_entry_replace_an_older_target(tmp_path):
    source = tmp_path / "source.json"
    target = tmp_path / "target.json"
    now = time.time()
    old_price = ModelPrice(input=Decimal(1), output=Decimal(1))
    new_price = ModelPrice(input=Decimal(2), output=Decimal(2))
    pricing.write_price_cache(target, {"m": old_price}, now=now - 60)
    pricing.write_price_cache(source, {"m": new_price}, now=now)
    pricing.copy_fresh_price_entries(source, target)
    assert pricing.read_price_cache(target)["m"].input == Decimal(2)


@pytest.mark.parametrize("invalidation_age", [120, 60], ids=["same-time", "later"])
def test_invalidated_prices_stay_retryable_across_cache_copies(tmp_path, invalidation_age):
    """A late cache copy cannot resurrect a price invalidated by a newer refresh."""
    source = tmp_path / "source.json"
    target = tmp_path / "target.json"
    stale = tmp_path / "stale.json"
    now = time.time()
    model = "team.models.worker"
    pricing.write_price_cache(source, {model: OPUS, "other": OPUS}, now=now - 120)
    pricing.copy_fresh_price_entries(source, stale)
    pricing.copy_fresh_price_entries(source, target)

    pricing.write_price_cache(source, {}, invalidated_models=[model], now=now - invalidation_age)
    pricing.copy_fresh_price_entries(source, target)
    assert pricing.read_price_cache_keys(target) == {"other"}
    assert pricing.read_price_cache(target) == {"other": OPUS}

    pricing.copy_fresh_price_entries(stale, target)
    assert pricing.read_price_cache_keys(target) == {"other"}

    # A successful later refresh replaces the invalidation, even if the earlier
    # invalidated cache is copied again afterwards.
    pricing.write_price_cache(target, {model: SONNET_4}, now=now - 30)
    pricing.copy_fresh_price_entries(source, target)
    assert pricing.read_price_cache(target) == {model: SONNET_4, "other": OPUS}
