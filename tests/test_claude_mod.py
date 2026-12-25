"""Generated plugin contents for the native Claude mod entry point."""

import json
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ucode.agents import claude
from ucode.constants import (
    AGENT_CLAUDE,
    ISAAC_DEBUG_CHAT_ENABLED_ENV_VAR,
    SMART_ROUTER_USAGE_BASE_URL_ENV_VAR,
    SMART_ROUTING_CONFIG_KEYS,
)
from ucode.smart_routing import config, prompt_route, route_validation, routing, v2


def test_plugin_contains_mod_entry_point(tmp_path):
    v2._write_routed_claude_plugin(tmp_path, [])

    assert json.loads((tmp_path / "hooks/hooks.json").read_text()) == {"modules": ["./register.ts"]}
    mods = Path(v2.__file__).parents[1] / "agents" / "claude_mods"
    manifest = json.loads((tmp_path / ".claude-plugin/plugin.json").read_text())
    instructions = manifest["userConfig"]["debugInstructions"]["default"]
    assert instructions.strip()
    assert manifest["userConfig"][SMART_ROUTER_USAGE_BASE_URL_ENV_VAR]["default"] == ""
    assert instructions == (mods / "smart-router-debug.md").read_text(encoding="utf-8")
    # The entry point imports these, so they ship beside it unmodified.
    filenames = (
        "register.ts",
        "usage.ts",
        "background-wait.ts",
        "auto-model.ts",
        "constants.ts",
        "extra-body.ts",
        "isaac-cli-errors.ts",
        "isaac-feedback.ts",
        "smart-router-debug.ts",
        "routing-logs.ts",
        "routing-state.ts",
        "smart-routing-status.ts",
        "subagent-routing.ts",
        "subagent-statusline.py",
    )
    for name in filenames:
        assert (tmp_path / "hooks" / name).read_bytes() == (mods / name).read_bytes()
    setters = set(re.findall(r"\$\.env\.set\('([^']+)'", (mods / "register.ts").read_text()))
    # The revision flag must reach the mod, so its setter set is the config-key set.
    assert set(SMART_ROUTING_CONFIG_KEYS) <= setters
    constants_source = (mods / "constants.ts").read_text()
    definitions = dict(re.findall(r"export const (\w+) = '([^']*)';", constants_source))
    control_keys = re.search(
        r"export const ROUTING_CONTROL_KEYS[^=]*=\s*\[(.*?)\];",
        constants_source,
        re.DOTALL,
    )
    assert control_keys is not None
    keys = [key.strip() for key in control_keys[1].split(",") if key.strip()]
    assert {key[1:-1] if key.startswith("'") else definitions[key] for key in keys} == set(
        SMART_ROUTING_CONFIG_KEYS
    )
    assert {path.name for path in (tmp_path / "hooks").iterdir()} == {*filenames, "hooks.json"}
    settings = json.loads((tmp_path / "settings.json").read_text())
    assert settings == {
        "subagentStatusLine": {
            "type": "command",
            "command": v2.subprocess_cross_os.shell_command(
                [sys.executable, str(tmp_path / "hooks/subagent-statusline.py")]
            ),
        }
    }


def test_feedback_capture_modules_declare_matching_environment_capabilities():
    mods = Path(v2.__file__).parents[1] / "agents" / "claude_mods"
    reads = []
    for name in ("isaac-feedback.ts", "smart-router-debug.ts"):
        # Claude grants these capabilities from literal reads in each calling module.
        declared = re.findall(r"(\w+): await \$\.env\.get\('([^']+)'\)", (mods / name).read_text())
        assert declared
        assert all(key == argument for key, argument in declared)
        reads.append({key for key, _ in declared})
    assert reads[0] == reads[1]


def test_the_mods_default_recipe_matches_the_launch_default():
    """The recipe mod bundles these constants, and it is the only extra-body writer: its fallback
    recipe must not drift from the launch-side default in ``routing.ROUTER_NAME``."""
    constants = (
        Path(v2.__file__).parents[1] / "agents" / "claude_mods" / "constants.ts"
    ).read_text(encoding="utf-8")
    match = re.search(r"export const DEFAULT_RECIPE = '([^']+)'", constants)
    assert match and match.group(1) == routing.ROUTER_NAME


def test_the_mods_timeout_reason_matches_route_validation():
    """The mod records a startup check with no result like the Python timeout."""
    constants = (
        Path(v2.__file__).parents[1] / "agents" / "claude_mods" / "constants.ts"
    ).read_text(encoding="utf-8")
    match = re.search(r'export const VALIDATION_TIMED_OUT_REASON = "([^"]+)"', constants)
    assert match and match.group(1) == route_validation.TIMED_OUT_FAILURE_REASON


def test_mod_spawn_budget_matches_the_python_hook():
    source = (
        Path(v2.__file__).parents[1] / "agents" / "claude_mods" / "subagent-routing.ts"
    ).read_text(encoding="utf-8")
    budget = re.search(r"const SPAWN_ROUTE_BUDGET_MS = (\d+)", source)
    assert budget and int(budget[1]) == routing.SPAWN_ROUTE_BUDGET_S * 1000
    # The mod's marker reserve is the hook's emission margin: a mismatch leaves the hook
    # without the budget it needs to write the marker.
    reserve = re.search(r"const ROUTER_MARK_RESERVE_MS = (\d+)", source)
    assert reserve and int(reserve[1]) == prompt_route.EMISSION_MARGIN_S * 1000


def test_the_mods_marker_matches_the_launch_constant():
    """The recipe mod reads the marker as a literal, so a rename or edit on either side must
    fail here rather than silently stop reporting the default model."""
    register = (
        Path(v2.__file__).parents[1] / "agents" / "claude_recipe_mod" / "register.ts"
    ).read_text(encoding="utf-8")
    assert re.search(rf"env\.get\('{claude.CLAUDE_DEFAULT_MODEL_ENV_VAR}'\)", register)


def test_native_subagent_statusline_command(tmp_path):
    plugin = tmp_path / "plugin with spaces"
    v2._write_routed_claude_plugin(plugin, [])
    names = plugin / "agent-names"
    names.mkdir()
    (names / "agent-child-a.json").write_text('{"session_id":"s1","name":"Otter"}')
    (names / "agent-child-b.json").write_text('{"session_id":"s1","name":"Lynx 2"}')
    (names / "agent-other-session.json").write_text('{"session_id":"s2","name":"Panda"}')
    (names / "agent-partial.json").write_text('{"session_id":')
    command = json.loads((plugin / "settings.json").read_text())["subagentStatusLine"]["command"]
    if sys.platform != "win32":
        assert shlex.split(command) == [
            sys.executable,
            str(plugin / "hooks/subagent-statusline.py"),
        ]

    def render(payload):
        result = subprocess.run(
            command,
            shell=True,
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            timeout=5,
        )
        assert result.returncode == 0, result.stderr
        return [json.loads(line) for line in result.stdout.splitlines()]

    task = {
        "type": "local_agent",
        "agentType": "ug-smart-router:ucode-route-sonnet-hash",
        "status": "running",
        "description": "Inspect parser",
        "label": "Reading files",
        "tokenCount": 1234,
        "startTime": 9999999999999,
    }
    payload = {
        "session_id": "s1",
        "tasks": [
            {**task, "id": "child-b", "status": "completed", "label": ""},
            {**task, "id": "child-a"},
            *({**task, "id": id} for id in ("missing", "other-session", "partial")),
            {**task, "id": "child-a", "type": "local_bash"},
            None,
        ],
    }
    assert render(payload) == [
        {"id": "child-b", "content": "Lynx 2 · Inspect parser · 1,234 tokens"},
        {"id": "child-a", "content": "Otter · Reading files · 1,234 tokens · 0s"},
    ]
    payload["tasks"] = [
        {**task, "id": "child-a", "label": "Latest\nprogress\x1b[31m", "tokenCount": 2345}
    ]
    assert render(payload) == [
        {
            "id": "child-a",
            "content": "Otter · Latestprogress[31m · 2,345 tokens · 0s",
        }
    ]
    display_label = "Otter — selected-model"
    (names / "agent-child-a.json").write_text(
        json.dumps(
            {"session_id": "s1", "name": display_label, "description": "Otter — prelaunch-model"}
        )
    )
    for label, suffix in (
        (display_label, ""),
        ("Otter — prelaunch-model", ""),
        ("Reading files", " · Reading files"),
        (None, ""),
    ):
        task["description"] = "Otter — prelaunch-model"
        payload["tasks"] = [{**task, "id": "child-a", "label": label}]
        assert render(payload) == [
            {
                "id": "child-a",
                "content": f"{display_label}{suffix} · 1,234 tokens · 0s",
            }
        ]
    for invalid in (None, [], {}, {"session_id": "s1", "tasks": None}):
        assert render(invalid) == []


@pytest.mark.parametrize("version", [*config._VERSIONS, "", "unsupported_v99"])
def test_launch_options_resolve_versions_without_mutating_input(version):
    env = {
        "SMART_ROUTER_CONFIG_VERSION": version,
        "ENABLE_SMART_ROUTING_V2": "0",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0",
        "ENABLE_SMART_ROUTER_ORCHESTRATOR": "0",
        "ENABLE_SMART_ROUTING_SAVINGS": "0",
        SMART_ROUTER_USAGE_BASE_URL_ENV_VAR: "https://savings.example",
        "ENABLE_SMART_ROUTER_AUTO_MODE": "0",
        "ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI": "0",
        "SMART_ROUTER_NAME": " custom_recipe ",
    }
    before = env.copy()
    preset = config._VERSIONS.get(version, {}).get(AGENT_CLAUDE)
    if preset is None:
        # Unknown selectors leave inherited values in place and preserve absent flags.
        expected = {key: env.get(key, "") for key in SMART_ROUTING_CONFIG_KEYS}
        unset = [key for key in SMART_ROUTING_CONFIG_KEYS if key not in env]
    else:
        expected = preset
        unset = []
    isaac = shutil.which("isaac")
    assert v2._claude_mod_launch_options(env) == {
        **expected,
        SMART_ROUTER_USAGE_BASE_URL_ENV_VAR: env[SMART_ROUTER_USAGE_BASE_URL_ENV_VAR],
        **(
            {"routingRevision": version}
            if version == config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED
            else {}
        ),
        "unset": unset,
        "routeCommand": [],
        "logsCommand": [],
        "orchestratorInstructions": "",
        "installedSkillRecord": "",
        "isaacExecutable": str(Path(isaac).absolute()) if isaac else "",
        "isaacFeedbackDirectory": str(Path.home() / ".isaac" / "feedback"),
        "debugChatEnabled": "",
        "startupValidation": "1",
    }
    # Taking the baseline must not alter the caller's launch environment.
    assert env == before


def test_launch_options_preserve_empty_and_absent_values():
    isaac = shutil.which("isaac")
    assert v2._claude_mod_launch_options({"ENABLE_SMART_ROUTING_V2": ""}) == {
        "ENABLE_SMART_ROUTING_V2": "",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "",
        "ENABLE_SMART_ROUTER_ORCHESTRATOR": "",
        "ENABLE_SMART_ROUTING_SAVINGS": "",
        SMART_ROUTER_USAGE_BASE_URL_ENV_VAR: "",
        "ENABLE_SMART_ROUTER_AUTO_MODE": "0",
        "ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI": "",
        "ENABLE_SMART_ROUTING_EFFORT": "",
        "ENABLE_SMART_ROUTER_PROMPT_ROUTE": "",
        "ROUTER_POLICIES_VERSION": "",
        "unset": [
            key
            for key in SMART_ROUTING_CONFIG_KEYS
            if key not in ("ENABLE_SMART_ROUTING_V2", "ENABLE_SMART_ROUTER_AUTO_MODE")
        ],
        "routeCommand": [],
        "logsCommand": [],
        "orchestratorInstructions": "",
        "installedSkillRecord": "",
        "isaacExecutable": str(Path(isaac).absolute()) if isaac else "",
        "isaacFeedbackDirectory": str(Path.home() / ".isaac" / "feedback"),
        "debugChatEnabled": "",
        "startupValidation": "1",
    }


def test_debug_chat_requires_launch_opt_in():
    assert v2._claude_mod_launch_options({})["debugChatEnabled"] == ""
    assert (
        v2._claude_mod_launch_options({ISAAC_DEBUG_CHAT_ENABLED_ENV_VAR: "1"})["debugChatEnabled"]
        == "1"
    )
    assert (
        v2._claude_mod_launch_options({"ISAAC_DEBUG_CHAT_ENABLED": "0"})["debugChatEnabled"] == ""
    )


@pytest.mark.parametrize("version", [None, "", "unknown_v99", *config._VERSIONS])
def test_mod_auto_flag_is_derived_only_from_version(version):
    env = {"ENABLE_SMART_ROUTER_AUTO_MODE": "1"}
    if version is not None:
        env["SMART_ROUTER_CONFIG_VERSION"] = version
    before = env.copy()
    options = v2._claude_mod_launch_options(env)
    assert options["ENABLE_SMART_ROUTER_AUTO_MODE"] == (
        "1"
        if version
        in (
            config.SUBAGENT_AUTO_V0,
            config.SUBAGENT_AUTO_SAVINGS_V0,
            config.SUBAGENT_AUTO_V0_CLAUDE_ONLY,
            config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY,
        )
        else "0"
    )
    assert "ENABLE_SMART_ROUTER_AUTO_MODE" not in options["unset"]
    assert env == before


def test_fail_closed_revision_is_propagated_only_for_opted_in_launch():
    v3 = config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3
    fail_closed = config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED
    assert "routingRevision" not in v2._claude_mod_launch_options({}, config_version=v3)
    assert "routingRevision" not in v2._claude_mod_launch_options({}, config_version="")
    assert (
        v2._claude_mod_launch_options({}, config_version=fail_closed)["routingRevision"]
        == fail_closed
    )
