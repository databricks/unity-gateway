"""Tests for agents/omp.py."""

from __future__ import annotations

import io
import json
import shlex
import urllib.error
from unittest.mock import MagicMock, patch

import pytest
import yaml

from ucode.agents import omp
from ucode.agents.args import LaunchOptions
from ucode.telemetry import client_platform

WS = "https://example.databricks.com"


@pytest.fixture(autouse=True)
def _stub_model_metadata(monkeypatch):
    monkeypatch.setattr(omp, "fetch_model_metadata", lambda ws, token, model_ids: {})


def _base_urls() -> dict[str, str]:
    return {
        "claude": f"{WS}/ai-gateway/anthropic",
        "openai": f"{WS}/ai-gateway/codex/v1",
        "gemini": f"{WS}/ai-gateway/gemini/v1beta",
        "oss": f"{WS}/ai-gateway/mlflow/v1",
    }


def _empty() -> dict:
    return {
        "claude_models": {},
        "codex_models": [],
        "gemini_models": [],
        "oss_models": [],
    }


def _overlay(token: str = "tok", *, model_metadata=None, **kwargs):
    bundle = {**_empty(), **kwargs}
    return omp.render_overlay(
        token,
        _base_urls(),
        bundle["claude_models"],
        bundle["codex_models"],
        bundle["gemini_models"],
        bundle["oss_models"],
        model_metadata=model_metadata,
    )


class TestOmpSpec:
    def test_spec_metadata_and_paths(self):
        assert omp.SPEC["binary"] == "omp"
        assert omp.SPEC["package"] == "@oh-my-pi/pi-coding-agent"
        assert omp.SPEC["display"] == "Oh My Pi"
        assert omp.SPEC["config_path"].name == "models.yml"
        assert omp.SPEC["config_path"].parent.name == "agent"
        assert omp.OMP_UCODE_HOME in omp.SPEC["config_path"].parents
        assert omp.PROVIDER_KEYS == [["providers", name] for name in omp.PROVIDER_NAMES]
        assert omp.configured_paths({}) == [str(omp.OMP_MODELS_PATH), str(omp.OMP_CONFIG_PATH)]


class TestRenderOverlay:
    def test_no_providers_when_no_models(self):
        overlay, keys = _overlay()
        assert overlay == {}
        assert keys == []

    def test_never_emits_root_model_key(self):
        overlay, _ = _overlay(
            claude_models={"sonnet": "claude-sonnet"},
            codex_models=["gpt-5"],
            gemini_models=["gemini-2"],
            oss_models=["system.ai.glm-5-3-flash"],
        )
        assert "model" not in overlay

    def test_claude_provider_config_prevents_oauth_shaping_and_strict_tools(self):
        overlay, keys = _overlay(claude_models={"opus": "claude-opus", "sonnet": "claude-sonnet"})
        provider = overlay["providers"]["databricks-claude"]
        assert provider["api"] == "anthropic-messages"
        assert provider["baseUrl"] == f"{WS}/ai-gateway/anthropic"
        # Critical for omp v19.4.0: without auth='apiKey', omp impersonates claude-cli UA.
        assert provider["auth"] == "apiKey"
        assert provider["authHeader"] is True
        assert provider["disableStrictTools"] is True
        assert provider["compat"] == {
            "supportsEagerToolInputStreaming": False,
            "supportsSamplingParams": False,
        }
        assert provider["models"] == [{"id": "claude-opus"}, {"id": "claude-sonnet"}]
        assert ["providers", "databricks-claude"] in keys

    def test_openai_and_gemini_providers(self):
        overlay, keys = _overlay(codex_models=["gpt-5"], gemini_models=["gemini-2"])
        openai_provider = overlay["providers"]["databricks-openai"]
        gemini_provider = overlay["providers"]["databricks-gemini"]

        assert openai_provider["api"] == "openai-responses"
        assert openai_provider["baseUrl"] == f"{WS}/ai-gateway/codex/v1"
        assert openai_provider["authHeader"] is True
        assert "compat" not in openai_provider
        assert openai_provider["models"] == [{"id": "gpt-5"}]

        assert gemini_provider["api"] == "google-generative-ai"
        assert gemini_provider["baseUrl"] == f"{WS}/ai-gateway/gemini/v1beta"
        assert gemini_provider["authHeader"] is True
        assert "compat" not in gemini_provider
        assert gemini_provider["models"] == [{"id": "gemini-2"}]

        assert ["providers", "databricks-openai"] in keys
        assert ["providers", "databricks-gemini"] in keys

    def test_user_agent_and_request_tags_and_no_yaml_anchors(self, monkeypatch):
        tags = '{"team":"infra"}'
        monkeypatch.setenv("AI_GATEWAY_REQUEST_TAGS", tags)
        monkeypatch.setattr(omp, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(omp, "_version", lambda: "19.4.0")

        overlay, _ = _overlay(
            claude_models={"sonnet": "claude-sonnet"},
            codex_models=["gpt-5"],
            gemini_models=["gemini-2"],
            oss_models=["system.ai.glm-5-3-flash"],
        )
        expected_ua = f"ucode/0.1.0 omp/19.4.0 {client_platform()}"
        for name in omp.PROVIDER_NAMES:
            headers = overlay["providers"][name]["headers"]
            assert headers["User-Agent"] == expected_ua
            assert headers["Databricks-Ai-Gateway-Request-Tags"] == tags

        dumped = yaml.safe_dump(overlay, sort_keys=False)
        assert "&id" not in dumped
        assert "*id" not in dumped

    def test_request_tags_absent_when_unset(self, monkeypatch):
        monkeypatch.delenv("AI_GATEWAY_REQUEST_TAGS", raising=False)
        overlay, _ = _overlay(claude_models={"sonnet": "claude-sonnet"})
        headers = overlay["providers"]["databricks-claude"]["headers"]
        assert "Databricks-Ai-Gateway-Request-Tags" not in headers

    def test_model_metadata_populates_cost_limits_input_without_yaml_anchors(self):
        shared_meta = {
            "contextWindow": 1_000_000,
            "maxTokens": 128_000,
            "input": ["text", "image"],
            "cost": {"input": 4.0, "output": 20.0, "cacheRead": 0.2, "cacheWrite": 5.0},
        }
        overlay, _ = _overlay(
            claude_models={
                "opus": "system.ai.claude-opus-5-5",
                "sonnet": "system.ai.claude-sonnet-5-5",
            },
            codex_models=["system.ai.gpt-5-4"],
            gemini_models=["system.ai.gemini-4-neon"],
            model_metadata={
                "system.ai.claude-opus-5-5": shared_meta,
                "system.ai.claude-sonnet-5-5": shared_meta,
                "system.ai.gpt-5-4": {
                    "contextWindow": 1_050_000,
                    "maxTokens": 128_000,
                    "input": ["text", "image"],
                    "cost": {"input": 2.5, "output": 15.0, "cacheRead": 0.25, "cacheWrite": 0.0},
                },
                "system.ai.gemini-4-neon": {
                    "contextWindow": 1_048_576,
                    "maxTokens": 1_048_576,
                    "input": ["text", "image"],
                    "cost": {"input": 3.0, "output": 15.0, "cacheRead": 0.15, "cacheWrite": 0.0},
                },
            },
        )
        opus = overlay["providers"]["databricks-claude"]["models"][0]
        assert opus == {
            "id": "system.ai.claude-opus-5-5",
            "contextWindow": 1_000_000,
            "maxTokens": 128_000,
            "input": ["text", "image"],
            "cost": {"input": 4.0, "output": 20.0, "cacheRead": 0.2, "cacheWrite": 5.0},
        }
        gpt = overlay["providers"]["databricks-openai"]["models"][0]
        assert gpt["cost"] == {
            "input": 2.5,
            "output": 15.0,
            "cacheRead": 0.25,
            "cacheWrite": 0.0,
        }
        dumped = yaml.safe_dump(overlay, sort_keys=False)
        assert "&id" not in dumped
        assert "*id" not in dumped


class TestResolveModelSelectorAndExplicitModel:
    _STATE = {
        "claude_models": {
            "opus": "system.ai.claude-opus-4-6",
            "sonnet": "system.ai.claude-sonnet-4-6",
        },
        "codex_models": ["system.ai.gpt-5-4"],
        "gemini_models": ["system.ai.gemini-3-flash"],
    }

    def test_resolve_model_selector_prefixes_known_families(self):
        assert (
            omp._resolve_model_selector(
                "system.ai.claude-sonnet-4-6",
                self._STATE["claude_models"],
                self._STATE["codex_models"],
                self._STATE["gemini_models"],
            )
            == "databricks-claude/system.ai.claude-sonnet-4-6"
        )
        assert (
            omp._resolve_model_selector(
                "system.ai.gpt-5-4",
                self._STATE["claude_models"],
                self._STATE["codex_models"],
                self._STATE["gemini_models"],
            )
            == "databricks-openai/system.ai.gpt-5-4"
        )
        assert (
            omp._resolve_model_selector(
                "system.ai.gemini-3-flash",
                self._STATE["claude_models"],
                self._STATE["codex_models"],
                self._STATE["gemini_models"],
            )
            == "databricks-gemini/system.ai.gemini-3-flash"
        )
        assert (
            omp._resolve_model_selector(
                "system.ai.gpt-5-4:high",
                self._STATE["claude_models"],
                self._STATE["codex_models"],
                self._STATE["gemini_models"],
            )
            == "databricks-openai/system.ai.gpt-5-4:high"
        )
        assert omp._resolve_model_selector("custom/model", {}, [], []) == "custom/model"

    def test_resolve_explicit_model_accepts_bare_prefixed_and_thinking_suffix(self):
        assert (
            omp.resolve_explicit_model("system.ai.claude-opus-4-6", self._STATE)
            == "databricks-claude/system.ai.claude-opus-4-6"
        )
        assert (
            omp.resolve_explicit_model("system.ai.gpt-5-4:high", self._STATE)
            == "databricks-openai/system.ai.gpt-5-4:high"
        )
        assert (
            omp.resolve_explicit_model("databricks-gemini/system.ai.gemini-3-flash", self._STATE)
            == "databricks-gemini/system.ai.gemini-3-flash"
        )
        assert (
            omp.resolve_explicit_model("anthropic/claude-3-7-sonnet", self._STATE)
            == "anthropic/claude-3-7-sonnet"
        )

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "   ",
            "unknown-model",
            "/model",
            "provider/",
            "databricks-claude/missing",
            "databricks-openai/system.ai.claude-opus-4-6",
            "databricks-gemini/missing",
        ],
    )
    def test_resolve_explicit_model_rejects_invalid_inputs(self, bad):
        with pytest.raises(RuntimeError):
            omp.resolve_explicit_model(bad, self._STATE)


class TestOmpDefaultModel:
    def test_precedence_and_pi_isolation(self):
        assert (
            omp.default_model(
                {
                    "pi_default_model": "pi-should-not-win",
                    "pi_models": ["pi-only"],
                    "claude_models": {"sonnet": "s", "opus": "o", "haiku": "h"},
                    "codex_models": ["gpt-5"],
                    "gemini_models": ["gemini-2"],
                }
            )
            == "o"
        )
        assert omp.default_model({"claude_models": {"sonnet": "s", "haiku": "h"}}) == "s"
        assert omp.default_model({"claude_models": {"haiku": "h"}}) == "h"
        assert omp.default_model({"codex_models": ["gpt-5"], "gemini_models": ["g"]}) == "gpt-5"
        assert omp.default_model({"gemini_models": ["g"]}) == "g"
        assert omp.default_model({"pi_default_model": "pi-only", "pi_models": ["m"]}) is None
        assert omp.default_model({}) is None


class TestBuildOmpApiKey:
    def test_posix_quoted_command_without_force_refresh(self, monkeypatch):
        monkeypatch.setattr("ucode.databricks.shutil.which", lambda command: f"/tools/{command}")
        api_key = omp.build_omp_api_key({"workspace": WS, "profile": "my prof", "use_pat": True})
        assert api_key.startswith("!")
        assert "--force-refresh" not in api_key
        assert shlex.split(api_key[1:]) == [
            "/tools/ug",
            "auth-token",
            "--host",
            WS,
            "--profile",
            "my prof",
            "--use-pat",
        ]

    def test_windows_executable_path_survives_bash(self, monkeypatch):
        ug_exe = r"C:\Program Files\O'Brien\ug.exe"
        monkeypatch.setattr("ucode.databricks.platform.system", lambda: "Windows")
        monkeypatch.setattr("ucode.databricks.shutil.which", lambda command: ug_exe)
        api_key = omp.build_omp_api_key({"workspace": WS})
        assert api_key.startswith("!")
        assert shlex.split(api_key[1:]) == [ug_exe, "auth-token", "--host", WS]


class TestWriteToolConfig:
    def _state(self, **overrides) -> dict:
        state = {
            "workspace": WS,
            "base_urls": {"omp": _base_urls()},
            "claude_models": {"sonnet": "claude-sonnet"},
            "codex_models": ["gpt-5"],
            "gemini_models": [],
            "managed_configs": {},
        }
        state.update(overrides)
        return state

    def test_writes_models_and_config_yaml_without_plaintext_token(self, tmp_path, monkeypatch):
        with (
            patch("ucode.agents.omp.get_databricks_token", return_value="dapi-secret"),
            patch("ucode.agents.omp.save_state"),
        ):
            state, token = omp.write_tool_config(self._state(), "claude-sonnet")

        assert token == "dapi-secret"
        assert "dapi-secret" not in omp.OMP_MODELS_PATH.read_text(encoding="utf-8")
        assert "dapi-secret" not in omp.OMP_CONFIG_PATH.read_text(encoding="utf-8")

        models_doc = yaml.safe_load(omp.OMP_MODELS_PATH.read_text(encoding="utf-8"))
        assert "model" not in models_doc
        assert models_doc["providers"]["databricks-claude"]["auth"] == "apiKey"
        assert models_doc["providers"]["databricks-claude"]["apiKey"].startswith("!")
        assert "databricks-openai" in models_doc["providers"]

        config_doc = yaml.safe_load(omp.OMP_CONFIG_PATH.read_text(encoding="utf-8"))
        assert config_doc["modelRoles"]["default"] == "databricks-claude/claude-sonnet"
        assert "omp" in state["managed_configs"]

    def test_removes_stale_and_legacy_providers_and_preserves_user_entries(self):
        omp.OMP_MODELS_PATH.parent.mkdir(parents=True, exist_ok=True)
        omp.OMP_MODELS_PATH.write_text(
            yaml.safe_dump(
                {
                    "providers": {
                        "databricks-claude": {"old": True},
                        "databricks-anthropic": {"api": "anthropic-messages"},
                        "databricks-codex": {"api": "openai-responses"},
                        "databricks-oss": {"api": "openai-completions"},
                        "user-custom": {"baseUrl": "https://user.example"},
                    }
                }
            ),
            encoding="utf-8",
        )
        omp.OMP_CONFIG_PATH.write_text(
            yaml.safe_dump({"theme": "nord", "modelRoles": {"smol": "user/fast"}}),
            encoding="utf-8",
        )

        with patch("ucode.agents.omp.save_state"):
            omp.write_tool_config(self._state(), "claude-sonnet", token="tok")

        assert omp.OMP_MODELS_BACKUP_PATH.exists()
        assert omp.OMP_CONFIG_BACKUP_PATH.exists()

        models_doc = yaml.safe_load(omp.OMP_MODELS_PATH.read_text(encoding="utf-8"))
        providers = models_doc["providers"]
        assert "old" not in providers["databricks-claude"]
        assert "databricks-oss" not in providers
        for legacy in omp.LEGACY_PROVIDER_NAMES:
            assert legacy not in providers
        assert providers["user-custom"] == {"baseUrl": "https://user.example"}

        config_doc = yaml.safe_load(omp.OMP_CONFIG_PATH.read_text(encoding="utf-8"))
        assert config_doc["theme"] == "nord"
        assert config_doc["modelRoles"] == {
            "smol": "user/fast",
            "default": "databricks-claude/claude-sonnet",
        }

    def test_preserves_corrupt_or_non_mapping_yaml_with_warning(self, capsys):
        omp.OMP_MODELS_PATH.parent.mkdir(parents=True, exist_ok=True)
        omp.OMP_MODELS_PATH.write_text("{{{not: [valid", encoding="utf-8")
        omp.OMP_CONFIG_PATH.write_text("- not-a-mapping\n", encoding="utf-8")

        with patch("ucode.agents.omp.save_state"):
            omp.write_tool_config(self._state(), "claude-sonnet", token="tok")

        assert omp.OMP_MODELS_PATH.read_text(encoding="utf-8") == "{{{not: [valid"
        assert omp.OMP_CONFIG_PATH.read_text(encoding="utf-8") == "- not-a-mapping\n"
        out = capsys.readouterr().out
        assert "Skipping" in out

    def test_resets_non_dict_providers_and_falls_back_to_build_pi_base_urls(self):
        omp.OMP_MODELS_PATH.parent.mkdir(parents=True, exist_ok=True)
        omp.OMP_MODELS_PATH.write_text("providers: not-a-dict\n", encoding="utf-8")

        state = self._state(base_urls={})
        with patch("ucode.agents.omp.save_state"):
            omp.write_tool_config(state, "custom/passthrough", token="tok")

        models_doc = yaml.safe_load(omp.OMP_MODELS_PATH.read_text(encoding="utf-8"))
        assert (
            models_doc["providers"]["databricks-claude"]["baseUrl"] == f"{WS}/ai-gateway/anthropic"
        )
        config_doc = yaml.safe_load(omp.OMP_CONFIG_PATH.read_text(encoding="utf-8"))
        assert config_doc["modelRoles"]["default"] == "custom/passthrough"

    def test_configure_persists_thinking_suffix_default_role(self):
        state = self._state(codex_models=["system.ai.gpt-5-4"])
        with patch("ucode.agents.omp.save_state"):
            omp.write_tool_config(state, "system.ai.gpt-5-4:high", token="tok")

        config_doc = yaml.safe_load(omp.OMP_CONFIG_PATH.read_text(encoding="utf-8"))
        assert config_doc["modelRoles"]["default"] == "databricks-openai/system.ai.gpt-5-4:high"

    def test_preserve_existing_default_keeps_existing_role_and_initializes_missing(self):
        with patch("ucode.agents.omp.save_state"):
            omp.write_tool_config(
                self._state(), "claude-sonnet", token="tok", preserve_existing_default=True
            )
        config_doc = yaml.safe_load(omp.OMP_CONFIG_PATH.read_text(encoding="utf-8"))
        assert config_doc["modelRoles"]["default"] == "databricks-claude/claude-sonnet"

        omp.OMP_CONFIG_PATH.write_text(
            yaml.safe_dump({"theme": "nord", "modelRoles": {"default": "user/custom-default"}}),
            encoding="utf-8",
        )
        with patch("ucode.agents.omp.save_state"):
            omp.write_tool_config(
                self._state(), "gpt-5", token="tok", preserve_existing_default=True
            )
        config_doc = yaml.safe_load(omp.OMP_CONFIG_PATH.read_text(encoding="utf-8"))
        assert config_doc["theme"] == "nord"
        assert config_doc["modelRoles"]["default"] == "user/custom-default"

    def test_populates_gateway_model_metadata_and_caches_in_state(self, monkeypatch):
        metadata = {
            "system.ai.claude-sonnet-4-6": {
                "contextWindow": 1_000_000,
                "maxTokens": 128_000,
                "input": ["text", "image"],
                "cost": {"input": 3.0, "output": 15.0, "cacheRead": 0.3, "cacheWrite": 3.75},
            },
            "system.ai.gpt-5": {
                "contextWindow": 272_000,
                "maxTokens": 128_000,
                "input": ["text", "image"],
                "cost": {"input": 1.25, "output": 10.0, "cacheRead": 0.125, "cacheWrite": 0.0},
            },
        }
        monkeypatch.setattr(omp, "fetch_model_metadata", lambda ws, tok, ids: metadata)
        state = self._state(
            claude_models={"sonnet": "system.ai.claude-sonnet-4-6"},
            codex_models=["system.ai.gpt-5"],
        )
        with patch("ucode.agents.omp.save_state"):
            state, _ = omp.write_tool_config(state, "system.ai.claude-sonnet-4-6", token="tok")

        models_doc = yaml.safe_load(omp.OMP_MODELS_PATH.read_text(encoding="utf-8"))
        assert models_doc["providers"]["databricks-claude"]["models"] == [
            {
                "id": "system.ai.claude-sonnet-4-6",
                "contextWindow": 1_000_000,
                "maxTokens": 128_000,
                "input": ["text", "image"],
                "cost": {"input": 3.0, "output": 15.0, "cacheRead": 0.3, "cacheWrite": 3.75},
            }
        ]
        assert models_doc["providers"]["databricks-openai"]["models"] == [
            {
                "id": "system.ai.gpt-5",
                "contextWindow": 272_000,
                "maxTokens": 128_000,
                "input": ["text", "image"],
                "cost": {"input": 1.25, "output": 10.0, "cacheRead": 0.125, "cacheWrite": 0.0},
            }
        ]
        assert state["omp_model_metadata"]["system.ai.claude-sonnet-4-6"]["cost"]["input"] == 3.0

    def test_preserves_cached_metadata_when_gateway_fetch_fails(self, monkeypatch):
        monkeypatch.setattr(omp, "fetch_model_metadata", lambda ws, tok, ids: {})
        cached = {
            "claude-sonnet": {
                "contextWindow": 1_000_000,
                "maxTokens": 128_000,
                "input": ["text", "image"],
                "cost": {"input": 3.0, "output": 15.0, "cacheRead": 0.3, "cacheWrite": 3.75},
            }
        }
        state = self._state(omp_model_metadata=cached)
        with patch("ucode.agents.omp.save_state"):
            state, _ = omp.write_tool_config(state, "claude-sonnet", token="tok")

        models_doc = yaml.safe_load(omp.OMP_MODELS_PATH.read_text(encoding="utf-8"))
        assert models_doc["providers"]["databricks-claude"]["models"][0]["cost"]["input"] == 3.0
        assert state["omp_model_metadata"] == cached


class TestBuildRuntimeEnvAndLaunch:
    def test_build_runtime_env_isolates_agent_dir_and_pops_profile_overrides(self, monkeypatch):
        monkeypatch.setenv("HOME", "/real-home")
        monkeypatch.setenv("OMP_PROFILE", "personal")
        monkeypatch.setenv("PI_PROFILE", "personal")
        monkeypatch.setenv("PI_CONFIG_DIR", ".custom")
        monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/etc/ssl/corp.pem")
        monkeypatch.delenv("OMP_SKIP_SETUP", raising=False)

        env = omp.build_runtime_env()

        assert env["PI_CODING_AGENT_DIR"] == str(omp.OMP_AGENT_DIR)
        assert env["OMP_SKIP_SETUP"] == "1"
        assert env["HOME"] == "/real-home"
        assert env["NODE_EXTRA_CA_CERTS"] == "/etc/ssl/corp.pem"
        for key in ("OMP_PROFILE", "PI_PROFILE", "PI_CONFIG_DIR"):
            assert key not in env
        assert "OAUTH_TOKEN" not in env

    def test_build_runtime_env_respects_explicit_omp_skip_setup_override(self, monkeypatch):
        monkeypatch.setenv("OMP_SKIP_SETUP", "0")

        env = omp.build_runtime_env()

        assert env["OMP_SKIP_SETUP"] == "0"

    def test_launch_raises_when_no_models_available(self):
        with pytest.raises(RuntimeError, match="No Oh My Pi model"):
            omp.launch(
                {"workspace": WS},
                [],
                options=LaunchOptions(),
            )

    def test_launch_injects_resolved_model_and_calls_exec_or_spawn(self, monkeypatch):
        monkeypatch.setattr(omp, "resolve_binary", lambda: "/opt/bin/omp")
        monkeypatch.setattr(omp, "get_databricks_token", lambda *a, **kw: "tok")
        monkeypatch.setattr(omp, "save_state", lambda s: None)
        calls: list[tuple[list[str], dict[str, str] | None]] = []
        monkeypatch.setattr(
            omp,
            "exec_or_spawn",
            lambda argv, *, env=None: calls.append((argv, env)),
        )

        state = {
            "workspace": WS,
            "claude_models": {"opus": "system.ai.claude-opus-4-6"},
            "codex_models": ["system.ai.gpt-5-4"],
            "gemini_models": [],
            "managed_configs": {},
        }
        omp.launch(
            state,
            ["--print", "--", "hello"],
            options=LaunchOptions(user_pinned_model="system.ai.gpt-5-4"),
        )

        assert len(calls) == 1
        argv, env = calls[0]
        assert argv == [
            "/opt/bin/omp",
            "--print",
            "--model",
            "databricks-openai/system.ai.gpt-5-4",
            "--",
            "hello",
        ]
        assert env is not None
        assert env["PI_CODING_AGENT_DIR"] == str(omp.OMP_AGENT_DIR)

    def test_launch_preserves_existing_model_flag_in_tool_args(self, monkeypatch):
        monkeypatch.setattr(omp, "resolve_binary", lambda: None)
        monkeypatch.setattr(omp, "get_databricks_token", lambda *a, **kw: "tok")
        monkeypatch.setattr(omp, "save_state", lambda s: None)
        calls: list[list[str]] = []
        monkeypatch.setattr(omp, "exec_or_spawn", lambda argv, *, env=None: calls.append(argv))

        state = {
            "workspace": WS,
            "claude_models": {"opus": "system.ai.claude-opus-4-6"},
            "codex_models": [],
            "gemini_models": [],
            "managed_configs": {},
        }
        omp.launch(
            state,
            ["--model", "databricks-claude/system.ai.claude-opus-4-6", "-p", "hi"],
            options=LaunchOptions(user_pinned_model="databricks-claude/system.ai.claude-opus-4-6"),
        )

        assert calls == [
            ["omp", "--model", "databricks-claude/system.ai.claude-opus-4-6", "-p", "hi"]
        ]

    def test_launch_skips_reconfigure_when_already_configured(self, monkeypatch):
        monkeypatch.setattr(omp, "resolve_binary", lambda: "/opt/bin/omp")
        write_spy = MagicMock(side_effect=AssertionError("must not reconfigure on launch"))
        monkeypatch.setattr(omp, "write_tool_config", write_spy)
        calls: list[list[str]] = []
        monkeypatch.setattr(omp, "exec_or_spawn", lambda argv, *, env=None: calls.append(argv))

        state = {
            "workspace": WS,
            "claude_models": {"opus": "system.ai.claude-opus-4-6"},
            "codex_models": ["system.ai.gpt-5-4"],
            "gemini_models": [],
            "managed_configs": {},
        }
        omp.launch(
            state,
            ["--", "hello"],
            options=LaunchOptions(
                user_pinned_model="system.ai.gpt-5-4:high",
                already_configured=True,
            ),
        )

        write_spy.assert_not_called()
        assert calls == [
            [
                "/opt/bin/omp",
                "--model",
                "databricks-openai/system.ai.gpt-5-4:high",
                "--",
                "hello",
            ]
        ]

    def test_direct_launch_with_pinned_model_preserves_existing_default_role(self, monkeypatch):
        monkeypatch.setattr(omp, "resolve_binary", lambda: "/opt/bin/omp")
        monkeypatch.setattr(omp, "get_databricks_token", lambda *a, **kw: "tok")
        monkeypatch.setattr(omp, "save_state", lambda s: None)
        calls: list[list[str]] = []
        monkeypatch.setattr(omp, "exec_or_spawn", lambda argv, *, env=None: calls.append(argv))
        omp.OMP_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        omp.OMP_CONFIG_PATH.write_text(
            yaml.safe_dump(
                {"modelRoles": {"default": "databricks-claude/system.ai.claude-opus-4-6"}}
            ),
            encoding="utf-8",
        )

        state = {
            "workspace": WS,
            "claude_models": {"opus": "system.ai.claude-opus-4-6"},
            "codex_models": ["system.ai.gpt-5-4"],
            "gemini_models": [],
            "managed_configs": {},
        }
        omp.launch(
            state,
            [],
            options=LaunchOptions(user_pinned_model="system.ai.gpt-5-4"),
        )

        config_doc = yaml.safe_load(omp.OMP_CONFIG_PATH.read_text(encoding="utf-8"))
        assert config_doc["modelRoles"]["default"] == "databricks-claude/system.ai.claude-opus-4-6"
        assert calls == [["/opt/bin/omp", "--model", "databricks-openai/system.ai.gpt-5-4"]]

    def test_configure_launch_reuses_cached_metadata_without_refetching(self, monkeypatch):
        monkeypatch.setattr(omp, "get_databricks_token", lambda *a, **kw: "tok")
        monkeypatch.setattr(omp, "save_state", lambda s: None)
        fetches = []
        monkeypatch.setattr(
            omp,
            "fetch_model_metadata",
            lambda ws, tok, ids: fetches.append((ws, tok, list(ids))) or {},
        )
        state = {
            "workspace": WS,
            "claude_models": {"opus": "system.ai.claude-opus-5-5"},
            "codex_models": [],
            "gemini_models": [],
            "managed_configs": {},
            "omp_model_metadata": {
                "system.ai.claude-opus-5-5": {
                    "contextWindow": 1_000_000,
                    "maxTokens": 128_000,
                    "input": ["text", "image"],
                    "cost": {"input": 4.0, "output": 20.0, "cacheRead": 0.2, "cacheWrite": 5.0},
                }
            },
        }
        omp._configure_launch(state)
        assert fetches == []
        models_doc = yaml.safe_load(omp.OMP_MODELS_PATH.read_text(encoding="utf-8"))
        assert models_doc["providers"]["databricks-claude"]["models"][0]["cost"]["input"] == 4.0

    def test_configure_launch_fetches_metadata_once_when_cache_missing(self, monkeypatch):
        monkeypatch.setattr(omp, "get_databricks_token", lambda *a, **kw: "tok")
        monkeypatch.setattr(omp, "save_state", lambda s: None)
        fetches = []
        metadata = {
            "system.ai.claude-opus-5-5": {
                "contextWindow": 1_000_000,
                "maxTokens": 128_000,
                "input": ["text", "image"],
                "cost": {"input": 4.0, "output": 20.0, "cacheRead": 0.2, "cacheWrite": 5.0},
            }
        }
        monkeypatch.setattr(
            omp,
            "fetch_model_metadata",
            lambda ws, tok, ids: fetches.append((ws, tok, list(ids))) or metadata,
        )
        state = {
            "workspace": WS,
            "claude_models": {"opus": "system.ai.claude-opus-5-5"},
            "codex_models": [],
            "gemini_models": [],
            "managed_configs": {},
        }
        omp._configure_launch(state)
        assert len(fetches) == 1
        assert state["omp_model_metadata"]["system.ai.claude-opus-5-5"]["cost"]["input"] == 4.0
        omp._configure_launch(state)
        assert len(fetches) == 1


class TestOmpInstallAndResolve:
    def test_resolve_binary_checks_path_then_install_dirs(self, tmp_path, monkeypatch):
        monkeypatch.setattr(omp.sys, "platform", "linux")
        monkeypatch.setattr(omp.shutil, "which", lambda name: "/usr/bin/omp")
        assert omp.resolve_binary() == "/usr/bin/omp"

        monkeypatch.setattr(omp.shutil, "which", lambda name: None)
        monkeypatch.setattr(omp.Path, "home", lambda: tmp_path)

        bun_bin = tmp_path / ".bun" / "bin" / "omp"
        bun_bin.parent.mkdir(parents=True)
        bun_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        bun_bin.chmod(0o755)
        assert omp.resolve_binary() == str(bun_bin)

        local_bin = tmp_path / ".local" / "bin" / "omp"
        local_bin.parent.mkdir(parents=True)
        local_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        local_bin.chmod(0o755)
        assert omp.resolve_binary() == str(local_bin)

        custom_dir = tmp_path / "custom"
        custom_bin = custom_dir / "omp"
        custom_bin.parent.mkdir(parents=True)
        custom_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        custom_bin.chmod(0o755)
        monkeypatch.setenv("PI_INSTALL_DIR", str(custom_dir))
        assert omp.resolve_binary() == str(custom_bin)

    def test_resolve_binary_windows_paths(self, tmp_path, monkeypatch):
        monkeypatch.setattr(omp.sys, "platform", "win32")
        monkeypatch.setattr(omp.shutil, "which", lambda name: None)
        monkeypatch.setattr(omp.Path, "home", lambda: tmp_path)
        local_app = tmp_path / "LocalAppData"
        monkeypatch.setenv("LOCALAPPDATA", str(local_app))

        win_exe = local_app / "omp" / "omp.exe"
        win_exe.parent.mkdir(parents=True)
        win_exe.write_bytes(b"MZ")
        assert omp.resolve_binary() == str(win_exe)

    def test_install_binary_posix_downloads_without_custom_ssl(self, monkeypatch):
        monkeypatch.setattr(omp.sys, "platform", "linux")
        monkeypatch.setattr(
            omp.shutil,
            "which",
            lambda name: f"/usr/bin/{name}" if name in {"sh", "curl"} else None,
        )
        seen_url: list[tuple[str, dict]] = []

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

        def _urlopen(url, **kwargs):
            seen_url.append((url, kwargs))
            return _Resp(b"#!/bin/sh\necho installed\n")

        monkeypatch.setattr(omp.urllib.request, "urlopen", _urlopen)
        run = MagicMock()
        monkeypatch.setattr(omp.subprocess_cross_os, "run", run)

        omp.install_binary()

        assert len(seen_url) == 1
        url, kwargs = seen_url[0]
        assert url == omp.OMP_INSTALL_SCRIPT_URL
        assert "context" not in kwargs
        assert "ssl" not in kwargs
        assert run.call_args.args[0][0] == "/usr/bin/sh"
        assert run.call_args.kwargs["check"] is True

    def test_install_binary_posix_falls_back_to_bun_when_curl_missing(self, monkeypatch):
        monkeypatch.setattr(omp.sys, "platform", "linux")
        monkeypatch.setattr(
            omp.shutil,
            "which",
            lambda name: f"/usr/bin/{name}" if name in {"sh", "bun"} else None,
        )
        run = MagicMock()
        monkeypatch.setattr(omp.subprocess_cross_os, "run", run)

        omp.install_binary()

        run.assert_called_once_with(
            ["bun", "install", "-g", "@oh-my-pi/pi-coding-agent"],
            check=True,
            timeout=300,
        )

    def test_install_binary_windows_downloads_ps1(self, monkeypatch):
        monkeypatch.setattr(omp.sys, "platform", "win32")
        monkeypatch.setattr(
            omp.shutil,
            "which",
            lambda name: r"C:\pwsh.exe" if name == "pwsh" else None,
        )

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

        seen: list[str] = []
        monkeypatch.setattr(
            omp.urllib.request,
            "urlopen",
            lambda url, **kwargs: seen.append(url) or _Resp(b"Write-Host ok"),
        )
        run = MagicMock()
        monkeypatch.setattr(omp.subprocess_cross_os, "run", run)

        omp.install_binary()

        assert seen == [omp.OMP_WINDOWS_INSTALL_SCRIPT_URL]
        argv = run.call_args.args[0]
        assert argv[:4] == [r"C:\pwsh.exe", "-NoProfile", "-ExecutionPolicy", "Bypass"]

    def test_install_binary_download_error_raises_runtime_error(self, monkeypatch):
        monkeypatch.setattr(omp.sys, "platform", "linux")
        monkeypatch.setattr(omp.shutil, "which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr(
            omp.urllib.request,
            "urlopen",
            MagicMock(side_effect=urllib.error.URLError("offline")),
        )

        with pytest.raises(RuntimeError, match="Could not download the Oh My Pi installer"):
            omp.install_binary()

    def test_version_uses_resolved_binary(self, monkeypatch):
        monkeypatch.setattr(omp, "resolve_binary", lambda: "/custom/omp")
        seen: list[str] = []
        monkeypatch.setattr(omp, "agent_version", lambda b: seen.append(b) or "19.4.0")
        assert omp._version() == "19.4.0"
        assert seen == ["/custom/omp"]
        assert "omp.sh/install" in omp.INSTALL_HINT


class TestOmpValidateCmdAndMcp:
    def test_validate_cmd(self):
        assert omp.validate_cmd("/usr/bin/omp") == [
            "/usr/bin/omp",
            "--print",
            "--no-session",
            "say hi in 5 words or less",
        ]

    def test_mcp_round_trip_and_missing_remove_does_not_create_file(self):
        assert omp.remove_mcp_server_config("missing") is False
        assert not omp.OMP_MCP_PATH.exists()

        omp.OMP_MCP_PATH.parent.mkdir(parents=True, exist_ok=True)
        omp.OMP_MCP_PATH.write_text(
            json.dumps(
                {
                    "$schema": "https://example/mcp-schema.json",
                    "mcpServers": {"user-local": {"command": "echo", "args": ["hi"]}},
                }
            ),
            encoding="utf-8",
        )

        assert (
            omp.write_mcp_server_config("dbsql", ["/ug", "mcp-proxy", "--url", "https://ws/sql"])
            is False
        )
        assert (
            omp.write_mcp_server_config("dbsql", ["/ug", "mcp-proxy", "--url", "https://ws/sql2"])
            is True
        )

        doc = json.loads(omp.OMP_MCP_PATH.read_text(encoding="utf-8"))
        assert doc["$schema"] == "https://example/mcp-schema.json"
        assert doc["mcpServers"]["user-local"] == {"command": "echo", "args": ["hi"]}
        assert doc["mcpServers"]["dbsql"] == {
            "command": "/ug",
            "args": ["mcp-proxy", "--url", "https://ws/sql2"],
        }

        removed = omp.write_user_mcp_servers(
            {"second": omp.build_mcp_server_entry(["/ug", "mcp-proxy"])},
            {"dbsql", "nonexistent"},
        )
        assert removed == {"dbsql"}
        assert omp.remove_mcp_server_config("second") is True
        assert omp.remove_mcp_server_config("second") is False


class TestOmpOssModels:
    def test_render_overlay_includes_oss_provider_and_clamps_glm_limits(self):
        overlay, keys = omp.render_overlay(
            "!ug auth-token",
            {
                "claude": f"{WS}/ai-gateway/anthropic",
                "openai": f"{WS}/ai-gateway/codex/v1",
                "gemini": f"{WS}/ai-gateway/gemini/v1beta",
                "oss": f"{WS}/ai-gateway/mlflow/v1",
            },
            {},
            [],
            [],
            ["system.ai.glm-5-3-flash", "system.ai.kimi-k3"],
            model_metadata={
                "system.ai.glm-5-3-flash": {"contextWindow": 200_000, "maxTokens": 128_000},
                "system.ai.kimi-k3": {"contextWindow": 256_000, "maxTokens": 32_768},
            },
        )
        assert ["providers", "databricks-oss"] in keys
        oss = overlay["providers"]["databricks-oss"]
        assert oss["baseUrl"] == f"{WS}/ai-gateway/mlflow/v1"
        assert oss["api"] == "openai-completions"
        assert oss["disableStrictTools"] is True
        assert oss["compat"] == {
            "supportsStore": False,
            "supportsStrictMode": False,
            "supportsDeveloperRole": False,
            "maxTokensField": "max_tokens",
        }
        assert oss["models"] == [
            {"id": "system.ai.glm-5-3-flash", "contextWindow": 200_000, "maxTokens": 25_000},
            {"id": "system.ai.kimi-k3", "contextWindow": 256_000, "maxTokens": 32_768},
        ]

    def test_oss_selector_and_default_fallback(self):
        state = {
            "workspace": WS,
            "claude_models": {},
            "codex_models": [],
            "gemini_models": [],
            "oss_models": ["system.ai.deepseek-v4", "system.ai.glm-5-3-flash"],
        }
        assert omp.default_model(state) == "system.ai.deepseek-v4"
        assert (
            omp.resolve_explicit_model("system.ai.glm-5-3-flash:high", state)
            == "databricks-oss/system.ai.glm-5-3-flash:high"
        )
        assert (
            omp.resolve_explicit_model("databricks-oss/system.ai.deepseek-v4", state)
            == "databricks-oss/system.ai.deepseek-v4"
        )
        with pytest.raises(RuntimeError, match="not configured for managed provider"):
            omp.resolve_explicit_model("databricks-oss/unknown-model", state)

    def test_write_tool_config_backfills_oss_base_url_for_legacy_state(self):
        state = {
            "workspace": WS,
            "claude_models": {},
            "codex_models": [],
            "gemini_models": [],
            "oss_models": ["system.ai.glm-5-3-flash"],
            "base_urls": {
                "omp": {
                    "claude": f"{WS}/ai-gateway/anthropic",
                    "openai": f"{WS}/ai-gateway/codex/v1",
                    "gemini": f"{WS}/ai-gateway/gemini/v1beta",
                }
            },
        }
        with patch("ucode.agents.omp.save_state"):
            omp.write_tool_config(state, "system.ai.glm-5-3-flash", token="tok")

        models_doc = yaml.safe_load(omp.OMP_MODELS_PATH.read_text(encoding="utf-8"))
        assert models_doc["providers"]["databricks-oss"]["baseUrl"] == f"{WS}/ai-gateway/mlflow/v1"
        config_doc = yaml.safe_load(omp.OMP_CONFIG_PATH.read_text(encoding="utf-8"))
        assert config_doc["modelRoles"]["default"] == "databricks-oss/system.ai.glm-5-3-flash"
