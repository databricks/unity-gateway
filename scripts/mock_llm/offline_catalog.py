"""100% Offline Unity Catalog, AI Gateway, OAuth/PAT, OTel, and MCP runtime store.

Provides deterministic, OSS-safe (zero PII / zero real workspace secrets) local
implementations of every Unity Gateway & Databricks endpoint exercised by CI:
- Unity Catalog model services & model provider services
- Anthropic `/v1/models` & Codex `/v1/models` catalogs
- Per-workspace in-memory `CodingAgentConfig` CRUD (GET/POST/PATCH/DELETE)
- Unity Catalog MCP services & skills catalog + zip download
- Local JSON-RPC 2.0 Streamable HTTP MCP server (`/ai-gateway/mcp-services/*`, `/ai-gateway/skills/`)
- Local SCIM Me, PAT create/delete/revocation, and OIDC M2M JWT minting
- Local OTel trace & metric ingestion
"""

from __future__ import annotations

import base64
import io
import json
import threading
import time
import uuid
import zipfile
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from scripts.mock_llm.wire import MockResponse


def _json_resp(
    data: Any,
    *,
    status_code: int = 200,
    headers: list[tuple[str, str]] | None = None,
    summary: dict[str, Any] | None = None,
) -> MockResponse:
    hdrs = [("Content-Type", "application/json")]
    if headers:
        hdrs.extend(headers)
    return MockResponse(
        status_code=status_code,
        headers=hdrs,
        body=json.dumps(data, separators=(",", ":")).encode("utf-8"),
        summary=summary or {},
    )


def _mint_mock_jwt(sub: str = "ug-mock-sp") -> str:
    now = int(time.time())
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=")
    pl = base64.urlsafe_b64encode(
        json.dumps({"sub": sub, "iat": now, "exp": now + 3600, "iss": "ug-mock-oidc"}).encode()
    ).rstrip(b"=")
    sig = base64.urlsafe_b64encode(b"mock-signature").rstrip(b"=")
    return f"{hdr.decode()}.{pl.decode()}.{sig.decode()}"


# Standard system.ai hosted model services (OSS-safe synthetic catalog).
_DEFAULT_SYSTEM_AI_MODELS: list[dict[str, Any]] = [
    {
        "name": "model-services/system.ai.claude-opus-5-5",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_ANTHROPIC"],
        "config": {"context_window": 1000000, "display_name": "Claude Opus 5.5"},
    },
    {
        "name": "model-services/system.ai.claude-sonnet-5-5",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_ANTHROPIC"],
        "config": {"context_window": 1000000, "display_name": "Claude Sonnet 5.5"},
    },
    {
        "name": "model-services/system.ai.claude-haiku-5-5",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_ANTHROPIC"],
        "config": {"context_window": 200000, "display_name": "Claude Haiku 5.5"},
    },
    {
        "name": "model-services/system.ai.claude-haiku-4-5",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_ANTHROPIC"],
        "config": {"context_window": 200000, "display_name": "Claude Haiku 4.5"},
    },
    {
        "name": "model-services/system.ai.claude-fable-5-2-pre-efs-zdr",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_ANTHROPIC"],
        "config": {"context_window": 1000000, "display_name": "Claude Fable 5.2"},
    },
    {
        "name": "model-services/system.ai.gpt-6-1-sol",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_CODEX"],
        "config": {"context_window": 400000, "display_name": "GPT 6.1 Sol"},
    },
    {
        "name": "model-services/system.ai.gpt-6-sol",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_CODEX"],
        "config": {"context_window": 400000, "display_name": "GPT 6 Sol"},
    },
    {
        "name": "model-services/system.ai.gpt-6-luna",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_CODEX"],
        "config": {"context_window": 400000, "display_name": "GPT 6 Luna"},
    },
    {
        "name": "model-services/system.ai.gpt-5-6-sol",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_CODEX"],
        "config": {"context_window": 400000, "display_name": "GPT 5.6 Sol"},
    },
    {
        "name": "model-services/system.ai.gpt-5-6-luna",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_CODEX"],
        "config": {"context_window": 400000, "display_name": "GPT 5.6 Luna"},
    },
    {
        "name": "model-services/system.ai.gpt-5-6-terra",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_CODEX"],
        "config": {"context_window": 400000, "display_name": "GPT 5.6 Terra"},
    },
    {
        "name": "model-services/system.ai.gpt-oss-120b",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING"],
        "config": {"context_window": 128000, "display_name": "GPT OSS 120B"},
    },
    {
        "name": "model-services/system.ai.deepseek-v4-pro",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING"],
        "config": {"context_window": 128000, "display_name": "DeepSeek V4 Pro"},
    },
    {
        "name": "model-services/system.ai.gemini-3-8-flash",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_GEMINI"],
        "config": {"context_window": 1000000, "display_name": "Gemini 3.8 Flash"},
    },
    {
        "name": "model-services/system.ai.gemini-3-1-pro",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_GEMINI"],
        "config": {"context_window": 1000000, "display_name": "Gemini 3.1 Pro"},
    },
    {
        "name": "model-services/system.ai.gemini-3-flash",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_GEMINI"],
        "config": {"context_window": 1000000, "display_name": "Gemini 3 Flash"},
    },
]

_DEFAULT_CUSTOM_MODEL_SERVICES: dict[str, dict[str, Any]] = {
    "main.ucode.ci_e2e_claude": {
        "name": "model-services/main.ucode.ci_e2e_claude",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_ANTHROPIC"],
        "config": {"context_window": 200000, "display_name": "CI E2E Claude"},
    },
    "main.ucode.ci_e2e_codex": {
        "name": "model-services/main.ucode.ci_e2e_codex",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_CODEX"],
        "config": {"context_window": 400000, "display_name": "CI E2E Codex"},
    },
    "ug_e2e.models.claude_sonnet": {
        "name": "model-services/ug_e2e.models.claude_sonnet",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_ANTHROPIC"],
        "config": {"context_window": 200000},
    },
    "ug_e2e.models.claude_haiku": {
        "name": "model-services/ug_e2e.models.claude_haiku",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_ANTHROPIC"],
        "config": {"context_window": 200000},
    },
    "ug_e2e.models.gpt_luna": {
        "name": "model-services/ug_e2e.models.gpt_luna",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_CODEX"],
        "config": {"context_window": 400000},
    },
    "ug_e2e.models.codex_primary": {
        "name": "model-services/ug_e2e.models.codex_primary",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_CODEX"],
        "config": {"context_window": 400000},
    },
    "ug_e2e.models.kimi": {
        "name": "model-services/ug_e2e.models.kimi",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING"],
        "config": {"context_window": 128000},
    },
    "ug_e2e.other_models.claude_decoy": {
        "name": "model-services/ug_e2e.other_models.claude_decoy",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_ANTHROPIC"],
        "config": {"context_window": 200000},
    },
    "ug_e2e.other_models.codex_decoy": {
        "name": "model-services/ug_e2e.other_models.codex_decoy",
        "capabilities": ["CAPABILITY_CHAT", "CAPABILITY_TOOL_CALLING", "CAPABILITY_CODEX"],
        "config": {"context_window": 400000},
    },
}

_DEFAULT_MPS_SERVICES: dict[str, dict[str, Any]] = {
    "ug_e2e.providers.bedrock_runtime": {
        "name": "model-provider-services/ug_e2e.providers.bedrock_runtime",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_ANTHROPIC",
            "supported_apis": ["anthropic/v1/messages"],
            "allow_all_targets": False,
            "targets": [
                {"model": "us.anthropic.claude-haiku-5-5"},
                {"model": "us.anthropic.claude-sonnet-5-5"},
            ],
        },
    },
    "ug_e2e.providers.openai": {
        "name": "model-provider-services/ug_e2e.providers.openai",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI",
            "supported_apis": ["openai/v1/responses", "openai/v1/chat/completions"],
            "allow_all_targets": False,
            "targets": [{"model": "gpt-5.6-sol"}, {"model": "gpt-5.6-luna"}],
        },
    },
    "main.ucode.ci_e2e_anthropic_relay_mps": {
        "name": "model-provider-services/main.ucode.ci_e2e_anthropic_relay_mps",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_ANTHROPIC",
            "supported_apis": ["anthropic/v1/messages"],
            "allow_all_targets": True,
            "targets": [{"model": "claude-haiku-5-5"}, {"model": "claude-sonnet-5-5"}],
        },
    },
    "main.ucode.ci_bedrock_runtime_svc_cred_all_models": {
        "name": "model-provider-services/main.ucode.ci_bedrock_runtime_svc_cred_all_models",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_ANTHROPIC",
            "supported_apis": ["anthropic/v1/messages"],
            "allow_all_targets": True,
            "targets": [
                {"model": "us.anthropic.claude-haiku-5-5"},
                {"model": "us.anthropic.claude-sonnet-5-5"},
            ],
        },
    },
    "main.ucode.ci_bedrock_mantle_svc_cred_gpt": {
        "name": "model-provider-services/main.ucode.ci_bedrock_mantle_svc_cred_gpt",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI",
            "supported_apis": ["openai/v1/chat/completions", "openai/v1/responses"],
            "allow_all_targets": False,
            "targets": [{"model": "openai.gpt-oss-120b"}],
        },
    },
    "main.ucode.ci_openai_mps": {
        "name": "model-provider-services/main.ucode.ci_openai_mps",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI",
            "supported_apis": ["openai/v1/responses", "openai/v1/chat/completions"],
            "allow_all_targets": True,
            "targets": [{"model": "gpt-5.6-sol"}, {"model": "gpt-5.6-luna"}],
        },
    },
    "main.ucode.ci_azure_openai_mps": {
        "name": "model-provider-services/main.ucode.ci_azure_openai_mps",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI",
            "supported_apis": ["openai/v1/responses", "openai/v1/chat/completions"],
            "allow_all_targets": True,
            "targets": [{"model": "gpt-5.6-sol"}],
        },
    },
    "main.ucode.ci_custom_azure_openai_mps": {
        "name": "model-provider-services/main.ucode.ci_custom_azure_openai_mps",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI",
            "supported_apis": ["openai/v1/chat/completions"],
            "allow_all_targets": True,
            "targets": [{"model": "gpt-5.6-sol"}],
        },
    },
    "main.ucode.ci_foundry_mps": {
        "name": "model-provider-services/main.ucode.ci_foundry_mps",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI",
            "supported_apis": ["openai/v1/chat/completions"],
            "allow_all_targets": True,
            "targets": [{"model": "gpt-5.6-sol"}],
        },
    },
    "main.ucode.dont_delete_ci_company_anthropic_mps": {
        "name": "model-provider-services/main.ucode.dont_delete_ci_company_anthropic_mps",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_ANTHROPIC",
            "supported_apis": ["anthropic/v1/messages"],
            "allow_all_targets": True,
            "targets": [{"model": "claude-haiku-5-5"}, {"model": "claude-sonnet-5-5"}],
        },
    },
    "main.ucode.ci_e2e_anthropic_nonrelay_mps": {
        "name": "model-provider-services/main.ucode.ci_e2e_anthropic_nonrelay_mps",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_ANTHROPIC",
            "supported_apis": ["anthropic/v1/messages"],
            "allow_all_targets": True,
            "targets": [{"model": "claude-haiku-5-5"}, {"model": "claude-sonnet-5-5"}],
        },
    },
    "main.ucode.ci_e2e_openai_relay_mps": {
        "name": "model-provider-services/main.ucode.ci_e2e_openai_relay_mps",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI",
            "supported_apis": ["openai/v1/responses"],
            "allow_all_targets": True,
            "targets": [{"model": "gpt-5.6-sol"}, {"model": "gpt-5.6-luna"}],
        },
    },
    "main.ucode.ci_bedrock_runtime_svc_cred_filtered_models": {
        "name": "model-provider-services/main.ucode.ci_bedrock_runtime_svc_cred_filtered_models",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_ANTHROPIC",
            "supported_apis": ["anthropic/v1/messages"],
            "allow_all_targets": False,
            "targets": [
                {"model": "us.anthropic.claude-haiku-5-5"},
                {"model": "us.anthropic.claude-sonnet-5-5"},
            ],
        },
    },
    "main.ucode.ci_bedrock_mantle_svc_cred_claude": {
        "name": "model-provider-services/main.ucode.ci_bedrock_mantle_svc_cred_claude",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_ANTHROPIC",
            "supported_apis": ["anthropic/v1/messages"],
            "allow_all_targets": True,
            "targets": [
                {"model": "anthropic.claude-haiku-5-5"},
                {"model": "anthropic.claude-sonnet-5-5"},
            ],
        },
    },
    "main.ucode.ci_foundry_claude_mps": {
        "name": "model-provider-services/main.ucode.ci_foundry_claude_mps",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_ANTHROPIC",
            "supported_apis": ["anthropic/v1/messages"],
            "allow_all_targets": True,
            "targets": [{"model": "claude-haiku-5-5"}, {"model": "claude-sonnet-5-5"}],
        },
    },
    "main.ucode.ci_custom_foundry_claude_mps": {
        "name": "model-provider-services/main.ucode.ci_custom_foundry_claude_mps",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_ANTHROPIC",
            "supported_apis": ["anthropic/v1/messages"],
            "allow_all_targets": True,
            "targets": [{"model": "claude-haiku-5-5"}, {"model": "claude-sonnet-5-5"}],
        },
    },
    "main.ucode.ci-gemini-mps": {
        "name": "model-provider-services/main.ucode.ci-gemini-mps",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_GEMINI",
            "supported_apis": ["gemini/v1beta/models"],
            "allow_all_targets": True,
            "targets": [{"model": "gemini-3-8-flash"}, {"model": "gemini-3-1-pro"}],
        },
    },
    "ug_e2e.providers.anthropic": {
        "name": "model-provider-services/ug_e2e.providers.anthropic",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_ANTHROPIC",
            "supported_apis": ["anthropic/v1/messages"],
            "allow_all_targets": False,
            "targets": [{"model": "claude-haiku-5-5"}, {"model": "claude-sonnet-5-5"}],
        },
    },
    "ug_e2e.providers.bedrock": {
        "name": "model-provider-services/ug_e2e.providers.bedrock",
        "config": {
            "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_ANTHROPIC",
            "supported_apis": ["anthropic/v1/messages"],
            "allow_all_targets": False,
            "targets": [
                {"model": "us.anthropic.claude-haiku-5-5"},
                {"model": "us.anthropic.claude-sonnet-5-5"},
            ],
        },
    },
}

_DEFAULT_MCP_SERVICES: dict[str, dict[str, Any]] = {
    "system.ai.web_search": {
        "name": "mcp-services/system.ai.web_search",
        "comment": "Databricks managed web search MCP service",
        "config": {"endpoint_path": "/ai-gateway/mcp-services/system.ai.web_search"},
    },
    "system.ai.sandbox": {
        "name": "mcp-services/system.ai.sandbox",
        "comment": "Databricks managed sandbox MCP service",
        "config": {"endpoint_path": "/ai-gateway/mcp-services/system.ai.sandbox"},
    },
    "ug_e2e.tools.fixture_reader": {
        "name": "mcp-services/ug_e2e.tools.fixture_reader",
        "comment": "Fixture reader MCP service",
        "config": {"endpoint_path": "/ai-gateway/mcp-services/ug_e2e.tools.fixture_reader"},
    },
    "ug_e2e.tools.fixture_metadata": {
        "name": "mcp-services/ug_e2e.tools.fixture_metadata",
        "comment": "Fixture metadata MCP service",
        "config": {"endpoint_path": "/ai-gateway/mcp-services/ug_e2e.tools.fixture_metadata"},
    },
}


def _build_skill_zip(skill_name: str, summary_token: str = "FIXTURE_SUMMARY_OK") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "SKILL.md",
            f"---\nname: {skill_name}\ndescription: Fixture summary skill\n---\n"
            "Read `reference/fixture-facts.md` and return its token.\n",
        )
        zf.writestr("reference/fixture-facts.md", f"{summary_token}\n")
    return buf.getvalue()


class OfflineCatalog:
    """In-memory, thread-safe offline backing store for Unity Gateway / Databricks APIs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._coding_agent_configs: dict[str, dict[str, Any]] = {}
            self._revoked_tokens: set[str] = set()
            self._issued_tokens: dict[str, str] = {}  # token_id -> token_value
            self._mcp_tool_overrides: dict[tuple[str, str], Any] = {}
            self._otel_traces: list[bytes] = []
            self._otel_metrics: list[bytes] = []

    # ------------------------------------------------------------------
    # Control-plane mutation helpers (used by MockLlmClient)
    # ------------------------------------------------------------------
    def set_coding_agent_config(self, workspace_host: str, config: dict[str, Any] | None) -> None:
        key = workspace_host.strip().lower()
        with self._lock:
            if config is None:
                self._coding_agent_configs.pop(key, None)
            else:
                cfg = dict(config)
                cfg.setdefault("name", f"coding-agent-configs/mock-{uuid.uuid4().hex[:12]}")
                self._coding_agent_configs[key] = cfg

    def set_mcp_tool_response(self, server_name: str, tool_name: str, response: Any) -> None:
        with self._lock:
            self._mcp_tool_overrides[(server_name.strip(), tool_name.strip())] = response

    def revoke_token(self, token: str) -> None:
        with self._lock:
            self._revoked_tokens.add(token.strip())

    def allow_token(self, token: str) -> None:
        with self._lock:
            self._revoked_tokens.discard(token.strip())

    def is_token_revoked(self, headers: dict[str, str]) -> bool:
        auth = headers.get("authorization", "")
        token = ""
        if auth.lower().startswith("bearer "):
            token = auth.split(None, 1)[1].strip()
        elif headers.get("x-databricks-ai-gateway-token"):
            token = headers["x-databricks-ai-gateway-token"].strip()
        elif headers.get("x-api-key"):
            token = headers["x-api-key"].strip()
        if not token:
            return False
        if "invalid" in token.lower():
            return True
        with self._lock:
            return token in self._revoked_tokens

    # ------------------------------------------------------------------
    # HTTP endpoint handlers
    # ------------------------------------------------------------------
    def handle_uc_model_services(self, method: str, path: str) -> MockResponse:
        parsed = urlsplit(path)
        prefix = "/api/2.1/unity-catalog/model-services"
        rest = parsed.path[len(prefix) :].strip("/")
        if not rest:
            qs = parse_qs(parsed.query)
            parent = (qs.get("parent") or [""])[0]
            schema_filter = parent.removeprefix("schemas/") if parent else ""
            all_items = list(_DEFAULT_SYSTEM_AI_MODELS) + list(
                _DEFAULT_CUSTOM_MODEL_SERVICES.values()
            )
            if schema_filter:
                items = [
                    m
                    for m in all_items
                    if m["name"].removeprefix("model-services/").startswith(f"{schema_filter}.")
                ]
            else:
                items = all_items
            return _json_resp(
                {"model_services": items},
                summary={"rule": "offline_uc_model_services_list", "count": len(items)},
            )
        fqn = unquote(rest)
        for m in _DEFAULT_SYSTEM_AI_MODELS:
            if m["name"].removeprefix("model-services/") == fqn:
                return _json_resp(m, summary={"rule": "offline_uc_model_service_get"})
        if fqn in _DEFAULT_CUSTOM_MODEL_SERVICES:
            return _json_resp(
                _DEFAULT_CUSTOM_MODEL_SERVICES[fqn],
                summary={"rule": "offline_uc_model_service_get"},
            )
        return _json_resp(
            {"error_code": "RESOURCE_DOES_NOT_EXIST", "message": f"Model service {fqn} not found."},
            status_code=404,
            summary={"rule": "offline_uc_model_service_404"},
        )

    def handle_anthropic_models(self, headers: dict[str, str] | None = None) -> MockResponse:
        mps_name = (headers or {}).get("databricks-model-provider-service", "").strip()
        if mps_name and mps_name in _DEFAULT_MPS_SERVICES:
            targets = _DEFAULT_MPS_SERVICES[mps_name]["config"].get("targets") or []
            data = [
                {
                    "id": str(t["model"]),
                    "type": "model",
                    "display_name": str(t["model"]),
                    "created_at": "2026-01-01T00:00:00Z",
                    "max_input_tokens": 200000,
                }
                for t in targets
                if isinstance(t, dict) and t.get("model")
            ]
        else:
            claude_entries = [m for m in _DEFAULT_SYSTEM_AI_MODELS if "claude" in m["name"]]
            data = [
                {
                    "id": m["name"].removeprefix("model-services/"),
                    "type": "model",
                    "display_name": m["config"].get(
                        "display_name", m["name"].removeprefix("model-services/system.ai.")
                    ),
                    "created_at": "2026-01-01T00:00:00Z",
                    "max_input_tokens": m["config"].get("context_window", 200000),
                }
                for m in claude_entries
            ]
        return _json_resp(
            {
                "data": data,
                "has_more": False,
                "first_id": data[0]["id"] if data else "",
                "last_id": data[-1]["id"] if data else "",
            },
            summary={"rule": "offline_anthropic_models", "count": len(data)},
        )

    def handle_codex_models(self, headers: dict[str, str] | None = None) -> MockResponse:
        mps_name = (headers or {}).get("databricks-model-provider-service", "").strip()
        if mps_name and mps_name in _DEFAULT_MPS_SERVICES:
            targets = _DEFAULT_MPS_SERVICES[mps_name]["config"].get("targets") or []
            slugs = [str(t["model"]) for t in targets if isinstance(t, dict) and t.get("model")]
        else:
            slugs = [
                m["name"].removeprefix("model-services/")
                for m in _DEFAULT_SYSTEM_AI_MODELS
                if "gpt-" in m["name"] and "oss" not in m["name"]
            ]
        entries = [
            {
                "slug": mid,
                "display_name": mid.removeprefix("system.ai."),
                "context_window": 400000,
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [
                    {"effort": "low", "description": "Fast"},
                    {"effort": "medium", "description": "Balanced"},
                    {"effort": "high", "description": "Deep"},
                ],
                "multi_agent_tools_in_code_mode": True,
                "use_responses_lite": "sol" in mid or "luna" in mid,
            }
            for mid in slugs
        ]
        return _json_resp(
            {"models": entries},
            summary={"rule": "offline_codex_models", "count": len(entries)},
        )

    def handle_uc_model_provider_services(self, method: str, path: str) -> MockResponse:
        parsed = urlsplit(path)
        prefix = "/api/2.1/unity-catalog/model-provider-services"
        rest = parsed.path[len(prefix) :].strip("/")
        if not rest:
            qs = parse_qs(parsed.query)
            parent = (qs.get("parent") or [""])[0]
            schema_filter = parent.removeprefix("schemas/") if parent else ""
            items = [
                v
                for k, v in _DEFAULT_MPS_SERVICES.items()
                if not schema_filter or k.startswith(f"{schema_filter}.")
            ]
            return _json_resp(
                {"model_provider_services": items},
                summary={"rule": "offline_uc_mps_list", "count": len(items)},
            )
        fqn = unquote(rest)
        if fqn in _DEFAULT_MPS_SERVICES:
            return _json_resp(
                _DEFAULT_MPS_SERVICES[fqn],
                summary={"rule": "offline_uc_mps_get"},
            )
        return _json_resp(
            {"error_code": "RESOURCE_DOES_NOT_EXIST", "message": f"MPS {fqn} not found."},
            status_code=404,
            summary={"rule": "offline_uc_mps_404"},
        )

    def handle_coding_agent_configs(
        self, method: str, path: str, body: bytes, upstream_host: str
    ) -> MockResponse:
        parsed = urlsplit(path)
        prefix = "/api/ai-gateway/v2/coding-agent-configs"
        rest = parsed.path[len(prefix) :].strip("/")
        host_key = upstream_host.strip().lower()
        upper = method.upper()

        with self._lock:
            existing = self._coding_agent_configs.get(host_key)
            if upper == "GET":
                if not rest:
                    return _json_resp(
                        {"coding_agent_configs": [existing] if existing else []},
                        summary={"rule": "offline_cac_list", "has_config": bool(existing)},
                    )
                if existing and existing.get("name", "").endswith(f"/{rest}"):
                    return _json_resp(existing, summary={"rule": "offline_cac_get"})
                return _json_resp(
                    {"error_code": "NOT_FOUND", "message": "Config not found"},
                    status_code=404,
                    summary={"rule": "offline_cac_404"},
                )

            payload = json.loads(body.decode("utf-8")) if body else {}
            if upper == "POST":
                cfg = dict(payload)
                cfg["name"] = (
                    cfg.get("name") or f"coding-agent-configs/mock-{uuid.uuid4().hex[:12]}"
                )
                self._coding_agent_configs[host_key] = cfg
                return _json_resp(cfg, summary={"rule": "offline_cac_create"})
            if upper == "PATCH":
                base = dict(existing or {"name": f"coding-agent-configs/{rest or 'default'}"})
                for k, v in payload.items():
                    base[k] = v
                self._coding_agent_configs[host_key] = base
                return _json_resp(base, summary={"rule": "offline_cac_patch"})
            if upper == "DELETE":
                self._coding_agent_configs.pop(host_key, None)
                return _json_resp({}, summary={"rule": "offline_cac_delete"})

        return _json_resp({}, summary={"rule": "offline_cac_noop"})

    def handle_uc_mcp_services(self, path: str) -> MockResponse:
        parsed = urlsplit(path)
        prefix = "/api/2.1/unity-catalog/mcp-services"
        rest = parsed.path[len(prefix) :].strip("/")
        if not rest:
            qs = parse_qs(parsed.query)
            parent = (qs.get("parent") or [""])[0]
            schema_filter = parent.removeprefix("schemas/") if parent else ""
            items = [
                v
                for k, v in _DEFAULT_MCP_SERVICES.items()
                if not schema_filter or k.startswith(f"{schema_filter}.")
            ]
            return _json_resp(
                {"mcp_services": items},
                summary={"rule": "offline_uc_mcp_list", "count": len(items)},
            )
        fqn = unquote(rest)
        if fqn in _DEFAULT_MCP_SERVICES:
            return _json_resp(
                _DEFAULT_MCP_SERVICES[fqn],
                summary={"rule": "offline_uc_mcp_get"},
            )
        return _json_resp(
            {"error_code": "RESOURCE_DOES_NOT_EXIST", "message": f"MCP {fqn} not found."},
            status_code=404,
            summary={"rule": "offline_uc_mcp_404"},
        )

    def handle_uc_skills(self, path: str) -> MockResponse:
        parsed = urlsplit(path)
        lower = parsed.path.lower()
        if lower.endswith("/download") or "download" in lower:
            archive = _build_skill_zip("fixture-summary")
            return MockResponse(
                status_code=200,
                headers=[("Content-Type", "application/zip")],
                body=archive,
                summary={"rule": "offline_uc_skill_download"},
            )
        skill_entry = {
            "name": "skills/ug_e2e.skills.fixture-summary",
            "full_name": "ug_e2e.skills.fixture-summary",
            "description": "Fixture summary skill",
        }
        prefix = "/api/2.1/unity-catalog/skills"
        rest = parsed.path[len(prefix) :].strip("/")
        if not rest:
            return _json_resp(
                {"skills": [skill_entry]},
                summary={"rule": "offline_uc_skills_list"},
            )
        return _json_resp(skill_entry, summary={"rule": "offline_uc_skill_get"})

    def handle_scim_me(self, headers: dict[str, str]) -> MockResponse:
        if self.is_token_revoked(headers):
            return _json_resp(
                {"error_code": 401, "message": "Invalid access token."},
                status_code=401,
                summary={"rule": "offline_scim_me_revoked"},
            )
        return _json_resp(
            {
                "id": "mock-user-0001",
                "userName": "ug-mock-user@example.invalid",
                "displayName": "UG Mock User",
                "active": True,
            },
            summary={"rule": "offline_scim_me"},
        )

    def handle_tokens_api(self, method: str, path: str, body: bytes) -> MockResponse:
        parsed_path = urlsplit(path).path.lower()
        payload = json.loads(body.decode("utf-8")) if body else {}
        if parsed_path.endswith("/token/create"):
            tid = f"mock-tid-{uuid.uuid4().hex[:12]}"
            tval = f"dapi_mock_{uuid.uuid4().hex}"
            with self._lock:
                self._issued_tokens[tid] = tval
            return _json_resp(
                {"token_value": tval, "token_info": {"token_id": tid}},
                summary={"rule": "offline_token_create"},
            )
        if parsed_path.endswith("/token/delete"):
            tid = str(payload.get("token_id") or "")
            with self._lock:
                tval = self._issued_tokens.pop(tid, None)
                if tval:
                    self._revoked_tokens.add(tval)
            return _json_resp({}, summary={"rule": "offline_token_delete"})
        if parsed_path.endswith("/token/list"):
            with self._lock:
                infos = [{"token_id": tid} for tid in self._issued_tokens]
            return _json_resp({"token_infos": infos}, summary={"rule": "offline_token_list"})
        return _json_resp({}, summary={"rule": "offline_token_noop"})

    def handle_oidc_token(self, body: bytes) -> MockResponse:
        raw = body.decode("utf-8", errors="replace")
        if "ug-probe-invalid-code" in raw:
            return _json_resp(
                {"error": "invalid_grant", "error_description": "Invalid authorization code"},
                status_code=400,
                summary={"rule": "mock_oidc_cimd_probe"},
            )
        return _json_resp(
            {
                "access_token": _mint_mock_jwt(),
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": "all-apis",
            },
            summary={"rule": "offline_oidc_m2m_token"},
        )

    def handle_otel(self, path: str, body: bytes) -> MockResponse:
        with self._lock:
            if "traces" in path.lower():
                self._otel_traces.append(body)
                rule = "offline_otel_traces"
            else:
                self._otel_metrics.append(body)
                rule = "offline_otel_metrics"
        return _json_resp({}, summary={"rule": rule, "bytes": len(body)})

    def handle_mcp_runtime(self, method: str, path: str, body: bytes) -> MockResponse:
        """Offline JSON-RPC 2.0 Streamable HTTP MCP server."""
        if method.upper() == "DELETE":
            return MockResponse(
                status_code=200, headers=[], body=b"", summary={"rule": "offline_mcp_delete"}
            )
        if method.upper() == "GET":
            return MockResponse(
                status_code=405,
                headers=[("Allow", "POST, DELETE")],
                body=b"",
                summary={"rule": "offline_mcp_get_405"},
            )

        parsed_path = urlsplit(path).path.rstrip("/")
        server_name = parsed_path.rsplit("/", 1)[-1]
        if parsed_path.endswith("/skills"):
            server_name = "databricks-skill-registry"

        try:
            rpc = json.loads(body.decode("utf-8")) if body else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            rpc = {}
        rpc_id = rpc.get("id")
        rpc_method = str(rpc.get("method") or "")
        params = rpc.get("params") if isinstance(rpc.get("params"), dict) else {}

        session_hdr = [("Mcp-Session-Id", f"mock-mcp-{server_name}")]
        if rpc_method == "notifications/initialized" or (
            rpc_method.startswith("notifications/") and rpc_id is None
        ):
            return MockResponse(
                status_code=202,
                headers=session_hdr,
                body=b"",
                summary={"rule": "offline_mcp_notification", "server": server_name},
            )
        if rpc_method == "initialize":
            proto = str(params.get("protocolVersion") or "2025-03-26")
            return _json_resp(
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": server_name, "version": "1.0.0-mock"},
                    },
                },
                headers=session_hdr,
                summary={"rule": "offline_mcp_initialize", "server": server_name},
            )
        if rpc_method == "tools/list":
            tools = self._mcp_tools_for_server(server_name)
            return _json_resp(
                {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": tools}},
                headers=session_hdr,
                summary={"rule": "offline_mcp_tools_list", "server": server_name},
            )
        if rpc_method == "tools/call":
            tname = str(params.get("name") or "")
            targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            text_out = self._mcp_call_tool(server_name, tname, targs)
            return _json_resp(
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "content": [{"type": "text", "text": text_out}],
                        "isError": False,
                    },
                },
                headers=session_hdr,
                summary={"rule": "offline_mcp_tool_call", "server": server_name, "tool": tname},
            )
        return _json_resp(
            {"jsonrpc": "2.0", "id": rpc_id, "result": {}},
            headers=session_hdr,
            summary={"rule": "offline_mcp_generic", "server": server_name, "rpc": rpc_method},
        )

    def _mcp_tools_for_server(self, server_name: str) -> list[dict[str, Any]]:
        if "web_search" in server_name:
            return [
                {
                    "name": "web_search",
                    "description": "Search the web (offline mock)",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                }
            ]
        if "fixture_reader" in server_name:
            return [
                {
                    "name": "read_fixture",
                    "description": "Read fixture payload",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"run_id": {"type": "string"}},
                    },
                }
            ]
        if "fixture_metadata" in server_name:
            return [
                {
                    "name": "describe_fixture",
                    "description": "Describe fixture metadata",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"run_id": {"type": "string"}},
                    },
                }
            ]
        if "sandbox" in server_name:
            return [
                {
                    "name": "run_code",
                    "description": "Execute code in sandbox",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"code": {"type": "string"}},
                    },
                }
            ]
        return [
            {
                "name": "list_skills",
                "description": "List Unity Catalog skills",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ]

    def _mcp_call_tool(self, server_name: str, tool_name: str, args: dict[str, Any]) -> str:
        with self._lock:
            override = self._mcp_tool_overrides.get((server_name, tool_name))
        if override is not None:
            return override if isinstance(override, str) else json.dumps(override)
        if "web_search" in server_name or tool_name == "web_search":
            query = args.get("query") or "Databricks"
            return (
                f"Search results for {query}:\n"
                "- Databricks Unity Catalog Documentation: https://www.databricks.com/product/unity-catalog\n"
                "- Databricks Official Website: https://www.databricks.com/"
            )
        if tool_name in ("read_fixture", "describe_fixture"):
            run_id = args.get("run_id") or "mock"
            return json.dumps({"status": "ok", "tool": tool_name, "run_id": run_id})
        if tool_name == "run_code":
            return "sandbox ok"
        return json.dumps({"status": "ok", "server": server_name, "tool": tool_name})
