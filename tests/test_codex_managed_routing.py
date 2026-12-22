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


def test_launch_record_accepts_pre_opt_in_schema():
    launch = {
        "protocol": codex_admin.PROTOCOL,
        "pid": 42,
        "host": WS,
        "profile": "isaac-managed",
        "use_pat": False,
        "provider": None,
        "models": ["model"],
    }

    validated = codex_admin._validate_launch(launch)

    assert validated["prompt_route_launch"] is False
    assert validated["model_location"] is None
    assert validated["profile"] == "isaac-managed"


def test_launch_record_rejects_unrecognized_fields():
    launch = {
        "protocol": codex_admin.PROTOCOL,
        "pid": 42,
        "host": WS,
        "profile": None,
        "use_pat": False,
        "provider": None,
        "models": [],
        "prompt_route_launch": False,
        "model_location": None,
        "unsupported": {"command": "caller supplied"},
    }

    with pytest.raises(ValueError, match="Invalid managed routing session"):
        codex_admin._validate_launch(launch)


def test_isaac_external_command_auth_uses_scoped_route_ipc(monkeypatch):
    from ucode.agents import codex
    from ucode.smart_routing import codex_route_ipc

    monkeypatch.setattr(codex_route_ipc, "is_supported", lambda: True)
    monkeypatch.setattr(codex_admin, "available", lambda: True)
    monkeypatch.setattr(codex, "agent_version", lambda *_a, **_kw: "0.171.0")
    monkeypatch.setenv(codex_admin.ISAAC_ROUTING_ENV, "1")
    monkeypatch.setenv("DATABRICKS_BEARER_COMMAND", "/user/selected/auth-command")
    monkeypatch.setenv("PATH", "/user/selected/bin")
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)

    auth = codex.launch_relay_and_routing(
        {"workspace": WS},
        None,
        provider=None,
        parent_schema=None,
        relayed=False,
        routed=True,
        managed_routing=False,
        workspace_routing_enabled=False,
    )

    assert auth.managed_hooks is codex_route_ipc.is_supported()


def test_isaac_routed_launch_uses_provisioned_hooks_with_native_auth(monkeypatch):
    from ucode.agents import codex

    monkeypatch.setattr(codex_admin, "available", lambda: True)
    monkeypatch.setattr(codex, "agent_version", lambda *_a, **_kw: "0.171.0")
    monkeypatch.setenv(codex_admin.ISAAC_ROUTING_ENV, "1")
    monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)

    auth = codex.launch_relay_and_routing(
        {"workspace": WS},
        None,
        provider=None,
        parent_schema=None,
        relayed=False,
        routed=True,
        managed_routing=False,
        workspace_routing_enabled=False,
    )

    assert auth.managed_hooks is True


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
    from ucode.smart_routing import codex_route_ipc

    monkeypatch.setattr(codex_admin, "_owns_hook", lambda _pid: True)
    monkeypatch.setattr(codex_admin, "_protected_cli", lambda _path: None)
    monkeypatch.setattr(codex_admin, "_protected_runtime", lambda _path, **_kw: None)
    monkeypatch.setattr(codex_admin.sys, "argv", ["codex_admin", "route-subagent", CLI])
    monkeypatch.setattr(codex_admin.os, "getpid", lambda: 42)
    monkeypatch.setenv(codex_admin.ISAAC_ROUTING_ENV, "1")
    monkeypatch.setenv("PATH", "/untrusted/bin:/usr/bin")
    monkeypatch.setenv("DATABRICKS_BEARER_COMMAND", "/untrusted/auth/mint")
    route_ipc_configuration = json.dumps(
        {"socket": "/tmp/ug-codex-route-test/route.sock", "capability": "a" * 43}
    )
    monkeypatch.setenv(codex_route_ipc.ROUTE_IPC_ENV, route_ipc_configuration)
    monkeypatch.setenv(
        codex_admin.LAUNCH_ENV,
        codex_admin.launch_data(
            {"workspace": WS, "profile": "p"}, ["model"], prompt_route_launch=False
        ),
    )
    controls = session_env.start_session(directory=tmp_path)
    assert controls.exists()
    calls = []

    def capture_hook(event, **kwargs):
        calls.append(
            (
                event,
                kwargs,
                os.environ.get("DATABRICKS_BEARER_COMMAND"),
                os.environ["PATH"],
                os.environ.get(codex_route_ipc.ROUTE_IPC_ENV),
            )
        )

    monkeypatch.setattr(cli, "_run_codex_router_hook", capture_hook)
    from ucode import databricks, tls

    monkeypatch.setattr(tls, "apply", lambda: None)
    monkeypatch.setattr(databricks, "_read_databricks_cli_version", lambda _path: (1, 0, 0))
    monkeypatch.setattr(databricks, "_DISCOVERED_DATABRICKS_CLIS_ORDERED", None)
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE", "PYTHONNOUSERSITE"):
        monkeypatch.setenv(key, os.environ.get(key, ""))
    codex_admin.main()
    assert calls[0][0] == "route-subagent"
    assert calls[0][1]["host"] == WS
    assert calls[0][1]["model"] == ["model"]
    assert calls[0][2] is None
    assert calls[0][3] == str(codex_admin.Path(CLI).parent)
    assert calls[0][4] == route_ipc_configuration
    assert callable(calls[0][1]["route_decision_provider"])
    assert os.environ[codex_route_ipc.ROUTE_IPC_ENV] == route_ipc_configuration
    assert databricks.databricks_cli_path() == str(codex_admin.Path(CLI))


def test_public_router_hook_does_not_read_caller_route_ipc(monkeypatch):
    from ucode.smart_routing import codex_metadata, codex_route_ipc, codex_routing, codex_savings

    monkeypatch.setenv(
        codex_route_ipc.ROUTE_IPC_ENV,
        json.dumps({"socket": "/caller/socket", "capability": "a" * 43}),
    )
    monkeypatch.setattr(
        codex_route_ipc,
        "decision_provider_from_environment",
        lambda *_args: pytest.fail("ordinary CLI entrypoint must not consume route IPC"),
    )
    monkeypatch.setattr(
        cli,
        "effective_environment",
        lambda **_kwargs: {ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1"},
    )
    monkeypatch.setattr(cli.smart_routing_v2, "smart_routing_enabled", lambda *_a, **_kw: True)
    monkeypatch.setattr(cli.smart_routing_config, "subagent_model_visible", lambda *_a: False)
    monkeypatch.setattr(cli, "_router_hook_token", lambda *_a, **_kw: None)
    monkeypatch.setattr(codex_routing, "is_spawn_agent_tool", lambda _name: True)
    monkeypatch.setattr(
        codex_routing,
        "route_pre_tool_use",
        lambda *_a, **_kw: pytest.fail("untrusted launch must not use the supplied endpoint"),
    )
    monkeypatch.setattr(codex_savings, "record_spawn", lambda *_a, **_kw: None)
    monkeypatch.setattr(codex_metadata, "stamp_spawn", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        cli.sys,
        "stdin",
        io.TextIOWrapper(
            io.BytesIO(
                json.dumps({"tool_name": "spawn_agent", "tool_input": {"task": "test"}}).encode()
            )
        ),
    )

    cli.codex_router_hook_cmd("route-subagent", host=WS, model=["model"])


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
    (
        "workspace_routing",
        "command",
        "bearer",
        "custom_oauth",
        "profile",
        "managed",
        "managed_default",
        "isaac_routed_launch",
    ),
    [
        pytest.param(True, "", "", None, None, True, True, False, id="workspace"),
        pytest.param(True, "", "", None, None, True, False, False, id="workspace-preset"),
        pytest.param(False, "", "", None, None, False, False, False, id="flag-only"),
        pytest.param(
            True, "mint-external-token", "", None, None, False, True, False, id="external-command"
        ),
        pytest.param(
            False,
            "mint-external-token",
            "",
            None,
            None,
            True,
            False,
            True,
            id="isaac-external-command",
        ),
        pytest.param(
            True, "mint-external-token", "static", None, None, True, True, False, id="static-bearer"
        ),
        pytest.param(
            False, "", "", None, "isaac-managed", True, False, True, id="isaac-cli-profile"
        ),
        pytest.param(
            True,
            "mint-external-token",
            "",
            {"profile": "saved"},
            None,
            False,
            True,
            False,
            id="cli-profile-external-command",
        ),
        pytest.param(
            True,
            "mint-external-token",
            "",
            SDK_OAUTH,
            None,
            True,
            True,
            False,
            id="sdk-oauth",
        ),
    ],
)
def test_app_server_uses_one_hook_source(
    monkeypatch,
    tmp_path,
    workspace_routing,
    command,
    bearer,
    custom_oauth,
    profile,
    managed,
    managed_default,
    isaac_routed_launch,
):
    from ucode.agents import codex
    from ucode.agents.args import LaunchOptions

    def available():
        assert workspace_routing or isaac_routed_launch, (
            "flag-only launches must not inspect managed policy"
        )
        return True

    monkeypatch.setattr(codex_admin, "available", available)
    monkeypatch.setattr(codex, "agent_version", lambda *_a, **_kw: "0.171.0")
    monkeypatch.setattr(v2, "launch_token", lambda *_args, **_kwargs: "token")
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", "")
    monkeypatch.setenv("UCODE_SMART_ROUTER_PYTHON", "")
    monkeypatch.setenv("OAUTH_TOKEN", "")
    monkeypatch.setenv("DATABRICKS_BEARER_COMMAND", command)
    monkeypatch.setenv("DATABRICKS_BEARER", bearer)
    if isaac_routed_launch:
        monkeypatch.setenv(codex_admin.ISAAC_ROUTING_ENV, "1")
    else:
        monkeypatch.delenv(codex_admin.ISAAC_ROUTING_ENV, raising=False)
    monkeypatch.delenv("ENABLE_CUSTOM_OAUTH_FROM_CLI", raising=False)
    monkeypatch.setenv(codex_admin.LAUNCH_ENV, "outer-session")
    monkeypatch.setenv("UG_SKIP_CODEX_CATALOG_BUILD", "1")
    captured = {}

    def handoff(argv, **kwargs):
        captured["argv"] = argv
        captured["launch"] = os.environ.get(codex_admin.LAUNCH_ENV)
        captured["wait_for_exit"] = kwargs.get("wait_for_exit", False)
        assert os.environ["DATABRICKS_BEARER_COMMAND"] == command
        raise SystemExit(0)

    monkeypatch.setattr(v2, "exec_or_spawn", handoff)
    monkeypatch.setattr(v2, "codex_app_server_session_directory", lambda: tmp_path)
    monkeypatch.setattr(v2, "prune_stale_codex_app_server_sessions", lambda: None)
    monkeypatch.setattr(v2, "mark_codex_app_server_session", lambda _path: None)
    state = {
        "workspace": WS,
        "codex_models": ["model"],
        "custom_oauth": custom_oauth,
        "profile": profile,
    }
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
        assert launch["profile"] == profile
    else:
        assert captured["launch"] is None
    assert any("hooks.PreToolUse=" in arg for arg in captured["argv"]) is (not managed)
    assert os.environ[codex_admin.LAUNCH_ENV] == "outer-session"
    assert captured["wait_for_exit"] is bool(
        isaac_routed_launch and command and not bearer and custom_oauth is None
    )


def test_rejects_script_as_databricks_cli(tmp_path, monkeypatch):
    script = tmp_path / "databricks"
    script.write_text("#!/bin/sh\nexit 0\n")
    monkeypatch.setattr(codex_admin, "_protected_runtime", lambda *_args, **_kwargs: None)
    with pytest.raises(RuntimeError, match="native executable"):
        codex_admin._protected_cli(script)
