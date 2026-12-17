"""Loopback coverage for Claude's launch-scoped gateway catalog reuse."""

from __future__ import annotations

import json
import threading
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.conftest import metric_observations
from ucode import cli, databricks, metrics, workspace
from ucode.agents import LaunchOptions, claude
from ucode.constants import (
    MODEL_PROVIDER_SERVICE_HEADER,
    MODEL_SERVICE_PARENT_SCHEMA_HEADER,
)


@pytest.fixture
def gateway(monkeypatch):
    requests = []
    pages = {
        "first": {
            "data": [
                {"id": "model-a", "display_name": "A", "extra": {"nested": [1, 2]}},
                {"id": "model-b", "created_at": "2026-01-01", "max_tokens": 123},
                {"id": "model-a", "extra": "duplicate remains in cache"},
                {"invalid": "ignored"},
            ],
            "has_more": False,
        },
        "second": {"data": [{"id": "model-c", "extra": "second"}], "has_more": False},
        "statuses": [],
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlsplit(self.path)
            requests.append((parsed.path, parse_qs(parsed.query), dict(self.headers)))
            if on_request := pages.pop("on_request", None):
                on_request()
            if pages.pop("fail_first", False):
                body = b"Invalid Token"
                pages["statuses"].append(401)
                self.send_response(401)
            else:
                page = pages["second"] if "after_id" in parse_qs(parsed.query) else pages["first"]
                body = json.dumps(page).encode()
                pages["statuses"].append(200)
                self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests, pages
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def launch_setup(monkeypatch, tmp_path):
    monkeypatch.setenv("UG_SKIP_OS_SETTINGS", "1")
    monkeypatch.setenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", tmp_path / "user.json")
    _write_headers()
    monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)
    monkeypatch.setattr(claude, "_resolve_launch_binary", lambda binary: binary)
    monkeypatch.setattr(claude, "exec_or_spawn", lambda _argv: None)
    monkeypatch.setattr(claude, "get_databricks_token", lambda *_a, **_k: "token")
    monkeypatch.setattr(cli, "get_databricks_token", lambda *_a, **_k: "token")
    monkeypatch.setattr(cli, "fetch_databricks_token_untimed", lambda *_a, **_k: "token")
    return tmp_path


def _write_headers(*headers):
    claude.write_json_file(
        claude.CLAUDE_SETTINGS_PATH,
        {
            "env": {
                "ANTHROPIC_CUSTOM_HEADERS": "\n".join(
                    ("x-databricks-use-coding-agent-mode: true", *headers)
                )
            }
        },
    )


def _launch_with_catalog(state, scope):
    speculation = cli._SpeculativePickerCatalog.start(state, state.get("profile"), **scope)
    catalog = cli._picker_catalog(speculation, state, state.get("profile"), scope)
    claude._launch_configured_claude(
        state, [], options=LaunchOptions(claude_gateway_catalog=catalog)
    )


def _cached_models(path):
    return json.loads((path / "claude/cache/gateway-models.json").read_text())["models"]


@pytest.mark.parametrize(
    ("mismatch", "before", "after"),
    [
        ("custom-header", {"x-custom": None}, {"x-custom": "value"}),
        ("token", {"authorization": "Bearer token"}, {"authorization": "Bearer new-token"}),
        ("ug-header", {"x-custom": None}, {"x-custom": "value"}),
        (
            "location",
            {MODEL_SERVICE_PARENT_SCHEMA_HEADER.lower(): None},
            {MODEL_SERVICE_PARENT_SCHEMA_HEADER.lower(): "other.schema"},
        ),
        (
            "provider",
            {MODEL_PROVIDER_SERVICE_HEADER.lower(): None},
            {MODEL_PROVIDER_SERVICE_HEADER.lower(): "main.other.provider"},
        ),
        (
            "workspace",
            {"x-databricks-org-id": "111", "x-databricks-workspace-id": "111"},
            {"x-databricks-org-id": "222", "x-databricks-workspace-id": "222"},
        ),
    ],
)
def test_mismatched_request_fetches_live(
    gateway, launch_setup, monkeypatch, metrics_recorder, mismatch, before, after
):
    url, requests, pages = gateway
    state = {"workspace": url, "profile": "test"}
    if mismatch == "workspace":
        workspace.activate(url, "111")
    spec = cli._SpeculativePickerCatalog.start(state, "test")
    catalog = cli._picker_catalog(spec, state, "test", {})
    if mismatch == "custom-header":
        _write_headers("X-Custom: value")
    elif mismatch == "token":
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_a, **_k: "new-token")
    elif mismatch == "ug-header":
        monkeypatch.setenv("UG_HEADERS", "X-Custom: value")
    elif mismatch == "location":
        _write_headers(f"{MODEL_SERVICE_PARENT_SCHEMA_HEADER}: other.schema")
    elif mismatch == "provider":
        state["_claude_launch_provider"] = "main.other.provider"
    elif mismatch == "workspace":
        workspace.activate(url, "222")
    pages["first"]["data"][0]["extra"] = {"updated": True}
    claude._launch_configured_claude(
        state, [], options=LaunchOptions(claude_gateway_catalog=catalog)
    )
    assert len(requests) == 2
    for request, expected in zip(requests, (before, after), strict=True):
        assert request[0] == "/ai-gateway/anthropic/v1/models"
        assert request[1] == {"limit": ["1000"]}
        headers = {name.lower(): value for name, value in request[2].items()}
        assert {name: headers.get(name) for name in expected} == expected
    assert _cached_models(launch_setup) == pages["first"]["data"][:3]
    assert len(metric_observations(metrics_recorder, metrics.HTTP_REQUEST_DURATION_MS)) == 2
    [(_, labels)] = metric_observations(
        metrics_recorder, metrics.CLAUDE_GATEWAY_CATALOG_REFRESH_DURATION_MS
    )
    assert labels["cache_hit"] is False


def test_truncated_catalog_fetches_all_pages(gateway, launch_setup):
    url, requests, pages = gateway
    pages["first"].update(has_more=True, last_id="model-b")
    _launch_with_catalog({"workspace": url, "profile": "test"}, {})
    assert [query for _, query, _ in requests] == [
        {"limit": ["1000"]},
        {"limit": ["1000"]},
        {"limit": ["1000"], "after_id": ["model-b"]},
    ]
    assert _cached_models(launch_setup) == pages["first"]["data"][:3] + pages["second"]["data"]


def test_absent_capture_fetches_live(gateway, launch_setup):
    url, requests, pages = gateway
    claude._launch_configured_claude(
        {"workspace": url, "profile": "test"}, [], options=LaunchOptions()
    )
    assert len(requests) == 1
    assert _cached_models(launch_setup) == pages["first"]["data"][:3]


def test_failed_speculation_uses_live_token(gateway, launch_setup, monkeypatch):
    url, requests, pages = gateway

    def fail(*_args, **_kwargs):
        raise RuntimeError("speculation failed")

    monkeypatch.setattr(cli, "fetch_databricks_token_untimed", fail)
    _launch_with_catalog({"workspace": url, "profile": "test"}, {})
    assert len(requests) == 1
    assert _cached_models(launch_setup) == pages["first"]["data"][:3]


@pytest.mark.parametrize("source", ["unmanaged", "location", "provider"])
def test_cli_launch_threads_catalog_to_claude(
    gateway, launch_setup, monkeypatch, metrics_recorder, source
):
    from typer.testing import CliRunner

    from tests.test_cli import MINIMAL_STATE

    url, requests, pages = gateway
    state = {**MINIMAL_STATE, "workspace": url, "profile": "test"}
    managed = None
    if source == "location":
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"unity_catalog_location": "main.models"}}
            }
        }
        header = (MODEL_SERVICE_PARENT_SCHEMA_HEADER, "main.models")
    elif source == "provider":
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"model_provider_service": "main.models.mps"}}
            }
        }
        header = (MODEL_PROVIDER_SERVICE_HEADER, "main.models.mps")
    else:
        header = None
    if header:
        _write_headers(f"{header[0]}: {header[1]}")
    monkeypatch.setattr(cli, "load_state", lambda: state)
    monkeypatch.setattr(cli, "ensure_provider_state", lambda *_a: state)
    monkeypatch.setattr(cli, "ensure_bootstrap_dependencies", lambda *_a, **_k: None)
    monkeypatch.setattr(cli, "_fetch_managed_config", lambda _state: (managed, False))
    monkeypatch.setattr(cli, "get_provider_service", lambda *_a: None)
    monkeypatch.setattr(cli, "configure_shared_state", lambda *_a, **_k: dict(state))
    monkeypatch.setattr(cli, "resolve_provider_models", lambda *_a, **_k: (None, None, False))
    picker_catalogs = []

    monkeypatch.setattr(claude, "agent_version", lambda _tool: "2.1.291")

    def configure(_tool, configured, *_args, **kwargs):
        picker_catalogs.append(kwargs["picker_catalog"])
        overlay, _ = claude.render_overlay(
            url,
            None,
            provider=kwargs["provider"],
            parent_schema=kwargs["parent_schema"],
            picker_catalog=kwargs["picker_catalog"],
        )
        claude.write_json_file(claude.CLAUDE_SETTINGS_PATH, overlay)
        return configured

    monkeypatch.setattr(cli, "configure_tool", configure)
    monkeypatch.setattr(cli, "_fetch_budget_recommendation", lambda *_a: None)
    monkeypatch.setattr(cli, "refresh_downloaded_skills_on_launch", lambda *_a: None)
    monkeypatch.setattr(cli, "_reconcile_managed_mcp_on_launch", lambda *_a: None)
    launched_states = []

    def launch(_tool, configured, args, *, options):
        assert options.claude_gateway_catalog.raw_models == pages["first"]["data"][:3]
        assert options.claude_gateway_catalog.request_identity is not None
        assert "authorization" not in repr(options)
        claude.launch(configured, args, options=options)
        launched_states.append(configured)

    monkeypatch.setattr(cli, "launch_agent", launch)
    result = CliRunner().invoke(cli.app, ["claude"])
    assert result.exit_code == 0, result.output
    assert len(requests) == 1
    assert requests[0][0] == "/ai-gateway/anthropic/v1/models"
    assert requests[0][1] == {"limit": ["1000"]}
    request_headers = {name.lower(): value for name, value in requests[0][2].items()}
    assert "x-databricks-use-coding-agent-mode" not in request_headers
    settings = json.loads(claude.CLAUDE_SETTINGS_PATH.read_text())
    assert "x-databricks-use-coding-agent-mode: true" in settings["env"]["ANTHROPIC_CUSTOM_HEADERS"]
    assert {"model-a", "model-b"} <= set(picker_catalogs[0].model_ids)
    assert picker_catalogs[0].model_id_to_display_name["model-a"] == "A"
    assert "duplicate remains in cache" not in json.dumps(launched_states[0])
    assert len(metric_observations(metrics_recorder, metrics.HTTP_REQUEST_DURATION_MS)) == 1
    [(_, labels)] = metric_observations(
        metrics_recorder, metrics.CLAUDE_GATEWAY_CATALOG_REFRESH_DURATION_MS
    )
    assert labels["cache_hit"] is True
    if header:
        assert {name.lower(): value for name, value in requests[0][2].items()}[
            header[0].lower()
        ] == header[1]
    assert _cached_models(launch_setup) == pages["first"]["data"][:3]


def test_failed_speculative_http_request_refetches(gateway, launch_setup, metrics_recorder):
    url, requests, pages = gateway
    pages["fail_first"] = True
    _launch_with_catalog({"workspace": url, "profile": "test"}, {})
    assert len(requests) == 2
    assert pages["statuses"] == [401, 200]
    observations = metric_observations(metrics_recorder, metrics.HTTP_REQUEST_DURATION_MS)
    assert [labels["http_status_code"] for _, labels in observations] == [401, 200]
    [(_, labels)] = metric_observations(
        metrics_recorder, metrics.CLAUDE_GATEWAY_CATALOG_REFRESH_DURATION_MS
    )
    assert labels["cache_hit"] is True
    assert _cached_models(launch_setup) == pages["first"]["data"][:3]


def test_matching_custom_headers_are_reused(gateway, launch_setup, monkeypatch):
    url, requests, pages = gateway
    monkeypatch.setenv("UG_HEADERS", "X-Custom: value")
    _write_headers("x-custom: value", "x-databricks-use-coding-agent-mode: false")
    _launch_with_catalog({"workspace": url, "profile": "test"}, {})
    assert len(requests) == 1
    headers = {name.lower(): value for name, value in requests[0][2].items()}
    assert headers["x-custom"] == "value"
    assert "x-databricks-use-coding-agent-mode" not in headers
    assert _cached_models(launch_setup) == pages["first"]["data"][:3]


def test_catalog_survives_unrelated_http_request(gateway, launch_setup):
    url, requests, pages = gateway
    catalog = databricks.list_anthropic_model_catalog(url, "token")
    assert catalog.raw_models == pages["first"]["data"][:3]
    assert list(catalog.raw_models[0]) == list(pages["first"]["data"][0])
    assert catalog.request_identity is not None
    assert "token" not in repr(catalog)
    assert "Bearer token" not in repr(asdict(catalog))
    assert catalog == databricks.AnthropicModelCatalog(
        model_ids=["model-a", "model-b"], model_id_to_display_name={"model-a": "A"}
    )
    payload, reason = databricks._http_get_json(f"{url}/unrelated", "other-token")
    assert reason is None and payload is not None
    claude._launch_configured_claude(
        {"workspace": url, "profile": "test"},
        [],
        options=LaunchOptions(claude_gateway_catalog=catalog),
    )
    assert [request[0] for request in requests] == ["/ai-gateway/anthropic/v1/models", "/unrelated"]
    assert _cached_models(launch_setup) == pages["first"]["data"][:3]


def test_catalog_identity_uses_headers_sent_before_response(gateway, launch_setup, monkeypatch):
    url, requests, pages = gateway
    monkeypatch.setenv("UG_HEADERS", "X-Custom: before")
    pages["on_request"] = lambda: monkeypatch.setenv("UG_HEADERS", "X-Custom: after\nX-New: added")
    catalog = databricks.list_anthropic_model_catalog(url, "token")
    pages["first"]["data"][0]["extra"] = {"updated": True}
    claude._launch_configured_claude(
        {"workspace": url, "profile": "test"},
        [],
        options=LaunchOptions(claude_gateway_catalog=catalog),
    )
    assert len(requests) == 2
    before, after = ({name.lower(): value for name, value in req[2].items()} for req in requests)
    assert before["x-custom"] == "before"
    assert "x-new" not in before
    assert after["x-custom"] == "after"
    assert after["x-new"] == "added"
    assert _cached_models(launch_setup) == pages["first"]["data"][:3]


def test_catalog_header_precedence_matches_sent_request(gateway, monkeypatch):
    url, requests, pages = gateway
    workspace.activate(url, "111")
    monkeypatch.setenv(
        "UG_HEADERS",
        "authorization: ignored\naccept: text/plain\nX-databricks-org-id: ignored\n"
        "x-custom: value\nDatabricks-Model-Provider-Service: ignored",
    )
    catalog = databricks.list_anthropic_model_catalog(url, "token", provider="main.models.mps")
    assert databricks.fetch_anthropic_gateway_models(
        url,
        "token",
        headers={MODEL_PROVIDER_SERVICE_HEADER: "main.models.mps"},
        catalog=catalog,
    ) == (pages["first"]["data"][:3], None)
    assert len(requests) == 1
    headers = {name.lower(): value for name, value in requests[0][2].items()}
    assert headers["authorization"] == "Bearer token"
    assert headers["accept"] == "application/json"
    assert headers["x-databricks-org-id"] == "111"
    assert headers["x-databricks-workspace-id"] == "111"
    assert headers["x-custom"] == "value"
    assert headers[MODEL_PROVIDER_SERVICE_HEADER.lower()] == "main.models.mps"


@pytest.mark.parametrize("changed", ["profile", "workspace_id"])
def test_changed_launch_identity_refetches_picker(gateway, launch_setup, changed):
    url, requests, pages = gateway
    state = {"workspace": url, "profile": "old", "workspace_id": "111"}
    workspace.activate(url, "111")
    spec = cli._SpeculativePickerCatalog.start(state, "old")
    spec.future.result()
    state = dict(state)
    if changed == "profile":
        state["profile"] = "new"
    else:
        state["workspace_id"] = "222"
        workspace.activate(url, "222")
    catalog = cli._picker_catalog(spec, state, state["profile"], {})
    claude._launch_configured_claude(
        state, [], options=LaunchOptions(claude_gateway_catalog=catalog)
    )
    assert len(requests) == 2
    assert _cached_models(launch_setup) == pages["first"]["data"][:3]
