"""Incremental-whitelist Mock Unity Gateway + endpoint classifier for unity-gateway CI.

Every HTTP request to Databricks / Unity Gateway is classified into a named
endpoint group. Groups in the active whitelist (`UG_MOCK_WHITELIST` or
`DEFAULT_WHITELIST`) are served locally by deterministic mock handlers; all
other groups are transparently forwarded upstream (unless `UG_MOCK_STRICT=1`)
and recorded in `network-calls.jsonl` so we can whitelist and mock every
endpoint incrementally.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from typing import Any
from urllib.parse import parse_qs, urlsplit

from scripts.mock_llm.engine import MockLlmEngine, MockResponse, classify_inference_endpoint
from scripts.mock_llm.offline_catalog import OfflineCatalog, _json_resp
from scripts.mock_llm.snapshots import SNAPSHOT_WHITELIST_GROUPS, SnapshotStore

# Wave 2 default whitelist: deterministic Unity Gateway endpoints + snapshot-cached
# read-only Unity Catalog / model-catalog / config endpoints.
DEFAULT_WHITELIST: frozenset[str] = frozenset(
    {
        "llm_inference",
        "smart_routing_validate",
        "smart_routing_select",
        "endpoint_rates",
        "external_provider_models",
        "skills_usage",
        "otel_metrics",
        "tokens_oidc",
        *SNAPSHOT_WHITELIST_GROUPS,
    }
)

# Full offline whitelist: serves 100% of Unity Gateway, Unity Catalog, MCP, OTel, SCIM, and token APIs locally.
OFFLINE_WHITELIST: frozenset[str] = frozenset(
    {
        *DEFAULT_WHITELIST,
        "mcp_runtime",
        "otel_traces",
        "scim_me",
        "tokens_api",
        "budgets",
        "recommend_model",
        "tracing_config",
        "uc_catalogs_permissions",
        "serving_foundation_models",
        "copilot_relay_meta",
    }
)

ALL_ENDPOINT_GROUPS: frozenset[str] = frozenset(
    {
        "llm_inference",
        "smart_routing_validate",
        "smart_routing_select",
        "anthropic_models",
        "codex_models",
        "coding_agent_configs",
        "recommend_model",
        "endpoint_rates",
        "external_provider_models",
        "budgets",
        "uc_model_services",
        "uc_model_provider_services",
        "uc_mcp_services",
        "uc_skills",
        "skills_usage",
        "uc_catalogs_permissions",
        "mcp_runtime",
        "otel_traces",
        "otel_metrics",
        "tracing_config",
        "sql_warehouse",
        "scim_me",
        "serving_foundation_models",
        "databricks_apps",
        "copilot_relay_meta",
        "tokens_oidc",
        "unclassified",
    }
)


def classify_endpoint(method: str, path: str) -> str:
    """Classify a Databricks / Unity Gateway HTTP request into a named endpoint group."""
    if classify_inference_endpoint(method, path) is not None:
        return "llm_inference"

    m = method.upper()
    base = urlsplit(path).path.rstrip("/")

    if base == "/ai-gateway/routing/v1/routes:validate":
        return "smart_routing_validate"
    if base == "/ai-gateway/routing/v1/routes:select":
        return "smart_routing_select"
    if base == "/ai-gateway/anthropic/v1/models":
        return "anthropic_models"
    if base == "/ai-gateway/codex/v1/models":
        return "codex_models"
    if base == "/api/ai-gateway/v2/coding-agent-configs:recommendModel":
        return "recommend_model"
    if base.startswith("/api/ai-gateway/v2/coding-agent-configs"):
        return "coding_agent_configs"
    if base == "/api/ai-gateway/v2/endpoint-rates:batchGet":
        return "endpoint_rates"
    if base == "/api/ai-gateway/v2/external-provider-models":
        return "external_provider_models"
    if base in (
        "/api/ai-gateway/v2/workspace-metrics/budgets",
        "/api/ai-gateway/v2/budget-spend-statuses",
        "/api/ai-gateway/v2/usage-analytics-dashboard",
    ):
        return "budgets"
    if base.startswith("/api/2.1/unity-catalog/model-provider-services"):
        return "uc_model_provider_services"
    if base.startswith("/api/2.1/unity-catalog/model-services"):
        return "uc_model_services"
    if base.startswith("/api/2.1/unity-catalog/mcp-services"):
        return "uc_mcp_services"
    if base == "/ai-gateway/skills:reportSkillUsage":
        return "skills_usage"
    if (
        base.startswith("/api/2.1/unity-catalog/skills")
        or base.startswith("/api/2.0/fs/directories")
        or base.startswith("/api/2.0/fs/files")
        or base.startswith("/ai-gateway/skills")
    ):
        return "uc_skills"
    if (
        base.startswith("/api/2.1/unity-catalog/catalogs")
        or base.startswith("/api/2.1/unity-catalog/schemas")
        or base.startswith("/api/2.1/unity-catalog/effective-permissions")
    ):
        return "uc_catalogs_permissions"
    if base.startswith("/ai-gateway/mcp-services/"):
        return "mcp_runtime"
    if base == "/api/2.0/ai-gateway/ug-cli/otel/v1/metrics":
        return "otel_metrics"
    if base.startswith("/ai-gateway/otel") or base == "/api/2.0/otel":
        return "otel_traces"
    if base.startswith("/api/ai-gateway/v2/tracing-config"):
        return "tracing_config"
    if base.startswith("/api/2.0/sql/warehouses") or base.startswith("/api/2.0/sql/statements"):
        return "sql_warehouse"
    if base == "/api/2.0/preview/scim/v2/Me":
        return "scim_me"
    if base == "/api/2.0/serving-endpoints:foundation-models":
        return "serving_foundation_models"
    if base.startswith("/api/2.0/apps"):
        return "databricks_apps"
    if base.startswith("/ai-gateway/github-copilot") or base == "/ai-gateway/v1/models":
        return "copilot_relay_meta"
    if (
        base.startswith("/oidc/")
        or base in ("/api/2.0/token/create", "/api/2.0/token/delete")
        or (m == "POST" and base.endswith("/token"))
    ):
        return "tokens_oidc"
    return "unclassified"


def normalize_path_for_report(path: str) -> str:
    """Normalize dynamic IDs in paths so network call reports group cleanly."""
    base = urlsplit(path).path.rstrip("/") or "/"
    base = re.sub(
        r"/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
        "/{uuid}",
        base,
        flags=re.IGNORECASE,
    )
    base = re.sub(r"/statements/[^/]+$", "/statements/{id}", base)
    base = re.sub(r"/workspace/\d+$", "/workspace/{org_id}", base)
    base = re.sub(r"/models/[^/:]+(:[A-Za-z]+)$", r"/models/{model}\1", base)
    return base


def active_whitelist() -> set[str]:
    """Return the set of endpoint groups currently enabled for local mocking."""
    raw = os.environ.get("UG_MOCK_WHITELIST", "").strip()
    if not raw:
        return set(DEFAULT_WHITELIST)
    if raw.lower() == "all":
        return set(ALL_ENDPOINT_GROUPS)
    if raw.lower() == "none":
        return set()
    return {item.strip() for item in raw.split(",") if item.strip()}


def _json_response(
    payload: Any,
    *,
    status_code: int = 200,
    extra_headers: list[tuple[str, str]] | None = None,
    summary: dict[str, Any] | None = None,
) -> MockResponse:
    body = json.dumps(payload).encode("utf-8")
    headers = [("Content-Type", "application/json"), *(extra_headers or [])]
    return MockResponse(
        status_code=status_code,
        headers=headers,
        body=body,
        summary=summary or {},
    )


def _safe_json(body: bytes) -> dict[str, Any]:
    if not body:
        return {}
    try:
        parsed = json.loads(body.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}


_BARE_FAMILY_ALIASES = frozenset({"haiku", "sonnet", "opus", "fable", "default"})


def _choose_route_model(route_options: list[dict[str, Any]]) -> str:
    """Pick a deterministic model from the offered route_options (preferring full IDs over bare aliases)."""
    models = [
        str(opt["model"])
        for opt in route_options
        if isinstance(opt, dict) and isinstance(opt.get("model"), str) and opt["model"]
    ]
    if not models:
        return "system.ai.claude-haiku-4-5"
    full_models = [m for m in models if m.lower() not in _BARE_FAMILY_ALIASES]
    candidates = full_models or models
    for preferred in ("haiku", "luna", "flash", "mini", "sonnet"):
        for model in candidates:
            if preferred in model.lower():
                return model
    return candidates[0]


class MockGateway:
    """Dispatches whitelisted Unity Gateway & LLM endpoints to deterministic mock handlers."""

    def __init__(
        self,
        *,
        whitelist: set[str] | None = None,
        snapshots: SnapshotStore | None = None,
        catalog: OfflineCatalog | None = None,
        offline: bool | None = None,
    ) -> None:
        self.llm_engine = MockLlmEngine()
        self._explicit_whitelist = whitelist
        self.snapshots = snapshots
        self.catalog = catalog if catalog is not None else OfflineCatalog()
        self.offline = (
            offline if offline is not None else os.environ.get("UG_MOCK_OFFLINE", "").strip() == "1"
        )

    @property
    def whitelist(self) -> set[str]:
        if self._explicit_whitelist is not None:
            return self._explicit_whitelist
        if self.offline:
            return set(OFFLINE_WHITELIST)
        return active_whitelist()

    def handle(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
        *,
        upstream_host: str = "",
    ) -> tuple[str, MockResponse | None]:
        """Return `(endpoint_group, MockResponse | None)`.

        Returns `None` as the response when the endpoint group is not whitelisted
        (or has no mock handler / snapshot hit yet), signalling the caller to forward upstream.
        """
        group = classify_endpoint(method, path)
        if group not in self.whitelist:
            return group, None

        if group == "llm_inference":
            if self.offline and self.catalog.is_token_revoked(headers):
                return group, _json_response(
                    {"error_code": 401, "message": "Invalid access token."},
                    status_code=401,
                    summary={"rule": "offline_pat_revoked"},
                )
            protocol = classify_inference_endpoint(method, path)
            assert protocol is not None
            return group, self.llm_engine.handle(protocol, path, headers, body)

        if group in SNAPSHOT_WHITELIST_GROUPS and self.snapshots is not None:
            cached = self.snapshots.get(upstream_host, method, path, headers)
            if cached is not None:
                return group, cached
            if not self.offline:
                return group, None

        if self.offline:
            offline_resp = self._handle_offline_group(
                group, method, path, headers, body, upstream_host
            )
            if offline_resp is not None:
                return group, offline_resp

        handler = getattr(self, f"_mock_{group}", None)
        if handler is None:
            return group, None
        return group, handler(method, path, headers, body)

    def _handle_offline_group(
        self,
        group: str,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
        upstream_host: str,
    ) -> MockResponse | None:
        if group not in (
            "tokens_oidc",
            "otel_traces",
            "otel_metrics",
        ) and self.catalog.is_token_revoked(headers):
            return _json_resp(
                {"error_code": "INVALID_PARAMETER_VALUE", "message": "Invalid access token."},
                status_code=401,
                summary={"rule": "offline_token_rejected"},
            )
        if group == "uc_model_services":
            return self.catalog.handle_uc_model_services(method, path)
        if group == "anthropic_models":
            return self.catalog.handle_anthropic_models(headers)
        if group == "codex_models":
            return self.catalog.handle_codex_models(headers)
        if group == "uc_model_provider_services":
            return self.catalog.handle_uc_model_provider_services(method, path)
        if group == "coding_agent_configs":
            return self.catalog.handle_coding_agent_configs(method, path, body, upstream_host)
        if group == "uc_mcp_services":
            return self.catalog.handle_uc_mcp_services(path)
        if group == "uc_skills":
            if method.upper() in ("POST", "DELETE") and urlsplit(path).path.rstrip("/").endswith(
                "/ai-gateway/skills"
            ):
                return self.catalog.handle_mcp_runtime(method, path, body)
            return self.catalog.handle_uc_skills(path)
        if group == "mcp_runtime":
            return self.catalog.handle_mcp_runtime(method, path, body)
        if group in ("otel_traces", "otel_metrics"):
            return self.catalog.handle_otel(path, body)
        if group == "scim_me":
            return self.catalog.handle_scim_me(headers)
        if group == "tokens_api":
            return self.catalog.handle_tokens_api(method, path, body)
        if group == "tokens_oidc":
            low_p = urlsplit(path).path.lower()
            if "/api/2.0/token/" in low_p:
                return self.catalog.handle_tokens_api(method, path, body)
            if "/oidc/v1/token" in low_p:
                return self.catalog.handle_oidc_token(body)
            if low_p.rstrip("/") == "/oidc/.well-known/oauth-authorization-server":
                host = upstream_host or headers.get("host", "localhost")
                origin = f"https://{host}"
                return _json_resp(
                    {
                        "issuer": f"{origin}/oidc",
                        "authorization_endpoint": f"{origin}/oidc/v1/authorize",
                        "token_endpoint": f"{origin}/oidc/v1/token",
                        "client_id_metadata_document_supported": True,
                        "token_endpoint_auth_methods_supported": [
                            "none",
                            "client_secret_basic",
                            "client_secret_post",
                        ],
                    },
                    summary={"rule": "offline_oidc_well_known"},
                )
        if group == "budgets":
            return _json_resp(
                {"budgets": [], "budget_spend_statuses": []},
                summary={"rule": "offline_budgets"},
            )
        if group == "recommend_model":
            return _json_resp(
                {"recommended_model": "system.ai.claude-sonnet-5-5"},
                summary={"rule": "offline_recommend_model"},
            )
        if group == "tracing_config":
            return _json_resp({"enabled": False}, summary={"rule": "offline_tracing_config"})
        if group == "uc_catalogs_permissions":
            return _json_resp(
                {"catalogs": [], "schemas": [], "privilege_assignments": []},
                summary={"rule": "offline_uc_catalogs"},
            )
        if group == "serving_foundation_models":
            return _json_resp({"endpoints": []}, summary={"rule": "offline_serving_fm"})
        if group == "copilot_relay_meta":
            return _json_resp({"data": []}, summary={"rule": "offline_copilot_relay_meta"})
        return None

    # ------------------------------------------------------------------
    # Wave 1 handlers (enabled by default in DEFAULT_WHITELIST)
    # ------------------------------------------------------------------

    def _mock_smart_routing_validate(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> MockResponse:
        req = _safe_json(body)
        options = req.get("route_options")
        route_options = options if isinstance(options, list) else []
        return _json_response(
            {
                "is_supported": True,
                "eligible_route_options": route_options,
                "ineligible_route_options": [],
                "available_route_options": route_options,
            },
            extra_headers=[("X-Request-Id", f"mock-val-{uuid.uuid4().hex[:12]}")],
            summary={"rule": "mock_routes_validate", "option_count": len(route_options)},
        )

    def _mock_smart_routing_select(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> MockResponse:
        req = _safe_json(body)
        options = req.get("route_options")
        route_options = options if isinstance(options, list) else []
        chosen = _choose_route_model(route_options)
        chosen_opt = next(
            (opt for opt in route_options if isinstance(opt, dict) and opt.get("model") == chosen),
            {"model": chosen},
        )
        return _json_response(
            {
                "route_selection": [
                    {
                        "route_option": chosen_opt,
                        "params": {
                            "routing_explanation": {
                                "reason": "Selected deterministically by mock Unity Gateway",
                            }
                        },
                    }
                ],
                "rationale": f"Selected {chosen} via mock router",
            },
            extra_headers=[("X-Request-Id", f"mock-sel-{uuid.uuid4().hex[:12]}")],
            summary={
                "rule": "mock_routes_select",
                "selected_model": chosen,
                "option_count": len(route_options),
            },
        )

    def _mock_endpoint_rates(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> MockResponse:
        qs = parse_qs(urlsplit(path).query)
        services = qs.get("databricks_hosted_model_services") or []
        rates = []
        for svc in services:
            lower = svc.lower()
            if any(tag in lower for tag in ("opus", "fable")):
                in_r, out_r, c5_r, c1h_r, cr_r = "15.0", "75.0", "18.75", "30.0", "1.5"
            elif any(tag in lower for tag in ("sol", "astra")):
                in_r, out_r, c5_r, c1h_r, cr_r = "10.0", "40.0", "12.5", "20.0", "1.0"
            elif any(tag in lower for tag in ("sonnet", "terra")):
                in_r, out_r, c5_r, c1h_r, cr_r = "3.0", "15.0", "3.75", "6.0", "0.3"
            else:
                in_r, out_r, c5_r, c1h_r, cr_r = "1.0", "5.0", "1.25", "2.0", "0.1"
            rates.append(
                {
                    "model_service": svc,
                    "costs": [
                        {
                            "unit": "USD",
                            "token_costs": [
                                {"token_type": "TOKEN_TYPE_INPUT", "cost": in_r},
                                {"token_type": "TOKEN_TYPE_OUTPUT", "cost": out_r},
                                {"token_type": "TOKEN_TYPE_CACHE_CREATION", "cost": c5_r},
                                {"token_type": "TOKEN_TYPE_CACHE_CREATION_1H", "cost": c1h_r},
                                {"token_type": "TOKEN_TYPE_CACHE_READ", "cost": cr_r},
                            ],
                        }
                    ],
                }
            )
        return _json_response(
            {"model_service_rates": rates},
            summary={"rule": "mock_endpoint_rates", "count": len(rates)},
        )

    def _mock_external_provider_models(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> MockResponse:
        models = [
            {
                "model_name": "claude-opus-5-5",
                "base_pricing": {
                    "input_cost_per_million_tokens": "15.0",
                    "output_cost_per_million_tokens": "75.0",
                },
            },
            {
                "model_name": "claude-sonnet-4-6",
                "base_pricing": {
                    "input_cost_per_million_tokens": "3.0",
                    "output_cost_per_million_tokens": "15.0",
                },
            },
            {
                "model_name": "claude-haiku-4-5",
                "base_pricing": {
                    "input_cost_per_million_tokens": "1.0",
                    "output_cost_per_million_tokens": "5.0",
                },
            },
            {
                "model_name": "gpt-6-sol",
                "base_pricing": {
                    "input_cost_per_million_tokens": "10.0",
                    "output_cost_per_million_tokens": "40.0",
                },
            },
            {
                "model_name": "gpt-6-luna",
                "base_pricing": {
                    "input_cost_per_million_tokens": "1.5",
                    "output_cost_per_million_tokens": "6.0",
                },
            },
        ]
        return _json_response(
            {"models": models},
            summary={"rule": "mock_external_provider_models", "count": len(models)},
        )

    def _mock_skills_usage(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> MockResponse:
        return _json_response({}, summary={"rule": "mock_skills_usage"})

    def _mock_otel_metrics(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> MockResponse:
        return _json_response({}, summary={"rule": "mock_otel_metrics"})

    # ------------------------------------------------------------------
    # Wave 2 opt-in handlers (activated incrementally via UG_MOCK_WHITELIST)
    # ------------------------------------------------------------------

    def _mock_scim_me(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> MockResponse:
        return _json_response(
            {
                "userName": "ci-mock-user@example.com",
                "emails": [{"value": "ci-mock-user@example.com"}],
                "groups": [{"display": "admins"}],
            },
            extra_headers=[("x-databricks-org-id", "1234567890123456")],
            summary={"rule": "mock_scim_me"},
        )

    def _mock_otel_traces(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> MockResponse:
        return _json_response({}, summary={"rule": "mock_otel_traces"})

    def _mock_serving_foundation_models(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> MockResponse:
        return _json_response(
            {"endpoints": []},
            summary={"rule": "mock_serving_foundation_models"},
        )

    def _mock_databricks_apps(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> MockResponse:
        return _json_response({"apps": []}, summary={"rule": "mock_databricks_apps"})

    def _mock_tokens_oidc(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> MockResponse | None:
        base = urlsplit(path).path.rstrip("/")
        if base == "/oidc/.well-known/oauth-authorization-server":
            return _json_response(
                {
                    "client_id_metadata_document_supported": True,
                    "token_endpoint_auth_methods_supported": ["none", "client_secret_basic"],
                },
                summary={"rule": "mock_oidc_well_known"},
            )
        if base == "/oidc/v1/token":
            text = body.decode("utf-8", errors="replace")
            if "ug-probe-invalid-code" in text:
                return _json_response(
                    {
                        "error": "invalid_request",
                        "error_description": "Invalid authorization code",
                    },
                    status_code=400,
                    summary={"rule": "mock_oidc_cimd_probe"},
                )
            # Let real client_credentials M2M token minting pass through when not offline.
            return None
        return None
