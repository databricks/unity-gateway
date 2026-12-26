from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from ucode import agents, codex_config, custom_oauth, managed_files
from ucode.agents import LaunchOptions, codex, codex_catalog
from ucode.constants import (
    AGENT_CODEX,
    ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR,
    ENABLE_SMART_ROUTING_ENV_VAR,
    ENABLE_SUBAGENT_ROUTING_ENV_VAR,
    ISAAC_LAUNCH_MODE_ENV_VAR,
    ISAAC_OMNI_LAUNCH_MODE,
    SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
    SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR,
    UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR,
)
from ucode.smart_routing import (
    codex_first_prompt_util,
    codex_interposer,
    codex_routing,
    orchestrator,
    pricing,
    session_env,
    v2,
)

WS = "https://example.databricks.com"


@pytest.fixture(autouse=True)
def native_catalog(monkeypatch, tmp_path):
    prepare = codex_catalog.prepare_codex_catalog
    monkeypatch.setattr(v2, "codex_managed_config_path", lambda: tmp_path / "managed.toml")
    monkeypatch.setattr(
        codex_catalog,
        "prepare_codex_catalog",
        lambda binary, names, *, workspace, get_token, include_bundled: {
            "models": [{"slug": name, "multi_agent_version": "v2"} for name in names]
        },
    )
    return prepare


def test_plaintext_catalog_preserves_source_menu_and_other_metadata(tmp_path):
    source = tmp_path / "user.json"
    original = {
        "models": [
            {
                "slug": "gpt-6-luna",
                "multi_agent_version": "v2",
                "multi_agent_tools_in_code_mode": False,
                "future": {"x": 1},
            },
            {"slug": "glm-5-3-flash", "multi_agent_version": None},
            {"slug": "hidden-alias", "multi_agent_version": "v2", "visibility": "hide"},
        ]
    }
    source.write_text(json.dumps(original))
    before = source.read_bytes()
    output = tmp_path / "session.json"
    assert v2._codex_routing_catalog(
        "codex", str(source), [], output, workspace=WS, get_token=lambda: "token"
    ) == str(output)
    expected = json.loads(before)
    for model in expected["models"]:
        model["multi_agent_tools_in_code_mode"] = True
    assert json.loads(output.read_text()) == expected
    assert source.read_bytes() == before


def test_plaintext_catalog_uses_native_builder_without_existing_catalog(tmp_path, monkeypatch):
    calls = []
    token_calls = []

    def get_token():
        token_calls.append(True)
        return "launch-token"

    def prepare(binary, names, *, workspace, get_token, include_bundled):
        calls.append((binary, names, workspace, get_token, get_token(), include_bundled))
        return {"models": [{"slug": names[0], "multi_agent_version": "v2"}]}

    monkeypatch.setattr(codex_catalog, "prepare_codex_catalog", prepare)
    output = tmp_path / "session.json"
    v2._codex_routing_catalog(
        "/native/codex", None, ["model-a"], output, workspace=WS, get_token=get_token
    )
    assert calls == [("/native/codex", ["model-a"], WS, get_token, "launch-token", True)]
    assert token_calls == [True]
    assert json.loads(output.read_text())["models"][0] == {
        "slug": "model-a",
        "multi_agent_version": "v2",
        "multi_agent_tools_in_code_mode": True,
    }


def test_plaintext_catalog_rejects_unreadable_source(tmp_path):
    with pytest.raises(RuntimeError, match="Cannot load the Codex model catalog"):
        v2._codex_routing_catalog(
            "codex",
            str(tmp_path / "missing"),
            [],
            tmp_path / "out",
            workspace=WS,
            get_token=lambda: "token",
        )


@pytest.mark.parametrize("row", [None, "not-a-model"])
def test_plaintext_catalog_rejects_non_object_rows(tmp_path, row):
    source = tmp_path / "invalid.json"
    source.write_text(json.dumps({"models": [row]}), encoding="utf-8")

    with pytest.raises(RuntimeError, match="Cannot load the Codex model catalog"):
        v2._codex_routing_catalog(
            "codex", source, [], tmp_path / "out", workspace=WS, get_token=lambda: "token"
        )


@pytest.mark.parametrize(
    "mode,published", [(None, False), (True, False), (False, False), (False, True)]
)
def test_plaintext_catalog_respects_managed_precedence(tmp_path, monkeypatch, mode, published):
    monkeypatch.setattr(
        managed_files,
        "published_agent_config_marker",
        lambda: {"workspace": WS} if published else None,
    )
    source = tmp_path / "admin.json"
    source.write_text(
        json.dumps({"models": [{"slug": "admin-model", "multi_agent_tools_in_code_mode": mode}]})
    )
    before = source.read_bytes()
    managed = tmp_path / "managed.toml"
    managed.write_text('model_catalog_json = "admin.json"\n')
    output = tmp_path / "session.json"
    if mode is False:
        command = "sudo ug configure --global" if published else "ug configure --agents codex"
        with pytest.raises(RuntimeError, match=command) as error:
            v2._codex_routing_catalog(
                "codex",
                tmp_path / "ignored-user.json",
                [],
                output,
                workspace=WS,
                get_token=lambda: "token",
            )
        if published:
            assert "administrator" in str(error.value)
            assert "ug configure --agents codex" not in str(error.value)
        assert "use a Codex version with code-mode support" in str(error.value)
        assert "configure preserves native capabilities" in str(error.value)
        assert "skip routing encrypted assignments" in str(error.value)
    else:
        assert v2._codex_routing_catalog(
            "codex",
            tmp_path / "ignored-user.json",
            [],
            output,
            workspace=WS,
            get_token=lambda: "token",
        ) == str(source)
    assert source.read_bytes() == before
    assert not output.exists()


def test_smart_routing_switch_message_is_boxed():
    message = v2.format_routing_notice("model-x", "Because X.")

    assert message == (
        "┌───────────────────────────────────────────────────────────────────────────┐\n"
        "│ Using Unity Gateway Smart Router.                                         │\n"
        "│ Selected Model : model-x                                                  │\n"
        "│ Reason : Because X.                                                       │\n"
        "│ Spawned subagents are routed independently based on their own complexity. │\n"
        "└───────────────────────────────────────────────────────────────────────────┘"
    )


def test_smart_routing_switch_message_wraps_to_fixed_width():
    message = v2.format_routing_notice(
        "model-x",
        "This rationale is deliberately long enough to wrap onto another line "
        "without making the routing box wider.",
    )

    lines = message.splitlines()
    assert len({len(line) for line in lines}) == 1
    assert lines[0] == "┌" + ("─" * 75) + "┐"
    assert "│ Reason : This rationale is deliberately long enough to wrap onto another  │" in lines
    assert "│ line without making the routing box wider.                                │" in lines


class TestLaunchCodex:
    @pytest.mark.parametrize(
        ("installed_version", "accept_upgrade", "upgraded_version", "auto_upgrade"),
        [
            ("0.171.0", False, None, False),
            ("0.170.0", True, "0.171.0", False),
            ("0.170.0", True, "0.171.0", True),
            ("0.170.0", False, None, False),
            ("0.170.0", True, None, False),
            ("0.170.0", True, "0.170.0", False),
            ("unknown", True, "unknown", False),
            ("unknown", True, "unknown", True),
            ("0.170.0", True, "unknown", False),
        ],
        ids=[
            "supported",
            "upgraded",
            "auto-upgraded",
            "declined",
            "failed",
            "still-old",
            "unknown",
            "unknown-auto-upgrade",
            "unknown-after-upgrade",
        ],
    )
    @pytest.mark.parametrize(
        ("tool_args", "options"),
        [
            ([], LaunchOptions(launch_smart_routing=True)),
            (["fix the parser"], LaunchOptions(launch_smart_routing=True)),
        ],
    )
    def test_codex_smart_routing_launch_dispatches_to_v2(
        self,
        monkeypatch,
        tool_args,
        options,
        installed_version,
        accept_upgrade,
        upgraded_version,
        auto_upgrade,
    ):
        calls = []
        prompts = []
        updates = []
        version = installed_version
        monkeypatch.setattr(codex, "agent_version", lambda *args, **kwargs: version)
        monkeypatch.setenv(agents.AUTO_UPGRADE_AGENT_ENV, "1" if auto_upgrade else "0")
        monkeypatch.setattr(agents.shutil, "which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(
            agents,
            "prompt_yes_no_default",
            lambda prompt, *, default: prompts.append((prompt, default)) or accept_upgrade,
        )

        def update_binary(argv, **kwargs):
            nonlocal version
            updates.append(argv)
            if upgraded_version is None:
                raise subprocess.CalledProcessError(1, argv)
            version = upgraded_version
            return subprocess.CompletedProcess(argv, 0)

        # Exercise the shared updater without changing the installed agent binary.
        monkeypatch.setattr(agents.subprocess_cross_os, "run", update_binary)
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(codex, "settings_default_model", lambda state: "gpt-start")
        monkeypatch.setattr(codex, "clear_model_preferences", lambda state: False)

        def launch_v2(state, tool_args, **kwargs):
            assert version == "0.171.0", "unsupported Codex reached execution"
            calls.append((state, tool_args, kwargs))
            raise SystemExit(0)

        monkeypatch.setattr(v2, "launch_codex", launch_v2)
        state = {"workspace": WS}

        allowed = installed_version == "0.171.0" or upgraded_version == "0.171.0"
        with pytest.raises(SystemExit if allowed else RuntimeError) as exc:
            codex.launch(state, tool_args, options=options)

        needs_upgrade = installed_version == "0.170.0"
        assert prompts == (
            [("Upgrade Codex if available?", True)] if needs_upgrade and not auto_upgrade else []
        )
        assert updates == ([["codex", "update"]] if needs_upgrade and accept_upgrade else [])
        if not allowed:
            assert "requires Codex 0.171.0" in str(exc.value)
            if version == "unknown":
                assert "codex --version" in str(exc.value)
            assert calls == []
            return
        assert exc.value.code == 0
        assert calls == [
            (
                state,
                tool_args,
                {
                    "binary": "codex",
                    "start_model": "gpt-start",
                    "configured_model": "gpt-start",
                    "render_overlay": codex._render_launch_overlay,
                    "launch_config": None,
                    "available_models": None,
                    "configured_catalog_path": None,
                    "managed_hooks": options.codex_managed_hooks,
                },
            )
        ]

    @pytest.mark.parametrize(
        ("tool_args", "profile_model", "expected"),
        [
            # No settings model anywhere, so nothing is reported — a caller's `-m`, a
            # `-c model=` override and a `-p` profile never feed the field.
            (["exec", "fix this"], None, None),
            (["review"], None, None),
            (["app-server"], None, None),
            (["update"], None, None),
            (["--model", "gpt-5.6-sol"], None, None),
            (["--model", "gpt-5.6-sol", "--", "fix this"], None, None),
            (["-c", "model=gpt-config"], None, None),
            (["-p", "work"], None, None),
            (["fix this"], None, None),
            # A settings model is reported unchanged even when the caller picks another.
            (["--model", "gpt-caller"], 'model = "gpt-profile"', "gpt-profile"),
            (["-c", "model=gpt-config"], 'model = "gpt-profile"', "gpt-profile"),
        ],
        ids=[
            "exec",
            "review",
            "app-server",
            "update",
            "caller-model",
            "caller-model-separator",
            "caller-config",
            "profile-arg",
            "prompt-only",
            "settings-beats-caller-model",
            "settings-beats-caller-config",
        ],
    )
    def test_codex_launch_bypasses_routing_for_other_shapes(
        self, tmp_path, monkeypatch, tool_args, profile_model, expected
    ):
        launches = []
        profile_path = tmp_path / "ucode.config.toml"
        profile_path.write_text(
            'model_provider = "ucode-databricks"\n'
            + (f"{profile_model}\n" if profile_model else ""),
            encoding="utf-8",
        )
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile_path)
        # Keep the managed and user config layers hermetic for the default-model read;
        # CODEX_HOME is the profile's own directory so the walk still sees the profile.
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: tmp_path / "managed.toml")
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        monkeypatch.setattr(codex, "clear_model_preferences", lambda state: False)
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.144.0")
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kw: "token")
        monkeypatch.setattr(v2, "launch_codex", lambda *args, **kwargs: pytest.fail("launched"))
        monkeypatch.setattr(codex, "exec_or_spawn", lambda argv: launches.append(argv))

        codex.launch(
            {"workspace": WS},
            tool_args,
            options=LaunchOptions(),
        )

        # The profile layer and — when set — the settings model and its reported
        # default_model are the only config overrides on any launch shape.
        config_values = ['model_provider="ucode-databricks"']
        if profile_model:
            config_values.append('model="gpt-profile"')
        if expected:
            config_values.append(f'responses_api_metadata.default_model="{expected}"')
        expected_argv = ["codex"]
        for value in config_values:
            expected_argv += ["--config", value]
        assert launches == [expected_argv + tool_args]

    @pytest.mark.parametrize(
        ("installed_version", "routed"), [("0.170.0", False), ("0.171.0", True)]
    )
    def test_app_server_routes_only_from_codex_routing_floor(
        self, tmp_path, monkeypatch, capsys, installed_version, routed
    ):
        launches = []
        profile_path = tmp_path / "ucode.config.toml"
        profile_path.write_text('model_provider = "ucode-databricks"\n', encoding="utf-8")
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile_path)
        monkeypatch.setattr(codex, "clear_model_preferences", lambda state: False)
        monkeypatch.setattr(codex, "settings_default_model", lambda state: "gpt-start")
        monkeypatch.setattr(codex, "agent_version", lambda *_args, **_kw: installed_version)
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kw: "token")
        monkeypatch.setattr(
            agents, "prompt_yes_no_default", lambda *_args, **_kw: pytest.fail("prompted")
        )
        monkeypatch.setattr(
            agents.subprocess_cross_os, "run", lambda *_args, **_kw: pytest.fail("updated")
        )
        monkeypatch.setattr(
            v2, "launch_codex", lambda _state, args, **_kw: launches.append(("routed", args))
        )
        monkeypatch.setattr(codex, "exec_or_spawn", lambda argv: launches.append(("plain", argv)))
        tool_args = ["app-server", "--listen", "stdio://"]

        codex.launch({"workspace": WS}, tool_args, options=LaunchOptions(launch_smart_routing=True))

        warning = " ".join(capsys.readouterr().err.split())
        if routed:
            assert launches == [("routed", tool_args)]
            assert "without smart routing" not in warning
        else:
            # The unrouted fallback still reports the model it starts on, which the same
            # config resolution the routed path uses provides.
            assert launches == [
                (
                    "plain",
                    [
                        "codex",
                        "--config",
                        'model_provider="ucode-databricks"',
                        "--config",
                        'responses_api_metadata.default_model="gpt-start"',
                        *tool_args,
                    ],
                )
            ]
            assert (
                "Smart routing requires Codex 0.171.0 or newer; found 0.170.0. "
                "Running the app-server without smart routing."
            ) in warning

    def test_codex_launch_normalizes_cached_bootstrap_model(self, monkeypatch):
        calls = []
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.171.0")
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(codex, "custom_catalog_models", lambda: None)
        monkeypatch.setattr(codex, "clear_model_preferences", lambda state: False)
        monkeypatch.setattr(codex, "settings_default_model", lambda state: None)

        def launch_v2(state, tool_args, **kwargs):
            calls.append(kwargs)
            raise SystemExit(0)

        monkeypatch.setattr(v2, "launch_codex", launch_v2)

        with pytest.raises(SystemExit):
            codex.launch(
                {"workspace": WS, "codex_models": ["system.ai.gpt-5-6-luna"]},
                [],
                options=LaunchOptions(launch_smart_routing=True),
            )

        assert calls[0]["start_model"] == "gpt-5.6-luna"

    def test_configured_catalog_reaches_routing_with_its_candidates(self, tmp_path, monkeypatch):
        source = tmp_path / "external.json"
        calls = []
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.171.0")
        monkeypatch.setattr(codex, "settings_default_model", lambda _state: None)
        monkeypatch.setattr(codex, "clear_model_preferences", lambda _state: False)
        monkeypatch.setattr(agents, "ensure_minimum_version", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(v2, "launch_codex", lambda *args, **kwargs: calls.append(kwargs))

        codex.launch(
            {"workspace": WS},
            ["app-server"],
            options=LaunchOptions(
                launch_smart_routing=True,
                codex_config_catalog=codex.CodexConfigCatalog(
                    source, ["external-model", "second-model"]
                ),
            ),
        )

        assert calls[0]["configured_catalog_path"] == source
        assert calls[0]["available_models"] == ["external-model", "second-model"]
        assert calls[0]["start_model"] == "external-model"

    @pytest.mark.parametrize("custom_home", [False, True])
    @pytest.mark.parametrize(
        "managed,profile,user,expected",
        [
            ('model = "managed"', 'model = "profile"', 'model = "user"', "managed"),
            ("", 'model = "profile"', 'model = "user"', "profile"),
            ("", "", 'model = "user"', "user"),
            ('model = " "', "model = 12", 'model = "user"', "user"),
            ("", "invalid toml", 'model = "user"', "user"),
            (None, None, None, "gpt-5.6-luna"),
        ],
    )
    def test_startup_config_precedence(
        self, tmp_path, monkeypatch, custom_home, managed, profile, user, expected
    ):
        config_home = tmp_path / "codex"
        config_home.mkdir()
        managed_path = tmp_path / "managed_config.toml"
        profile_path = config_home / "ucode.config.toml"
        user_path = config_home / "config.toml"
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.delenv("CODEX_HOME", raising=False)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile_path)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.171.0")
        monkeypatch.setattr(codex, "custom_catalog_models", lambda: None)
        if custom_home:
            monkeypatch.setenv("CODEX_HOME", str(config_home))
            monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "unused.config.toml")
        for path, content in ((managed_path, managed), (profile_path, profile), (user_path, user)):
            if content is not None:
                path.write_text(content)
        calls = []
        monkeypatch.setattr(v2, "launch_codex", lambda *args, **kwargs: calls.append(kwargs))

        # Model resolution and cleanup also run before the actual smart-routing launch.
        codex.default_model({})
        assert codex.clear_model_preferences({}) is False
        codex.launch({"workspace": WS}, [], options=LaunchOptions(launch_smart_routing=True))

        assert calls[0]["start_model"] == expected
        # The routed metadata resolves from the same configured default; with none, the
        # catalog fallback only lands in start_model.
        assert calls[0]["configured_model"] == (None if expected == "gpt-5.6-luna" else expected)
        for path, content in ((managed_path, managed), (profile_path, profile), (user_path, user)):
            if content is not None:
                assert path.read_text() == content
        assert codex.settings_default_model({"codex_default_model": "admin"}) == "admin"

    @pytest.mark.parametrize("omnigent", [False, True], ids=["cli", "omnigent"])
    @pytest.mark.parametrize("platform_name", ["posix", "nt"])
    @pytest.mark.parametrize("first_prompt", [False, True])
    @pytest.mark.parametrize(
        "model_args",
        [
            [],
            ["--model", "team.models.custom"],
            ["--model=team.models.custom"],
            ["-m", "team.models.custom"],
        ],
        ids=["default-model", "split-model", "equals-model", "short-model"],
    )
    def test_owns_app_server_interposer_and_tui_lifecycle(
        self, tmp_path, monkeypatch, platform_name, first_prompt, model_args, omnigent
    ):
        processes = []
        interposer_args = {}
        stopped = []
        token_calls = []
        validation_requests = []
        validation_starts = []
        startup_check_sent = threading.Event()
        start_validation = v2.route_validation.start
        price_refreshes = []
        catalog_models = []
        prepare_catalog = codex_catalog.prepare_codex_catalog

        def catalog(binary, models, **kwargs):
            catalog_models.extend(models)
            return prepare_catalog(binary, models, **kwargs)

        monkeypatch.setattr(codex_catalog, "prepare_codex_catalog", catalog)
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR, "1")
        monkeypatch.setattr(
            v2,
            "_start_savings_price_refresh",
            lambda _workspace, _token, models, _cache, **_kwargs: price_refreshes.append(
                set(models)
            ),
        )

        def track_validation_start(*args, **kwargs):
            validation_starts.append(True)
            return start_validation(*args, **kwargs)

        monkeypatch.setattr(v2.route_validation, "start", track_validation_start)

        def validate(url, token, body, **kwargs):
            validation_requests.append((token, body, kwargs.get("headers")))
            startup_check_sent.set()
            return {"is_supported": True}, None

        monkeypatch.setattr(v2.route_validation, "_http_post_json", validate)
        if omnigent:
            monkeypatch.setenv(ISAAC_LAUNCH_MODE_ENV_VAR, ISAAC_OMNI_LAUNCH_MODE)
        user_config = tmp_path / "config.toml"
        saved_config = (
            b"[features.multi_agent_v2]\nnon_code_mode_only = true\n"
            b'root_agent_usage_hint_text = "user root hint"\n'
            b'subagent_usage_hint_text = "user child hint"\n'
        )
        user_config.write_bytes(saved_config)
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1" if first_prompt else "0")
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "0" if first_prompt else "1")
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        monkeypatch.setattr(v2, "os", SimpleNamespace(name=platform_name, environ=os.environ))
        monkeypatch.setattr(codex, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.148.0")
        monkeypatch.setattr(v2, "custom_catalog_path", lambda: None)
        monkeypatch.setattr(v2, "custom_catalog_models", lambda: None)

        class FakeProcess:
            def __init__(self, argv, **kwargs):
                self.argv = argv
                self.kwargs = kwargs
                self.terminated = False
                processes.append(self)

            def wait(self, timeout=None):
                return 0 if timeout is not None else 7

            def terminate(self):
                self.terminated = True

            def kill(self):
                raise AssertionError("clean shutdown should not need kill")

            def send_signal(self, _signal):
                raise AssertionError("test does not interrupt the TUI")

        monkeypatch.setattr(v2.subprocess, "Popen", FakeProcess)

        def get_token(workspace, profile, **_kw):
            token_calls.append((workspace, profile))
            return f"token-{len(token_calls)}"

        monkeypatch.setattr(custom_oauth, "get_databricks_token", get_token)
        monkeypatch.setattr(v2, "_free_port", lambda: 41001)
        monkeypatch.setattr(v2, "_wait_for_app_server", lambda port, timeout: True)

        def start_interposer(*args, **kwargs):
            interposer_args["args"] = args
            interposer_args["kwargs"] = kwargs
            return 41002, lambda: stopped.append(True)

        monkeypatch.setattr(codex_interposer, "start_interposer_thread", start_interposer)

        def render_overlay(*args, **kwargs):
            overlay = codex.render_overlay(*args, **kwargs)
            overlay["mcp_servers"] = {"other-server": {"command": "other-helper"}}
            return overlay

        with pytest.raises(SystemExit) as exc:
            v2.launch_codex(
                {
                    "workspace": WS,
                    "profile": "myprof",
                    "codex_models": ["system.ai.gpt-5-6-sol"],
                    "oss_models": ["system.ai.glm-5-2"],
                    "_codex_launch_provider": "provider-a",
                },
                ["--search", *model_args],
                binary="codex",
                start_model="gpt-start",
                render_overlay=render_overlay,
            )

        assert exc.value.code == 7
        expected_prices = {"system.ai.gpt-5-6-sol", "system.ai.glm-5-2"}
        if model_args:
            expected_prices.add("team.models.custom")
        assert price_refreshes == [expected_prices]
        assert set(catalog_models) == {"system.ai.gpt-5-6-sol", "system.ai.glm-5-2", "gpt-start"}
        if omnigent:
            assert validation_starts == []
            assert not startup_check_sent.is_set()
        else:
            assert validation_starts == [True]
            assert startup_check_sent.wait(3)
        validation_body = {
            "route_options": [
                {"model": "system.ai.gpt-5-6-sol", "harness": "codex"},
                {"model": "system.ai.glm-5-2", "harness": "codex"},
            ],
            "route_selector": {"router_name": v2.routing.configured_router_name()},
        }
        provider_header = {v2.route_validation.MODEL_PROVIDER_SERVICE_HEADER: "provider-a"}
        assert validation_requests == (
            [] if omnigent else [("token-1", validation_body, provider_header)]
        )
        assert processes[0].argv[:7] == [
            "codex",
            "app-server",
            "--config",
            'model_provider="Databricks"',
            "--config",
            'model="gpt-start"',
            "--config",
        ]
        assert processes[0].argv[7].startswith("model_providers.Databricks={")
        hook_override = next(
            arg for arg in processes[0].argv if arg.startswith("hooks.PreToolUse=[{")
        )
        assert 'matcher = "Agent|.*spawn_agent$"' in hook_override
        assert "codex-router-hook route-subagent" in hook_override
        assert f"--host {WS}" in hook_override
        assert "--profile myprof" in hook_override
        assert "--model system.ai.gpt-5-6-sol" in hook_override
        assert "--model system.ai.glm-5-2" in hook_override
        config_values = processes[0].argv[3 : processes[0].argv.index("--ws-auth") : 2]
        config = tomllib.loads("\n".join(config_values))
        assert config["mcp_servers"]["other-server"] == {"command": "other-helper"}
        assert config["responses_api_metadata"]["smart_router_recipe_name"] == (
            v2.routing.configured_router_name()
        )
        # No settings model exists in this launch, so the field is absent whatever the
        # caller passes.
        assert "default_model" not in config["responses_api_metadata"]
        native_overrides = config["features"]["multi_agent_v2"]
        assert native_overrides["non_code_mode_only"] is False
        assert "features.multi_agent_v2.non_code_mode_only=false" in config_values
        for key, role in (
            ("root_agent_usage_hint_text", "You are /root,"),
            ("subagent_usage_hint_text", "You are a child agent"),
        ):
            prefix = f"features.multi_agent_v2.{key}="
            hint = json.loads(
                next(arg.removeprefix(prefix) for arg in config_values if arg.startswith(prefix))
            )
            assert hint.startswith(role)
            assert v2.CODEX_V2_COLLABORATION_GUIDANCE in hint
            assert "close_agent" not in hint
            assert native_overrides[key] == hint
        assert user_config.read_bytes() == saved_config
        assert (
            "shell_environment_policy.set.UCODE_SESSION_ENV_FILE="
            + json.dumps(os.environ["UCODE_SESSION_ENV_FILE"])
        ) in config_values
        assert (
            "shell_environment_policy.set.UCODE_SMART_ROUTER_PYTHON="
            + json.dumps(os.environ["UCODE_SMART_ROUTER_PYTHON"])
        ) in config_values
        assert processes[0].argv[-2:] == [
            "--listen",
            "ws://127.0.0.1:41001",
        ]
        assert processes[0].kwargs["env"][v2.OAUTH_TOKEN_ENV_VAR] == "token-1"
        assert processes[0].kwargs["env"]["CODEX_HOME"] == str(tmp_path)
        assert v2.CODEX_INTERPOSER_TOKEN_ENV_VAR not in processes[0].kwargs["env"]
        interposer_token = interposer_args["kwargs"]["ws_token"]
        assert processes[0].argv[processes[0].argv.index("--ws-auth") + 1] == "capability-token"
        assert processes[0].argv[processes[0].argv.index("--ws-token-sha256") + 1] == (
            hashlib.sha256(interposer_token.encode()).hexdigest()
        )
        assert interposer_token not in processes[0].argv
        assert processes[1].kwargs["env"][v2.CODEX_INTERPOSER_TOKEN_ENV_VAR] == interposer_token
        tui_argv = processes[1].argv
        expected_tui_args = [
            "--remote",
            "ws://127.0.0.1:41002",
            "--remote-auth-token-env",
            v2.CODEX_INTERPOSER_TOKEN_ENV_VAR,
            *([] if model_args else ["--model", "gpt-start"]),
            "--search",
            *model_args,
        ]
        statusline_args = [
            "--config",
            "features.tui_extensions_statusline=true",
            "--config",
            'tui.status_line_provider={server = "ug-smart-router-statusline", tool = "statusline"}',
        ]
        feature_args = [
            arg
            for value in config_values
            if value.startswith("features.")
            for arg in ("--config", value)
        ]
        expected_tui_args = [*feature_args, *statusline_args[2:], *expected_tui_args]
        assert statusline_args[1] in config_values
        assert statusline_args[3] in config_values
        server_config = next(
            value
            for value in config_values
            if value.startswith("mcp_servers.ug-smart-router-statusline=")
        )
        assert json.dumps(sys.executable) in server_config
        assert (
            'args = ["-P", "-X", "utf8", "-m", "ucode.smart_routing.codex_statusline"]'
            in server_config
        )
        assert json.dumps(os.environ["UCODE_SESSION_ENV_FILE"]) in server_config
        if platform_name == "nt":
            assert tui_argv[:4] == [
                "codex",
                "--config",
                'model_provider="Databricks"',
                "--config",
            ]
            assert tui_argv[4] == processes[0].argv[7]
            assert tui_argv[5:] == expected_tui_args
        else:
            assert tui_argv == ["codex", *expected_tui_args]
        tui_config = tomllib.loads(
            "\n".join(
                tui_argv[index + 1] for index, arg in enumerate(tui_argv) if arg == "--config"
            )
        )
        assert tui_config["features"] == config["features"]
        assert not any(arg.startswith("hooks.") for arg in tui_argv)
        assert not any(arg.startswith("mcp_servers.") for arg in tui_argv)
        assert user_config.read_bytes() == saved_config
        assert interposer_args["args"] == (v2.LOOPBACK_HOST, "ws://127.0.0.1:41001")
        assert interposer_args["kwargs"]["available_models"] == [
            "system.ai.gpt-5-6-sol",
            "system.ai.glm-5-2",
        ]
        assert interposer_args["kwargs"]["session_controls"] == Path(
            os.environ["UCODE_SESSION_ENV_FILE"]
        )
        assert interposer_args["kwargs"]["workspace"] == (
            WS if first_prompt and not model_args else None
        )
        assert token_calls == [(WS, "myprof")]
        if first_prompt and not model_args:
            assert interposer_args["kwargs"]["token_provider"]() == "token-2"
            assert token_calls == [(WS, "myprof"), (WS, "myprof")]
        else:
            assert interposer_args["kwargs"]["token_provider"] is None
        assert os.environ[v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR] == ("0" if first_prompt else "1")
        assert os.environ[v2.OAUTH_TOKEN_ENV_VAR] == "token-1"
        assert interposer_args["kwargs"]["switch_message_fn"] is v2.format_routing_notice
        if omnigent:
            assert interposer_args["kwargs"]["validate_model_list"] is None
            assert validation_requests == []
        else:
            assert interposer_args["kwargs"]["validate_model_list"]() == {"routing_disabled": False}
            assert validation_requests[1:] == [
                (f"token-{len(token_calls)}", validation_body, provider_header)
            ]
        assert stopped == [True]
        assert processes[0].terminated is True

    @pytest.mark.parametrize("platform_name", ["posix", "nt"])
    @pytest.mark.parametrize("managed_model", [None, "admin-model"])
    @pytest.mark.parametrize(
        "app_server_args",
        [
            ["-c", 'model="gpt-5-5"', "app-server", "--listen", "ws://127.0.0.1:4310"],
            ["app-server", "--listen", "ws://127.0.0.1:4310"],
        ],
        ids=["caller-model", "no-caller-model"],
    )
    def test_app_server_launch_runs_the_given_command_with_routing_settings(
        self, monkeypatch, managed_model, platform_name, app_server_args
    ):
        monkeypatch.setattr(v2, "selected_version", lambda: "subagent_orch_v0")
        launches = []
        validations = []
        # Windows waits on the spawned app-server, so only there does the background check survive.
        monkeypatch.setattr(v2, "os", SimpleNamespace(name=platform_name, environ=os.environ))
        monkeypatch.setattr(codex, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.148.0")
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kw: "token")
        monkeypatch.setattr(
            v2.subprocess, "Popen", lambda *_args, **_kw: pytest.fail("started another process")
        )
        monkeypatch.setattr(
            v2.route_validation, "start", lambda *args, **_kw: validations.append(args)
        )

        def hand_off(argv):
            controls = Path(os.environ[session_env.SESSION_ENV_VAR])
            assert session_env.revision_record_path(controls).read_text() == "subagent_orch_v0"
            launches.append(argv)
            raise SystemExit(0)

        monkeypatch.setattr(v2, "exec_or_spawn", hand_off)
        state = {"workspace": WS, "profile": "myprof", "codex_models": ["system.ai.gpt-5-6-sol"]}
        if managed_model:
            state["codex_default_model"] = managed_model

        with pytest.raises(SystemExit):
            v2.launch_codex(
                state,
                app_server_args,
                binary="codex",
                start_model="gpt-start",
                configured_model=managed_model,
                render_overlay=codex.render_overlay,
            )

        [argv] = launches
        assert argv[0] == "codex"
        assert argv[-len(app_server_args) :] == app_server_args
        routing_args = argv[1 : -len(app_server_args)]
        assert set(routing_args[0::2]) == {"--config"}
        config = tomllib.loads("\n".join(routing_args[1::2]))
        # Only the managed default, which the caller's later `-c model` overrides; never ug's pick.
        assert config.get("model") == managed_model
        assert config["model_provider"] == "Databricks"
        assert config["features"]["hooks"] is True
        spawn_hook, wait_hook = config["hooks"]["PreToolUse"]
        assert "codex-router-hook route-subagent" in spawn_hook["hooks"][0]["command"]
        assert "codex-router-hook wait-agent" in wait_hook["hooks"][0]["command"]
        assert config["responses_api_metadata"]["smart_router_recipe_name"] == (
            v2.routing.configured_router_name()
        )
        # The settings model — the workspace's published default here — is reported
        # whatever the caller passes, so their `-c model="gpt-5-5"` pick is excluded;
        # with no settings model there is nothing to compare against.
        assert config["responses_api_metadata"].get("default_model") == managed_model
        assert config["shell_environment_policy"]["set"] == {
            "UCODE_SESSION_ENV_FILE": os.environ["UCODE_SESSION_ENV_FILE"],
            "UCODE_SMART_ROUTER_PYTHON": os.environ["UCODE_SMART_ROUTER_PYTHON"],
        }
        assert os.environ[v2.OAUTH_TOKEN_ENV_VAR] == "token"
        assert len(validations) == (platform_name == "nt")

    @pytest.mark.parametrize(
        ("config_version", "routes_first_prompt"),
        [("first_prompt_and_subagent_orch_v0", True), ("subagent_orch_v0", False)],
    )
    def test_app_server_launch_writes_the_first_prompt_route_command_for_its_launcher(
        self, tmp_path, monkeypatch, config_version, routes_first_prompt
    ):
        routing_file = tmp_path / "routing.json"
        launched_env = []
        monkeypatch.setenv(codex_first_prompt_util.ROUTING_FILE_ENV_VAR, str(routing_file))
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", config_version)
        monkeypatch.setenv("SMART_ROUTER_NAME", "router-m8")
        monkeypatch.setenv("UG_HEADERS", "X-Request-Tags: automation")
        monkeypatch.setattr(codex, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.148.0")
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kw: "token")
        monkeypatch.setattr(v2, "fetch_endpoint_rates", lambda *_args, **_kw: ([], None))

        def hand_off(argv):
            launched_env.append(dict(os.environ))
            raise SystemExit(0)

        monkeypatch.setattr(v2, "exec_or_spawn", hand_off)
        state = {"workspace": WS, "profile": "myprof", "codex_models": ["system.ai.gpt-5-6-sol"]}

        with pytest.raises(SystemExit):
            v2.launch_codex(
                state,
                ["-c", 'model="gpt-5-5"', "app-server", "--listen", "ws://127.0.0.1:4310"],
                binary="codex",
                start_model="gpt-start",
                render_overlay=codex.render_overlay,
            )

        # Codex and the tools it runs never see the launcher's request.
        assert codex_first_prompt_util.ROUTING_FILE_ENV_VAR not in launched_env[0]
        if not routes_first_prompt:
            assert not routing_file.exists()
            return
        routing = json.loads(routing_file.read_text())
        if os.name != "nt":
            assert routing_file.stat().st_mode & 0o777 == 0o600
        assert routing["version"] == 1
        assert routing["command"] == [
            sys.executable,
            "-P",
            "-m",
            "ucode.entrypoint",
            "smart-router-first-prompt-route",
            "--host",
            WS,
            "--profile",
            "myprof",
            "--model",
            "system.ai.gpt-5-6-sol",
        ]
        assert routing["env"] == {
            "ENABLE_SMART_ROUTING_V2": "1",
            "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0",
            "ENABLE_SMART_ROUTER_ORCHESTRATOR": "1",
            "ENABLE_SMART_ROUTING_SAVINGS": "0",
            "ENABLE_SMART_ROUTER_AUTO_MODE": "0",
            "ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI": "1",
            "ENABLE_SMART_ROUTING_EFFORT": "0",
            "SMART_ROUTER_NAME": "router-m8",
            "UCODE_SESSION_ENV_FILE": launched_env[0]["UCODE_SESSION_ENV_FILE"],
            "UG_HEADERS": "X-Request-Tags: automation",
        }

    def _run_app_server_launch_case(
        self,
        tmp_path,
        monkeypatch,
        native_catalog,
        *,
        source_model,
        catalog_source,
        launch_source,
        failure=None,
        rendered_overlay=False,
        observe_launch=None,
        offered_models=None,
        tool_args=None,
    ):
        tool_args = tool_args or ["app-server"]
        # Every launch case redirects the private session root to tmp_path: the real
        # /tmp/ug-codex-app-server-<uid> belongs to live developer sessions.
        monkeypatch.setattr(session_env.tempfile, "gettempdir", lambda: str(tmp_path))
        launches = []
        launch_owners = []
        launch_directories = []
        actual_controls = []
        token_calls = []
        empty_discovery = source_model is None and catalog_source is None and failure is None
        if empty_discovery:
            monkeypatch.setattr(codex_catalog, "prepare_codex_catalog", native_catalog)
            monkeypatch.setattr(
                codex_catalog,
                "_run_catalog_command",
                lambda *_args: subprocess.CompletedProcess(
                    [],
                    0,
                    json.dumps(
                        {"models": [{"slug": name} for name in ("gpt-start", "gpt-alternative")]}
                    ),
                ),
            )

        def get_token(*_args, **_kwargs):
            token_calls.append(True)
            return "token"

        monkeypatch.setattr(custom_oauth, "get_databricks_token", get_token)

        catalogs = {}
        for name in (catalog_source, launch_source):
            if name and name not in catalogs:
                path = tmp_path / f"{name}.json"
                path.write_text(
                    json.dumps({"models": [{"slug": f"{name}-model", "source": name}]}),
                    encoding="utf-8",
                )
                catalogs[name] = path
        monkeypatch.setattr(v2, "custom_catalog_path", lambda: catalogs.get(catalog_source))
        session_env_path = tmp_path / "launch" / "env.json"
        session_env_path.parent.mkdir()

        def prepare_session(_agent, *, directory=None):
            launch_directories.append(directory)
            controls = directory / "env.json" if directory is not None else session_env_path
            controls.write_text("{}")
            actual_controls.append(controls)
            return controls

        monkeypatch.setattr(v2, "_prepare_smart_router_session", prepare_session)
        monkeypatch.setenv(v2.SESSION_PYTHON_ENV_VAR, "python")

        warnings = []
        monkeypatch.setattr(v2, "print_warning", warnings.append)
        builder_calls = []
        if failure == "builder":

            def fail_builder(binary, names, *, workspace, get_token, include_bundled):
                builder_calls.append((workspace, get_token()))
                raise RuntimeError("catalog builder failed")

            monkeypatch.setattr(codex_catalog, "prepare_codex_catalog", fail_builder)
        elif failure == "write":

            def fail_write(*_args, **_kwargs):
                raise OSError("catalog write failed")

            monkeypatch.setattr(v2, "write_json_file", fail_write)

        launch_catalogs = {}

        def hand_off(argv):
            launches.append(argv)
            # Cleanup must stay inside the redirected test root, never the real /tmp.
            assert actual_controls[-1].is_relative_to(tmp_path)
            owner = actual_controls[-1].parent / ".codex-app-server.pid"
            launch_owners.append(owner.read_text() if owner.is_file() else None)
            config = tomllib.loads("\n".join(argv[1 : -len(tool_args)][1::2]))
            if observe_launch is not None:
                observe_launch(config, actual_controls[-1])
            if catalog := config.get("model_catalog_json"):
                launch_catalogs[catalog] = json.loads(Path(catalog).read_text())
            raise SystemExit(0)

        monkeypatch.setattr(v2, "exec_or_spawn", hand_off)
        launch_config = {"model_provider": "Databricks"}
        if source_model:
            launch_config["model"] = source_model
        if launch_source:
            launch_config["model_catalog_json"] = str(catalogs[launch_source])

        with pytest.raises(SystemExit) as exc:
            v2.launch_codex(
                {"workspace": WS},
                tool_args,
                binary="codex",
                start_model="gpt-start",
                render_overlay=lambda *_args, **_kw: (
                    dict(launch_config)
                    if rendered_overlay
                    else pytest.fail("rendered the default overlay")
                ),
                launch_config=None if rendered_overlay else launch_config,
                available_models=(
                    offered_models
                    if offered_models is not None
                    else ([] if empty_discovery else ["mps-primary"])
                ),
            )

        assert exc.value.code == 0
        [argv] = launches
        assert argv[-len(tool_args) :] == tool_args
        config = tomllib.loads("\n".join(argv[1 : -len(tool_args)][1::2]))
        assert config.get("model") == source_model
        return {
            "builder_calls": builder_calls,
            "catalogs": catalogs,
            "config": config,
            "empty_discovery": empty_discovery,
            "output": actual_controls[-1].with_suffix(".models.json"),
            "launch_catalogs": launch_catalogs,
            "launch_directories": launch_directories,
            "launch_owners": launch_owners,
            "token_calls": token_calls,
            "warnings": warnings,
        }

    @pytest.mark.parametrize("platform", ["posix", "nt"])
    def test_app_server_hook_reads_refreshed_orchestrator_prices(
        self, tmp_path, monkeypatch, native_catalog, platform
    ):
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v0")
        monkeypatch.setattr(v2, "os", SimpleNamespace(name=platform, environ=os.environ))
        # App-server launches prepare prices on every platform: a POSIX launch execs this
        # process away, so the cache must be filled before the hook can arrive, and the
        # platform param stays for the app-server session-directory branches below.
        monkeypatch.setattr(
            v2,
            "fetch_endpoint_rates",
            lambda _workspace, _token, models, **_kw: (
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
            ),
        )
        observed = []

        def observe(config, controls):
            environment = config["shell_environment_policy"]["set"]
            monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(controls))
            monkeypatch.setenv(
                "UCODE_ORCHESTRATOR_PRICE_CACHE", environment["UCODE_ORCHESTRATOR_PRICE_CACHE"]
            )
            _, prices = orchestrator._orchestrator_context({"session_id": "s1"}, "codex")
            observed.append(prices)

        self._run_app_server_launch_case(
            tmp_path,
            monkeypatch,
            native_catalog,
            source_model="managed-model",
            catalog_source=None,
            launch_source=None,
            offered_models=["system.ai.gpt-6-luna"],
            observe_launch=observe,
        )
        assert "gpt-6-luna" in observed[0]

    @pytest.mark.parametrize(
        ("source_model", "tool_args", "expected"),
        [
            ("managed-model", ["app-server"], "managed-model"),
            (None, ["app-server"], "gpt-start"),
            (
                "managed-model",
                ["--model", "system.ai.explicit-model", "app-server"],
                "system.ai.explicit-model",
            ),
            (
                "managed-model",
                ["-c", 'model="system.ai.config-model"', "app-server"],
                "system.ai.config-model",
            ),
            (
                "managed-model",
                ["-c", 'model="gpt-6.2-sol"', "app-server"],
                "gpt-6.2-sol",
            ),
            (
                "managed-model",
                ["--config", "model=system.ai.config-model", "app-server"],
                "system.ai.config-model",
            ),
            (
                "managed-model",
                ["--config=model='system.ai.config-model'", "app-server"],
                "system.ai.config-model",
            ),
            (
                "managed-model",
                ["-cmodel=system.ai.first", "app-server", "-c", "model=system.ai.second"],
                "system.ai.second",
            ),
            (
                "managed-model",
                [
                    "-c=model=system.ai.config-model",
                    "--model",
                    "system.ai.flag-model",
                    "app-server",
                ],
                "system.ai.flag-model",
            ),
            (
                "managed-model",
                [
                    "--model",
                    "system.ai.flag-model",
                    "-c",
                    "model=system.ai.config-model",
                    "app-server",
                ],
                "system.ai.flag-model",
            ),
            (
                "managed-model",
                ["-c", ' model = "system.ai.config\\u002dmodel" ', "app-server"],
                "system.ai.config-model",
            ),
        ],
    )
    def test_app_server_passes_orchestrator_root_and_price_cache(
        self, tmp_path, monkeypatch, native_catalog, source_model, tool_args, expected
    ):
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v0")
        monkeypatch.setenv("UG_CODEX_CALLER_OWNS_APP_SERVER", "1")
        monkeypatch.setattr(v2, "APP_DIR", tmp_path / "app")
        requests = []
        observed_prices = []

        def fetch_rates(_workspace, _token, models, **_kwargs):
            requests.append(models)
            return [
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
            ], None

        def observe(config, _controls):
            cache = config["shell_environment_policy"]["set"]["UCODE_ORCHESTRATOR_PRICE_CACHE"]
            observed_prices.append(pricing.read_price_cache(Path(cache)))

        monkeypatch.setattr(v2, "fetch_endpoint_rates", fetch_rates)
        result = self._run_app_server_launch_case(
            tmp_path,
            monkeypatch,
            native_catalog,
            source_model=source_model,
            catalog_source=None,
            launch_source=None,
            tool_args=tool_args,
            observe_launch=observe,
        )
        environment = result["config"]["shell_environment_policy"]["set"]
        assert environment["UCODE_ORCHESTRATOR_ROOT_MODEL"] == expected
        assert environment["UCODE_ORCHESTRATOR_PRICE_CACHE"] == str(
            pricing.price_cache_path(v2.APP_DIR / "price-cache", WS)
        )
        if expected.startswith("system.ai."):
            assert expected in requests[0]
            assert pricing.model_key(expected) in observed_prices[0]
        elif expected == "gpt-6.2-sol":
            assert "system.ai.gpt-6-2-sol" in requests[0]
            assert "gpt-6-2-sol" in observed_prices[0]
        else:
            # An unpriceable root invents no service, so no rates are fetched for it.
            assert requests == []

    def test_pruning_without_posix_user_ids_preserves_existing_sessions(
        self, tmp_path, monkeypatch
    ):
        session = tmp_path / "ug-codex-app-server-123" / "ug-session-env-existing"
        session.mkdir(parents=True)
        (session / ".codex-app-server.pid").write_text("424242")
        monkeypatch.setattr(session_env.tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(session_env, "os", SimpleNamespace())
        monkeypatch.setattr(Path, "glob", lambda *_args: pytest.fail("pruning must not scan"))

        session_env.prune_stale_codex_app_server_sessions()

        assert session.exists()

    @pytest.mark.parametrize("unsafe", ["foreign-owner", "group-writable", "planted-symlink"])
    def test_app_server_root_rejects_unsafe_roots(self, tmp_path, monkeypatch, unsafe):
        owner_uid = tmp_path.stat().st_uid
        session_uid = owner_uid + 1 if unsafe == "foreign-owner" else owner_uid
        root = tmp_path / f"ug-codex-app-server-{session_uid}"
        if unsafe == "planted-symlink":
            victim = tmp_path / "victim"
            victim.mkdir(mode=0o700)
            sentinel = victim / "keep"
            sentinel.write_text("do not delete")
            root.symlink_to(victim, target_is_directory=True)
        else:
            root.mkdir(mode=0o700)
            if unsafe == "group-writable":
                root.chmod(0o777)
            sentinel = root / "keep"
            sentinel.write_text("do not delete")
        monkeypatch.setattr(session_env.tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(
            session_env, "os", SimpleNamespace(name="posix", getuid=lambda: session_uid)
        )

        with pytest.raises(PermissionError):
            session_env.codex_app_server_session_directory()

        assert sentinel.read_text() == "do not delete"

    def test_session_directories_are_marked_at_creation(self, tmp_path, monkeypatch):
        monkeypatch.setattr(session_env.tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(session_env.os, "getuid", lambda: tmp_path.stat().st_uid, raising=False)

        directory = session_env.codex_app_server_session_directory()

        assert directory is not None
        marker = directory / ".codex-app-server.pid"
        assert marker.is_file()
        assert marker.read_text() == str(os.getpid())

    def test_pruning_continues_after_a_stale_directory_cannot_be_removed(
        self, tmp_path, monkeypatch, metrics_recorder
    ):
        root = tmp_path / "sessions"
        root.mkdir()
        blocked = root / "ug-session-env-blocked"
        removable = root / "ug-session-env-removable"
        for directory in (blocked, removable):
            directory.mkdir()
            (directory / ".codex-app-server.pid").write_text("424242")
        monkeypatch.setattr(session_env, "codex_app_server_root", lambda **_kwargs: root)
        monkeypatch.setattr(session_env.os, "getuid", lambda: root.stat().st_uid, raising=False)
        monkeypatch.setattr(session_env, "process_alive", lambda _pid: False)
        remove = session_env.shutil.rmtree

        def remove_session(path):
            if path == blocked:
                raise PermissionError("read-only stale session")
            remove(path)

        monkeypatch.setattr(session_env.shutil, "rmtree", remove_session)
        session_env.prune_stale_codex_app_server_sessions()

        assert blocked.exists()
        assert not removable.exists()
        assert any(
            labels["error_code"] == "permission_denied"
            and labels["continued_with_fallback"] is True
            for _, metric, _, labels in metrics_recorder.pending
            if metric == v2.metrics.UG_CLI_ERROR
        )

    def test_process_alive_maps_kill_signals_to_liveness(self, monkeypatch):
        monkeypatch.setattr(session_env.os, "kill", lambda *_args: None)
        assert session_env.process_alive(424242) is True

        def exited(_pid, _signal):
            raise ProcessLookupError

        monkeypatch.setattr(session_env.os, "kill", exited)
        assert session_env.process_alive(424242) is False

        def unsignalable(_pid, _signal):
            # A live process owned by another user; os.kill's PermissionError is not death.
            raise PermissionError

        monkeypatch.setattr(session_env.os, "kill", unsignalable)
        assert session_env.process_alive(424242) is True

    def test_pruning_preserves_a_session_with_a_live_foreign_process(self, tmp_path, monkeypatch):
        root = tmp_path / "sessions"
        root.mkdir()
        session = root / "ug-session-env-foreign-live"
        session.mkdir()
        (session / ".codex-app-server.pid").write_text("424242")
        (session / "orchestrator-task-example").write_text("private prompt")
        monkeypatch.setattr(session_env, "codex_app_server_root", lambda **_kwargs: root)
        monkeypatch.setattr(session_env.os, "getuid", lambda: root.stat().st_uid, raising=False)
        monkeypatch.setattr(session_env, "process_alive", lambda _pid: True)

        session_env.prune_stale_codex_app_server_sessions()

        assert (session / "orchestrator-task-example").read_text() == "private prompt"

    def test_pruning_never_follows_symlinked_session_entries(
        self, tmp_path, monkeypatch, metrics_recorder
    ):
        root = tmp_path / "sessions"
        root.mkdir()
        target = tmp_path / "keep"
        target.mkdir()
        (target / ".codex-app-server.pid").write_text("424242")
        (target / "orchestrator-task-example").write_text("private prompt")
        link = root / "ug-session-env-link"
        link.symlink_to(target, target_is_directory=True)
        aliased = root / "ug-session-env-aliased"
        aliased.mkdir()
        (aliased / "orchestrator-task-example").write_text("private prompt")
        planted = root / "planted-pid"
        planted.write_text("424242")
        (aliased / ".codex-app-server.pid").symlink_to(planted)
        monkeypatch.setattr(session_env, "codex_app_server_root", lambda **_kwargs: root)
        monkeypatch.setattr(session_env.os, "getuid", lambda: root.stat().st_uid, raising=False)
        monkeypatch.setattr(session_env, "process_alive", lambda _pid: False)

        session_env.prune_stale_codex_app_server_sessions()

        assert (target / "orchestrator-task-example").read_text() == "private prompt"
        assert (aliased / "orchestrator-task-example").read_text() == "private prompt"
        assert link.is_symlink()
        assert not metrics_recorder.pending

    @pytest.mark.parametrize(
        ("step", "error_type", "error_code"),
        [
            ("prune", PermissionError, "permission_denied"),
            ("mark", RuntimeError, "operation_failed"),
            ("marker", RuntimeError, "operation_failed"),
        ],
    )
    def test_app_server_launch_survives_cleanup_step_failure(
        self, tmp_path, monkeypatch, native_catalog, metrics_recorder, step, error_type, error_code
    ):
        def fail(*_args, **_kwargs):
            raise error_type("cleanup unavailable")

        if step == "prune":
            monkeypatch.setattr(v2, "prune_stale_codex_app_server_sessions", fail)
        elif step == "mark":
            monkeypatch.setattr(v2, "mark_codex_app_server_session", fail)
        else:
            monkeypatch.setattr(session_env, "_write_pid_marker", fail)
        uid = tmp_path.stat().st_uid
        monkeypatch.setattr(session_env.tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(session_env.os, "getuid", lambda: uid, raising=False)
        monkeypatch.setattr(v2, "os", SimpleNamespace(name="posix", environ=os.environ))
        result = self._run_app_server_launch_case(
            tmp_path,
            monkeypatch,
            native_catalog,
            source_model=None,
            catalog_source=None,
            launch_source=None,
        )

        # The marker exists from creation, so only a failed marker write falls back
        # to the default session directory; a failed prune or late mark keeps it.
        assert result["launch_owners"] == ([str(os.getpid())] if step != "marker" else [None])
        if step == "marker":
            # atomic_write_json reports the write failure as RuntimeError; the launch must
            # fall back, and the failed directory must not leak in the private root.
            root = tmp_path / f"ug-codex-app-server-{uid}"
            assert not list(root.glob("ug-session-env-*"))
        assert any("cleanup" in warning.lower() for warning in result["warnings"])
        assert any(
            labels["error_code"] == error_code and labels["continued_with_fallback"] is True
            for _, metric, _, labels in metrics_recorder.pending
            if metric == v2.metrics.UG_CLI_ERROR
        )

    def test_app_server_launch_survives_unsafe_session_root(
        self, tmp_path, monkeypatch, native_catalog, metrics_recorder
    ):
        foreign_uid = tmp_path.stat().st_uid + 1
        root = tmp_path / f"ug-codex-app-server-{foreign_uid}"
        root.mkdir(mode=0o700)
        sentinel = root / "keep"
        sentinel.write_text("do not delete")
        monkeypatch.setattr(session_env.tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(session_env.os, "getuid", lambda: foreign_uid, raising=False)
        monkeypatch.setattr(
            v2, "prune_stale_codex_app_server_sessions", lambda: pytest.fail("pruned")
        )
        monkeypatch.setattr(v2, "os", SimpleNamespace(name="posix", environ=os.environ))
        result = self._run_app_server_launch_case(
            tmp_path,
            monkeypatch,
            native_catalog,
            source_model=None,
            catalog_source=None,
            launch_source=None,
        )

        assert result["launch_directories"] == [None]
        assert result["launch_owners"] == [None]
        assert sentinel.read_text() == "do not delete"
        assert any("automatic cleanup" in warning.lower() for warning in result["warnings"])
        failures = [
            labels
            for _, metric, _, labels in metrics_recorder.pending
            if metric == v2.metrics.UG_CLI_ERROR
        ]
        assert any(
            labels["error_code"] == "permission_denied"
            and labels["continued_with_fallback"] is True
            for labels in failures
        )

    def test_app_server_launch_prunes_only_dead_marked_sessions(
        self, tmp_path, monkeypatch, native_catalog
    ):
        owner_uid = tmp_path.stat().st_uid
        root = tmp_path / f"ug-codex-app-server-{owner_uid}"
        root.mkdir(mode=0o700)
        dead = root / "ug-session-env-dead"
        live = root / "ug-session-env-live"
        unmarked = root / "ug-session-env-unmarked"
        outside = tmp_path / "ug-session-env-outside"
        for directory in (dead, live, unmarked, outside):
            directory.mkdir(mode=0o700)
            (directory / "orchestrator-task-example").write_text("private prompt")
        (dead / ".codex-app-server.pid").write_text("424242")
        (live / ".codex-app-server.pid").write_text("424243")
        (outside / ".codex-app-server.pid").write_text("424242")
        monkeypatch.setattr(session_env.tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(session_env.os, "getuid", lambda: owner_uid, raising=False)
        original_glob = Path.glob

        def scoped_glob(directory, pattern):
            assert directory != tmp_path, "must not scan the shared temp root"
            return original_glob(directory, pattern)

        monkeypatch.setattr(Path, "glob", scoped_glob)

        def check_process(pid):
            # Only the recorded dead session exits; every other pid, including this
            # launch's own live session, counts as alive.
            return pid != 424242

        monkeypatch.setattr(session_env, "process_alive", check_process)
        monkeypatch.setattr(v2, "os", SimpleNamespace(name="posix", environ=os.environ))
        result = self._run_app_server_launch_case(
            tmp_path,
            monkeypatch,
            native_catalog,
            source_model=None,
            catalog_source=None,
            launch_source=None,
        )

        assert not dead.exists()
        assert (live / "orchestrator-task-example").read_text() == "private prompt"
        assert (unmarked / "orchestrator-task-example").read_text() == "private prompt"
        assert (outside / "orchestrator-task-example").read_text() == "private prompt"
        [launch_directory] = result["launch_directories"]
        assert launch_directory.parent == root
        assert result["launch_owners"] == [str(os.getpid())]

    @pytest.mark.parametrize(
        ("source_model", "catalog_source", "launch_source", "expected_source"),
        [
            pytest.param(None, None, None, None, id="default-model"),
            pytest.param("mps-primary", None, None, None, id="explicit-model"),
            pytest.param(None, "user", None, "user", id="user-catalog"),
            pytest.param(None, "managed", "explicit", "explicit", id="launch-catalog-wins"),
        ],
    )
    def test_app_server_launch_catalog_precedence(
        self,
        tmp_path,
        monkeypatch,
        native_catalog,
        source_model,
        catalog_source,
        launch_source,
        expected_source,
    ):
        result = self._run_app_server_launch_case(
            tmp_path,
            monkeypatch,
            native_catalog,
            source_model=source_model,
            catalog_source=catalog_source,
            launch_source=launch_source,
        )

        if expected_source:
            assert Path(result["config"]["model_catalog_json"]) == result["output"]
            assert result["launch_catalogs"][str(result["output"])] == {
                "models": [
                    {
                        "slug": f"{expected_source}-model",
                        "source": expected_source,
                        "multi_agent_tools_in_code_mode": True,
                    }
                ]
            }
            assert json.loads(result["catalogs"][expected_source].read_text(encoding="utf-8")) == {
                "models": [{"slug": f"{expected_source}-model", "source": expected_source}]
            }

        if result["empty_discovery"]:
            assert Path(result["config"]["model_catalog_json"]) == result["output"]
            assert result["launch_catalogs"][str(result["output"])] == {
                "models": [
                    {"slug": name, "multi_agent_tools_in_code_mode": True}
                    for name in ("gpt-start", "gpt-alternative")
                ]
            }
            assert len(result["warnings"]) == 1
            assert "model metadata is unavailable" in result["warnings"][0]
        else:
            assert result["warnings"] == []
        assert not result["output"].parent.exists()

    def test_app_server_launch_builder_failure_keeps_launch_config(
        self, tmp_path, monkeypatch, native_catalog
    ):
        result = self._run_app_server_launch_case(
            tmp_path,
            monkeypatch,
            native_catalog,
            source_model=None,
            catalog_source=None,
            launch_source=None,
            failure="builder",
        )

        assert "model_catalog_json" not in result["config"]
        assert not result["output"].exists()
        assert result["token_calls"] == [True]
        assert result["builder_calls"] == [(WS, "token")]
        assert len(result["warnings"]) == 1
        assert "Could not enable plaintext Codex task routing" in result["warnings"][0]
        assert "catalog builder failed" in result["warnings"][0]

    @pytest.mark.parametrize(
        ("catalog_source", "launch_source", "rendered_overlay", "expected_source"),
        [
            pytest.param("managed", "explicit", False, "explicit", id="launch-catalog"),
            pytest.param("user", None, False, "user", id="configured-catalog"),
            pytest.param("user", None, True, "user", id="rendered-catalog"),
        ],
    )
    def test_app_server_launch_write_failure_keeps_source_catalog(
        self,
        tmp_path,
        monkeypatch,
        native_catalog,
        catalog_source,
        launch_source,
        rendered_overlay,
        expected_source,
    ):
        result = self._run_app_server_launch_case(
            tmp_path,
            monkeypatch,
            native_catalog,
            source_model=None,
            catalog_source=catalog_source,
            launch_source=launch_source,
            failure="write",
            rendered_overlay=rendered_overlay,
        )

        assert result["config"]["model_catalog_json"] == str(result["catalogs"][expected_source])
        assert not result["output"].exists()
        assert json.loads(result["catalogs"][expected_source].read_text(encoding="utf-8")) == {
            "models": [{"slug": f"{expected_source}-model", "source": expected_source}]
        }
        assert len(result["warnings"]) == 1
        assert "Could not enable plaintext Codex task routing" in result["warnings"][0]
        assert "catalog write failed" in result["warnings"][0]

    def test_managed_http_headers_reach_app_server_config(self, monkeypatch):
        # Smart routing rebuilds the overlay and passes it to the app-server as `-c` overrides that
        # replace the whole provider block, so the admin headers must be threaded through here too —
        # otherwise they are written to config.toml but stripped from the launched inference calls.
        processes = []
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setenv("CODEX_HOME", "/user/codex-home")
        monkeypatch.setattr(codex, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.148.0")

        class FakeProcess:
            def __init__(self, argv, **kwargs):
                self.argv = argv
                processes.append(self)

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

            def send_signal(self, _signal):
                pass

        monkeypatch.setattr(v2.subprocess, "Popen", FakeProcess)
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_a, **_k: "token")
        monkeypatch.setattr(v2, "_free_port", lambda: 41001)
        monkeypatch.setattr(v2, "_wait_for_app_server", lambda port, timeout: True)
        monkeypatch.setattr(
            codex_interposer,
            "start_interposer_thread",
            lambda *_a, **_k: (41002, lambda: None),
        )

        with pytest.raises(SystemExit):
            v2.launch_codex(
                {
                    "workspace": WS,
                    "codex_models": ["system.ai.gpt-5-6-sol"],
                    "codex_http_headers": {"x-databricks-workspace": "eng-ml-inference"},
                },
                [],
                binary="codex",
                start_model="gpt-start",
                render_overlay=codex.render_overlay,
            )

        provider_arg = next(
            arg for arg in processes[0].argv if arg.startswith("model_providers.Databricks=")
        )
        assert "x-databricks-workspace" in provider_arg
        assert "eng-ml-inference" in provider_arg

    def test_v2_pre_tool_hook_leaves_saved_hooks_to_codex(self, tmp_path, monkeypatch):
        codex_home = tmp_path / ".codex"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            "[[hooks.PreToolUse]]\n"
            'matcher = "Bash"\n'
            "[[hooks.PreToolUse.hooks]]\n"
            'type = "command"\n'
            'command = "user-policy"\n',
            encoding="utf-8",
        )
        monkeypatch.setenv("CODEX_HOME", str(codex_home))

        before = (codex_home / "config.toml").read_bytes()
        configured = v2._v2_hooks(
            {"workspace": WS, "profile": "myprof"},
            ["system.ai.gpt-5-6-sol"],
            prompt_route_launch=False,
        )["PreToolUse"]

        assert len(configured) == 2
        assert configured[0]["matcher"] == "Agent|.*spawn_agent$"
        assert configured[1]["matcher"] == "^(?:multi_agent_v\\d+__)?wait_agent$"
        assert "--model system.ai.gpt-5-6-sol" in configured[0]["hooks"][0]["command"]
        assert (codex_home / "config.toml").read_bytes() == before

    def test_v2_pre_tool_hook_uses_current_model(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ucode.databricks.ug_binary", lambda: "/bin/ug")
        codex_home = tmp_path / ".codex"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            "[[hooks.PreToolUse]]\n"
            'matcher = "Agent|.*spawn_agent$"\n'
            "[[hooks.PreToolUse.hooks]]\n"
            'type = "command"\n'
            'command = "ucode codex-router-hook route-subagent --model old"\n',
            encoding="utf-8",
        )
        monkeypatch.setenv("CODEX_HOME", str(codex_home))

        configured = v2._v2_hooks(
            {"workspace": WS, "profile": "myprof"},
            ["system.ai.gpt-5-6-sol"],
            prompt_route_launch=False,
        )["PreToolUse"]

        routing_commands = [
            hook["command"]
            for group in configured
            for hook in group["hooks"]
            if "codex-router-hook route-subagent" in hook["command"]
        ]
        assert len(routing_commands) == 1
        assert routing_commands[0].startswith("/bin/ug codex-router-hook route-subagent ")
        assert "--model system.ai.gpt-5-6-sol" in routing_commands[0]
        assert "--model old" not in routing_commands[0]

    def test_missing_cached_models_starts_with_bootstrap_model(self, monkeypatch):
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(
            custom_oauth, "get_databricks_token", lambda workspace, profile, **_kw: "token"
        )
        monkeypatch.setattr(codex, "agent_version", lambda binary: "unknown")
        monkeypatch.setattr(v2, "_free_port", lambda: 41001)
        monkeypatch.setattr(v2, "_wait_for_app_server", lambda port, timeout: True)
        monkeypatch.setattr(
            v2.subprocess,
            "Popen",
            lambda *args, **kwargs: type(
                "Process",
                (),
                {
                    "wait": lambda self, timeout=None: 0,
                    "terminate": lambda self: None,
                    "kill": lambda self: None,
                },
            )(),
        )
        monkeypatch.setattr(
            codex_interposer,
            "start_interposer_thread",
            lambda *args, **kwargs: (41002, lambda: None),
        )

        with pytest.raises(SystemExit) as exc:
            v2.launch_codex(
                {"workspace": WS},
                [],
                binary="codex",
                start_model="gpt-5.6-luna",
                render_overlay=codex.render_overlay,
            )

        assert exc.value.code == 0


class TestCustomCatalogModels:
    def _catalog(self, path, slugs):
        path.write_text(
            json.dumps({"models": [{"slug": slug, "visibility": "list"} for slug in slugs]}),
            encoding="utf-8",
        )
        return path

    def _settings(self, tmp_path, monkeypatch, *, managed=None, cli=None, default=None):
        home = tmp_path / "codex-home"
        home.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(home))
        managed_path = tmp_path / "managed_config.toml"
        cli_path = home / "ucode.config.toml"
        default_path = home / "config.toml"
        for path, catalog in (
            (managed_path, managed),
            (cli_path, cli),
            (default_path, default),
        ):
            if catalog:
                text = "model_catalog_json = " + json.dumps(str(catalog)) + "\n"
            else:
                text = 'model = "gpt-5"\n'
            path.write_text(text, encoding="utf-8")
        monkeypatch.setattr(codex_config, "codex_managed_config_path", lambda: managed_path)
        monkeypatch.setattr(codex_config, "DEFAULT_CODEX_CONFIG_PATH", cli_path)

    @pytest.mark.parametrize(
        ("managed_catalog", "cli_catalog", "default_catalog", "expected"),
        [
            ("gpt-managed", "gpt-cli", "gpt-default", ["gpt-managed"]),
            (None, "gpt-cli", "gpt-default", ["gpt-cli"]),
            (None, None, "gpt-default", ["gpt-default"]),
            (None, None, None, None),
        ],
    )
    def test_config_precedence(
        self,
        tmp_path,
        monkeypatch,
        managed_catalog,
        cli_catalog,
        default_catalog,
        expected,
    ):
        managed, cli, default = (
            self._catalog(tmp_path / f"{name}.json", [slug]) if slug else None
            for name, slug in (
                ("managed", managed_catalog),
                ("cli", cli_catalog),
                ("default", default_catalog),
            )
        )
        self._settings(tmp_path, monkeypatch, managed=managed, cli=cli, default=default)

        assert codex_config.custom_catalog_models() == expected

    def test_catalog_path_uses_config_precedence(self, tmp_path, monkeypatch):
        managed = self._catalog(tmp_path / "managed.json", ["gpt-managed"])
        cli = self._catalog(tmp_path / "cli.json", ["gpt-cli"])
        default = self._catalog(tmp_path / "default.json", ["gpt-default"])
        self._settings(tmp_path, monkeypatch, managed=managed, cli=cli, default=default)

        assert codex_config.custom_catalog_path() == managed

    def test_unreadable_catalog_warns_and_falls_back(self, tmp_path, monkeypatch):
        self._settings(tmp_path, monkeypatch, cli=tmp_path / "missing.json")
        warnings = []
        monkeypatch.setattr(codex_config, "print_warning", warnings.append)

        assert codex_config.custom_catalog_models() is None
        assert len(warnings) == 1
        assert "falling back to the cached model services" in warnings[0]

    def _catalog_with_visibility(self, path, rows):
        path.write_text(
            json.dumps({"models": [{"slug": slug, "visibility": vis} for slug, vis in rows]}),
            encoding="utf-8",
        )
        return path

    def test_only_visible_models_offered_to_router(self, tmp_path, monkeypatch):
        catalog = self._catalog_with_visibility(
            tmp_path / "cli.json",
            [
                ("system.ai.glm-5-3", "list"),
                ("glm-5-3", "hide"),
                ("system.ai.gpt-5-6-luna", "list"),
                ("gpt-5.6-luna", "hide"),
                ("gpt-5-6-luna", "hide"),
            ],
        )
        self._settings(tmp_path, monkeypatch, cli=catalog)

        assert codex_config.custom_catalog_models() == [
            "system.ai.glm-5-3",
            "system.ai.gpt-5-6-luna",
        ]

    @pytest.mark.parametrize("write_fails", [False, True])
    def test_launch_prefers_catalog_over_cached_models(
        self, tmp_path, monkeypatch, capsys, write_fails
    ):
        self._settings(
            tmp_path,
            monkeypatch,
            cli=self._catalog(tmp_path / "cli.json", ["gpt-6-astra", "gpt-6-b"]),
        )
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kw: "token")
        monkeypatch.setattr(v2, "_free_port", lambda: 41001)
        monkeypatch.setattr(v2, "_wait_for_app_server", lambda port, timeout: True)
        monkeypatch.setattr(codex, "agent_version", lambda _binary: "0.156.0")
        monkeypatch.setattr(codex, "ug_version", lambda: "test")
        launched = []
        launch_catalogs = {}
        warnings = []
        monkeypatch.setattr(v2, "print_warning", warnings.append)
        if write_fails:

            def fail_write(*_args, **_kwargs):
                raise OSError("catalog write failed")

            monkeypatch.setattr(v2, "write_json_file", fail_write)

        class FakeProcess:
            def __init__(self, argv, **kwargs):
                launched.append(argv)
                for arg in argv:
                    if arg.startswith("model_catalog_json="):
                        path = json.loads(arg.split("=", 1)[1])
                        launch_catalogs[path] = json.loads(Path(path).read_text())

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

        monkeypatch.setattr(v2.subprocess, "Popen", FakeProcess)
        interposer_kwargs = {}

        def start_interposer(*args, **kwargs):
            interposer_kwargs.update(kwargs)
            return 41002, lambda: None

        monkeypatch.setattr(codex_interposer, "start_interposer_thread", start_interposer)

        with pytest.raises(SystemExit):
            v2.launch_codex(
                {"workspace": WS, "codex_models": ["system.ai.gpt-5-6-sol"]},
                [],
                binary="codex",
                start_model="gpt-6-astra",
                render_overlay=codex.render_overlay,
            )

        assert interposer_kwargs["available_models"] == ["gpt-6-astra", "gpt-6-b"]
        catalog_override = next(arg for arg in launched[0] if arg.startswith("model_catalog_json="))
        session_catalog = Path(json.loads(catalog_override.split("=", 1)[1]))
        source_catalog = tmp_path / "cli.json"
        if write_fails:
            assert session_catalog == source_catalog
            assert len(warnings) == 1
            assert "catalog write failed" in warnings[0]
        else:
            assert session_catalog != source_catalog
            expected = json.loads(source_catalog.read_text())
            for model in expected["models"]:
                model["multi_agent_tools_in_code_mode"] = True
            assert launch_catalogs[str(session_catalog)] == expected
            assert not session_catalog.parent.exists()
            assert warnings == []
        assert all(
            "multi_agent_tools_in_code_mode" not in row
            for row in json.loads(source_catalog.read_text())["models"]
        )
        hook_override = next(arg for arg in launched[0] if arg.startswith("hooks.PreToolUse="))
        assert "--model gpt-6-astra" in hook_override
        assert "--model gpt-6-b" in hook_override
        assert "gpt-5-6-sol" not in hook_override
        assert "Smart routing:" not in capsys.readouterr().out

    def test_start_model_comes_from_custom_catalog(self, monkeypatch):
        calls = []
        monkeypatch.setattr(codex, "agent_version", lambda _binary: "0.171.0")
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(codex, "clear_model_preferences", lambda state: False)
        monkeypatch.setattr(codex, "settings_default_model", lambda state: None)
        monkeypatch.setattr(codex, "custom_catalog_models", lambda: ["gpt-6-astra", "gpt-6-b"])

        def launch_v2(state, tool_args, **kwargs):
            calls.append(kwargs)
            raise SystemExit(0)

        monkeypatch.setattr(v2, "launch_codex", launch_v2)

        with pytest.raises(SystemExit):
            codex.launch(
                {"workspace": WS, "codex_models": ["system.ai.gpt-5-6-luna"]},
                [],
                options=LaunchOptions(launch_smart_routing=True),
            )

        assert calls[0]["start_model"] == "gpt-6-astra"


def test_app_server_that_never_becomes_ready_is_terminated(monkeypatch):
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setattr(codex, "agent_version", lambda binary: "0.171.0")
    monkeypatch.setattr(codex, "ug_version", lambda: "test")
    monkeypatch.setattr(v2, "launch_token", lambda state, workspace, **kwargs: "token")
    monkeypatch.setattr(v2, "_wait_for_app_server", lambda port, timeout: False)
    processes = []

    class Child:
        def __init__(self, argv, **kwargs):
            self.terminated = False
            processes.append(self)

        def wait(self, timeout=None):
            return 0

        def terminate(self):
            self.terminated = True

    monkeypatch.setattr(v2.subprocess_cross_os, "popen", Child)
    with pytest.raises(RuntimeError, match="did not become ready"):
        v2.launch_codex(
            {"workspace": "https://workspace.example", "codex_models": ["test-model"]},
            [],
            binary="codex",
            start_model="test-model",
            render_overlay=codex.render_overlay,
        )
    assert len(processes) == 1
    assert processes[0].terminated


def test_interposer_startup_failure_is_propagated(monkeypatch):
    async def fail_to_serve(*args, **kwargs):
        raise OSError("bind failed")

    monkeypatch.setattr(codex_interposer, "_serve", fail_to_serve)

    with pytest.raises(RuntimeError, match="failed to start") as exc:
        codex_interposer.start_interposer_thread(
            v2.LOOPBACK_HOST,
            "ws://127.0.0.1:41001",
            "model-x",
        )

    assert isinstance(exc.value.__cause__, OSError)


class TestInterposerSession:
    def _turn_start(self, model: str, thread_id: str = "t1", prompt: str = "Fix the parser") -> str:
        return json.dumps(
            {
                "method": codex_interposer.TURN_START,
                "id": 1,
                "params": {
                    "threadId": thread_id,
                    "input": [{"type": "text", "text": prompt}],
                    "model": model,
                },
            }
        )

    @pytest.fixture
    def orchestrated_root(self, tmp_path, monkeypatch):
        controls: dict[str, str] = {}
        session_env.start_session(controls, directory=tmp_path)
        for name, value in controls.items():
            monkeypatch.setenv(name, value)
        monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
        monkeypatch.setenv(ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "1")
        launch_root = "system.ai.gpt-6-2-sol"
        monkeypatch.setenv(SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, launch_root)
        return launch_root

    def test_model_switch_updates_only_its_conversation_root(self, orchestrated_root):
        session = codex_interposer._Session(target_model=None, log=lambda _message: None)
        for thread, model in (("a", "system.ai.gpt-6-luna"), ("b", "system.ai.glm-5-3")):
            session.on_engine_frame(
                json.dumps(
                    {
                        "method": "thread/settings/updated",
                        "params": {"threadId": thread, "threadSettings": {"model": model}},
                    }
                )
            )
        assert orchestrator._session_root_model({"session_id": "a"}, AGENT_CODEX) == (
            "system.ai.gpt-6-luna"
        )
        assert orchestrator._session_root_model({"session_id": "b"}, AGENT_CODEX) == (
            "system.ai.glm-5-3"
        )

    @pytest.mark.parametrize(
        "synthetic", [session_env.AUTO_MODEL, "ug-auto-1a2b3c4d5e6f-gpt-6-luna"]
    )
    def test_auto_model_never_becomes_the_recorded_root(self, orchestrated_root, synthetic):
        session = codex_interposer._Session(target_model=None, log=lambda _message: None)
        for model in ("system.ai.gpt-6-luna", synthetic):
            session.on_engine_frame(
                json.dumps(
                    {
                        "method": "thread/settings/updated",
                        "params": {"threadId": "a", "threadSettings": {"model": model}},
                    }
                )
            )
        assert orchestrator._session_root_model({"session_id": "a"}, AGENT_CODEX) == (
            "system.ai.gpt-6-luna"
        )

    def test_first_turn_clears_stale_root_only_for_that_thread(self, orchestrated_root):
        current = {"session_id": "t1"}
        other = {"session_id": "t2"}
        assert orchestrator.record_session_root_model(current, "stale-root", agent=AGENT_CODEX)
        assert orchestrator.record_session_root_model(other, "other-root", agent=AGENT_CODEX)
        assert orchestrator._orchestrator_context(current, AGENT_CODEX)[0] == "stale-root"
        session = codex_interposer._Session(None, log=lambda _m: None)
        frame = self._turn_start("frame-model")

        assert session.on_tui_frame(frame) == codex_interposer.TuiFrameResult(
            frame, needs_settings_update=False
        )
        assert orchestrator._orchestrator_context(current, AGENT_CODEX)[0] == orchestrated_root
        assert orchestrator._orchestrator_context(other, AGENT_CODEX)[0] == "other-root"
        assert orchestrator.record_session_root_model(current, "later-root", agent=AGENT_CODEX)
        session.on_tui_frame(self._turn_start("later-model"))
        assert orchestrator._orchestrator_context(current, AGENT_CODEX)[0] == "later-root"

    def test_first_turn_records_the_selected_root(self, orchestrated_root):
        payload = {"session_id": "t1"}
        session = codex_interposer._Session(
            None,
            log=lambda _m: None,
            route_decision=lambda _prompt, _session_id=None: (
                codex_interposer.routing.RoutingDecision(model="system.ai.glm-5-3"),
                None,
            ),
        )
        frame = self._turn_start("launch-model")

        result = session.on_tui_frame(frame)

        assert json.loads(result.frame)["params"]["model"] == "system.ai.glm-5-3"
        assert result.needs_settings_update
        assert orchestrator._orchestrator_context(payload, AGENT_CODEX)[0] == "system.ai.glm-5-3"

    @pytest.mark.parametrize("prompt", ["Fix the parser", ""])
    def test_failed_or_missing_first_selection_keeps_launch_model(self, orchestrated_root, prompt):
        calls = []

        def fail_selection(text, _session_id=None):
            calls.append(text)
            return None, "selection failed"

        session = codex_interposer._Session(
            None, log=lambda _m: None, route_decision=fail_selection
        )
        frame = self._turn_start("frame-model", prompt=prompt)
        other = {"session_id": "other"}
        assert orchestrator.record_session_root_model(other, "other-root", agent=AGENT_CODEX)

        assert session.on_tui_frame(frame) == codex_interposer.TuiFrameResult(
            frame, needs_settings_update=False
        )
        assert calls == ([prompt] if prompt else [])
        assert orchestrator._orchestrator_context({"session_id": "t1"}, AGENT_CODEX)[0] == (
            orchestrated_root
        )
        assert orchestrator._orchestrator_context(other, AGENT_CODEX)[0] == "other-root"

    def test_switches_first_turn(self):
        sess = codex_interposer._Session("gpt-5.5", log=lambda _m: None)
        result = sess.on_tui_frame(self._turn_start("system.ai.gpt-5-6-luna"))
        assert json.loads(result.frame)["params"]["model"] == "gpt-5.5"
        assert result.needs_settings_update

    def test_does_not_schedule_notification_when_model_is_already_selected(self):
        sess = codex_interposer._Session("gpt-5.5", log=lambda _m: None)
        frame = self._turn_start("gpt-5.5")
        assert sess.on_tui_frame(frame) == codex_interposer.TuiFrameResult(
            frame, needs_settings_update=False
        )
        assert sess.on_engine_frame(self._turn_started("turn-1")) == []
        later_selection = self._turn_start("gpt-5.6")
        assert sess.on_tui_frame(later_selection) == codex_interposer.TuiFrameResult(
            later_selection, needs_settings_update=False
        )

    def test_non_turn_frames_pass_through(self):
        sess = codex_interposer._Session("gpt-5.5", log=lambda _m: None)
        frame = json.dumps({"method": "initialize", "id": 1, "params": {}})
        assert sess.on_tui_frame(frame) == codex_interposer.TuiFrameResult(
            frame, needs_settings_update=False
        )

    def _turn_started(self, turn_id: str, thread_id: str = "t1") -> str:
        return json.dumps(
            {
                "method": codex_interposer.TURN_STARTED,
                "params": {"threadId": thread_id, "turn": {"id": turn_id}},
            }
        )

    def test_injects_note_when_switched_turn_starts(self):
        sess = codex_interposer._Session("gpt-5.5", log=lambda _m: None)
        sess.on_tui_frame(self._turn_start("luna"))
        injected = sess.on_engine_frame(self._turn_started("turn-1"))
        settings = next(m for m in injected if m["method"] == codex_interposer.SETTINGS_UPDATED)
        assert settings["params"]["threadId"] == "t1"
        assert settings["params"]["threadSettings"]["model"] == "gpt-5.5"

    def test_injects_switch_note_as_agent_message_when_message_set(self):
        sess = codex_interposer._Session(
            "gpt-5.5", log=lambda _m: None, switch_message="selected glm-5-2 because X"
        )
        sess.on_tui_frame(self._turn_start("luna"))
        injected = sess.on_engine_frame(self._turn_started("turn-1"))
        started = next(m for m in injected if m["method"] == codex_interposer.ITEM_STARTED)
        completed = next(m for m in injected if m["method"] == codex_interposer.ITEM_COMPLETED)
        assert started["params"]["turnId"] == "turn-1"
        assert completed["params"]["turnId"] == "turn-1"
        for frame in (started, completed):
            item = frame["params"]["item"]
            assert item["type"] == "agentMessage"
            assert item["text"] == "selected glm-5-2 because X"
        assert started["params"]["item"]["id"] == completed["params"]["item"]["id"]

    def test_no_note_without_message(self):
        sess = codex_interposer._Session("gpt-5.5", log=lambda _m: None)
        sess.on_tui_frame(self._turn_start("luna"))
        injected = sess.on_engine_frame(self._turn_started("turn-1"))
        assert [m["method"] for m in injected] == [codex_interposer.SETTINGS_UPDATED]

    def test_routes_only_first_turn_and_preserves_later_model_selection(self):
        sess = codex_interposer._Session("gpt-5.5", log=lambda _m: None)
        sess.on_tui_frame(self._turn_start("luna"))
        assert sess.on_engine_frame(self._turn_started("turn-1"))
        second_turn = self._turn_start("luna")
        assert sess.on_tui_frame(second_turn) == codex_interposer.TuiFrameResult(
            second_turn, needs_settings_update=False
        )
        assert sess.on_engine_frame(self._turn_started("turn-2")) == []

    def test_routes_first_prompt_and_uses_returned_model_and_rationale(self):
        calls = []

        def select(prompt, _session_id=None):
            calls.append(prompt)
            return (
                codex_interposer.routing.RoutingDecision(
                    model="claude-opus-4-8",
                    rationale="Task classified as bugfix.",
                ),
                None,
            )

        sess = codex_interposer._Session(
            None,
            log=lambda _m: None,
            available_models=["claude-opus-4-8", "gpt-5.5"],
            route_decision=select,
            switch_message_fn=v2.format_routing_notice,
        )

        result = sess.on_tui_frame(self._turn_start("gpt-5.5", prompt="Fix issue #42"))

        assert calls == ["Fix issue #42"]
        assert json.loads(result.frame)["params"]["model"] == "claude-opus-4-8"
        assert result.needs_settings_update
        assert "Task classified as bugfix." in sess.switch_message

    def test_maps_selected_uc_gpt_model_and_shows_routing_notice(self):
        def select(_prompt, _session_id=None):
            return (
                codex_interposer.routing.RoutingDecision(
                    model="system.ai.gpt-5-6-luna",
                    rationale="Trivial task.",
                ),
                None,
            )

        sess = codex_interposer._Session(
            None,
            log=lambda _m: None,
            route_decision=select,
            switch_message_fn=v2._switch_message,
        )
        frame = self._turn_start("system.ai.gpt-5-6-luna")

        result = sess.on_tui_frame(frame)
        assert json.loads(result.frame)["params"]["model"] == "gpt-5.6-luna"
        injected = sess.on_engine_frame(self._turn_started("turn-1"))

        assert [message["method"] for message in injected] == [
            codex_interposer.SETTINGS_UPDATED,
            codex_interposer.ITEM_STARTED,
            codex_interposer.ITEM_COMPLETED,
        ]
        assert "Selected Model : gpt-5.6-luna" in (injected[1]["params"]["item"]["text"])

    def test_routes_first_prompt_to_oss_model(self):
        def select(_prompt, _session_id=None):
            return (
                codex_interposer.routing.RoutingDecision(
                    model="system.ai.glm-5-2",
                    rationale="Short isolated task.",
                ),
                None,
            )

        sess = codex_interposer._Session(
            None,
            log=lambda _m: None,
            available_models=["system.ai.gpt-5-6-sol", "system.ai.glm-5-2"],
            route_decision=select,
            switch_message_fn=v2._switch_message,
        )

        result = sess.on_tui_frame(self._turn_start("system.ai.gpt-5-6-sol"))

        assert json.loads(result.frame)["params"]["model"] == "system.ai.glm-5-2"
        assert result.needs_settings_update
        assert "Selected Model : system.ai.glm-5-2" in sess.switch_message

    def test_router_failure_keeps_original_model(self):
        sess = codex_interposer._Session(
            None,
            log=lambda _m: None,
            route_decision=lambda prompt, _session_id=None: (None, "router unavailable"),
        )
        frame = self._turn_start("gpt-start")

        assert sess.on_tui_frame(frame) == codex_interposer.TuiFrameResult(
            frame, needs_settings_update=False
        )

    def test_rewrites_nested_collaboration_mode_model(self):
        """The app-server re-derives the thread model from
        collaborationMode.settings.model on every turn/start, so the
        interposer must rewrite that nested field too — not just the
        top-level ``model`` field."""
        sess = codex_interposer._Session(
            None,
            log=lambda _m: None,
            route_decision=lambda _p, _session_id=None: (
                codex_interposer.routing.RoutingDecision(
                    model="gpt-5.6-luna",
                    rationale="trivial",
                ),
                None,
            ),
            switch_message_fn=v2._switch_message,
        )
        frame = json.dumps(
            {
                "method": codex_interposer.TURN_START,
                "id": 1,
                "params": {
                    "threadId": "t1",
                    "input": [{"type": "text", "text": "hello"}],
                    "model": "gpt-6-astra",
                    "collaborationMode": {
                        "mode": "default",
                        "settings": {
                            "model": "gpt-6-astra",
                            "reasoning_effort": "high",
                        },
                    },
                },
            }
        )
        result = sess.on_tui_frame(frame)
        parsed = json.loads(result.frame)
        assert parsed["params"]["model"] == "gpt-5.6-luna"
        assert parsed["params"]["collaborationMode"]["settings"]["model"] == "gpt-5.6-luna"
        assert result.needs_settings_update

    def _routed_effort_session(
        self,
        effort="high",
        thread_effort=None,
        routed_model="gpt-5.6-luna",
        *,
        include_model_list=True,
        switch_message_fn=v2._switch_message,
    ):
        def select(_prompt, _session_id=None):
            return (
                codex_interposer.routing.RoutingDecision(
                    model=routed_model,
                    rationale="trivial",
                    reasoning_effort=effort,
                ),
                None,
            )

        sess = codex_interposer._Session(
            None,
            log=lambda _m: None,
            route_decision=select,
            switch_message_fn=switch_message_fn,
        )
        sess.on_engine_frame(
            json.dumps(
                {
                    "method": "thread/settings/updated",
                    "params": {
                        "threadId": "t1",
                        "threadSettings": {
                            "model": "gpt-6-astra",
                            "effort": thread_effort,
                            "collaborationMode": {
                                "mode": "default",
                                "settings": {
                                    "model": "gpt-6-astra",
                                    "reasoning_effort": thread_effort,
                                },
                            },
                        },
                    },
                }
            )
        )
        if include_model_list:
            sess.on_engine_frame(
                self._model_list(
                    ["gpt-6-astra", "gpt-5.6-luna"], ["low", "medium", "high", "xhigh"]
                )
            )
        return sess

    def _model_list(self, models, efforts, default="medium"):
        data = [
            {
                "id": model,
                "model": model,
                "defaultReasoningEffort": default,
                "supportedReasoningEfforts": [
                    {"reasoningEffort": level, "description": ""} for level in efforts
                ],
            }
            for model in models
        ]
        return json.dumps({"id": "model-list-1", "result": {"data": data, "nextCursor": None}})

    def _engine_settings(self, sess, effort):
        sess.on_engine_frame(
            json.dumps(
                {
                    "method": "thread/settings/updated",
                    "params": {
                        "threadId": "t1",
                        "threadSettings": {
                            "model": "gpt-5.6-luna",
                            "effort": effort,
                            "collaborationMode": {
                                "mode": "default",
                                "settings": {"model": "gpt-5.6-luna", "reasoning_effort": effort},
                            },
                        },
                    },
                }
            )
        )

    def _turn_completed(self, thread_id="t1", turn_id="turn-1"):
        return json.dumps(
            {
                "method": "turn/completed",
                "params": {"threadId": thread_id, "turn": {"id": turn_id}},
            }
        )

    def test_routed_effort_applied_and_restored_after_turn(self):
        sess = self._routed_effort_session(thread_effort="low")
        result = sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        assert result.needs_settings_update
        assert sess.routed_effort == "high"
        assert sess.effort_restore == "low"
        # The apply-time chip injection carries the effort and its collaboration mirror.
        injected = sess.on_engine_frame(self._turn_started("turn-1"))
        settings = next(f for f in injected if f["method"] == "thread/settings/updated")["params"][
            "threadSettings"
        ]
        assert settings["effort"] == "high"
        assert settings["collaborationMode"]["settings"]["reasoning_effort"] == "high"
        sess.note_effort_applied()
        self._engine_settings(sess, "high")
        restore = sess.on_engine_frame(self._turn_completed())
        assert sess.routed_effort is None
        request = sess.take_upstream_requests()[0]
        assert request["method"] == "thread/settings/update"
        assert request["params"]["effort"] == "low"
        assert restore[0]["params"]["threadSettings"]["effort"] == "low"

    def test_routed_effort_restore_never_fights_a_mid_turn_change(self):
        sess = self._routed_effort_session(thread_effort="low")
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        sess.note_effort_applied()
        sess.on_engine_frame(self._turn_started("turn-1"))
        # The user raises effort past the routed level while the turn runs.
        self._engine_settings(sess, "max")
        assert sess.on_engine_frame(self._turn_completed()) == []
        assert sess.take_upstream_requests() == []
        assert sess.routed_effort is None

    def test_child_thread_turn_completions_do_not_restore_effort(self):
        # A spawned child runs and completes on another thread mid-turn; its frames
        # adopt their thread id, but only the routed thread's own completion may
        # restore the effort, and its settings must not read as a user change.
        sess = self._routed_effort_session(thread_effort="low")
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        sess.note_effort_applied()
        sess.on_engine_frame(self._turn_started("turn-1"))
        child = self._turn_completed(thread_id="child-thread", turn_id="child-turn")
        assert sess.on_engine_frame(child) == []
        assert sess.take_upstream_requests() == []
        assert sess.routed_effort == "high"
        # The child's settings arriving mid-turn do not clobber the pinned snapshot.
        sess.on_engine_frame(
            json.dumps(
                {
                    "method": "thread/settings/updated",
                    "params": {
                        "threadId": "child-thread",
                        "threadSettings": {"model": "gpt-6-astra", "effort": "low"},
                    },
                }
            )
        )
        restore = sess.on_engine_frame(self._turn_completed())
        assert sess.take_upstream_requests()[0]["params"] == {
            "threadId": "t1",
            "effort": "low",
        }
        assert restore[0]["params"]["threadSettings"]["effort"] == "low"

    def test_same_value_explicit_edit_takes_effort_ownership(self):
        # Selecting the routed value explicitly is still the user acting: the
        # restore must not overwrite their choice with the pre-route effort.
        sess = self._routed_effort_session(thread_effort="low")
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        sess.note_effort_applied()
        sess.on_engine_frame(self._turn_started("turn-1"))
        edit = json.dumps(
            {
                "id": 7,
                "method": "thread/settings/update",
                "params": {"threadId": "t1", "effort": "high"},
            }
        )
        assert sess.on_tui_frame(edit).frame == edit
        assert sess.routed_effort is None
        assert sess.on_engine_frame(self._turn_completed()) == []
        assert sess.take_upstream_requests() == []

    def test_routed_effort_not_applied_without_a_restorable_value(self):
        notices = []
        sess = self._routed_effort_session(
            thread_effort=None,
            include_model_list=False,
            switch_message_fn=lambda model, reason, effort: notices.append(effort) or "notice",
        )
        sess.on_engine_frame(
            json.dumps(
                {
                    "result": {
                        "data": [
                            {
                                "id": "gpt-5.6-luna",
                                "supportedReasoningEfforts": [
                                    {"reasoningEffort": level}
                                    for level in ("low", "medium", "high")
                                ],
                            }
                        ]
                    }
                }
            )
        )
        result = sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        assert sess.routed_effort is None
        # The model switch still routes; only the effort is skipped, and the notice
        # does not claim an effort that was not applied.
        assert result.needs_settings_update
        assert json.loads(result.frame)["params"]["model"] == "gpt-5.6-luna"
        assert notices == [None]

    def test_routed_effort_restores_to_model_default_without_user_effort(self):
        sess = self._routed_effort_session(thread_effort=None)
        sess.on_engine_frame(
            json.dumps(
                {
                    "result": {
                        "data": [
                            {"id": "gpt-5.6-luna", "defaultReasoningEffort": "low"},
                        ]
                    }
                }
            )
        )
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        assert sess.routed_effort == "high"
        assert sess.effort_restore == "low"
        sess.note_effort_applied()
        sess.on_engine_frame(self._turn_started("turn-1"))
        self._engine_settings(sess, "high")
        sess.on_engine_frame(self._turn_completed())
        assert sess.take_upstream_requests()[0]["params"]["effort"] == "low"

    def test_realistic_collab_frames_apply_or_yield_effort(self):
        # The TUI mirrors the thread's effort into collaborationMode on every turn:
        # null when the user set none (so the router's effort applies) and the user's
        # value when one is set (so it wins over the router's).
        def turn_with_mirror(effort):
            frame = json.loads(self._turn_start("gpt-6-astra"))
            frame["params"]["collaborationMode"] = {
                "mode": "default",
                "settings": {"model": "gpt-6-astra", "reasoning_effort": effort},
            }
            return json.dumps(frame)

        unset = self._routed_effort_session(thread_effort=None)
        unset.on_engine_frame(
            json.dumps(
                {"result": {"data": [{"id": "gpt-5.6-luna", "defaultReasoningEffort": "medium"}]}}
            )
        )
        result = unset.on_tui_frame(turn_with_mirror(None))
        assert unset.routed_effort == "high"
        mirror = json.loads(result.frame)["params"]["collaborationMode"]["settings"]
        assert mirror["reasoning_effort"] == "high"
        assert mirror["model"] == "gpt-5.6-luna"

        explicit = self._routed_effort_session(thread_effort=None)
        frame = turn_with_mirror("low")
        result = explicit.on_tui_frame(frame)
        # The model still routes; only the effort yields to the explicit one, whose
        # own value stays untouched in the frame.
        assert result.needs_settings_update
        mirror = json.loads(result.frame)["params"]["collaborationMode"]["settings"]
        assert mirror["reasoning_effort"] == "low"
        assert explicit.routed_effort is None

    def test_effort_only_route_keeps_its_collaboration_mirror(self):
        # Same model picked back: only the effort applies, and the rewritten frame
        # must carry the mirror the re-serialization wrote into it.
        sess = self._routed_effort_session(thread_effort="low")
        frame = json.loads(self._turn_start("gpt-5.6-luna"))
        frame["params"]["collaborationMode"] = {
            "mode": "default",
            "settings": {"model": "gpt-5.6-luna", "reasoning_effort": None},
        }
        result = sess.on_tui_frame(json.dumps(frame))
        assert result.needs_settings_update
        mirror = json.loads(result.frame)["params"]["collaborationMode"]["settings"]
        assert mirror["reasoning_effort"] == "high"
        assert sess.routed_effort == "high"
        # With no collaboration mirror, the original frame remains unchanged.
        plain = self._routed_effort_session(thread_effort="low")
        original = self._turn_start("gpt-5.6-luna")
        plain_result = plain.on_tui_frame(original)
        assert plain_result.needs_settings_update
        assert plain_result.frame == original
        assert plain.routed_effort == "high"

    def test_child_turn_start_does_not_consume_the_routed_restore(self):
        # Input to a child thread while the routed root turn is still armed must
        # keep its own effort untouched and leave the restore armed for the root.
        sess = self._routed_effort_session(thread_effort="low")
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        sess.note_effort_applied()
        sess.on_engine_frame(self._turn_started("turn-1"))
        self._engine_settings(sess, "high")
        child = json.loads(self._turn_start("gpt-5.6-luna", thread_id="child-1", prompt="Sub task"))
        child["params"]["collaborationMode"] = {
            "mode": "default",
            "settings": {"model": "gpt-5.6-luna", "reasoning_effort": "xhigh"},
        }
        raw_child = json.dumps(child)
        result = sess.on_tui_frame(raw_child)
        # The child's frame is untouched, and no restore was queued or consumed.
        assert result == codex_interposer.TuiFrameResult(raw_child, needs_settings_update=False)
        assert sess.take_upstream_requests() == []
        assert sess.routed_effort == "high"
        # The routed root thread's own next turn still restores.
        sess.on_engine_frame(self._turn_completed())
        assert sess.take_upstream_requests()[0]["params"] == {"threadId": "t1", "effort": "low"}

    def test_failed_routed_turn_restores_before_the_next_turn(self):
        # A rejected turn/start leaves no turn/completed; the next turn must not
        # inherit the routed effort.
        sess = self._routed_effort_session(thread_effort="low")
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        sess.note_effort_applied()
        sess.on_engine_frame(self._turn_started("turn-1"))
        self._engine_settings(sess, "high")
        later = json.loads(self._turn_start("gpt-5.6-luna", prompt="Second task"))
        later["params"]["collaborationMode"] = {
            "mode": "default",
            "settings": {"model": "gpt-5.6-luna", "reasoning_effort": "high"},
        }
        raw_later = json.dumps(later)
        result = sess.on_tui_frame(raw_later)
        request = sess.take_upstream_requests()[0]
        assert request["method"] == "thread/settings/update"
        assert request["params"]["effort"] == "low"
        assert sess.routed_effort is None
        (injection,) = sess.take_tui_injections()
        assert injection["method"] == "thread/settings/updated"
        assert injection["params"]["threadSettings"]["effort"] == "low"
        # The follow-up composed during the routed turn keeps the mirror of the
        # routed effort; it is rewritten to the restored value.
        assert (
            json.loads(result.frame)["params"]["collaborationMode"]["settings"]["reasoning_effort"]
            == "low"
        )

    def test_completion_racing_the_apply_still_restores_the_effort(self):
        # The completion is released while the settings-update wait is still
        # pending — a rejected update leaves the state armed, and the pinned
        # snapshot still shows the pre-route effort. That is not a mid-turn
        # change: the restore must be queued, or the routed effort is never
        # undone and leaks past the routed turn.
        sess = self._routed_effort_session(thread_effort="low")
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        sess.expect_settings_update(
            "ucode-route-1", {"threadId": "t1", "model": "gpt-5.6-luna", "effort": "high"}
        )
        sess.on_engine_frame(
            json.dumps(
                {
                    "id": "ucode-route-1",
                    "error": {"code": -32000, "message": "unsupported effort"},
                }
            )
        )
        assert sess.routed_effort == "high"
        (retry,) = sess.take_upstream_requests()
        assert retry["method"] == "thread/settings/update"
        assert retry["params"] == {"threadId": "t1", "model": "gpt-5.6-luna"}
        sess.on_engine_frame(self._turn_completed())
        assert sess.take_upstream_requests()[0]["params"] == {"threadId": "t1", "effort": "low"}
        assert sess.routed_effort is None

    def test_rejected_settings_update_restores_with_the_turn(self):
        # The routed frame still went out with the effort mirrored, so the state
        # stays armed and the turn's own completion restores it — an immediate
        # restore would race the turn/start this waiter is about to forward.
        sess = self._routed_effort_session(thread_effort="low")
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        sess.expect_settings_update(
            "ucode-route-1", {"threadId": "t1", "model": "gpt-5.6-luna", "effort": "high"}
        )
        sess.on_engine_frame(
            json.dumps(
                {
                    "id": "ucode-route-1",
                    "error": {"code": -32000, "message": "unsupported effort"},
                }
            )
        )
        assert sess.routed_effort == "high"
        (retry,) = sess.take_upstream_requests()
        assert retry["method"] == "thread/settings/update"
        assert retry["params"] == {"threadId": "t1", "model": "gpt-5.6-luna"}
        sess.note_effort_applied()
        sess.on_engine_frame(self._turn_started("turn-1"))
        self._engine_settings(sess, "high")
        sess.on_engine_frame(self._turn_completed())
        assert sess.take_upstream_requests()[0]["params"] == {"threadId": "t1", "effort": "low"}
        assert sess.routed_effort is None

    def test_restore_falls_back_to_target_default_when_target_rejects_pre_route(self):
        # glm-5-2 takes only high or max, so the pre-route low cannot be restored there.
        sess = self._routed_effort_session(
            effort="max", thread_effort="low", routed_model="glm-5-2"
        )
        sess.on_engine_frame(self._model_list(["glm-5-2"], ["high", "max"], default="high"))
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        sess.note_effort_applied()
        sess.on_engine_frame(self._turn_started("turn-1"))
        sess.on_engine_frame(self._turn_completed())
        assert sess.take_upstream_requests()[0]["params"] == {"threadId": "t1", "effort": "high"}

    def test_routed_effort_not_applied_to_a_model_without_reasoning(self):
        sess = self._routed_effort_session(
            effort="max", thread_effort="low", routed_model="my-custom-model"
        )
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        assert sess.routed_effort is None
        assert sess.take_upstream_requests() == []

    def test_gpt5_model_only_in_model_list_gets_its_top_level(self):
        sess = self._routed_effort_session(
            effort="max", thread_effort="low", routed_model="gpt-7-codex"
        )
        # The model reports no xhigh, so max must land on its top level, high.
        sess.on_engine_frame(self._model_list(["gpt-7-codex"], ["low", "medium", "high"]))
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        assert sess.routed_effort == "high"

    def test_hosted_model_resolves_its_effort_from_the_catalog(self):
        sess = self._routed_effort_session(
            effort="max", thread_effort="high", routed_model="glm-5-2"
        )
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        assert sess.routed_effort == "max"

    def test_hosted_model_variant_resolves_its_effort_by_family_prefix(self):
        sess = self._routed_effort_session(
            effort="max", thread_effort="high", routed_model="system.ai.databricks-glm-5-2-fast"
        )
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        assert sess.routed_effort == "max"

    def test_custom_uc_model_with_hosted_catalog_name_gets_no_effort(self):
        sess = self._routed_effort_session(
            effort="max", thread_effort="low", routed_model="kimi-k3.prod.custom"
        )
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        assert sess.routed_effort is None
        assert sess.take_upstream_requests() == []

    def test_model_reporting_no_levels_gets_no_effort(self):
        sess = self._routed_effort_session(
            effort="max", thread_effort="low", routed_model="my-none-model"
        )
        sess.on_engine_frame(self._model_list(["my-none-model"], [], default="none"))
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        assert sess.routed_effort is None
        assert sess.take_upstream_requests() == []

    def _rejected_apply(self):
        sess = self._routed_effort_session(effort="high", thread_effort="low")
        first = json.loads(self._turn_start("gpt-6-astra"))
        first["params"]["collaborationMode"] = {
            "mode": "default",
            "settings": {"model": "gpt-6-astra"},
        }
        result = sess.on_tui_frame(json.dumps(first))
        sess.expect_settings_update(
            "ucode-route-1", {"threadId": "t1", "model": "gpt-5.6-luna", "effort": "high"}
        )
        sess.on_engine_frame(
            json.dumps({"id": "ucode-route-1", "error": {"code": -32000, "message": "bad effort"}})
        )
        return sess, result

    def test_rejected_apply_forwards_the_pre_route_mirror(self):
        sess, result = self._rejected_apply()
        assert (
            json.loads(result.frame)["params"]["collaborationMode"]["settings"]["reasoning_effort"]
            == "high"
        )
        settled = json.loads(sess.turn_frame_after_apply(result.frame))
        assert settled["params"]["collaborationMode"]["settings"]["reasoning_effort"] == "low"

    def test_fallback_keeps_a_user_chosen_collaboration_effort(self):
        sess = self._routed_effort_session(effort="high", thread_effort="low")
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        sess.note_effort_applied()
        sess.on_engine_frame(self._turn_started("turn-1"))
        later = json.loads(self._turn_start("gpt-5.6-luna", prompt="Second task"))
        later["params"]["collaborationMode"] = {
            "mode": "default",
            "settings": {"model": "gpt-5.6-luna", "reasoning_effort": "medium"},
        }
        result = sess.on_tui_frame(json.dumps(later))
        assert (
            json.loads(result.frame)["params"]["collaborationMode"]["settings"]["reasoning_effort"]
            == "medium"
        )

    def test_rejected_apply_leaves_child_thread_frames_alone(self):
        sess, _ = self._rejected_apply()
        child = json.loads(self._turn_start("gpt-5.6-luna", prompt="Child task"))
        child["params"]["threadId"] = "child-thread"
        child["params"]["collaborationMode"] = {
            "mode": "default",
            "settings": {"model": "gpt-5.6-luna", "reasoning_effort": "high"},
        }
        settled = json.loads(sess.turn_frame_after_apply(json.dumps(child)))
        assert settled["params"]["collaborationMode"]["settings"]["reasoning_effort"] == "high"

    def test_rejected_apply_shows_the_pre_route_effort_on_the_tui_chip(self):
        sess, _ = self._rejected_apply()
        injections = sess.on_engine_frame(self._turn_started("turn-1"))
        (settings,) = [i for i in injections if i["method"] == "thread/settings/updated"]
        assert settings["params"]["threadSettings"]["effort"] == "low"

    def test_explicit_turn_effort_wins_over_router(self):
        sess = self._routed_effort_session(thread_effort="low")
        frame = self._turn_start("gpt-6-astra")
        parsed = json.loads(frame)
        parsed["params"]["effort"] = "xhigh"
        result = sess.on_tui_frame(json.dumps(parsed))
        assert sess.routed_effort is None
        # The caller's explicit effort stays untouched; only the model was routed.
        assert json.loads(result.frame)["params"]["effort"] == "xhigh"

    def test_later_turns_carry_no_effort_rewrite(self):
        sess = self._routed_effort_session(thread_effort="low")
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        sess.on_engine_frame(self._turn_started("turn-1"))
        self._engine_settings(sess, "high")
        sess.on_engine_frame(self._turn_completed())
        sess.take_upstream_requests()
        later = self._turn_start("gpt-5.6-luna", prompt="Second task")
        assert sess.on_tui_frame(later) == codex_interposer.TuiFrameResult(
            later, needs_settings_update=False
        )

    def test_effort_applied_snapshot_survives_missing_engine_settings(self):
        # Without an app-server settings/updated frame, the restore still fires:
        # note_effort_applied keeps the checked snapshot at the applied level.
        sess = self._routed_effort_session(thread_effort="low")
        sess.on_tui_frame(self._turn_start("gpt-6-astra"))
        sess.note_effort_applied()
        sess.on_engine_frame(self._turn_started("turn-1"))
        restore = sess.on_engine_frame(self._turn_completed())
        assert sess.take_upstream_requests()[0]["params"]["effort"] == "low"
        assert restore[0]["params"]["threadSettings"]["effort"] == "low"


@pytest.mark.parametrize("controls_state", ["enabled", "disabled", "invalid", "missing"])
def test_interposer_audits_native_spawn_without_delaying_tui(monkeypatch, tmp_path, controls_state):
    """Native call identity survives a slow audit write and terminal shutdown."""
    import asyncio

    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve

    controls = tmp_path / "controls.json"
    if controls_state != "missing":
        controls.write_text(
            "invalid json"
            if controls_state == "invalid"
            else json.dumps(
                {
                    ENABLE_SMART_ROUTING_ENV_VAR: "0",
                    ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1" if controls_state == "enabled" else "0",
                }
            )
        )
    decisions, audit = tmp_path / "decisions.jsonl", tmp_path / "audit.jsonl"
    decisions.write_text(
        "".join(
            json.dumps(
                {
                    "session_id": "parent",
                    "decision_id": call,
                    "tool_use_id": call,
                    "requested_model": "child-model",
                    "router_model": "child-model",
                }
            )
            + "\n"
            for call in ("native-call", "other-call")
        )
    )
    monkeypatch.setattr(codex_routing, "DECISIONS_PATH", decisions)
    monkeypatch.setattr(codex_routing, "AUDIT_PATH", audit)
    writing, release = threading.Event(), threading.Event()
    append = codex_interposer.routing._append_jsonl

    def slow_append(path, row):
        if path == audit:
            writing.set()
            assert release.wait(10)
        append(path, row)

    monkeypatch.setattr(codex_interposer.routing, "_append_jsonl", slow_append)
    activity = json.dumps(
        {
            "method": "item/completed",
            "params": {
                "threadId": "parent",
                "model": "parent-model",
                "item": {
                    "type": "subAgentActivity",
                    "kind": "started",
                    "id": "native-call",
                    "agentThreadId": "child",
                    "model": "child-model",
                    "prompt": "private task text",
                },
            },
        }
    )

    started_activity = json.dumps({**json.loads(activity), "method": "item/started"})

    async def exercise():
        finished = asyncio.Event()

        async def engine(ws):
            await ws.send(started_activity)
            await ws.send(activity)
            async for frame in ws:
                await ws.send(frame)

        async with serve(engine, "127.0.0.1", 0) as upstream:
            upstream_port = upstream.sockets[0].getsockname()[1]

            async def proxy(ws):
                try:
                    await codex_interposer._handle_tui(
                        ws,
                        f"ws://127.0.0.1:{upstream_port}",
                        None,
                        lambda _message: None,
                        session_controls=controls,
                    )
                finally:
                    finished.set()

            async with serve(proxy, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                try:
                    async with connect(f"ws://127.0.0.1:{port}") as client:
                        assert await asyncio.wait_for(client.recv(), 5) == started_activity
                        assert await asyncio.wait_for(client.recv(), 5) == activity
                        if controls_state == "enabled":
                            assert await asyncio.to_thread(writing.wait, 5)
                        await client.send("terminal probe")
                        assert await asyncio.wait_for(client.recv(), 5) == "terminal probe"
                finally:
                    release.set()
                await asyncio.wait_for(finished.wait(), 5)

    asyncio.run(exercise())
    if controls_state != "enabled":
        assert not audit.exists()
        return
    rows = [json.loads(line) for line in audit.read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["session_id"] == "parent"
    assert rows[0]["tool_use_id"] == rows[0]["decision_id"] == "native-call"
    assert rows[0]["agent_id"] == "child"
    assert rows[0]["model"] == "child-model"
    assert rows[0]["matches_router_decision"] is True
    assert "private task text" not in audit.read_text()
    # Native activity already displays its model; it must not consume a hook's notice.
    result = codex_routing.record_subagent_result(
        {
            "tool_name": "functions.spawn_agent",
            "session_id": "parent",
            "tool_use_id": "native-call",
            "tool_response": {"agent_id": "child", "resolvedModel": "child-model"},
        }
    )
    assert codex_interposer.routing.subagent_hook_output(
        result, agent_name="Codex", show_model=True
    )


def test_interposer_restores_routed_effort_when_completion_arrives_immediately(monkeypatch):
    """Exercise the actual websocket forwarding order, including the settings update."""
    import asyncio

    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve

    decision = codex_interposer.routing.RoutingDecision(
        model="gpt-5.6-luna", rationale="Task", reasoning_effort="high"
    )
    monkeypatch.setattr(
        codex_interposer,
        "_first_turn_route_decision",
        lambda *args, **kwargs: lambda _prompt, _session_id=None: (decision, None),
    )

    async def exercise():
        requests = []
        restored = asyncio.Event()

        async def engine(ws):
            await ws.send(
                json.dumps(
                    {
                        "method": "thread/settings/updated",
                        "params": {
                            "threadId": "t1",
                            "threadSettings": {"model": "gpt-6-astra", "effort": "low"},
                        },
                    }
                )
            )
            await ws.send(
                json.dumps(
                    {
                        "id": "models",
                        "result": {
                            "data": [
                                {
                                    "id": "gpt-5.6-luna",
                                    "defaultReasoningEffort": "medium",
                                    "supportedReasoningEfforts": [
                                        {"reasoningEffort": level}
                                        for level in ("low", "medium", "high")
                                    ],
                                }
                            ]
                        },
                    }
                )
            )
            async for raw in ws:
                request = json.loads(raw)
                requests.append(request)
                if request["method"] == "thread/settings/update":
                    if request["params"].get("effort") == "low":
                        restored.set()
                    else:
                        await ws.send(json.dumps({"id": request["id"], "result": {}}))
                elif request["method"] == "turn/start":
                    await ws.send(
                        json.dumps(
                            {
                                "method": "turn/completed",
                                "params": {
                                    "threadId": "t1",
                                    "turn": {"id": "turn-1"},
                                },
                            }
                        )
                    )

        async with serve(engine, "127.0.0.1", 0) as upstream:
            upstream_port = upstream.sockets[0].getsockname()[1]

            async def proxy(ws):
                await codex_interposer._handle_tui(
                    ws,
                    f"ws://127.0.0.1:{upstream_port}",
                    None,
                    lambda _m: None,
                    available_models=["gpt-5.6-luna"],
                    workspace=WS,
                    token_provider=lambda: "token",
                    switch_message_fn=v2._switch_message,
                )

            async with serve(proxy, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                async with connect(f"ws://127.0.0.1:{port}") as client:
                    await asyncio.wait_for(client.recv(), 5)
                    await asyncio.wait_for(client.recv(), 5)
                    await client.send(TestInterposerSession()._turn_start("gpt-6-astra"))
                    await asyncio.wait_for(restored.wait(), 5)
        assert [(r["method"], r["params"].get("effort")) for r in requests] == [
            ("thread/settings/update", "high"),
            ("turn/start", None),
            ("thread/settings/update", "low"),
        ]
        assert requests[1]["params"]["model"] == "gpt-5.6-luna"

    asyncio.run(exercise())


def test_routing_request_uses_models_prompt_and_same_token(monkeypatch):
    monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
    captured = {}
    logged = []

    def select_route(
        workspace, token, task, route_options, *, router_name, timeout, attribution_headers, **_
    ):
        captured.update(
            workspace=workspace,
            token=token,
            task=task,
            route_options=list(route_options),
            router_name=router_name,
            timeout=timeout,
        )
        return (
            codex_interposer.routing.RoutingDecision(
                model="system.ai.gpt-5-6-sol",
                rationale="Bugfix needs deeper reasoning.",
            ),
            None,
        )

    monkeypatch.setattr(codex_routing.routing, "select_route", select_route)

    decision, reason = codex_routing.request_routing_decision(
        WS,
        "same-oauth-token",
        "Fix the parser",
        [
            "system.ai.kimi-k3-neo",
            "system.ai.gpt-5-6-sol",
            "system.ai.gpt-5-6-luna",
            "system.ai.glm-5-2",
        ],
        log=logged.append,
    )

    assert reason is None
    assert decision.model == "system.ai.gpt-5-6-sol"
    assert captured == {
        "workspace": WS,
        "token": "same-oauth-token",
        "task": "Fix the parser",
        "router_name": codex_routing.routing.ROUTER_NAME,
        "timeout": codex_routing.REQUEST_TIMEOUT_S,
        "route_options": [
            ("system.ai.kimi-k3-neo", "codex"),
            ("system.ai.gpt-5-6-sol", "codex"),
            ("system.ai.gpt-5-6-luna", "codex"),
            ("system.ai.glm-5-2", "codex"),
        ],
    }
    assert len(logged) == 1
    assert logged[0].startswith(f"[ROUTE] request POST {WS}/ai-gateway/routing/v1/routes:select: ")
    request_payload = json.loads(logged[0].split(": ", 1)[1])
    assert request_payload == {
        "route_options": [
            {"model": "system.ai.kimi-k3-neo", "harness": "codex"},
            {"model": "system.ai.gpt-5-6-sol", "harness": "codex"},
            {"model": "system.ai.gpt-5-6-luna", "harness": "codex"},
            {"model": "system.ai.glm-5-2", "harness": "codex"},
        ],
        "task": {"prompt": "Fix the parser"},
        "route_selector": {"router_name": codex_routing.routing.ROUTER_NAME},
    }
    assert "same-oauth-token" not in logged[0]


def test_routing_request_sends_each_model_id_once_as_given(monkeypatch):
    captured = {}

    def select_route(
        workspace, token, task, route_options, *, router_name, timeout, attribution_headers, **_
    ):
        captured["route_options"] = list(route_options)
        return None, "not selected"

    monkeypatch.setattr(codex_routing.routing, "select_route", select_route)

    codex_routing.request_routing_decision(
        WS,
        "token",
        "Fix the parser",
        [
            "system.ai.gpt-5-6-sol",
            "gpt-5.6-sol",
            "system.ai.gpt-5-6-sol",
            "system.ai.gpt-5-6-luna",
        ],
    )

    assert captured["route_options"] == [
        ("system.ai.gpt-5-6-sol", "codex"),
        ("gpt-5.6-sol", "codex"),
        ("system.ai.gpt-5-6-luna", "codex"),
    ]


@pytest.mark.parametrize(
    ("tool_args", "picker"),
    [
        ([], True),
        (["--cd", "resume"], True),
        (["resume"], False),
        (["-c", "developer_instructions=isaac", "resume", "session-name"], False),
        (["--cd", "/tmp", "fork", "--last"], False),
        (["--model", "gpt-pinned"], False),
        (["initial prompt"], True),
    ],
    ids=["fresh", "directory", "resume", "config-resume", "fork", "pinned-model", "initial-prompt"],
)
@pytest.mark.parametrize(
    "version",
    [
        None,
        "subagent_auto_v0",
        "subagent_auto_savings_v0",
        "subagent_orch_savings_v2_blind_subagent_model",
    ],
)
def test_codex_session_routing_under_default_and_auto_versions(
    tmp_path, monkeypatch, tool_args, picker, version
):
    """Only a fresh launch with an explicit Auto version gets the Auto picker;
    the default, resumed and model-pinned launches keep subagent routing on.

    A per-prompt-route revision registers its prompt hook with route options and
    waits for prices, except on a pinned launch, which keeps both off.
    """
    from ucode.smart_routing import codex_interposer, config, session_env

    monkeypatch.delenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    if version:
        monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, version)
    monkeypatch.setattr(v2, "_prepare_smart_router_session", lambda _agent: tmp_path / "s.env")
    monkeypatch.setenv(v2.SESSION_PYTHON_ENV_VAR, "python")
    monkeypatch.setattr(v2, "launch_token", lambda *a, **k: "token")
    monkeypatch.setattr(v2, "_codex_routing_catalog", lambda *a, **k: str(tmp_path / "c.json"))
    session_updates = []
    monkeypatch.setattr(session_env, "set_session_environment", session_updates.append)
    interposers = []

    def start_interposer(*_args, **kwargs):
        interposers.append(kwargs)
        return 1234, lambda: None

    monkeypatch.setattr(codex_interposer, "start_interposer_thread", start_interposer)

    commands = []

    class Child:
        def __init__(self, argv, **_kwargs):
            commands.append(argv)

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(v2.subprocess_cross_os, "popen", Child)
    monkeypatch.setattr(v2, "_wait_for_app_server", lambda port, timeout: True)
    hook_launches = []
    original_hooks = v2._v2_hooks

    def recording_hooks(state, models, *, prompt_route_launch):
        hooks = original_hooks(state, models, prompt_route_launch=prompt_route_launch)
        hook_launches.append(
            (prompt_route_launch, "--host" in hooks["UserPromptSubmit"][0]["hooks"][0]["command"])
        )
        return hooks

    monkeypatch.setattr(v2, "_v2_hooks", recording_hooks)
    savings_waits = []
    original_savings = v2._codex_savings_launch

    def recording_savings(*args, **kwargs):
        savings_waits.append(kwargs["prompt_route_launch"])
        return original_savings(*args, **kwargs)

    monkeypatch.setattr(v2, "_codex_savings_launch", recording_savings)
    auto = version in ("subagent_auto_v0", "subagent_auto_savings_v0")
    with config.version_scope():
        config.apply_enabled_version(agent="codex")
        assert config.auto_mode_enabled() is auto
        try:
            v2.launch_codex(
                {"workspace": WS},
                tool_args,
                binary="codex",
                start_model="gpt-start",
                render_overlay=lambda *_a, **_k: {"model_provider": "Databricks"},
                available_models=["gpt-start"],
            )
        except SystemExit:
            pass
    [launch] = interposers
    assert launch.get("auto_picker", False) is (picker and auto)
    tui = commands[-1]
    assert ("gpt-start" in tui) is picker
    if tool_args:
        assert tui[-len(tool_args) :] == tool_args
    routed = version in (None, "subagent_orch_savings_v2_blind_subagent_model") and tool_args != [
        "--model",
        "gpt-pinned",
    ]
    assert hook_launches == [(routed, routed)]
    assert savings_waits == [routed]
    # Routing is never switched off for the session; subagent routing and orchestration stay on.
    assert session_updates == []
    assert os.environ.get("ENABLE_SMART_ROUTING_SUBAGENT_ONLY") != "0"


@pytest.mark.parametrize(
    "args",
    [
        ["--add-dir", "relative dir", "--add-dir=/work"],
        ["--no-daemon", "resume", "--last"],
        ["resume", "--last", "--sandbox", "read-only"],
        ["resume", "--last", "--full-auto"],
        ["-aon-request", "fork", "--last"],
        ["--add-dir", "/work", "-mchosen"],
        ["--add-dir", "/work", "-c", 'model="chosen"'],
    ],
)
def test_directory_and_resume_flags_keep_the_full_interposer(tmp_path, monkeypatch, args):
    from ucode.smart_routing import config
    from ucode.smart_routing.codex_launch import CodexLaunch

    monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_ORCH_V0)
    monkeypatch.setattr(v2, "launch_token", lambda *a, **k: "token")
    monkeypatch.setattr(v2, "_codex_routing_catalog", lambda *a, **k: str(tmp_path / "c.json"))
    monkeypatch.setattr(v2, "_start_savings_price_refresh", lambda *a, **k: None)
    commands = []
    launches = []

    monkeypatch.setattr(v2, "_wait_for_app_server", lambda *a, **k: True)
    monkeypatch.setattr(
        codex_interposer,
        "start_interposer_thread",
        lambda *a, **k: (launches.append(k) or 1234, lambda: None),
    )

    def launch(argv, **kwargs):
        commands.append(argv)
        return SimpleNamespace(wait=lambda **kwargs: 7, terminate=lambda: None)

    monkeypatch.setattr(v2.subprocess_cross_os, "popen", launch)
    with config.version_scope(), pytest.raises(SystemExit) as exc:
        config.apply_enabled_version(agent="codex")
        v2.launch_codex(
            {"workspace": WS},
            args,
            binary="codex",
            start_model="gpt-start",
            render_overlay=codex.render_overlay,
            available_models=["gpt-start"],
        )
    assert exc.value.code == 7
    server, command = commands
    native = CodexLaunch.parse(args)
    assert command[-len(native.tui_args) :] == native.tui_args if native.tui_args else True
    assert "--remote" in command
    if not v2.codex_model_pinned_by_args(args) and not any(a in args for a in ("resume", "fork")):
        assert command[
            -len(native.tui_args) - 2 : -len(native.tui_args) if native.tui_args else None
        ] == ["--model", "gpt-start"]
    else:
        assert "--model" not in command
    assert any("codex-router-hook route-subagent" in arg for arg in server)
    assert any("responses_api_metadata.smart_router_recipe_name=" in arg for arg in server)
    assert launches[0]["launch"].tui_args == native.tui_args
    assert launches[0]["session_controls"]
    assert "--no-daemon" not in command
    if "chosen" in " ".join(args):
        assert "gpt-start" not in command


def test_config_catalog_is_enriched_for_routing_without_changing_source(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(v2, "launch_token", lambda *_args, **_kwargs: "token")
    source = tmp_path / "catalog.json"
    original = json.dumps(
        {
            "models": [
                {
                    "slug": "configured-model",
                    "multi_agent_tools_in_code_mode": False,
                    "source": "external-config",
                }
            ]
        }
    )
    source.write_text(original)
    received = []

    def hand_off(argv):
        override = next(arg for arg in argv if arg.startswith("model_catalog_json="))
        path = json.loads(override.split("=", 1)[1])
        received.append(json.loads(Path(path).read_text()))
        raise SystemExit(0)

    monkeypatch.setattr(v2, "exec_or_spawn", hand_off)
    with pytest.raises(SystemExit):
        v2.launch_codex(
            {"workspace": WS},
            ["app-server"],
            binary="codex",
            start_model="configured-model",
            render_overlay=codex.render_overlay,
            available_models=["configured-model"],
            configured_catalog_path=source,
        )

    assert received[0]["models"][0]["multi_agent_tools_in_code_mode"] is True
    assert received[0]["models"][0]["source"] == "external-config"
    assert source.read_text() == original


@pytest.mark.parametrize(
    ("skip", "launch_state", "builds"),
    [
        (False, {}, True),
        (True, {}, True),
        (True, {"codex_static_models": ["start-model"]}, False),
        (
            True,
            {"codex_static_models": ["start-model"], "_codex_launch_provider": "main.p.gpt"},
            True,
        ),
        (
            True,
            {"codex_static_models": ["start-model"], "model_locations": {"codex": "main.team"}},
            True,
        ),
    ],
    ids=["no-var", "no-static-list", "static-skip", "provider", "location"],
)
@pytest.mark.parametrize("custom", [False, True])
def test_skip_env_var_gates_the_routing_catalog_fallback(
    monkeypatch, tmp_path, skip, launch_state, builds, custom
):
    """`UG_SKIP_CODEX_CATALOG_BUILD` stops the fallback catalog build only under the same
    rule write_tool_config applies: a static list with no provider or model location. A
    catalog the user configured still reaches the routing reader."""
    monkeypatch.setattr(v2, "launch_token", lambda *_args, **_kwargs: "token")
    monkeypatch.setenv(v2.SESSION_PYTHON_ENV_VAR, "python")
    custom_catalog = tmp_path / "custom.json"
    monkeypatch.setattr(v2, "custom_catalog_path", lambda: custom_catalog if custom else None)
    if custom:
        custom_catalog.write_text(json.dumps({"models": [{"slug": "custom-model"}]}))
    calls: list = []
    monkeypatch.setattr(
        v2,
        "_codex_routing_catalog",
        lambda *args, **kwargs: calls.append((args, kwargs)) or str(tmp_path / "c.json"),
    )

    def hand_off(command):
        raise SystemExit(0)

    monkeypatch.setattr(v2, "exec_or_spawn", hand_off)
    if skip:
        monkeypatch.setenv(UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR, "1")
    else:
        monkeypatch.delenv(UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR, raising=False)

    with pytest.raises(SystemExit):
        v2.launch_codex(
            {**launch_state, "workspace": WS},
            ["app-server"],
            binary="codex",
            start_model="start-model",
            render_overlay=lambda *_args, **_kwargs: {},
            available_models=["start-model"],
        )

    assert bool(calls) is (custom or builds)
    if calls:
        assert calls[0][0][1] == (custom_catalog if custom else None)


def test_child_frame_lifecycle_updates_footer(tmp_path, monkeypatch):
    from ucode.smart_routing import codex_statusline
    from ucode.smart_routing.session_env import SESSION_ENV_VAR

    clock = {"now": 0.0}
    monkeypatch.setattr(codex_interposer.time, "time", lambda: clock["now"])
    controls = tmp_path / "controls.json"
    controls.write_text("{}")
    monkeypatch.setenv(SESSION_ENV_VAR, str(controls))
    session = codex_interposer._Session(target_model=None, log=lambda _: None)
    session.session_controls = controls
    state = {"thread": {"id": "root"}}
    start = {
        "method": "thread/started",
        "params": {
            "thread": {
                "id": "child",
                "parentThreadId": "root",
                "agentNickname": "Scout",
                "model": "child-model",
            }
        },
    }
    session.on_engine_frame(json.dumps(start))
    clock["now"] = 10.0
    session.on_engine_frame(
        json.dumps(
            {"method": "turn/started", "params": {"threadId": "child", "turn": {"id": "turn"}}}
        )
    )
    clock["now"] = 40.0
    rendered = json.dumps(codex_statusline.render(state))
    assert "1 subagent: Scout" in rendered
    assert "30s" in rendered
    session.on_engine_frame(
        json.dumps(
            {"method": "turn/completed", "params": {"threadId": "child", "turn": {"id": "turn"}}}
        )
    )
    assert "Scout" not in json.dumps(codex_statusline.render(state))
    clock["now"] = 120.0
    session.on_engine_frame(
        json.dumps(
            {"method": "turn/started", "params": {"threadId": "child", "turn": {"id": "turn2"}}}
        )
    )
    clock["now"] = 150.0
    rendered = json.dumps(codex_statusline.render(state))
    assert "1 subagent: Scout" in rendered
    assert "30s" in rendered
    assert "2m" not in rendered


def test_pinned_codex_launch_registers_the_prompt_hook_without_route_options(monkeypatch):
    """A launch without the prompt route keeps the prompt hook's route options off.

    The hook still runs and delivers the standing context, but without the
    launch's routing options it can make no routes:select — the same gate a
    pinned Claude launch applies.
    """
    state = {"workspace": "https://example.databricks.com", "workspace_id": "111"}
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")

    def hook_command(prompt_route_launch: bool) -> str:
        hooks = v2._v2_hooks(
            state, ["system.ai.gpt-6-luna"], prompt_route_launch=prompt_route_launch
        )
        return hooks["UserPromptSubmit"][0]["hooks"][0]["command"]

    assert "--host" not in hook_command(False)
    assert "--host" in hook_command(True)


def test_app_server_default_model_launch_keeps_the_prompt_route(monkeypatch):
    """An app-server's default root, however named, is not a user pin.

    The server's clients pick each thread's model, so a leading `-c model=...`
    or `--model` only names the default root launch_codex records — its threads
    keep the per-prompt route — where the same picks pin a TUI launch, whose
    route the pin replaces.
    """
    from ucode.smart_routing import config

    monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_ORCH_V3)
    listen = ["--listen", "ws://127.0.0.1:4310"]
    assert (
        v2._launch_prompt_route(
            v2.AGENT_CODEX, ["-c", "model=gpt-6-luna", "app-server", *listen], None
        ).route_options
        is True
    )
    assert (
        v2._launch_prompt_route(
            v2.AGENT_CODEX, ["app-server", "--model", "gpt-6-luna", *listen], None
        ).route_options
        is True
    )
    assert (
        v2._launch_prompt_route(v2.AGENT_CODEX, ["-c", "model=gpt-6-luna"], None).route_options
        is False
    )
    assert (
        v2._launch_prompt_route(v2.AGENT_CODEX, ["--model", "gpt-6-luna"], None).route_options
        is False
    )


def test_codex_tui_launches_with_a_prompt_or_session_command_keep_the_prompt_route(monkeypatch):
    """Only `exec`/`review` are headless: an initial prompt, `resume` or `fork` open the TUI."""
    from ucode.smart_routing import config

    monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_ORCH_V3)
    for args in (["fix the bug"], ["resume"], ["fork"], ["--search", "fix the bug"]):
        assert v2._launch_prompt_route(v2.AGENT_CODEX, args, None).route_options is True, args
    for args in (["exec", "fix"], ["e", "fix"], ["review"], ["--search", "exec", "fix"]):
        assert v2._launch_prompt_route(v2.AGENT_CODEX, args, None).route_options is False, args


def test_pinned_launch_on_a_hold_revision_waits_for_the_rates_its_hook_routes_with(monkeypatch):
    """A hold's hook still routes every prompt of a pinned launch, so both gates agree."""
    from ucode.smart_routing import config

    monkeypatch.setenv(
        config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V1
    )
    for agent, args in (
        (v2.AGENT_CODEX, ["-m", "gpt-6-luna"]),
        (v2.AGENT_CODEX, ["-mgpt-6-luna"]),
        (v2.AGENT_CODEX, ["-c", 'model="gpt-6-luna"']),
        (v2.AGENT_CLAUDE, ["--model", "x"]),
    ):
        route = v2._launch_prompt_route(agent, args, None)
        assert route.route_options is True and route.rate_wait is True, agent
    monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_ORCH_V3)
    route = v2._launch_prompt_route(v2.AGENT_CODEX, ["-m", "x"], None)
    assert route.route_options is False
    assert route.rate_wait is False


@pytest.mark.parametrize(
    "args",
    [
        ["-pteam"],
        ["-p=team"],
        ["-p", "team"],
        ["-c", "profile=team"],
        ["--config=profile=team"],
        ["-cprofile=team"],
    ],
)
def test_short_codex_profile_spellings_pin_both_gates(monkeypatch, args):
    from ucode.smart_routing import config

    monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_ORCH_V3)
    route = v2._launch_prompt_route(v2.AGENT_CODEX, args, None)
    assert route.route_options is False
    assert route.rate_wait is False


def test_codex_profile_scan_skips_option_values(monkeypatch):
    from ucode.smart_routing import config

    monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_ORCH_V3)
    assert v2._launch_prompt_route(v2.AGENT_CODEX, ["-c", "-pteam"], None).route_options is True
    assert v2._launch_prompt_route(v2.AGENT_CODEX, ["-c", "x=1"], None).route_options is True


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits do not exist on Windows")
def test_a_refused_resolver_launch_notices_once_on_stderr_and_proceeds(
    tmp_path, monkeypatch, capsys
):
    """A refused resolver's notice comes from the launch (one stderr line); it still launches."""
    from ucode import config_io
    from ucode.smart_routing import attachment_context, config

    monkeypatch.setenv(config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_ORCH_V3)
    monkeypatch.setattr(config_io, "APP_DIR", tmp_path)
    resolver_directory = tmp_path / "resolver-dir"
    resolver_directory.mkdir()
    resolver = resolver_directory / "resolver.py"
    resolver.write_text("def routing_context(*args, **kwargs):\n    return None\n")
    monkeypatch.setattr(attachment_context, "_user_private_group", lambda _gid: False)
    resolver_directory.chmod(0o700)
    resolver.chmod(0o620)
    monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(resolver_directory))
    monkeypatch.setattr(v2, "_prepare_smart_router_session", lambda _agent: tmp_path / "s.env")
    monkeypatch.setenv(v2.SESSION_PYTHON_ENV_VAR, "python")
    monkeypatch.setattr(v2, "launch_token", lambda *a, **k: "token")
    monkeypatch.setattr(v2, "_codex_routing_catalog", lambda *a, **k: str(tmp_path / "c.json"))
    monkeypatch.setattr(session_env, "set_session_environment", lambda *_args, **_kwargs: None)
    interposers = []

    def start_interposer(*_args, **kwargs):
        interposers.append(kwargs)
        return 1234, lambda: None

    monkeypatch.setattr(codex_interposer, "start_interposer_thread", start_interposer)

    handoff_notices = []

    class Child:
        def __init__(self, *_args, **_kwargs):
            # The notice must already be on stderr when the spawn runs: the
            # TUI it starts owns the terminal from here on.
            handoff_notices.append(capsys.readouterr())

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(v2.subprocess_cross_os, "popen", Child)
    monkeypatch.setattr(v2, "_wait_for_app_server", lambda port, timeout: True)
    with config.version_scope():
        config.apply_enabled_version(agent="codex")
        with pytest.raises(SystemExit) as exited:
            v2.launch_codex(
                {"workspace": WS},
                [],
                binary="codex",
                start_model="gpt-start",
                render_overlay=lambda *_a, **_k: {"model_provider": "Databricks"},
                available_models=["gpt-start"],
            )
        assert exited.value.code == 0
    assert len(interposers) == 1
    # The notice precedes the first spawn; a later spawn sees nothing new.
    assert handoff_notices, "codex was never spawned"
    assert handoff_notices[0].err.count("not in use") == 1
    assert all(handoff.out == "" for handoff in handoff_notices)
    assert all(handoff.err == "" for handoff in handoff_notices[1:])
    notice = capsys.readouterr()
    assert notice.err == ""
    assert notice.out == ""


@pytest.mark.parametrize(
    "args",
    [
        ["summarize the diff"],
        ["--dangerously-bypass-hook-trust", "--approve-for-me", "summarize the diff"],
        ["-c", 'model="gpt-pinned"', "--sandbox", "read-only", "summarize the diff"],
        ["--model", "gpt-pinned", "summarize the diff"],
        ["-mgpt-pinned", "summarize the diff"],
        ["-m=gpt-pinned", "summarize the diff"],
        ["--no-daemon", "--approve-for-me", "summarize the diff"],
        ["-p", "selected-profile", "summarize the diff"],
        ["-mgpt-pinned"],
        ["-c", 'model="gpt-pinned"'],
        ["--", "--help"],
    ],
)
def test_initial_prompt_retains_interposer_and_native_options(tmp_path, monkeypatch, args):
    from ucode.smart_routing import config

    monkeypatch.setenv(
        config.SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
        config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1_ROUTED_EFFORT_V0,
    )
    monkeypatch.setattr(v2, "launch_token", lambda *_a, **_k: "token")
    monkeypatch.setattr(
        v2, "_codex_routing_catalog", lambda *_a, **_k: str(tmp_path / "catalog.json")
    )
    monkeypatch.setattr(v2, "_start_savings_price_refresh", lambda *_a, **_k: None)
    monkeypatch.setattr(v2, "_wait_for_app_server", lambda *_a, **_k: True)
    interposers = []
    monkeypatch.setattr(
        codex_interposer,
        "start_interposer_thread",
        lambda *_a, **kwargs: (interposers.append(kwargs) or 1234, lambda: None),
    )
    commands = []

    class Process:
        def __init__(self, argv, **_kwargs):
            commands.append(argv)

        def wait(self, timeout=None):
            return 7

        def terminate(self):
            pass

    monkeypatch.setattr(v2.subprocess_cross_os, "popen", Process)
    with config.version_scope(), pytest.raises(SystemExit) as exited:
        config.apply_enabled_version(agent="codex")
        v2.launch_codex(
            {"workspace": WS},
            args,
            binary="codex",
            start_model="gpt-start",
            render_overlay=codex.render_overlay,
            available_models=["gpt-start", "gpt-pinned"],
        )
    assert exited.value.code == 7
    server, tui = commands
    forwarded = [arg for arg in args if arg != "--no-daemon"]
    assert tui[-len(forwarded) :] == forwarded
    assert "--remote" in tui
    assert "app-server" in server
    assert server[server.index("--listen") + 1].startswith("ws://127.0.0.1:")
    assert "--ws-auth" in server
    assert "--no-daemon" not in tui
    assert len(interposers) == 1
    assert interposers[0]["session_controls"].name == "env.json"
    assert any("codex-router-hook route-subagent" in arg for arg in server)
    assert any("responses_api_metadata.smart_router_recipe_name=" in arg for arg in server)
    assert ("--dangerously-bypass-hook-trust" in server) is (
        "--dangerously-bypass-hook-trust" in args
    )
    if 'model="gpt-pinned"' in args:
        assert 'model="gpt-pinned"' in server
        assert "--model" not in tui[: -len(args)]
        assert (
            f"shell_environment_policy.set.{SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR}="
            '"gpt-pinned"'
        ) in server
