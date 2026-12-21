"""Offline native Codex relay and hook protocol coverage."""

from __future__ import annotations

import io
import json

import httpx
import pytest
from typer.testing import CliRunner

from tests.test_gateway_proxy import _relay_handler
from ucode import cli, config_io, workspace
from ucode.smart_routing import codex_relay_receipts as receipts
from ucode.smart_routing import native_codex
from ucode.smart_routing.routing import RoutingDecision
from ucode.workspace import selector_headers

HOST = "https://example.cloud.databricks.com"
WS = "551"
MODEL = "catalog.schema.exact-service"
ARGS = {"message": "Summarize the deployment notes", "task_name": "notes", "fork_turns": "none"}


@pytest.fixture
def configured(tmp_path, monkeypatch):
    cfg = tmp_path / "codex"
    cfg.mkdir()
    app = tmp_path / "ug"
    app.mkdir()
    monkeypatch.setattr(config_io, "APP_DIR", app)
    monkeypatch.setattr(native_codex.codex, "CODEX_CONFIG_PATH", cfg / "ucode.config.toml")
    monkeypatch.setattr(native_codex.codex, "CODEX_MODEL_CATALOG_PATH", app / "catalog.json")
    monkeypatch.setenv("CODEX_HOME", str(cfg))
    state = {"workspace": HOST, "workspace_id": WS}
    monkeypatch.setattr(native_codex, "load_state", lambda: state)
    monkeypatch.setattr(native_codex, "workspace_id_args", lambda host: ["--workspace-id", WS])
    monkeypatch.setattr(native_codex, "ug_binary", lambda: "ug")
    listener = native_codex.codex._relay_listener(HOST, WS, model_service=True)
    monkeypatch.setattr(native_codex.background_service, "listener", lambda _: listener)
    monkeypatch.setattr(native_codex.background_service, "ensure_running", lambda _: "ours")
    path = native_codex.codex.desktop_relay_catalog_path()
    path.write_text(json.dumps({"models": [{"slug": MODEL}]}))
    (cfg / "config.toml").write_text(
        f'model_provider="DatabricksRelay"\nmodel_catalog_json={json.dumps(str(path))}\n'
    )
    (cfg / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [{"hooks": [{"type": "command", "command": "some-other-hook"}]}]
                }
            }
        )
    )
    native_codex.set_enabled(True)
    return cfg


def _response(*, host=HOST, selector=WS, encoding="identity", **changes):
    meta = {"session_id": "thread", "thread_id": "thread", "turn_id": "turn"} | changes
    req = httpx.Request(
        "POST",
        host + "/ai-gateway/codex/v1/responses",
        headers={**selector_headers(selector), "x-codex-turn-metadata": json.dumps(meta)},
    )
    return httpx.Response(
        200,
        request=req,
        headers={"content-type": "text/event-stream", "content-encoding": encoding},
    )


def _event(args=ARGS, **changes):
    item = {
        "type": "function_call",
        "encrypted_function_args": [],
        "name": "spawn_agent",
        "namespace": "collaboration",
        "call_id": "call",
        "arguments": json.dumps(args),
    } | changes
    return (
        b"data: "
        + json.dumps({"type": "response.output_item.done", "item": item}).encode()
        + b"\r\n\r\n"
    )


def _hook(**changes):
    return {
        "session_id": "thread",
        "turn_id": "turn",
        "tool_use_id": "call",
        "tool_name": "collaborationspawn_agent",
        "hook_event_name": "PreToolUse",
        "tool_input": ARGS,
    } | changes


@pytest.mark.parametrize("auth", ["oauth", "pat", "denied", "disabled"])
def test_native_hook_selects_once_after_matching_upstream_response(configured, monkeypatch, auth):
    requests = []

    def select(host, token, task, models, **kwargs):
        assert token == ("synthetic-pat" if auth == "pat" else "synthetic")
        assert 0 < kwargs["timeout"] <= 10
        requests.append((host, task, models))
        return RoutingDecision(MODEL), None

    monkeypatch.setattr(native_codex, "launch_token", lambda *_args, **_kwargs: "synthetic")
    monkeypatch.setattr(workspace, "_pinned", False)
    monkeypatch.setattr(cli, "pin", lambda *_: None)
    monkeypatch.setattr(native_codex, "pin", lambda *_: None)
    monkeypatch.setattr(
        native_codex.codex_routing,
        "validate_codex_model_list",
        lambda *_args, **_kwargs: {"routing_disabled": False},
    )
    monkeypatch.setattr(native_codex.codex_routing, "request_routing_decision", select)
    hook_file = json.loads((configured / "hooks.json").read_text())
    assert "--workspace-id 551" in hook_file["hooks"]["PreToolUse"][-1]["hooks"][0]["command"]
    event = _event()

    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            for start in range(0, len(event), 7):
                yield event[start : start + 7]

    upstream = _response()
    upstream = httpx.Response(
        200, request=upstream.request, headers=upstream.headers, stream=Stream()
    )
    output = io.BytesIO()
    handler = _relay_handler(output)
    handler.response_observer = native_codex.response_observer
    handler._relay_response(upstream)
    assert output.getvalue().split(b"\r\n\r\n", 1)[1] == event
    for override in (
        {"session_id": "other"},
        {"turn_id": "other"},
        {"tool_use_id": "other"},
        {"tool_input": dict(ARGS, message="different task")},
    ):
        assert native_codex.route(_hook(**override), HOST, WS) is None
    assert requests == []
    if auth == "pat":
        native_codex.load_state().update(use_pat=True, profile="saved")
        monkeypatch.setattr(
            "ucode.databricks.resolve_pat_token",
            lambda profile: "synthetic-pat" if profile == "saved" else None,
        )
    elif auth == "denied":
        monkeypatch.setattr(native_codex, "launch_token", lambda *a, **kw: None)
    elif auth == "disabled":
        native_codex.set_enabled(False)
    runner = CliRunner()
    result = runner.invoke(
        cli.app,
        [native_codex.HOOK, "--host", HOST, "--workspace-id", WS],
        input=json.dumps(_hook()),
    )
    assert result.exit_code == 0, result.output
    if auth in ("denied", "disabled"):
        assert not result.output.strip() and not requests
        return
    assert json.loads(result.output)["hookSpecificOutput"]["updatedInput"] == {
        **ARGS,
        "model": MODEL,
    }
    assert requests == [(HOST, ARGS["message"], [MODEL])]
    observe = native_codex.response_observer(_response())
    assert observe
    observe(event)
    assert native_codex.route(_hook(), HOST, WS) is None
    native_codex.set_enabled(False)
    hooks_file = (configured / "hooks.json").read_text()
    assert "some-other-hook" in hooks_file and native_codex.HOOK not in hooks_file
    assert native_codex.response_observer(_response()) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"host": "https://other.invalid"},
        {"selector": "222"},
        {"encoding": "gzip"},
        {"thread_id": "child"},
    ],
)
def test_wrong_destination_or_stream_produces_no_evidence(configured, changes):
    assert native_codex.response_observer(_response(**changes)) is None


@pytest.mark.parametrize(
    "event",
    [
        _event(namespace="some-mcp"),
        _event(encrypted_function_args=["message"]),
        _event().replace(b'"encrypted_function_args": [], ', b""),
        _event().replace(b"\r\n\r\n", b"\r\ndata: extra\r\n\r\n"),
        _event(dict(ARGS, message={"encrypted": "opaque"})),
        _event(dict(ARGS, model="explicit")),
        _event(dict(ARGS, agent_type="explicit")),
        _event(type="custom_tool_call"),
        _event(call_id="nested-outer-call"),
        _event(padding="x" * 150000),
    ],
    # Pytest also puts the node ID into PYTEST_CURRENT_TEST, limited to 32K on Windows.
    ids=[
        "foreign-namespace",
        "encrypted-fields",
        "missing-encryption-metadata",
        "multiline-stream",
        "opaque-message",
        "explicit-model",
        "explicit-role",
        "custom-tool",
        "wrong-call",
        "oversize-frame",
    ],
)
def test_unverified_spawns_keep_native_selection(configured, event):
    observe = native_codex.response_observer(_response())
    assert observe
    observe(event)
    assert not receipts.consume(native_codex.preference(), _hook())


def test_disable_and_reenable_invalidate_inflight_evidence(configured):
    observe = native_codex.response_observer(_response())
    assert observe
    native_codex.set_enabled(False)
    native_codex.set_enabled(True)
    observe(_event())
    assert not receipts.consume(native_codex.preference(), _hook())


def test_expired_evidence_cannot_route(configured, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(receipts.time, "time", lambda: now[0])
    observe = native_codex.response_observer(_response())
    assert observe
    observe(_event())
    now[0] += 61
    assert not receipts.consume(native_codex.preference(), _hook())


def test_enable_refuses_missing_relay_without_changing_provider(configured, monkeypatch):
    native_codex.set_enabled(False)
    source = (configured / "config.toml").read_bytes()
    monkeypatch.setattr(native_codex.background_service, "listener", lambda _: None)
    with pytest.raises(ValueError, match="existing Codex app relay"):
        native_codex.set_enabled(True)
    assert (configured / "config.toml").read_bytes() == source
    assert not native_codex.preference()


def test_configure_targets_share_preference_and_keep_global_settings_untouched(
    configured, monkeypatch
):
    from ucode.smart_routing import controls

    native_codex.set_enabled(False)
    runner = CliRunner()
    for args in (
        ["configure", "smart-router", "enable", "codex-desktop", "--user"],
        ["smart-router", "disable", "codex"],
        ["configure", "smart-router", "enable", "codex,codex-desktop"],
    ):
        result = runner.invoke(cli.app, args)
        assert result.exit_code == 0, result.output
        assert bool(native_codex.preference()) == ("enable" in args)
    before = (configured / "hooks.json").read_bytes()
    result = runner.invoke(cli.app, ["configure", "smart-router", "disable", "codex", "--global"])
    assert result.exit_code != 0
    assert before == (configured / "hooks.json").read_bytes()
    seen = []

    def choose(prompt, *, selected, supported):
        seen.append((selected, supported))
        return []

    monkeypatch.setattr(controls, "_select", choose)
    monkeypatch.setattr(controls, "_enabled", lambda: {"codex"})
    result = runner.invoke(cli.app, ["configure", "smart-router"])
    assert result.exit_code == 0, result.output
    assert seen and "codex" in seen[0][0] and "codex" in seen[0][1]
    assert not native_codex.preference()


def test_legacy_direct_spawn_accepts_v1_plaintext_without_v2_metadata(configured):
    observe = native_codex.response_observer(_response())
    assert observe
    observe(_event(namespace="multi_agent_v1").replace(b'"encrypted_function_args": [], ', b""))
    assert not receipts.consume(native_codex.preference(), _hook())
    assert receipts.consume(native_codex.preference(), _hook(tool_name="spawn_agent"))


def test_incomplete_record_does_not_prevent_revert(configured):
    config_io.atomic_write_json(
        config_io.APP_DIR / "native-codex-routing.json", {"generation": "old"}
    )
    native_codex.set_enabled(False)
    assert not native_codex.preference()
