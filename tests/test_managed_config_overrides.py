"""``--principal`` / ``--group`` override resolution, self-install resolve, and `overrides` stripping."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest
from typer.testing import CliRunner

import ucode.cli as cli_mod
import ucode.databricks as db_mod
import ucode.managed_config as mc_mod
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

    def fetch(workspace, token):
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
        assert calls == [{"principal": "a@b.com", "groups": ()}]
        assert listing == []

    def test_resolves_for_groups(self, monkeypatch, listing):
        calls = _resolver(monkeypatch, (CONFIG, None))
        mc_mod.request_managed_config_target(None, ["eng", "ml"])
        mc_mod.get_managed_config("https://ws", "tok")
        assert calls == [{"principal": None, "groups": ("eng", "ml")}]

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
    def test_resolves_for_the_caller_with_no_target(self, monkeypatch, listing):
        calls = _resolver(monkeypatch, ({**CONFIG, "x": 1}, None))
        assert mc_mod.get_managed_config("https://ws", "tok") == ({**CONFIG, "x": 1}, None)
        assert calls == [{}]
        assert listing == []

    @pytest.mark.parametrize("reason", [DISABLED, NO_ENDPOINT, NO_CONFIG, "HTTP 501 UNIMPLEMENTED"])
    def test_falls_back_to_the_listing(self, monkeypatch, listing, reason):
        _resolver(monkeypatch, (None, reason))
        config, failure = mc_mod.get_managed_config("https://ws", "tok")
        assert failure is None
        assert config == CONFIG
        assert listing == ["list"]

    def test_other_failures_surface(self, monkeypatch, listing):
        _resolver(monkeypatch, (None, DENIED))
        assert mc_mod.get_managed_config("https://ws", "tok") == (None, DENIED)
        assert listing == []

    @pytest.mark.parametrize("flag", ["mdm", "machine_wide"])
    def test_mdm_and_global_keep_the_base_listing(self, monkeypatch, listing, flag):
        calls = _resolver(monkeypatch, ({"other": 1}, None))
        if flag == "mdm":
            monkeypatch.setattr(mc_mod, "mdm_os_requested", lambda: True)
        else:
            monkeypatch.setattr(mc_mod, "machine_wide_only", lambda: True)
        assert mc_mod.get_managed_config("https://ws", "tok") == (CONFIG, None)
        assert calls == []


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
        ],
    )
    def test_invalid_combinations_exit_2(self, args, message):
        result = runner.invoke(app, ["configure", *args])
        assert result.exit_code == 2
        assert message in result.output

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
        monkeypatch.setattr(
            cli_mod,
            "install_databricks_cli",
            lambda **_kw: (_ for _ in ()).throw(RuntimeError("x")),
        )
        result = runner.invoke(app, ["configure", "--user", "--principal", "a@b.com"])
        assert result.exit_code == 1
        assert mc_mod.requested_managed_config_target() is None
