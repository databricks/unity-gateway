"""Published Codex hook admission and per-launch routing behavior."""

import io
import json
import os

import pytest
import tomlkit

from ucode import cli
from ucode.constants import ENABLE_SUBAGENT_ROUTING_ENV_VAR
from ucode.custom_oauth import DEFAULT_CLI_SCOPES, create_custom_oauth_config
from ucode.smart_routing import codex_admin, session_env, v2

WS = "https://example.databricks.com"
PYTHON = "/opt/ug/bin/python"
CLI = "/usr/bin/databricks"
SDK_OAUTH = create_custom_oauth_config("app", DEFAULT_CLI_SCOPES)


def test_managed_policy_detection_and_foreign_hook(tmp_path, monkeypatch):
    path = tmp_path / "requirements.toml"
    monkeypatch.setattr(codex_admin, "policy_path", lambda: path)
    monkeypatch.setattr(codex_admin, "_protected", lambda _path: None)
    monkeypatch.setattr(codex_admin, "_protected_runtime", lambda _path, **_kw: None)
    monkeypatch.setattr(codex_admin, "_protected_cli", lambda _path: None)
    monkeypatch.setattr(codex_admin, "_runtime", lambda: (PYTHON, CLI))
    assert not codex_admin.available()
    hooks = codex_admin.hook_groups(PYTHON, CLI)
    foreign = {"hooks": [{"type": "command", "command": "/admin/check"}]}
    hooks["PreToolUse"].insert(0, foreign)
    path.write_text(tomlkit.dumps({"hooks": hooks}))
    assert codex_admin.available()
    monkeypatch.setattr(codex_admin, "_runtime", lambda: ("/unsafe/python", CLI))
    with pytest.raises(RuntimeError, match="protected shared UG installation"):
        codex_admin.available()
    monkeypatch.setattr(codex_admin, "_runtime", lambda: (PYTHON, CLI))
    hooks["PreToolUse"].pop()
    path.write_text(tomlkit.dumps({"hooks": hooks}))
    with pytest.raises(RuntimeError, match="Invalid managed"):
        codex_admin.available()


def test_managed_hooks_are_not_added_twice(monkeypatch):
    monkeypatch.setattr(codex_admin, "_runtime", lambda: (PYTHON, CLI))
    requirements = {"hooks": codex_admin.hook_groups(PYTHON, CLI)}
    codex_admin.add_hooks(requirements)
    assert requirements["hooks"] == codex_admin.hook_groups(PYTHON, CLI)


def test_managed_session_end_hook_matches_orchestrator_timeout():
    hook = codex_admin.hook_groups(PYTHON, CLI)["SessionEnd"][0]["hooks"][0]
    assert hook["timeout"] == 5


def test_hook_runtime_rejects_unprotected_file(tmp_path):
    unsafe = tmp_path / "python"
    unsafe.write_text("unsafe")
    with pytest.raises(RuntimeError, match="root-owned|writable|administrator|Program Files"):
        codex_admin._protected_runtime(unsafe)


@pytest.mark.parametrize(
    ("tree", "owner", "expected"),
    [
        ({10: (20, "sh"), 20: (30, "codex"), 30: (1, "ug")}, 30, True),
        ({10: (20, "sh"), 20: (30, "codex"), 30: (40, "node"), 40: (1, "ug")}, 40, True),
        ({10: (20, "sh"), 20: (40, "codex"), 40: (1, "shell")}, 30, False),
        ({10: (20, "sh"), 20: (40, "other"), 40: (1, "ug")}, 30, False),
    ],
)
def test_hook_requires_bound_codex_ancestry(monkeypatch, tree, owner, expected):
    monkeypatch.setattr(codex_admin.os, "getppid", lambda: 10)
    monkeypatch.setattr(codex_admin, "_parent", tree.__getitem__)
    assert codex_admin._owns_hook(owner) is expected


def test_launch_data_is_bounded_and_contains_no_executable(monkeypatch):
    monkeypatch.setattr(codex_admin.os, "getpid", lambda: 42)
    value = json.loads(
        codex_admin.launch_data(
            {"workspace": WS, "profile": "p"}, ["model"], prompt_route_launch=True
        )
    )
    assert value["pid"] == 42
    assert value["models"] == ["model"]
    assert set(value) == {
        "protocol",
        "pid",
        "host",
        "profile",
        "use_pat",
        "provider",
        "model_location",
        "models",
        "prompt_route_launch",
    }
    with pytest.raises(ValueError):
        codex_admin.launch_data(
            {"workspace": "https://user:password@host"}, [], prompt_route_launch=False
        )


def test_launch_env_and_toggle_remain_scoped(tmp_path, monkeypatch):
    monkeypatch.delenv(codex_admin.LAUNCH_ENV, raising=False)
    env = {}
    controls = session_env.start_session(env, directory=tmp_path)
    data = codex_admin.launch_data({"workspace": WS}, ["model"], prompt_route_launch=False)
    with v2.managed_codex_launch_env(data):
        assert os.environ[codex_admin.LAUNCH_ENV] == data
        session_env.set_session_environment({ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0"}, env=env)
        assert os.environ[codex_admin.LAUNCH_ENV] == data
        session_env.set_session_environment({}, env=env)
        assert json.loads(controls.read_text()) == {}
    assert codex_admin.LAUNCH_ENV not in os.environ


def test_dispatch_uses_fixed_cli_and_launch_data(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_admin, "_owns_hook", lambda _pid: True)
    monkeypatch.setattr(codex_admin, "_protected_cli", lambda _path: None)
    monkeypatch.setattr(codex_admin, "_protected_runtime", lambda _path, **_kw: None)
    monkeypatch.setattr(codex_admin.sys, "argv", ["codex_admin", "route-subagent", CLI])
    monkeypatch.setattr(codex_admin.os, "getpid", lambda: 42)
    monkeypatch.setenv(
        codex_admin.LAUNCH_ENV,
        codex_admin.launch_data(
            {"workspace": WS, "profile": "p"}, ["model"], prompt_route_launch=False
        ),
    )
    controls = session_env.start_session(directory=tmp_path)
    assert controls.exists()
    calls = []
    monkeypatch.setattr(
        cli, "codex_router_hook_cmd", lambda event, **kwargs: calls.append((event, kwargs))
    )
    from ucode import databricks, tls

    monkeypatch.setattr(tls, "apply", lambda: None)
    monkeypatch.setattr(databricks, "_read_databricks_cli_version", lambda _path: (1, 0, 0))
    monkeypatch.setattr(databricks, "_DISCOVERED_DATABRICKS_CLIS_ORDERED", None)
    for key in (
        "PATH",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONUSERBASE",
        "DATABRICKS_BEARER_COMMAND",
        "PYTHONNOUSERSITE",
    ):
        monkeypatch.setenv(key, os.environ.get(key, ""))
    codex_admin.main()
    assert calls[0][0] == "route-subagent"
    assert calls[0][1]["host"] == WS
    assert calls[0][1]["model"] == ["model"]
    assert databricks.databricks_cli_path() == str(codex_admin.Path(CLI))


@pytest.mark.parametrize(
    ("controls_text", "owns_session"),
    [(None, True), ("{invalid", True), (None, False)],
    ids=["missing", "corrupt", "unrelated-codex"],
)
def test_managed_wait_cap_without_readable_controls(
    tmp_path, monkeypatch, capsys, controls_text, owns_session
):
    controls = tmp_path / "controls.json"
    if controls_text is not None:
        controls.write_text(controls_text)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.setenv(
        codex_admin.LAUNCH_ENV,
        codex_admin.launch_data({"workspace": WS}, [], prompt_route_launch=False),
    )
    monkeypatch.setattr(codex_admin, "_owns_hook", lambda _pid: owns_session)
    monkeypatch.setattr(codex_admin, "_protected_cli", lambda _path: None)
    monkeypatch.setattr(codex_admin.sys, "argv", ["codex_admin", "wait-agent", CLI])
    wait = {"targets": ["child"], "timeout_ms": 3_600_000}
    payload = json.dumps({"tool_name": "wait_agent", "tool_input": wait}).encode()
    monkeypatch.setattr(codex_admin.sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))

    codex_admin.main()

    output = capsys.readouterr().out
    if owns_session:
        assert output
        assert json.loads(output)["hookSpecificOutput"]["updatedInput"] == {
            **wait,
            "timeout_ms": cli.CODEX_MAX_WAIT_MS,
        }
    else:
        assert output == ""


@pytest.mark.parametrize(
    ("workspace_routing", "command", "bearer", "custom_oauth", "managed", "managed_default"),
    [
        pytest.param(True, "", "", None, True, True, id="workspace"),
        pytest.param(True, "", "", None, True, False, id="workspace-preset"),
        pytest.param(False, "", "", None, False, False, id="flag-only"),
        pytest.param(True, "broker", "", None, False, True, id="broker"),
        pytest.param(True, "broker", "static", None, True, True, id="static-bearer"),
        pytest.param(
            True, "broker", "", {"profile": "saved"}, False, True, id="cli-profile-broker"
        ),
        pytest.param(True, "broker", "", SDK_OAUTH, True, True, id="sdk-oauth"),
    ],
)
def test_app_server_uses_one_hook_source(
    monkeypatch,
    tmp_path,
    workspace_routing,
    command,
    bearer,
    custom_oauth,
    managed,
    managed_default,
):
    from ucode.agents import codex
    from ucode.agents.args import LaunchOptions

    def available():
        assert workspace_routing, "flag-only launches must not inspect managed policy"
        return True

    monkeypatch.setattr(codex_admin, "available", available)
    monkeypatch.setattr(codex, "agent_version", lambda *_a, **_kw: "0.171.0")
    monkeypatch.setattr(v2, "launch_token", lambda *_args, **_kwargs: "token")
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", "")
    monkeypatch.setenv("UCODE_SMART_ROUTER_PYTHON", "")
    monkeypatch.setenv("OAUTH_TOKEN", "")
    monkeypatch.setenv("DATABRICKS_BEARER_COMMAND", command)
    monkeypatch.setenv("DATABRICKS_BEARER", bearer)
    monkeypatch.delenv("ENABLE_CUSTOM_OAUTH_FROM_CLI", raising=False)
    monkeypatch.setenv(codex_admin.LAUNCH_ENV, "outer-session")
    monkeypatch.setenv("UG_SKIP_CODEX_CATALOG_BUILD", "1")
    captured = {}

    def handoff(argv):
        captured["argv"] = argv
        captured["launch"] = os.environ.get(codex_admin.LAUNCH_ENV)
        assert os.environ["DATABRICKS_BEARER_COMMAND"] == command
        raise SystemExit(0)

    monkeypatch.setattr(v2, "exec_or_spawn", handoff)
    monkeypatch.setattr(v2, "codex_app_server_session_directory", lambda: tmp_path)
    monkeypatch.setattr(v2, "prune_stale_codex_app_server_sessions", lambda: None)
    monkeypatch.setattr(v2, "mark_codex_app_server_session", lambda _path: None)
    state = {"workspace": WS, "codex_models": ["model"], "custom_oauth": custom_oauth}
    auth = codex.launch_relay_and_routing(
        state,
        None,
        provider=None,
        parent_schema=None,
        relayed=False,
        routed=True,
        managed_routing=managed_default,
        workspace_routing_enabled=workspace_routing,
    )
    assert auth.routing_unavailable is None
    with pytest.raises(SystemExit):
        codex.launch(
            state,
            ["app-server"],
            options=LaunchOptions(
                launch_smart_routing=True, codex_managed_hooks=auth.managed_hooks
            ),
        )
    if managed:
        launch = json.loads(captured["launch"])
        assert launch["host"] == WS
        assert launch["pid"] == os.getpid()
    else:
        assert captured["launch"] is None
    assert any("hooks.PreToolUse=" in arg for arg in captured["argv"]) is (not managed)
    assert os.environ[codex_admin.LAUNCH_ENV] == "outer-session"


def test_rejects_script_as_databricks_cli(tmp_path, monkeypatch):
    script = tmp_path / "databricks"
    script.write_text("#!/bin/sh\nexit 0\n")
    monkeypatch.setattr(codex_admin, "_protected_runtime", lambda *_args, **_kwargs: None)
    with pytest.raises(RuntimeError, match="native executable"):
        codex_admin._protected_cli(script)


@pytest.mark.parametrize("failure", ["argv", "missing-launch", "invalid-launch", "owner", "cli"])
def test_managed_route_guard_diagnostics_keep_protection_returns_and_secrets_private(
    tmp_path, monkeypatch, capsys, failure
):
    from ucode.agents.desktop.codex_diagnostics import AdapterDiagnostics

    secret = "private-admin-hook-sentinel"
    monkeypatch.setattr(codex_admin.sys, "argv", ["codex_admin", "route-subagent", CLI])
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(tmp_path / "private-controls.json"))
    monkeypatch.setenv(
        codex_admin.LAUNCH_ENV,
        codex_admin.launch_data(
            {"workspace": WS, "profile": secret}, ["private-model"], prompt_route_launch=False
        ),
    )
    monkeypatch.setattr(codex_admin, "_owns_hook", lambda _: failure != "owner")
    if failure == "argv":
        monkeypatch.setattr(codex_admin.sys, "argv", ["codex_admin", "route-subagent"])
    elif failure == "missing-launch":
        monkeypatch.delenv(codex_admin.LAUNCH_ENV)
    elif failure == "invalid-launch":
        monkeypatch.setenv(codex_admin.LAUNCH_ENV, secret)
    protected = []

    def protect(path):
        protected.append(path)
        raise RuntimeError(secret)

    monkeypatch.setattr(codex_admin, "_protected_cli", protect)
    stream = io.StringIO()
    recorder = AdapterDiagnostics(stream)
    if failure == "argv":
        with pytest.raises(SystemExit) as caught:
            codex_admin.main(diagnostics=recorder)
        assert caught.value.code == 2
    else:
        assert codex_admin.main(diagnostics=recorder) is None
    rows = [
        json.loads(line.removeprefix("UG_CODEX_DESKTOP_ADAPTER "))
        for line in stream.getvalue().splitlines()
    ]
    assert rows[-1]["hook_reason"] == ("invalid_cli" if failure == "cli" else "invalid_launch")
    assert bool(protected) is (failure == "cli")
    for private in (secret, CLI, WS, str(tmp_path), "private-model"):
        assert private not in stream.getvalue()
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""
