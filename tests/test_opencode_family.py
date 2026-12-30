"""Tests for the code OpenCode and Kilo share: the auth plugin, the provider ids and the overlay."""

from __future__ import annotations

import json
import re

import pytest

from tests.conftest import CUSTOM_OAUTH_PROFILE, custom_oauth_launch_state
from ucode.agents import kilo, opencode, opencode_family

WS = "https://example.databricks.com"

STATES = [
    pytest.param({"workspace": WS}, id="plain"),
    pytest.param({"workspace": WS, "profile": "my profile"}, id="profile"),
    pytest.param({"workspace": WS, "profile": "my profile", "use_pat": True}, id="profile-pat"),
]

MANAGED_PROVIDER_IDS = [
    "databricks-anthropic",
    "databricks-google",
    "databricks-oss",
    "databricks-openai",
    "databricks-grok",
]


@pytest.fixture(autouse=True)
def _fixed_ug_binary(monkeypatch):
    monkeypatch.setattr("ucode.databricks.shutil.which", lambda command: f"/opt/{command}")


def _plugin_provider_ids(plugin: str) -> list[str]:
    block = re.search(r"DATABRICKS_PROVIDERS = new Set\(\[(.*?)\]\)", plugin, re.DOTALL)
    assert block is not None
    return re.findall(r'"([^"]+)"', block.group(1))


class TestSharedAuthPlugin:
    @pytest.mark.parametrize(
        ("state", "options"),
        [
            pytest.param({"workspace": WS + "/"}, [], id="plain"),
            pytest.param(
                {"workspace": WS, "profile": "my profile"},
                ["--profile", "my profile"],
                id="profile",
            ),
            pytest.param(
                {"workspace": WS, "profile": "my profile", "use_pat": True},
                ["--profile", "my profile", "--use-pat"],
                id="profile-pat",
            ),
            pytest.param(
                custom_oauth_launch_state(WS),
                ["--profile", CUSTOM_OAUTH_PROFILE],
                id="custom-oauth-profile",
            ),
        ],
    )
    def test_plugin_runs_the_token_command_with_force_refresh(self, state, options):
        plugin = opencode.render_auth_plugin(state)

        command = re.search(r"const AUTH_COMMAND = (\[.*?\])\n", plugin).group(1)
        assert json.loads(command) == [
            "/opt/ug",
            "auth-token",
            "--host",
            WS,
            *options,
            "--force-refresh",
        ]

    @pytest.mark.parametrize("state", STATES)
    def test_kilo_plugin_equals_opencode_v1_plugin(self, state):
        kilo_plugin = kilo.render_auth_plugin(state)

        assert kilo_plugin == opencode.render_auth_plugin(state, v2=False)
        assert kilo_plugin == opencode.render_auth_plugin(state)

    def test_opencode_v2_plugin_shares_the_prelude_with_v1(self):
        v1 = opencode.render_auth_plugin({"workspace": WS}, v2=False)
        v2 = opencode.render_auth_plugin({"workspace": WS}, v2=True)

        prelude = v1.split("function requestWithToken", 1)[0]
        assert v2.startswith(prelude)
        assert "export default {" in v2
        assert "export default" not in v1

    @pytest.mark.parametrize(
        ("render", "keys"),
        [
            pytest.param(lambda: opencode.render_auth_plugin({"workspace": WS}), opencode, id="v1"),
            pytest.param(
                lambda: opencode.render_auth_plugin({"workspace": WS}, v2=True),
                opencode,
                id="v2",
            ),
            pytest.param(lambda: kilo.render_auth_plugin({"workspace": WS}), kilo, id="kilo"),
        ],
    )
    def test_plugin_manages_exactly_the_provider_keys(self, render, keys):
        plugin = render()

        assert _plugin_provider_ids(plugin) == MANAGED_PROVIDER_IDS
        assert [path[-1] for path in keys.PROVIDER_KEYS] == MANAGED_PROVIDER_IDS
        assert "__AUTH_COMMAND__" not in plugin
        assert "__PROVIDER_IDS__" not in plugin

    @pytest.mark.parametrize("installed", ["7.3.1", "2.0.14", "9.9.9", "unknown"])
    def test_kilo_writes_the_v1_plugin_for_any_installed_version(
        self, installed, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(kilo, "KILO_CONFIG_PATH", tmp_path / "kilo.json")
        monkeypatch.setattr(kilo, "agent_version", lambda binary: installed)
        state = {"workspace": WS}

        kilo.write_auth_plugin(state)

        written = (tmp_path / "plugin" / kilo.KILO_AUTH_PLUGIN_PATH.name).read_text()
        assert written == kilo.render_auth_plugin(state)
        assert "export const UcodeDatabricksAuth" in written
        assert "export default" not in written


URLS = {
    "anthropic": f"{WS}/ai-gateway/anthropic/v1",
    "gemini": f"{WS}/ai-gateway/gemini/v1beta",
    "oss": f"{WS}/ai-gateway/mlflow/v1",
    "openai": f"{WS}/ai-gateway/codex/v1",
}
MODELS = {
    "anthropic": ["claude-a", "claude-b"],
    "gemini": ["gemini-a"],
    "oss": ["oss-a", "oss-b"],
    "openai": ["gpt-a"],
    "grok": ["system.ai.grok-4-7"],
}
UA = "ucode/1 tool/2 test"


class TestSharedModelOverlay:
    def test_without_a_lookup_there_is_no_limit(self):
        assert opencode_family.model_overlay("m", {"h": "1"}, None) == {"headers": {"h": "1"}}

    def test_a_lookup_that_returns_none_adds_no_limit(self):
        assert opencode_family.model_overlay("m", {"h": "1"}, lambda model: None) == {
            "headers": {"h": "1"}
        }

    def test_the_limit_the_lookup_returns_is_added_as_is(self):
        seen = []

        def lookup(model):
            seen.append(model)
            return {"context": 10, "output": 5}

        overlay = opencode_family.model_overlay("m", {"h": "1"}, lookup)

        assert overlay == {"headers": {"h": "1"}, "limit": {"context": 10, "output": 5}}
        assert seen == ["m"]


class TestSharedRenderOverlay:
    @staticmethod
    def _render(limits, models=MODELS):
        return opencode_family.render_overlay(
            "claude-a", "tok", URLS, models, user_agent=UA, limits=limits
        )[0]["provider"]

    def test_each_bucket_reads_only_its_own_lookup(self):
        limits = {
            "anthropic": {"context": 1, "output": 2},
            "gemini": {"context": 3, "output": 4},
            "oss": {"context": 5, "output": 6},
            "openai": {"context": 7, "output": 8},
            "grok": {"context": 9, "output": 10},
        }

        providers = self._render({b: (lambda model, b=b: limits[b]) for b in limits})

        for bucket, name in [
            ("anthropic", "databricks-anthropic"),
            ("gemini", "databricks-google"),
            ("oss", "databricks-oss"),
            ("openai", "databricks-openai"),
            ("grok", "databricks-grok"),
        ]:
            for entry in providers[name]["models"].values():
                assert entry["limit"] == limits[bucket]
        # The anthropic models keep their per-model option next to the limit.
        for entry in providers["databricks-anthropic"]["models"].values():
            assert entry["options"] == {"toolStreaming": False}

    def test_no_lookups_means_no_limits(self):
        providers = self._render({})

        assert all(
            "limit" not in entry for p in providers.values() for entry in p["models"].values()
        )


class TestDiscoveredClaudeModels:
    """OpenCode picks a model by its id, so it gets more than one per Claude family."""

    NEWEST = {"opus": "system.ai.claude-opus-5-5", "sonnet": "system.ai.claude-sonnet-4-6"}

    def _anthropic(self, ids: list[str]) -> list[str]:
        return opencode_family.discovered_models(self.NEWEST, [], [], [], listed=ids)["anthropic"]

    def test_older_models_follow_the_newest_of_each_family(self):
        ids = [
            "system.ai.claude-sonnet-4-5",
            "system.ai.claude-sonnet-4-6",
            "system.ai.claude-opus-4-1",
            "system.ai.claude-opus-4-8",
            "system.ai.claude-opus-5-5",
            "system.ai.gpt-5",
        ]

        assert self._anthropic(ids) == [
            "system.ai.claude-opus-5-5",
            "system.ai.claude-sonnet-4-6",
            "system.ai.claude-opus-4-8",
            "system.ai.claude-opus-4-1",
            "system.ai.claude-sonnet-4-5",
        ]

    @pytest.mark.parametrize(
        "older",
        [
            "system.ai.claude-sonnet-4",
            "system.ai.claude-opus-4",
            "system.ai.claude-sonnet-4-20250514",
            "system.ai.claude-sonnet-4-pre-efs-zdr",
        ],
    )
    def test_models_before_4_1_are_not_added(self, older):
        assert self._anthropic([older]) == list(self.NEWEST.values())

    @pytest.mark.parametrize(
        "custom",
        [
            "cat.sch.my-claude-opus-4-5-distill",
            "cat.sch.claude-opus-4-5-distill",
            "system.ai.my-claude-opus-4-5",
        ],
    )
    def test_custom_services_named_after_claude_are_not_added(self, custom):
        assert self._anthropic([custom]) == list(self.NEWEST.values())

    @pytest.mark.parametrize(
        "older",
        ["system.ai.claude-haiku-4-5-20251001", "system.ai.claude-fable-5-1-pre-efs-zdr"],
    )
    def test_a_name_with_a_date_or_suffix_is_added(self, older):
        assert self._anthropic([older]) == [*self.NEWEST.values(), older]

    def test_no_claude_families_means_no_claude_models(self):
        assert (
            opencode_family.discovered_models(
                {}, [], [], [], listed=["system.ai.claude-sonnet-4-5"]
            )
            == {}
        )

    @pytest.mark.parametrize(
        "settings", [opencode._SETTINGS, kilo._SETTINGS], ids=["opencode", "kilo"]
    )
    def test_an_older_model_can_be_launched_and_never_becomes_the_default(self, settings):
        older = "system.ai.claude-opus-4-8"
        state = {
            "opencode_models": opencode_family.discovered_models(
                self.NEWEST, [], [], [], listed=[older, *self.NEWEST.values()]
            )
        }

        launched = opencode_family.resolve_explicit_model(settings, older, state)

        assert launched == f"databricks-anthropic/{older}"
        assert opencode_family.default_model(settings, state) == self.NEWEST["opus"]
