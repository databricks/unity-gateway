from __future__ import annotations

import pytest
import tomlkit

from ucode.agents import codex
from ucode.codex_config import (
    CODEX_CALLER_OWNS_APP_SERVER_ENV_VAR,
    codex_config_args,
    is_codex_app_server_launch,
    is_codex_interactive_launch,
    strip_hook_trust_state,
)

WS = "https://example.databricks.com"

# The stale trust snapshot Codex leaves in a config layer: per-hook-source
# trusted hashes under hooks.state (AIGTWY-5220).
HOOKS_WITH_STALE_TRUST_STATE = """
[[hooks.PreToolUse]]
matcher = "Agent|.*spawn_agent$"

[hooks.PreToolUse.hooks]
type = "command"
command = "ug codex-router-hook route-subagent"

[hooks.state."/home/u/.codex/hooks.json:post_tool_use:1:0"]
trusted_hash = "sha256:a4ce19f6a4c610a35e632d2bb901bef8b62e0528832f2ab4ee4026b84efa2589"
"""


class TestCodexConfigArgs:
    def test_mcp_servers_override_each_entry_not_the_whole_table(self):
        args = codex_config_args({"mcp_servers": {"a": {"command": "ug"}, "b": {"command": "x"}}})

        assert args[0::2] == ["--config", "--config"]
        parsed = [tomlkit.parse(arg).unwrap() for arg in args[1::2]]
        assert parsed == [
            {"mcp_servers": {"a": {"command": "ug"}}},
            {"mcp_servers": {"b": {"command": "x"}}},
        ]

    def test_layers_provider_overrides_without_replacing_user_config(self, monkeypatch):
        monkeypatch.setattr(codex, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.148.0")

        overlay = codex.render_overlay(
            WS,
            "gpt-5.6-luna",
            "myprof",
        )
        args = codex_config_args(overlay)

        assert args[:4] == [
            "--config",
            'model_provider="Databricks"',
            "--config",
            'model="gpt-5.6-luna"',
        ]
        provider_override = args[-1]
        assert provider_override.startswith("model_providers.Databricks={")
        assert "/ai-gateway/codex/v1" in provider_override
        assert 'command = "' in provider_override
        assert '"myprof"' in provider_override

    def test_renders_nested_tables_from_parsed_profile(self):
        profile = tomlkit.parse(
            """
model_provider = "ucode-databricks"

[model_providers.ucode-databricks]
name = "Databricks Unity Gateway"

[model_providers.ucode-databricks.http_headers]
User-Agent = "ucode"

[model_providers.ucode-databricks.auth]
command = "ucode"
args = ["codex-token"]

[tui.model_availability_nux]
"gpt-5.6-sol" = 1
"""
        )

        args = codex_config_args(profile)

        provider_override = next(
            arg for arg in args if arg.startswith("model_providers.ucode-databricks=")
        )
        assert 'http_headers = {User-Agent = "ucode"}' in provider_override
        assert 'auth = {command = "ucode", args = ["codex-token"]}' in provider_override
        assert 'tui={model_availability_nux = {"gpt-5.6-sol" = 1}}' in args

    def test_never_forwards_hook_trust_state(self):
        profile = tomlkit.parse(f'model_provider = "Databricks"\n{HOOKS_WITH_STALE_TRUST_STATE}')

        args = codex_config_args(profile)

        assert not any(arg.startswith("hooks.state") for arg in args)
        assert not any("trusted_hash" in arg for arg in args)
        # Real hook configuration is still forwarded, entry by entry.
        pre_tool_override = next(arg for arg in args if arg.startswith("hooks.PreToolUse="))
        assert "route-subagent" in pre_tool_override
        assert 'model_provider="Databricks"' in args


class TestIsCodexInteractiveLaunch:
    @pytest.mark.parametrize(
        "tool_args,expected",
        [
            ([], True),
            (["--search"], True),
            (["--model", "gpt-6.2-astra"], True),
            (["--model=gpt-6.2-astra"], True),
            (["-m", "gpt-6.2-astra"], True),
            (["-mgpt-6.2-astra"], True),
            (["-m=gpt-6.2-astra"], True),
            (["-mgpt-6.2-astra", "--search"], True),
            (["--model", "exec"], True),
            (["-c", "a=1", "--search", "--model", "gpt-6.2-astra"], True),
            (["--profile", "app-server", "--sandbox", "workspace-write"], True),
            (["--add-dir", "exec"], True),
            (["--image", "a.png", "b.png"], True),
            (["--image=a.png", "b.png"], False),
            (["--image=a.png", "review"], False),
            (["-i=a.png", "exec"], False),
            (["--image=a.png", "resume", "--last"], True),
            (["-i", "a.png", "b.png", "--search"], True),
            (["--add-dir=/work", "-C", "/tmp", "resume", "--last"], True),
            (["--add-dir", "resume", "review"], False),
            (["--add-dir"], False),
            (["--add-dir", "--help"], False),
            (["--add-dir", "/tmp", "fix this"], False),
            (["--cloud", "resume"], False),
            (["resume", "--remote-auth-token-env", "TOKEN"], False),
            (["exec", "resume", "--last"], False),
            (["resume", "session-name", "--version"], False),
            (["fork", "--remote=ws://127.0.0.1:1"], False),
            (["resume", "--", "--help"], True),
            (["--config", "developer_instructions=x"], True),
            (["--config=developer_instructions=x", "--model", "gpt-6.2-astra"], True),
            (["--search", "--"], True),
            (["exec", "fix this"], False),
            (["-c", "a=1", "exec", "fix this"], False),
            (["--model", "gpt-6.2-astra", "review"], False),
            (["-mgpt-6.2-astra", "exec"], False),
            (["-mgpt-6.2-astra", "review"], False),
            (["--model=gpt-6.2-astra", "app"], False),
            (["--remote", "ws://127.0.0.1:1"], False),
            (["--remote=ws://127.0.0.1:1"], False),
            (["--help"], False),
            (["-h"], False),
            (["--version"], False),
            (["-V"], False),
            (["-c", "a=1", "--help"], False),
            (["app-server", "--listen", "ws://127.0.0.1:1"], False),
            (["app-server", "generate-ts"], False),
            (["--search", "--", "exec"], False),
            (["fix this"], False),
            (["-m"], False),
            (["-"], False),
        ],
    )
    def test_distinguishes_options_from_positionals(self, tool_args, expected):
        assert is_codex_interactive_launch(tool_args) is expected


class TestIsCodexAppServerLaunch:
    @pytest.mark.parametrize(
        ("tool_args", "expected"),
        [
            (["app-server"], True),
            (["app-server", "--listen", "ws://127.0.0.1:1"], True),
            (["-c", "a=1", "--config=b=2", "app-server", "--listen", "ws://127.0.0.1:1"], True),
            (["--config", "a=1", "app-server"], True),
            (["-cmodel=x", "-pteam", "app-server"], True),
            (["-m", "app-server"], False),
            (["--profile", "app-server"], False),
            (["app-server", "generate-ts", "--out", "ts"], False),
            (["exec", "app-server"], False),
            (["-c", "app-server"], False),
            (["-c"], False),
            ([], False),
        ],
    )
    def test_matches_only_the_app_server_itself(self, tool_args, expected):
        assert is_codex_app_server_launch(tool_args) is expected

    @pytest.mark.parametrize(
        ("tool_args", "expected"),
        [
            (["--dangerously-bypass-hook-trust", "-c", "a=1", "app-server"], True),
            (["--new-option", "value", "app-server", "--listen", "ws://127.0.0.1:1"], True),
            (["exec", "fix the tests"], False),
        ],
    )
    def test_a_marked_launch_needs_only_app_server(self, monkeypatch, tool_args, expected):
        monkeypatch.setenv(CODEX_CALLER_OWNS_APP_SERVER_ENV_VAR, "1")

        assert is_codex_app_server_launch(tool_args) is expected


class TestStripHookTrustState:
    def test_removes_state_and_keeps_other_hooks(self):
        doc = tomlkit.parse(f"{HOOKS_WITH_STALE_TRUST_STATE}").unwrap()

        assert strip_hook_trust_state(doc) is True

        assert "state" not in doc["hooks"]
        assert doc["hooks"]["PreToolUse"][0]["matcher"] == "Agent|.*spawn_agent$"

    def test_removes_emptied_hooks_table(self):
        doc = {"hooks": {"state": {"/u/hooks.json:pre_tool_use:0:0": {"trusted_hash": "sha256:x"}}}}

        assert strip_hook_trust_state(doc) is True

        assert "hooks" not in doc

    def test_returns_false_without_state(self):
        doc = {"hooks": {"PreToolUse": []}}

        assert strip_hook_trust_state(doc) is False

    def test_returns_false_without_hooks(self):
        doc = {"model_provider": "Databricks"}

        assert strip_hook_trust_state(doc) is False
