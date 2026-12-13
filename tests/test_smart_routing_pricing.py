"""Tests for per-token model pricing used by the smart-routing savings estimate."""

from __future__ import annotations

import json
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
    def test_custom_service_names_and_verified_billing_model_survive_the_cache(self, tmp_path):
        path = tmp_path / "model-prices.json"
        prices = {
            "team.one-two.codegen": ModelPrice(
                input=Decimal(1), billing_model="system.ai.gpt-6-luna"
            ),
            "team-one.two.codegen": ModelPrice(
                input=Decimal(2), billing_model="system.ai.gpt-6-sol"
            ),
            "team.123.codegen": ModelPrice(input=Decimal(3), billing_model="system.ai.gpt-6-sol"),
            "proj-1.2.3": ModelPrice(input=Decimal(4), billing_model="system.ai.gpt-6-luna"),
            "ml-2.0.5-coder": ModelPrice(input=Decimal(5), billing_model="system.ai.gpt-6-sol"),
        }
        pricing.write_price_cache(path, prices)
        assert pricing.read_price_cache(path) == prices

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
            json.dumps({"version": 3, "models": {}}),
            json.dumps({"version": 3, "models": []}),
            json.dumps({"version": 3, "models": {"claude-opus-4-8": {"fetched_at": 100.0}}}),
            json.dumps(
                {
                    "version": 3,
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
