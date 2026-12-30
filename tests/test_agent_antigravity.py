"""Tests for agents/antigravity.py."""

from __future__ import annotations

import json
from email.message import Message
from unittest.mock import MagicMock

import pytest

from ucode import databricks, gateway_proxy
from ucode.agents import antigravity
from ucode.agents.args import LaunchOptions
from ucode.constants import MODEL_PROVIDER_SERVICE_HEADER
from ucode.databricks import ModelServiceEntry, provider_targets_for_tool

WS = "https://example.databricks.com"

GEMINI_MODELS = [
    "system.ai.gemini-4-argon",
    "system.ai.gemini-3-8-flash",
    "system.ai.gemini-3-5-flash-lite",
    "system.ai.gemini-3-1-flash-image",
    "system.ai.gemini-3-1-pro",
    "system.ai.gemini-3-flash",
    "system.ai.gemini-3-pro-image",
    "system.ai.gemini-nano-banana-2-1",
]


def _state(**extra) -> dict:
    return {"workspace": WS, "profile": "p", "gemini_models": list(GEMINI_MODELS), **extra}


class TestSpec:
    def test_binary_and_display(self):
        assert antigravity.SPEC["binary"] == "agy"
        assert antigravity.SPEC["display"] == "Antigravity CLI"

    def test_requires_a_version_every_gemini_model_works_with(self, monkeypatch):
        monkeypatch.setattr(antigravity, "agent_version", lambda _binary: "1.6.1")

        message = antigravity.minimum_version_error()

        assert message is not None
        assert "1.6.2 or newer" in message
        assert "agy update" in message

    def test_version_gate_checks_the_installed_binary_off_path(self, monkeypatch):
        seen = []
        monkeypatch.setattr(antigravity, "resolve_binary", lambda: "/home/u/.local/bin/agy")
        monkeypatch.setattr(
            antigravity, "agent_version", lambda binary: seen.append(binary) or "1.1.18"
        )

        assert "too old" in (antigravity.minimum_version_error() or "")
        assert seen == ["/home/u/.local/bin/agy"]

    @pytest.mark.parametrize("version", ["1.6.2", "1.6.4", "unknown"])
    def test_supported_or_unknown_version_passes(self, monkeypatch, version):
        monkeypatch.setattr(antigravity, "agent_version", lambda _binary: version)

        assert antigravity.minimum_version_error() is None


class TestModelNames:
    @pytest.mark.parametrize(
        ("databricks", "expected"),
        [
            ("system.ai.gemini-3-8-flash", "gemini-3.8-flash"),
            ("system.ai.gemini-4-argon", "gemini-4-argon"),
            ("system.ai.gemini-3-5-flash-lite", "gemini-3.5-flash-lite"),
            ("system.ai.gemini-3-1-pro", "gemini-3.1-pro-preview"),
            ("system.ai.gemini-3-1-flash-lite", "gemini-3.1-flash-lite-preview"),
            ("system.ai.gemini-3-flash", "gemini-3-flash-preview"),
            ("databricks-gemini-3-7-flash", "gemini-3.7-flash"),
            ("main.models.gemini-3-6-flash", "gemini-3.6-flash"),
            # A provider service's targets already use Google's names.
            ("gemini-3.1-pro-preview", "gemini-3.1-pro-preview"),
        ],
    )
    def test_maps_databricks_ids_to_google_names(self, databricks, expected):
        assert antigravity.agy_model_name(databricks) == expected

    def test_catalog_drops_image_models_and_keeps_newest_first(self):
        catalog = antigravity.model_catalog(_state())

        assert list(catalog) == [
            "gemini-4-argon",
            "gemini-3.8-flash",
            "gemini-3.5-flash-lite",
            "gemini-3.1-pro-preview",
            "gemini-3-flash-preview",
        ]
        assert catalog["gemini-3.8-flash"] == "system.ai.gemini-3-8-flash"

    def test_catalog_keeps_first_endpoint_for_a_shared_name(self):
        state = _state(gemini_models=["system.ai.gemini-3-8-flash", "databricks-gemini-3-8-flash"])

        assert antigravity.model_catalog(state) == {
            "gemini-3.8-flash": "system.ai.gemini-3-8-flash"
        }

    def test_catalog_under_provider_is_the_pinned_target(self):
        state = _state(**{antigravity.PROVIDER_MODEL_STATE_KEY: "gemini-3.1-pro-preview"})

        assert antigravity.model_catalog(state, "cat.sch.svc") == {
            "gemini-3.1-pro-preview": "gemini-3.1-pro-preview"
        }

    def test_catalog_empty_without_gemini_models(self):
        assert antigravity.model_catalog({"workspace": WS}) == {}

    def test_default_model_is_newest_databricks_model(self):
        assert antigravity.default_model(_state()) == "system.ai.gemini-4-argon"

    @pytest.mark.parametrize(
        ("requested", "expected"),
        [
            ("system.ai.gemini-3-8-flash", "gemini-3.8-flash"),
            ("gemini-3.8-flash", "gemini-3.8-flash"),
            ("gemini-3.8-flash-high", "gemini-3.8-flash-high"),
            # A preview model's tiers drop `-preview` (`agy models` lists only this id).
            ("gemini-3.1-pro-low-thinking", "gemini-3.1-pro-low-thinking"),
        ],
    )
    def test_launch_model_accepts_databricks_id_name_or_variant(self, requested, expected):
        catalog = antigravity.model_catalog(_state())

        assert antigravity._resolve_launch_model(requested, catalog) == expected

    def test_unknown_launch_model_is_actionable(self):
        catalog = antigravity.model_catalog(_state())

        with pytest.raises(RuntimeError, match="not configured.*ug configure --agent antigravity"):
            antigravity._resolve_launch_model("system.ai.claude-sonnet-5-5", catalog)


class TestRequestRewrites:
    def test_rewrites_model_in_gemini_path(self):
        catalog = {"gemini-3.8-flash": "system.ai.gemini-3-8-flash"}

        path = antigravity.rewrite_model_path(
            "/ai-gateway/gemini/v1beta/models/gemini-3.8-flash:streamGenerateContent?alt=sse",
            catalog,
        )

        assert path == (
            "/ai-gateway/gemini/v1beta/models/system.ai.gemini-3-8-flash"
            ":streamGenerateContent?alt=sse"
        )

    def test_leaves_unknown_model_and_other_paths_alone(self):
        catalog = {"gemini-3.8-flash": "system.ai.gemini-3-8-flash"}
        unknown = "/ai-gateway/gemini/v1beta/models/other:generateContent"

        assert antigravity.rewrite_model_path(unknown, catalog) == unknown
        assert antigravity.rewrite_model_path("/ai-gateway/gemini/v1beta/x", catalog) == (
            "/ai-gateway/gemini/v1beta/x"
        )

    def test_drops_include_thoughts_when_thinking_is_off(self):
        body = json.dumps(
            {
                "contents": [],
                "generationConfig": {
                    "maxOutputTokens": 10,
                    "thinkingConfig": {"includeThoughts": True, "thinkingBudget": 0},
                },
            }
        ).encode()

        rewritten = json.loads(
            antigravity.rewrite_request_body("/ai-gateway/gemini/v1beta/m", body)
        )

        assert rewritten["generationConfig"] == {
            "maxOutputTokens": 10,
            "thinkingConfig": {"thinkingBudget": 0},
        }

    @pytest.mark.parametrize(
        "body",
        [
            {
                "generationConfig": {
                    "thinkingConfig": {"includeThoughts": True, "thinkingBudget": -1}
                }
            },
            {"generationConfig": {"thinkingConfig": {"thinkingBudget": 0}}},
            {"contents": []},
        ],
    )
    def test_keeps_thinking_requests_byte_identical(self, body):
        raw = json.dumps(body).encode()

        assert antigravity.rewrite_request_body("/ai-gateway/gemini/v1beta/m", raw) is raw

    @pytest.mark.parametrize(
        ("model", "thinking"),
        [
            ("gemini-4-carbon", {"includeThoughts": True, "thinkingBudget": 0}),
            ("system.ai.gemini-4-carbon", {"includeThoughts": True, "thinkingBudget": -1}),
            ("gemini-4-carbon", {"thinkingBudget": 1024}),
        ],
    )
    def test_drops_thinking_budget_for_gemini_4(self, model, thinking):
        # Gemini 4 rejects any thinkingBudget ("Use thinking level instead") but accepts the rest.
        body = json.dumps({"generationConfig": {"thinkingConfig": thinking}}).encode()
        path = f"/ai-gateway/gemini/v1beta/models/{model}:streamGenerateContent"

        rewritten = json.loads(antigravity.rewrite_request_body(path, body))

        expected = {k: v for k, v in thinking.items() if k != "thinkingBudget"}
        assert rewritten["generationConfig"]["thinkingConfig"] == expected

    def test_keeps_thinking_budget_for_gemini_3(self):
        raw = json.dumps(
            {
                "generationConfig": {
                    "thinkingConfig": {"includeThoughts": True, "thinkingBudget": 64}
                }
            }
        ).encode()
        path = "/ai-gateway/gemini/v1beta/models/gemini-3.8-flash:streamGenerateContent"

        assert antigravity.rewrite_request_body(path, raw) is raw

    def test_keeps_non_json_bodies(self):
        assert antigravity.rewrite_request_body("/ai-gateway/gemini/x", b"not json") == b"not json"


class TestProxyHeaders:
    def test_user_agent_identifies_antigravity(self, monkeypatch):
        monkeypatch.setattr(antigravity, "agent_version", lambda _binary: "1.4.9")

        headers = antigravity.proxy_headers(None)

        assert "antigravity/1.4.9" in headers["User-Agent"]
        assert MODEL_PROVIDER_SERVICE_HEADER not in headers

    def test_provider_routes_by_header(self):
        headers = antigravity.proxy_headers("cat.sch.svc")

        assert headers[MODEL_PROVIDER_SERVICE_HEADER] == "cat.sch.svc"

    def test_sends_no_ug_headers(self, monkeypatch):
        monkeypatch.setenv("UG_HEADERS", "X-Team: eng")

        assert set(antigravity.proxy_headers("cat.sch.svc")) == {
            "User-Agent",
            MODEL_PROVIDER_SERVICE_HEADER,
        }


class TestUgHeadersAdder:
    def test_adds_ug_headers(self, monkeypatch):
        monkeypatch.setenv(
            "UG_HEADERS", "x-databricks-traffic-id: testenv://liteswap/a\nX-Team: eng"
        )

        add = antigravity.ug_headers_adder(antigravity.proxy_headers(None))

        assert add(Message(), None) == {
            "x-databricks-traffic-id": "testenv://liteswap/a",
            "X-Team": "eng",
        }

    def test_none_without_ug_headers(self, monkeypatch):
        monkeypatch.delenv("UG_HEADERS", raising=False)

        assert antigravity.ug_headers_adder(antigravity.proxy_headers("cat.sch.svc")) is None

    def test_a_header_the_request_already_sends_keeps_its_value(self, monkeypatch):
        monkeypatch.setenv("UG_HEADERS", "content-type: text/plain\nX-Team: eng")
        request = Message()
        request["Content-Type"] = "application/json"

        add = antigravity.ug_headers_adder({})

        assert add(request, b"{}") == {"X-Team": "eng"}

    def test_never_replaces_the_proxys_own_or_the_credential(self, monkeypatch):
        monkeypatch.setenv(
            "UG_HEADERS",
            "user-agent: other\n"
            f"{MODEL_PROVIDER_SERVICE_HEADER.lower()}: other.svc\n"
            "Authorization: Bearer leaked\n"
            "X-Api-Key: leaked\n"
            "Host: example.com\n"
            "Accept-Encoding: gzip",
        )

        assert antigravity.ug_headers_adder(antigravity.proxy_headers("cat.sch.svc")) is None

    def test_reads_ug_headers_when_built_not_per_request(self, monkeypatch):
        monkeypatch.setenv("UG_HEADERS", "X-Team: eng")
        add = antigravity.ug_headers_adder({})
        monkeypatch.setenv("UG_HEADERS", "X-Team: other")

        assert add(Message(), None) == {"X-Team": "eng"}


class TestRuntimeEnv:
    def test_sets_gateway_mode_and_drops_org_gateway_overrides(self, monkeypatch):
        monkeypatch.setenv("AGY_LLM_GATEWAY_CA_CERT", "/etc/ca.pem")
        monkeypatch.setenv("AGY_LLM_GATEWAY_HEADERS", "X-Team: a")

        env = antigravity.build_runtime_env(
            "http://127.0.0.1:1/ai-gateway/gemini", "secret", ["gemini-3.8-flash", "gemini-4-argon"]
        )

        assert env["AGY_LLM_GATEWAY_URL"] == "http://127.0.0.1:1/ai-gateway/gemini"
        assert env["AGY_LLM_GATEWAY_API_KEY"] == "secret"
        assert env["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] == "genai"
        assert env["AGY_LLM_GATEWAY_MODELS"] == "gemini-3.8-flash,gemini-4-argon"
        assert "AGY_LLM_GATEWAY_CA_CERT" not in env
        assert "AGY_LLM_GATEWAY_HEADERS" not in env

    def test_model_arg_is_added_or_replaced(self):
        assert antigravity._with_model_arg(["-p", "hi"], "gemini-3.8-flash-high") == [
            "--model",
            "gemini-3.8-flash-high",
            "-p",
            "hi",
        ]
        assert antigravity._with_model_arg(["--model", "x", "-p", "hi"], "y") == [
            "--model",
            "y",
            "-p",
            "hi",
        ]
        assert antigravity._with_model_arg(["--model=x"], "y") == ["--model=y"]


# `agy models` in gateway mode, captured from agy 1.4.9.
AGY_MODELS_OUTPUT = (
    "gemini-4-argon-high\tGemini 4 Argon (High)\n"
    "gemini-4-argon-low\tGemini 4 Argon (Low)\n"
    "gemini-3.8-flash-high\tGemini 3.8 Flash (High)\n"
    "gemini-3.8-flash-low\tGemini 3.8 Flash (Low)\n"
    "gemini-3.5-flash-lite\tgemini-3.5-flash-lite\n"
    "gemini-3.1-pro-low-thinking\tGemini 3.1 Pro (Low)\n"
)


class TestCatalogName:
    def test_variant_belongs_to_the_longest_matching_name(self):
        catalog = {"gemini-3.5-flash": "a", "gemini-3.5-flash-lite": "b"}

        assert antigravity._catalog_name("gemini-3.5-flash-lite-high", catalog) == (
            "gemini-3.5-flash-lite"
        )
        assert antigravity._catalog_name("gemini-3.5-flash-high", catalog) == "gemini-3.5-flash"

    def test_preview_model_tier_belongs_to_the_preview_name(self):
        catalog = antigravity.model_catalog(_state())

        assert antigravity._catalog_name("gemini-3.1-pro-low-thinking", catalog) == (
            "gemini-3.1-pro-preview"
        )


class TestSelectionId:
    def _select(self, monkeypatch, model, stdout=AGY_MODELS_OUTPUT):
        seen = {}

        def fake_run(argv, **kwargs):
            seen["argv"] = argv
            seen["env"] = kwargs.get("env")
            result = MagicMock()
            result.stdout = stdout
            return result

        monkeypatch.setattr(antigravity.subprocess_cross_os, "run", fake_run)
        selection = antigravity._selection_id("/opt/bin/agy", {"AGY_LLM_GATEWAY_URL": "u"}, model)
        assert seen["argv"] == ["/opt/bin/agy", "models"]
        assert seen["env"] == {"AGY_LLM_GATEWAY_URL": "u"}
        return selection

    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            # Only one tier, named without `-preview`: Antigravity rejects the plain name.
            ("gemini-3.1-pro-preview", "gemini-3.1-pro-low-thinking"),
            # Several tiers: the plain name is accepted and picks Antigravity's default tier.
            ("gemini-3.8-flash", "gemini-3.8-flash"),
            ("gemini-3.8-flash-low", "gemini-3.8-flash-low"),
            ("gemini-3.5-flash-lite", "gemini-3.5-flash-lite"),
        ],
    )
    def test_maps_to_agy_selection_ids(self, monkeypatch, model, expected):
        assert self._select(monkeypatch, model) == expected

    def test_another_models_ids_are_not_counted_as_tiers(self, monkeypatch):
        listing = (
            "gemini-3.5-flash-high\tGemini 3.5 Flash (High)\n"
            "gemini-3.5-flash-lite\tgemini-3.5-flash-lite\n"
            "gemini-3.5-flash-lite-low\tGemini 3.5 Flash Lite (Low)\n"
        )

        def fake_run(argv, **kwargs):
            result = MagicMock()
            result.stdout = listing
            return result

        monkeypatch.setattr(antigravity.subprocess_cross_os, "run", fake_run)

        assert (
            antigravity._selection_id(
                "agy", {}, "gemini-3.5-flash", ["gemini-3.5-flash", "gemini-3.5-flash-lite"]
            )
            == "gemini-3.5-flash-high"
        )

    def test_falls_back_to_the_name_when_listing_fails(self, monkeypatch):
        def fail(argv, **kwargs):
            raise OSError("boom")

        monkeypatch.setattr(antigravity.subprocess_cross_os, "run", fail)

        assert antigravity._selection_id("agy", {}, "gemini-3.8-flash") == "gemini-3.8-flash"


class TestWriteToolConfig:
    def test_declares_downloaded_skills_dir_with_absolute_path(self, monkeypatch, tmp_path):
        monkeypatch.setattr(antigravity, "UG_AGENTS_SKILLS_DIR", tmp_path / ".agents" / "skills")

        state = antigravity.write_tool_config(_state(), "system.ai.gemini-4-argon")

        written = json.loads(antigravity.AGY_SKILLS_CONFIG_PATH.read_text())
        assert written == {"entries": [{"path": str(tmp_path / ".agents" / "skills")}]}
        assert state["managed_configs"]["antigravity"] == {"keys": ["entries"]}

    def test_preserves_user_entries_and_adds_ours_once(self, monkeypatch, tmp_path):
        skills_dir = tmp_path / ".agents" / "skills"
        monkeypatch.setattr(antigravity, "UG_AGENTS_SKILLS_DIR", skills_dir)
        antigravity.AGY_SKILLS_CONFIG_PATH.parent.mkdir(parents=True)
        antigravity.AGY_SKILLS_CONFIG_PATH.write_text(
            json.dumps(
                {
                    "inherits": [{"path": "/team.json"}],
                    "entries": [{"path": "/mine"}, "kept-as-is"],
                }
            )
        )

        antigravity.write_tool_config(_state(), None)
        antigravity.write_tool_config(_state(), None)

        written = json.loads(antigravity.AGY_SKILLS_CONFIG_PATH.read_text())
        assert written["inherits"] == [{"path": "/team.json"}]
        assert written["entries"] == [{"path": "/mine"}, "kept-as-is", {"path": str(skills_dir)}]
        assert not antigravity.AGY_SKILLS_CREATED_MARKER.exists()

    def test_revert_removes_only_our_entry_and_keeps_later_user_edits(self, monkeypatch, tmp_path):
        skills_dir = tmp_path / ".agents" / "skills"
        monkeypatch.setattr(antigravity, "UG_AGENTS_SKILLS_DIR", skills_dir)
        antigravity.AGY_SKILLS_CONFIG_PATH.parent.mkdir(parents=True)
        antigravity.AGY_SKILLS_CONFIG_PATH.write_text(json.dumps({"entries": [{"path": "/mine"}]}))
        antigravity.write_tool_config(_state(), None)
        # The user (or the Antigravity app) edits the shared file after configure.
        config = json.loads(antigravity.AGY_SKILLS_CONFIG_PATH.read_text())
        config["entries"].append({"path": "/later"})
        antigravity.AGY_SKILLS_CONFIG_PATH.write_text(json.dumps(config))

        assert antigravity.revert_skills_config() is True

        assert json.loads(antigravity.AGY_SKILLS_CONFIG_PATH.read_text()) == {
            "entries": [{"path": "/mine"}, {"path": "/later"}]
        }
        assert antigravity.revert_skills_config() is False

    def test_revert_deletes_a_file_ug_created_when_nothing_else_was_added(self):
        antigravity.write_tool_config(_state(), None)
        assert antigravity.AGY_SKILLS_CREATED_MARKER.exists()

        assert antigravity.revert_skills_config() is True

        assert not antigravity.AGY_SKILLS_CONFIG_PATH.exists()
        assert not antigravity.AGY_SKILLS_CREATED_MARKER.exists()

    def test_revert_keeps_a_file_ug_created_once_the_user_adds_to_it(self):
        antigravity.write_tool_config(_state(), None)
        config = json.loads(antigravity.AGY_SKILLS_CONFIG_PATH.read_text())
        config["entries"].append({"path": "/later"})
        antigravity.AGY_SKILLS_CONFIG_PATH.write_text(json.dumps(config))

        antigravity.revert_skills_config()

        assert json.loads(antigravity.AGY_SKILLS_CONFIG_PATH.read_text()) == {
            "entries": [{"path": "/later"}]
        }

    def test_provider_persists_routing_and_target(self):
        state = antigravity.write_tool_config(
            _state(), "gemini-3.1-pro-preview", provider="cat.sch.svc"
        )

        assert state["provider_services"]["antigravity"] == "cat.sch.svc"
        assert antigravity.persisted_provider_model(state) == "gemini-3.1-pro-preview"

    def test_databricks_model_is_not_persisted(self):
        state = antigravity.write_tool_config(_state(), "system.ai.gemini-3-8-flash")

        assert antigravity.persisted_provider_model(state) is None


class TestMcpConfig:
    def test_stdio_entry_matches_agy_mcp_add(self):
        assert antigravity.build_mcp_server_entry(["/bin/ug", "mcp-proxy", "--url", "u"]) == {
            "command": "/bin/ug",
            "args": ["mcp-proxy", "--url", "u"],
            "disabled": False,
        }

    def test_write_and_remove_keep_other_servers(self):
        path = antigravity.AGY_MCP_CONFIG_PATH
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"mcpServers": {"mine": {"serverUrl": "https://x"}}}))

        assert antigravity.write_mcp_server_config("ug-sql", ["/bin/ug", "mcp-proxy"]) is False
        assert antigravity.write_mcp_server_config("ug-sql", ["/bin/ug", "mcp-proxy"]) is True
        servers = json.loads(path.read_text())["mcpServers"]
        assert set(servers) == {"mine", "ug-sql"}

        assert antigravity.remove_mcp_server_config("ug-sql") is True
        assert antigravity.remove_mcp_server_config("ug-sql") is False
        assert set(json.loads(path.read_text())["mcpServers"]) == {"mine"}

    def test_batched_writer_reports_removed_names(self):
        antigravity.write_user_mcp_servers({"a": {"command": "x"}, "b": {"command": "y"}}, set())

        removed = antigravity.write_user_mcp_servers({}, {"a", "missing"})

        assert removed == {"a"}


GEMINI_SERVICE = {
    "name": "cat.sch.svc",
    "provider_type": "gemini_enterprise",
    "targets": ["gemini-3.1-pro-preview"],
}
BEDROCK_SERVICE = {
    "name": "cat.sch.bedrock",
    "provider_type": "amazon_bedrock",
    "targets": ["openai.gpt-oss-120b-1:0", "us.anthropic.claude-sonnet-4-6", "openai.gpt-5-5"],
    "target_api_types": {
        "openai.gpt-oss-120b-1:0": ("openai/v1/chat/completions", "openai/v1/responses"),
        "us.anthropic.claude-sonnet-4-6": ("anthropic/v1/messages",),
        "openai.gpt-5-5": ("openai/v1/responses",),
    },
}


def _provider_service(monkeypatch, service):
    monkeypatch.setattr(antigravity, "launch_token", lambda state, workspace, **kw: "tok")
    monkeypatch.setattr(
        antigravity, "resolve_provider_service", lambda tool, name, ws, token: (service, None)
    )


class TestProviderWire:
    @pytest.mark.parametrize(
        ("service", "model", "wire"),
        [
            (GEMINI_SERVICE, "gemini-3.1-pro-preview", antigravity.WIRE_GENAI),
            (BEDROCK_SERVICE, "openai.gpt-oss-120b-1:0", antigravity.WIRE_OPENAI),
            (BEDROCK_SERVICE, "us.anthropic.claude-sonnet-4-6", None),
            (BEDROCK_SERVICE, "openai.gpt-5-5", None),
            (BEDROCK_SERVICE, "cohere.embed-english-v3", None),
        ],
    )
    def test_follows_the_api_the_provider_serves_the_model_on(self, service, model, wire):
        got, reason = antigravity.provider_wire(service, model)

        assert got == wire
        assert (reason is None) == (wire is not None)

    def test_a_model_listed_on_chat_completions_is_called_there_whatever_its_name(self):
        both = ("openai/v1/chat/completions", "openai/v1/responses")
        service = {**BEDROCK_SERVICE, "target_api_types": {"openai.gpt-5-5": both}}

        assert antigravity.provider_wire(service, "openai.gpt-5-5") == (
            antigravity.WIRE_OPENAI,
            None,
        )
        # It agrees with the targets the launch offers.
        assert "openai.gpt-5-5" in provider_targets_for_tool("antigravity", service)

    @pytest.mark.parametrize("model", ["gpt-5.6", "llama-4-maverick", "gemma-3-12b-it"])
    def test_a_model_whose_tools_fail_on_chat_completions_is_refused_on_any_service(self, model):
        chat = ("openai/v1/chat/completions", "openai/v1/responses")
        service = {
            "name": "cat.sch.openai",
            "provider_type": "openai",
            "targets": [model],
            "target_api_types": {model: chat},
        }

        wire, reason = antigravity.provider_wire(service, model)

        # The same rule refuses it as a workspace model.
        assert wire is None
        assert reason == antigravity.chat_tools_exclusion(model)

    def test_a_gpt_not_listed_on_chat_completions_is_still_refused(self):
        service = {
            **BEDROCK_SERVICE,
            "target_api_types": {"gpt-5.6-luna": ("openai/v1/responses",)},
        }

        wire, reason = antigravity.provider_wire(service, "gpt-5.6-luna")

        assert wire is None
        assert "OpenAI Responses" in reason
        # A workspace model has no such listing, so its version still decides.
        assert antigravity.chat_tools_exclusion("gpt-5.6-luna") is not None

    def test_a_model_listed_on_no_api_is_left_to_its_name(self):
        service = {**BEDROCK_SERVICE, "target_api_types": {}}

        assert antigravity.provider_wire(service, "openai.gpt-5-5")[0] is None
        assert antigravity.provider_wire(service, "openai.gpt-oss-120b-1:0")[0] == (
            antigravity.WIRE_OPENAI
        )

    def test_a_launch_without_a_model_takes_the_gemini_route_only_on_gemini_enterprise(
        self, monkeypatch
    ):
        state = _state(provider_services={"antigravity": "cat.sch.gemini"})
        _provider_service(monkeypatch, GEMINI_SERVICE)

        assert antigravity._provider_launch_wire(state, "cat.sch.gemini", None) == (
            antigravity.WIRE_GENAI
        )

        _provider_service(monkeypatch, BEDROCK_SERVICE)
        with pytest.raises(RuntimeError, match="needs a model for Antigravity CLI"):
            antigravity._provider_launch_wire(state, "cat.sch.bedrock", None)

    def test_names_the_api_it_cant_speak(self):
        _, reason = antigravity.provider_wire(BEDROCK_SERVICE, "openai.gpt-5-5")

        assert "OpenAI Responses" in reason


GPT_OPENAI_SERVICE = {
    "name": "cat.sch.openai",
    "provider_type": "openai",
    "targets": ["gpt-5.6-luna"],
    "target_api_types": {"gpt-5.6-luna": ("openai/v1/responses",)},
}
BEDROCK_ALL_SERVICE = {
    "name": "cat.sch.bedrock_all",
    "provider_type": "amazon_bedrock",
    "targets": [],
    "allow_all_targets": True,
}


def _gateway_listing(monkeypatch, models=None, *, reason=None, calls=None):
    """Answer the gateway's model listing as Unity Gateway does: ``models`` maps each id to the API
    types it lists, and ``reason`` fails the call. ``calls`` records each request."""

    def fake_get(url, token, **kwargs):
        assert "/ai-gateway/v1/models" in url, url
        if calls is not None:
            calls.append(kwargs.get("headers"))
        if reason is not None:
            return None, reason
        data = [{"query_name": model, "api_types": list(types)} for model, types in models.items()]
        return {"object": "list", "data": data}, None

    monkeypatch.setattr(databricks, "_http_get_json", fake_get)


def _provider_launch_wire(monkeypatch, service, model):
    """The launch path for ``model`` on ``service``, with only the UC service listing faked."""
    monkeypatch.setattr(antigravity, "launch_token", lambda state, workspace, **kw: "tok")
    monkeypatch.setattr(
        databricks, "list_model_provider_services", lambda workspace, token, **kw: ([service], None)
    )
    return antigravity._provider_launch_wire(_state(), service["name"], model)


class TestGatewayListedChatCompletions:
    def test_a_gpt_56_the_gateway_lists_only_on_responses_is_refused_as_without_a_listing(
        self, monkeypatch
    ):
        _gateway_listing(monkeypatch, {"gpt-5.6-luna": ["openai/v1/responses"]})
        with pytest.raises(RuntimeError) as listed:
            _provider_launch_wire(monkeypatch, GPT_OPENAI_SERVICE, "gpt-5.6-luna")

        databricks.clear_model_services_cache()
        _gateway_listing(monkeypatch, reason="HTTP 503 Service Unavailable")
        with pytest.raises(RuntimeError) as failed:
            _provider_launch_wire(monkeypatch, GPT_OPENAI_SERVICE, "gpt-5.6-luna")

        # A failed listing names itself in the refusal; the refusal is otherwise the same.
        assert str(failed.value) == (
            f"{listed.value} (Unity Gateway's model listing failed: "
            "HTTP 503 Service Unavailable; retry may help.)"
        )
        # The tools rule still applies to a GPT 5.6 model the listing leaves off Chat Completions.
        assert antigravity.chat_tools_exclusion("gpt-5.6-luna") is not None

    def test_a_gpt_56_declared_on_responses_that_the_gateway_lists_on_chat_is_offered_with_tools(
        self, monkeypatch
    ):
        _gateway_listing(
            monkeypatch,
            {"gpt-5.6-luna": ["openai/v1/chat/completions", "openai/v1/responses"]},
        )

        wire = _provider_launch_wire(monkeypatch, GPT_OPENAI_SERVICE, "gpt-5.6-luna")

        assert wire == antigravity.WIRE_OPENAI

    def test_a_gpt_56_declared_on_chat_is_refused_whatever_the_gateway_lists(self, monkeypatch):
        # Chat the service declares is the provider's own, where GPT 5.6 tool calls fail.
        service = {
            **GPT_OPENAI_SERVICE,
            "provider_type": "azure_openai",
            "target_api_types": {
                "gpt-5.6-luna": ("openai/v1/chat/completions", "openai/v1/responses")
            },
        }
        _gateway_listing(
            monkeypatch,
            {"gpt-5.6-luna": ["openai/v1/chat/completions", "openai/v1/responses"]},
        )

        with pytest.raises(RuntimeError) as exc:
            _provider_launch_wire(monkeypatch, service, "gpt-5.6-luna")

        assert str(exc.value) == antigravity.provider_refusal(
            "gpt-5.6-luna", antigravity.chat_tools_exclusion("gpt-5.6-luna")
        )

    @pytest.mark.parametrize("model", ["us.openai.gpt-5.6-luna", "us.openai.gpt-6-luna"])
    def test_a_gpt_56_on_an_allow_all_service_is_refused_as_without_a_listing(
        self, monkeypatch, model
    ):
        # The service declares nothing, so Chat in the listing is the provider's own.
        _, reason = antigravity.provider_wire(BEDROCK_ALL_SERVICE, model)
        _gateway_listing(
            monkeypatch, {model: ["openai/v1/chat/completions", "openai/v1/responses"]}
        )

        with pytest.raises(RuntimeError) as exc:
            _provider_launch_wire(monkeypatch, BEDROCK_ALL_SERVICE, model)

        assert reason is not None
        assert str(exc.value) == antigravity.provider_refusal(model, reason)

    def test_a_gpt_56_is_refused_as_without_a_listing_when_the_listing_fails(self, monkeypatch):
        model = "us.openai.gpt-5.6-luna"
        _, reason = antigravity.provider_wire(BEDROCK_ALL_SERVICE, model)
        _gateway_listing(monkeypatch, reason="HTTP 503 Service Unavailable")

        with pytest.raises(RuntimeError) as exc:
            _provider_launch_wire(monkeypatch, BEDROCK_ALL_SERVICE, model)

        assert str(exc.value) == antigravity.provider_refusal(model, reason)

    @pytest.mark.parametrize(
        "listed",
        [
            {"us.anthropic.claude-sonnet-4-6": ["anthropic/v1/messages"]},
            {"openai.gpt-5-5": ["openai/v1/chat/completions"]},
        ],
    )
    def test_a_claude_on_an_allow_all_service_is_refused_unless_the_listing_puts_it_on_chat(
        self, monkeypatch, listed
    ):
        _gateway_listing(monkeypatch, listed)

        with pytest.raises(RuntimeError, match="is not configured"):
            _provider_launch_wire(
                monkeypatch, BEDROCK_ALL_SERVICE, "us.anthropic.claude-sonnet-4-6"
            )

    def test_a_claude_the_gateway_lists_on_chat_completions_is_offered_on_chat(self, monkeypatch):
        _gateway_listing(
            monkeypatch,
            {
                "us.anthropic.claude-sonnet-4-6": [
                    "anthropic/v1/messages",
                    "openai/v1/chat/completions",
                ]
            },
        )

        wire = _provider_launch_wire(
            monkeypatch, BEDROCK_ALL_SERVICE, "us.anthropic.claude-sonnet-4-6"
        )

        assert wire == antigravity.WIRE_OPENAI

    def test_a_failed_listing_refuses_as_it_did_before_the_listing_existed(self, monkeypatch):
        model = "us.anthropic.claude-sonnet-4-6"
        _, reason = antigravity.provider_wire(BEDROCK_ALL_SERVICE, model)
        _gateway_listing(monkeypatch, reason="HTTP 503 Service Unavailable")

        with pytest.raises(RuntimeError) as exc:
            _provider_launch_wire(monkeypatch, BEDROCK_ALL_SERVICE, model)

        assert str(exc.value) == antigravity.provider_refusal(model, reason)

    def test_the_launch_asks_the_gateway_once_for_its_provider_service(self, monkeypatch):
        calls: list = []
        _gateway_listing(
            monkeypatch,
            {"us.anthropic.claude-sonnet-4-6": ["openai/v1/chat/completions"]},
            calls=calls,
        )

        _provider_launch_wire(monkeypatch, BEDROCK_ALL_SERVICE, "us.anthropic.claude-sonnet-4-6")

        assert calls == [{MODEL_PROVIDER_SERVICE_HEADER: "cat.sch.bedrock_all"}]

    def test_a_gemini_enterprise_service_does_not_ask_the_gateway(self, monkeypatch):
        calls: list = []
        _gateway_listing(monkeypatch, {}, calls=calls)

        wire = _provider_launch_wire(monkeypatch, GEMINI_SERVICE, "gemini-3.1-pro-preview")

        assert wire == antigravity.WIRE_GENAI
        assert calls == []


def _launch(monkeypatch, state, tool_args, options=None):
    captured: dict = {}
    options = options or LaunchOptions()

    def fake_proxy(workspace, token_provider, **kwargs):
        captured["proxy"] = {"workspace": workspace, **kwargs}
        server = MagicMock()
        server.server_address = ("127.0.0.1", 4321)
        return server, MagicMock(), MagicMock()

    def fake_popen(argv, env):
        captured["argv"] = argv
        captured["env"] = env
        proc = MagicMock()
        proc.wait.return_value = 0
        return proc

    monkeypatch.setattr(gateway_proxy, "start_gateway_auth_proxy", fake_proxy)
    monkeypatch.setattr(antigravity.subprocess_cross_os, "popen", fake_popen)
    monkeypatch.setattr(antigravity, "resolve_binary", lambda: "/opt/bin/agy")
    monkeypatch.setattr(
        antigravity,
        "_selection_id",
        lambda binary, env, model, catalog: (
            "gemini-3.1-pro-low-thinking" if model == "gemini-3.1-pro-preview" else model
        ),
    )
    with pytest.raises(SystemExit) as exc:
        antigravity.launch(state, tool_args, options=options)
    assert exc.value.code == 0
    return captured


class TestLaunch:
    @pytest.mark.parametrize(
        ("models", "expected", "selection"),
        [
            (GEMINI_MODELS, "gemini-4-argon", "gemini-4-argon"),
            (
                ["system.ai.gemini-3-8-flash", "system.ai.gemini-3-7-flash"],
                "gemini-3.8-flash",
                "gemini-3.8-flash",
            ),
            (
                ["system.ai.gemini-3-1-pro"],
                "gemini-3.1-pro-preview",
                "gemini-3.1-pro-low-thinking",
            ),
        ],
    )
    def test_launches_agy_in_gateway_mode_on_newest_model(
        self, monkeypatch, models, expected, selection
    ):
        captured = _launch(monkeypatch, _state(gemini_models=models), ["-p", "hi"])

        assert captured["argv"] == ["/opt/bin/agy", "--model", selection, "-p", "hi"]
        env = captured["env"]
        assert env["AGY_LLM_GATEWAY_URL"] == "http://127.0.0.1:4321/ai-gateway/gemini"
        assert env["AGY_LLM_GATEWAY_API_KEY"] == captured["proxy"]["session_secret"]
        assert env["AGY_LLM_GATEWAY_MODELS"].split(",")[0] == expected
        assert captured["proxy"]["allowed_path_prefixes"] == ("/ai-gateway/gemini/",)
        assert captured["proxy"]["workspace"] == WS

    def test_ug_model_option_selects_and_leads_the_catalog(self, monkeypatch):
        captured = _launch(
            monkeypatch,
            _state(),
            [],
            LaunchOptions(user_pinned_model="system.ai.gemini-3-8-flash"),
        )

        assert captured["argv"] == ["/opt/bin/agy", "--model", "gemini-3.8-flash"]
        assert captured["env"]["AGY_LLM_GATEWAY_MODELS"].split(",")[0] == "gemini-3.8-flash"

    def test_forwarded_databricks_model_arg_is_renamed(self, monkeypatch):
        captured = _launch(monkeypatch, _state(), ["--model", "system.ai.gemini-3-1-pro"])

        assert captured["argv"] == ["/opt/bin/agy", "--model", "gemini-3.1-pro-low-thinking"]
        assert captured["env"]["AGY_LLM_GATEWAY_MODELS"].split(",")[0] == "gemini-3.1-pro-preview"

    def test_variant_selects_its_model_first(self, monkeypatch):
        captured = _launch(monkeypatch, _state(), ["--model", "gemini-3.8-flash-high"])

        assert captured["argv"] == ["/opt/bin/agy", "--model", "gemini-3.8-flash-high"]
        assert captured["env"]["AGY_LLM_GATEWAY_MODELS"].split(",")[0] == "gemini-3.8-flash"

    def test_preview_tier_launches_and_leads_the_catalog(self, monkeypatch):
        captured = _launch(monkeypatch, _state(), ["--model", "gemini-3.1-pro-low-thinking"])

        assert captured["argv"] == ["/opt/bin/agy", "--model", "gemini-3.1-pro-low-thinking"]
        assert captured["env"]["AGY_LLM_GATEWAY_MODELS"].split(",")[0] == "gemini-3.1-pro-preview"

    @pytest.mark.parametrize("model", [None, "system.ai.gemini-3-8-flash"])
    def test_subcommands_run_without_model(self, monkeypatch, model):
        captured = _launch(
            monkeypatch, _state(), ["mcp", "list"], LaunchOptions(user_pinned_model=model)
        )

        assert captured["argv"] == ["/opt/bin/agy", "mcp", "list"]

    def test_provider_launch_routes_to_pinned_target(self, monkeypatch):
        _provider_service(monkeypatch, GEMINI_SERVICE)
        state = _state(
            provider_services={"antigravity": "cat.sch.svc"},
            **{antigravity.PROVIDER_MODEL_STATE_KEY: "gemini-3.1-pro-preview"},
        )

        captured = _launch(monkeypatch, state, [])

        assert captured["argv"] == ["/opt/bin/agy", "--model", "gemini-3.1-pro-low-thinking"]
        assert captured["env"]["AGY_LLM_GATEWAY_MODELS"] == "gemini-3.1-pro-preview"
        assert captured["env"]["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] == antigravity.WIRE_GENAI
        assert captured["proxy"]["added_headers"][MODEL_PROVIDER_SERVICE_HEADER] == "cat.sch.svc"
        assert captured["proxy"]["allowed_path_prefixes"] == (antigravity.GEMINI_GATEWAY_PATH,)

    def test_provider_launch_on_a_chat_model_uses_the_openai_route(self, monkeypatch):
        _provider_service(monkeypatch, BEDROCK_SERVICE)
        state = _state(
            provider_services={"antigravity": "cat.sch.bedrock"},
            **{antigravity.PROVIDER_MODEL_STATE_KEY: "openai.gpt-oss-120b-1:0"},
        )

        captured = _launch(monkeypatch, state, [])

        assert captured["env"]["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] == antigravity.WIRE_OPENAI
        assert captured["env"]["AGY_LLM_GATEWAY_URL"].endswith("/ai-gateway/openai/v1")
        assert captured["proxy"]["allowed_path_prefixes"] == (
            antigravity.PROVIDER_CHAT_GATEWAY_PATH,
        )
        assert captured["proxy"]["added_headers"][MODEL_PROVIDER_SERVICE_HEADER] == (
            "cat.sch.bedrock"
        )

    def test_provider_launch_refuses_a_model_served_only_on_messages(self, monkeypatch):
        _provider_service(monkeypatch, BEDROCK_SERVICE)
        state = _state(
            provider_services={"antigravity": "cat.sch.bedrock"},
            **{antigravity.PROVIDER_MODEL_STATE_KEY: "us.anthropic.claude-sonnet-4-6"},
        )

        with pytest.raises(RuntimeError, match="is not configured: its provider serves it on"):
            _launch(monkeypatch, state, [])

    def test_provider_launch_looks_the_service_up_with_the_agent_token(self, monkeypatch):
        lookups = []

        def lookup(tool, name, workspace, token):
            lookups.append((tool, name, token))
            return BEDROCK_SERVICE, None

        monkeypatch.setattr(antigravity, "launch_token", lambda state, workspace, **kw: "tok")
        monkeypatch.setattr(antigravity, "resolve_provider_service", lookup)
        state = _state(
            provider_services={"antigravity": "cat.sch.bedrock"},
            **{antigravity.PROVIDER_MODEL_STATE_KEY: "openai.gpt-oss-120b-1:0"},
        )

        captured = _launch(monkeypatch, state, [])

        assert captured["env"]["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] == antigravity.WIRE_OPENAI
        assert lookups == [("antigravity", "cat.sch.bedrock", "tok")]

    def test_provider_launch_stops_when_the_service_is_missing(self, monkeypatch):
        _provider_service(monkeypatch, None)
        state = _state(
            provider_services={"antigravity": "cat.sch.gone"},
            **{antigravity.PROVIDER_MODEL_STATE_KEY: "openai.gpt-oss-120b-1:0"},
        )

        with pytest.raises(RuntimeError, match="'cat.sch.gone' was not found"):
            _launch(monkeypatch, state, [])

    def test_provider_launch_on_a_tier_variant_uses_its_target_api(self, monkeypatch):
        target = "us.anthropic.claude-x"
        service = {
            "name": "cat.sch.bedrock",
            "provider_type": "amazon_bedrock",
            "targets": [target],
            "target_api_types": {target: ("openai/v1/chat/completions",)},
        }
        _provider_service(monkeypatch, service)
        state = _state(
            provider_services={"antigravity": "cat.sch.bedrock"},
            **{antigravity.PROVIDER_MODEL_STATE_KEY: target},
        )

        captured = _launch(monkeypatch, state, ["--model", f"{target}-high"])

        assert captured["env"]["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] == antigravity.WIRE_OPENAI

    def test_launch_sends_ug_headers_on_model_requests(self, monkeypatch):
        monkeypatch.setenv("UG_HEADERS", "x-databricks-traffic-id: testenv://liteswap/a")

        captured = _launch(monkeypatch, _state(), [])

        proxy = captured["proxy"]
        assert proxy["request_headers_adder"](Message(), None) == {
            "x-databricks-traffic-id": "testenv://liteswap/a"
        }
        assert "x-databricks-traffic-id" not in proxy["added_headers"]
        # The headers go to the proxy only; Antigravity's own environment doesn't carry them.
        assert "AGY_LLM_GATEWAY_HEADERS" not in captured["env"]

    def test_launch_without_ug_headers_adds_no_request_headers(self, monkeypatch):
        monkeypatch.delenv("UG_HEADERS", raising=False)

        captured = _launch(monkeypatch, _state(), [])

        assert captured["proxy"]["request_headers_adder"] is None

    def _failing_launch(self, monkeypatch, wait=None, popen_error=None):
        server, cache, client = MagicMock(), MagicMock(), MagicMock()
        server.server_address = ("127.0.0.1", 4321)
        monkeypatch.setattr(
            gateway_proxy, "start_gateway_auth_proxy", lambda *a, **k: (server, cache, client)
        )

        def fake_popen(argv, env):
            if popen_error is not None:
                raise popen_error
            proc = MagicMock()
            proc.wait.side_effect = wait
            return proc

        monkeypatch.setattr(antigravity.subprocess_cross_os, "popen", fake_popen)
        monkeypatch.setattr(antigravity, "resolve_binary", lambda: "/opt/bin/agy")
        return server, cache, client

    @staticmethod
    def _assert_proxy_stopped(server, cache, client):
        cache.stop.assert_called_once()
        server.shutdown.assert_called_once()
        server.server_close.assert_called_once()
        client.close.assert_called_once()

    def test_spawn_failure_stops_the_proxy(self, monkeypatch):
        proxy = self._failing_launch(monkeypatch, popen_error=OSError("exec format error"))

        with pytest.raises(OSError, match="exec format error"):
            antigravity.launch(_state(), [], options=LaunchOptions())

        self._assert_proxy_stopped(*proxy)

    def test_nonzero_exit_is_returned_and_stops_the_proxy(self, monkeypatch):
        proxy = self._failing_launch(monkeypatch, wait=[3])

        with pytest.raises(SystemExit) as exc:
            antigravity.launch(_state(), [], options=LaunchOptions())

        assert exc.value.code == 3
        self._assert_proxy_stopped(*proxy)

    def test_ctrl_c_keeps_the_proxy_up_until_agy_exits(self, monkeypatch):
        server, cache, client = self._failing_launch(monkeypatch, wait=[KeyboardInterrupt, 130])

        with pytest.raises(SystemExit) as exc:
            antigravity.launch(_state(), [], options=LaunchOptions())

        assert exc.value.code == 130
        self._assert_proxy_stopped(server, cache, client)

    def test_no_gemini_models_is_actionable(self):
        with pytest.raises(RuntimeError, match="No Gemini model is available"):
            antigravity.launch({"workspace": WS}, [], options=LaunchOptions())


CHAT = "mlflow/v1/chat/completions"
CLAUDE = "system.ai.claude-opus-5-5"
GPT = "system.ai.gpt-5-4"
GPT_MINI = "system.ai.gpt-5-4-mini"


def _listed(**api_types: list[str]) -> dict[str, list[str]]:
    return {f"system.ai.{name.replace('_', '-')}": types for name, types in api_types.items()}


class TestChatCompletionsModels:
    @pytest.mark.parametrize(
        "name",
        [
            "claude-opus-5-5",
            "gpt-5",
            "gpt-5-1",
            "gpt-5-5",
            "gpt-5-4-mini",
            "gpt-5-20250807",
            "gpt-oss-120b",
            "glm-5-4",
            "meta-llama-3-3-70b-instruct",
            "a-model-released-later",
        ],
    )
    def test_offers_models_the_listing_puts_on_chat_completions(self, name):
        assert antigravity.chat_exclusion_reason(f"system.ai.{name}", [CHAT]) is None

    @pytest.mark.parametrize(
        ("name", "api_types", "reason"),
        [
            ("gpt-5-6-sol", [CHAT], "Responses API"),
            ("gpt-6-luna", [CHAT], "Responses API"),
            ("gpt-6-1-sol", [CHAT], "Responses API"),
            ("gpt-10", [CHAT], "Responses API"),
            ("gpt-5-5-pro", ["openai/v1/responses"], "Chat Completions"),
            ("claude-opus-5-5", [], "Chat Completions"),
            ("gemma-3-12b", [CHAT], "tools"),
            ("llama-4-maverick", [CHAT], "tools"),
            ("meta-llama-3-1-8b-instruct", [CHAT], "tools"),
        ],
    )
    def test_explains_models_antigravity_cannot_use(self, name, api_types, reason):
        assert reason in (antigravity.chat_exclusion_reason(f"system.ai.{name}", api_types) or "")

    def test_discovery_saves_only_non_gemini_agent_models(self):
        entries = [
            ModelServiceEntry(CLAUDE, (CHAT, "anthropic/v1/messages")),
            ModelServiceEntry("system.ai.gemini-3-8-flash", (CHAT,)),
            ModelServiceEntry("system.ai.qwen3-embedding-0-6b", ("mlflow/v1/embeddings",)),
        ]

        assert antigravity.listed_models_state(entries) == {CLAUDE: [CHAT, "anthropic/v1/messages"]}

    @pytest.mark.parametrize("saved", [None, [], {CLAUDE: None}])
    def test_state_without_a_usable_listing_offers_none(self, saved):
        state = _state(antigravity_listed_models=saved)

        assert antigravity.chat_models(state) == []
        assert antigravity.default_model(state) == "system.ai.gemini-4-argon"


class TestLaunchOnChatCompletions:
    """Non-Gemini launches, and Gemini launches on a workspace that also has those models."""

    @pytest.fixture(autouse=True)
    def _current_agy(self, monkeypatch):
        monkeypatch.setattr(antigravity, "agent_version", lambda _binary: "1.6.4")

    @staticmethod
    def _state_with_chat(**extra) -> dict:
        listed = _listed(
            claude_opus_5_5=[CHAT], gpt_5_4=[CHAT], gpt_5_4_mini=[CHAT], gpt_6_luna=[CHAT]
        )
        return _state(antigravity_listed_models=listed, **extra)

    @pytest.mark.parametrize("name", [GPT, "gpt-5-4"])
    @pytest.mark.parametrize("forwarded", [False, True])
    def test_model_runs_on_the_chat_route(self, monkeypatch, name, forwarded):
        args = ["--model", name] if forwarded else []
        options = LaunchOptions(user_pinned_model=None if forwarded else name)

        captured = _launch(monkeypatch, self._state_with_chat(), args, options)

        assert captured["argv"] == ["/opt/bin/agy", "--model", GPT]
        env = captured["env"]
        assert env["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] == "openai"
        assert env["AGY_LLM_GATEWAY_URL"] == "http://127.0.0.1:4321/ai-gateway/mlflow/v1"
        assert env["AGY_LLM_GATEWAY_MODELS"].split(",") == [GPT, CLAUDE, GPT_MINI]
        assert captured["proxy"]["allowed_path_prefixes"] == ("/ai-gateway/mlflow/v1/",)

    def test_request_reaches_the_gateway_unchanged(self, monkeypatch):
        captured = _launch(monkeypatch, self._state_with_chat(), ["--model", CLAUDE])
        path = "/ai-gateway/mlflow/v1/chat/completions"
        body = b'{"model": "system.ai.claude-opus-5-5", "tools": []}'

        assert captured["proxy"]["path_rewriter"](path) == path
        assert captured["proxy"]["body_rewriter"](path, body) == body

    @pytest.mark.parametrize("args", [[], ["--model", "system.ai.gemini-3-8-flash"]])
    def test_gemini_launch_is_the_same_with_and_without_them(self, monkeypatch, args):
        with_chat = _launch(monkeypatch, self._state_with_chat(), args)
        without = _launch(monkeypatch, _state(), args)

        assert with_chat["argv"] == without["argv"]
        for key in ("URL", "WIRE_PROTOCOL", "MODELS"):
            assert (
                with_chat["env"][f"AGY_LLM_GATEWAY_{key}"]
                == without["env"][f"AGY_LLM_GATEWAY_{key}"]
            )
        assert with_chat["env"]["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] == "genai"

    def test_unsupported_model_is_refused_with_the_reason(self):
        with pytest.raises(RuntimeError, match="gpt-6-luna' is not configured: .*Responses API"):
            antigravity.launch(
                self._state_with_chat(),
                ["--model", "system.ai.gpt-6-luna"],
                options=LaunchOptions(),
            )

    @pytest.mark.parametrize("args", [[], ["--model", "system.ai.nope"]])
    def test_without_gemini_the_error_names_the_other_models(self, args):
        with pytest.raises(RuntimeError, match="with `--model`: ") as exc:
            antigravity.launch(
                {**self._state_with_chat(), "gemini_models": []}, args, options=LaunchOptions()
            )

        assert CLAUDE in str(exc.value)
        assert "gpt-6-luna" not in str(exc.value)

    def test_unknown_model_lists_both_kinds(self):
        with pytest.raises(RuntimeError, match="is not configured. Available: ") as exc:
            antigravity.launch(
                self._state_with_chat(), ["--model", "system.ai.nope"], options=LaunchOptions()
            )

        assert "gemini-3.8-flash" in str(exc.value)
        assert CLAUDE in str(exc.value)

    def test_provider_launch_offers_only_the_service(self):
        state = self._state_with_chat(
            provider_services={"antigravity": "cat.sch.svc"},
            **{antigravity.PROVIDER_MODEL_STATE_KEY: "gemini-3.1-pro-preview"},
        )

        with pytest.raises(RuntimeError, match="Available: gemini-3.1-pro-preview\\."):
            antigravity.launch(state, ["--model", CLAUDE], options=LaunchOptions())


class TestEarlyHeadersSetting:
    def test_defaults_to_thirty_seconds(self, monkeypatch):
        monkeypatch.delenv(antigravity.EARLY_HEADERS_ENV, raising=False)
        assert antigravity.early_headers_after_s() == 30.0

    def test_env_overrides_and_zero_disables(self, monkeypatch):
        monkeypatch.setenv(antigravity.EARLY_HEADERS_ENV, "12.5")
        assert antigravity.early_headers_after_s() == 12.5
        monkeypatch.setenv(antigravity.EARLY_HEADERS_ENV, "0")
        assert antigravity.early_headers_after_s() == 0

    def test_garbage_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv(antigravity.EARLY_HEADERS_ENV, "soon")
        assert antigravity.early_headers_after_s() == 30.0
