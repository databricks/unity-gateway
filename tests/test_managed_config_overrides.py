"""``--principal`` / ``--group`` override resolution, self-install resolve, and `overrides` stripping."""

from __future__ import annotations

import json
import tomllib
from urllib.parse import parse_qs, urlparse

import pytest
from typer.testing import CliRunner

import ucode.cli as cli_mod
import ucode.databricks as db_mod
import ucode.managed_config as mc_mod
import ucode.managed_files as mf_mod
import ucode.published_agent_config as pac_mod
from ucode.cli import app

runner = CliRunner()

CONFIG = {"default_agent": "CODING_AGENT_CLAUDE_CODE", "spec_version": 1}
DISABLED = 'HTTP 400 Bad Request: {"error_code":"FEATURE_DISABLED","message":"off"}'
NO_CONFIG = (
    'HTTP 404 Not Found: {"error_code":"NOT_FOUND","message":"no coding agent configuration"}'
)
NO_ENDPOINT = "HTTP 404 Not Found"
DENIED = 'HTTP 403 Forbidden: {"error_code":"PERMISSION_DENIED","message":"no"}'


class TestResolveClient:
    @pytest.fixture
    def urls(self, monkeypatch):
        seen: list[str] = []

        def get(url, token, timeout=10, headers=None):
            seen.append(url)
            return {"coding_agent_config": CONFIG}, None

        monkeypatch.setattr(db_mod, "_http_get_json", get)
        return seen

    def test_principal(self, urls):
        config, reason = db_mod.resolve_managed_coding_agent_config(
            "https://ws", "tok", principal=" a@b.com ", groups=["ignored"]
        )
        assert (config, reason) == (CONFIG, None)
        url = urlparse(urls[0])
        assert url.path.endswith("/coding-agent-configs:resolveCodingAgentConfig")
        assert parse_qs(url.query) == {"principal": ["a@b.com"]}

    def test_groups(self, urls):
        db_mod.resolve_managed_coding_agent_config("https://ws", "tok", groups=["eng", " ml ", ""])
        assert parse_qs(urlparse(urls[0]).query) == {"groups": ["eng", "ml"]}

    def test_neither_resolves_for_the_caller(self, urls):
        db_mod.resolve_managed_coding_agent_config("https://ws", "tok")
        assert urls[0].endswith(":resolveCodingAgentConfig")

    @pytest.mark.parametrize(
        ("result", "expected"),
        [
            ((None, "HTTP 403 Forbidden"), (None, "HTTP 403 Forbidden")),
            (
                ([], None),
                (None, "coding-agent-configs resolve returned an unexpected response shape"),
            ),
            (({}, None), (None, None)),
            (
                ({"coding_agent_config": None}, None),
                (None, None),
            ),
            (
                ({"coding_agent_config": []}, None),
                (None, "coding-agent-configs resolve returned an unexpected response shape"),
            ),
        ],
    )
    def test_response_shapes(self, monkeypatch, result, expected):
        monkeypatch.setattr(db_mod, "_http_get_json", lambda *a, **kw: result)
        assert db_mod.resolve_managed_coding_agent_config("https://ws", "tok") == expected


@pytest.fixture
def listing(monkeypatch):
    calls: list[str] = []

    def fetch(workspace, token, **_kw):
        calls.append("list")
        return [{**CONFIG, "overrides": [{"principals": ["users"]}]}], None

    monkeypatch.setattr(mc_mod, "fetch_managed_coding_agent_configs", fetch)
    return calls


def _resolver(monkeypatch, result):
    calls: list[dict] = []

    def resolve(workspace, token, **kwargs):
        calls.append(kwargs)
        return result

    monkeypatch.setattr(mc_mod, "resolve_managed_coding_agent_config", resolve)
    return calls


class TestExplicitTarget:
    def test_resolves_for_the_principal(self, monkeypatch, listing):
        calls = _resolver(monkeypatch, (CONFIG, None))
        mc_mod.request_managed_config_target("a@b.com")
        assert mc_mod.get_managed_config("https://ws", "tok") == (CONFIG, None)
        assert calls == [{"principal": "a@b.com", "groups": (), "include_opt_in": False}]
        assert listing == []

    def test_resolves_for_groups(self, monkeypatch, listing):
        calls = _resolver(monkeypatch, (CONFIG, None))
        mc_mod.request_managed_config_target(None, ["eng", "ml"])
        mc_mod.get_managed_config("https://ws", "tok")
        assert calls == [{"principal": None, "groups": ("eng", "ml"), "include_opt_in": False}]

    def test_no_config_is_not_an_error(self, monkeypatch, listing):
        _resolver(monkeypatch, (None, NO_CONFIG))
        mc_mod.request_managed_config_target("a@b.com")
        assert mc_mod.get_managed_config("https://ws", "tok") == (None, None)

    @pytest.mark.parametrize(
        ("reason", "message"),
        [
            (DISABLED, "turned off"),
            (NO_ENDPOINT, "doesn't"),
            ("HTTP 501 UNIMPLEMENTED", "doesn't"),
            (DENIED, "Could not resolve"),
            ("network error: boom", "Could not resolve"),
            ('HTTP 400 Bad Request: {"error_code":"INVALID_ARGUMENT","message":"bad"}', "bad"),
        ],
    )
    def test_failures_raise_and_never_fall_back(self, monkeypatch, listing, reason, message):
        _resolver(monkeypatch, (None, reason))
        mc_mod.request_managed_config_target("a@b.com")
        with pytest.raises(mc_mod.ManagedConfigTargetError, match=message):
            mc_mod.get_managed_config("https://ws", "tok")
        assert listing == []

    def test_fetch_published_exits_with_fetch_code(self, monkeypatch, listing):
        _resolver(monkeypatch, (None, DISABLED))
        mc_mod.request_managed_config_target(None, ["eng"])
        with pytest.raises(pac_mod.ManagedRunError) as exc:
            pac_mod.fetch_published("https://ws", "tok")
        assert exc.value.code == pac_mod.EXIT_FETCH

    def test_reset_returns_to_the_listing(self, monkeypatch, listing):
        _resolver(monkeypatch, (None, NO_ENDPOINT))
        mc_mod.request_managed_config_target("a@b.com")
        mc_mod.request_managed_config_target()
        assert mc_mod.get_managed_config("https://ws", "tok")[1] is None
        assert listing == ["list"]


class TestSelfInstall:
    @pytest.fixture(autouse=True)
    def _no_mdm_request(self, monkeypatch):
        # A non-`--mdm` run (`--user`, bare `--global`, UG_SKIP_OS_SETTINGS): self-resolve for the
        # caller rather than an explicit `--principal`/`--group` target.
        monkeypatch.setattr(mc_mod, "_mdm_requested", False)

    def test_resolves_for_the_caller_with_no_target(self, monkeypatch, listing):
        calls = _resolver(monkeypatch, ({**CONFIG, "x": 1}, None))
        assert mc_mod.get_managed_config("https://ws", "tok") == ({**CONFIG, "x": 1}, None)
        assert calls == [{"include_opt_in": False}]
        assert listing == []

    @pytest.mark.parametrize(
        "reason",
        [
            DISABLED,
            NO_ENDPOINT,
            NO_CONFIG,
            "HTTP 501 UNIMPLEMENTED",
            DENIED,
            "HTTP 500 Internal Server Error",
            "network error: boom",
        ],
    )
    def test_any_failure_falls_back_to_the_listing(self, monkeypatch, listing, reason):
        _resolver(monkeypatch, (None, reason))
        config, failure = mc_mod.get_managed_config("https://ws", "tok")
        assert failure is None
        assert config == CONFIG
        assert listing == ["list"]


class TestSelfInstallScope:
    """Every untargeted read self-resolves for the signed-in caller (with or without `--mdm`) and
    falls back to the base listing on any failure."""

    @pytest.mark.parametrize(
        ("mode", "mdm"),
        [
            ("global_with_mdm", True),
            ("global_without_mdm", False),
            ("user_scope", True),
            ("skip_os_settings", False),
        ],
    )
    def test_untargeted_runs_always_self_resolve(self, monkeypatch, listing, mode, mdm):
        calls = _resolver(monkeypatch, ({**CONFIG, "x": 1}, None))
        monkeypatch.setattr(mc_mod, "_mdm_requested", mdm)
        if mode == "user_scope":
            monkeypatch.setattr(mf_mod, "_config_scope", "user")
        elif mode == "skip_os_settings":
            monkeypatch.setenv("UG_SKIP_OS_SETTINGS", "1")
        assert mc_mod.get_managed_config("https://ws", "tok") == ({**CONFIG, "x": 1}, None)
        assert calls == [{"include_opt_in": False}]
        assert listing == []

    @pytest.mark.parametrize(
        "reason",
        [
            DISABLED,
            NO_ENDPOINT,
            NO_CONFIG,
            "HTTP 501 UNIMPLEMENTED",
            DENIED,
            "HTTP 500 Internal Server Error",
            "network error: boom",
        ],
    )
    def test_any_failure_falls_back_to_the_listing(self, monkeypatch, listing, reason):
        _resolver(monkeypatch, (None, reason))
        monkeypatch.setattr(mc_mod, "_mdm_requested", True)
        config, failure = mc_mod.get_managed_config("https://ws", "tok")
        assert failure is None
        assert config == CONFIG
        assert listing == ["list"]


class TestOverridesAreNeverPersisted:
    def test_gate_strips_overrides_and_keeps_other_keys(self):
        raw = {**CONFIG, "overrides": [1], "future_field": {"a": [1]}}
        assert mc_mod._gate_config(raw).manifest == {**CONFIG, "future_field": {"a": [1]}}

    def test_stub_is_stripped_too(self, monkeypatch, tmp_path):
        stub = tmp_path / "stub.json"
        stub.write_text(json.dumps({**CONFIG, "overrides": [1]}))
        monkeypatch.setenv("UCODE_MANAGED_CONFIG_STUB", str(stub))
        assert mc_mod.get_managed_config("https://ws", "tok") == (CONFIG, None)

    def test_save_managed_state_strips(self, monkeypatch, tmp_path):
        written: list[str | None] = []
        path = tmp_path / "managed-settings.json"
        monkeypatch.setattr(mc_mod, "MANAGED_CONFIG_PATH", path)
        monkeypatch.setattr(
            mc_mod, "update_workspace_policy", lambda p, text, **kw: written.append(text)
        )
        mc_mod.save_managed_state("https://ws", {**CONFIG, "overrides": [1]})
        assert json.loads(written[0] or "")["config"] == CONFIG

    def test_user_cache_strips(self, monkeypatch, tmp_path):
        path = tmp_path / "managed-config.json"
        monkeypatch.setattr(mc_mod, "USER_MANAGED_CONFIG_PATH", path)
        mc_mod._save_user_cache("https://ws", {**CONFIG, "overrides": [1]}, outcome="published")
        assert json.loads(path.read_text())["config"] == CONFIG


class TestConfigureOptions:
    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (["--principal", "  "], "--principal must be a non-empty"),
            (["--group", ""], "--group must be a comma-separated"),
            (["--group", "eng,"], "--group must be a comma-separated"),
            (["--group", "eng,,ml"], "--group must be a comma-separated"),
            (["--principal", "a@b.com", "--group", "eng"], "cannot be combined"),
            (
                ["--global", "--dry-run", "--from-file", "x.json", "--principal", "a@b.com"],
                "cannot be combined with --from-file",
            ),
            (
                ["--global", "--dry-run", "--from-file", "x.json", "--group", "eng"],
                "cannot be combined with --from-file",
            ),
            (["--principal", "a@b.com"], "require --global"),
            (["--group", "eng"], "require --global"),
            (["--user", "--principal", "a@b.com"], "require --global"),
            (["--user", "--group", "eng"], "require --global"),
        ],
    )
    def test_invalid_combinations_exit_2(self, args, message, monkeypatch, tmp_path):
        machine_policy = tmp_path / "machine-managed-settings.json"
        user_cache = tmp_path / "user-managed-config.json"
        monkeypatch.setattr(mc_mod, "MANAGED_CONFIG_PATH", machine_policy)
        monkeypatch.setattr(mc_mod, "USER_MANAGED_CONFIG_PATH", user_cache)
        result = runner.invoke(app, ["configure", *args])
        assert result.exit_code == 2
        assert message in result.output
        assert not machine_policy.exists()
        assert not user_cache.exists()

    def test_group_list_is_trimmed_and_deduplicated(self):
        assert cli_mod._validate_override_target(None, " eng, ml ,eng", None) == (
            None,
            ["eng", "ml"],
        )
        assert cli_mod._validate_override_target(" a@b.com ", None, None) == ("a@b.com", [])

    @pytest.mark.parametrize(
        ("args", "expected"),
        [
            (["--principal", "a@b.com"], ("a@b.com", ())),
            (["--group", "eng, ml,eng"], (None, ("eng", "ml"))),
            ([], None),
        ],
    )
    def test_target_reaches_the_global_flow_and_is_reset(self, monkeypatch, args, expected):
        seen: list[object] = []

        def capture(**kwargs):
            seen.append(mc_mod.requested_managed_config_target())
            raise cli_mod.typer.Exit(0)

        monkeypatch.setattr(cli_mod, "_configure_global_from_agent_config", capture)
        result = runner.invoke(app, ["configure", "--global", *args])
        assert result.exit_code == 0
        assert seen == [expected]
        assert mc_mod.requested_managed_config_target() is None

    def test_target_is_reset_after_a_failed_configure(self, monkeypatch):
        def fail(**_kwargs):
            raise RuntimeError("x")

        monkeypatch.setattr(cli_mod, "_configure_global_from_agent_config", fail)
        result = runner.invoke(app, ["configure", "--global", "--principal", "a@b.com"])
        assert result.exit_code == 1
        assert mc_mod.requested_managed_config_target() is None


WS = "https://example.cloud.databricks.com"


def _wire(config: dict) -> dict:
    """``config`` as the server sends it: a ``claude_code`` or ``codex`` variant goes inside
    ``agent_native_config``."""
    config = dict(config)
    native = {
        variant: config.pop(variant) for variant in ("claude_code", "codex") if variant in config
    }
    if native:
        config["agent_native_config"] = native
    return config


def _published_config() -> dict:
    """A published configuration enabling both machine-wide agents."""
    agents = [
        {"agent": "CODING_AGENT_CLAUDE_CODE", "config": _wire({"claude_code": {}})},
        {"agent": "CODING_AGENT_CODEX", "config": _wire({"codex": {}})},
    ]
    return {"default_agent": "CODING_AGENT_CLAUDE_CODE", "enabled_agents": agents}


@pytest.fixture
def global_chain(monkeypatch, tmp_path):
    """The real ``ug configure --global`` managed run on Linux: machine paths under tmp_path,
    the privileged writer and agent installs recorded, never a real write."""
    from ucode.agents import claude, codex
    from ucode.agents.desktop import setup as desktop_setup

    for module in (mf_mod, mc_mod, cli_mod, claude, codex):
        monkeypatch.setattr(module, "current_os", lambda: mf_mod.OS.LINUX)
    monkeypatch.setattr(db_mod, "ug_binary", lambda: "/usr/local/bin/ug")
    monkeypatch.setattr(claude, "agent_version", lambda *_a, **_k: "2.1.300")
    monkeypatch.setattr(codex, "agent_version", lambda *_a, **_k: "0.166.0")
    monkeypatch.setattr(pac_mod, "agent_version", lambda *_a, **_k: "0.166.0")
    monkeypatch.setattr(claude, "managed_settings_path", lambda: tmp_path / "claude" / "ms.json")
    monkeypatch.setattr(claude, "_managed_settings_path", lambda: tmp_path / "claude" / "ms.json")
    monkeypatch.setattr(
        claude, "claude_header_mod_root", lambda: tmp_path / "claude" / "ucode-plugins"
    )
    monkeypatch.setattr(mf_mod, "CODEX_SYSTEM_REQUIREMENTS_PATH", tmp_path / "codex" / "req.toml")
    monkeypatch.setattr(mf_mod, "CODEX_SYSTEM_CONFIG_PATH", tmp_path / "codex" / "config.toml")
    monkeypatch.setattr(pac_mod, "CODEX_MANAGED_CONFIG_PATH", tmp_path / "codex" / "mc.toml")
    monkeypatch.setattr(mf_mod, "UNITY_GATEWAY_MANAGED_SETTINGS_PATH", tmp_path / "ug" / "ms.json")
    written: dict = {}

    def fake_reconcile(files, *, display):
        for path, text in files.items():
            written[path] = text
            if text is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")

    monkeypatch.setattr(pac_mod, "reconcile_privileged_files", fake_reconcile)
    monkeypatch.setattr(claude, "reconcile_privileged_files", fake_reconcile)
    monkeypatch.setattr(pac_mod, "has_machine_privileges", lambda: True)
    monkeypatch.setattr(pac_mod, "get_databricks_token", lambda host, profile: "token")
    monkeypatch.setattr(mc_mod, "get_databricks_token", lambda *_a, **_k: "token")
    monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
    monkeypatch.setattr(cli_mod, "install_tool_binary", lambda tool, **_kw: True)
    monkeypatch.setattr(desktop_setup, "configure_claude_desktop", lambda state, **_k: None)
    monkeypatch.setattr(desktop_setup, "revert_claude_desktop_mdm", lambda: "removed")
    monkeypatch.setattr(cli_mod, "list_profile_entries", lambda **_kw: [])
    return written


class TestGlobalManagedRun:
    """The real `_configure_global_from_agent_config` chain: fetch_published -> resolve -> run."""

    @pytest.mark.parametrize("enabled", [True, False])
    def test_global_configure_provisions_only_workspace_enabled_codex_hooks(
        self, global_chain, monkeypatch, enabled
    ):
        from ucode.smart_routing import codex_admin

        raw = _published_config()
        raw["enabled_agents"][1]["config"]["smart_routing"] = {"enabled": enabled}
        monkeypatch.setattr(pac_mod, "fetch_published", lambda *args: raw)
        monkeypatch.setattr(cli_mod.system_cross_os, "is_admin", lambda: True)

        def runtime():
            assert enabled, "routing-off configure inspected the runtime"
            return "/opt/ug/bin/python", "/usr/bin/databricks"

        monkeypatch.setattr(codex_admin, "_runtime", runtime)
        result = runner.invoke(
            app, ["configure", "--global", "--workspace", WS, "--agents", "codex"]
        )
        assert result.exit_code == 0, result.output
        requirements = tomllib.loads(global_chain[mf_mod.CODEX_SYSTEM_REQUIREMENTS_PATH])
        assert ("hooks" in requirements) is enabled

    @pytest.mark.parametrize("routing", [True, False])
    def test_global_codex_hooks_refuse_unelevated_sudo_writer(
        self, global_chain, monkeypatch, routing
    ):
        from ucode.smart_routing import codex_admin

        raw = _published_config()
        config = raw["enabled_agents"][1]["config"]
        if routing:
            config["smart_routing"] = {"enabled": True}
        else:
            config["agent_native_config"] = {
                "codex": {
                    "requirements": {
                        "hooks": {
                            "SessionStart": [
                                {"hooks": [{"type": "command", "command": "/tmp/untrusted"}]}
                            ]
                        }
                    }
                }
            }
        monkeypatch.setattr(pac_mod, "fetch_published", lambda *args: raw)
        monkeypatch.setattr(cli_mod.system_cross_os, "is_admin", lambda: False)
        monkeypatch.setattr(codex_admin, "_runtime", lambda: pytest.fail("runtime inspected"))
        result = runner.invoke(
            app, ["configure", "--global", "--workspace", WS, "--agents", "codex"]
        )
        assert result.exit_code == pac_mod.EXIT_PRIVILEGES
        assert not global_chain

    def test_resolves_the_target_and_persists_a_stripped_config(self, global_chain, monkeypatch):
        raw = {**_published_config(), "overrides": [{"principals": ["users"]}]}
        seen: list[tuple[str, str]] = []

        def get(url, token, timeout=10, headers=None):
            seen.append((url, token))
            return {"coding_agent_config": raw}, None

        monkeypatch.setattr(db_mod, "_http_get_json", get)
        monkeypatch.setattr(
            mc_mod,
            "resolve_managed_coding_agent_config",
            db_mod.resolve_managed_coding_agent_config,
        )
        listed: list = []
        monkeypatch.setattr(
            mc_mod,
            "fetch_managed_coding_agent_configs",
            lambda *a, **k: listed.append(a) or ([], None),
        )

        result = runner.invoke(
            app,
            [
                "configure",
                "--global",
                "--workspace",
                WS,
                "--agents",
                "claude,codex",
                "--principal",
                "a@b.com",
            ],
        )

        assert result.exit_code == 0, result.output
        # The target reached the resolve endpoint on the wire, and the listing was never tried.
        assert len(seen) == 1
        url = urlparse(seen[0][0])
        assert url.path.endswith("/coding-agent-configs:resolveCodingAgentConfig")
        assert parse_qs(url.query) == {"principal": ["a@b.com"]}
        assert listed == []
        # The resolved configuration was persisted for the machine without the admin-only
        # `overrides`.
        policy = json.loads(mc_mod.MANAGED_CONFIG_PATH.read_text())
        assert policy["config"] == _published_config()
        assert "overrides" not in policy["config"]
        assert global_chain, "the managed run wrote the machine-wide agent files"

    def test_an_explicit_target_failure_exits_fetch_without_falling_back(
        self, global_chain, monkeypatch
    ):
        calls: list[dict] = []

        def resolve(workspace, token, **kwargs):
            calls.append(kwargs)
            return None, DISABLED

        monkeypatch.setattr(mc_mod, "resolve_managed_coding_agent_config", resolve)

        def no_listing(*_args, **_kwargs):
            pytest.fail("an explicit target must never fall back to the listing")

        monkeypatch.setattr(mc_mod, "fetch_managed_coding_agent_configs", no_listing)

        result = runner.invoke(
            app,
            ["configure", "--global", "--workspace", WS, "--group", "eng, ml"],
        )

        assert result.exit_code == pac_mod.EXIT_FETCH
        assert calls == [{"principal": None, "groups": ("eng", "ml"), "include_opt_in": False}]
        assert "turned off" in result.output
        assert not global_chain, "a failed resolve must write nothing"
        assert not mc_mod.MANAGED_CONFIG_PATH.exists()
