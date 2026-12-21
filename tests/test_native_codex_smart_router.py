"""Offline native Codex relay and hook protocol coverage."""

from __future__ import annotations

import io
import json
from pathlib import Path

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
    monkeypatch.setattr(controls, "_installed", lambda: {"codex"})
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


@pytest.fixture
def direct(configured, monkeypatch):
    from ucode import managed_files, skills
    from ucode.smart_routing import codex_direct, session_env

    native_codex.set_enabled(False)
    monkeypatch.setattr(skills, "_skills_source", lambda: Path(__file__).parents[1] / "skills")
    monkeypatch.delenv(session_env.SESSION_ENV_VAR, raising=False)
    monkeypatch.setattr(codex_direct, "load_managed_state", lambda _: None)
    monkeypatch.setattr(native_codex, "pin", lambda *_: None)
    monkeypatch.setattr(native_codex.background_service, "listener", lambda _: None)
    monkeypatch.setattr(
        native_codex.background_service, "ensure_running", lambda _: pytest.fail("Unexpected relay")
    )
    monkeypatch.setattr(
        native_codex, "launch_token", lambda *_a, **_kw: pytest.fail("Unexpected auth")
    )
    state = native_codex.load_state()
    state["profile"] = "synthetic"
    path = native_codex.codex.CODEX_MODEL_CATALOG_PATH
    path.write_text(
        json.dumps({"models": [{"slug": MODEL}, {"slug": "unlisted", "visibility": "hide"}]})
    )
    (configured / "config.toml").write_text(
        f"model_catalog_json={json.dumps(str(path))}\n"
        'model_provider="Databricks"\n'
        '[model_providers.Databricks]\nname="Databricks Unity Gateway"\n'
        f'base_url="{HOST}/ai-gateway/codex/v1"\nwire_api="responses"\n'
        "[model_providers.Databricks.http_headers]\n"
        + "".join(f'{name}="{value}"\n' for name, value in selector_headers(WS).items())
    )
    monkeypatch.setattr(
        managed_files, "CODEX_SYSTEM_REQUIREMENTS_PATH", configured / "requirements.toml"
    )
    return configured


def _transcript(
    home, *, provider="Databricks", turn="turn", current="Databricks", old=False, **changes
):
    from datetime import UTC, datetime

    stamp = (datetime(2000, 1, 1, tzinfo=UTC) if old else datetime.now(UTC)).isoformat()
    item = json.loads(_event(**changes)[6:])["item"]
    rows = [
        {
            "type": "session_meta",
            "payload": {
                "model_provider": provider,
                "id": "thread",
                "timestamp": stamp,
                "cli_version": "0.179.0",
            },
        },
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": turn}},
        {
            "type": "event_msg",
            "payload": {
                "type": "thread_settings_applied",
                "thread_settings": {"model_provider_id": current},
            },
        },
        {"type": "response_item", "payload": item, "timestamp": stamp},
    ]
    path = home / "sessions" / "rollout-2026-thread.jsonl"
    path.parent.mkdir(exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return _hook(transcript_path=str(path))


@pytest.mark.parametrize("scope", [[], ["--user"], ["--global"]])
def test_direct_codex_native_configuration(direct, scope, monkeypatch):
    from ucode import state

    monkeypatch.setattr(state, "load_state", native_codex.load_state)
    config = direct / "config.toml"
    before = config.read_bytes()
    cli_runner = CliRunner()
    result = cli_runner.invoke(cli.app, ["configure", "smart-router", "enable", "codex", *scope])
    assert config.read_bytes() == before
    if scope == ["--global"]:
        assert result.exit_code != 0
        assert not native_codex.preference()
        assert native_codex.HOOK not in (direct / "hooks.json").read_text()
        return
    assert result.exit_code == 0, result.output
    assert HOST in result.output and WS in result.output
    skill = direct / "skills/smart-router/SKILL.md"
    assert "ug configure smart-router" in skill.read_text()
    assert native_codex.HOOK in (direct / "hooks.json").read_text()
    assert native_codex.response_observer(_response()) is None
    status = cli_runner.invoke(cli.app, ["configure", "smart-router", "status"])
    assert status.exit_code == 0 and HOST in status.output
    outcome = cli_runner.invoke(
        cli.app, ["configure", "smart-router", "disable", "codex-desktop", *scope]
    )
    assert outcome.exit_code == 0
    assert not skill.exists()
    assert config.read_bytes() == before
    assert "some-other-hook" in (direct / "hooks.json").read_text()
    assert native_codex.HOOK not in (direct / "hooks.json").read_text()


@pytest.mark.parametrize("kind", ["user", "system", "legacy", "requirements", "bundled"])
def test_direct_codex_routes_once_with_saved_provider(direct, kind, monkeypatch):
    config = direct / "config.toml"
    doc = config.read_text()
    ref, provider = doc.split("\n", 1)
    selected = MODEL
    expected = MODEL
    if kind == "bundled":
        selected = "system.ai.gpt-5-5"
        expected = "gpt-5.5"
        native_codex.load_state()["codex_models"] = [selected]
        config.write_text(provider)
    elif kind != "user":
        config.write_text(ref + "\n")
        machine = direct / (kind + ".toml")
        machine.write_text(provider)
        if kind in ("system", "legacy"):
            monkeypatch.setattr(
                native_codex.codex,
                "codex_system_config_path" if kind == "system" else "codex_managed_config_path",
                lambda: machine,
            )
    native_codex.set_enabled(True)
    captured = []

    def select(host, token, message, models, **kwargs):
        captured.append((host, message, models))
        return RoutingDecision(selected), None

    monkeypatch.setattr(native_codex, "launch_token", lambda *_a, **_kw: "synthetic")
    monkeypatch.setattr(
        native_codex.codex_routing,
        "validate_codex_model_list",
        lambda *_a, **_kw: {"routing_disabled": False},
    )
    monkeypatch.setattr(native_codex.codex_routing, "request_routing_decision", select)
    payload = _transcript(direct)
    result = native_codex.route(payload, HOST, WS)
    assert result["hookSpecificOutput"]["updatedInput"] == {**ARGS, "model": expected}
    assert native_codex.route(payload, HOST, WS) is None
    assert captured == [(HOST, ARGS["message"], [selected])]


@pytest.mark.parametrize(
    "override",
    [
        {"provider": "openai"},
        {"current": "openai"},
        {"turn": "other"},
        {"call_id": "other"},
        {"encrypted_function_args": ["message"]},
        {"arguments": json.dumps(dict(ARGS, message="unrelated"))},
    ],
)
def test_direct_codex_rejects_unrelated_or_encrypted_calls(direct, override):
    native_codex.set_enabled(True)
    assert native_codex.route(_transcript(direct, **override), HOST, WS) is None


@pytest.mark.parametrize(
    "scenario",
    [
        "url",
        "selector",
        "policy",
        "other_workspace",
        "old_session",
        "launcher",
        "explicit",
        "role",
        "nested",
        "review",
        "bad_transcript",
        "earlier_provider",
        "catalog",
    ],
)
def test_direct_codex_skips_unverified_tasks_before_auth(direct, scenario, monkeypatch):
    from ucode.smart_routing import session_env

    old = _transcript(direct, old=True)
    native_codex.set_enabled(True)
    config = direct / "config.toml"
    if scenario == "old_session":
        assert native_codex.route(old, HOST, WS) is None
        return
    payload = _transcript(direct)
    if scenario == "url":
        config.write_text(config.read_text().replace(HOST, "https://another.invalid"))
    elif scenario == "selector":
        config.write_text(config.read_text().replace(f'"{WS}"', '"999"'))
    elif scenario == "policy":
        (direct / "requirements.toml").write_text("allow_managed_hooks_only=true")
    elif scenario == "other_workspace":
        native_codex.load_state()["workspace_id"] = "999"
    elif scenario == "launcher":
        monkeypatch.setenv(session_env.SESSION_ENV_VAR, "another-session")
    elif scenario == "explicit":
        args = dict(ARGS, model=MODEL)
        payload = _transcript(direct, args=args)
        payload["tool_input"] = args
    elif scenario == "role":
        args = dict(ARGS, agent_type="reviewer")
        payload = _transcript(direct, args=args)
        payload["tool_input"] = args
    elif scenario == "nested":
        payload["parent_tool_use_id"] = "outer"
    elif scenario == "review":
        payload["review_only"] = True
    elif scenario == "earlier_provider":
        path = Path(payload["transcript_path"])
        rows = path.read_text().splitlines()
        rows.insert(1, rows.pop(2).replace("Databricks", "other"))
        path.write_text("\n".join(rows))
    elif scenario == "bad_transcript":
        payload["transcript_path"] = None
    elif scenario == "catalog":
        native_codex.codex.CODEX_MODEL_CATALOG_PATH.write_text("{}")
    assert native_codex.route(payload, HOST, WS) is None


@pytest.mark.parametrize("existing", [True, False])
def test_direct_codex_preserves_personal_and_edited_skills(direct, existing):
    skill = direct / "skills/smart-router/SKILL.md"
    if existing:
        skill.parent.mkdir(parents=True)
        skill.write_text("personal")
    native_codex.set_enabled(True)
    if not existing:
        skill.write_text("personal")
    native_codex.set_enabled(True)
    native_codex.set_enabled(False)
    assert skill.read_text() == "personal"


def _control(prompt, **extra):
    return native_codex.route(
        {"hook_event_name": "UserPromptSubmit", "session_id": "thread", "prompt": prompt, **extra},
        HOST,
        WS,
    )


def test_native_codex_session_prompt_commands_and_isolation(direct, monkeypatch):
    native_codex.set_enabled(True, default_enabled=False)
    hooks = json.loads((direct / "hooks.json").read_text())["hooks"]
    command = hooks["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert native_codex.HOOK in command and "--workspace-id 551" in command
    assert native_codex.route(_transcript(direct), HOST, WS) is None
    for text in (
        "Please use $smart-router on",
        "$smart-router on later",
        "`$smart-router on`",
        "[$smart-router](/unrelated) on",
    ):
        assert _control(text) is None
    assert _control("$smart-router on", agent_id="worker") is None
    assert "off" in _control("$smart-router status")["hookSpecificOutput"]["additionalContext"]
    skill = direct / "skills/smart-router/SKILL.md"
    assert (
        "on" in _control(f"[$smart-router]({skill}) on")["hookSpecificOutput"]["additionalContext"]
    )
    assert (
        "off"
        in _control("$smart-router status", session_id="elsewhere")["hookSpecificOutput"][
            "additionalContext"
        ]
    )
    assert "is on" in _control("$smart-router status")["hookSpecificOutput"]["additionalContext"]
    assert "off" in _control("$smart-router off")["hookSpecificOutput"]["additionalContext"]
    assert native_codex.route(_transcript(direct), HOST, WS) is None
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", "launcher")
    assert _control("$smart-router on") is None
    monkeypatch.delenv("UCODE_SESSION_ENV_FILE")
    assert "off" in _control("$smart-router status")["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("during", ["validation", "selection", "never"])
def test_native_codex_checks_session_while_routing(direct, monkeypatch, during):
    native_codex.set_enabled(True, default_enabled=False)
    assert _control("$smart-router on")
    monkeypatch.setattr(native_codex, "launch_token", lambda *_a, **_kw: "synthetic")

    def validate(*_a, **_kw):
        if during == "validation":
            _control("$smart-router off")
        return {"routing_disabled": False}

    def select(*_a, **_kw):
        assert during != "validation"
        if during == "selection":
            _control("$smart-router off")
        return RoutingDecision(MODEL), None

    monkeypatch.setattr(native_codex.codex_routing, "validate_codex_model_list", validate)
    monkeypatch.setattr(native_codex.codex_routing, "request_routing_decision", select)
    result = native_codex.route(_transcript(direct), HOST, WS)
    if during == "never":
        assert result["hookSpecificOutput"]["updatedInput"]["model"] == MODEL
    else:
        assert result is None


def test_relay_session_off_skips_authentication_and_reinstall_resets_session(
    configured, monkeypatch
):
    monkeypatch.setattr(
        native_codex, "launch_token", lambda *a, **kw: pytest.fail("auth while off")
    )
    assert (configured / "skills/smart-router/SKILL.md").is_file()
    assert _control("$smart-router off")
    native_codex.response_observer(_response())(_event())
    assert native_codex.route(_hook(), HOST, WS) is None
    assert "is off" in _control("$smart-router status")["hookSpecificOutput"]["additionalContext"]
    native_codex.set_enabled(False)
    assert not (configured / "skills/smart-router/SKILL.md").exists()
    native_codex.set_enabled(True)
    assert "is on" in _control("$smart-router status")["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize(
    "scope,policy",
    [(["--global"], None)]
    + [(scope, policy) for scope in ([], ["--user"]) for policy in (None, "claude", "codex")],
)
def test_codex_install_honors_agent_policy_and_removal(direct, scope, policy, monkeypatch):
    from ucode import managed_config, state

    monkeypatch.setattr(state, "load_state", native_codex.load_state)
    monkeypatch.setattr(
        managed_config,
        "load_managed_state",
        lambda key: (
            {
                "enabled_agents": {
                    policy: {"smart_routing_enabled": key == workspace.workspace_key(HOST, WS)}
                }
            }
            if policy
            else None
        ),
    )
    runner = CliRunner()
    result = runner.invoke(
        cli.app, ["configure", "smart-router", "install", "codex-desktop,codex", *scope]
    )
    if scope == ["--global"]:
        assert result.exit_code != 0
        assert native_codex.HOOK not in (direct / "hooks.json").read_text()
        return
    assert result.exit_code == 0, result.output
    expected = "on" if policy == "codex" else "off"
    assert (
        f"is {expected}"
        in _control("$smart-router status")["hookSpecificOutput"]["additionalContext"]
    )
    assert "is on" in _control("$smart-router on")["hookSpecificOutput"]["additionalContext"]
    assert "is off" in _control("$smart-router off")["hookSpecificOutput"]["additionalContext"]
    assert (
        f"is {expected}"
        in _control("$smart-router status", session_id="new")["hookSpecificOutput"][
            "additionalContext"
        ]
    )
    result = runner.invoke(cli.app, ["configure", "smart-router", "uninstall", "codex", *scope])
    assert result.exit_code == 0, result.output
    assert native_codex.HOOK not in (direct / "hooks.json").read_text()
    assert not (direct / "skills/smart-router/SKILL.md").exists()


def test_install_all_refresh_keeps_codex_chat_and_deduplicates_hooks(direct, monkeypatch):
    from ucode import state

    native_codex.load_state()["available_tools"] = ["codex"]
    monkeypatch.setattr(state, "load_state", native_codex.load_state)
    runner = CliRunner()
    command = ["configure", "smart-router", "install", "--all"]
    result = runner.invoke(cli.app, command)
    assert result.exit_code == 0, result.output
    assert "is off" in _control("$smart-router status")["hookSpecificOutput"]["additionalContext"]
    assert _control("$smart-router on")
    payload = _transcript(direct)
    hooks = (direct / "hooks.json").read_bytes()
    repeat = runner.invoke(cli.app, command)
    assert repeat.exit_code == 0, repeat.output
    assert hooks == (direct / "hooks.json").read_bytes()
    assert "is on" in _control("$smart-router status")["hookSpecificOutput"]["additionalContext"]
    monkeypatch.setattr(native_codex, "launch_token", lambda *a, **kw: "synthetic")
    monkeypatch.setattr(
        native_codex.codex_routing,
        "validate_codex_model_list",
        lambda *a, **kw: {"routing_disabled": False},
    )
    monkeypatch.setattr(
        native_codex.codex_routing,
        "request_routing_decision",
        lambda *a, **kw: (RoutingDecision(MODEL), None),
    )
    result = native_codex.route(payload, HOST, WS)
    assert result["hookSpecificOutput"]["updatedInput"]["model"] == MODEL


def test_incomplete_record_does_not_prevent_revert(configured):
    config_io.atomic_write_json(
        config_io.APP_DIR / "native-codex-routing.json", {"generation": "old"}
    )
    native_codex.set_enabled(False)
    assert not native_codex.preference()


def test_interrupted_skill_install_remains_removable(direct, monkeypatch):
    write = config_io.atomic_write_text

    def interrupt(path, text):
        write(path, text)
        if path.name == "SKILL.md":
            raise OSError("interrupted skill install")

    with monkeypatch.context() as patch:
        patch.setattr(config_io, "atomic_write_text", interrupt)
        with pytest.raises(OSError, match="interrupted skill"):
            native_codex.set_enabled(True)
    skill = direct / "skills/smart-router/SKILL.md"
    assert skill.exists()
    native_codex.set_enabled(False)
    assert not skill.exists()


def test_ordinary_prompt_exits_before_cli_or_router_import(tmp_path):
    import os
    import subprocess
    import sys

    program = (
        "import sys; from ucode.entrypoint import main; "
        "sys.argv = ['ug', 'codex-native-router-hook', '--prompt-only', '--host', 'https://example.test']; "
        "main(); assert 'ucode.cli' not in sys.modules and 'ucode.smart_routing.native_codex' not in sys.modules"
    )
    result = subprocess.run(
        [sys.executable, "-c", program],
        input=json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "ordinary"}),
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")},
        check=True,
    )
    assert result.stdout == ""


def test_direct_static_wildcards_use_only_saved_expansions(direct):
    from ucode.state import set_managed_model_source_expansions

    state = native_codex.load_state()
    state["codex_static_models"] = ["system.ai.*"]
    assert not native_codex.direct_available(state)
    set_managed_model_source_expansions(state, "codex", {"system.ai.*": [MODEL]})
    assert native_codex.direct_available(state)


@pytest.mark.parametrize("mode", ["enabled", "disabled", "failed"])
def test_direct_hook_cli_delivery(direct, monkeypatch, mode):
    monkeypatch.setattr(cli, "pin", lambda *_: None)
    monkeypatch.setattr(native_codex, "launch_token", lambda *a, **kw: "synthetic")
    monkeypatch.setattr(
        native_codex.codex_routing,
        "validate_codex_model_list",
        lambda *a, **kw: {"routing_disabled": False},
    )
    monkeypatch.setattr(
        native_codex.codex_routing,
        "request_routing_decision",
        lambda *a, **kw: (
            (None, "unavailable") if mode == "failed" else (RoutingDecision(MODEL), None)
        ),
    )
    native_codex.set_enabled(True)
    if mode == "disabled":
        native_codex.set_enabled(False)
    reply = CliRunner().invoke(
        cli.app,
        [native_codex.HOOK, "--host", HOST, "--workspace-id", WS],
        input=json.dumps(_transcript(direct)),
    )
    assert reply.exit_code == 0
    if mode == "enabled":
        assert json.loads(reply.output)["hookSpecificOutput"]["updatedInput"]["model"] == MODEL
    else:
        assert not reply.output.strip()
