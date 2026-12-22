"""Native event accounting; no inference or endpoint-rate requests in these tests."""

import json
import os
import threading
import time
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

import pytest

from ucode import databricks, metrics
from ucode.constants import (
    ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR,
    ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR,
    SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
)
from ucode.smart_routing import codex_savings, pricing, savings, v2
from ucode.smart_routing import config as routing_config
from ucode.smart_routing.config import (
    SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1,
)
from ucode.smart_routing.pricing import (
    ModelPrice,
    price_cache_path,
    read_price_cache,
    write_price_cache,
)
from ucode.smart_routing.session_env import SESSION_ENV_VAR, SessionFileWrites

MAIN = "gpt-6-astra"
CHEAP = "gpt-6-luna"
WORKSPACE = "https://workspace.example"
USAGE = {
    "inputTokens": 1_000_000,
    "cachedInputTokens": 200_000,
    "cacheWriteInputTokens": 0,
    "outputTokens": 100_000,
    "reasoningOutputTokens": 40_000,
    "totalTokens": 1_100_000,
}


class NativeEvents:
    def __init__(self, directory, *, first_prompt=False, model=MAIN, collaboration="v2"):
        self.collaboration = collaboration
        self.controls = directory / "launch" / "env.json"
        self.controls.parent.mkdir(parents=True, exist_ok=True)
        self.controls.write_text("{}")
        (self.controls.parent / "savings-spawns").mkdir(exist_ok=True)
        self.prices = price_cache_path(self.controls.parent, WORKSPACE)
        write_price_cache(
            self.prices,
            {
                MAIN: ModelPrice(input=Decimal(10), output=Decimal(20), cache_read=Decimal(5)),
                CHEAP: ModelPrice(input=Decimal(1), output=Decimal(2), cache_read=Decimal("0.5")),
            },
        )
        self.config = {
            "usage_directory": str(savings.usage_directory(directory, WORKSPACE, agent="codex")),
            "price_cache": str(self.prices),
            "first_prompt": first_prompt,
        }
        codex_savings.config_path(self.controls).write_text(json.dumps(self.config))
        self.account = codex_savings.Accounting(self.controls, self.config)
        self.open(model=model)

    def open(self, *, root="root", model=MAIN, resume=False):
        self.root = root
        self.account.tui(
            {"id": "open", "method": "thread/resume" if resume else "thread/start", "params": {}}
        )
        self.account.engine(
            {"id": "open", "result": {"model": model, "thread": {"id": root}}}, True
        )

    def start(self, thread="root", turn="turn", *, enabled=True, model=None):
        if model:
            self.account.tui(
                {"method": "turn/start", "params": {"threadId": thread, "model": model}}
            )
        self.emit("turn/started", {"threadId": thread, "turn": {"id": turn}}, enabled)

    def emit(self, method, params, enabled=True):
        message = codex_savings.Collector._event("engine", {"method": method, "params": params})
        self.account.engine(message, enabled)

    def response(
        self, thread="root", turn="turn", response="response", *, usage=USAGE, enabled=True
    ):
        self.emit(
            "rawResponse/completed",
            {"threadId": thread, "turnId": turn, "responseId": response, "usage": usage},
            enabled,
        )

    def complete(self, thread="root", turn="turn", *, status="completed"):
        self.emit("turn/completed", {"threadId": thread, "turn": {"id": turn, "status": status}})

    def spawn(
        self, child="child", model=CHEAP, *, routed=True, parent="root", call="call", receipt=True
    ):
        self.emit(
            "thread/started", {"thread": {"id": child, "parentThreadId": parent, "model": model}}
        )
        if receipt:
            self.receipt(child, model, routed=routed, parent=parent, call=call)

    def receipt(self, child="child", model=CHEAP, *, routed=True, parent="root", call="call"):
        codex_savings.record_spawn(
            {"session_id": self.root, "agent_id": parent, "tool_use_id": call},
            {"hookSpecificOutput": {"updatedInput": {"model": model}}} if routed else None,
            {SESSION_ENV_VAR: str(self.controls)},
        )
        if self.collaboration == "v2":
            item = {
                "type": "subAgentActivity",
                "kind": "started",
                "id": call,
                "agentThreadId": child,
                "model": model,
            }
        else:
            item = {
                "type": "collabAgentToolCall",
                "tool": "spawnAgent",
                "id": call,
                "senderThreadId": parent,
                "receiverThreadIds": [child],
                "model": model,
            }
        for method in ("item/started", "item/completed"):
            self.emit(method, {"threadId": parent, "item": item})

    def child_turn(self, child="child", turn="child-turn", *, usage=USAGE, enabled=True):
        self.start(child, turn, enabled=enabled)
        self.response(child, turn, response=turn, usage=usage, enabled=enabled)
        self.complete(child, turn)

    def display(self):
        self.account.publish()
        return json.loads(codex_savings.footer_path(self.controls).read_text())

    def reopen(self, *, model=MAIN, root="root"):
        self.account.close()
        self.account = codex_savings.Accounting(self.controls, self.config)
        self.open(root=root, model=model, resume=True)


@pytest.fixture(params=["v2", "legacy"])
def events(tmp_path, request):
    stream = NativeEvents(tmp_path, collaboration=request.param)
    yield stream
    stream.account.close()


def test_cached_input_is_subtracted_and_reasoning_is_not_added_twice():
    assert codex_savings.message_usage(USAGE) == {
        "input_tokens": 800_000,
        "cache_read_input_tokens": 200_000,
        "output_tokens": 100_000,
    }


def test_server_request_cannot_consume_pending_session_start(events):
    events.account.tui({"id": "open", "method": "thread/start", "params": {}})
    events.account.engine(
        {"id": "open", "method": "item/commandExecution/requestApproval", "params": {}}, True
    )
    events.account.engine(
        {"id": "open", "result": {"model": MAIN, "thread": {"id": "fresh"}}}, True
    )
    events.root = "fresh"
    events.spawn(parent="fresh")
    events.child_turn()
    assert events.display()["thread_id"] == "fresh"
    assert events.display()["savings"] == {"saved": True, "amount": "$9.90", "percent": "90%"}


@pytest.mark.parametrize("model", [MAIN, f"system.ai.{MAIN}", f"databricks-{MAIN}"])
def test_native_gpt_cache_writes_use_shared_base_rates(events, model):
    write_price_cache(
        events.prices,
        {
            MAIN: ModelPrice(
                input=Decimal(10),
                output=Decimal(20),
                cache_read=Decimal(5),
                cache_write_5m=Decimal("12.5"),
            ),
            CHEAP: ModelPrice(
                input=Decimal(1),
                output=Decimal(2),
                cache_read=Decimal("0.5"),
                cache_write_5m=Decimal("1.25"),
            ),
        },
    )
    usage = {**USAGE, "cacheWriteInputTokens": 100_000}
    events.open(model=model)
    events.start()
    events.response(usage=usage)
    events.spawn()
    events.child_turn(usage=usage)
    events.complete()
    # Writes are removed from ordinary input and priced once at the endpoint's
    # base cache-write rate. No one-hour rate is configured for these models.
    assert events.display()["savings"] == {"saved": True, "amount": "$10.13", "percent": "45%"}


@pytest.mark.parametrize(
    "model", ["gpt-6.1-sol", "system.ai.gpt-6.1-sol", "databricks-gpt-6.1-sol"]
)
def test_dotted_native_gpt_child_cache_writes_preserve_savings(events, model):
    write_price_cache(
        events.prices,
        {
            MAIN: ModelPrice(
                input=Decimal(10),
                output=Decimal(20),
                cache_read=Decimal(5),
                cache_write_5m=Decimal("12.5"),
            ),
            "system.ai.gpt-6-1-sol": ModelPrice(
                input=Decimal(2),
                output=Decimal(10),
                cache_read=Decimal("0.1"),
                cache_write_5m=Decimal("2.5"),
            ),
        },
    )
    events.spawn(model=model)
    events.child_turn(usage={**USAGE, "cacheWriteInputTokens": 100_000})
    assert events.display()["savings"] == {"saved": True, "amount": "$8.58", "percent": "76%"}


@pytest.mark.parametrize("gpt_target", ["gpt-6-1-sol", "gpt-6.1-sol"])
@pytest.mark.parametrize(
    ("main", "child"),
    [
        ("ai_devtools_prod.default.gpt-6-1-sol", "ai_devtools_prod.default.glm-5-3"),
        ("proj-1.2.3-4", "proj-1-2.3.4"),
    ],
)
def test_custom_services_price_completed_native_usage_after_background_refresh(
    events, monkeypatch, gpt_target, main, child
):
    targets = {main: gpt_target, child: "glm-5-3"}
    requested = []

    def costs_for(name):
        # GPT-backed customs bill like their hosted GPT model; the other target is cheaper.
        input_cost, output_cost, cache_read, cache_write = (
            (10, 20, 5, 12.5) if name.endswith(gpt_target) else (1, 2, 0.5, 1.25)
        )
        return [_usd_costs(input_cost, output_cost, cache_read, cache_creation=cache_write)]

    def get_json(url, token, **_kwargs):
        assert token == "existing-token"
        request = urlsplit(url)
        requested.append(request.path)
        assert "/model-services/" in request.path
        target = targets[unquote(request.path.rsplit("/", 1)[-1])]
        hosted = {"pay_per_token_config": {"model": f"models/system.ai.databricks-{target}"}}
        return {
            "config": {
                "routing": {
                    "destinations": [{**hosted, "traffic_percentage": 100}],
                    "fallback": {"destinations": [hosted]},
                    "budget_fallbacks": [{"destination": hosted}],
                }
            }
        }, None

    def post_json(url, token, payload, **_kwargs):
        assert token == "existing-token"
        assert url == f"{WORKSPACE}/api/ai-gateway/v2/endpoint-rates:queryEndpointRates"
        names = payload["model_sources"]
        # The refresh queries both the destination spelling and the alias-stripped
        # one: the rates API carries each hosted model only under the stripped
        # spelling (measured: system.ai.claude-* answers; the databricks- spelling
        # returns no entry), which model_key equates.
        assert set(names) == {main, child} | {
            f"system.ai.databricks-{target}" for target in targets.values()
        } | {f"system.ai.{target}" for target in targets.values()}
        # `main` answers with empty costs, so it keeps its hosted-alias rate; the
        # other names are priced from their own query rate — the alias
        # destinations answer only under the stripped spelling, as the live
        # API does.
        return {
            "endpoint_rates": [
                {"model_source": main, "costs": []},
                *(
                    {"model_source": name, "costs": costs_for(name)}
                    for name in names
                    if name != main and not name.startswith("system.ai.databricks-")
                ),
            ]
        }, None

    monkeypatch.setattr(databricks, "_http_get_json", get_json)
    monkeypatch.setattr(databricks, "_http_post_json", post_json)
    events.open(model=main)
    events.start()
    events.response(usage={**USAGE, "cacheWriteInputTokens": 100_000})
    events.spawn(model=child)
    events.child_turn()
    events.complete()
    events.start(turn="usage")
    assert events.account.usage_report("root", "usage") == codex_savings.USAGE_UNAVAILABLE

    v2._refresh_savings_prices(WORKSPACE, "existing-token", [main, child], events.prices)

    report = events.account.usage_report("root", "usage")
    # Main: .7m*10 + .2m*5 + .1m*12.5 + .1m*20 = $11.25.
    # Child: .8m*1 + .2m*.5 + .1m*2 = $1.10; those tokens cost $11 on main.
    assert "Actual estimated cost:   $12.3500" in report
    assert "Baseline estimated cost: $22.2500" in report
    assert "Est. saved: $9.90 (44%)" in report
    assert main in report and child in report
    assert any("/model-services/" in path for path in requested)


def _usd_costs(input_cost, output_cost, cache_read, cache_creation=None):
    token_costs = [
        {"token_type": "TOKEN_TYPE_INPUT", "cost": input_cost},
        {"token_type": "TOKEN_TYPE_OUTPUT", "cost": output_cost},
        {"token_type": "TOKEN_TYPE_CACHE_READ", "cost": cache_read},
    ]
    if cache_creation is not None:
        token_costs.append({"token_type": "TOKEN_TYPE_CACHE_CREATION", "cost": cache_creation})
    return {"unit": "USD", "token_costs": token_costs}


@pytest.mark.parametrize("events", ["v2"], indirect=True)
@pytest.mark.parametrize(
    "source", ["hosted", "model_service", "mps"], ids=["hosted", "model-service", "mps"]
)
def test_identical_endpoint_rates_price_native_cache_writes_for_every_source(
    events, monkeypatch, source
):
    model = {
        "hosted": "system.ai.gpt-6-luna",
        "model_service": "team.models.custom",
        "mps": "team.providers.openai.gpt-6-luna",
    }[source]
    rates = [{"model_source": model, "costs": [_usd_costs(2, 10, "0.1", 2.5)]}]

    def get_json(url, _token, **_kwargs):
        # A custom service's destination is not hosted, so only its own rates can price it.
        return {
            "config": {
                "routing": {
                    "destinations": [
                        {
                            "external_model_config": {"target": {"model": "gpt-6-luna"}},
                            "traffic_percentage": 100,
                        }
                    ]
                }
            }
        }, None

    def post_json(_url, _token, payload, **_kwargs):
        assert model in payload["model_sources"]
        return {"endpoint_rates": rates}, None

    monkeypatch.setattr(databricks, "_http_get_json", get_json)
    monkeypatch.setattr(databricks, "_http_post_json", post_json)
    v2._refresh_savings_prices(WORKSPACE, "existing-token", [model], events.prices)
    events.open(model=model)
    events.start()
    events.response(usage={**USAGE, "cacheWriteInputTokens": 100_000})
    events.complete()
    events.start(turn="usage")
    # .7m*2 + .2m*.1 + .1m*2.5 + .1m*10 = $2.67, with the writes at the source's own 5-minute rate.
    assert "Actual estimated cost:   $2.6700" in events.account.usage_report("root", "usage")


@pytest.mark.parametrize("events", ["v2"], indirect=True)
def test_native_cache_writes_stay_unavailable_without_a_five_minute_rate(events, monkeypatch):
    model = "system.ai.gpt-6-luna"
    token_costs = [
        {"token_type": "TOKEN_TYPE_INPUT", "cost": 2},
        {"token_type": "TOKEN_TYPE_OUTPUT", "cost": 10},
        {"token_type": "TOKEN_TYPE_CACHE_READ", "cost": "0.1"},
        {"token_type": "TOKEN_TYPE_CACHE_CREATION_1H", "cost": 4},
    ]
    rates = [{"model_source": model, "costs": [{"unit": "USD", "token_costs": token_costs}]}]
    monkeypatch.setattr(
        databricks,
        "_http_post_json",
        lambda *_args, **_kwargs: ({"endpoint_rates": rates}, None),
    )
    v2._refresh_savings_prices(WORKSPACE, "existing-token", [model], events.prices)
    events.open(model=model)
    events.start()
    events.response(usage={**USAGE, "cacheWriteInputTokens": 100_000})
    events.complete()
    events.start(turn="usage")
    assert events.account.usage_report("root", "usage") == codex_savings.USAGE_UNAVAILABLE


@pytest.mark.parametrize("events", ["v2"], indirect=True)
def test_external_custom_service_prices_from_its_own_discounted_rate(events, monkeypatch):
    custom = "team.models.external"

    def get_json(url, _token, **_kwargs):
        assert "/model-services/" in url
        return {
            "config": {
                "routing": {
                    "destinations": [
                        {
                            "external_model_config": {"target": {"model": "gpt-9-external"}},
                            "traffic_percentage": 100,
                        }
                    ]
                }
            }
        }, None

    def post_json(_url, _token, payload, **_kwargs):
        assert payload == {"model_sources": [custom]}
        # The destination is external, so the query endpoint answers with the discounted
        # catalog list price in USD only — no hosted alias could price this service.
        return {
            "endpoint_rates": [{"model_source": custom, "costs": [_usd_costs(3, 6, "0.3")]}]
        }, None

    monkeypatch.setattr(databricks, "_http_get_json", get_json)
    monkeypatch.setattr(databricks, "_http_post_json", post_json)
    v2._refresh_savings_prices(WORKSPACE, "existing-token", [custom], events.prices)
    events.spawn(model=custom)
    events.child_turn()
    # .8m*3 + .2m*.3 + .1m*6 = $3.06 against the $11 main-model baseline.
    assert events.display()["savings"] == {"saved": True, "amount": "$7.94", "percent": "72%"}


@pytest.mark.parametrize(
    "mps",
    ["catalog.models.provider.gpt-9", "main.bugbash.bedrock_mps.us.anthropic.claude-opus-5-5"],
)
@pytest.mark.parametrize("events", ["v2"], indirect=True)
def test_mps_source_prices_from_its_own_query_rate(events, monkeypatch, mps):
    lookups = []

    def get_json(url, _token, **_kwargs):
        lookups.append(url)
        return None, "not readable"

    def post_json(_url, _token, payload, **_kwargs):
        assert payload == {"model_sources": [mps]}
        return {"endpoint_rates": [{"model_source": mps, "costs": [_usd_costs(2, 4, "0.2")]}]}, None

    monkeypatch.setattr(databricks, "_http_get_json", get_json)
    monkeypatch.setattr(databricks, "_http_post_json", post_json)
    v2._refresh_savings_prices(WORKSPACE, "existing-token", [mps], events.prices)
    # An MPS source — the model part may contain dots — has no model-service metadata to
    # resolve; only the query prices it.
    assert lookups == []
    events.spawn(model=mps)
    events.child_turn()
    # .8m*2 + .2m*.2 + .1m*4 = $2.04 against the $11 main-model baseline.
    assert events.display()["savings"] == {"saved": True, "amount": "$8.96", "percent": "81%"}


@pytest.mark.parametrize(
    ("model", "metadata"),
    [("catalog.models.provider.gpt-9", None), ("team.models.external", "HTTP 503")],
)
@pytest.mark.parametrize("events", ["v2"], indirect=True)
def test_transient_failures_keep_cached_own_prices(events, monkeypatch, model, metadata):
    def get_json(_url, _token, **_kwargs):
        return None, metadata or "not readable"

    def post_json(_url, _token, payload, **_kwargs):
        assert payload == {"model_sources": [model]}
        return {
            "endpoint_rates": [{"model_source": model, "costs": [_usd_costs(2, 4, "0.2")]}]
        }, None

    monkeypatch.setattr(databricks, "_http_get_json", get_json)
    monkeypatch.setattr(databricks, "_http_post_json", post_json)
    v2._refresh_savings_prices(WORKSPACE, "existing-token", [model], events.prices)
    events.spawn(model=model)
    events.child_turn()
    assert events.display()["savings"] == {"saved": True, "amount": "$8.96", "percent": "81%"}
    # A later refresh where both the rates query and the metadata lookup fail
    # transiently must not trade the cached price for an unpriced marker.
    monkeypatch.setattr(databricks, "_http_post_json", lambda *_args, **_kwargs: (None, "HTTP 503"))
    v2._refresh_savings_prices(WORKSPACE, "existing-token", [model], events.prices)
    cached = pricing.read_price_cache_with_expiry(events.prices) or {}
    assert cached[pricing.model_key(model)][0] == pricing.ModelPrice(
        input=Decimal(2), output=Decimal(4), cache_read=Decimal("0.2")
    )
    assert events.display()["savings"] == {"saved": True, "amount": "$8.96", "percent": "81%"}


@pytest.mark.parametrize("events", ["v2"], indirect=True)
def test_query_endpoint_404_keeps_hosted_alias_pricing(events, monkeypatch, query_rates_flag_off):
    custom = "team.models.worker"
    hosted = "system.ai.databricks-gpt-6-luna"

    def get_json(url, _token, **_kwargs):
        if "/model-services/" in url:
            return {
                "config": {
                    "routing": {
                        "destinations": [
                            {
                                "pay_per_token_config": {"model": f"models/{hosted}"},
                                "traffic_percentage": 100,
                            }
                        ]
                    }
                }
            }, None
        # While the query endpoint's flag is off, batchGet carries the hosted
        # names only — both the destination spelling and the alias-stripped
        # one, which the live rates API answers where the destination's own
        # spelling returns no entry.
        assert url == (
            f"{WORKSPACE}/api/ai-gateway/v2/endpoint-rates:batchGet"
            f"?databricks_hosted_model_services={hosted}"
            f"&databricks_hosted_model_services=system.ai.{hosted.removeprefix('system.ai.databricks-')}"
        )
        return {
            "model_service_rates": [{"model_service": hosted, "costs": [_usd_costs(1, 2, "0.5")]}]
        }, None

    monkeypatch.setattr(databricks, "_http_get_json", get_json)
    v2._refresh_savings_prices(WORKSPACE, "existing-token", [custom], events.prices)
    events.spawn(model=custom)
    events.child_turn()
    # The alias rate prices the custom exactly as before the query endpoint existed:
    # .8m*1 + .2m*.5 + .1m*2 = $1.10 against the $11 main-model baseline.
    assert events.display()["savings"] == {"saved": True, "amount": "$9.90", "percent": "90%"}


@pytest.mark.parametrize("events", ["v2"], indirect=True)
@pytest.mark.parametrize(
    ("failure", "retryable", "error_code"),
    [
        ("lookup", True, "http_503"),
        ("deadline", True, "timeout"),
        ("HTTP 403 Forbidden", False, "http_403"),
        ("HTTP 404 Not Found", False, "http_404"),
        ("HTTP 403 Forbidden: Invalid access token", True, "http_403"),
    ],
)
def test_custom_service_lookup_failure_preserves_only_retryable_prices(
    events, monkeypatch, metrics_recorder, query_rates_flag_off, failure, retryable, error_code
):
    custom = "team.models.worker"
    price = ModelPrice(
        input=Decimal(1),
        output=Decimal(2),
        cache_read=Decimal("0.5"),
        billing_model="system.ai.gpt-6-luna",
    )
    write_price_cache(events.prices, {custom: price})
    cached = pricing.read_price_cache_with_expiry(events.prices)
    assert cached is not None
    _, expiry = cached[custom]
    events.spawn(model=custom)
    events.child_turn()
    before = events.display()["savings"]
    assert before == {"saved": True, "amount": "$9.90", "percent": "90%"}
    services = [custom]
    if failure == "deadline":
        clock = [0.0]
        monkeypatch.setattr(v2, "time", SimpleNamespace(monotonic=lambda: clock[0]))

        def slow_lookup(_name, _workspace, _token, *, timeout):
            clock[0] += timeout
            return {}, None

        # An earlier service lookup consumes the budget before the cached service.
        services.insert(0, "team.models.first")
        monkeypatch.setattr(v2, "get_model_service", slow_lookup)
    else:
        reason = "HTTP 503" if failure == "lookup" else failure
        monkeypatch.setattr(v2, "get_model_service", lambda *_args, **_kwargs: (None, reason))

    answered = []
    result = v2._refresh_savings_prices(
        WORKSPACE,
        "existing-token",
        services,
        events.prices,
        on_answered=lambda: answered.append(True),
    )

    assert result == (v2.RefreshResult.API_FAILED if retryable else v2.RefreshResult.WROTE)
    assert answered == ([] if retryable else [True])
    assert events.display()["savings"] == (before if retryable else None)
    assert pricing.read_price_cache_with_expiry(events.prices).get(custom) == (
        (price, expiry) if retryable else None
    )
    assert custom not in (read_price_cache(events.prices, now=expiry) or {})
    errors = [
        (workspace, attrs)
        for workspace, metric, _value, attrs in metrics_recorder.pending
        if metric == metrics.UG_CLI_ERROR
    ]
    assert len(errors) == 1
    workspace, attrs = errors[0]
    assert workspace == WORKSPACE
    assert attrs["operation"] == metrics.SAVINGS_PRICE_REFRESH_OPERATION
    assert attrs["continued_with_fallback"] is True
    assert attrs["error_code"] == error_code


@pytest.mark.parametrize("service", ["glm-5.3.1-flash", "kimi-k3.1.2"])
def test_custom_namespace_and_hosted_version_keep_distinct_native_costs(events, service):
    hosted = "system.ai." + service.replace(".", "-")
    write_price_cache(
        events.prices,
        {
            service: ModelPrice(
                input=Decimal(10),
                output=Decimal(20),
                cache_read=Decimal(5),
                billing_model=f"system.ai.{MAIN}",
            ),
            hosted: ModelPrice(input=Decimal(1), output=Decimal(2), cache_read=Decimal("0.5")),
        },
    )
    events.open(model=service)
    events.spawn(model=hosted)
    events.child_turn()
    assert events.display()["savings"] == {"saved": True, "amount": "$9.90", "percent": "90%"}


@pytest.mark.parametrize("writes", [-1, True, 800_001])
def test_invalid_native_cache_writes_are_not_priced(writes):
    assert codex_savings.message_usage({**USAGE, "cacheWriteInputTokens": writes}) is None


@pytest.mark.parametrize("events", ["v2"], indirect=True)
@pytest.mark.parametrize("backing", [None, "system.ai.gpt-6-astra", "system.ai.gpt-6-luna"])
def test_rates_outage_keeps_cached_custom_prices(events, monkeypatch, backing):
    custom = "team.models.worker"
    write_price_cache(
        events.prices,
        {
            custom: ModelPrice(
                input=Decimal(1),
                output=Decimal(2),
                cache_read=Decimal("0.5"),
                billing_model="system.ai.gpt-6-luna",
            )
        },
    )
    cached = pricing.read_price_cache_with_expiry(events.prices)
    events.spawn(model=custom)
    events.child_turn()
    assert events.display()["savings"] is not None
    destination = (
        {"pay_per_token_config": {"model": backing}} if backing else {"external_model_config": {}}
    )
    monkeypatch.setattr(
        v2,
        "get_model_service",
        lambda *_args, **_kwargs: (
            {"config": {"routing": {"destinations": [destination]}}},
            None,
        ),
    )
    monkeypatch.setattr(v2, "fetch_endpoint_rates", lambda *_args, **_kwargs: ([], "HTTP 503"))

    v2._refresh_savings_prices(
        WORKSPACE, "existing-token", [custom, f"system.ai.{MAIN}"], events.prices
    )

    # A transient rates failure keeps every unexpired cached price, whatever the metadata
    # said: only a definitive answer (the query omitting the name or giving it empty costs,
    # or a 403/404 lookup) may remove one. A changed billing model is re-established by the
    # next successful refresh.
    assert events.display()["savings"] is not None
    assert pricing.read_price_cache_with_expiry(events.prices) == cached


def test_prompt_route_refresh_keeps_persistent_custom_prices_on_outage(tmp_path, monkeypatch):
    """A rates outage keeps the persistent custom price; the next success reprices it."""
    monkeypatch.setattr(v2, "APP_DIR", tmp_path / "app")
    custom = "team.models.worker"
    old_price = ModelPrice(input=Decimal(1), billing_model=f"system.ai.{CHEAP}")
    hosted_price = ModelPrice(input=Decimal(10))
    persistent = price_cache_path(v2.APP_DIR / "price-cache", WORKSPACE)
    write_price_cache(persistent, {custom: old_price, MAIN: hosted_price})
    previous_hosted = pricing.read_price_cache_with_expiry(persistent)[MAIN]
    services = [custom, f"system.ai.{MAIN}"]
    cache = tmp_path / "launch" / "prices.json"
    plan = v2._prepare_launch_price_refresh(
        "codex", WORKSPACE, services, cache, prompt_route_launch=True
    )
    assert read_price_cache(cache)[custom] == old_price
    monkeypatch.setattr(
        v2,
        "get_model_service",
        lambda *_args, **_kwargs: (
            {
                "config": {
                    "routing": {
                        "destinations": [{"pay_per_token_config": {"model": f"system.ai.{MAIN}"}}]
                    }
                }
            },
            None,
        ),
    )
    monkeypatch.setattr(v2, "fetch_endpoint_rates", lambda *_args, **_kwargs: ([], "HTTP 503"))

    v2._start_savings_price_refresh(
        WORKSPACE,
        "existing-token",
        services,
        cache,
        join_timeout=5,
        persistent_cache=plan.persistent_cache,
    )

    assert v2._refresh_failed_recently(persistent)
    # The outage keeps the unexpired custom price alongside the hosted one; a changed
    # billing model is re-established by the next successful refresh.
    with_expiry = pricing.read_price_cache_with_expiry(persistent)
    assert set(with_expiry) == {custom, MAIN}
    assert with_expiry[custom][0] == old_price
    assert with_expiry[MAIN] == previous_hosted
    next_cache = tmp_path / "next-launch" / "prices.json"
    next_plan = v2._prepare_launch_price_refresh(
        "codex", WORKSPACE, services, next_cache, prompt_route_launch=True
    )
    assert next_plan.join_timeout is None
    assert read_price_cache(next_cache) == {custom: old_price, MAIN: hosted_price}


@pytest.mark.parametrize(
    ("model", "billing_model"),
    [
        ("claude-opus-5-5", None),
        ("custom.gpt-6-astra", None),
        ("custom.gpt-6.1-sol", None),
        ("team.models.glm", "system.ai.glm-5-3"),
    ],
)
def test_unknown_native_cache_write_ttl_is_not_guessed_from_prices(events, model, billing_model):
    price = ModelPrice(
        input=Decimal(1),
        output=Decimal(2),
        cache_read=Decimal("0.5"),
        cache_write_5m=Decimal("1.25"),
        cache_write_1h=Decimal(2),
        billing_model=billing_model,
    )
    write_price_cache(events.prices, {MAIN: price, model: price})
    events.spawn(model=model)
    events.child_turn(usage={**USAGE, "cacheWriteInputTokens": 100_000})
    events.complete()
    events.start(turn="usage")
    # Native Responses has no TTL, so its writes bill at the 5-minute rate, never 1h.
    # 700,000 input at $1 + 200,000 reads at $0.5 + 100,000 writes at $1.25 + 100,000 output at $2
    # = $1.1250; at the 1-hour rate the writes would cost $1.1500.
    assert "Actual estimated cost:   $1.1250" in events.account.usage_report("root", "usage")


def test_missing_native_model_with_cache_writes_hides_previous_savings(events):
    events.spawn()
    events.child_turn()
    assert events.display()["savings"] == {"saved": True, "amount": "$9.90", "percent": "90%"}
    events.spawn("unknown-model", model=None, routed=False, call="unknown-model")
    events.child_turn("unknown-model", usage={**USAGE, "cacheWriteInputTokens": 1})
    assert events.display()["savings"] is None


@pytest.mark.parametrize("events", ["v2"], indirect=True)
@pytest.mark.parametrize("failure", ["lookup", "external", "split", "fallback", "budget"])
def test_custom_service_with_unresolved_billing_has_no_estimate(
    events, monkeypatch, query_rates_flag_off, failure
):
    custom = "ai_devtools_prod.default.gpt-6-luna"
    hosted = {"pay_per_token_config": {"model": "models/system.ai.databricks-gpt-6-luna"}}
    other = {"pay_per_token_config": {"model": "models/system.ai.databricks-gpt-6-astra"}}
    routing = {"destinations": [{**hosted, "traffic_percentage": 100}]}
    if failure == "external":
        routing["destinations"] = [
            {"external_model_config": {"target": {"model": "system.ai.databricks-gpt-6-luna"}}}
        ]
    elif failure == "split":
        routing["destinations"] = [
            {**hosted, "traffic_percentage": 50},
            {**other, "traffic_percentage": 50},
        ]
    elif failure == "fallback":
        routing["fallback"] = {"destinations": [other]}
    elif failure == "budget":
        routing["budget_fallbacks"] = [{"destination": other}]

    def get_json(url, _token, **_kwargs):
        assert "/model-services/" in url
        if failure == "lookup":
            return None, "not readable"
        return {"config": {"routing": routing}}, None

    monkeypatch.setattr(databricks, "_http_get_json", get_json)
    write_price_cache(
        events.prices,
        {
            custom: ModelPrice(
                input=Decimal(1),
                output=Decimal(2),
                cache_read=Decimal("0.5"),
                billing_model=None if failure == "lookup" else "system.ai.databricks-gpt-6-luna",
            )
        },
    )
    v2._refresh_savings_prices(WORKSPACE, "existing-token", [custom], events.prices)
    events.spawn(model=custom)
    events.child_turn()
    assert events.display()["savings"] is None


@pytest.mark.parametrize(
    "patch",
    [
        {"inputTokens": True},
        {"cachedInputTokens": 1_000_001},
        {"outputTokens": -1},
        {"reasoningOutputTokens": 100_001},
        {"inputTokens": 1.5},
    ],
)
def test_invalid_or_ambiguous_native_usage_is_not_priced(patch):
    assert codex_savings.message_usage({**USAGE, **patch}) is None


def test_shared_pricer_compares_routed_child_with_main_and_deduplicates(events):
    events.start(model=MAIN)
    events.response()
    events.response()
    events.spawn()
    events.child_turn()
    events.complete()
    events.response()  # a replay after completion is also the same billed response
    display = events.display()
    assert display["thread_id"] == "root"
    assert display["savings"] == {"saved": True, "amount": "$9.90", "percent": "45%"}
    document = json.loads(events.account._path("root").read_text())
    summary = savings.usage_summary(document, price_cache=events.prices)
    assert len(summary["usage"]["requests"]) == 2
    assert sum(Decimal(row["saved"]) for row in summary["usage"]["requests"]) == Decimal("9.9")


@pytest.mark.parametrize("receipt_first", [False, True])
def test_unrouted_child_cost_is_identical_in_both_totals(events, receipt_first):
    if receipt_first:
        events.spawn(routed=False)
    events.child_turn()
    if not receipt_first:
        events.receipt(routed=False)
    assert events.display()["savings"] is None
    events.spawn("routed", call="second")
    events.child_turn("routed")
    assert events.display()["savings"] == {"saved": True, "amount": "$9.90", "percent": "82%"}


@pytest.mark.parametrize("events", ["v2"], indirect=True)
def test_usage_report_before_first_task_needs_no_prices_and_updates_after_completion(events):
    prices = events.prices.read_bytes()
    events.prices.unlink()
    events.start(turn="usage")
    events.response(turn="usage", response="usage-call")
    events.account.publish()
    before = events.account._path("root").read_bytes()
    controls = events.controls.read_bytes()

    report = events.account.usage_report("root", "usage")

    assert "No completed requests yet." in report
    assert "current command excluded" in report
    assert "$" not in report
    assert events.account._path("root").read_bytes() == before
    assert events.controls.read_bytes() == controls
    assert not events.prices.exists()

    events.prices.write_bytes(prices)
    events.complete(turn="usage")
    events.start(turn="next-usage")
    report = events.account.usage_report("root", "next-usage")
    assert "Actual estimated cost: $11.0000" in " ".join(report.split())
    assert "No completed requests yet." not in report


@pytest.mark.parametrize("events", ["v2"], indirect=True)
@pytest.mark.parametrize("condition", ["incomplete", "pending_child", "unobserved_child"])
def test_empty_usage_report_does_not_hide_uncertain_work(events, condition):
    events.start(turn="usage")
    if condition == "incomplete":
        events.emit("error", {"threadId": "root"})
    else:
        events.spawn()
        if condition == "pending_child":
            events.start("child", "unfinished")
    assert events.account.usage_report("root", "usage") == codex_savings.USAGE_UNAVAILABLE


def test_usage_report_prices_completed_turns_without_hiding_current_pending_work(events):
    events.start()
    events.response()
    events.spawn()
    events.child_turn()
    events.complete()
    events.start(turn="usage")
    events.response(turn="usage", response="report-request")
    assert events.display()["savings"] is None
    before = events.account._path("root").read_bytes()
    controls = events.controls.read_bytes()

    report = events.account.usage_report("root", "usage")

    assert "Actual estimated cost: $12.1000" in " ".join(report.split())
    assert "Baseline estimated cost: $22.0000" in " ".join(report.split())
    assert "Est. saved: $9.90 (45%)" in report
    assert "current command excluded" in report
    assert MAIN in report and CHEAP in report
    assert "800,000 input" in report and "200,000 cache read" in report
    assert events.account._path("root").read_bytes() == before
    assert events.controls.read_bytes() == controls
    assert events.account.usage_report("root", "other-turn") == codex_savings.USAGE_UNAVAILABLE
    assert events.account.usage_report("child", "usage") == codex_savings.USAGE_UNAVAILABLE

    events.complete(turn="usage")
    assert events.account.usage_report("root", "usage") == codex_savings.USAGE_UNAVAILABLE
    events.start(turn="next-usage")
    events.display()
    assert "Actual estimated cost: $23.1000" in " ".join(
        events.account.usage_report("root", "next-usage").split()
    )


@pytest.mark.parametrize(
    "condition", ["off", "pending_child", "unobserved_child", "incomplete", "expired"]
)
def test_usage_report_suppresses_disabled_or_unreliable_accounting(events, condition):
    events.spawn()
    events.child_turn()
    events.start(turn="usage")
    if condition == "off":
        events.controls.write_text(json.dumps({ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0"}))
    elif condition == "pending_child":
        events.start("child", "unfinished")
    elif condition == "unobserved_child":
        events.spawn("unobserved", call="unobserved")
    elif condition == "incomplete":
        events.emit("error", {"threadId": "root"})
    else:
        write_price_cache(events.prices, read_price_cache(events.prices), now=1)
    events.display()
    assert events.account.usage_report("root", "usage") == codex_savings.USAGE_UNAVAILABLE


@pytest.mark.parametrize("events", ["v2"], indirect=True)
def test_request_history_retains_latest_completions_and_all_totals(events):
    for index in range(202):
        turn = f"turn-{index}"
        events.start(turn=turn)
        events.account.engine(
            {
                "method": "rawResponse/completed",
                "params": {
                    "threadId": "root",
                    "turnId": turn,
                    "responseId": turn,
                    "usage": USAGE,
                },
            },
            True,
            at=201 - index,
        )
        events.complete(turn=turn)
    events.display()
    document = json.loads(events.account._path("root").read_text())
    report = savings.usage_summary(document, price_cache=events.prices)
    usage = report["usage"]
    assert len(usage["requests"]) == 200
    assert [row["at"] for row in usage["requests"]] == list(range(2, 202))
    assert usage["request_history_complete"] is False
    assert Decimal(usage["actual"]) == 202 * Decimal(11)
    assert Decimal(usage["baseline"]) == Decimal(usage["actual"])
    assert report["savings"] == {"saved": True, "amount": "$0.00", "percent": "0%"}


@pytest.mark.parametrize("events", ["v2"], indirect=True)
def test_worker_services_usage_after_queued_native_events(events):
    collector = codex_savings.Collector(events.controls, events.config, lambda _: None)
    try:
        collector.submit("tui", {"id": "worker-open", "method": "thread/start", "params": {}})
        collector.submit(
            "engine",
            {
                "id": "worker-open",
                "result": {
                    "model": MAIN,
                    "thread": {"id": "worker"},
                },
            },
        )
        for method, params in (
            ("turn/started", {"threadId": "worker", "turn": {"id": "task"}}),
            (
                "rawResponse/completed",
                {"threadId": "worker", "turnId": "task", "responseId": "response", "usage": USAGE},
            ),
            (
                "turn/completed",
                {"threadId": "worker", "turn": {"id": "task", "status": "completed"}},
            ),
            ("turn/started", {"threadId": "worker", "turn": {"id": "usage"}}),
        ):
            collector.submit("engine", {"method": method, "params": params})
        report = collector.usage_report("worker", "usage")
        assert "Actual estimated cost: $11.0000" in " ".join(report.split())
        assert "Est. saved: $0.00 (0%)" in report
        assert collector.usage_report("root", "usage") == codex_savings.USAGE_UNAVAILABLE
    finally:
        stop_collector(collector)
    assert collector.usage_report("worker", "usage") == codex_savings.USAGE_UNAVAILABLE


def test_nested_child_receipt_uses_its_native_agent_identity(events):
    events.spawn()
    events.spawn("grandchild", parent="child", call="nested")
    events.child_turn()
    events.child_turn("grandchild", "nested-turn")
    assert events.display()["savings"] == {"saved": True, "amount": "$19.80", "percent": "90%"}


def test_idle_main_model_switch_preserves_running_child_baseline(events):
    events.spawn()
    events.start("child", "background")
    events.emit("thread/settings/updated", {"threadId": "root", "threadSettings": {"model": CHEAP}})
    events.response("child", "background")
    events.complete("child", "background")
    assert events.display()["savings"] == {"saved": True, "amount": "$9.90", "percent": "90%"}


def test_expensive_route_reports_extra_cost(tmp_path):
    events = NativeEvents(tmp_path, model=CHEAP)
    try:
        events.spawn(model=MAIN)
        events.child_turn()
        assert events.display()["savings"] == {"saved": False, "amount": "$9.90", "percent": "900%"}
        events.start(turn="usage")
        events.account.publish()
        report = events.account.usage_report("root", "usage")
        assert "Est. extra cost: $9.90 (900%)" in report
        assert "-$9.9000" in report
    finally:
        events.account.close()


def test_late_spawn_receipt_waits_instead_of_losing_fast_child(events):
    events.spawn(receipt=False)
    events.child_turn()
    assert events.display()["savings"] is None
    events.receipt()
    assert events.display()["savings"]["amount"] == "$9.90"


@pytest.mark.parametrize("kind", ["interacted", "interrupted", "completed"])
def test_later_v2_activity_preserves_child_attribution(events, kind):
    events.spawn()
    events.child_turn()
    events.emit(
        "item/completed",
        {
            "threadId": "root",
            "item": {
                "type": "subAgentActivity",
                "kind": kind,
                "id": "later-activity",
                "agentThreadId": "child",
                "model": None,
            },
        },
    )
    events.child_turn(turn="later-turn")
    assert events.display()["savings"] == {"saved": True, "amount": "$19.80", "percent": "90%"}


def test_disabled_usage_is_excluded_and_unrouted_identity_survives_warm_resume(events):
    events.spawn(routed=False)
    events.child_turn(enabled=False)
    events.spawn("routed", call="second")
    events.child_turn("routed", "before-off")
    before = events.display()["savings"]
    events.start("routed", "ends-off")
    events.response("routed", "ends-off", "ends-off", enabled=False)
    events.complete("routed", "ends-off")
    assert events.display()["savings"] == before
    events.open(resume=True)
    events.child_turn("child", "after-on")
    assert events.display()["savings"] == {"saved": True, "amount": "$9.90", "percent": "82%"}


def test_disabled_unknown_usage_does_not_invalidate_previous_savings(events):
    events.spawn()
    events.child_turn()
    before = events.display()["savings"]
    events.spawn("unattributed", receipt=False)
    events.start("unattributed", "off", enabled=False)
    events.emit(
        "rawResponse/completed",
        {"threadId": "unattributed", "turnId": "off", "usage": None},
        enabled=False,
    )
    events.complete("unattributed", "off")
    assert events.display()["savings"] == before


def test_warm_resume_uses_the_current_native_model(events):
    events.spawn()
    events.child_turn()
    assert events.display()["savings"]
    events.open(resume=True, model=CHEAP)
    events.start()
    events.response()
    events.complete()
    assert events.display()["savings"] == {"saved": True, "amount": "$9.90", "percent": "82%"}


@pytest.mark.parametrize("usage", [None, {}, {**USAGE, "cacheWriteInputTokens": 100}])
def test_missing_or_incomplete_usage_hides_the_whole_estimate(events, usage):
    events.spawn()
    events.child_turn()
    assert events.display()["savings"]
    events.child_turn(turn="missing", usage=usage)
    assert events.display()["savings"] is None


def test_response_id_with_conflicting_usage_hides_estimate(events):
    events.spawn()
    events.start("child", "child-turn")
    events.response("child", "child-turn")
    events.response("child", "child-turn", usage={**USAGE, "outputTokens": 200_000})
    events.complete("child", "child-turn")
    assert events.display()["savings"] is None


def test_pending_and_interrupted_work_cannot_reappear_as_savings(events):
    events.spawn()
    events.child_turn()
    assert events.display()["savings"]
    events.start(turn="interrupted")
    assert events.display()["savings"] is None
    events.response(turn="interrupted", response="interrupted")
    events.complete(turn="interrupted", status="interrupted")
    events.child_turn(turn="after-interruption")
    assert events.display()["savings"] is None
    events.reopen()
    assert events.display()["savings"] is None


@pytest.mark.parametrize("state", ["pending", "incomplete", "completed"])
def test_failed_usage_save_stays_hidden_on_idle(events, monkeypatch, state):
    events.spawn()
    events.child_turn()
    assert events.display()["savings"]
    path = next(events.account.directory.glob("*.json"))
    before = path.read_bytes()
    events.start("child", "unsaved")
    if state != "pending":
        events.response(
            "child", "unsaved", "unsaved", usage=None if state == "incomplete" else USAGE
        )
        events.complete("child", "unsaved")

    def fail_write(*args, **kwargs):
        raise OSError("disk unavailable")

    original_write = savings._write_usage
    monkeypatch.setattr(savings, "_write_usage", fail_write)
    with pytest.raises(OSError, match="disk unavailable"):
        events.account.publish()
    assert path.read_bytes() == before
    events.account.publish(save=False)
    assert json.loads(codex_savings.footer_path(events.controls).read_text())["savings"] is None
    events.start(turn="usage")
    assert events.account.usage_report("root", "usage") == codex_savings.USAGE_UNAVAILABLE

    monkeypatch.setattr(savings, "_write_usage", original_write)
    events.account.publish(save=False)
    report = events.account.usage_report("root", "usage")
    if state == "completed":
        assert "Actual estimated cost: $2.2000" in " ".join(report.split())
        assert "Est. saved: $19.80 (90%)" in report
    else:
        assert report == codex_savings.USAGE_UNAVAILABLE


def test_cold_resume_preserves_accounting_but_hides_an_unverifiable_estimate(events):
    events.spawn()
    events.child_turn()
    assert events.display()["savings"]
    path = next(events.account.directory.glob("*.json"))
    before = json.loads(path.read_text())["entries"]
    events.reopen()
    assert events.display()["savings"] is None
    assert json.loads(path.read_text())["entries"] == before
    events.start(turn="resumed", model=MAIN)
    assert events.account.usage_report("root", "resumed") == codex_savings.USAGE_UNAVAILABLE
    # Cold resume cannot enable exact native response events on 0.171.0.
    events.emit(
        "thread/tokenUsage/updated",
        {"threadId": "root", "turnId": "resumed", "tokenUsage": {"total": USAGE}},
    )
    events.complete(turn="resumed")
    assert events.display()["savings"] is None


def test_new_native_session_and_workspace_do_not_inherit_an_estimate(events, tmp_path):
    events.spawn()
    events.child_turn()
    assert events.display()["savings"]
    events.open(root="new-session")
    assert events.display()["savings"] is None
    assert savings.usage_directory(tmp_path, WORKSPACE, agent="codex") != savings.usage_directory(
        tmp_path, WORKSPACE, agent="claude"
    )
    assert savings.usage_directory(
        tmp_path, WORKSPACE + "?w=1", agent="codex"
    ) != savings.usage_directory(tmp_path, WORKSPACE + "?w=2", agent="codex")


def test_another_writer_preserves_active_session_accounting(events):
    events.spawn()
    events.child_turn()
    before = events.display()["savings"]
    other = codex_savings.Accounting(events.controls, events.config)
    active = events.account
    events.account = other
    try:
        events.open()
        assert events.display()["savings"] is None
    finally:
        other.close()
        events.account = active
    assert events.display()["savings"] == before


def test_cold_resume_preserves_even_a_malformed_snapshot(events):
    corruption = "invalid json"
    events.spawn()
    events.child_turn()
    events.display()
    path = next(events.account.directory.glob("*.json"))
    path.write_text(corruption)
    events.reopen()
    assert events.display()["savings"] is None
    assert path.read_text() == corruption


def test_route_must_match_the_native_child_model(events):
    events.spawn(model=MAIN, receipt=False)
    events.receipt(model=CHEAP)
    events.child_turn()
    assert events.display()["savings"] is None


def test_missing_hook_decision_cannot_claim_a_native_spawn(events):
    events.spawn(receipt=False)
    events.emit(
        "item/completed",
        {
            "threadId": "root",
            "item": {
                "type": "collabAgentToolCall",
                "tool": "spawnAgent",
                "id": "missing-hook",
                "senderThreadId": "root",
                "receiverThreadIds": ["child"],
                "model": CHEAP,
            },
        },
    )
    events.child_turn()
    assert events.display()["savings"] is None


def test_missed_child_start_cannot_leave_partial_totals_visible(events):
    events.spawn()
    events.child_turn()
    assert events.display()["savings"]
    events.response(thread="unattributed-child")
    assert events.display()["savings"] is None
    events.receipt("unattributed-child", call="late-call")
    assert events.display()["savings"] is None


@pytest.mark.parametrize("changed_main", [False, True])
def test_child_usage_before_spawn_receipt_keeps_its_original_baseline(
    events, changed_main, monkeypatch
):
    received_at = time.time()
    clock = [received_at]
    monkeypatch.setattr(codex_savings, "time", SimpleNamespace(time=lambda: clock[0]))
    events.child_turn()
    assert events.display()["savings"] is None
    clock[0] += 5
    if changed_main:
        events.account.tui({"method": "turn/start", "params": {"threadId": "root", "model": CHEAP}})
    events.receipt()
    assert events.display()["savings"] == {"saved": True, "amount": "$9.90", "percent": "90%"}
    document = json.loads(events.account._path("root").read_text())
    report = savings.usage_summary(document, price_cache=events.prices)
    assert [row["at"] for row in report["usage"]["requests"]] == [received_at]


@pytest.mark.parametrize(
    ("enabled", "error"), [(False, False), (None, False), (False, True), (None, True), (True, True)]
)
def test_deferred_child_usage_preserves_controls(events, enabled, error):
    events.spawn()
    events.child_turn()
    before = events.display()["savings"]
    events.child_turn("later", "later-turn", enabled=enabled)
    if error:
        events.emit("error", {"threadId": "later"}, enabled)
    events.receipt("later", call="later-call")
    assert events.display()["savings"] == (before if enabled is False else None)


@pytest.mark.parametrize(
    ("model_event", "native_model", "requested_model"),
    [
        ("thread/started", CHEAP, CHEAP),
        ("thread/started", MAIN, CHEAP),
        ("thread/settings/updated", MAIN, MAIN),
        ("thread/settings/updated", CHEAP, MAIN),
    ],
)
def test_deferred_nested_child_retains_native_model_validation(
    events, model_event, native_model, requested_model
):
    if model_event == "thread/started":
        events.spawn("grandchild", model=native_model, parent="child", receipt=False)
        events.receipt("grandchild", model=requested_model, parent="child", call="nested")
        events.child_turn("grandchild", "nested-turn")
    else:
        events.emit(
            "thread/settings/updated",
            {"threadId": "grandchild", "threadSettings": {"model": native_model}},
        )
        events.child_turn("grandchild", "nested-turn")
        events.receipt("grandchild", model=requested_model, parent="child", call="nested")
    events.child_turn()
    events.receipt()
    display = events.display()["savings"]
    events.start(turn="usage")
    report = events.account.usage_report("root", "usage")
    if native_model != requested_model:
        assert display is None
        assert report == codex_savings.USAGE_UNAVAILABLE
    else:
        amount, percent, actual = (
            ("$19.80", "90%", "$2.2000") if native_model == CHEAP else ("$9.90", "45%", "$12.1000")
        )
        assert display == {"saved": True, "amount": amount, "percent": percent}
        assert f"Actual estimated cost: {actual}" in " ".join(report.split())
        assert "Baseline estimated cost: $22.0000" in " ".join(report.split())


def test_deferred_child_is_accounted_only_to_its_parent_session(events):
    events.spawn()
    events.child_turn()
    original = events.display()["savings"]
    events.open(root="other", model=CHEAP)
    events.child_turn("late", "late-turn")
    events.receipt("late", model=MAIN, parent="other", call="other-call")
    assert events.display()["savings"] == {"saved": False, "amount": "$9.90", "percent": "900%"}
    events.open(root="root", resume=True)
    assert events.display()["savings"] == original


@pytest.mark.parametrize(
    "metadata", ["settings", "spawn", "activity_updates", "collaboration_waits"]
)
def test_unattributed_metadata_does_not_hide_completed_savings(events, metadata):
    events.spawn()
    events.child_turn()
    original = events.display()["savings"]
    assert original == {"saved": True, "amount": "$9.90", "percent": "90%"}
    if metadata == "settings":
        events.emit(
            "thread/settings/updated",
            {"threadId": "untracked", "threadSettings": {"model": MAIN}},
        )
    elif metadata == "spawn":
        events.receipt("untracked-child", parent="untracked", call="untracked-spawn")
    else:
        # Progress and non-spawn collaboration are not accounting evidence. A
        # long-lived untracked thread must not use them to exhaust the buffer.
        item = (
            {"type": "subAgentActivity", "kind": "updated"}
            if metadata == "activity_updates"
            else {"type": "collabAgentToolCall", "tool": "wait"}
        )
        for index in range(codex_savings._DEFERRED_EVENT_LIMIT + 1):
            for method in ("item/started", "item/completed"):
                events.emit(method, {"threadId": "untracked", "item": {**item, "id": str(index)}})
    assert events.display()["savings"] == original
    events.start(turn="usage")
    report = events.account.usage_report("root", "usage")
    assert "Actual estimated cost: $1.1000" in " ".join(report.split())
    assert "Baseline estimated cost: $11.0000" in " ".join(report.split())

    # Actual work still needs parentage and a receipt before totals are complete.
    events.child_turn("untracked", "untracked-turn")
    assert events.account.usage_report("root", "usage") == codex_savings.USAGE_UNAVAILABLE


@pytest.mark.parametrize(
    ("queued_enabled", "overflow_enabled", "model_update"),
    [
        (False, False, None),
        (True, False, None),
        (None, False, None),
        (False, True, None),
        (False, None, None),
        (False, False, "queued"),
        (False, False, "overflow"),
    ],
)
def test_deferred_event_overflow_hides_affected_sessions_but_not_new_ones(
    events, monkeypatch, queued_enabled, overflow_enabled, model_update
):
    monkeypatch.setattr(codex_savings, "_DEFERRED_EVENT_LIMIT", 2)
    events.spawn()
    events.child_turn()
    before = events.display()["savings"]
    assert before == {"saved": True, "amount": "$9.90", "percent": "90%"}
    events.account.tui({"id": "open", "method": "thread/start", "params": {}})
    if model_update == "queued":
        events.emit(
            "thread/settings/updated",
            {"threadId": "late", "threadSettings": {"model": MAIN}},
            enabled=queued_enabled,
        )
    else:
        events.start("late", "late-turn", enabled=queued_enabled)
    events.response("late", "late-turn", enabled=queued_enabled)
    if model_update == "overflow":
        events.emit(
            "thread/settings/updated",
            {"threadId": "late", "threadSettings": {"model": MAIN}},
            enabled=overflow_enabled,
        )
    else:
        events.emit(
            "turn/completed",
            {"threadId": "late", "turn": {"id": "late-turn", "status": "completed"}},
            enabled=overflow_enabled,
        )
    disabled_only = queued_enabled is False and overflow_enabled is False and model_update is None
    assert events.display()["savings"] == (before if disabled_only else None)
    events.receipt("late", call="late-call")
    events.child_turn("late", "after-overflow")
    assert events.display()["savings"] == (
        {"saved": True, "amount": "$19.80", "percent": "90%"} if disabled_only else None
    )
    events.account.engine(
        {"id": "open", "result": {"model": MAIN, "thread": {"id": "fresh"}}}, True
    )
    events.root = "fresh"
    events.spawn("fresh-child", parent="fresh", call="fresh-call")
    events.child_turn("fresh-child", "fresh-turn")
    display = events.display()
    assert display["thread_id"] == "fresh"
    assert display["savings"] == {"saved": True, "amount": "$9.90", "percent": "90%"}


@pytest.mark.parametrize("routed", [True, False])
def test_spawn_without_child_events_hides_partial_totals(events, routed):
    events.spawn()
    events.child_turn()
    assert events.display()["savings"]
    # Legacy collaboration can deliver a spawn receipt without forwarding the
    # child's turn or response events. Its cost must not silently disappear.
    events.receipt("unobserved", call="second", routed=routed)
    assert events.display()["savings"] is None
    events.child_turn("unobserved", "observed-later")
    assert events.display()["savings"]


def test_unknown_reroute_model_hides_estimate(events):
    events.spawn()
    events.child_turn()
    assert events.display()["savings"]
    events.emit("model/rerouted", {"threadId": "root"})
    assert events.display()["savings"] is None


def test_compaction_excludes_only_its_own_tokens(events):
    events.spawn()
    events.child_turn()
    assert events.display()["savings"] == {"saved": True, "amount": "$9.90", "percent": "90%"}
    events.start(turn="mixed")
    events.emit(
        "item/started", {"threadId": "root", "item": {"id": "compact", "type": "contextCompaction"}}
    )
    events.response(turn="mixed", response="compaction")
    events.emit(
        "item/completed",
        {"threadId": "root", "item": {"id": "compact", "type": "contextCompaction"}},
    )
    events.response(turn="mixed", response="compaction")
    events.response(turn="mixed", response="normal")
    events.complete(turn="mixed")
    events.response(turn="mixed", response="compaction")
    assert events.display()["savings"] == {"saved": True, "amount": "$9.90", "percent": "45%"}
    events.start(turn="usage")
    report = events.account.usage_report("root", "usage")
    assert "Actual estimated cost:   $12.1000" in report
    assert "Baseline estimated cost: $22.0000" in report


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_compaction_only_turn_preserves_prior_savings_only_if_completed(events, status):
    events.spawn()
    events.child_turn()
    events.start(turn="compact")
    item = {"threadId": "root", "item": {"id": "compact", "type": "contextCompaction"}}
    events.emit("item/started", item)
    events.response(turn="compact", response="compaction")
    events.emit("item/completed", item)
    events.complete(turn="compact", status=status)
    events.response(turn="compact", response="compaction")
    assert events.display()["savings"] == (
        {"saved": True, "amount": "$9.90", "percent": "90%"} if status == "completed" else None
    )


def test_incomplete_compaction_window_ends_with_turn(events):
    events.spawn()
    events.child_turn()
    events.start(turn="compact")
    events.emit(
        "item/started", {"threadId": "root", "item": {"id": "compact", "type": "contextCompaction"}}
    )
    events.response(turn="compact", response="compaction")
    events.complete(turn="compact")
    events.start(turn="after")
    events.response(turn="after", response="normal")
    events.complete(turn="after")
    assert events.display()["savings"] == {"saved": True, "amount": "$9.90", "percent": "45%"}


def test_compaction_without_response_still_hides_estimate(events):
    events.spawn()
    events.child_turn()
    events.start(turn="compact")
    events.emit(
        "item/started", {"threadId": "root", "item": {"id": "compact", "type": "contextCompaction"}}
    )
    events.complete(turn="compact")
    assert events.display()["savings"] is None


def test_conflicting_compaction_replay_hides_estimate(events):
    events.spawn()
    events.child_turn()
    events.start(turn="compact")
    item = {"threadId": "root", "item": {"id": "compact", "type": "contextCompaction"}}
    events.emit("item/started", item)
    events.response(turn="compact", response="compaction")
    events.emit("item/completed", item)
    events.complete(turn="compact")
    events.response(turn="compact", response="compaction", usage={**USAGE, "outputTokens": 100_001})
    assert events.display()["savings"] is None


def test_first_prompt_baseline_ends_on_manual_switch_and_old_work_stays_fixed(tmp_path):
    events = NativeEvents(tmp_path, first_prompt=True)
    try:
        events.account.tui({"method": "turn/start", "params": {"threadId": "root", "model": MAIN}})
        events.account.route("root", CHEAP)
        events.start()
        events.response()
        events.complete()
        assert events.display()["savings"] == {"saved": True, "amount": "$9.90", "percent": "90%"}
        events.emit(
            "thread/settings/updated", {"threadId": "root", "threadSettings": {"model": MAIN}}
        )
        events.emit(
            "thread/settings/updated", {"threadId": "root", "threadSettings": {"model": CHEAP}}
        )
        events.start(turn="manual", model=CHEAP)
        events.response(turn="manual", response="manual")
        events.complete(turn="manual")
        assert events.display()["savings"] == {"saved": True, "amount": "$9.90", "percent": "82%"}
    finally:
        events.account.close()


def test_unknown_and_expired_rates_hide_saved_totals(events):
    events.spawn()
    events.child_turn()
    assert events.display()["savings"]
    events.prices.unlink()
    assert events.display()["savings"] is None
    write_price_cache(
        events.prices,
        {
            MAIN: ModelPrice(input=Decimal(10), output=Decimal(20), cache_read=Decimal(5)),
            CHEAP: ModelPrice(input=Decimal(1), output=Decimal(2), cache_read=Decimal("0.5")),
        },
        now=1,
    )
    assert events.display()["savings"] is None


def test_savings_only_app_server_does_not_block_on_unused_prices(tmp_path, monkeypatch):
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.setenv(ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR, "1")
    monkeypatch.setenv(ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "0")
    calls = []
    monkeypatch.setattr(v2, "_refresh_savings_prices", lambda *_a, **_kw: calls.append("refresh"))
    monkeypatch.setattr(
        v2, "_start_savings_price_refresh", lambda *_a, **_kw: calls.append("background")
    )
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    with v2._codex_savings_launch(
        {"workspace": WORKSPACE},
        controls,
        "token",
        [MAIN],
        interactive=False,
        prompt_route_launch=False,
        file_writes=SessionFileWrites(),
    ):
        assert not codex_savings.config_path(controls).exists()
    assert calls == []


@pytest.mark.parametrize("model", ["system.ai.gpt-6-luna", "team.models.worker"])
def test_orchestrated_app_server_does_not_wait_for_trickling_prices(tmp_path, monkeypatch, model):
    monkeypatch.setattr(v2, "APP_DIR", tmp_path / "app")
    started = threading.Event()
    stop = threading.Event()
    finished = threading.Event()
    get_paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            # The query endpoint answers 404 while its flag is off; the trickling GET follows.
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.close_connection = True

        def do_GET(self):
            get_paths.append(self.path)
            self.send_response(200)
            self.end_headers()
            started.set()
            try:
                while not stop.wait(0.03):
                    self.wfile.write(b" ")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                finished.set()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "subagent_orch_v0")
    monkeypatch.setattr(v2, "APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS", 0.2)
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    writes = SessionFileWrites()
    workspace = f"http://127.0.0.1:{server.server_port}"
    try:
        # Keep one-time HTTP client initialization outside the short refresh budget.
        _, reason = databricks._http_post_json(
            f"{workspace}{databricks._ENDPOINT_RATES_QUERY_API_PATH}",
            "token",
            {"model_sources": [model]},
        )
        assert reason is not None and reason.startswith("HTTP 404")
        before = time.monotonic()
        with v2._codex_savings_launch(
            {"workspace": workspace},
            controls,
            "token",
            [model],
            interactive=False,
            prompt_route_launch=True,
            file_writes=writes,
        ) as refresh:
            elapsed = time.monotonic() - before
            # Socket timeouts bound inactivity; the launch bound also covers
            # metadata or rates responses that keep sending bytes.
            assert elapsed < 1
            assert started.wait(1)
            expected_path = (
                databricks._LEGACY_ENDPOINT_RATES_API_PATH
                if model.startswith("system.ai.")
                else "/api/2.1/unity-catalog/model-services/"
            )
            assert any(path.startswith(expected_path) for path in get_paths)
        assert refresh is not None
        # End the trickling response before teardown so the abandoned refresh finishes and
        # cannot publish after close or leak into later tests.
        stop.set()
        refresh.join(2)
        assert not refresh.is_alive()
    finally:
        stop.set()
        server.shutdown()
        server.server_close()
        server_thread.join()
        writes.close()
        assert finished.wait(2)


def test_orchestrated_app_server_bounds_a_hanging_rate_fetch(tmp_path, monkeypatch):
    monkeypatch.setattr(v2, "APP_DIR", tmp_path / "app")
    release = threading.Event()

    def hang(_workspace, _token, _models, **_kwargs):
        release.wait(10)
        return [], "released without rates"

    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "subagent_orch_v0")
    monkeypatch.setattr(v2, "fetch_endpoint_rates", hang)
    monkeypatch.setattr(v2, "APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS", 0.2)
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    cache = price_cache_path(v2.APP_DIR / "price-cache", WORKSPACE)
    writes = SessionFileWrites()
    refresh = None
    try:
        before = time.monotonic()
        with v2._codex_savings_launch(
            {"workspace": WORKSPACE},
            controls,
            "token",
            [MAIN],
            interactive=False,
            prompt_route_launch=True,
            file_writes=writes,
        ) as refresh:
            # The join bound, not the fetch, ends the app-server wait.
            assert time.monotonic() - before < 1
        assert refresh is not None
    finally:
        release.set()
        if refresh is not None:
            refresh.join(2)
        writes.close()
    assert refresh is not None and not refresh.is_alive()
    assert read_price_cache(cache) is None


@pytest.mark.parametrize(
    ("interactive", "rate_delay", "priced", "custom_count"),
    [
        (False, 1.0, True, 0),
        (False, 8.0, False, 0),
        (True, 1.0, True, 0),
        (False, 1.0, True, 6),
        (True, 1.0, True, 6),
    ],
    ids=[
        "app-server-fast-rates",
        "app-server-timeout",
        "prompt-route-fast-rates",
        "app-server-custom-models",
        "prompt-route-custom-models",
    ],
)
def test_bounded_price_refresh_reserves_time_for_hosted_rates(
    tmp_path, monkeypatch, rate_delay, priced, interactive, custom_count
):
    monkeypatch.setenv(
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
        SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1,
    )
    monkeypatch.setattr(v2, "APP_DIR", tmp_path / "app")
    now = [0.0]
    monkeypatch.setattr(v2, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    threads = []

    def track_thread(*args, **kwargs):
        thread = threading.Thread(*args, **kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr(
        v2,
        "threading",
        SimpleNamespace(Thread=track_thread, Lock=threading.Lock, Event=threading.Event),
    )
    selected_main = "zz.models.main"
    custom = [selected_main, *(f"aa.models.worker_{i}" for i in range(custom_count))]
    unavailable = "zzz.models.unavailable"
    models = [*custom, MAIN, unavailable] if custom_count else [MAIN, unavailable]

    def service(name, _workspace, _token, *, timeout):
        now[0] += min(2, timeout) if name != unavailable else timeout
        if name == unavailable or timeout < 2:
            return None, "model service lookup timed out"
        return {
            "config": {
                "routing": {
                    "destinations": [
                        {
                            "pay_per_token_config": {"model": f"models/system.ai.{MAIN}"},
                            "traffic_percentage": 100,
                        }
                    ]
                }
            }
        }, None

    def rates(_workspace, _token, models, *, timeout):
        now[0] += min(rate_delay, timeout)
        if rate_delay > timeout:
            return [], "endpoint rates timed out"
        # Only the hosted services answer; the customs price through their hosted
        # alias once their metadata lookup succeeds on a later launch.
        return [
            {
                "model_service": model,
                "costs": [
                    {"unit": "USD", "token_costs": [{"token_type": "TOKEN_TYPE_INPUT", "cost": 1}]}
                ],
            }
            for model in models
            if model.startswith("system.ai.")
        ], None

    monkeypatch.setattr(v2, "get_model_service", service)
    monkeypatch.setattr(v2, "fetch_endpoint_rates", rates)
    previous = set()
    for attempt in range(custom_count + 1):
        controls = tmp_path / f"launch-{attempt}" / "env.json"
        controls.parent.mkdir()
        controls.write_text("{}")
        cache = price_cache_path(
            controls.parent if interactive else v2.APP_DIR / "price-cache", WORKSPACE
        )
        writes = SessionFileWrites()
        before = now[0]
        try:
            with v2._codex_savings_launch(
                {"workspace": WORKSPACE},
                controls,
                "token",
                models,
                interactive=interactive,
                prompt_route_launch=True,
                file_writes=writes,
            ):
                # Later prompt-route launches can skip the foreground wait after a
                # metadata failure; finish their workers before inspecting the cache.
                for thread in threads:
                    thread.join(2)
                    assert not thread.is_alive()
                elapsed = now[0] - before
                assert elapsed <= (
                    10 + rate_delay
                    if interactive and attempt
                    else v2.APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS
                )
                prices = read_price_cache(cache)
                if not custom_count:
                    assert prices == ({MAIN: ModelPrice(input=Decimal(1))} if priced else None)
                else:
                    assert prices is not None
                    # The explicitly selected main is useful on the first launch,
                    # even when many earlier-alphabetical services need metadata.
                    assert prices[selected_main] == ModelPrice(
                        input=Decimal(1), billing_model=f"system.ai.{MAIN}"
                    )
                    assert prices[MAIN] == ModelPrice(input=Decimal(1))
                    assert set(prices) > previous
                    previous = set(prices)
                # Metadata and rate failures stay retryable on the next launch.
                assert unavailable not in pricing.read_price_cache_keys(cache)
                assert pricing.read_price_cache_keys(cache) == set(prices or {})
        finally:
            for thread in threads:
                thread.join(2)
            writes.close()
        if not custom_count or set(custom) <= previous:
            break
    if custom_count:
        assert set(custom) <= previous


def test_app_server_refetches_a_v3_price_cache(tmp_path, monkeypatch):
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "subagent_orch_v0")
    monkeypatch.setattr(v2, "APP_DIR", tmp_path / "app")
    cache = price_cache_path(v2.APP_DIR / "price-cache", WORKSPACE)
    cache.parent.mkdir(parents=True)
    cache.write_text(
        json.dumps(
            {
                "version": 3,
                "models": {pricing.model_key(MAIN): {"input": "9", "fetched_at": time.time()}},
            }
        )
    )
    requests = []

    def rates(_workspace, _token, models, **_kwargs):
        requests.extend(models)
        return [
            {"model_service": model, "costs": [_usd_costs(1, 2, "0.5")]} for model in models
        ], None

    monkeypatch.setattr(v2, "fetch_endpoint_rates", rates)
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    writes = SessionFileWrites()
    try:
        with v2._codex_savings_launch(
            {"workspace": WORKSPACE},
            controls,
            "token",
            [MAIN],
            interactive=False,
            prompt_route_launch=True,
            file_writes=writes,
        ):
            pass
    finally:
        writes.close()
    assert requests == [v2.savings_model_service(MAIN)]
    assert read_price_cache(cache)[pricing.model_key(MAIN)].input == Decimal(1)


def test_orchestrated_app_server_reuses_prices_across_launches(tmp_path, monkeypatch):
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "subagent_orch_v0")
    monkeypatch.setattr(v2, "APP_DIR", tmp_path / "app")
    requests = []

    def rates(_workspace, _token, models, **_kwargs):
        requests.append(set(models))
        return [
            {
                "model_service": model,
                "costs": [
                    {"unit": "USD", "token_costs": [{"token_type": "TOKEN_TYPE_INPUT", "cost": 1}]}
                ],
            }
            for model in models
        ], None

    monkeypatch.setattr(v2, "fetch_endpoint_rates", rates)
    launches = [
        (WORKSPACE, [MAIN]),
        (WORKSPACE, [MAIN, "system.ai.gpt-6-luna"]),
        ("https://other-workspace.example", [MAIN]),
    ]
    for index, (workspace, models) in enumerate(launches):
        session = tmp_path / f"session-{index}"
        session.mkdir()
        controls = session / "env.json"
        controls.write_text("{}")
        writes = SessionFileWrites()
        try:
            with v2._codex_savings_launch(
                {"workspace": workspace},
                controls,
                "token",
                models,
                interactive=False,
                prompt_route_launch=True,
                file_writes=writes,
            ):
                pass
        finally:
            writes.close()
    assert requests == [
        {"system.ai.gpt-6-astra"},
        {"system.ai.gpt-6-luna"},
        {"system.ai.gpt-6-astra"},
    ]


def test_orchestrated_app_server_does_not_refetch_unpriced_service(tmp_path, monkeypatch):
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "subagent_orch_v0")
    monkeypatch.setattr(v2, "APP_DIR", tmp_path / "app")
    now = [1000.0]
    monkeypatch.setattr(v2.pricing, "time", SimpleNamespace(time=lambda: now[0]))
    requests = []

    def rates(workspace, _token, models, **_kwargs):
        requests.append((workspace, set(models)))
        return [{"model_service": model, "costs": [{"unit": "DBU"}]} for model in models], None

    monkeypatch.setattr(v2, "fetch_endpoint_rates", rates)
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    writes = SessionFileWrites()
    try:
        for workspace in (WORKSPACE, WORKSPACE, "https://other-workspace.example"):
            with v2._codex_savings_launch(
                {"workspace": workspace},
                controls,
                "token",
                [MAIN],
                interactive=False,
                prompt_route_launch=True,
                file_writes=writes,
            ):
                pass
        assert requests == [
            (WORKSPACE, {"system.ai.gpt-6-astra"}),
            ("https://other-workspace.example", {"system.ai.gpt-6-astra"}),
        ]
        assert read_price_cache(price_cache_path(v2.APP_DIR / "price-cache", WORKSPACE)) is None
        now[0] += 24 * 60 * 60
        with v2._codex_savings_launch(
            {"workspace": WORKSPACE},
            controls,
            "token",
            [MAIN],
            interactive=False,
            prompt_route_launch=True,
            file_writes=writes,
        ):
            pass
        assert requests[-1] == (WORKSPACE, {"system.ai.gpt-6-astra"})
        assert len(requests) == 3
    finally:
        writes.close()


def test_unpriced_service_survives_later_partial_price_refresh(tmp_path, monkeypatch):
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "subagent_orch_v0")
    monkeypatch.setattr(v2, "APP_DIR", tmp_path / "app")
    requests = []

    def rates(_workspace, _token, models, **_kwargs):
        requests.append(set(models))
        return [
            {
                "model_service": model,
                "costs": [
                    {"unit": "USD", "token_costs": [{"token_type": "TOKEN_TYPE_INPUT", "cost": 1}]}
                ],
            }
            for model in models
            if model == "system.ai.gpt-6-luna"
        ], None

    monkeypatch.setattr(v2, "fetch_endpoint_rates", rates)
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    writes = SessionFileWrites()
    try:
        for models in ([MAIN], [MAIN, CHEAP], [MAIN, CHEAP]):
            with v2._codex_savings_launch(
                {"workspace": WORKSPACE},
                controls,
                "token",
                models,
                interactive=False,
                prompt_route_launch=True,
                file_writes=writes,
            ):
                pass
    finally:
        writes.close()
    assert requests == [{"system.ai.gpt-6-astra"}, {"system.ai.gpt-6-luna"}]
    cache = price_cache_path(v2.APP_DIR / "price-cache", WORKSPACE)
    assert read_price_cache(cache) == {"gpt-6-luna": ModelPrice(input=Decimal("1"))}


@pytest.mark.parametrize(
    ("model", "failure"),
    [
        (MAIN, "rates"),
        ("team.models.worker", "rates"),
        ("team.models.worker", "lookup"),
        ("team.models.worker", "HTTP 403 Forbidden"),
        ("team.models.worker", "HTTP 404 Not Found"),
    ],
)
def test_orchestrated_app_server_retries_only_failed_price_fetches(
    tmp_path, monkeypatch, model, failure
):
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "subagent_orch_v0")
    monkeypatch.setattr(v2, "APP_DIR", tmp_path / "app")
    requests = []
    lookups = []
    definitive = failure.startswith("HTTP")

    def service(name, _workspace, _token, **_kwargs):
        lookups.append(name)
        if definitive:
            return None, failure
        if failure == "lookup" and len(lookups) == 1:
            return None, "metadata unavailable"
        return {
            "config": {
                "routing": {
                    "destinations": [{"pay_per_token_config": {"model": f"system.ai.{MAIN}"}}]
                }
            }
        }, None

    def rates(_workspace, _token, models, **_kwargs):
        requests.append(set(models))
        if failure == "rates" and len(requests) == 1:
            return [], "rate endpoint unavailable"
        return [], None

    monkeypatch.setattr(v2, "fetch_endpoint_rates", rates)
    monkeypatch.setattr(v2, "get_model_service", service)
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    writes = SessionFileWrites()
    try:
        for _ in range(3):
            with v2._codex_savings_launch(
                {"workspace": WORKSPACE},
                controls,
                "token",
                [model, MAIN] if definitive else [model],
                interactive=False,
                prompt_route_launch=True,
                file_writes=writes,
            ):
                pass
    finally:
        writes.close()
    # The query call carries the custom name alongside the hosted ones; an unresolved
    # custom travels alone until its metadata lookup succeeds on a later launch.
    hosted = f"system.ai.{MAIN}"
    repeats = 2 if failure == "rates" else 1
    if model == "team.models.worker":
        both = {model, hosted}
        expected_requests = {"rates": [both] * 2, "lookup": [{model}, both]}.get(failure, [both])
    else:
        expected_requests = [{hosted}] * repeats
    assert requests == expected_requests
    assert lookups == ([model] * (1 if definitive else 2) if model == "team.models.worker" else [])


def test_orchestrated_app_server_refreshes_only_missing_prices(tmp_path, monkeypatch):
    monkeypatch.setattr(v2, "APP_DIR", tmp_path / "app")
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "subagent_orch_v0")
    requests = []

    def endpoint_rates(_workspace, _token, models, **_kwargs):
        requests.append(set(models))
        return (
            [
                {
                    "model_service": model,
                    "costs": [
                        {
                            "unit": "USD",
                            "token_costs": [{"token_type": "TOKEN_TYPE_INPUT", "cost": 1}],
                        }
                    ],
                }
                for model in models
            ],
            None,
        )

    monkeypatch.setattr(v2, "fetch_endpoint_rates", endpoint_rates)
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    cache = price_cache_path(v2.APP_DIR / "price-cache", WORKSPACE)
    writes = SessionFileWrites()
    try:
        # The first app-server launch caches prices before its first hook can fire.
        with v2._codex_savings_launch(
            {"workspace": WORKSPACE},
            controls,
            "token",
            [MAIN, "system.ai.gpt-6-luna"],
            interactive=False,
            prompt_route_launch=True,
            file_writes=writes,
        ):
            assert read_price_cache(cache) is not None
        assert requests == [{"system.ai.gpt-6-astra", "system.ai.gpt-6-luna"}]
        # A fresh cache serves the next launch without another fetch or startup wait.
        with v2._codex_savings_launch(
            {"workspace": WORKSPACE},
            controls,
            "token",
            [MAIN, "system.ai.gpt-6-luna"],
            interactive=False,
            prompt_route_launch=True,
            file_writes=writes,
        ):
            assert read_price_cache(cache) is not None
        assert requests == [{"system.ai.gpt-6-astra", "system.ai.gpt-6-luna"}]
    finally:
        writes.close()


@pytest.mark.parametrize(
    "selector,interactive,expected,refresh,rate_wait",
    [
        (None, True, False, False, False),
        ("subagent_orch_v0", True, False, True, False),
        ("subagent_orch_v0", False, False, True, False),
        ("subagent_auto_savings_v0_claude_only", True, False, False, False),
        ("subagent_auto_savings_v0", True, True, True, False),
        ("subagent_auto_savings_v0", False, False, True, False),
        ("subagent_orch_savings_v0_blind_subagent_model", True, True, True, False),
        ("subagent_orch_savings_v0_blind_subagent_model", False, False, True, False),
        # The per-prompt route's revisions price their first turn, so only they wait.
        ("subagent_orch_v3", True, False, True, True),
        ("subagent_orch_savings_v2_blind_subagent_model", True, True, True, True),
    ],
)
def test_launch_refreshes_prices_for_savings_or_orchestration(
    tmp_path, monkeypatch, selector, interactive, expected, refresh, rate_wait
):
    monkeypatch.delenv(ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR, raising=False)
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    if selector:
        monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, selector)
    monkeypatch.setattr(v2, "APP_DIR", tmp_path / "app")
    with routing_config.version_scope():
        previous = routing_config.apply_config(agent=routing_config.AGENT_CODEX)
        try:
            assert v2._launch_prompt_route(v2.AGENT_CODEX, [], None).rate_wait is rate_wait
        finally:
            v2.restore_smart_routing_env(previous)
    requests = []

    def endpoint_rates(workspace, token, models, **_kwargs):
        requests.append((workspace, token, set(models)))
        return [
            {
                "model_service": model,
                "costs": [
                    {
                        "unit": "USD",
                        "token_costs": [
                            {"token_type": "TOKEN_TYPE_INPUT", "cost": 1},
                        ],
                    }
                ],
            }
            for model in models
        ], None

    monkeypatch.setattr(v2, "fetch_endpoint_rates", endpoint_rates)
    monkeypatch.setattr(v2, "get_model_service", lambda *_args, **_kwargs: (None, "not readable"))
    controls = tmp_path / "launch" / "env.json"
    controls.parent.mkdir()
    controls.write_text("{}")
    writes = SessionFileWrites()
    with (
        v2._codex_session_files(controls, writes),
        v2._codex_savings_launch(
            {"workspace": WORKSPACE},
            controls,
            "existing-token",
            [
                MAIN,
                "system.ai.gpt-6-luna",
                "system.ai.gpt-6.1-sol",
                "databricks-glm-5-3-flash",
                "catalog.schema.custom",
            ],
            interactive=interactive,
            prompt_route_launch=rate_wait,
            file_writes=writes,
        ),
    ):
        assert codex_savings.config_path(controls).exists() is expected
        if expected:
            config = json.loads(codex_savings.config_path(controls).read_text())
            cache = price_cache_path(controls.parent, WORKSPACE)
            assert config["price_cache"] == str(cache)
            assert config["usage_directory"] == str(
                savings.usage_directory(tmp_path / "app", WORKSPACE, agent="codex")
            )
            wait_until(lambda: read_price_cache(cache) is not None)
            # The custom service is priced from its own query rate: its metadata lookup
            # cannot resolve a hosted billing model, and none is needed.
            assert read_price_cache(cache) == {
                MAIN: ModelPrice(input=Decimal(1)),
                CHEAP: ModelPrice(input=Decimal(1)),
                "gpt-6-1-sol": ModelPrice(input=Decimal(1)),
                "glm-5-3-flash": ModelPrice(input=Decimal(1)),
                "catalog.schema.custom": ModelPrice(input=Decimal(1)),
            }
            assert requests == [
                (
                    WORKSPACE,
                    "existing-token",
                    {
                        "system.ai.gpt-6-astra",
                        "system.ai.gpt-6-luna",
                        "system.ai.gpt-6.1-sol",
                        "system.ai.glm-5-3-flash",
                        "catalog.schema.custom",
                    },
                )
            ]
        elif refresh:
            if not interactive:
                assert (
                    read_price_cache(price_cache_path(v2.APP_DIR / "price-cache", WORKSPACE))
                    is not None
                )
            wait_until(lambda: requests)
            assert requests[0][0] == WORKSPACE and requests[0][1] == "existing-token"
        else:
            assert requests == []
    assert not controls.parent.exists()


def test_delayed_controls_read_cannot_enable_past_usage(events):
    events.controls.write_text(json.dumps({ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0"}))
    received_at = events.controls.stat().st_mtime_ns
    events.controls.write_text("{}")
    os.utime(events.controls, ns=(received_at + 1_000_000, received_at + 1_000_000))
    assert codex_savings.enabled(events.controls, at_ns=received_at) is None
    events.spawn()
    events.child_turn(enabled=codex_savings.enabled(events.controls, at_ns=received_at))
    assert events.display()["savings"] is None
    events.child_turn(turn="later-known-turn")
    assert events.display()["savings"] is None
    events.open(root="fresh")
    events.spawn(child="fresh-child", parent="fresh")
    events.child_turn(child="fresh-child")
    assert events.display()["savings"] == {"saved": True, "amount": "$9.90", "percent": "90%"}


def test_collector_discards_prompt_and_delta_payloads():
    event = codex_savings.Collector._event(
        "tui",
        {
            "id": 1,
            "method": "turn/start",
            "params": {"threadId": "root", "model": MAIN, "input": [{"text": "private prompt"}]},
        },
    )
    assert "private prompt" not in json.dumps(event)
    assert (
        codex_savings.Collector._event(
            "engine", {"method": "item/agentMessage/delta", "params": {"delta": "private reply"}}
        )
        == {}
    )


def wait_until(predicate):
    deadline = time.monotonic() + 4
    while True:
        try:
            if predicate():
                return
        except PermissionError:
            # Windows can deny reads briefly while the collector replaces the footer.
            if time.monotonic() >= deadline:
                raise
        else:
            assert time.monotonic() < deadline, "Accounting did not finish"
        time.sleep(0.01)


def test_wait_until_retries_transient_footer_read_sharing(tmp_path, monkeypatch):
    footer = tmp_path / "footer.json"
    footer.write_text('{"savings": "ready"}')
    read_text = Path.read_text
    blocked, recovered = False, False

    def read(path, *args, **kwargs):
        nonlocal blocked, recovered
        if path == footer:
            if not blocked:
                blocked = True
                raise PermissionError(13, "temporary sharing violation", str(path))
            recovered = True
        return read_text(path, *args, **kwargs)

    # File sharing is external; keep the polling loop and JSON predicate real.
    monkeypatch.setattr(Path, "read_text", read)
    wait_until(lambda: json.loads(footer.read_text())["savings"] == "ready")
    assert recovered


def test_wait_until_preserves_persistent_permission_failure_at_its_deadline(monkeypatch):
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(f"{__name__}.time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep))

    def denied():
        raise PermissionError(13, "persistent footer sharing failure")

    with pytest.raises(PermissionError, match="persistent footer sharing failure"):
        wait_until(denied)
    assert 4 <= now[0] < 4.1


def test_wait_until_does_not_hide_invalid_footer_json():
    with pytest.raises(json.JSONDecodeError):
        wait_until(lambda: json.loads("invalid footer"))


def stop_collector(collector):
    # These tests share accounting with the events fixture. Its teardown must
    # wait for the worker, even when the production stop's short join returns.
    collector.stop()
    collector.worker.join(timeout=5)
    assert not collector.worker.is_alive(), "Accounting worker did not stop"


def test_collector_start_failure_hides_previous_savings(events, monkeypatch):
    events.spawn()
    events.child_turn()
    assert events.display()["savings"]

    def failed_accounting(*args):
        raise RuntimeError("accounting unavailable")

    monkeypatch.setattr(codex_savings, "Accounting", failed_accounting)
    collector = codex_savings.Collector(events.controls, events.config, lambda _: None)
    try:
        wait_until(
            lambda: (
                json.loads(codex_savings.footer_path(events.controls).read_text())["savings"]
                is None
            )
        )
    finally:
        stop_collector(collector)


def test_footer_write_failure_recovers_without_losing_valid_usage(events, monkeypatch):
    events.spawn()
    events.child_turn()
    before = events.display()["savings"]
    monkeypatch.setattr(codex_savings, "Accounting", lambda *_: events.account)
    real_write = codex_savings.atomic_write_json
    failed, hidden = threading.Event(), threading.Event()

    def fail_footer(path, document, **kwargs):
        if path == codex_savings.footer_path(events.controls) and not failed.is_set():
            failed.set()
            raise OSError("temporary footer write failure")
        result = real_write(path, document, **kwargs)
        if document.get("savings") is None:
            hidden.set()
        return result

    monkeypatch.setattr(codex_savings, "atomic_write_json", fail_footer)
    collector = codex_savings.Collector(events.controls, events.config, lambda _: None)
    try:
        assert hidden.wait(3)
        wait_until(
            lambda: (
                json.loads(codex_savings.footer_path(events.controls).read_text())["savings"]
                == before
            )
        )
    finally:
        stop_collector(collector)


@pytest.mark.parametrize("events", ["v2"], indirect=True)
def test_usage_report_failure_preserves_footer_and_later_reports(events, monkeypatch):
    events.spawn()
    events.child_turn()
    before = events.display()["savings"]
    assert before
    monkeypatch.setattr(codex_savings, "Accounting", lambda *_: events.account)
    original_report = events.account.usage_report

    def failed_report(*_):
        raise ValueError("report unavailable")

    monkeypatch.setattr(events.account, "usage_report", failed_report)
    collector = codex_savings.Collector(events.controls, events.config, lambda _: None)
    try:
        assert collector.usage_report("root", "usage") == codex_savings.USAGE_UNAVAILABLE
        assert (
            json.loads(codex_savings.footer_path(events.controls).read_text())["savings"] == before
        )
        monkeypatch.setattr(events.account, "usage_report", original_report)
        collector.submit(
            "engine",
            {"method": "turn/started", "params": {"threadId": "root", "turn": {"id": "usage"}}},
        )
        report = collector.usage_report("root", "usage")
        assert "Est. saved: $9.90 (90%)" in report
    finally:
        stop_collector(collector)


def test_queue_overflow_does_not_poison_a_fresh_session(events, monkeypatch):
    events.spawn()
    events.child_turn()
    assert events.display()["savings"]
    monkeypatch.setattr(codex_savings, "Accounting", lambda *_: events.account)
    real_engine = events.account.engine
    entered, release = threading.Event(), threading.Event()

    def blocked_engine(*args):
        entered.set()
        assert release.wait(3)
        return real_engine(*args)

    monkeypatch.setattr(events.account, "engine", blocked_engine)
    collector = codex_savings.Collector(events.controls, events.config, lambda _: None)
    footer = codex_savings.footer_path(events.controls)
    try:
        collector.submit("engine", {})
        assert entered.wait(3)
        for _ in range(1100):
            collector.submit("engine", {})
        release.set()
        wait_until(lambda: json.loads(footer.read_text())["savings"] is None)
        codex_savings.record_spawn(
            {"session_id": "fresh", "tool_use_id": "fresh-call"},
            {"hookSpecificOutput": {"updatedInput": {"model": CHEAP}}},
            {SESSION_ENV_VAR: str(events.controls)},
        )
        collector.submit("tui", {"id": "fresh", "method": "thread/start", "params": {}})
        for message in (
            {"id": "fresh", "result": {"model": MAIN, "thread": {"id": "fresh"}}},
            {
                "method": "thread/started",
                "params": {
                    "thread": {"id": "fresh-child", "parentThreadId": "fresh", "model": CHEAP}
                },
            },
            {
                "method": "item/completed",
                "params": {
                    "threadId": "fresh",
                    "item": {
                        "type": "subAgentActivity",
                        "kind": "started",
                        "id": "fresh-call",
                        "agentThreadId": "fresh-child",
                        "model": CHEAP,
                    },
                },
            },
            {"method": "turn/started", "params": {"threadId": "fresh-child", "turn": {"id": "t"}}},
            {
                "method": "rawResponse/completed",
                "params": {
                    "threadId": "fresh-child",
                    "turnId": "t",
                    "responseId": "r",
                    "usage": USAGE,
                },
            },
            {
                "method": "turn/completed",
                "params": {"threadId": "fresh-child", "turn": {"id": "t", "status": "completed"}},
            },
        ):
            collector.submit("engine", message)
        wait_until(
            lambda: (
                (snapshot := json.loads(footer.read_text())).get("thread_id") == "fresh"
                and snapshot["savings"]
                == {
                    "saved": True,
                    "amount": "$9.90",
                    "percent": "90%",
                }
            )
        )
    finally:
        release.set()
        stop_collector(collector)
