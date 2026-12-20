"""Tests for the code OpenCode and Kilo share: the auth plugin, the provider ids and the overlay."""

from __future__ import annotations

import json
import re
import stat
import sys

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
        }

        providers = self._render({b: (lambda model, b=b: limits[b]) for b in limits})

        for bucket, name in [
            ("anthropic", "databricks-anthropic"),
            ("gemini", "databricks-google"),
            ("oss", "databricks-oss"),
            ("openai", "databricks-openai"),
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


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
class TestConfigFileHoldsTheToken:
    """The config file carries a live workspace token, so only its owner may read it."""

    AGENTS = [
        pytest.param(opencode, "OPENCODE_CONFIG_PATH", "OPENCODE_BACKUP_PATH", id="opencode"),
        pytest.param(kilo, "KILO_CONFIG_PATH", "KILO_BACKUP_PATH", id="kilo"),
    ]

    @staticmethod
    def _write(monkeypatch, tmp_path, module, config_attr, backup_attr):
        monkeypatch.setattr("ucode.config_io.APP_DIR", tmp_path)
        config = tmp_path / "agent" / "config.json"
        monkeypatch.setattr(module, config_attr, config)
        monkeypatch.setattr(module, backup_attr, tmp_path / "backup.json")
        monkeypatch.setattr(module, "agent_version", lambda _binary: "1.0.0")
        monkeypatch.setattr(module, "save_state", lambda _state: None)
        state = {
            "workspace": WS,
            "base_urls": {"opencode": {"anthropic": f"{WS}/ai-gateway/anthropic/v1"}},
            "opencode_models": {"anthropic": ["claude-sonnet"]},
            "managed_configs": {},
        }
        module.write_tool_config(state, "claude-sonnet", token="secret-token")
        assert "secret-token" in config.read_text()
        return config

    @pytest.mark.parametrize(("module", "config_attr", "backup_attr"), AGENTS)
    def test_a_new_config_is_private(self, monkeypatch, tmp_path, module, config_attr, backup_attr):
        config = self._write(monkeypatch, tmp_path, module, config_attr, backup_attr)

        assert stat.S_IMODE(config.stat().st_mode) & 0o077 == 0

    @pytest.mark.parametrize(("module", "config_attr", "backup_attr"), AGENTS)
    def test_a_readable_config_becomes_private(
        self, monkeypatch, tmp_path, module, config_attr, backup_attr
    ):
        existing = tmp_path / "agent" / "config.json"
        existing.parent.mkdir()
        existing.write_text(json.dumps({"theme": "dark"}))
        existing.chmod(0o644)

        config = self._write(monkeypatch, tmp_path, module, config_attr, backup_attr)

        assert stat.S_IMODE(config.stat().st_mode) & 0o077 == 0
        assert json.loads(config.read_text())["theme"] == "dark"
