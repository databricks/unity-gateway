"""Configure-phase latency and silent-timeout probes emit allowlisted metrics without changing results."""

from __future__ import annotations

import subprocess
from unittest.mock import Mock

import pytest

from tests.auth_test_helpers import isolate_auth_paths
from tests.conftest import metric_observations as observations
from ucode import cli as cli_mod
from ucode import databricks, mcp_oauth, metrics, published_agent_config, telemetry
from ucode.agents import cursor
from ucode.agents.desktop import cursor_ide


@pytest.fixture
def timeout_run(monkeypatch):
    def fake_run(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="probe --version", timeout=10)

    return fake_run


def test_probe_records_duration_on_success(metrics_recorder):
    with metrics.probe("cursor_cli_version"):
        pass
    [(_, labels)] = observations(metrics_recorder, "cursor_cli_version_duration_ms")
    assert labels["command"] == metrics_recorder.common["command"]
    assert observations(metrics_recorder, "ug_cli_error") == []


def test_probe_timeout_is_a_continued_failure_and_keeps_its_exception(metrics_recorder):
    with pytest.raises(subprocess.TimeoutExpired):
        with metrics.probe("cursor_cli_version"):
            raise subprocess.TimeoutExpired(cmd="cursor-agent --version", timeout=10)
    assert len(observations(metrics_recorder, "cursor_cli_version_duration_ms")) == 1
    [(_, labels)] = observations(metrics_recorder, "ug_cli_error")
    assert labels["operation"] == "cursor_cli_version"
    assert labels["error_code"] == "timeout"
    assert labels["continued_with_fallback"] is True


def test_probe_records_nothing_when_the_binary_is_absent(metrics_recorder):
    with pytest.raises(FileNotFoundError):
        with metrics.probe("cursor_cli_version"):
            raise FileNotFoundError("cursor-agent")
    assert observations(metrics_recorder, "cursor_cli_version_duration_ms") == []
    assert observations(metrics_recorder, "ug_cli_error") == []


def test_cursor_cli_timeout_returns_none_and_records(metrics_recorder, monkeypatch, timeout_run):
    monkeypatch.setattr(cursor.subprocess_cross_os, "run", timeout_run)
    assert cursor.cursor_cli_version("/opt/cursor-agent") is None
    [(_, labels)] = observations(metrics_recorder, "ug_cli_error")
    assert labels["operation"] == "cursor_cli_version"
    assert labels["error_code"] == "timeout"
    assert labels["continued_with_fallback"] is True


def test_cursor_cli_missing_binary_is_not_recorded(metrics_recorder, monkeypatch):
    def missing(*_args, **_kwargs):
        raise FileNotFoundError("cursor-agent")

    monkeypatch.setattr(cursor.subprocess_cross_os, "run", missing)
    assert cursor.cursor_cli_version("/opt/cursor-agent") is None
    assert observations(metrics_recorder, "cursor_cli_version_duration_ms") == []
    assert observations(metrics_recorder, "ug_cli_error") == []


def test_cursor_ide_timeout_returns_none_and_records(
    metrics_recorder, monkeypatch, timeout_run, tmp_path
):
    monkeypatch.setattr(cursor_ide.subprocess_cross_os, "run", timeout_run)
    assert cursor_ide.cursor_ide_version(tmp_path / "cursor") is None
    [(_, labels)] = observations(metrics_recorder, "ug_cli_error")
    assert labels["operation"] == "cursor_ide_version"
    assert labels["error_code"] == "timeout"


def test_agent_version_timeout_returns_unknown_and_records(
    metrics_recorder, monkeypatch, timeout_run
):
    monkeypatch.setattr(telemetry.subprocess_cross_os, "run", timeout_run)
    telemetry.agent_version.cache_clear()
    try:
        assert telemetry.agent_version("/opt/agent-under-test") == "unknown"
    finally:
        telemetry.agent_version.cache_clear()
    [(_, labels)] = observations(metrics_recorder, "ug_cli_error")
    assert labels["operation"] == "agent_version_check"
    assert labels["error_code"] == "timeout"
    assert labels["continued_with_fallback"] is True


def test_databricks_cli_version_timeout_returns_none_and_records(
    metrics_recorder, monkeypatch, timeout_run
):
    monkeypatch.setattr(databricks, "run", timeout_run)
    assert databricks._read_databricks_cli_version("/opt/databricks") is None
    [(_, labels)] = observations(metrics_recorder, "ug_cli_error")
    assert labels["operation"] == "databricks_cli_version"
    assert labels["continued_with_fallback"] is True


def test_databricks_discovery_emits_its_duration(metrics_recorder, monkeypatch):
    monkeypatch.setattr(databricks, "_iter_databricks_executables", lambda: [])
    assert databricks._discover_databricks_clis(use_cache=False) == []
    assert len(observations(metrics_recorder, "databricks_cli_discovery_duration_ms")) == 1


def test_workspace_cimd_timeout_is_recorded_and_stays_false(metrics_recorder, monkeypatch):
    def timed_out(*_args, **_kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr(mcp_oauth.urllib.request, "urlopen", timed_out)
    mcp_oauth._workspace_cimd_capability.cache_clear()
    assert mcp_oauth.workspace_supports_cimd("https://ws.example") is False
    [(_, labels)] = observations(metrics_recorder, "ug_cli_error")
    assert labels["operation"] == "workspace_cimd_probe"
    assert labels["error_code"] == "timeout"


def test_oauth_client_probe_timeout_keeps_proxy_fallback(metrics_recorder, monkeypatch):
    def timed_out(*_args, **_kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr(mcp_oauth.urllib.request, "urlopen", timed_out)
    mcp_oauth.oauth_client_available.cache_clear()
    assert mcp_oauth.oauth_client_available("https://ws.example", "client") is False
    [(_, labels)] = observations(metrics_recorder, "ug_cli_error")
    assert labels["operation"] == "oauth_client_probe"
    assert labels["continued_with_fallback"] is True


def test_oauth_client_probe_http_400_still_reports_a_known_client(metrics_recorder, monkeypatch):
    import urllib.error

    def known_client(*_args, **_kwargs):
        raise urllib.error.HTTPError("https://ws.example", 400, "bad request", None, None)

    monkeypatch.setattr(mcp_oauth.urllib.request, "urlopen", known_client)
    mcp_oauth.oauth_client_available.cache_clear()
    assert mcp_oauth.oauth_client_available("https://ws.example", "client") is True
    assert observations(metrics_recorder, "ug_cli_error") == []
    assert len(observations(metrics_recorder, "oauth_client_probe_duration_ms")) == 1


def test_urllib_connect_timeout_is_recorded_as_a_timeout(metrics_recorder, monkeypatch):
    import urllib.error

    def connect_timed_out(*_args, **_kwargs):
        raise urllib.error.URLError(reason=TimeoutError("connect timed out"))

    monkeypatch.setattr(mcp_oauth.urllib.request, "urlopen", connect_timed_out)
    mcp_oauth.oauth_client_available.cache_clear()
    mcp_oauth._workspace_cimd_capability.cache_clear()
    assert mcp_oauth.oauth_client_available("https://ws.example", "client") is False
    assert mcp_oauth.workspace_supports_cimd("https://ws.example") is False
    errors = observations(metrics_recorder, "ug_cli_error")
    assert {labels["operation"] for _, labels in errors} == {
        "oauth_client_probe",
        "workspace_cimd_probe",
    }
    for _, labels in errors:
        assert labels["error_code"] == "timeout"
        assert labels["continued_with_fallback"] is True
    assert len(observations(metrics_recorder, "oauth_client_probe_duration_ms")) == 1
    assert len(observations(metrics_recorder, "workspace_cimd_probe_duration_ms")) == 1


def test_urllib_non_timeout_error_is_not_recorded(metrics_recorder, monkeypatch):
    import urllib.error

    def refused(*_args, **_kwargs):
        raise urllib.error.URLError(reason=ConnectionRefusedError("refused"))

    monkeypatch.setattr(mcp_oauth.urllib.request, "urlopen", refused)
    mcp_oauth.oauth_client_available.cache_clear()
    assert mcp_oauth.oauth_client_available("https://ws.example", "client") is False
    assert observations(metrics_recorder, "ug_cli_error") == []
    assert observations(metrics_recorder, "oauth_client_probe_duration_ms") == []


def test_configure_managed_mcp_reconcile_emits_its_duration(metrics_recorder, monkeypatch):
    monkeypatch.setattr(cli_mod, "reconcile_managed_mcp_servers", Mock(return_value=[]))
    assert cli_mod._configure_managed_mcp_servers({}, only_agents={"claude"}) == []
    assert len(observations(metrics_recorder, metrics.MANAGED_MCP_RECONCILE_DURATION_MS)) == 1


def test_configure_managed_skills_emits_its_duration(metrics_recorder, monkeypatch):
    monkeypatch.setattr(cli_mod, "machine_wide_only", lambda: False)
    monkeypatch.setattr(cli_mod, "reconcile_managed_skills", Mock(return_value=([], [])))
    assert cli_mod._configure_managed_skills({}) is True
    assert len(observations(metrics_recorder, metrics.MANAGED_SKILLS_CONFIGURE_DURATION_MS)) == 1


def test_published_agent_config_run_emits_its_duration(metrics_recorder, monkeypatch, tmp_path):
    isolate_auth_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(published_agent_config, "published_agent_config_marker", lambda: None)
    published_agent_config.run(
        key="https://dbc-test.cloud.databricks.com",
        raw={},
        agents=[],
        dry_run=True,
        token="token",
    )
    assert len(observations(metrics_recorder, metrics.PUBLISHED_AGENT_CONFIG_DURATION_MS)) == 1


def test_claude_cowork_plugin_sync_emits_its_duration(metrics_recorder, monkeypatch):
    from ucode.agents.desktop import setup as desktop_setup

    monkeypatch.setattr(desktop_setup, "configure_claude_code_plugin", Mock())
    monkeypatch.setattr(desktop_setup, "configure_claude_cowork", Mock())
    cli_mod._sync_claude_cowork_plugin(
        {"available_tools": ["claude"]}, managed_mcp_servers=[], sync_cowork=False
    )
    assert len(observations(metrics_recorder, metrics.CLAUDE_COWORK_PLUGIN_SYNC_DURATION_MS)) == 1


def test_claude_desktop_configure_emits_its_duration(metrics_recorder, monkeypatch):
    from ucode.agents.desktop import setup as desktop_setup

    # An unsupported platform returns at once; the timing wraps the whole call either way.
    monkeypatch.setattr(desktop_setup.sys, "platform", "unsupported-test-os")
    desktop_setup.configure_claude_desktop({"workspace": "https://ws.example"})
    assert len(observations(metrics_recorder, metrics.CLAUDE_DESKTOP_CONFIGURE_DURATION_MS)) == 1


def _patch_mcp_restore(monkeypatch):
    restore = Mock()
    monkeypatch.setattr(cli_mod, "machine_wide_only", lambda: False)
    monkeypatch.setattr(cli_mod, "is_dry_run", lambda: False)
    monkeypatch.setattr(cli_mod, "user_mcp_reconcile_pending", lambda: False)
    monkeypatch.setattr(cli_mod, "state_workspace_key", lambda state: state["workspace"])
    monkeypatch.setattr(cli_mod, "load_state", lambda: {})
    monkeypatch.setattr(cli_mod, "set_user_mcp_reconcile_pending", Mock())
    monkeypatch.setattr(cli_mod, "restore_workspace_mcp_servers", restore)
    return restore


def test_mcp_restore_duration_is_recorded_when_restore_runs(metrics_recorder, monkeypatch):
    restore = _patch_mcp_restore(monkeypatch)
    cli_mod._restore_mcp_after_workspace_switch(
        "https://old.example", {"workspace": "https://new.example"}
    )
    restore.assert_called_once()
    assert len(observations(metrics_recorder, metrics.MCP_RESTORE_DURATION_MS)) == 1


def test_mcp_restore_duration_is_absent_when_restore_is_skipped(metrics_recorder, monkeypatch):
    restore = _patch_mcp_restore(monkeypatch)
    cli_mod._restore_mcp_after_workspace_switch(
        "https://same.example", {"workspace": "https://same.example"}
    )
    restore.assert_not_called()
    assert observations(metrics_recorder, metrics.MCP_RESTORE_DURATION_MS) == []
