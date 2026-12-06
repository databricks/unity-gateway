"""Tests for agents/antigravity.py."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from tests.owners import TestOwner
from ucode import gateway_proxy
from ucode.agents import antigravity
from ucode.agents.args import LaunchOptions
from ucode.constants import MODEL_PROVIDER_SERVICE_HEADER

WS = "https://example.databricks.com"

GEMINI_MODELS = [
    "system.ai.gemini-4-argon",
    "system.ai.gemini-3-8-flash",
    "system.ai.gemini-3-5-flash-lite",
    "system.ai.gemini-3-1-flash-image",
    "system.ai.gemini-3-1-pro",
    "system.ai.gemini-3-flash",
    "system.ai.gemini-3-pro-image",
]


def _state(**extra) -> dict:
    return {"workspace": WS, "profile": "p", "gemini_models": list(GEMINI_MODELS), **extra}


class TestSpec:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_binary_and_display(self):
        assert antigravity.SPEC["binary"] == "agy"
        assert antigravity.SPEC["display"] == "Antigravity CLI"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_requires_gateway_mode_version(self, monkeypatch):
        monkeypatch.setattr(antigravity, "agent_version", lambda _binary: "1.2.14")

        message = antigravity.minimum_version_error()

        assert message is not None
        assert "1.2.15 or newer" in message
        assert "agy update" in message

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_version_gate_checks_the_installed_binary_off_path(self, monkeypatch):
        seen = []
        monkeypatch.setattr(antigravity, "resolve_binary", lambda: "/home/u/.local/bin/agy")
        monkeypatch.setattr(
            antigravity, "agent_version", lambda binary: seen.append(binary) or "1.1.18"
        )

        assert "too old" in (antigravity.minimum_version_error() or "")
        assert seen == ["/home/u/.local/bin/agy"]

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    @pytest.mark.parametrize("version", ["1.2.15", "1.4.9", "unknown"])
    def test_supported_or_unknown_version_passes(self, monkeypatch, version):
        monkeypatch.setattr(antigravity, "agent_version", lambda _binary: version)

        assert antigravity.minimum_version_error() is None


class TestModelNames:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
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

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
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

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_catalog_keeps_first_endpoint_for_a_shared_name(self):
        state = _state(gemini_models=["system.ai.gemini-3-8-flash", "databricks-gemini-3-8-flash"])

        assert antigravity.model_catalog(state) == {
            "gemini-3.8-flash": "system.ai.gemini-3-8-flash"
        }

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_catalog_under_provider_is_the_pinned_target(self):
        state = _state(**{antigravity.PROVIDER_MODEL_STATE_KEY: "gemini-3.1-pro-preview"})

        assert antigravity.model_catalog(state, "cat.sch.svc") == {
            "gemini-3.1-pro-preview": "gemini-3.1-pro-preview"
        }

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_catalog_empty_without_gemini_models(self):
        assert antigravity.model_catalog({"workspace": WS}) == {}

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_default_model_is_newest_databricks_model(self):
        assert antigravity.default_model(_state()) == "system.ai.gemini-4-argon"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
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

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_unknown_launch_model_is_actionable(self):
        catalog = antigravity.model_catalog(_state())

        with pytest.raises(RuntimeError, match="not configured.*ug configure --agent antigravity"):
            antigravity._resolve_launch_model("system.ai.claude-sonnet-5-5", catalog)


class TestRequestRewrites:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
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

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_leaves_unknown_model_and_other_paths_alone(self):
        catalog = {"gemini-3.8-flash": "system.ai.gemini-3-8-flash"}
        unknown = "/ai-gateway/gemini/v1beta/models/other:generateContent"

        assert antigravity.rewrite_model_path(unknown, catalog) == unknown
        assert antigravity.rewrite_model_path("/ai-gateway/gemini/v1beta/x", catalog) == (
            "/ai-gateway/gemini/v1beta/x"
        )

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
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

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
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

    @pytest.mark.owner(test_owner=TestOwner.ANDY_XU_DB)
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

    @pytest.mark.owner(test_owner=TestOwner.ANDY_XU_DB)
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

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_keeps_non_json_bodies(self):
        assert antigravity.rewrite_request_body("/ai-gateway/gemini/x", b"not json") == b"not json"


class TestProxyHeaders:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_user_agent_identifies_antigravity(self, monkeypatch):
        monkeypatch.setattr(antigravity, "agent_version", lambda _binary: "1.4.9")

        headers = antigravity.proxy_headers(None)

        assert "antigravity/1.4.9" in headers["User-Agent"]
        assert MODEL_PROVIDER_SERVICE_HEADER not in headers

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_provider_routes_by_header(self):
        headers = antigravity.proxy_headers("cat.sch.svc")

        assert headers[MODEL_PROVIDER_SERVICE_HEADER] == "cat.sch.svc"


class TestRuntimeEnv:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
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

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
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
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_variant_belongs_to_the_longest_matching_name(self):
        catalog = {"gemini-3.5-flash": "a", "gemini-3.5-flash-lite": "b"}

        assert antigravity._catalog_name("gemini-3.5-flash-lite-high", catalog) == (
            "gemini-3.5-flash-lite"
        )
        assert antigravity._catalog_name("gemini-3.5-flash-high", catalog) == "gemini-3.5-flash"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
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

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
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

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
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

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_falls_back_to_the_name_when_listing_fails(self, monkeypatch):
        def fail(argv, **kwargs):
            raise OSError("boom")

        monkeypatch.setattr(antigravity.subprocess_cross_os, "run", fail)

        assert antigravity._selection_id("agy", {}, "gemini-3.8-flash") == "gemini-3.8-flash"


class TestWriteToolConfig:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_declares_downloaded_skills_dir_with_absolute_path(self, monkeypatch, tmp_path):
        monkeypatch.setattr(antigravity, "UG_AGENTS_SKILLS_DIR", tmp_path / ".agents" / "skills")

        state = antigravity.write_tool_config(_state(), "system.ai.gemini-4-argon")

        written = json.loads(antigravity.AGY_SKILLS_CONFIG_PATH.read_text())
        assert written == {"entries": [{"path": str(tmp_path / ".agents" / "skills")}]}
        assert state["managed_configs"]["antigravity"] == {"keys": ["entries"]}

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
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

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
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

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_revert_deletes_a_file_ug_created_when_nothing_else_was_added(self):
        antigravity.write_tool_config(_state(), None)
        assert antigravity.AGY_SKILLS_CREATED_MARKER.exists()

        assert antigravity.revert_skills_config() is True

        assert not antigravity.AGY_SKILLS_CONFIG_PATH.exists()
        assert not antigravity.AGY_SKILLS_CREATED_MARKER.exists()

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_revert_keeps_a_file_ug_created_once_the_user_adds_to_it(self):
        antigravity.write_tool_config(_state(), None)
        config = json.loads(antigravity.AGY_SKILLS_CONFIG_PATH.read_text())
        config["entries"].append({"path": "/later"})
        antigravity.AGY_SKILLS_CONFIG_PATH.write_text(json.dumps(config))

        antigravity.revert_skills_config()

        assert json.loads(antigravity.AGY_SKILLS_CONFIG_PATH.read_text()) == {
            "entries": [{"path": "/later"}]
        }

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_provider_persists_routing_and_target(self):
        state = antigravity.write_tool_config(
            _state(), "gemini-3.1-pro-preview", provider="cat.sch.svc"
        )

        assert state["provider_services"]["antigravity"] == "cat.sch.svc"
        assert antigravity.persisted_provider_model(state) == "gemini-3.1-pro-preview"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_databricks_model_is_not_persisted(self):
        state = antigravity.write_tool_config(_state(), "system.ai.gemini-3-8-flash")

        assert antigravity.persisted_provider_model(state) is None


class TestMcpConfig:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_stdio_entry_matches_agy_mcp_add(self):
        assert antigravity.build_mcp_server_entry(["/bin/ug", "mcp-proxy", "--url", "u"]) == {
            "command": "/bin/ug",
            "args": ["mcp-proxy", "--url", "u"],
            "disabled": False,
        }

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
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

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_batched_writer_reports_removed_names(self):
        antigravity.write_user_mcp_servers({"a": {"command": "x"}, "b": {"command": "y"}}, set())

        removed = antigravity.write_user_mcp_servers({}, {"a", "missing"})

        assert removed == {"a"}


class TestLaunch:
    def _launch(self, monkeypatch, state, tool_args, options=None):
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

    @pytest.mark.owner(test_owner=TestOwner.MASONC08)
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
        captured = self._launch(monkeypatch, _state(gemini_models=models), ["-p", "hi"])

        assert captured["argv"] == ["/opt/bin/agy", "--model", selection, "-p", "hi"]
        env = captured["env"]
        assert env["AGY_LLM_GATEWAY_URL"] == "http://127.0.0.1:4321/ai-gateway/gemini"
        assert env["AGY_LLM_GATEWAY_API_KEY"] == captured["proxy"]["session_secret"]
        assert env["AGY_LLM_GATEWAY_MODELS"].split(",")[0] == expected
        assert captured["proxy"]["allowed_path_prefixes"] == ("/ai-gateway/gemini/",)
        assert captured["proxy"]["workspace"] == WS

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_ug_model_option_selects_and_leads_the_catalog(self, monkeypatch):
        captured = self._launch(
            monkeypatch,
            _state(),
            [],
            LaunchOptions(user_pinned_model="system.ai.gemini-3-8-flash"),
        )

        assert captured["argv"] == ["/opt/bin/agy", "--model", "gemini-3.8-flash"]
        assert captured["env"]["AGY_LLM_GATEWAY_MODELS"].split(",")[0] == "gemini-3.8-flash"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_forwarded_databricks_model_arg_is_renamed(self, monkeypatch):
        captured = self._launch(monkeypatch, _state(), ["--model", "system.ai.gemini-3-1-pro"])

        assert captured["argv"] == ["/opt/bin/agy", "--model", "gemini-3.1-pro-low-thinking"]
        assert captured["env"]["AGY_LLM_GATEWAY_MODELS"].split(",")[0] == "gemini-3.1-pro-preview"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_variant_selects_its_model_first(self, monkeypatch):
        captured = self._launch(monkeypatch, _state(), ["--model", "gemini-3.8-flash-high"])

        assert captured["argv"] == ["/opt/bin/agy", "--model", "gemini-3.8-flash-high"]
        assert captured["env"]["AGY_LLM_GATEWAY_MODELS"].split(",")[0] == "gemini-3.8-flash"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_preview_tier_launches_and_leads_the_catalog(self, monkeypatch):
        captured = self._launch(monkeypatch, _state(), ["--model", "gemini-3.1-pro-low-thinking"])

        assert captured["argv"] == ["/opt/bin/agy", "--model", "gemini-3.1-pro-low-thinking"]
        assert captured["env"]["AGY_LLM_GATEWAY_MODELS"].split(",")[0] == "gemini-3.1-pro-preview"

    @pytest.mark.owner(test_owner=TestOwner.MASONC08)
    @pytest.mark.parametrize("model", [None, "system.ai.gemini-3-8-flash"])
    def test_subcommands_run_without_model(self, monkeypatch, model):
        captured = self._launch(
            monkeypatch, _state(), ["mcp", "list"], LaunchOptions(user_pinned_model=model)
        )

        assert captured["argv"] == ["/opt/bin/agy", "mcp", "list"]

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_provider_launch_routes_to_pinned_target(self, monkeypatch):
        state = _state(
            provider_services={"antigravity": "cat.sch.svc"},
            **{antigravity.PROVIDER_MODEL_STATE_KEY: "gemini-3.1-pro-preview"},
        )

        captured = self._launch(monkeypatch, state, [])

        assert captured["argv"] == ["/opt/bin/agy", "--model", "gemini-3.1-pro-low-thinking"]
        assert captured["env"]["AGY_LLM_GATEWAY_MODELS"] == "gemini-3.1-pro-preview"
        assert captured["proxy"]["added_headers"][MODEL_PROVIDER_SERVICE_HEADER] == "cat.sch.svc"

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

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_spawn_failure_stops_the_proxy(self, monkeypatch):
        proxy = self._failing_launch(monkeypatch, popen_error=OSError("exec format error"))

        with pytest.raises(OSError, match="exec format error"):
            antigravity.launch(_state(), [], options=LaunchOptions())

        self._assert_proxy_stopped(*proxy)

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_nonzero_exit_is_returned_and_stops_the_proxy(self, monkeypatch):
        proxy = self._failing_launch(monkeypatch, wait=[3])

        with pytest.raises(SystemExit) as exc:
            antigravity.launch(_state(), [], options=LaunchOptions())

        assert exc.value.code == 3
        self._assert_proxy_stopped(*proxy)

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_ctrl_c_keeps_the_proxy_up_until_agy_exits(self, monkeypatch):
        server, cache, client = self._failing_launch(monkeypatch, wait=[KeyboardInterrupt, 130])

        with pytest.raises(SystemExit) as exc:
            antigravity.launch(_state(), [], options=LaunchOptions())

        assert exc.value.code == 130
        self._assert_proxy_stopped(server, cache, client)

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_no_gemini_models_is_actionable(self):
        with pytest.raises(RuntimeError, match="No Gemini model is available"):
            antigravity.launch({"workspace": WS}, [], options=LaunchOptions())


class TestEarlyHeadersSetting:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_defaults_to_thirty_seconds(self, monkeypatch):
        monkeypatch.delenv(antigravity.EARLY_HEADERS_ENV, raising=False)
        assert antigravity.early_headers_after_s() == 30.0

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_env_overrides_and_zero_disables(self, monkeypatch):
        monkeypatch.setenv(antigravity.EARLY_HEADERS_ENV, "12.5")
        assert antigravity.early_headers_after_s() == 12.5
        monkeypatch.setenv(antigravity.EARLY_HEADERS_ENV, "0")
        assert antigravity.early_headers_after_s() == 0

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_garbage_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv(antigravity.EARLY_HEADERS_ENV, "soon")
        assert antigravity.early_headers_after_s() == 30.0
