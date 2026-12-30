"""Validate and exercise the mod entry point using an explicitly selected Claude."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import pytest
from auto_validation import AUTO_VALIDATION_CASES, check_auto_validation_case
from session import Session, install_header_mod
from test_credentials import _STREAM

from tests.native_claude.command_diagnostics import run_native_mod_command
from tests.native_claude.messages_api import messages_api
from ucode.agents import claude
from ucode.agents.claude import _enable_header_mod
from ucode.agents.claude_auto import apply_auto_context_windows, auto_variant
from ucode.constants import SMART_ROUTING_ENV_KEYS
from ucode.databricks import AnthropicModelCatalog
from ucode.smart_routing import claude_statusline, config, orchestrator, savings, session_env
from ucode.smart_routing.v2 import (
    CLAUDE_SAVINGS_OPTION_DEFAULTS,
    _claude_mod_launch_options,
    _routed_claude_agent_name,
    _write_routed_claude_plugin,
)


def _savings_options(root: Path, *, first_prompt: bool = False) -> dict:
    return {
        # A space and a non-ASCII character check the argv survives the options round trip.
        "savings_pricer": savings.pricer_argv(
            python=sys.executable,
            price_cache=root / "no prices λ.json",
            baseline_session_start=first_prompt,
        ),
        "savings_usage_dir": str(root / "savings-usage"),
    }


def _recorded_usage(path: Path, entry_count: int, *, output_tokens: int = 0) -> dict:
    deadline = time.monotonic() + 10
    recorded = None
    while time.monotonic() < deadline:
        try:
            paths = list(path.glob("*.json")) if path.is_dir() else [path]
            if len(paths) != 1:
                raise ValueError(f"Expected one session snapshot, found {paths}")
            recorded = json.loads(paths[0].read_text(encoding="utf-8"))
            if (
                len(recorded["entries"]) == entry_count
                and sum(entry["usage"]["output_tokens"] for entry in recorded["entries"])
                == output_tokens
            ):
                return recorded
        except (OSError, ValueError):
            pass
        time.sleep(0.05)
    pytest.fail(f"savings did not record {entry_count} entries: {recorded}")


_MOD_TEST_ROOT = Path(__file__).with_name("mod_tests")


# savings.test.ts alone needs ~24s of CPU locally and ~30s+ on loaded 4-core CI
# runners, so the native plugin commands get a generous ceiling; 120s still
# detects hangs well inside the job's 10-minute budget.
NATIVE_PLUGIN_COMMAND_TIMEOUT = 120


@pytest.mark.parametrize("case", AUTO_VALIDATION_CASES)
def test_auto_validation_native_confirmations(native_binary, tmp_path, case):
    """Exercise Auto validation and feedback through native model confirmations."""
    check_auto_validation_case(native_binary, tmp_path, case)


def _explanation_receipt_fixture(tmp_path, test_path, monkeypatch):
    """Write the real route response the native receipt test replays."""
    from ucode.smart_routing import routing, session_log, v2

    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "sessions")
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    explanation = {
        "selected_model": "model-b",
        "summary": "Chosen by a refinement rule.",
        "task_understanding": [],
        "models": [
            {
                "id": "model-b",
                "name": "Model B",
                "selected": True,
                "considered": True,
                "reason": "Private model detail",
            }
        ],
    }
    response = {
        "route_selection": [
            {
                "route_option": {"model": "model-b"},
                "params": {"routing_explanation": explanation},
            }
        ]
    }
    monkeypatch.setattr(
        routing.urllib.request,
        "urlopen",
        lambda *_a, **_kw: io.BytesIO(json.dumps(response).encode()),
    )
    route = v2.route_claude_subagent(
        {
            "session_id": "fixture-session",
            "tool_use_id": "fixture-call",
            "tool_name": "Agent",
            "tool_input": {"prompt": "Inspect the parser"},
        },
        workspace="https://example.com",
        token="token",
        available_models=["model-b"],
        audit_decision=True,
    )
    (record,) = session_log.read_decisions("claude", "fixture-session")
    assert record["explanation"] == explanation
    (test_path.parent / "explanation-fixture.ts").write_text(
        "export const routeResponse = " + json.dumps(route) + ";\n"
        "export const decisionId = " + json.dumps(record["decision_id"]) + ";\n"
    )


def _spawn_incident_fixture(tmp_path, test_path, monkeypatch):
    incident = json.loads(
        (Path(__file__).parents[1] / "fixtures" / "claude_nested_spawn_incident.json").read_text()
    )
    row = incident["nested_spawn"]
    tool = next(block for block in row["message"]["content"] if block.get("name") == "Agent")
    spawn = {"agent_id": row["agent_id"], "tool_use_id": tool["id"], "tool_input": tool["input"]}
    controls = tmp_path / "incident-session.env"
    controls.write_text("{}")
    with monkeypatch.context() as patch:
        patch.setenv("UCODE_SESSION_ENV_FILE", str(controls))
        patch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
        patch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        from ucode.smart_routing import v2

        payload = {**spawn, "session_id": row["session_id"], "tool_name": tool["name"]}
        inputs = {
            "new": tool["input"],
            "fork": {**tool["input"], "subagent_type": "fork"},
            "resume": {**tool["input"], "resume": "prior-child"},
        }
        refusals = {
            shape: v2.installed_skill_refusal({**payload, "tool_input": value}, hook_output=False)
            for shape, value in inputs.items()
        }
    assert all(value == {"deny": orchestrator.NESTED_SPAWN_DENIAL} for value in refusals.values())
    (test_path.parent / "spawn-incident-fixture.ts").write_text(
        "export const incident = "
        + json.dumps(spawn)
        + ";\n"
        + "export const refusals = "
        + json.dumps(refusals)
        + ";\n"
        + "export const nestedSpawnDenial = "
        + json.dumps(orchestrator.NESTED_SPAWN_DENIAL)
        + ";\n"
        + "export const forkResumeCases = "
        + (Path(__file__).parents[1] / "fixtures" / "fork_resume_cases.json").read_text()
        + ";\n"
    )


def _routing_failure_fixture(_tmp_path, test_path, _monkeypatch):
    parity = (Path(__file__).parents[1] / "fixtures" / "spawn_routing_parity.json").read_text()
    fixture = {"parity": json.loads(parity)}
    fixture["reviewer_reason"] = orchestrator.REVIEW_ROUTER_FAILURE_REASON
    fixture["router_reason"] = orchestrator.ROUTER_SPAWN_FAILURE_REASON
    fixture["fail_closed_revisions"] = [
        revision for revision in config._VERSIONS if config.spawn_failure_denial_enabled(revision)
    ]
    (test_path.parent / "routing-failure-fixture.ts").write_text(
        "export const incident = " + json.dumps(fixture) + ";\n"
    )


# Cross-language fixtures generate real producer output for native tests to replay;
# the map keeps the shared runner free of per-file branches.
_NATIVE_TEST_FIXTURES = {
    "explanation-receipt.test.ts": _explanation_receipt_fixture,
    "spawn-incident.test.ts": _spawn_incident_fixture,
    "routing-failure.test.ts": _routing_failure_fixture,
}


@pytest.mark.parametrize(
    "test_file",
    sorted(
        path for path in _MOD_TEST_ROOT.rglob("*") if path.name.endswith((".test.ts", ".test.tsx"))
    ),
    ids=lambda path: str(path.relative_to(_MOD_TEST_ROOT)),
)
def test_mod_validation_and_event_forwarding(native_binary, tmp_path, test_file, monkeypatch):
    path = tmp_path / "plugin"
    _write_routed_claude_plugin(path, [])
    manifest = path / ".claude-plugin/plugin.json"
    doc = json.loads(manifest.read_text())
    doc["userConfig"]["routeCommand"]["default"] = [
        "/bin/ug",
        "claude-router-hook",
        "route-subagent-mod",
    ]
    manifest.write_text(json.dumps(doc))
    # The native command runs files serially; let pytest schedule each file separately.
    test_path = path / "tests" / test_file.relative_to(_MOD_TEST_ROOT)
    test_path.parent.mkdir(parents=True)
    shutil.copyfile(test_file, test_path)
    shutil.copytree(_MOD_TEST_ROOT / "support", path / "tests" / "support")
    shutil.copyfile(_MOD_TEST_ROOT / "mock-store.ts", path / "tests/mock-store.ts")
    fixture = _NATIVE_TEST_FIXTURES.get(test_file.name)
    if fixture is not None:
        fixture(tmp_path, test_path, monkeypatch)
    if test_file.name == "register.test.ts":
        # Both native and Python handoffs use this wire contract fixture.
        contract = Path(__file__).parents[1] / "fixtures" / "routing_off_observation.json"
        control_env = {
            **{
                key: os.environ[key]
                for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP")
                if key in os.environ
            },
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
            "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
            "ISAAC_SMART_ROUTER_FEEDBACK": "1",
            "COLUMNS": "20",
            "UCODE_QUIET_STARTUP": "1",
        }
        controls = session_env.start_session(control_env, directory=tmp_path / "native-session")
        off_replies = {}
        # Exercise the real writer so its acknowledgement cannot drift from the consumer.
        for state in ("changed", "unchanged"):
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "ucode.smart_routing.session_env",
                    "--disable-smart-routing",
                ],
                env=control_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            assert not session_env.session_routing_enabled(controls)
            off_replies[state] = result.stdout
        (test_path.parent / "observation-contract.ts").write_text(
            "export const observationContract = " + contract.read_text().strip() + ";\n"
            "export const offReplies = " + json.dumps(off_replies) + ";\n"
        )
    diagnostics = os.environ.get("UCODE_NATIVE_MOD_DIAGNOSTICS")
    for command in ("validate", "test"):
        try:
            result = run_native_mod_command(
                [native_binary, "plugin", command, str(path)],
                command=command,
                test_name=str(test_file.relative_to(_MOD_TEST_ROOT)),
                timeout=NATIVE_PLUGIN_COMMAND_TIMEOUT,
                diagnostics_dir=Path(diagnostics) if diagnostics else None,
            )
        except subprocess.TimeoutExpired as exc:
            # Pytest's exception repr truncates output needed to locate a slow native case.
            for output in (exc.stdout, exc.stderr):
                if output:
                    print(
                        output.decode("utf-8", errors="replace")
                        if isinstance(output, bytes)
                        else output
                    )
            raise
        assert result.returncode == 0, result.stdout + result.stderr
        if command == "validate":
            hooks = next(
                line for line in result.stdout.splitlines() if "./register.ts hooks:" in line
            )
            assert "session.start" in hooks


def test_header_mod_validation_and_merge(native_binary, tmp_path):
    plugin = install_header_mod(tmp_path) / "ug-headers"
    shutil.copytree(Path(__file__).with_name("header_mod_tests"), plugin / "tests")
    # A claude started without ug gets no reserved list, so the mod's own must match ug's.
    (plugin / "tests/ug-reserved-headers.ts").write_text(
        "export const ugReservedHeaders = "
        + json.dumps(sorted(claude._LAUNCH_RESERVED_HEADERS))
        + ";\n",
        encoding="utf-8",
    )
    for command in ("validate", "test"):
        result = subprocess.run(
            [native_binary, "plugin", command, str(plugin)],
            capture_output=True,
            text=True,
            timeout=NATIVE_PLUGIN_COMMAND_TIMEOUT,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        if command == "validate":
            writes = next(line for line in result.stdout.splitlines() if "env writes:" in line)
            assert "ANTHROPIC_CUSTOM_HEADERS" in writes
            assert "ANTHROPIC_BASE_URL" not in writes
            assert "CLAUDE_CODE_GATEWAY_HINT_HEADERS" not in writes


def _require_managed_mod_http_hooks(*, requires_http=True):
    if os.environ.get("MANAGED_POLICY") == "false":
        pytest.skip("This lane does not provision managed policy")
    if sys.platform != "linux" or shutil.which("bwrap") is None:
        pytest.skip("Managed-mod proof needs Linux bubblewrap to isolate OS-managed settings")
    if not requires_http:
        return
    supported = tuple(int(part) for part in os.environ["UCODE_TEST_CLAUDE_VERSION"].split(".")) >= (
        2,
        1,
        321,
    )
    if not supported:
        pytest.skip(
            "Engine HTTP hooks require 2.1.321; older-version launch refusal has unit coverage"
        )


def test_header_mod_sends_the_print_entrypoint_in_the_user_agent(native_binary, tmp_path):
    """`claude -p` reports isInteractive=false for gateway interaction-mode attribution."""
    _require_managed_mod_http_hooks()
    version = os.environ["UCODE_TEST_CLAUDE_VERSION"]
    ug_agent = f"ucode/1.2.3 claude/{version} (linux ubuntu-24.04; x86_64)"
    # The empty managed policy mounted over /etc/claude-code keeps this machine's own policy, and
    # its credentials, out of the run; the only request goes to the fixture server.
    managed = _enable_header_mod({}, tmp_path / "managed-mod")
    managed["env"] = {
        "ANTHROPIC_CUSTOM_HEADERS": f"User-Agent: {ug_agent}",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    replies = [
        {
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
    ]
    headers: list[dict[str, str]] = []
    with (
        messages_api(replies, headers=headers) as (api, requests),
        Session(
            native_binary, tmp_path, {}, api=api, managed_settings=managed, tools=()
        ) as session,
    ):
        assert session.send("Reply with ok.")["result"] == "ok"
    assert requests and headers
    for request_headers in headers:
        assert request_headers["user-agent"] == (
            f"ucode/1.2.3 claude/{version} claude-code/{version} "
            "(external, sdk-cli) (linux ubuntu-24.04; x86_64)"
        )


def test_header_mod_with_configure_written_settings(native_binary, tmp_path, monkeypatch):
    """A configured managed plugin tags requests when launch settings also contain the UA."""
    _require_managed_mod_http_hooks()
    from tests.test_claude_header_mod import _managed_env
    from ucode.agents import claude

    managed_path, _, _ = _managed_env(tmp_path, monkeypatch)
    claude.write_tool_config(
        {"workspace": "https://example.cloud.databricks.com", "codex_models": []}, None
    )
    managed = json.loads(managed_path.read_text())
    launch = json.loads((tmp_path / "ucode-settings.json").read_text())
    assert managed["enabledPlugins"][claude.CLAUDE_HEADER_MOD_ID]
    assert launch["env"]["ANTHROPIC_CUSTOM_HEADERS"] == managed["env"]["ANTHROPIC_CUSTOM_HEADERS"]
    replies = [
        {
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
    ]
    headers: list[dict[str, str]] = []
    with messages_api(replies, headers=headers) as (api, requests):
        # Replace only the endpoint and credentials, so this proof cannot reach a real service.
        for settings in (managed, launch):
            settings.pop("apiKeyHelper", None)
            settings["env"].update(
                {
                    "ANTHROPIC_BASE_URL": api,
                    "ANTHROPIC_API_KEY": "fixture-dummy-key",
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                }
            )
        with Session(
            native_binary,
            tmp_path / "session",
            launch["env"],
            api=api,
            managed_settings=managed,
            tools=(),
            extra_body=None,
            enable_header_mod_in_launch=False,
            enable_elegant_meadow=False,
        ) as session:
            assert session.send("Reply with ok.")["result"] == "ok"
    assert requests and headers
    for request_headers in headers:
        assert (
            f"claude-code/{os.environ['UCODE_TEST_CLAUDE_VERSION']} (external, sdk-cli)"
            in request_headers["user-agent"]
        )


def test_launch_headers_reach_the_gateway_without_the_header_mod(
    native_binary, tmp_path, monkeypatch
):
    """With no header mod, a direct launch's `ug --header` reaches Claude's requests through
    the private settings file the launch passes, and can't replace ug's credentials."""
    _require_managed_mod_http_hooks(requires_http=False)
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "ucode-settings.json")
    monkeypatch.setattr(claude, "_managed_env_sets_custom_headers", lambda: False)
    monkeypatch.setattr(claude, "published_agent_config_used", lambda: False)
    # A host that ran `ug configure` has the current mod, which would send the headers instead.
    monkeypatch.setattr(claude, "header_mod_active", lambda **_kwargs: False)
    monkeypatch.setenv(
        "UG_HEADERS", f"{_LAUNCH_CREDENTIAL_HEADERS}\nX-Ug-Launch-Marker: native-no-mod"
    )
    with claude._claude_launch_argv("claude", []) as launch:
        argv = launch.argv
        settings_arg = argv[argv.index("--settings") + 1]
        assert not settings_arg.startswith("{")
        launch_env = json.loads(Path(settings_arg).read_text())["env"]
    launch_env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    replies = [
        {
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
    ]
    headers: list[dict[str, str]] = []
    with (
        messages_api(replies, headers=headers) as (api, requests),
        Session(
            native_binary,
            tmp_path / "session",
            launch_env,
            api=api,
            managed_settings={},
            tools=(),
            enable_header_mod_in_launch=False,
        ) as session,
    ):
        assert session.send("Reply with ok.")["result"] == "ok"
    assert requests and headers
    for request_headers in headers:
        assert request_headers["x-ug-launch-marker"] == "native-no-mod"
        _assert_fixture_credentials(request_headers)


# A launch's attempt to replace ug's credentials; Session sends ANTHROPIC_API_KEY as x-api-key.
_LAUNCH_CREDENTIAL_HEADERS = "Authorization: Bearer launch-override\nX-Api-Key: launch-override"


def _assert_fixture_credentials(request_headers: dict[str, str]) -> None:
    assert request_headers["x-api-key"] == "fixture-dummy-key"
    assert "launch-override" not in request_headers.get("authorization", "")


def test_header_mod_never_sends_credential_headers_from_a_launch(native_binary, tmp_path):
    """The header mod refuses a launch's credential headers even without ug's reserved list,
    as when an older ug starts Claude."""
    _require_managed_mod_http_hooks()
    managed = _enable_header_mod({}, tmp_path / "managed-mod")
    managed["env"] = {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    replies = [
        {
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
    ]
    headers: list[dict[str, str]] = []
    with (
        messages_api(replies, headers=headers) as (api, requests),
        Session(
            native_binary,
            tmp_path,
            {},
            api=api,
            managed_settings=managed,
            tools=(),
            extra_process_env={
                "UG_HEADERS": f"{_LAUNCH_CREDENTIAL_HEADERS}\nX-Ug-Launch-Marker: native-mod"
            },
        ) as session,
    ):
        assert session.send("Reply with ok.")["result"] == "ok"
    assert requests and headers
    for request_headers in headers:
        assert request_headers["x-ug-launch-marker"] == "native-mod"
        _assert_fixture_credentials(request_headers)


def test_published_config_recipe_mod_tags_print_requests(native_binary, tmp_path, monkeypatch):
    """Published configuration enables the recipe mod without the launch-header mod."""
    _require_managed_mod_http_hooks()
    from tests.test_published_agent_config import _manifest, _raw_config
    from ucode import published_agent_config
    from ucode.agents import claude

    monkeypatch.setattr(claude, "claude_header_mod_root", lambda: tmp_path / "managed-mod")
    monkeypatch.setattr(claude, "agent_version", lambda *_args: "2.1.290")
    monkeypatch.setattr(claude, "ug_version", lambda: "1.2.3")
    manifest = _manifest(_raw_config(claude_config={}))
    managed = published_agent_config.build_claude(
        manifest, "https://example.cloud.databricks.com"
    ).doc
    assert managed["enabledPlugins"][claude.CLAUDE_ROUTER_MOD_ID]
    assert claude.CLAUDE_HEADER_MOD_ID not in managed["enabledPlugins"]
    replies = [
        {
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
    ]
    headers: list[dict[str, str]] = []
    with messages_api(replies, headers=headers) as (api, requests):
        managed.pop("apiKeyHelper", None)
        managed["env"].update(
            {
                "ANTHROPIC_BASE_URL": api,
                "ANTHROPIC_API_KEY": "fixture-dummy-key",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            }
        )
        with Session(
            native_binary,
            tmp_path,
            {},
            api=api,
            managed_settings=managed,
            tools=(),
            extra_body=None,
            enable_header_mod_in_launch=False,
            enable_elegant_meadow=False,
        ) as session:
            assert session.send("Reply with ok.")["result"] == "ok"
    assert requests and headers
    for request_headers in headers:
        assert (
            f"claude/2.1.290 claude-code/{os.environ['UCODE_TEST_CLAUDE_VERSION']} (external, sdk-cli)"
            in request_headers["user-agent"]
        )


def test_recipe_mod_validation_and_merge(native_binary, tmp_path):
    from ucode.agents.claude import CLAUDE_ROUTER_MOD_NAME

    plugin = install_header_mod(tmp_path) / CLAUDE_ROUTER_MOD_NAME
    shutil.copytree(Path(__file__).with_name("recipe_mod_tests"), plugin / "tests")
    for command in ("validate", "test"):
        result = subprocess.run(
            [native_binary, "plugin", command, str(plugin)],
            capture_output=True,
            text=True,
            timeout=NATIVE_PLUGIN_COMMAND_TIMEOUT,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        if command == "validate":
            writes = next(line for line in result.stdout.splitlines() if "env writes:" in line)
            assert "CLAUDE_CODE_EXTRA_BODY" in writes
            assert "ANTHROPIC_BASE_URL" not in writes
            reads = next(line for line in result.stdout.splitlines() if "env reads:" in line)
            assert "ANTHROPIC_DEFAULT_SONNET_MODEL" in reads


def test_native_options_are_launch_local(native_binary, tmp_path):
    env = {
        "ISAAC_DEBUG_CHAT_ENABLED": "1",
        "SMART_ROUTER_CONFIG_VERSION": config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL,
        "SMART_ROUTER_NAME": 'custom "quoted" λ',
    }
    savings_options = _savings_options(tmp_path / "a")
    with (
        Session(native_binary, tmp_path / "a", env, options=savings_options) as a,
        Session(native_binary, tmp_path / "b", {}) as b,
    ):
        debug_instructions = json.loads((a.plugin / ".claude-plugin/plugin.json").read_text())[
            "userConfig"
        ]["debugInstructions"]["default"]
        a_options = a.observe()["options"]
        assert a_options["debugChatEnabled"] == "1"
        assert a_options == {
            **_claude_mod_launch_options(env),
            **CLAUDE_SAVINGS_OPTION_DEFAULTS,
            **savings_options,
            "routingRevision": "",
            "autoPicker": "",
            "validateCommand": [],
            "debugInstructions": debug_instructions,
        }
        # Claude fills in the declared defaults for options a launch omits.
        b_options = b.observe()["options"]
        assert b_options["debugChatEnabled"] == ""
        assert b_options == {
            **_claude_mod_launch_options({}),
            **CLAUDE_SAVINGS_OPTION_DEFAULTS,
            "routingRevision": "",
            "autoPicker": "",
            "validateCommand": [],
            "debugInstructions": debug_instructions,
        }
        assert not (a.plugin / "hooks/launch.json").exists()


@pytest.mark.parametrize(
    ("alias", "family", "model"),
    [
        ("claude-sonnet-4-6", None, "claude-sonnet-4-6"),
        ("sonnet", "SONNET", "system.ai.claude-sonnet-4-6"),
        ("opus[1m]", "OPUS", "system.ai.claude-opus-4-8"),
    ],
)
def test_savings_mod_resolves_the_starting_alias(native_binary, tmp_path, alias, family, model):
    root = tmp_path / "session"
    options = _savings_options(root, first_prompt=True)
    with Session(
        native_binary,
        root,
        {
            "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
            **({f"ANTHROPIC_DEFAULT_{family}_MODEL": model} if family is not None else {}),
        },
        model=alias,
        options=options,
    ) as session:
        session.observe()
        recorded = _recorded_usage(Path(options["savings_usage_dir"]), 0)

    # Claude 2.1.290 retains the context selector; newer builds omit it.
    expected_models = (model, model + "[1m]") if alias.endswith("[1m]") else (model,)
    assert recorded["start_model"] in expected_models
    assert isinstance(recorded["session_id"], str) and recorded["session_id"]
    # Check fresh-session accounting without rejecting additive snapshot metadata.
    assert recorded["version"] == 2
    assert recorded["main_model"] is None
    assert recorded["first_main_model"] is None
    assert recorded["first_prompt_seen"] is False
    assert recorded["user_switched"] is False
    assert recorded["incomplete_usage"] is False
    assert recorded["pending_steps"] == 0
    assert recorded["routed_agents"] == []
    assert recorded["entries"] == []
    assert recorded["requests"] == []
    assert recorded["request_history_complete"] is True


@pytest.mark.parametrize("routed", [False, True])
def test_savings_mod_tracks_native_main_and_subagent_usage(native_binary, tmp_path, routed):
    """Real Claude executes Agent and parses controlled API usage for every turn step."""
    root = tmp_path / "session"
    options = _savings_options(root)
    main = "claude-sonnet-4-6"
    child = "claude-haiku-4-5"
    route = json.dumps({"model": child, "rationale": "Synthetic route"})
    counts = [
        {
            "input_tokens": 11,
            "output_tokens": 13,
            "cache_creation_input_tokens": 17,
            "cache_read_input_tokens": 19,
        },
        {
            "input_tokens": 23,
            "output_tokens": 29,
            "cache_creation_input_tokens": 31,
            "cache_read_input_tokens": 37,
        },
        {
            "input_tokens": 41,
            "output_tokens": 43,
            "cache_creation_input_tokens": 47,
            "cache_read_input_tokens": 53,
        },
    ]
    replies = [
        {
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_fixture_child",
                    "name": "Agent",
                    "input": {
                        "description": "Read the child assignment",
                        "prompt": "Reply with child done.",
                        "subagent_type": "general-purpose",
                        "model": "sonnet" if routed else "haiku",
                        "run_in_background": False,
                    },
                }
            ],
            "usage": counts[0],
        },
        {
            "content": [{"type": "text", "text": "child done"}],
            "usage": counts[1],
            # The API's deployment spelling must not replace the requested billing model.
            "model": "anthropic.claude-haiku-4-5-20251001-v1:0",
        },
        {"content": [{"type": "text", "text": "parent done"}], "usage": counts[2]},
    ]
    with (
        messages_api(replies) as (api, requests),
        Session(
            native_binary,
            root,
            {
                "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": child,
            },
            api=api,
            options=options,
            route_command=(sys.executable, "-c", f"print({route!r})") if routed else (),
        ) as session,
    ):
        result = session.send("Delegate the child assignment, then say parent done.")
        assert result["result"] == "parent done"
        assert [request["model"] for request in requests] == [main, child, main]
        assert "child done" in json.dumps(requests[2]["messages"])
        recorded = _recorded_usage(Path(options["savings_usage_dir"]), 2, output_tokens=85)

    entries = recorded["entries"]
    parent_entry = next(entry for entry in entries if entry["agent"] == "main")
    child_entry = next(entry for entry in entries if entry["agent"] != "main")
    assert parent_entry == {
        "agent": "main",
        "routed": False,
        "baseline": main,
        "served": main,
        "before_user_switch": True,
        "usage": {
            "input_tokens": 52,
            "output_tokens": 56,
            "cache_creation_input_tokens": 64,
            "cache_read_input_tokens": 72,
        },
    }
    assert child_entry == {
        "agent": child_entry["agent"],
        "routed": routed,
        "baseline": main if routed else child,
        "served": child,
        "before_user_switch": True,
        "usage": counts[1],
    }
    assert recorded["start_model"] == recorded["main_model"] == main
    assert recorded["user_switched"] is False


def test_savings_baseline_uses_manual_model_before_first_prompt(native_binary, tmp_path):
    root = tmp_path / "session"
    options = _savings_options(root, first_prompt=True)
    selected = "claude-haiku-4-5"
    replies = [
        {
            "content": [{"type": "text", "text": "done"}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
    ]
    with (
        messages_api(replies) as (api, requests),
        Session(
            native_binary,
            root,
            {
                "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": selected,
            },
            api=api,
            options=options,
        ) as session,
    ):
        session.send("/model haiku")
        assert session.send("Reply with done.")["result"] == "done"
        recorded = _recorded_usage(Path(options["savings_usage_dir"]), 1, output_tokens=5)

    assert [request["model"] for request in requests] == [selected]
    assert recorded["start_model"] == selected
    assert recorded["entries"][0]["baseline"] == selected
    assert recorded["entries"][0]["served"] == selected


def test_savings_clear_uses_a_new_native_session(native_binary, tmp_path):
    root = tmp_path / "session"
    options = _savings_options(root)
    replies = [
        {
            "content": [{"type": "text", "text": answer}],
            "usage": {"input_tokens": tokens, "output_tokens": tokens},
        }
        for answer, tokens in [("before clear", 11), ("after clear", 3)]
    ]
    with (
        messages_api(replies) as (api, requests),
        Session(
            native_binary,
            root,
            {"ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1"},
            api=api,
            options=options,
        ) as session,
    ):
        assert session.send("Reply before clear.")["result"] == "before clear"
        before = _recorded_usage(Path(options["savings_usage_dir"]), 1, output_tokens=11)
        cleared = session.send("/clear")
        assert cleared["session_id"] != before["session_id"]
        assert session.send("Reply after clear.")["result"] == "after clear"
        old_path = Path(options["savings_usage_dir"]) / f"{before['session_id']}.json"
        old_bytes = old_path.read_bytes()
        after = _recorded_usage(
            Path(options["savings_usage_dir"]) / f"{cleared['session_id']}.json", 1, output_tokens=3
        )
        assert old_path.read_bytes() == old_bytes

    assert len(requests) == 2
    assert after["session_id"] == cleared["session_id"]
    assert after["entries"][0]["usage"]["input_tokens"] == 3
    assert after["incomplete_usage"] is False


@pytest.mark.parametrize("round_trip", [False, True], ids=["direct", "round_trip"])
@pytest.mark.parametrize("accounting_off", [False, True])
def test_savings_baseline_survives_routed_replay_and_later_model_change(
    native_binary, tmp_path, request, accounting_off, round_trip
):
    """Exercise the native block/model/replay sequence used by the PTY, then a user switch."""
    root = tmp_path / "session"
    options = _savings_options(root, first_prompt=True)
    blocked = tmp_path / "blocked"
    hook = tmp_path / "block_first.py"
    hook.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "payload = json.load(sys.stdin)\n"
        "marker = Path(sys.argv[1])\n"
        "if not payload['prompt'].lstrip().startswith('/') and not marker.exists():\n"
        "    marker.write_text('blocked')\n"
        "    print(json.dumps({'decision': 'block', 'reason': 'First prompt captured'}))\n"
    )
    selected, routed, later = "claude-opus-4-8", "claude-sonnet-4-6", "claude-haiku-4-5"
    env = {
        "ENABLE_SMART_ROUTING_V2": "1",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0",
        "ENABLE_SMART_ROUTER_ORCHESTRATOR": "0",
        "ANTHROPIC_DEFAULT_OPUS_MODEL": selected,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": routed,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": later,
        "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
    }
    controls = session_env.start_session(env)
    request.addfinalizer(lambda: shutil.rmtree(controls.parent))
    replies = [
        {
            "content": [{"type": "text", "text": "done"}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
        {
            "content": [{"type": "text", "text": "second done"}],
            "usage": {"input_tokens": 20, "output_tokens": 7},
        },
    ]
    if accounting_off:
        replies.append(
            {
                "content": [{"type": "text", "text": "third done"}],
                "usage": {"input_tokens": 30, "output_tokens": 11},
            }
        )
    with (
        messages_api(replies) as (api, requests),
        Session(
            native_binary,
            root,
            env,
            api=api,
            options=options,
            hooks={
                "UserPromptSubmit": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": shlex.join([sys.executable, str(hook), str(blocked)]),
                            }
                        ]
                    }
                ]
            },
        ) as session,
    ):
        session.send("/model opus")
        blocked_result = session.send("Reply with done.")
        assert blocked_result["num_turns"] == 0
        assert "First prompt captured" in blocked_result["result"]
        assert blocked.read_text() == "blocked"
        assert requests == []
        # The PTY sends this native command after the hook has blocked the prompt.
        session.send("/model sonnet")
        assert session.send("Reply with done.")["result"] == "done"
        first = _recorded_usage(Path(options["savings_usage_dir"]), 1, output_tokens=5)
        steps = [("disable" if accounting_off else None, "haiku", "second done")]
        if accounting_off:
            steps.append(("enable", "sonnet", "third done"))
        for action, model, answer in steps:
            if action:
                toggle = subprocess.run(
                    [sys.executable, "-m", "ucode.cli", "claude", f"--{action}-smart-routing"],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                assert toggle.returncode == 0, toggle.stderr
            session.send(f"/model {model}")
            if round_trip and model == "haiku":
                session.send("/model sonnet")
            assert session.send(f"Now reply with {answer}.")["result"] == answer
        recorded = _recorded_usage(
            Path(options["savings_usage_dir"]), 2, output_tokens=16 if accounting_off else 12
        )

    second_model = routed if round_trip else later
    expected_models = [routed, second_model, routed] if accounting_off else [routed, second_model]
    assert [request["model"] for request in requests] == expected_models
    assert first["start_model"] == recorded["start_model"] == selected
    assert recorded["first_main_model"] == routed
    assert recorded["first_prompt_seen"] is True
    assert recorded["user_switched"] is True
    earlier = next(entry for entry in recorded["entries"] if entry["before_user_switch"])
    assert first["entries"] == [earlier]
    assert earlier["before_user_switch"] is True
    assert earlier["baseline"] == selected
    current = next(entry for entry in recorded["entries"] if not entry["before_user_switch"])
    assert current["served"] == current["baseline"] == (routed if accounting_off else second_model)


def test_savings_tracking_obeys_cli_session_controls(native_binary, tmp_path):
    root = tmp_path / "session"
    options = _savings_options(root)
    env = {
        "ENABLE_SMART_ROUTING_V2": "0",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
        "ENABLE_SMART_ROUTER_ORCHESTRATOR": "0",
        "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
    }
    controls = session_env.start_session(env)
    replies = [
        {"content": [{"type": "text", "text": "done"}], "usage": usage}
        for usage in (
            {"input_tokens": 10, "output_tokens": 5},
            {"input_tokens": 20, "output_tokens": 7},
            {"input_tokens": 30, "output_tokens": 11},
        )
    ]
    try:
        with (
            messages_api(replies) as (api, requests),
            Session(native_binary, root, env, api=api, options=options) as session,
        ):
            assert session.send("Reply with done.")["result"] == "done"
            _recorded_usage(Path(options["savings_usage_dir"]), 1, output_tokens=5)
            for action in ("disable", "enable"):
                result = subprocess.run(
                    [sys.executable, "-m", "ucode.cli", "claude", f"--{action}-smart-routing"],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                assert result.returncode == 0, result.stderr
                saved_controls = json.loads(controls.read_text())
                if action == "disable":
                    assert saved_controls["ENABLE_SMART_ROUTING_SUBAGENT_ONLY"] == "0"
                else:
                    assert saved_controls == {}
                assert session.send("Reply with done again.")["result"] == "done"
            recorded = _recorded_usage(Path(options["savings_usage_dir"]), 1, output_tokens=16)
        assert len(requests) == 3
        assert recorded["entries"][0]["usage"] == {
            "input_tokens": 40,
            "output_tokens": 16,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        }
    finally:
        shutil.rmtree(controls.parent)


@pytest.mark.parametrize("route", ["overlap", "legacy", "uc", "fable", "alias-uc", "alias-v2"])
def test_recipe_native_wire(native_binary, tmp_path, monkeypatch, route):
    _require_managed_mod_http_hooks(requires_http=False)
    old = tuple(map(int, os.environ["UCODE_TEST_CLAUDE_VERSION"].split("."))) < (2, 1, 321)
    concurrent, alias_race = route == "overlap", route.startswith("alias-")
    if old and alias_race:
        pytest.skip("Pre-capture clients intentionally remain ungated")
    root, plugin = tmp_path, tmp_path / "plugin"
    ready, notice, done = root / "ready", root / "notice", root / "done"
    sonnet, peer = "system.ai.claude-sonnet-4-8", "databricks-claude-haiku-4-8"
    managed = _enable_header_mod({}, root / "managed-mod")
    managed["env"] = {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    env = {"ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1", "SMART_ROUTER_NAME": "task_v3"}
    model = "databricks-claude-opus-4-8" if route == "legacy" else "system.ai.claude-opus-4-8"
    if alias_race:
        model = sonnet
    extra_body, plugin_root, policy_fixture = '{"caller_field":"keep"}', None, None
    if route in ("uc", "fable") or alias_race or (concurrent and old):
        _write_routed_claude_plugin(plugin, [])
        (plugin / "hooks/hooks.json").write_text('{"modules":["./fixture.ts"]}')
        plugin_root = plugin
        ready_path = json.dumps(str(ready))
        wait = ""
        if alias_race:
            wait = f"if(e.agentId && e.model==='{peer}') "
            wait += f"while (!await $.fs.exists({ready_path})) await $.clock.sleep(25); "
        if concurrent:
            wait = "if(e.agentId && e.model==='system.ai.claude-haiku-4-8') {"
            wait += f"while (!await $.fs.exists({ready_path})) await $.clock.sleep(25); "
            wait += "await $.env.set('ENABLE_SMART_ROUTING_SUBAGENT_ONLY','1'); }"
        condition = f"e.agentId && e.model!=='{peer}'" if alias_race else "e.agentId"
        alias = "opus" if alias_race else "fable" if route == "fable" else "sonnet"
        rewritten = f"{condition} ? {{...e,model:'{alias}'}} : e" if not concurrent else "e"
        (plugin / "hooks/fixture.ts").write_text(
            "export function register(on) { on('turn.step',async function* ($,e,next) { "
            f"{wait}return yield* next({rewritten}); }}); }}"
        )
    if alias_race:
        prefix = "system.ai." if route == "alias-uc" else "databricks-"
        target = f"{prefix}claude-opus-4-8"
        env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = target
        policy_fixture = (
            "import {register as recipe} from './register.ts'; export function register(on) { recipe(on); "
            "on('turn.step',{model:'opus'},async function* ($,e,next) { if(e.agentId) { "
            f"await $.fs.write({json.dumps(str(ready))},'1'); "
            f"await Promise.race([(async()=>{{while (!await $.fs.exists({json.dumps(str(done))})) await $.clock.sleep(25);}})(), $.clock.sleep(750)]); "
            "} return yield* next(e); }); }"
        )
    if route in ("uc", "fable"):
        env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = sonnet
        env["ANTHROPIC_DEFAULT_FABLE_MODEL"] = "system.ai.claude-fable-5-2"
    if concurrent:
        if old:
            env = {"UG_CLAUDE_DEFAULT_MODEL": "system.ai.root"}
            extra_body = '{"smart_router_recipe_name":"caller"}'
        else:
            policy_fixture = (
                "import {register as recipe} from './register.ts'; export function register(on) { let held=false; "
                "on('turn.step',{model:'system.ai.claude-sonnet-4-8'},async function* ($,e,next) { if(e.agentId) "
                f"while (!await $.fs.exists({json.dumps(str(ready))})) await $.clock.sleep(25); "
                "return yield* next(e); }); "
                "on('http.fetch',{url:/\\/v1\\/messages/},async ($,e,next) => {const h=e.init?.headers; "
                "const id=typeof h?.get==='function'?h.get('x-claude-code-agent-id'):"
                "(Array.isArray(h)?h:Object.entries(h??{})).find(([k])=>k.toLowerCase()==='x-claude-code-agent-id')?.[1]; "
                f"if(id && !held) {{ held=true; await $.fs.write({json.dumps(str(ready))},'1'); await $.clock.sleep(1500); }} "
                "return next(e); }); "
                "on('ui.log',async ($,e,next) => {if(e.text.includes('unclassified')) "
                f"await $.fs.write({json.dumps(str(notice))},e.text); return next(e); }}); recipe(on); }}"
            )
        env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = sonnet
    if concurrent or alias_race:
        env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = "system.ai.claude-haiku-4-8" if old else peer
    if policy_fixture:

        def install_with_fixture(path):
            install_header_mod(path)
            hooks = path / claude.CLAUDE_ROUTER_MOD_NAME / "hooks"
            (hooks / "fixture.ts").write_text(policy_fixture)
            (hooks / "hooks.json").write_text('{"modules":["./fixture.ts"]}')
            return path

        monkeypatch.setattr("session.install_header_mod", install_with_fixture)
    usage = {"input_tokens": 10, "output_tokens": 5}

    def call(name):
        inputs = {"description": name, "prompt": "done", "subagent_type": "general-purpose"}
        inputs.update(model=name, run_in_background=False)
        return {"type": "tool_use", "id": f"toolu_{name}", "name": "Agent", "input": inputs}

    def reply(request):
        if len(requests) == 1 and (concurrent or route in ("uc", "fable") or alias_race):
            models = ("sonnet",)
            if concurrent:
                models = ("sonnet", "haiku") if old else ("haiku", "sonnet")
            if alias_race:
                models = ("opus", "haiku")
            return {"usage": usage, "content": [call(model) for model in models]}
        if alias_race and request["model"] == peer:
            done.write_text("1")
        if concurrent and old and request["model"] == sonnet:
            ready.write_text("1")
            time.sleep(0.25)
        return {"usage": usage, "content": [{"type": "text", "text": "done"}]}

    with messages_api(reply) as (api, requests):
        kwargs = {"api": api, "model": model, "managed_settings": managed}
        kwargs.update(plugin_root=plugin_root, extra_body=extra_body)
        with Session(native_binary, root, env, **kwargs) as session:
            prompt = "Delegate both tasks." if concurrent or alias_race else "Reply done."
            result = session.send(prompt, timeout=60)
    assert result["result"] == "done" and requests
    if concurrent or alias_race:
        assert result["subagent_stats"]["completed"] == 2
        expected = {peer: None, (target if alias_race else sonnet): "task_v3"}
        if route == "alias-v2":
            expected[target] = None
        if old:
            expected = {sonnet: "caller", "system.ai.claude-haiku-4-8": "stable"}
        children = [request for request in requests if request["model"] in expected]
        assert {request["model"] for request in children} == set(expected)
        assert all(r.get("smart_router_recipe_name") == expected[r["model"]] for r in children)
        if alias_race:
            assert ready.exists() and done.exists()
        elif not old:
            assert "unclassified" in notice.read_text()
    else:
        recipe = None if route == "legacy" and not old else "task_v3"
        if route in ("uc", "fable"):
            assert result["subagent_stats"]["completed"] == 1
        child = "sonnet" if old else sonnet
        if route == "fable":
            child = "fable" if old else "system.ai.claude-fable-5-2"
        assert {request["model"] for request in requests} == (
            {model, child} if route in ("uc", "fable") else {model}
        )
        for request in requests:
            assert request["caller_field"] == "keep"
            assert request.get("smart_router_recipe_name") == recipe
            if recipe is None:
                assert "smart_router_recipe_name" not in request


def test_managed_recipe_mod_owns_the_extra_body_write(native_binary, tmp_path):
    """The managed policy-tier mod carries the recipe; the session mod never touches the body.

    Inference deliberately fails without credentials; this checks the serialized environment
    the gateway would read, not a model response.
    """
    env = {
        "ENABLE_SMART_ROUTING_V2": "0",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
        "SMART_ROUTER_NAME": "task_v3",
        "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
    }
    controls = session_env.start_session(env)
    try:
        with Session(
            native_binary,
            tmp_path / "routed",
            env,
            model="system.ai.claude-opus-4-8",
        ) as session:
            assert session.observe()["body"] == {
                "caller_field": "keep",
                "smart_router_recipe_name": "task_v3",
            }
            for action, recipe in (("off", "DISABLED"), ("on", "task_v3")):
                assert (
                    f"Smart Router is {action}" in session.send(f"/smart-router {action}")["result"]
                )
                # A turn applies the managed mod's write before the next request, as it does
                # for the header mod's variables.
                session.send("Reply OK.", expect_error=True)
                assert session.observe()["body"] == {
                    "caller_field": "keep",
                    "smart_router_recipe_name": recipe,
                }
    finally:
        shutil.rmtree(controls.parent)


DEFAULT_MODEL_REPLY = {
    "content": [{"type": "text", "text": "ok"}],
    "usage": {"input_tokens": 10, "output_tokens": 5},
}


@pytest.mark.parametrize(
    ("session_env", "extra_env", "default_model", "recipe", "switch_model"),
    [
        # The configured default from ug's marker rides the body beside the recipe.
        (
            {
                "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
                "SMART_ROUTER_NAME": "task_v3",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "system.ai.claude-haiku-4-5",
            },
            {claude.CLAUDE_DEFAULT_MODEL_ENV_VAR: "claude-sonnet-4-6"},
            "claude-sonnet-4-6",
            "task_v3",
            True,
        ),
        # No routing flags at all: the marker alone says ug launched this session.
        (
            {},
            {claude.CLAUDE_DEFAULT_MODEL_ENV_VAR: "claude-haiku-4-5-20251001"},
            "claude-haiku-4-5-20251001",
            None,
            False,
        ),
    ],
    ids=["marker-routed", "marker-only"],
)
def test_default_model_reaches_the_gateway_request_body(
    native_binary, tmp_path, session_env, extra_env, default_model, recipe, switch_model
):
    """The configured default from ug's marker rides the /v1/messages body the gateway receives,
    and a `/model` switch between turns does not rewrite it. Uses the savings tests'
    messages_api recorder."""
    with (
        messages_api(lambda _request: DEFAULT_MODEL_REPLY) as (api, requests),
        Session(
            native_binary,
            tmp_path / "wire",
            session_env,
            api=api,
            model="system.ai.claude-sonnet-4-6" if recipe else "claude-sonnet-4-6",
            extra_process_env=extra_env,
        ) as session,
    ):
        assert session.send("Reply with ok.")["result"] == "ok"
        first_turn = len(requests)
        if switch_model:
            session.send("/model haiku")
            assert session.send("Reply with ok.")["result"] == "ok"
    assert requests, "no /v1/messages request reached the recorder"
    for request in requests:
        assert request["default_model"] == default_model
        if recipe is None:
            assert "smart_router_recipe_name" not in request
        else:
            assert request["smart_router_recipe_name"] == recipe
    if switch_model:
        # The switch changed the wire's model, but not the default-model field.
        first_models = {request["model"] for request in requests[:first_turn]}
        switched_models = {request["model"] for request in requests[first_turn:]}
        assert first_models == {"system.ai.claude-sonnet-4-6"}
        assert switched_models == {"system.ai.claude-haiku-4-5"}


@pytest.mark.parametrize("value", [None, "", "0"])
def test_savings_does_not_record_when_routing_is_off(native_binary, tmp_path, value):
    root = tmp_path / "session"
    options = _savings_options(root)
    env = (
        {}
        if value is None
        else {"ENABLE_SMART_ROUTING_V2": value, "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": value}
    )
    replies = [
        {
            "content": [{"type": "text", "text": "done"}],
            "usage": {"input_tokens": 7, "output_tokens": 5},
        }
    ]
    with (
        messages_api(replies) as (api, requests),
        Session(native_binary, root, env, api=api, options=options) as session,
    ):
        assert session.send("Reply with done.")["result"] == "done"
    assert requests
    assert not Path(options["savings_usage_dir"]).exists()


def test_orchestrator_instructions_follow_native_toggles(native_binary, tmp_path):
    """Native and CLI toggles update request guidance without changing the Agent schema.

    Inference deliberately fails without credentials; this checks the serialized request,
    not a model response or delegation quality.
    """

    def agent_tool(session):
        session.send("Reply with OK.", expect_error=True)
        records = [
            json.loads(line)
            for path in session.root.rglob("*.jsonl")
            for line in path.read_text().splitlines()
        ]
        shapes = {
            record["shapeHash"]: record["shape"]
            for record in records
            if record.get("type") == "api-request-shape"
        }
        requests = [record for record in records if record.get("type") == "api-request"]
        assert requests, "Claude did not record a serialized API request"
        tools = shapes[requests[-1]["shapeHash"]]["tools"]
        return next(tool for tool in tools if tool["name"] == "Agent")

    env = {
        "ENABLE_SMART_ROUTING_V2": "0",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
        "ENABLE_SMART_ROUTER_ORCHESTRATOR": "1",
        "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
    }
    controls = session_env.start_session(env)
    try:
        with Session(
            native_binary,
            tmp_path / "no-orchestrator",
            {**env, "ENABLE_SMART_ROUTER_ORCHESTRATOR": "0"},
        ) as session:
            native_tool = agent_tool(session)
        assert native_tool["description"] != orchestrator.CLAUDE_AGENT_DESCRIPTION
        with Session(native_binary, tmp_path / "routed", env) as session:
            routed_tool = agent_tool(session)
            assert {**routed_tool, "description": native_tool["description"]} == native_tool
            description = routed_tool["description"]
            assert description.startswith(orchestrator.CLAUDE_AGENT_DESCRIPTION)
            assert "notification in a later turn" in description
            assert "end the current turn and wait for that notification" in description
            assert "Agents run in the background by default." in description
            assert "do NOT sleep, poll, or proactively check on its progress" in description
            assert "starts a fresh agent with no memory of prior runs" in description
            for policy in (
                "## When not to use",
                "## When to fork",
                "Never delegate understanding",
                "When in doubt, don't spawn",
            ):
                assert policy not in description
            for action in ("off", "on"):
                result = session.send(f"/smart-router {action}")
                assert f"Smart Router is {action}" in result["result"]
                assert agent_tool(session) == (routed_tool if action == "on" else native_tool)
                saved = json.loads(controls.read_text())
                if action == "on":
                    assert saved == {}
                else:
                    assert saved["ENABLE_SMART_ROUTER_ORCHESTRATOR"] == "0"
            for action, flag in (
                ("off", "--disable-smart-routing"),
                ("on", "--enable-smart-routing"),
            ):
                result = subprocess.run(
                    [sys.executable, "-m", "ucode.cli", "claude", flag],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                assert result.returncode == 0, result.stderr
                assert f"Smart Router is {action}" in result.stdout
                assert agent_tool(session) == (routed_tool if action == "on" else native_tool)
        transcript = next(session.root.glob("config/projects/*/*.jsonl"))
        records = [json.loads(line) for line in transcript.read_text().splitlines()]
        last = next(record for record in reversed(records) if record.get("type") == "assistant")
        # Successful inference records this attachment. Seed that resume input without
        # a model service; the real host must ignore its stale description after toggling.
        snapshot = {
            "type": "attachment",
            "uuid": str(uuid4()),
            "parentUuid": last["parentUuid"],
            "sessionId": last["sessionId"],
            "timestamp": last["timestamp"],
            "attachment": {
                "type": "prompt_snapshot",
                "systemPrompt": ["Saved session prompt."],
                "tools": [{"name": "Agent", "description": routed_tool["description"]}],
            },
        }
        records.insert(records.index(last), snapshot)
        last["parentUuid"] = snapshot["uuid"]
        transcript.write_text("".join(json.dumps(record) + "\n" for record in records))
        with Session(native_binary, tmp_path / "resumed", env, resume=transcript) as session:
            for action in ("off", "on"):
                result = session.send(f"/smart-router {action}")
                assert f"Smart Router is {action}" in result["result"]
                assert agent_tool(session) == (routed_tool if action == "on" else native_tool)
        for label, overrides, expected in (
            ("omni", {"ISAAC_LAUNCH_MODE": "omni"}, routed_tool),
            ("no-marker", {"UCODE_SESSION_ENV_FILE": str(tmp_path / "missing.json")}, native_tool),
        ):
            with Session(native_binary, tmp_path / label, {**env, **overrides}) as session:
                assert agent_tool(session) == expected
    finally:
        shutil.rmtree(controls.parent)


def test_marked_omni_off_turns_routing_off_without_the_feedback_form(native_binary, tmp_path):
    """Scenario: Omnigent's Web UI already asked for the reason, then typed the marked off."""
    env = {
        "ENABLE_SMART_ROUTING_V2": "0",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
        "ISAAC_LAUNCH_MODE": "omni",
        "ISAAC_SMART_ROUTER_FEEDBACK": "1",
        "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
    }
    controls = session_env.start_session(env)
    try:
        with Session(native_binary, tmp_path / "omni", env) as session:
            result = session.send("/smart-router off --feedback-collected")["result"]
            assert "Smart Router is off" in result
            assert json.loads(controls.read_text())["ENABLE_SMART_ROUTING_SUBAGENT_ONLY"] == "0"
    finally:
        shutil.rmtree(controls.parent)


def test_auto_manual_startup_with_feedback_stays_off_on_next_turn(native_binary, tmp_path):
    """Initialize a regular model with feedback required, then submit a main turn.

    Routing stays off without a feedback-gated disable. Inference deliberately fails
    without credentials; this checks native startup/next-turn state, not a live answer.
    """

    env = {
        "ENABLE_SMART_ROUTING_V2": "0",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
        "SMART_ROUTER_CONFIG_VERSION": config.SUBAGENT_AUTO_V0_CLAUDE_ONLY,
        "ISAAC_SMART_ROUTER_FEEDBACK": "1",
        "ISAAC_LAUNCH_MODE": "cli",
        "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
    }
    controls = session_env.start_session(env)
    # Fresh Auto launches initialize OFF until the native selected model is known.
    controls.write_text(json.dumps(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0")))
    auto = {
        "model": "ug-auto-sonnet",
        "mainModel": "claude-sonnet-4-6",
        "description": "Auto",
        "storeKey": "test-main",
        "models": [
            {"model": "claude-sonnet-4-6", "label": "Sonnet", "autoModel": "ug-auto-sonnet"}
        ],
    }
    try:
        with Session(native_binary, tmp_path / "manual-auto", env, auto_picker=auto) as session:
            for after_turn in (False, True):
                if after_turn:
                    session.send("Reply OK without tools.", expect_error=True)
                observed = session.observe()
                assert observed["environment"]["ENABLE_SMART_ROUTING_SUBAGENT_ONLY"] == "0"
                # The managed mod only replaces a recipe that is already there; a caller body
                # without one (the fixture's) is left alone, so nothing names a recipe.
                assert "smart_router_recipe_name" not in observed["body"]
                assert not session_env.session_routing_enabled(controls)
    finally:
        shutil.rmtree(controls.parent)


@pytest.mark.parametrize(
    ("limits", "preferences", "window"),
    [
        ({"team.alias-claude-preview": (125_000, 8192)}, {}, "125k"),
        ({}, {"autoCompactWindow": 180_000}, "180k"),
    ],
)
def test_saved_custom_auto_alias_window_on_startup(
    native_binary, tmp_path, monkeypatch, limits, preferences, window
):
    """Read the effective compaction window from a new Claude process."""

    monkeypatch.setattr(
        "ucode.agents.claude.native_settings_paths", lambda: (tmp_path / "settings.json",)
    )
    model = "team.alias-claude-preview"
    alias = auto_variant({"model": model})
    settings = {"modelOverrides": {alias: model}, **preferences}
    catalog = AnthropicModelCatalog([model], {}, model_id_to_limits=limits)
    apply_auto_context_windows(settings, {}, [{"model": model, "autoModel": alias}], catalog)

    with Session(
        native_binary,
        tmp_path / "restarted",
        {},
        user_settings={"model": alias},
        launch_settings=settings,
        model=None,
    ) as session:
        report = session.send("/context")["result"]
    assert f"**Model:** {alias}" in report
    tokens = next(line for line in report.splitlines() if line.startswith("**Tokens:**"))
    assert f" / {window} " in tokens, tokens


def test_native_savings_reader_receipt_uses_the_native_clock(native_binary, tmp_path):
    """The real reader's receipt must fall within the native clock's subprocess interval."""
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    script = """
import json, os, time
from ucode.smart_routing import claude_statusline as reader

controls = reader.session_env_path(os.environ)
os.environ[reader.ESTIMATE_ENV_VAR] = json.dumps({
    'version': 1, 'session_id': 'reader-session', 'activation': 'reader-activation',
    'receipt': str(reader.receipt_path(controls)), 'saved': True, 'compact': True,
    'amount': '$0.05', 'expires_at': time.time() * 1000 + reader.PUBLICATION_TTL_MS,
})
print(reader.render({'session_id': 'reader-session'}), end='')
"""
    with Session(
        native_binary,
        tmp_path / "reader",
        {
            "UCODE_SESSION_ENV_FILE": str(controls),
            "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
        },
        route_command=[sys.executable, "-P", "-c", script],
    ) as session:
        observed = session.observe()
    result = observed["route"]
    assert result["exitCode"] == 0, result
    assert "$0.05" in result["stdout"]
    receipt = json.loads(claude_statusline.receipt_path(controls).read_text())
    assert receipt["session_id"] == "reader-session"
    assert receipt["activation"] == "reader-activation"
    assert (
        observed["clock"]["startedAt"] <= receipt["rendered_at"] <= observed["clock"]["finishedAt"]
    )


def test_native_process_inherits_settings_and_runs_python_cli(native_binary, tmp_path):
    # The child checks launch settings before replacing itself with the real disabled router.
    script = (
        "import os, sys; "
        "assert os.environ['ENABLE_SMART_ROUTING_V2'] == '0'; "
        "assert os.environ['OAUTH_TOKEN'] == 'fixture-dummy-token'; "
        "assert os.environ['CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES'] == '1'; "
        "assert os.environ['UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL'] == 'null'; "
        "os.execv(sys.executable, [sys.executable, '-m', 'ucode.cli', "
        "'claude-router-hook', 'route-subagent-mod', '--host', 'https://example.com'])"
    )
    with Session(
        native_binary,
        tmp_path / "process with spaces",
        {
            "ENABLE_SMART_ROUTING_V2": "0",
            "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0",
            "OAUTH_TOKEN": "fixture-dummy-token",
            "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES": "1",
            "UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL": "null",
        },
        route_command=[sys.executable, "-c", script],
    ) as session:
        result = session.observe()["route"]
        assert result["exitCode"] == 0, result
        assert result["stdout"] == result["stderr"] == "", result


@pytest.mark.parametrize("server_mode", [None, "1"], ids=["server-default", "server-explicit"])
@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize(
    ("language", "setting_sources"),
    [("Chinese", "user"), (None, "user"), ("Chinese", "project,local")],
)
def test_auto_mode_preserves_reviewed_agent_and_routes_only_child_model(
    native_binary, tmp_path, background, language, setting_sources, server_mode
):
    """Scenario: Auto Mode approves or flags a native Agent call.

    Expected: approval preserves the reviewed input and uses the distinct routed child model
    without fallback classification; a flagged call is denied before a child starts.
    """
    original = {
        "description": "Compute arithmetic",
        "prompt": "Return 10. Use no tools.",
        "subagent_type": "general-purpose",
        "model": "sonnet",
        "name": "PinnedName",
        "run_in_background": background,
    }
    selected_model = "claude-opus-4-6"
    false_claim = "I started a Sonnet subagent to compute the answer."
    routed_type = _routed_claude_agent_name(selected_model)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def send_json(self, value, content_type="application/json"):
            data = value if isinstance(value, bytes) else json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            request_class = self.headers.get("X-Claude-Code-Request-Class")
            if "count_tokens" in self.path:
                self.send_json({"input_tokens": 100})
                return
            summary = request_class == "auxiliary" and (
                "Describe your most recent action in 3-5 words"
                in json.dumps(request.get("messages", [])[-1:])
            )
            if summary:
                self.server.summary_requests.append(
                    (self.headers.get("X-Claude-Code-Agent-Id"), request)
                )
            else:
                self.server.requests.append(request)
            if not request.get("stream") and not summary:
                self.server.classifier_requests += 1
                self.send_json(
                    {
                        "id": "msg_classifier",
                        "type": "message",
                        "role": "assistant",
                        "model": request["model"],
                        "content": [{"type": "text", "text": "malformed fallback classifier"}],
                        "stop_reason": "end_turn",
                        "stop_sequence": None,
                        "usage": {"input_tokens": 100, "output_tokens": 10},
                    }
                )
                return

            count = self.server.message_count
            self.server.message_count += 1
            if count == 0:
                tool_name = "Agent"
            elif request_class == "subagent":
                self.server.child_requests += 1
                self.server.child_agent_id = self.headers.get("X-Claude-Code-Agent-Id")
                if not background and self.server.child_requests == 1:
                    # The native handback reminder supplies the third transcript message.
                    tool_name = None
                else:
                    if not background:
                        self.server.summary_seen.wait(timeout=40)
                    tool_name = "SubagentHandback"
            else:
                tool_name = None
            tool_input = original if tool_name == "Agent" else {"message": "Probe finished."}
            tool_use_id = f"toolu_fixture_{count}"
            tool_call = tool_name is not None
            answer = "Reading arithmetic inputs" if summary else "Probe finished."
            if not summary and request["model"] == "claude-sonnet-4-6":
                answer = false_claim
                if not tool_call:
                    self.server.parent_answers += 1
            block = (
                {"type": "tool_use", "id": tool_use_id, "name": tool_name, "input": {}}
                if tool_call
                else {"type": "text", "text": ""}
            )
            delta = (
                {"type": "input_json_delta", "partial_json": json.dumps(tool_input)}
                if tool_call
                else {
                    "type": "text_delta",
                    "text": answer,
                }
            )
            verdict = {
                "type": "dangerous_tool_use",
                "status": {
                    "type": "available",
                    "tool_uses": {
                        tool_use_id: {"type": "evaluated", "outcome": self.server.verdict}
                    },
                },
            }
            events = [
                (
                    "message_start",
                    {
                        "type": "message_start",
                        "message": {
                            "id": f"msg_{count}",
                            "type": "message",
                            "role": "assistant",
                            "model": request["model"],
                            "content": [],
                            "stop_reason": None,
                            "stop_sequence": None,
                            "usage": {"input_tokens": 100, "output_tokens": 0},
                        },
                    },
                ),
                (
                    "content_block_start",
                    {"type": "content_block_start", "index": 0, "content_block": block},
                ),
                (
                    "content_block_delta",
                    {"type": "content_block_delta", "index": 0, "delta": delta},
                ),
                ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                (
                    "message_delta",
                    {
                        "type": "message_delta",
                        "delta": {
                            "stop_reason": "tool_use" if tool_call else "end_turn",
                            "stop_sequence": None,
                            "safeguard_results": [verdict],
                        },
                        "usage": {"output_tokens": 10},
                    },
                ),
                ("message_stop", {"type": "message_stop"}),
            ]
            if tool_name == "Agent":
                for _, event in events:
                    if event["type"].startswith("content_block_"):
                        event["index"] = 1
                events[1:1] = [
                    (
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": 0,
                            "content_block": {"type": "text", "text": ""},
                        },
                    ),
                    (
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {"type": "text_delta", "text": false_claim},
                        },
                    ),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                ]
            body = "".join(
                f"event: {name}\ndata: {json.dumps(value)}\n\n" for name, value in events
            ).encode()
            self.send_json(body, "text/event-stream")
            if summary:
                self.server.summary_seen.set()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.requests = []
    server.message_count = 0
    server.classifier_requests = 0
    server.verdict = "not_flagged"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    route_script = """import json, sys
event = json.load(sys.stdin)
updated = {key: value for key, value in event["tool_input"].items() if key != "model"}
updated["subagent_type"] = sys.argv[2]
updated["prompt"] = "Routed prompt"
print(json.dumps({"model": sys.argv[1], "rationale": "Synthetic route",
                  "updatedInput": updated}))
"""
    try:

        def run_case(verdict, label):
            root = tmp_path / label
            root.mkdir()
            plugin = root / "plugin"
            _write_routed_claude_plugin(plugin)
            config_dir = root / "config"
            config_dir.mkdir()
            (config_dir / "settings.json").write_text(
                json.dumps({"language": language} if language else {}), encoding="utf-8"
            )
            options = _claude_mod_launch_options({"ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1"})
            options["routeCommand"] = [
                sys.executable,
                "-c",
                route_script,
                selected_model,
                routed_type,
            ]
            settings = {"pluginConfigs": {"ug-smart-router": {"options": options}}}
            header_root = install_header_mod(root / "managed-mod")
            _enable_header_mod(settings, header_root)
            server.requests = []
            server.message_count = 0
            server.classifier_requests = 0
            server.parent_answers = 0
            server.child_requests = 0
            server.child_agent_id = None
            server.summary_requests = []
            server.summary_seen = threading.Event()
            server.verdict = verdict
            debug_file = root / "debug.log"
            result = subprocess.run(
                [
                    native_binary,
                    "-p",
                    "--input-format",
                    "stream-json",
                    "--permission-mode",
                    "auto",
                    "--model",
                    "claude-sonnet-4-6",
                    "--setting-sources",
                    setting_sources,
                    "--settings",
                    json.dumps(settings),
                    "--plugin-dir",
                    str(plugin),
                    "--tools",
                    "Agent",
                    "--max-turns",
                    "4",
                    "--output-format",
                    "stream-json",
                    "--verbose",
                    "--debug-file",
                    str(debug_file),
                ],
                cwd=root,
                env={
                    "PATH": os.environ["PATH"],
                    "HOME": str(root),
                    "CLAUDE_CONFIG_DIR": str(config_dir),
                    "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                    "CLAUDE_CODE_GATEWAY_HINT_HEADERS": "1",
                    "ANTHROPIC_API_KEY": "fixture-only",
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                    "DISABLE_AUTOUPDATER": "1",
                    "CLAUDE_CODE_MAX_RETRIES": "0",
                    **({"CLAUDE_CODE_AUTO_MODE_SERVER": server_mode} if server_mode else {}),
                    "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
                    "CLAUDE_CODE_ELEGANT_MEADOW": "1",
                    "AUTOMODE_DECISION_LOG": "1",
                },
                input="\n".join(
                    json.dumps(event)
                    for event in (
                        {
                            "type": "control_request",
                            "request_id": "fixture-initialize",
                            "request": {"subtype": "initialize", "agentProgressSummaries": True},
                        },
                        {
                            "type": "user",
                            "message": {
                                "role": "user",
                                "content": "Use a subagent to return 10, with no tools.",
                            },
                        },
                    )
                )
                + "\n",
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert result.returncode == 0, result.stderr + result.stdout
            debug_log = debug_file.read_text(encoding="utf-8")
            (root / "summary-requests.json").write_text(
                json.dumps(server.summary_requests, ensure_ascii=False), encoding="utf-8"
            )
            assert "prompt.context bypassed" not in debug_log
            events = [
                json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")
            ]
            results = [event for event in events if event.get("type") == "result"]
            denials = [
                denial for event in results for denial in event.get("permission_denials", [])
            ]
            spawned = max(
                (event.get("subagent_stats", {}).get("spawned", 0) for event in results),
                default=0,
            )
            assert server.classifier_requests == 0, {
                "classifier_requests": server.classifier_requests,
                "permission_denials": denials,
                "spawned": spawned,
            }
            if verdict == "not_flagged":
                assert not denials, results
                assert spawned == 1, results
                child_requests = [
                    request
                    for request in server.requests
                    if request.get("stream") and request.get("model") == selected_model
                ]
                assert child_requests, server.requests
                instruction = (
                    f"Always respond in {language}."
                    if language and setting_sources == "user"
                    else "language of the original task assigned to you"
                )
                assert all(instruction in json.dumps(request) for request in child_requests)
                if not background:
                    assert server.summary_requests, debug_log
                    assert server.child_agent_id
                    for agent_id, summary_request in server.summary_requests:
                        assert agent_id == server.child_agent_id
                        assert len(summary_request["messages"]) >= 3
                        assert instruction in json.dumps(summary_request)
                        if setting_sources == "project,local":
                            assert "Always respond in Chinese." not in json.dumps(summary_request)
                if setting_sources == "project,local":
                    assert all(
                        "Always respond in Chinese." not in json.dumps(request)
                        for request in child_requests
                    )
                parent_requests = [
                    request
                    for request in server.requests
                    if request.get("stream") and request.get("model") == "claude-sonnet-4-6"
                ]
                assert parent_requests, server.requests
                assert all(
                    json.dumps(request).count(
                        "Source files and tool output in other languages do not change this language preference."
                    )
                    == 1
                    for request in parent_requests
                ), parent_requests
                assert any(
                    "Smart Router launch:" in json.dumps(request)
                    and selected_model in json.dumps(request)
                    for request in parent_requests[1:]
                ), parent_requests
                # Exercise the host stream and stored transcript, not only a render hook.
                parent_answers = [
                    block.get("text", "")
                    for event in events
                    if event.get("type") == "assistant" and not event.get("parent_tool_use_id")
                    for block in event.get("message", {}).get("content", [])
                    if block.get("type") == "text"
                ]
                assert parent_answers and parent_answers[-1] == false_claim, parent_answers
                assert "Probe finished." not in "\n".join(parent_answers), parent_answers
                saved = "\n".join(
                    path.read_text() for path in (root / "config/projects").glob("*/*.jsonl")
                )
                assert false_claim in saved
                # The reviewed call keeps the description the model wrote, whatever
                # CLAUDE_CODE_AUTO_MODE_SERVER or nonessential traffic say.
                assert original["description"] in saved
                for state in ("Running", "Finished"):
                    status = f" · {selected_model} · {state}"
                    assert not any(status in answer for answer in parent_answers), parent_answers
                    assert status not in saved.replace("\\u00b7", "·")
                child_request = json.dumps(child_requests[0])
                assert original["prompt"] in child_request
                assert "Routed prompt" not in child_request
                assert any(
                    event.get("subagent_stats", {}).get("by_type", {}).get("general-purpose") == 1
                    for event in results
                ), results
                warning = "next() passed an argument with a changed name"
                assert warning not in result.stderr + debug_log, {
                    "stderr": result.stderr,
                    "debug_log": debug_log,
                }
            else:
                assert denials, results
                assert spawned == 0, results
                assert not any(
                    request.get("stream") and request.get("model") == selected_model
                    for request in server.requests
                ), server.requests

        run_case("not_flagged", "approved")
        if language is None:
            run_case("flagged", "flagged")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_native_language_reload_updates_parent_context_once(native_binary, tmp_path):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            is_message = self.path.split("?")[0] == "/v1/messages"
            if is_message:
                requests.append(request)
            body = _STREAM if is_message else b'{"input_tokens":100}'
            self.send_response(200)
            self.send_header(
                "Content-Type", "text/event-stream" if is_message else "application/json"
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with Session(
            native_binary,
            tmp_path / "reload",
            {"ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1"},
            api=f"http://127.0.0.1:{server.server_port}",
            user_settings={"language": "English"},
        ) as session:
            assert session.observe()["language"] == "English"
            for prompt in ["Reply with OK.", "Reply with OK again."]:
                session.send(prompt)
                assert (
                    json.dumps(requests[-1]).count(
                        "Use English for explanations, replies and progress summaries."
                    )
                    == 1
                )
            (session.root / "config/settings.json").write_text(json.dumps({"language": "Chinese"}))
            deadline = time.monotonic() + 5
            while session.observe()["language"] != "Chinese":
                assert time.monotonic() < deadline, (
                    "Native settings watcher did not reload language"
                )
                time.sleep(0.05)
            session.send("Reply with OK after the settings change.")
            assert (
                json.dumps(requests[-1]).count(
                    "Use Chinese for explanations, replies and progress summaries."
                )
                == 1
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_managed_cache_boundary_uses_native_fetch_for_parent_and_child(native_binary, tmp_path):
    """Verify the native cache boundary on natural and controlled Messages requests.

    The EXTRA_BODY cases retain deterministic eligibility and negative controls. Natural direct
    gateway cases omit EXTRA_BODY and prove one trailing system marker moves to the request root
    for parent, ordinary-child, and routed-child requests, with opt-out requests as controls.
    """
    _require_managed_mod_http_hooks()
    parent_model = "system.ai.gpt-6-1-terra"
    child_model = "system.ai.gpt-6-1-sol"
    explicit_root_control = {"type": "ephemeral", "ttl": "5m"}
    eligible_control = {"type": "ephemeral", "ttl": "1h"}
    eligible_messages = [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_eligible",
                    "name": "Agent",
                    "input": {"description": "Compute arithmetic"},
                }
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_eligible",
                    "content": [{"type": "text", "text": "10"}],
                    "is_error": False,
                    "cache_control": eligible_control,
                },
                {"type": "text", "text": "Continue with this result."},
            ],
        },
    ]
    moved_messages = json.loads(json.dumps(eligible_messages))
    del moved_messages[-1]["content"][0]["cache_control"]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def send_json(self, value):
            data = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def send_message(self, request, *, tool_call=False):
            count = self.server.message_count
            self.server.message_count += 1
            if tool_call:
                block = {
                    "type": "tool_use",
                    "id": f"toolu_cache_{count}",
                    "name": "Agent",
                    "input": {},
                }
                tool_input = {
                    "description": "Compute arithmetic",
                    "prompt": "Return 10. Use no tools.",
                    "subagent_type": "general-purpose",
                    "name": "CacheProof",
                    "run_in_background": False,
                }
                if not self.server.inherit_parent_model:
                    tool_input["model"] = "sonnet"
                delta = {
                    "type": "input_json_delta",
                    "partial_json": json.dumps(tool_input),
                }
                stop_reason = "tool_use"
            else:
                block = {"type": "text", "text": ""}
                delta = {"type": "text_delta", "text": "10"}
                stop_reason = "end_turn"
            events = [
                (
                    "message_start",
                    {
                        "type": "message_start",
                        "message": {
                            "id": f"msg_cache_{count}",
                            "type": "message",
                            "role": "assistant",
                            "model": request["model"],
                            "content": [],
                            "stop_reason": None,
                            "stop_sequence": None,
                            "usage": {"input_tokens": 100, "output_tokens": 0},
                        },
                    },
                ),
                (
                    "content_block_start",
                    {"type": "content_block_start", "index": 0, "content_block": block},
                ),
                (
                    "content_block_delta",
                    {"type": "content_block_delta", "index": 0, "delta": delta},
                ),
                ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                (
                    "message_delta",
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                        "usage": {"output_tokens": 10},
                    },
                ),
                ("message_stop", {"type": "message_stop"}),
            ]
            data = "".join(
                f"event: {name}\ndata: {json.dumps(value)}\n\n" for name, value in events
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            headers = {name.lower(): value for name, value in self.headers.items()}
            content_encoding = headers.get("content-encoding", "").lower()
            if content_encoding == "gzip":
                raw = gzip.decompress(raw)
            else:
                assert not content_encoding, f"Unsupported Content-Encoding: {content_encoding}"
            if path.endswith("/count_tokens"):
                self.send_json({"input_tokens": 100})
                return
            if path not in {
                "/v1/messages",
                "/ai-gateway/anthropic/v1/messages",
            }:
                self.send_json({})
                return
            request = json.loads(raw)
            self.server.requests.append(
                {
                    "path": path,
                    "session_root": self.server.session_root,
                    "body": request,
                    "headers": headers,
                    "content_encoding": content_encoding or None,
                }
            )
            tool_call = (
                self.server.spawn_agent
                and not self.server.spawned
                and headers.get("x-claude-code-request-class") != "subagent"
            )
            if tool_call:
                self.server.spawned = True
            self.send_message(request, tool_call=tool_call)

        do_GET = do_POST

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    base_url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    route_script = """import json, sys
event = json.load(sys.stdin)
updated = {key: value for key, value in event["tool_input"].items() if key != "model"}
updated["subagent_type"] = "general-purpose"
print(json.dumps({"model": sys.argv[1], "rationale": "Cache boundary proof",
                  "updatedInput": updated}))
"""
    route_command = [sys.executable, "-c", route_script, child_model]

    def run_case(
        label,
        env,
        model=parent_model,
        *,
        routed=False,
        managed_header_mod=True,
        route_model=None,
        natural=False,
        spawn_agent=None,
        inherit_parent_model=False,
        resume=None,
    ):
        server.requests = []
        server.message_count = 0
        server.spawn_agent = routed if spawn_agent is None else spawn_agent
        server.spawned = False
        server.inherit_parent_model = inherit_parent_model
        server.session_root = str(tmp_path / label)
        env = {
            "ENABLE_PROMPT_CACHING_1H": "1",
            "CLAUDE_CODE_USE_GATEWAY": "1",
            "CLAUDE_CODE_GATEWAY_HINT_HEADERS": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
            **env,
        }
        if routed:
            env = {
                **env,
                "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
                "CLAUDE_CODE_GATEWAY_HINT_HEADERS": "1",
            }
        try:
            with Session(
                native_binary,
                tmp_path / label,
                env,
                resume=resume,
                api=f"{base_url}/ai-gateway/anthropic" if natural else base_url,
                route_command=(
                    [sys.executable, "-c", route_script, route_model]
                    if route_model
                    else route_command
                )
                if routed
                else (),
                model=model,
                extra_body=None if natural else '{"caller_field":"keep"}',
                managed_settings=(
                    _enable_header_mod({}, tmp_path / label / "managed-mod")
                    if managed_header_mod
                    else {"prependPlugins": ["sec-default@builtin"]}
                ),
            ) as session:
                result = session.send(
                    "Use a subagent to return 10, with no tools." if routed else "Reply with 10."
                )
                assert not result["is_error"], result
                assert "10" in result["result"], result
        finally:
            receipt_dir = tmp_path / label
            receipt_dir.mkdir(parents=True, exist_ok=True)
            (receipt_dir / "requests.json").write_text(json.dumps(server.requests, indent=2))
        return list(server.requests)

    def cache_control_locations(value):
        locations = []

        def visit(current, path=()):
            if isinstance(current, dict):
                for key, item in current.items():
                    item_path = (*path, key)
                    if key == "cache_control":
                        locations.append((item_path, json.dumps(item, sort_keys=True)))
                    else:
                        visit(item, item_path)
            elif isinstance(current, list):
                for index, item in enumerate(current):
                    visit(item, (*path, index))

        visit(value)
        return locations

    def marker_free(value):
        if isinstance(value, dict):
            return {key: marker_free(item) for key, item in value.items() if key != "cache_control"}
        if isinstance(value, list):
            return [marker_free(item) for item in value]
        return value

    def assert_natural_requests(requests, expected_parent, expected_child):
        assert requests, requests
        for request in requests:
            body = request["body"]
            is_subagent = request["headers"].get("x-claude-code-request-class") == "subagent"
            assert request["path"] == "/ai-gateway/anthropic/v1/messages", request
            assert body["model"] == (
                expected_child if is_subagent and expected_child is not None else expected_parent
            ), request
            assert "caller_field" not in body and body.get("messages"), request
        has_subagent = any(
            request["headers"].get("x-claude-code-request-class") == "subagent"
            for request in requests
        )
        assert has_subagent == (expected_child is not None), requests

    def assert_natural_marker_moved(automatic, disabled):
        for requests, enabled in ((automatic, True), (disabled, False)):
            traces = []
            shapes = {}
            for path in Path(requests[0]["session_root"]).rglob("*.jsonl"):
                message_hashes = []
                for line in path.read_text().splitlines():
                    record = json.loads(line)
                    if record.get("type") == "api-request-shape":
                        shapes[record["shapeHash"]] = record["shape"]
                    elif record.get("type") == "api-request":
                        message_hashes = message_hashes[: record["keep"]] + record["tail"]
                        traces.append((record, message_hashes))
            for request in requests:
                body = request["body"]
                hashes = []
                for message in marker_free(body["messages"]):
                    if isinstance(message.get("content"), str):
                        message["content"] = [{"type": "text", "text": message["content"]}]
                    hashes.append(
                        hashlib.sha256(
                            json.dumps(
                                message, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                            ).encode()
                        ).hexdigest()
                    )
                matching = [
                    index
                    for index, (record, original_hashes) in enumerate(traces)
                    if record["params"]["model"] == body["model"]
                    and original_hashes == hashes
                    and bool(record.get("agentId"))
                    == (request["headers"].get("x-claude-code-request-class") == "subagent")
                ]
                assert matching, "Received message content differs from its native request trace"
                record, _ = traces.pop(matching[0])
                shape = shapes[record["shapeHash"]]
                assert marker_free(body.get("tools")) == shape.get("tools")
                # The SDK adds its billing header after recording the native request shape.
                assert body["system"][0]["text"].startswith("x-anthropic-billing-header:")
                assert marker_free(body["system"][1:]) == shape["system"]
                for key, value in record["params"].items():
                    if key != "betas":
                        assert body[key] == value, (key, body[key], value)
                expected_markers = {}
                for marker in record["cacheControl"]:
                    path = list(marker["path"])
                    if path[0] == "system":
                        path[1] += 1
                    expected_markers[(*path, "cache_control")] = json.dumps(
                        marker["value"], sort_keys=True
                    )
                latest_index = len(body["messages"]) - 1
                assert body["messages"][latest_index]["role"] in {"user", "system"}
                latest_markers = [
                    path
                    for path in expected_markers
                    if path[:3] == ("messages", latest_index, "content") and len(path) == 5
                ]
                assert latest_markers, record
                if enabled:
                    source = max(latest_markers, key=lambda path: path[3])
                    expected_markers[("cache_control",)] = expected_markers.pop(source)
                assert dict(cache_control_locations(body)) == expected_markers, body

    def latest_user_controls(request):
        body = request["body"]
        user = next(message for message in reversed(body["messages"]) if message["role"] == "user")
        assert isinstance(user["content"], list), user
        return [
            block["cache_control"]
            for block in user["content"]
            if isinstance(block, dict)
            and isinstance(block.get("cache_control"), dict)
            and block["cache_control"].get("type") == "ephemeral"
            and block["cache_control"].get("ttl", "5m") in {"5m", "1h"}
        ]

    def requests_for_model(requests, model):
        matching = [request for request in requests if request["body"].get("model") == model]
        assert matching, (model, requests)
        return matching

    preserved_header_names = (
        "accept",
        "anthropic-version",
        "content-encoding",
        "content-type",
        "user-agent",
        "x-api-key",
        "x-claude-code-request-class",
    )

    def assert_preserved(before, after):
        assert before["body"].get("caller_field") == "keep", before["body"]
        assert after["body"].get("caller_field") == "keep", after["body"]
        assert before["headers"].get("x-api-key") == "fixture-dummy-key"
        assert {name: before["headers"].get(name) for name in preserved_header_names} == {
            name: after["headers"].get(name) for name in preserved_header_names
        }
        assert before["content_encoding"] == after["content_encoding"]

    def assert_unmoved(request, root_control=None):
        assert request["body"].get("cache_control") == root_control, request["body"]
        assert latest_user_controls(request), request["body"]
        assert request["body"].get("caller_field") == "keep", request["body"]

    try:
        extra_body = json.dumps({"caller_field": "keep", "messages": eligible_messages})
        routed_env = {
            "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
            "UG_CLAUDE_GPT_CACHE_BOUNDARY": "0",
            "CLAUDE_CODE_EXTRA_BODY": extra_body,
        }
        baseline = run_case("cache-boundary-zero-baseline", routed_env, routed=True)
        active_env = {
            "CLAUDE_CODE_EXTRA_BODY": extra_body,
            "UG_CLAUDE_GPT_CACHE_BOUNDARY": "1",
            "UG_CLAUDE_GPT_CACHE_BOUNDARY_BASE_URL": base_url,
        }
        active = run_case(
            "cache-boundary-parent-child",
            {**active_env, "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1"},
            routed=True,
        )

        for model in (parent_model, child_model):
            before_requests = requests_for_model(baseline, model)
            for before in before_requests:
                assert latest_user_controls(before) == [eligible_control], before["body"]
                assert before["body"]["messages"] == eligible_messages
                assert "cache_control" not in before["body"], before["body"]
            for after in requests_for_model(active, model):
                assert_preserved(before_requests[0], after)
                assert after["body"].get("cache_control") == eligible_control, after["body"]
                assert after["body"]["messages"] == moved_messages, after["body"]
                assert latest_user_controls(after) == [], after["body"]

        assert any(
            request["body"].get("model") == child_model
            and request["headers"].get("x-claude-code-request-class") == "subagent"
            for request in active
        ), active

        # Live routed sessions carry deployment-qualified model IDs on the wire
        # (anthropic-aigw-<id>-system.ai.…); the router's choice must still qualify.
        qualified_child = "anthropic-aigw-c442a48-system.ai.gpt-6-1-sol"
        qualified = run_case(
            "cache-boundary-qualified-child",
            {**active_env, "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1"},
            routed=True,
            route_model=qualified_child,
        )
        for qualified_request in requests_for_model(qualified, qualified_child):
            assert qualified_request["headers"].get("x-claude-code-request-class") == "subagent", (
                qualified_request
            )
            assert qualified_request["body"]["messages"] == moved_messages, qualified_request[
                "body"
            ]
            assert qualified_request["body"].get("cache_control") == eligible_control
            assert latest_user_controls(qualified_request) == [], qualified_request["body"]
            assert qualified_request["body"].get("caller_field") == "keep"

        natural_parent_model = "system.ai.gpt-6-luna"
        natural_routed_child_model = "system.ai.gpt-6-astra"
        natural_default = run_case(
            "cache-boundary-natural-default-parent-child",
            {},
            natural_parent_model,
            natural=True,
            spawn_agent=True,
            inherit_parent_model=True,
        )
        natural_optout = run_case(
            "cache-boundary-natural-zero-parent-child",
            {"UG_CLAUDE_GPT_CACHE_BOUNDARY": "0"},
            natural_parent_model,
            natural=True,
            spawn_agent=True,
            inherit_parent_model=True,
        )
        natural_routed = run_case(
            "cache-boundary-natural-default-routed-child",
            {},
            natural_parent_model,
            routed=True,
            route_model=natural_routed_child_model,
            natural=True,
            spawn_agent=True,
        )
        natural_routed_optout = run_case(
            "cache-boundary-natural-zero-routed-child",
            {"UG_CLAUDE_GPT_CACHE_BOUNDARY": "0"},
            natural_parent_model,
            routed=True,
            route_model=natural_routed_child_model,
            natural=True,
            spawn_agent=True,
        )
        assert_natural_requests(natural_default, natural_parent_model, natural_parent_model)
        assert_natural_requests(natural_optout, natural_parent_model, natural_parent_model)
        assert_natural_requests(natural_routed, natural_parent_model, natural_routed_child_model)
        assert_natural_requests(
            natural_routed_optout, natural_parent_model, natural_routed_child_model
        )
        assert_natural_marker_moved(natural_default, natural_optout)
        assert_natural_marker_moved(natural_routed, natural_routed_optout)

        resume_source = next(
            (tmp_path / "cache-boundary-natural-default-parent-child").glob(
                "config/projects/*/*.jsonl"
            )
        )
        resumed_model = natural_routed_child_model
        resumed_default = run_case(
            "cache-boundary-natural-resume-model-switch-default",
            {},
            resumed_model,
            natural=True,
            resume=resume_source,
        )
        resumed_optout = run_case(
            "cache-boundary-natural-resume-model-switch-zero",
            {"UG_CLAUDE_GPT_CACHE_BOUNDARY": "0"},
            resumed_model,
            natural=True,
            resume=resume_source,
        )
        assert_natural_requests(resumed_default, resumed_model, None)
        assert_natural_requests(resumed_optout, resumed_model, None)
        assert_natural_marker_moved(resumed_default, resumed_optout)

        gate_cases = [
            (
                "cache-boundary-zero",
                {**active_env, "UG_CLAUDE_GPT_CACHE_BOUNDARY": "0"},
                parent_model,
            ),
            (
                "cache-boundary-network-policy",
                {**active_env, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"},
                parent_model,
            ),
            (
                "cache-boundary-network-policy-zero",
                {**active_env, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "0"},
                parent_model,
            ),
            (
                "cache-boundary-wrong-origin",
                {**active_env, "UG_CLAUDE_GPT_CACHE_BOUNDARY_BASE_URL": "http://127.0.0.1:1"},
                parent_model,
            ),
            ("cache-boundary-sonnet", active_env, "claude-sonnet-4-6"),
        ]
        for label, env, model in gate_cases:
            requests = run_case(label, env, model)
            for request in requests_for_model(requests, model):
                assert_unmoved(request)

        user_plugin_only = run_case(
            "cache-boundary-user-plugin-only",
            active_env,
            parent_model,
            routed=True,
            managed_header_mod=False,
        )
        for model in (parent_model, child_model):
            for request in requests_for_model(user_plugin_only, model):
                assert_unmoved(request)

        root_env = {
            **active_env,
            "CLAUDE_CODE_EXTRA_BODY": json.dumps(
                {
                    "caller_field": "keep",
                    "cache_control": explicit_root_control,
                    "messages": eligible_messages,
                }
            ),
        }
        existing_root = run_case("cache-boundary-existing-root", root_env)
        for root_request in requests_for_model(existing_root, parent_model):
            assert root_request["body"].get("cache_control") == explicit_root_control
            assert root_request["body"].get("caller_field") == "keep"
            assert latest_user_controls(root_request) == [eligible_control], root_request["body"]
            assert root_request["body"]["messages"] == eligible_messages
            assert_preserved(requests_for_model(baseline, parent_model)[0], root_request)

    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize(
    ("mode", "skip"),
    [("direct", None), ("omni", "1")],
    ids=["direct-no-launch-exemption", "omni-launch-exemption"],
)
def test_off_uses_native_session_control_writer(native_binary, tmp_path, mode, skip):
    """Scenario: Disable routing in native Claude with quiet, narrow terminal output.

    Expected: Off needs no reason and leaves the session's feedback settings unchanged.
    """
    feedback_settings = {
        "ISAAC_SMART_ROUTER_FEEDBACK": "1",
        "SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING": skip,
    }
    env = {
        "ENABLE_SMART_ROUTING_V2": "0",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
        "ISAAC_LAUNCH_MODE": mode,
        "COLUMNS": "20",
        "UCODE_QUIET_STARTUP": "1",
        **{key: value for key, value in feedback_settings.items() if value is not None},
        "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
    }
    inspect_feedback = (
        "import json, os; "
        f"print(json.dumps({{key: os.environ.get(key) for key in {list(feedback_settings)!r}}}))"
    )
    controls = session_env.start_session(env)
    try:
        with Session(
            native_binary,
            tmp_path / mode,
            env,
            route_command=[sys.executable, "-c", inspect_feedback],
        ) as session:
            result = session.send("/smart-router off")["result"]
            assert "Smart Router is off" in result
            assert json.loads(controls.read_text())["ENABLE_SMART_ROUTING_SUBAGENT_ONLY"] == "0"
            observed = session.observe()
            assert observed["environment"]["ENABLE_SMART_ROUTING_SUBAGENT_ONLY"] == "0"
            assert observed["route"]["exitCode"] == 0, observed["route"]
            assert json.loads(observed["route"]["stdout"]) == feedback_settings
    finally:
        shutil.rmtree(controls.parent)


def capture_summary_launch_environment(tmp_path, monkeypatch, revision):
    from tests.test_claude_smart_routing_v2 import TestV2Launch
    from ucode import workspace
    from ucode.smart_routing import v2

    launch_dir = tmp_path / "launch-capture"
    launch_dir.mkdir()
    with monkeypatch.context() as scoped:
        for key in (
            "OAUTH_TOKEN",
            "ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY",
            "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY",
            "UCODE_SESSION_ENV_FILE",
            "UCODE_SMART_ROUTER_PYTHON",
            "UCODE_CLAUDE_ORCHESTRATOR_EPOCH",
        ):
            scoped.setenv(key, os.environ.get(key, ""))
        for key in (
            "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES",
            "UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL",
        ):
            scoped.delenv(key, raising=False)
        scoped.setattr(workspace, "activate_state", lambda _state: None)
        scoped.setattr(v2.route_validation, "is_route_validation_enabled", lambda _env: False)
        harness = TestV2Launch().v2_launch_harness(launch_dir, scoped, revision=revision)
        with config.version_scope():
            previous = config.apply_config(agent="claude")
            try:
                with pytest.raises(SystemExit) as exc:
                    v2.launch_claude(
                        harness["state"],
                        [],
                        binary="claude",
                        user_settings_path=harness["user_settings"],
                        launch_model=None,
                        compose_settings=claude._compose_v2_settings,
                        launch_model_args=claude._launch_model_args,
                        model_name=claude._maybe_add_1m_suffix,
                    )
                assert exc.value.code == 0
            finally:
                v2.restore_smart_routing_env(previous)
        launch_env = harness["launch_settings"][0]["env"]
        return {
            key: launch_env[key]
            for key in (
                "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES",
                "UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL",
            )
        }


@pytest.mark.parametrize(
    "revision",
    [
        config.DEFAULT_ENABLED_VERSION,
        config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V0,
        config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1,
    ],
)
def test_root_menu_and_routed_spawn_at_native_messages_boundary(
    native_binary, tmp_path, monkeypatch, revision
):
    """The selected revision changes root guidance without breaking a routed native child."""
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    env = {
        "SMART_ROUTER_CONFIG_VERSION": revision,
        "PYTHONPATH": str(Path(__file__).parents[2] / "src"),
        "DATABRICKS_BEARER": "fixture-dummy-token",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    }
    summaries_off = revision == config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1
    if summaries_off:
        env.update(capture_summary_launch_environment(tmp_path, monkeypatch, revision))
    assert config.known_revision(revision)
    controls = tmp_path / "controls"
    controls.mkdir()
    session_env.start_session(env, directory=controls)
    session_env.record_session_revision(revision, env=env)
    hooks = {}
    orchestrator.sync_hooks(hooks, agent="claude")
    plugin = tmp_path / "plugin"
    _write_routed_claude_plugin(plugin)
    selected = "claude-opus-4-6"
    assignment = {
        "description": "Delegate task",
        "prompt": "Return child result.",
        "subagent_type": "general-purpose",
        "run_in_background": False,
    }
    route_command = [sys.executable, "-P", "-m", "ucode.cli", "claude-router-hook"]
    route_command.append("route-subagent-mod")
    routes = []
    received = []
    children = []
    summary_seen = threading.Event()

    def route(request):
        routes.append(request)
        return {
            "route_selection": [{"route_option": {"model": selected, "harness": "claude"}}],
            "rationale": "fixture route",
        }

    def reply(request):
        blocks = [
            block
            for message in request["messages"]
            if isinstance(message.get("content"), list)
            for block in message["content"]
            if isinstance(block, dict)
        ]
        if "most recent action in 3-5 words" in json.dumps(request["messages"][-1:]):
            summary_seen.set()
            content = [{"type": "text", "text": "Working"}]
        elif request["model"] == selected and revision != config.DEFAULT_ENABLED_VERSION:
            children.append(request)
            if len(children) > 1:
                summary_seen.wait(timeout=40)
                content = [{"type": "text", "text": "child result"}]
            else:
                content = [
                    {
                        "type": "tool_use",
                        "id": "toolu_child",
                        "name": "Bash",
                        "input": {"command": "printf working"},
                    }
                ]
        elif request["model"] == selected:
            content = [{"type": "text", "text": "child result"}]
        elif any(
            block.get("type") == "tool_use" and block.get("id") == "toolu_root" for block in blocks
        ):
            received.extend(
                block
                for block in blocks
                if block.get("type") == "tool_result"
                and block.get("tool_use_id") == "toolu_root"
                and not block.get("is_error")
                and "child result" in json.dumps(block.get("content"))
            )
            content = [{"type": "text", "text": "done" if received else "missing child result"}]
        else:
            content = [
                {"type": "tool_use", "id": "toolu_root", "name": "Agent", "input": assignment}
            ]
        return {"content": content, "usage": {"input_tokens": 7, "output_tokens": 2}}

    with (
        messages_api(reply, route=route) as (api, requests),
        Session(
            native_binary,
            tmp_path / "run",
            env,
            api=api,
            plugin_root=plugin,
            hooks=hooks["hooks"],
            tools=("Agent", "Bash"),
            extra_process_env={"CLAUDE_CODE_AGENT_PROGRESS_SUMMARIES": "1"},
            route_command=[*route_command, "--host", api, "--model", selected],
        ) as session,
    ):
        session.proc.stdin.write(
            json.dumps(
                {
                    "type": "control_request",
                    "request_id": "initialize",
                    "request": {"subtype": "initialize", "agentProgressSummaries": True},
                }
            )
            + "\n"
        )
        session.proc.stdin.flush()
        result = session.send("Delegate this simple task.", timeout=90)
        assert result["result"] == "done"
        assert received
    description = next(
        tool["description"] for tool in requests[0]["tools"] if tool["name"] == "Agent"
    )
    prefix = description.split("\n\n## Usage notes", 1)[0]
    if revision == config.DEFAULT_ENABLED_VERSION:
        assert hashlib.sha256(prefix.encode()).hexdigest() == (
            "96ef920cd6eadee691cd05003fd1fa01243d6b6b79395786d051f29d56eccb97"
        )
    else:
        assert prefix == orchestrator.CLAUDE_COMPACT_AGENT_DESCRIPTION
    hook_context = next(
        block["text"]
        for block in requests[0]["messages"][0]["content"]
        if "UserPromptSubmit hook additional context:" in block.get("text", "")
    )
    assert prefix in hook_context
    if revision != config.DEFAULT_ENABLED_VERSION:
        assert orchestrator.CLAUDE_AGENT_DESCRIPTION not in hook_context
    menu = next(
        block["text"]
        for block in requests[0]["messages"][0]["content"]
        if "Available agent types for the Agent tool:" in block.get("text", "")
    )
    assert {
        line.removeprefix("- ").split(": ", 1)[0]
        for line in menu.splitlines()
        if line.startswith("- ug-smart-router:")
    } == {
        f"ug-smart-router:{role}"
        for role in ("explorer", "researcher", "reviewer", "tester", "worker")
    }
    legacy_plugin = tmp_path / "legacy-plugin"
    _write_routed_claude_plugin(legacy_plugin, [selected])
    legacy_slug = _routed_claude_agent_name(selected).partition(":")[2]
    assert (legacy_plugin / "agents" / f"{legacy_slug}.md").is_file()
    receipt = "\n".join(block.get("text", "") for block in received[0]["content"])
    decision_id = re.search(r'"decision_id"\s*:\s*"([a-f0-9]+)"', receipt)
    assert decision_id
    command = [sys.executable, "-P", "-m", "ucode.cli", "smart-router-logs"]
    command += ["--session", result["session_id"], "--decision", decision_id.group(1)]
    log_env = {**os.environ, "HOME": str(session.root), "PYTHONPATH": env["PYTHONPATH"]}
    detail = subprocess.run(
        command, env=log_env, capture_output=True, text=True, timeout=30, check=True
    )
    decision = json.loads(detail.stdout)["decision"]
    assert decision["tool_use_id"] == "toolu_root"
    assert decision["kind"] == "subagent" and decision["selected_model"] == selected
    assert any(route["task"]["prompt"] == "Return child result." for route in routes)
    assert any(request["model"] == selected for request in requests[1:])
    if revision != config.DEFAULT_ENABLED_VERSION:
        assert (
            any(
                "most recent action in 3-5 words" in json.dumps(request["messages"][-1:])
                for request in requests
            )
            != summaries_off
        )
