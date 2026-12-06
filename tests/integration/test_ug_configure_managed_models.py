"""Managed-config CUJs for agent model lists, smart routing, and Codex catalog fallback metadata.

Every case injects a checked-in JSON CodingAgentConfig (tests/fixtures/managed_config/) via
UCODE_MANAGED_CONFIG_STUB on the managed workspace; only that config input is stubbed. See
tests/AGENTS.md rule 4.
"""

import json
import os
import re
import sys
from pathlib import Path

import pytest
from utils.agents.claude import is_child_session, user_texts
from utils.constants import MANAGED_CLAUDE_PROVIDER_SERVICE
from utils.evidence import FileTask, agent_sessions
from utils.managed import use_managed_config_fixture, use_smart_routing_fixture
from utils.provider_catalog import fetch_anthropic_parent_catalog, fetch_anthropic_provider_catalog
from utils.terminal import AgentTerminal, TerminalProcess

from tests.owners import TestOwner

# The picker fixture lists sonnet-5 but not haiku-4-5, which the managed workspace's own list has.
LIVE_ONLY = "haiku-4-5"
CODEX_DEFAULT = "system.ai.gpt-5-6-terra"
CODEX_SECOND_MODEL = "system.ai.gpt-6-luna"
CODEX_WITHOUT_BUNDLED_METADATA = "system.ai.gpt-99"
MANAGED_CLAUDE_DEFAULT_ENV_KEYS = {
    "default_fable_model": "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "default_opus_model": "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "default_sonnet_model": "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "default_haiku_model": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
}
if sys.platform == "win32":
    CLAUDE_MANAGED_SETTINGS_PATH = (
        Path(
            os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles") or r"C:\Program Files"
        )
        / "ClaudeCode"
        / "managed-settings.json"
    )
elif sys.platform == "darwin":
    CLAUDE_MANAGED_SETTINGS_PATH = Path(
        "/Library/Application Support/ClaudeCode/managed-settings.json"
    )
else:
    CLAUDE_MANAGED_SETTINGS_PATH = Path("/etc/claude-code/managed-settings.json")

SMART_ROUTING_BANNER = "Using Unity Gateway Smart Router."
FIRST_PROMPT_SELECTOR = "first_prompt_and_subagent_no_orch_v0"
PASTE_REPLAY_LOG = "[PASTE] held prompt was one paste; replaying its body"


@pytest.mark.owner(test_owner=TestOwner.ANDY_XU_DB)
@pytest.mark.managed_fixture
@pytest.mark.claude
@pytest.mark.anthropic_mps
def test_managed_claude_mps_defaults_accompany_discovery(live_session, workspace):
    """Scenario: launch Claude under an injected config with defaults and MPS discovery.

    Expected: the installed ug launch writes the MPS header and every admin-authored default to
    both Claude settings files without changing the model ids, and replaces built-in picker rows
    with labeled family-default shortcuts followed by the independently fetched MPS catalog,
    including targets also used as defaults. This settings reconciliation check does not claim
    model inference.
    """
    session = live_session
    defaults = {
        "default_model": "anthropic.claude-sonnet-5",
        "default_fable_model": "anthropic.claude-fable-5-1",
        "default_opus_model": "anthropic.claude-opus-5",
        "default_sonnet_model": "anthropic.claude-sonnet-5",
        "default_haiku_model": "anthropic.claude-haiku-4-5",
    }
    use_managed_config_fixture(session, "claude_mps_defaults")
    result = session.run("configure", "--workspace", workspace, "--skip-upgrade", timeout=240)
    assert "Select coding agents to configure:" not in result.stdout, result.stdout

    catalog = fetch_anthropic_provider_catalog(
        workspace, session.env["DATABRICKS_BEARER"], MANAGED_CLAUDE_PROVIDER_SERVICE
    )
    expected_families = ("opus", "sonnet", "haiku", "fable")
    command = [str(session.binary), "claude", "--", "--version"]
    with TerminalProcess(session, "claude", command, "managed-defaults-mps") as terminal:
        terminal.finish(timeout=240)

    private_settings = json.loads((session.home / ".claude" / "ucode-settings.json").read_text())
    os_managed_settings = json.loads(CLAUDE_MANAGED_SETTINGS_PATH.read_text(encoding="utf-8"))
    for settings in (private_settings, os_managed_settings):
        env = settings.get("env") or {}
        expected_header = f"Databricks-Model-Provider-Service: {MANAGED_CLAUDE_PROVIDER_SERVICE}"
        assert expected_header in env.get("ANTHROPIC_CUSTOM_HEADERS", "").splitlines(), settings
        assert env.get("ANTHROPIC_MODEL") == defaults["default_model"], settings
        for config_key, env_key in MANAGED_CLAUDE_DEFAULT_ENV_KEYS.items():
            assert env.get(env_key) == defaults[config_key], settings
        picker = settings["modelPicker"]
        assert picker["replaceBuiltInOptions"] is True, picker
        default_options = picker["options"][: len(expected_families)]
        catalog_options = picker["options"][len(expected_families) :]
        for family, option in zip(expected_families, default_options, strict=True):
            assert option["model"] == family, option
            assert option["label"] == f"Default {family.title()}", option
            assert option["description"] == defaults[f"default_{family}_model"], option
        assert sorted(option["model"] for option in catalog_options) == sorted(catalog.model_ids)
        for option in catalog_options:
            if display_name := catalog.display_names.get(option["model"]):
                assert option["label"] == display_name, option


@pytest.mark.owner(test_owner=TestOwner.ANDY_XU_DB)
@pytest.mark.managed_fixture
@pytest.mark.claude
def test_managed_claude_parent_schema_defaults_accompany_discovery(live_session, workspace):
    """Scenario: launch Claude under an injected config with defaults and `system.ai` UC discovery.

    Expected: the installed ug launch writes the parent-schema header and every admin-authored
    default to both Claude settings files, adding ``[1m]`` only to Opus and Sonnet family defaults.
    The replacement picker contains those family defaults and every model independently fetched
    from the schema, adding ``[1m]`` to numbered GPT models and preserving catalog labels.
    This settings reconciliation check does not claim model inference.
    """
    session = live_session
    parent_schema = "system.ai"
    defaults = {
        "default_model": f"{parent_schema}.claude-sonnet-5",
        "default_fable_model": f"{parent_schema}.claude-fable-5-1",
        "default_opus_model": f"{parent_schema}.claude-opus-5",
        "default_sonnet_model": f"{parent_schema}.claude-sonnet-5",
        "default_haiku_model": f"{parent_schema}.claude-haiku-4-5",
    }
    use_managed_config_fixture(session, "claude_parent_schema_defaults")
    result = session.run("configure", "--workspace", workspace, "--skip-upgrade", timeout=240)
    assert "Select coding agents to configure:" not in result.stdout, result.stdout

    catalog = fetch_anthropic_parent_catalog(
        workspace, session.env["DATABRICKS_BEARER"], parent_schema
    )
    catalog_picker_labels = {
        f"{model}[1m]" if re.search(r"\bgpt-\d", model) else model: catalog.display_names.get(model)
        for model in catalog.model_ids
    }
    command = [str(session.binary), "claude", "--", "--version"]
    with TerminalProcess(session, "claude", command, "managed-defaults-parent-schema") as terminal:
        terminal.finish(timeout=240)

    private_settings = json.loads((session.home / ".claude" / "ucode-settings.json").read_text())
    os_managed_settings = json.loads(CLAUDE_MANAGED_SETTINGS_PATH.read_text(encoding="utf-8"))
    for settings in (private_settings, os_managed_settings):
        env = settings.get("env") or {}
        expected_header = f"Databricks-Model-Service-Parent-Schema: {parent_schema}"
        assert expected_header in env.get("ANTHROPIC_CUSTOM_HEADERS", "").splitlines(), settings
        assert env.get("ANTHROPIC_MODEL") == defaults["default_model"], settings
        expected_picker_models = []
        for config_key, env_key in MANAGED_CLAUDE_DEFAULT_ENV_KEYS.items():
            expected = defaults[config_key]
            if config_key in {"default_opus_model", "default_sonnet_model"}:
                expected += "[1m]"
            assert env.get(env_key) == expected, settings
            expected_picker_models.append(
                defaults[config_key]
                if defaults[config_key] == defaults["default_model"]
                else expected
            )
        picker = settings["modelPicker"]
        assert picker["replaceBuiltInOptions"] is True, picker
        expected_picker_models = set(expected_picker_models) | set(catalog_picker_labels)
        assert sorted(option["model"] for option in picker["options"]) == sorted(
            expected_picker_models
        ), picker
        for option in picker["options"]:
            if display_name := catalog_picker_labels.get(option["model"]):
                assert option["label"] == display_name, option


@pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
@pytest.mark.managed_fixture
@pytest.mark.claude
def test_managed_fixture_claude_model_picker_reflects_the_config(live_session, workspace):
    """Scenario: launch Claude under an injected managed config and open the /model picker.

    Expected: the picker offers the injected models (including one the live workspace does not
    publish) and omits a model the live workspace does publish.
    """
    session = live_session
    use_managed_config_fixture(session, "claude_model_picker")
    result = session.run("configure", "--workspace", workspace, "--skip-upgrade", timeout=240)
    assert "Select coding agents to configure:" not in result.stdout, result.stdout

    with AgentTerminal(session, "claude", [str(session.binary), "claude"], "managed-model") as tui:
        tui.boot()
        tui.send("/model", "type the /model command")
        tui.send("\r", "open the model picker")
        tui.wait_for(
            lambda s: "sonnet-5" in s, "the /model picker to list the injected model", timeout=60
        )
        assert LIVE_ONLY not in tui.visible, tui.visible


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.managed_fixture
@pytest.mark.codex
@pytest.mark.parametrize(
    "routing",
    ["0", pytest.param("1", marks=pytest.mark.codex_smart_routing)],
    ids=["routing-off", "routing-on"],
)
def test_ug_configure_managed_codex_catalog_fallback(live_session, workspace, routing):
    """Scenario: configure Codex from an injected model list containing an unknown GPT model.

    Expected: ug creates conservative fallback metadata for the unknown model, warns how to get
    richer metadata, and the real Codex TUI lists that model in its /model picker both with and
    without smart routing.
    """
    session = live_session
    use_managed_config_fixture(session, "codex_catalog_fallback")
    result = session.run("configure", "--workspace", workspace, "--skip-upgrade", timeout=240)
    assert "Select coding agents to configure:" not in result.stdout, result.stdout
    assert "Codex is missing metadata for managed GPT model" in result.stdout, result.stdout
    assert CODEX_WITHOUT_BUNDLED_METADATA in result.stdout, result.stdout
    assert "`ug codex update`" in result.stdout, result.stdout

    catalog = json.loads((session.home / ".ucode" / "codex-model-catalog.json").read_text())
    models = catalog.get("models", [])
    listed = [model.get("slug") for model in models if model.get("visibility") == "list"]
    assert listed == [CODEX_DEFAULT, CODEX_SECOND_MODEL, CODEX_WITHOUT_BUNDLED_METADATA], catalog
    fallback = next(
        model for model in models if model.get("slug") == CODEX_WITHOUT_BUNDLED_METADATA
    )
    assert fallback.get("tool_mode") is None, fallback
    assert fallback.get("input_modalities") == ["text"], fallback
    assert fallback.get("context_window") == 32768, fallback
    assert fallback.get("default_reasoning_level") == "medium", fallback
    assert fallback.get("supported_reasoning_levels") == [
        {"effort": "low", "description": "Low reasoning"},
        {"effort": "medium", "description": "Medium reasoning"},
        {"effort": "high", "description": "High reasoning"},
    ], fallback

    session.env["ENABLE_SMART_ROUTING_V2"] = routing
    with AgentTerminal(
        session, "codex", [str(session.binary), "codex"], f"managed-fallback-routing-{routing}"
    ) as tui:
        tui.boot()
        tui.submit("/model")
        tui.wait_for(
            lambda s: "gpt-99" in s,
            "the /model picker to list the injected custom-catalog model",
            timeout=60,
        )
        tui.send("\x1b", "close the model picker")
        tui.wait_for(lambda s: "Select Model and Effort" not in s, "the model picker to close")
        tui.exit_normally()


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.managed_fixture
@pytest.mark.claude
@pytest.mark.harness_latest
def test_managed_fixture_claude_smart_routing_banner(live_session, workspace):
    """Scenario: an admin config lists Claude models with smart routing enabled, and launch uses
    the first-prompt-and-subagent selector.

    Expected: `ug configure` applies the config without the personal agent selector, and the
    selector routes the first real prompt: the TUI shows the Unity Gateway Smart Router banner
    naming the selected model, the routed answer completes the file task, and the session exits
    normally. The managed default alone routes only subagents; the skill toggle journeys cover it.
    """
    session = live_session
    task = FileTask(session)
    use_smart_routing_fixture(session, "claude", workspace)
    result = session.run("configure", "--workspace", workspace, "--skip-upgrade", timeout=240)
    assert "Select coding agents to configure:" not in result.stdout, result.stdout
    session.env["SMART_ROUTER_CONFIG_VERSION"] = FIRST_PROMPT_SELECTOR

    with AgentTerminal(
        session,
        "claude",
        [str(session.binary), "claude"],
        f"managed-smart-routing-{FIRST_PROMPT_SELECTOR}",
    ) as tui:
        tui.boot()
        tui.submit(task.prompt)
        tui.wait_for(
            lambda screen: SMART_ROUTING_BANNER in screen,
            "the smart routing banner for the routed first prompt",
            timeout=120,
        )
        assert "Selected Model" in tui.visible, tui.visible
        tui.wait_for_task(task)
        tui.exit_normally()
    task.assert_completed(session, "claude")


@pytest.mark.owner(test_owner=TestOwner.XSH310)
@pytest.mark.managed_fixture
@pytest.mark.claude
@pytest.mark.harness_latest
def test_managed_fixture_claude_smart_routing_pasted_first_prompt(live_session, workspace):
    """Scenario: the first prompt under the routing selector arrives as one terminal paste
    instead of typed keys.

    Expected: the selector still routes it, the banner shows, and the routed answer
    completes the file task. Claude Code wraps pastes in one marker pair per session only
    when one of its server flags is on, and ug replays a wrapped held prompt as its body,
    so the transcript holds exactly one marker pair on that path and none on the other,
    never a nested or escaped one.
    """
    session = live_session
    task = FileTask(session)
    use_smart_routing_fixture(session, "claude", workspace)
    result = session.run("configure", "--workspace", workspace, "--skip-upgrade", timeout=240)
    assert "Select coding agents to configure:" not in result.stdout, result.stdout
    session.env["SMART_ROUTER_CONFIG_VERSION"] = FIRST_PROMPT_SELECTOR
    pasted = task.prompt.replace(". ", ".\n") + "\nDo not delegate."

    with AgentTerminal(
        session, "claude", [str(session.binary), "claude"], "managed-pasted-first-prompt"
    ) as tui:
        tui.boot()
        tui.send(f"\x1b[200~{pasted}\x1b[201~", "paste the first prompt")
        tui.wait_for(
            lambda screen: task.filename in screen or "Pasted text" in screen,
            "the pasted prompt in the input box",
            timeout=30,
            stable_for=0.5,
        )
        tui.send("\r", "submit the pasted prompt")
        tui.wait_for(
            lambda screen: SMART_ROUTING_BANNER in screen,
            "the smart routing banner for the routed pasted prompt",
            timeout=120,
        )
        tui.wait_for_task(task)
        tui.exit_normally()
    task.assert_completed(session, "claude")

    prompts = [
        text
        for path, records in agent_sessions(session, "claude").items()
        if not is_child_session(path, records)
        for text in user_texts(records)
        if task.filename in text
    ]
    assert prompts, "the pasted first prompt never reached Claude's transcript"
    assert not any("<\\pasted_content" in text for text in prompts), prompts
    routing_log = session.home / ".ucode" / "claude-v2-pty.log"
    replayed_body = routing_log.is_file() and PASTE_REPLAY_LOG in routing_log.read_text()
    wrappers = prompts[-1].count('<pasted_content id="')
    session.record(
        "pasted-first-prompt.json", {"wrappers": wrappers, "replayed_body": replayed_body}
    )
    assert wrappers == int(replayed_body), prompts[-1]


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.managed_fixture
@pytest.mark.codex
@pytest.mark.harness_latest
@pytest.mark.codex_smart_routing
def test_managed_fixture_codex_smart_routing_banner(live_session, workspace):
    """Scenario: an admin config lists Codex models with smart routing enabled, and launch uses
    the first-prompt-and-subagent selector.

    Expected: `ug configure` applies the config without the personal agent selector, and the
    selector routes the first real prompt: the TUI shows the Unity Gateway Smart Router banner
    naming the selected model, the routed answer completes the file task, and the session exits
    normally. The managed default routes only subagents on supported Codex versions.
    """
    session = live_session
    task = FileTask(session)
    use_smart_routing_fixture(session, "codex", workspace)
    result = session.run("configure", "--workspace", workspace, "--skip-upgrade", timeout=240)
    assert "Select coding agents to configure:" not in result.stdout, result.stdout
    session.env["SMART_ROUTER_CONFIG_VERSION"] = FIRST_PROMPT_SELECTOR

    with AgentTerminal(
        session,
        "codex",
        [str(session.binary), "codex"],
        f"managed-smart-routing-{FIRST_PROMPT_SELECTOR}",
    ) as tui:
        tui.boot()
        tui.submit(task.prompt)
        tui.wait_for(
            lambda screen: SMART_ROUTING_BANNER in screen,
            "the smart routing banner for the routed first prompt",
            timeout=120,
        )
        assert "Selected Model" in tui.visible, tui.visible
        tui.wait_for_task(task)
        tui.exit_normally()
    task.assert_completed(session, "codex")
