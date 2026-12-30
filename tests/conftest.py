"""Shared fixtures for E2E tests + global state-isolation guard."""

from __future__ import annotations

import contextlib
import functools
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from tests.integration.utils.model_names import PUBLIC_MODEL_FAMILIES
from tests.validation_trace import ValidationTraceServer
from ucode import metrics
from ucode.constants import ISAAC_DEBUG_CHAT_ENABLED_ENV_VAR
from ucode.databricks import (
    bare_model_name,
    build_shared_base_urls,
    discover_model_services,
    get_databricks_token,
    list_model_service_entries,
)
from ucode.ui import normalize_workspace_url

# Live suites have their own configuration and must be selected explicitly.
collect_ignore = [
    "integration",
    "e2e_cuj",
    "native_claude",
    "connector_behavior",
    "cloud_integration",
]


def pytest_collection_modifyitems(config, items):
    """Under UG_TEST_SHARD=<index>/<total>, keep only this CI shard's files and chunks."""
    spec = os.environ.get("UG_TEST_SHARD")
    if not spec:
        _keep_launch_lane_shard(config, items)
        return
    from tests import shard

    units = shard.units_for(spec)
    slow = set(shard.load_times()["slow"])
    owned = shard.owned_tests(units, [item.nodeid for item in items], slow)
    keep = [item for item, mine in zip(items, owned, strict=True) if mine]
    drop = [item for item, mine in zip(items, owned, strict=True) if not mine]
    position = {}
    for item in items:
        path = shard.file_of(item.nodeid)
        position[path] = position.get(path, -1) + 1
    config.hook.pytest_deselected(items=drop)
    items[:] = keep
    report = os.environ.get("UG_TEST_SHARD_REPORT")
    # Every xdist worker collects the same files; one report per shard is enough.
    if report and getattr(config, "workerinput", {}).get("workerid", "gw0") == "gw0":
        with open(report, "w", encoding="utf-8") as output:
            json.dump(
                {
                    "shard": spec,
                    "units": [list(unit) for unit in units],
                    "collected": dict(
                        sorted((path, index + 1) for path, index in position.items())
                    ),
                    "selected": len(keep),
                },
                output,
            )


# CI runs a slow Windows launch-test leg (tests/test_e2e.py) as several time-balanced
# shards (tests/live_shard.py); each shard keeps only its cases so the shards together
# run the lane's cases exactly once.
_launch_shard_report: dict = {}


def _keep_launch_lane_shard(config, items) -> None:
    """Under UG_E2E_SHARD=<index>/<total>, keep only this shard of UG_E2E_SHARD_LANE."""
    spec = os.environ.get("UG_E2E_SHARD")
    if not spec:
        return
    from tests import live_shard

    keep, drop, report = live_shard.plan_items(os.environ["UG_E2E_SHARD_LANE"], spec, list(items))
    config.hook.pytest_deselected(items=drop)
    items[:] = keep
    # The leg's verify step compares these identities, not just per-file counts.
    _launch_shard_report.update(report, owned=sorted(item.nodeid for item in keep))


def pytest_sessionfinish(session, exitstatus):
    if _launch_shard_report and os.environ.get("UG_E2E_SHARD_REPORT"):
        from tests import live_shard

        live_shard.write_report(os.environ["UG_E2E_SHARD_REPORT"], _launch_shard_report, {})
        # Without a workspace, the recorded live plan can own none of the placeholder cases.
        if (
            exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED
            and not os.environ.get("UCODE_TEST_WORKSPACE", "").strip()
            and _launch_shard_report["files"]
            and not _launch_shard_report["owned"]
            and not session.config.option.keyword
            and not session.config.option.markexpr
        ):
            print("No workspace configured; this launch shard owns no collected cases.")
            session.exitstatus = pytest.ExitCode.OK


def pytest_xdist_auto_num_workers(config):
    """Keep the live E2E suite serial: its shards share one workspace's model quota."""
    if os.environ.get("UCODE_TEST_WORKSPACE") or any(
        os.path.basename(arg.split("::")[0]) == "test_e2e.py" for arg in config.args
    ):
        return 0
    return None


@pytest.fixture
def isolated_databricks_bearer(monkeypatch):
    # Seed first so the shared undo stack records initial absence as well as an inherited value.
    monkeypatch.setenv("DATABRICKS_BEARER", "")
    monkeypatch.delenv("DATABRICKS_BEARER")
    yield
    # Product code writes directly to os.environ, outside monkeypatch's tracking.
    os.environ.pop("DATABRICKS_BEARER", None)


@pytest.fixture(autouse=True)
def _isolate_product_selectors(monkeypatch, request):
    if request.node.path.name == "test_e2e.py":
        return
    for name in (
        "ANTHROPIC_DEFAULT_MODEL",
        "ANTHROPIC_MODEL",
        "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY",
        "ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY",
        "ENABLE_CUSTOM_OAUTH_FROM_CLI",
        "ENABLE_PROMPT_CACHING_1H",
        "ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT",
        "ENABLE_SMART_ROUTER_AUTO_MODE",
        "ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS",
        "ENABLE_SMART_ROUTER_ORCHESTRATOR",
        "ENABLE_SMART_ROUTER_PROMPT_ROUTE",
        "ENABLE_SMART_ROUTING_EFFORT",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY",
        "ENABLE_SMART_ROUTING_V2",
        "ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI",
        "ENABLE_TOOL_SEARCH",
        "ISAAC_LAUNCH_MODE",
        "ISAAC_REQUEST_TAG_EXTRAS",
        ISAAC_DEBUG_CHAT_ENABLED_ENV_VAR,
        "ISAAC_SMART_ROUTER_FEEDBACK",
        "OAUTH_TOKEN",
        "OTEL_BLRP_SCHEDULE_DELAY",
        "OTEL_METRIC_EXPORT_INTERVAL",
        "OTEL_RESOURCE_ATTRIBUTES",
        "ROUTER_POLICIES_VERSION",
        "SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING",
        "SMART_ROUTER_CONFIG_VERSION",
        "SMART_ROUTER_NAME",
        "UCODE_AGENT_LABELS_DIR",
        "UCODE_CLAUDE_ORCHESTRATOR_EPOCH",
        "UCODE_CLAUDE_PTY_DEBUG",
        "UCODE_ORCHESTRATOR_PRICE_CACHE",
        "UCODE_ORCHESTRATOR_ROOT_MODEL",
        "UCODE_CLAUDE_V2_SOCKET",
        "UCODE_CLAUDE_WEB_SEARCH_PROVIDER",
        "UCODE_DEBUG",
        "UCODE_MANAGED_CONFIG_STUB",
        "UCODE_RELAYED_PROXY_DIAGNOSTICS",
        "UCODE_RELAYED_PROXY_DIAGNOSTICS_FILE",
        "UCODE_RUNTIME_WRAPPER_PID",
        "UCODE_SESSION_ENV_FILE",
        "UCODE_SKILL_USAGE_REPORT",
        "UCODE_SMART_ROUTER_PYTHON",
        "UCODE_WEB_SEARCH_MODEL",
        "UG_AUTO_UPGRADE_AGENT",
        "UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_MS",
        "UG_CLAUDE_DEFAULT_MODEL",
        "UG_CLAUDE_GPT_CACHE_BOUNDARY_BASE_URL",
        "UG_CLAUDE_RESERVED_HEADERS",
        "UG_CLAUDE_SERVER_SIDE_WEB_SEARCH",
        "UG_CODEX_CALLER_OWNS_APP_SERVER",
        "UG_CODEX_MODEL_PROVIDER_SERVICE",
        "UG_CODEX_MODEL_SERVICE_PARENT_SCHEMA",
        "UG_CODEX_REQUEST_TAGS",
        "UG_CODEX_SMART_ROUTER_RECIPE",
        "UG_ENABLE_METRICS_EXPORT",
        "UG_HEADERS",
        "UG_LAUNCH_WRITE_OS_SETTINGS",
        "UG_NO_POOLED_HTTP",
        "UG_ROUTE_VALIDATION",
        "UG_SKIP_CODEX_CATALOG_BUILD",
        "UG_SKIP_OS_SETTINGS",
        "UG_TEST_METRICS_DIAGNOSTICS",
        "UG_TLS_TRUST_STORE",
        "UG_VSCODE_CODE",
        "UG_WORKSPACE",
        "UG_WORKSPACE_ID",
    ):
        # Track absence too: product code can set these without going through monkeypatch.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def _isolate_codex_launch_header_variables(monkeypatch):
    # A Codex launch sets one numbered variable per UG_HEADERS header, so no fixed list names them.
    prefix = "UG_CODEX_LAUNCH_HEADER_"
    for name in [name for name in os.environ if name.startswith(prefix)]:
        monkeypatch.delenv(name)
    yield
    # Product code writes directly to os.environ, outside monkeypatch's tracking.
    for name in [name for name in os.environ if name.startswith(prefix)]:
        os.environ.pop(name)


@pytest.fixture(autouse=True)
def _isolate_route_validation(request, monkeypatch):
    """Stub the validation transport; tests marked real_validation_transport opt out and hit
    their own loopback server with the real transport."""
    if request.node.get_closest_marker("real_validation_transport"):
        return
    from ucode.smart_routing import route_validation

    monkeypatch.setattr(
        route_validation,
        "_http_post_json",
        lambda *args, **kwargs: ({"is_supported": True}, None),
    )


@pytest.fixture(autouse=True)
def _isolate_attachment_resolver(monkeypatch, tmp_path):
    """Keep a machine's attachment resolver out of every routing request body."""
    from ucode.smart_routing import attachment_context

    # The resolver wraps the standard streams; restore them so no test inherits the wrapper.
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "stderr", sys.stderr)

    monkeypatch.setattr(attachment_context, "_loaded", None)
    monkeypatch.setattr(attachment_context, "_active", None)
    monkeypatch.delitem(sys.modules, attachment_context.RESOLVER_MODULE, raising=False)
    monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(tmp_path / "resolver-absent"))


@pytest.fixture(autouse=True)
def _isolate_override_resolve(monkeypatch):
    """Model a gateway without overrides: self-resolve 404s, so reads fall back to the listing."""
    import ucode.managed_config as managed_config_mod

    monkeypatch.setattr(
        managed_config_mod,
        "resolve_managed_coding_agent_config",
        lambda *args, **kwargs: (None, "HTTP 404 Not Found"),
    )
    monkeypatch.setattr(managed_config_mod, "_requested_target", None)
    monkeypatch.setattr(managed_config_mod, "_requested_force_agent_config", False)
    monkeypatch.delenv("UG_FORCE_AGENT_CONFIG", raising=False)


@pytest.fixture(autouse=True)
def _reset_selected_workspace(monkeypatch):
    """Start every test with no multi-workspace host selected, as a fresh process would."""
    import ucode.managed_files as managed_files_mod
    import ucode.workspace as workspace_mod

    monkeypatch.setattr(workspace_mod, "_active_host", None)
    monkeypatch.setattr(workspace_mod, "_active_workspace_id", None)
    monkeypatch.setattr(workspace_mod, "_pinned", False)
    monkeypatch.setattr(workspace_mod, "_host_types", {})
    managed_files_mod.set_preserve_sessions(False)
    yield
    managed_files_mod.set_preserve_sessions(False)


_MEASURED_PRICES = {
    "claude-haiku-5-5": {
        "cache_read": "0.01",
        "cache_write_5m": "0.125",
        "input": "0.1",
        "output": "0.5",
    },
    "claude-opus-5-5": {
        "cache_read": "0.2",
        "cache_write_5m": "5.0",
        "input": "4.0",
        "output": "20.0",
    },
    "claude-sonnet-5-5": {
        "cache_read": "0.1",
        "cache_write_5m": "2.5",
        "input": "2.0",
        "output": "10.0",
    },
    "glm-5-3": {"cache_read": "0.26", "cache_write_5m": "1.4", "input": "1.4", "output": "4.4"},
    "glm-5-3-flash": {
        "cache_read": "0.03",
        "cache_write_5m": "0.15",
        "input": "0.15",
        "output": "0.5",
    },
    "gpt-6-1-sol": {
        "cache_read": "0.1",
        "cache_write_5m": "2.5",
        "input": "2.0",
        "output": "10.0",
    },
    "gpt-6-1-terra": {
        "cache_read": "0.05",
        "cache_write_5m": "1.25",
        "input": "1.0",
        "output": "5.0",
    },
    "gpt-6-2-astra": {
        "cache_read": "0.4",
        "cache_write_5m": "10.0",
        "input": "8.0",
        "output": "40.0",
    },
    "gpt-6-2-sol": {
        "cache_read": "0.1",
        "cache_write_5m": "2.5",
        "input": "2.0",
        "output": "10.0",
    },
    "gpt-6-astra": {
        "cache_read": "1.0",
        "cache_write_5m": "12.5",
        "input": "10.0",
        "output": "50.0",
    },
    "gpt-6-luna": {
        "cache_read": "0.01",
        "cache_write_5m": "0.125",
        "input": "0.1",
        "output": "0.5",
    },
    "kimi-k3-1-pro": {
        "cache_read": "0.05",
        "cache_write_5m": "1.25",
        "input": "1.0",
        "output": "5.0",
    },
}


def _write_launch_price_cache(monkeypatch) -> Path:
    """Write the measured rates as a live price cache and point the launch env at it."""
    from ucode.constants import SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR
    from ucode.smart_routing import pricing, session_env

    prices = {
        key: price
        for key, raw in _MEASURED_PRICES.items()
        if (price := pricing.load_price(raw)) is not None
    }
    cache = session_env.session_env_path().parent / "model-prices-launch-test.json"
    pricing.write_price_cache(cache, prices)
    monkeypatch.setenv(SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR, str(cache))
    return cache


def _clear_proxy_env(monkeypatch):
    for name in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(name, raising=False)


def _reset_pooled_client(monkeypatch):
    """Drop the cached process-wide client so the next request builds a fresh one."""
    import ucode.databricks as databricks_mod

    monkeypatch.setattr(databricks_mod, "_HTTP_CLIENT", None)
    monkeypatch.setattr(databricks_mod, "_HTTP_CLIENT_PID", os.getpid())


def _force_pooled(monkeypatch):
    """Pin the dispatch to the pooled client for tests that stub `_get_http_client`."""
    import ucode.databricks as databricks_mod

    monkeypatch.setattr(databricks_mod, "_use_pooled_client", lambda: True)


def _stub_tls_apply(monkeypatch):
    """Keep the real tls.apply out of tests that build a client: it would inject truststore
    into `ssl` for the whole process (conftest extracts it afterwards, but loopback tests only
    talk to plain-HTTP servers and never need the OS store)."""
    import ucode.databricks as databricks_mod

    monkeypatch.setattr(databricks_mod.tls, "apply", lambda *args, **kwargs: "os")


@pytest.fixture
def fresh_pooled_client(monkeypatch):
    """A loopback test gets its own pooled client: clear the proxy env so the dispatch picks
    the pooled path, pin it, build a fresh client, and close it afterwards so its connections
    don't outlive the test (monkeypatch restores the previously cached one)."""
    _clear_proxy_env(monkeypatch)
    _force_pooled(monkeypatch)
    _stub_tls_apply(monkeypatch)
    _reset_pooled_client(monkeypatch)
    yield
    import ucode.databricks as databricks_mod

    client = databricks_mod._HTTP_CLIENT
    if client is not None:
        client.close()


def _extract_truststore() -> None:
    import ssl

    if ssl.SSLContext.__module__.startswith("truststore"):
        import truststore

        truststore.extract_from_ssl()


@pytest.fixture(autouse=True)
def _isolate_ucode_state(tmp_path, monkeypatch, request):
    """Redirect ucode's state file and APP_DIR to a per-test tmp dir.

    Defense in depth: even if an individual test forgets to patch save_state,
    it can never touch the developer's real ~/.ucode/state.json or invoke the
    privileged writer for an OS-managed agent config.
    """
    import ucode.agents as agents_mod
    import ucode.background_service as background_service_mod
    import ucode.codex_config as codex_config_mod
    import ucode.config_io as config_io_mod
    import ucode.databricks as databricks_mod
    import ucode.managed_config as managed_config_mod
    import ucode.managed_files as managed_files_mod
    import ucode.os_compatibility.subprocess_cross_os as subprocess_cross_os_mod
    import ucode.state as state_mod
    import ucode.tls as tls_mod
    from ucode import desktop_auth as desktop_auth_mod
    from ucode.agents import antigravity as antigravity_mod
    from ucode.agents import claude as claude_mod
    from ucode.agents import codex as codex_mod
    from ucode.agents import copilot as copilot_mod
    from ucode.agents import gemini as gemini_mod
    from ucode.agents import genie as genie_mod
    from ucode.agents import kilo as kilo_mod
    from ucode.agents import opencode as opencode_mod
    from ucode.agents import pi as pi_mod
    from ucode.agents import vscode as vscode_mod
    from ucode.agents.desktop import claude as desktop_mod
    from ucode.agents.desktop import copilot_app as copilot_app_mod
    from ucode.agents.desktop import copilot_app_plugin as copilot_app_plugin_mod
    from ucode.agents.desktop import copilot_app_tracing as copilot_app_tracing_mod
    from ucode.agents.desktop import copilot_inference_url as copilot_inference_url_mod
    from ucode.agents.desktop import cowork as cowork_mod
    from ucode.agents.desktop import mdm as mdm_mod
    from ucode.agents.desktop import setup as desktop_setup_mod
    from ucode.smart_routing import session_log as session_log_mod

    state_dir = tmp_path / ".ucode"
    state_dir.mkdir()
    monkeypatch.setattr(genie_mod, "SETUP_STATE_PATH", state_dir / "genie-setup.json")
    monkeypatch.setattr(state_mod, "STATE_PATH", state_dir / "state.json")
    monkeypatch.setattr(tls_mod, "_STATE_PATH", state_dir / "state.json")
    monkeypatch.setattr(tls_mod, "_applied", None)
    monkeypatch.delenv(tls_mod.TRUST_STORE_ENV_VAR, raising=False)
    # Entry points default to the OS trust store; keep that out of the tests that follow.
    request.addfinalizer(_extract_truststore)
    monkeypatch.setattr(config_io_mod, "APP_DIR", state_dir)
    monkeypatch.setattr(config_io_mod, "_dry_run", False)
    monkeypatch.setattr(claude_mod, "_explicit_configure", False)
    monkeypatch.setattr(codex_mod, "_explicit_configure", False)
    monkeypatch.setattr(desktop_mod, "APP_DIR", state_dir)
    # Nor install a background service, write GitHub Copilot's managed settings or probe a real relay.
    monkeypatch.setattr(
        background_service_mod,
        "service_path",
        lambda service: state_dir / f"{service.label}.service",
    )
    monkeypatch.setattr(
        background_service_mod,
        "_run",
        lambda argv, **_kwargs: pytest.fail(f"test ran a service manager: {argv}"),
    )
    monkeypatch.setattr(
        copilot_inference_url_mod,
        "copilot_managed_settings_path",
        lambda: tmp_path / "etc" / "github-copilot" / "managed-settings.json",
    )
    monkeypatch.setattr(background_service_mod, "probe", lambda **_kwargs: ("down", frozenset()))
    # Bound from APP_DIR at import; creating a log also prunes old ones in that directory.
    monkeypatch.setattr(session_log_mod, "LOG_DIR", state_dir / "smart-router" / "sessions")
    monkeypatch.setattr(cowork_mod, "_code_config_root", lambda: tmp_path / ".claude")
    monkeypatch.setattr(agents_mod, "_vscode_with_copilot", True)
    monkeypatch.setattr(agents_mod, "_skip_agent_installs", False)
    # Nor may any test touch the developer's shell profiles.
    monkeypatch.setattr(copilot_app_tracing_mod, "_home", lambda: tmp_path / "home")
    monkeypatch.setattr(
        copilot_app_tracing_mod, "_config_home", lambda: tmp_path / "home" / ".config"
    )
    # No test may find the developer's GitHub Copilot app, change its settings or providers, or
    # write ug's plugin for it.
    monkeypatch.setattr(desktop_setup_mod, "copilot_app_installed", lambda: False)
    monkeypatch.setattr(desktop_setup_mod, "copilot_app_version", lambda: None)
    monkeypatch.setattr(desktop_setup_mod, "copilot_app_runtime_version", lambda: None)
    monkeypatch.setattr(desktop_setup_mod, "copilot_app_managed_blocks", lambda: [])
    copilot_home = tmp_path / ".copilot"
    monkeypatch.setattr(
        copilot_app_mod,
        "copilot_home",
        lambda: Path(os.environ.get("COPILOT_HOME") or copilot_home),
    )
    monkeypatch.setattr(
        copilot_app_plugin_mod,
        "copilot_settings_path",
        lambda: Path(os.environ.get("COPILOT_HOME") or copilot_home) / "settings.json",
    )
    monkeypatch.setattr(
        copilot_app_plugin_mod, "plugin_root", lambda: tmp_path / ".ucode" / "copilot-app-plugin"
    )
    # No test may run the developer's `code` or look at their installed VS Code extensions.
    monkeypatch.setattr(vscode_mod, "find_code", lambda: None)
    monkeypatch.setattr(vscode_mod, "find_install", lambda prefer_runtime=False: None)
    monkeypatch.setattr(vscode_mod, "first_code_on_path", lambda: None)
    monkeypatch.setattr(vscode_mod, "_find_command", lambda command: None)
    monkeypatch.setattr(
        vscode_mod, "extensions_dir", lambda folder: tmp_path / folder / "extensions"
    )
    # Revert edits the user settings.json there.
    monkeypatch.setattr(
        vscode_mod,
        "user_dir",
        lambda insiders: tmp_path / "vscode-user" / ("Code - Insiders" if insiders else "Code"),
    )
    monkeypatch.setattr(desktop_auth_mod, "_AUTH_LOCK_PATH", state_dir / "claude-desktop-auth.lock")
    # Revert edits these agents' configs and backups, whichever agent a test is about.
    for module, names in (
        (
            kilo_mod,
            ("KILO_XDG_CONFIG_HOME", "KILO_CONFIG_DIR", "KILO_CONFIG_PATH", "KILO_BACKUP_PATH"),
        ),
        (opencode_mod, ("OPENCODE_XDG_CONFIG_HOME", "OPENCODE_CONFIG_DIR")),
        (opencode_mod, ("OPENCODE_CONFIG_PATH", "OPENCODE_BACKUP_PATH")),
        (gemini_mod, ("GEMINI_ENV_PATH", "GEMINI_BACKUP_PATH")),
        (pi_mod, ("PI_UCODE_HOME", "PI_CONFIG_DIR", "PI_CONFIG_PATH", "PI_BACKUP_PATH")),
        (pi_mod, ("PI_SETTINGS_PATH", "PI_SETTINGS_BACKUP_PATH")),
        (copilot_mod, ("COPILOT_ENV_PATH", "COPILOT_BACKUP_PATH")),
        (claude_mod, ("CLAUDE_SETTINGS_PATH", "CLAUDE_BACKUP_PATH")),
        (codex_mod, ("CODEX_CONFIG_PATH", "CODEX_BACKUP_PATH")),
        (codex_mod, ("LEGACY_CODEX_CONFIG_PATH", "LEGACY_CODEX_BACKUP_PATH")),
    ):
        for name in names:
            path = getattr(module, name)
            isolated = tmp_path / path.relative_to(Path.home())
            monkeypatch.setattr(module, name, isolated)
            for key in ("config_path", "backup_path"):
                if module.SPEC[key] == path:
                    monkeypatch.setitem(module.SPEC, key, isolated)
    # Antigravity's customization root is shared with the developer's Antigravity app and CLI.
    agy_dir = tmp_path / ".gemini" / "config"
    for name, path in (
        ("AGY_MCP_CONFIG_PATH", agy_dir / "mcp_config.json"),
        ("AGY_SKILLS_CONFIG_PATH", agy_dir / "skills.json"),
        ("AGY_SKILLS_CREATED_MARKER", state_dir / "antigravity-skills.created"),
        ("AGY_MCP_BACKUP_PATH", state_dir / "antigravity-mcp-config.backup.json"),
    ):
        monkeypatch.setattr(antigravity_mod, name, path)
    monkeypatch.setitem(antigravity_mod.SPEC, "config_path", agy_dir / "skills.json")
    monkeypatch.setitem(
        antigravity_mod.SPEC, "backup_path", state_dir / "antigravity-skills.created"
    )
    # The workspace policy lives outside APP_DIR; rebind it, and its user-owned refresh stamps,
    # so no test reads or installs the machine-wide copy.
    monkeypatch.setattr(
        managed_config_mod,
        "MANAGED_CONFIG_PATH",
        tmp_path / "etc" / "unitygateway" / "managed-settings.json",
    )
    monkeypatch.setattr(managed_config_mod, "REFRESH_TS_PATH", state_dir / "refresh_ts.json")
    monkeypatch.setattr(
        managed_config_mod, "USER_MANAGED_CONFIG_PATH", state_dir / "managed-config.json"
    )

    def install_test_policy(path, desired_text, *, interactive=False, allow_sudo=True):
        if path != managed_config_mod.MANAGED_CONFIG_PATH or not path.is_relative_to(tmp_path):
            pytest.fail(f"test attempted to install machine-wide policy at {path}")
        if config_io_mod.is_dry_run():
            return
        if desired_text is None:
            path.unlink(missing_ok=True)
        else:
            config_io_mod.atomic_write_json(path, json.loads(desired_text))
            path.chmod(0o644)

    monkeypatch.setattr(managed_config_mod, "update_workspace_policy", install_test_policy)
    # The installer is faked above, so let every host take the installable (Linux/macOS) path;
    # tests for Windows or UG_SKIP_OS_SETTINGS override this.
    monkeypatch.setattr(managed_config_mod, "current_os", lambda: managed_files_mod.OS.LINUX)
    backup_dir = state_dir / "managed-backups"
    monkeypatch.setattr(managed_files_mod, "MANAGED_BACKUP_DIR", backup_dir)
    monkeypatch.setattr(
        managed_files_mod, "MANAGED_BACKUP_MANIFEST_PATH", backup_dir / "manifest.json"
    )
    monkeypatch.setattr(managed_files_mod, "_config_scope", "global")
    monkeypatch.setattr(managed_files_mod, "_machine_wide_only", False)
    # `ug configure` and `ug revert` set this for the rest of the process; start each test as a
    # launch-like run.
    monkeypatch.setattr(managed_files_mod, "_explicit_managed_command", None)
    monkeypatch.setattr(managed_config_mod, "_requested_mdm_os", None)
    monkeypatch.setattr(managed_config_mod, "_inherited_mdm_os", None)
    # Set first so the undo also removes a value a test sets (delenv of an unset key records none).
    monkeypatch.setenv("MDM_OS", "None")
    monkeypatch.delenv("MDM_OS")
    monkeypatch.setattr(managed_files_mod, "_machine_wide_only", False)
    # The test interpreter lives in a developer's checkout; tests of the check itself override this.
    monkeypatch.setattr("ucode.cli._require_shared_installation", lambda: None)
    # A developer's own machine may use a published agent configuration; tests opt in explicitly.
    monkeypatch.setattr(
        managed_files_mod,
        "PUBLISHED_AGENT_CONFIG_MARKER_PATH",
        tmp_path / "etc" / "agents-state.json",
    )
    monkeypatch.setattr(
        managed_files_mod,
        "CODEX_SYSTEM_REQUIREMENTS_PATH",
        tmp_path / "etc" / "codex" / "requirements.toml",
    )
    monkeypatch.setattr(
        managed_files_mod,
        "CODEX_SYSTEM_CONFIG_PATH",
        tmp_path / "etc" / "codex" / "config.toml",
    )
    monkeypatch.setattr(
        managed_files_mod,
        "KILO_SYSTEM_CONFIG_PATHS",
        {
            managed_files_mod.OS.LINUX: tmp_path / "etc" / "kilo" / "kilo.json",
            managed_files_mod.OS.MACOS: tmp_path / "Library" / "kilo" / "kilo.json",
        },
    )
    monkeypatch.setattr(
        managed_files_mod,
        "OPENCODE_SYSTEM_CONFIG_PATHS",
        {
            managed_files_mod.OS.LINUX: tmp_path / "etc" / "opencode" / "opencode.json",
            managed_files_mod.OS.MACOS: tmp_path / "Library" / "opencode" / "opencode.json",
        },
    )

    monkeypatch.setattr(codex_mod, "codex_managed_config_path", lambda: None)
    monkeypatch.setattr(codex_mod, "codex_system_config_path", lambda: None)
    monkeypatch.setattr(codex_mod, "_explicit_configure", False)
    monkeypatch.setattr(codex_mod, "_warned_published_agent_config_headers", False)
    monkeypatch.setattr(claude_mod, "_managed_settings_path", lambda: None)
    # Launch seeds Claude's feature cache in `.claude.json`; never touch the developer's copy.
    monkeypatch.setattr(claude_mod, "CLAUDE_CODE_CONFIG_PATH", tmp_path / ".claude.json")
    monkeypatch.setattr(
        claude_mod, "CLAUDE_SETTINGS_PATH", tmp_path / ".claude" / "ucode-settings.json"
    )
    monkeypatch.setattr(
        claude_mod, "CLAUDE_USER_SETTINGS_PATH", tmp_path / ".claude" / "settings.json"
    )
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    # The header mod installs beside the real managed file; tests opt in with a tmp root.
    monkeypatch.setattr(claude_mod, "claude_header_mod_root", lambda: None)
    monkeypatch.setattr(managed_files_mod, "claude_desktop_org_plugin_path", lambda: None)
    monkeypatch.setattr(mdm_mod, "MDM_ROOT", tmp_path / "desktop-mdm")
    monkeypatch.setattr(mdm_mod, "POLICY_PATH", tmp_path / "desktop-policy.plist")
    monkeypatch.setattr(
        codex_mod, "CODEX_MODEL_CATALOG_PATH", state_dir / "codex-model-catalog.json"
    )
    monkeypatch.setattr(codex_mod, "CODEX_CONFIG_PATH", tmp_path / ".codex" / "ucode.config.toml")
    # MCP writes and revert edit Copilot's user config and delete the legacy side file.
    monkeypatch.setattr(
        copilot_mod, "COPILOT_MCP_CONFIG_PATH", tmp_path / ".copilot" / "mcp-config.json"
    )
    monkeypatch.setattr(
        copilot_mod, "LEGACY_MCP_CONFIG_PATH", tmp_path / ".copilot" / "ucode-mcp-config.json"
    )
    monkeypatch.setattr(
        copilot_mod, "LEGACY_MCP_BACKUP_PATH", state_dir / "copilot-ucode-mcp-config.backup.json"
    )
    monkeypatch.delenv("COPILOT_HOME", raising=False)

    def reject_privileged_write(path, _desired_text):
        pytest.fail(
            f"test attempted a privileged managed-config write to {path}; "
            "mock the agent's managed path and writer"
        )

    monkeypatch.setattr(managed_files_mod, "_sudo_replace", reject_privileged_write)
    # Never shell out to the host's sudo from the password-note check; assume it would prompt.
    monkeypatch.setattr(managed_files_mod, "_sudo_needs_password", lambda: True)
    databricks_mod.clear_gateway_probe_cache()
    # Windows CI runners are elevated; never let an unmocked test write C:\Program Files.
    monkeypatch.setattr(managed_files_mod.system_cross_os, "is_admin", lambda: False)
    monkeypatch.setattr(managed_files_mod, "_windows_replace", reject_privileged_write)
    monkeypatch.delenv("ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY", raising=False)
    monkeypatch.delenv("UCODE_SESSION_ENV_FILE", raising=False)
    monkeypatch.delenv("UCODE_SMART_ROUTER_PYTHON", raising=False)
    monkeypatch.delenv("ISAAC_LAUNCH_MODE", raising=False)
    # `ug --header` exports this to the agent, so an outer session's value would leak into launches.
    monkeypatch.delenv("UG_HEADERS", raising=False)
    # The routing hooks copy harness headers from these, so the developer's own values would leak.
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(
        codex_config_mod, "DEFAULT_CODEX_CONFIG_PATH", tmp_path / ".codex" / "ucode.config.toml"
    )
    # When the suite runs inside a ug smart-routing session, these ambient env vars
    # make smart_routing_enabled()/configured_router_name() read the host's live
    # routing state, leaking a Databricks-Smart-Router-Recipe header into
    # header-rendering tests. Clear them so routing stays off unless a test opts in.
    monkeypatch.delenv("ENABLE_SMART_ROUTING_V2", raising=False)
    monkeypatch.delenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", raising=False)
    monkeypatch.delenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", raising=False)
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
    # On Windows, resolve_command swaps a bare program name for whatever `shutil.which`
    # finds on the developer's PATH (e.g. a real `codex.CMD`). Rebind only the compatibility
    # helper's `shutil` so argv stays host-independent; helper tests patch `which` explicitly.
    monkeypatch.setattr(
        subprocess_cross_os_mod, "shutil", SimpleNamespace(which=lambda _name: None)
    )
    # A developer's ambient managed-config stub would otherwise short-circuit every fetch in the suite.
    monkeypatch.delenv("UCODE_MANAGED_CONFIG_STUB", raising=False)
    # The model-services listing is memoized for the life of the process, so without this a cached
    # result would leak into the next test and make a stubbed listing look like it was never called.
    databricks_mod.clear_model_services_cache()
    databricks_mod.clear_workspace_org_id_cache()
    # The resolved Databricks CLI path/discovery is cached for the life of the
    # process; a real resolution (or a prior test's patched one) must not leak
    # into a test that assumes a bare "databricks" or a specific fake CLI.
    databricks_mod.clear_databricks_cli_cache()
    # Tokens and token failures are memoized for the process; a fake CLI's answer
    # in one test must not satisfy (or fail) a fetch in the next.
    databricks_mod.clear_databricks_token_cache()


def _workspace() -> str:
    ws = os.environ.get("UCODE_TEST_WORKSPACE", "").strip().rstrip("/")
    return normalize_workspace_url(ws) if ws else ""


@pytest.fixture(scope="session")
def e2e_workspace():
    ws = _workspace()
    if not ws:
        pytest.skip("Set UCODE_TEST_WORKSPACE=https://... to run E2E tests")
    return ws


@pytest.fixture(scope="session")
def e2e_token(e2e_workspace):
    return get_databricks_token(e2e_workspace)


@functools.cache
def e2e_state_for(workspace: str) -> dict:
    """Full state dict mirroring what configure_shared_state produces.

    Cached per process so collection-time parametrization (tests/test_e2e.py) and the
    ``e2e_state`` fixture query the live catalogs once. Keyed on the workspace only: a bearer
    command mints a fresh token per call, so a token key would miss and fetch a second snapshot.
    A failed fetch raises and is not cached."""
    from ucode.agents.copilot import build_copilot_catalog

    token = get_databricks_token(workspace)
    # UC model services, like `ug configure`: new models answer only to their `system.ai.*` names.
    claude_models, codex_models, gemini_models, _, _ = discover_model_services(workspace, token)

    opencode_models: dict = {}
    if claude_models:
        opencode_models["anthropic"] = list(claude_models.values())
    if gemini_models:
        opencode_models["gemini"] = gemini_models

    # The models Copilot offers because of their listing, not their name. Test ids are public in CI
    # logs, so leave out models without a publicly named family.
    # An empty listing is None, which fails Copilot's cases and no other agent's.
    entries, _ = list_model_service_entries(workspace, token)
    copilot_listed_models = None
    if entries:
        copilot_listed_models = [
            model.id
            for model in build_copilot_catalog(entries)
            if model.from_listing and bare_model_name(model.id).startswith(PUBLIC_MODEL_FAMILIES)
        ]

    return {
        "workspace": workspace,
        "copilot_listed_models": copilot_listed_models,
        "claude_models": claude_models,
        "gemini_models": gemini_models,
        "codex_models": codex_models,
        "opencode_models": opencode_models,
        "base_urls": build_shared_base_urls(workspace),
        "managed_configs": {},
    }


@pytest.fixture(scope="session")
def e2e_state(e2e_workspace):
    """Full state dict mirroring what configure_shared_state produces."""
    # Copy so a test mutating its state cannot leak into the cached catalog.
    return dict(e2e_state_for(e2e_workspace))


def metric_observations(recorder, name):
    return [(value, labels) for _, metric, value, labels in recorder.pending if metric == name]


def write_fake_executable(directory: Path, name: str, python_body: str) -> str:
    """Write a python-backed fake CLI (a `.cmd` shim on Windows) and return the path to invoke."""
    script = directory / f"{name}.py"
    script.write_text("import json, os, sys\nfrom pathlib import Path\n" + python_body)
    if os.name == "nt":
        shim = directory / f"{name}.cmd"
        shim.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
        return str(shim)
    wrapper = directory / name
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    wrapper.chmod(0o755)
    return str(wrapper)


# A raw CodingAgentConfig enabling only Claude and carrying no budget tiers, so a policy read
# triggers no recommendModel call and leaves every other agent self-manageable.
CLAUDE_ONLY_CODING_AGENT_CONFIG = {
    "spec_version": 1,
    "retrieved_time": "2026-09-09T22:00:00Z",
    "default_agent": "CODING_AGENT_CLAUDE_CODE",
    "enabled_agents": [
        {
            "agent": "CODING_AGENT_CLAUDE_CODE",
            "config": {
                "models": {"model_services": ["system.ai.claude-sonnet-4-6"]},
                "default_models": {"default_model": "system.ai.claude-sonnet-4-6"},
            },
        }
    ],
}


def write_fake_databricks_cli(
    directory: Path, script: str, *, argv_log: Path | None = None
) -> None:
    """Write a fake `databricks` CLI: answer `--version` for discovery, log each argv when
    asked, then run the caller's script (falling off its end exits 0)."""
    body = (
        'if sys.argv[1:] == ["--version"]:\n    print("Databricks CLI v1.20.0")\n    sys.exit(0)\n'
    )
    if argv_log is not None:
        body += (
            f"with Path({str(argv_log)!r}).open('a') as fh:\n"
            "    fh.write(' '.join(sys.argv[1:]) + '\\n')\n"
        )
    write_fake_executable(directory, "databricks", body + script)


def isolate_cli_env(monkeypatch, directory: Path) -> None:
    """Make only `directory` visible on PATH with no ambient bearer, so the fake CLI is used."""
    monkeypatch.setenv("PATH", str(directory))
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")


def install_fake_databricks_cli(monkeypatch, tmp_path: Path, script: str) -> Path:
    """A PATH-isolated fake `databricks` CLI logging each invocation's argv; returns the log."""
    log = tmp_path / "argv.log"
    write_fake_databricks_cli(tmp_path, f"{script}\nsys.exit(1)\n", argv_log=log)
    isolate_cli_env(monkeypatch, tmp_path)
    return log


# A launch state's custom-OAuth profile, as a `--client-id` configure derives and saves it.
CUSTOM_OAUTH_PROFILE = "ug-oauth-ws.example.com-isaac"


def custom_oauth_launch_state(workspace: str, **overrides) -> dict:
    """A launch state as a `--client-id` configure leaves it: the machine's credentials live
    only in the custom-OAuth CLI profile, while the workspace's own profile stays unset."""
    state = {
        "workspace": workspace,
        "custom_oauth": {
            "client_id": "isaac",
            "redirect_url": "http://localhost:8020",
            "scopes": ["offline_access", "all-apis"],
            "profile": CUSTOM_OAUTH_PROFILE,
        },
    }
    state.update(overrides)
    return state


def install_profile_token_cli(monkeypatch, tmp_path: Path, profile: str) -> Path:
    """A PATH-isolated fake `databricks` CLI whose `auth token` serves only ``profile``; every
    other profile fails like the machine's credential-less default one. Returns the argv log."""
    script = (
        "if sys.argv[1:3] == ['auth', 'token']:\n"
        "    if '--profile' in sys.argv and sys.argv[sys.argv.index('--profile') + 1] =="
        f" {profile!r}:\n"
        '        print(json.dumps({"access_token": "custom-token"}))\n'
        "        sys.exit(0)\n"
        "    print('error: cache: no cached credentials', file=sys.stderr)\n"
        "    sys.exit(1)\n"
    )
    return install_fake_databricks_cli(monkeypatch, tmp_path, script)


def install_reauth_recovery_cli(monkeypatch, tmp_path: Path) -> tuple[Path, Path]:
    """A PATH-isolated fake `databricks` CLI whose `auth token` fails until
    `auth login --no-browser` signs in; returns (argv log, sign-in marker)."""
    signed_in = tmp_path / "signed-in"
    script = (
        "if sys.argv[1:3] == ['auth', 'login'] and '--help' in sys.argv:\n"
        "    print('      --no-browser   Do not open a browser')\n"
        "    sys.exit(0)\n"
        "if sys.argv[1:3] == ['auth', 'login']:\n"
        f"    Path({str(signed_in)!r}).touch()\n"
        "    sys.exit(0)\n"
        "if sys.argv[1:3] == ['auth', 'token']:\n"
        f"    if Path({str(signed_in)!r}).exists():\n"
        "        print(json.dumps({'access_token': 'reauthorized-token'}))\n"
        "        sys.exit(0)\n"
        "    print('error: cache: no cached credentials', file=sys.stderr)\n"
        "    sys.exit(1)\n"
    )
    log = install_fake_databricks_cli(monkeypatch, tmp_path, script)
    return log, signed_in


@contextlib.contextmanager
def loopback_json_server(monkeypatch, payload):
    """Serve `payload` as a JSON GET response from a real loopback HTTP server, recording
    each request's (path, Authorization header); yields (origin, requests)."""
    requests: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization")))
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    # The loopback host must bypass any ambient proxy.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def metrics_recorder(monkeypatch):
    from unittest.mock import Mock

    from ucode import metrics
    from ucode.metrics import exporter

    # Tests exercise collection and real SDK aggregation without sending developer telemetry.
    runtime = metrics.Recorder("claude", metrics.time.perf_counter())
    monkeypatch.setattr(metrics, "_runtime", runtime)
    monkeypatch.setattr(exporter, "start_exporter", Mock(return_value=None))
    yield runtime
    runtime.stop.set()
    runtime.wake.set()
    if runtime.thread:
        runtime.thread.join(timeout=2)


def assert_poll_hold_hook(group: dict) -> None:
    """The one ucode PreToolUse settings hook: the subagent poll hold.

    Routing itself stays in the native mod, so this is the only ucode entry a
    routed launch adds to ``PreToolUse``, and its timeout must cover the hold
    ceiling without ever gating the call on a timeout.
    """
    from ucode.smart_routing import claude_poll_hold

    assert group["matcher"] == claude_poll_hold.POLL_TOOL_MATCHER
    assert len(group["hooks"]) == 1
    handler = group["hooks"][0]
    assert handler["command"].endswith(f"claude-router-hook {claude_poll_hold.HOLD_EVENT}")
    assert f"-P -m {claude_poll_hold.__name__} " in handler["command"]
    assert handler["timeout"] == claude_poll_hold.HOOK_TIMEOUT_SECONDS
    assert claude_poll_hold.MAX_HOLD_SECONDS < handler["timeout"]


RELEASE_VALIDATION = "release-validation"
AFTER_FIRST_VALIDATION = "after-first-validation"
_SELECT_MODEL = "system.ai.claude-sonnet-4-6"


@pytest.fixture
def stallable_router(metrics_recorder):
    """A loopback Smart Router whose validation responses can stall past the deadline.

    ``stalls["validations"]`` lists per-request stall modes for the next ``routes:validate``
    responses: a number is a body-trickle pace (seconds per byte, socket fed, so only the
    client's shrunk deadline ends the wait, like ``test_route_validation``'s deadline case);
    ``RELEASE_VALIDATION`` trickles until ``stalls["release"]`` is set, then finishes at
    once; ``AFTER_FIRST_VALIDATION`` waits for the first validate response to complete, then
    answers at once. A stalled response still completes later, so its attempt and any late
    status annotation are observable. ``stalls["validate_status"]`` lists per-validate-request
    response statuses (200 once the list is exhausted). ``routes:select`` always answers with
    a selection. ``stalls["diagnostics"]()`` returns bounded server-side milestones.
    Teardown hurries every in-flight response and waits for it, so a stalled probe cannot
    record into a later test.
    """
    stalls = {
        "validations": [],
        "release": Event(),
        "hurry": Event(),
        "validate_status": [],
        "validation_events": [],
    }
    requests = []
    completions = []
    validate_completions = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            validate = self.path.endswith("routes:validate")
            if validate:
                self.server.record("headers_received")
            self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(self.path)
            done = Event()
            completions.append(done)
            if validate:
                validate_completions.append(done)
                stalls["validation_events"].append(("request_received", time.monotonic()))
                self.server.record("request_received")
            try:
                stalled = validate and bool(stalls["validations"])
                pace = stalls["validations"].pop(0) if stalled else 0
                body = json.dumps(
                    {
                        "route_selection": [
                            {"route_option": {"model": _SELECT_MODEL, "harness": "claude"}}
                        ]
                    }
                    if self.path.endswith("routes:select")
                    else {"is_supported": True}
                ).encode()
                statuses = stalls["validate_status"]
                self.send_response((statuses.pop(0) if validate and statuses else None) or 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if stalled and pace == RELEASE_VALIDATION:
                    for index, byte in enumerate(body):
                        self.wfile.write(bytes([byte]))
                        if stalls["release"].wait(0.05):
                            self.wfile.write(body[index + 1 :])
                            return
                elif stalled and pace == AFTER_FIRST_VALIDATION:
                    validate_completions[0].wait(5)
                    self.wfile.write(body)
                elif stalled:
                    for index, byte in enumerate(body):
                        self.wfile.write(bytes([byte]))
                        if stalls["hurry"].wait(pace):
                            self.wfile.write(body[index + 1 :])
                            return
                else:
                    self.wfile.write(body)
            finally:
                if validate:
                    stalls["validation_events"].append(("response_ended", time.monotonic()))
                    self.server.record("response_ended")
                done.set()

        def log_message(self, *args):
            pass

    server = ValidationTraceServer(("127.0.0.1", 0), Handler)
    stalls["diagnostics"] = server.diagnostics
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield requests, f"http://127.0.0.1:{server.server_port}", stalls
    stalls["hurry"].set()
    stalls["release"].set()
    server.shutdown()
    for done in completions:
        done.wait(5)
    # Each validation request's probe records one transport sample; wait until every
    # hurried response has one, so it lands in this test's recorder, not a later test's.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        validations = len([path for path in requests if path.endswith("routes:validate")])
        samples = [
            labels
            for _, labels in metric_observations(metrics_recorder, metrics.HTTP_REQUEST_DURATION_MS)
            if labels.get("api_operation") == "routes_validate"
        ]
        if len(samples) >= validations:
            break
        time.sleep(0.05)
    else:
        pytest.fail("stalled routes:validate probes did not record before teardown")
    server.server_close()
    thread.join()


def release_first_response_when_retry_starts(requests, stalls):
    """Finish the stalled attempt-1 response once the retry's request is in flight."""

    def release_first_response():
        deadline = time.monotonic() + 10
        while len([path for path in requests if path.endswith("routes:validate")]) < 2:
            if time.monotonic() > deadline:
                return
            time.sleep(0.01)
        stalls["release"].set()

    Thread(target=release_first_response, daemon=True).start()
