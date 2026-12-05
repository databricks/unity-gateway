"""Smart-routing CUJ: execute once, then report each contract assertion separately."""

import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.integration.utils.evidence import (
    FileTask,
    agent_sessions,
    assert_subagent_routed,
    assistant_answers,
    is_child_session,
    read_jsonl,
)
from ucode.smart_routing import codex_first_prompt_util, routing
from ucode.smart_routing.config import (
    FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0,
    SUBAGENT_AUTO_SAVINGS_V0,
    SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL,
    SUBAGENT_ORCH_V0,
    SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL,
    SUBAGENT_ORCH_V0_CLAUDE_ONLY,
    resolve_environment,
    subagent_model_visible,
)

from .base import BaseCujTest
from .helpers.constants import CLAUDE, CODEX, INFERENCE_PATHS, MANAGED_PATHS, CodingAgent
from .helpers.evidence import (
    SessionEvidence,
    SessionObservation,
    assert_inference_evidence,
    canonical_model,
    claude_file_task,
    served_inference_request,
    task_inference_request,
)
from .helpers.terminal import Terminal
from .helpers.tui_request_recorder import RecordedRequest, RecordedResponse
from .helpers.workspace import Workspace

CUJ_NAME = "CUJ 4 · Smart routing"
pytestmark = pytest.mark.harness_latest

ROUTING_PATH = "/ai-gateway/routing/v1/routes:select"
AGENTS = (CLAUDE, CODEX)
ORCHESTRATOR_CONTEXT = "Smart Router Orchestrator is on for this session."
SMART_ROUTER_CONFIG_VERSIONS = (
    FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0,
    SUBAGENT_ORCH_V0,
    SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL,
)


def _smart_router_band_shown(tui, *, enabled, first_prompt):
    state = "ON" if enabled else "OFF"
    pattern = rf"\s*unity gateway smart router\s+{state}\b"
    if enabled:
        scope = "first prompt + subagents" if first_prompt else "subagents"
        pattern += rf"\s+—\s+routing\s+{re.escape(scope)}\b"
    return any(re.match(pattern, line) for line in tui.screen.display)


def _smart_router_hint_shown(tui, *, enabled):
    """The prompt hint row under the input ends with the current Smart Router state."""
    state = "ON" if enabled else "OFF"
    pattern = rf"(^|·)\s*smart router {state}$"
    return any(re.search(pattern, line.strip()) for line in tui.screen.display)


def _smart_router_band_hidden(tui):
    """The band above the prompt shows only for the turn after launch or a toggle."""
    pattern = r"\s*unity gateway smart router\s+(ON|OFF)\b"
    return not any(re.match(pattern, line) for line in tui.screen.display)


def _codex_savings_matches_selection(screen, *, model_changed):
    """Require an estimate only when routing changed a model, below the current prompt."""
    prompts = list(re.finditer(r"(?m)^\s*›[^\n]*\n", screen))
    if not prompts:
        return False
    footer = screen[prompts[-1].end() :]
    indicator = re.search(r"(?m)^\s*smart\s+router\s+ON\s*·\s*", footer)
    if indicator is None:
        return False
    segment = footer[indicator.end() :]
    if not model_changed:
        return re.search(r"est\.\s+(?:saved|extra\s+cost)", segment) is None
    return (
        re.match(
            r"est\.\s+(?:saved|extra\s+cost)\s+<?\$[\d,]+\.\d{2}"
            r"\s+\(\d+%\s+vs\s+main\s+model\)",
            segment,
        )
        is not None
    )


def _claude_savings_matches_selection(screen, *, model_changed):
    """Inspect the savings band immediately above the current native prompt, or its cost line."""
    prompts = list(re.finditer(r"(?m)^\s*❯[^\n]*\n", screen))
    if not prompts:
        return False
    prompt = prompts[-1]
    footer = screen[prompt.end() :]
    if not re.search(r"(?m)(?:^|·)\s*smart router ON\s*$", footer):
        return False
    above = screen[: prompt.start()]
    band = re.search(
        r"(?m)^\s*(?:💰 Est\. saved with smart routing|Smart routing cost)\s+"
        r"<?\$[\d,]+\.\d{2}\s+(?:more\s+)?\(\d+%\)[^\n]*\n"
        r"(?:\s*[─━]+\s*\n)?\s*\Z",
        above,
    )
    compact = re.search(r"(?m)(?:^|·)\s*(?:savings|extra cost):\s+<?\$[\d,]+\.\d{2}\b", footer)
    return bool(band or compact) == model_changed


@dataclass(frozen=True)
class PresetFlags:
    subagent_routed: bool
    first_prompt_routed: bool
    orchestrator_enabled: bool
    savings_enabled: bool


def _preset_flags(version, agent):
    """Resolve the preset's routing and orchestration expectations for one agent."""
    env = resolve_environment({"SMART_ROUTER_CONFIG_VERSION": version}, agent=agent)
    v2_enabled = env["ENABLE_SMART_ROUTING_V2"] == "1"
    subagent_only = env["ENABLE_SMART_ROUTING_SUBAGENT_ONLY"] == "1"
    subagent_routed = v2_enabled or subagent_only
    return PresetFlags(
        subagent_routed=subagent_routed,
        first_prompt_routed=v2_enabled and not subagent_only,
        orchestrator_enabled=env["ENABLE_SMART_ROUTER_ORCHESTRATOR"] == "1" and subagent_routed,
        savings_enabled=env["ENABLE_SMART_ROUTING_SAVINGS"] == "1" and subagent_routed,
    )


@contextmanager
def smart_router_preset(cuj, version):
    """Select a preset for one fresh ug configuration, then restore env and machine-wide settings."""
    session, workspace, recorder = cuj
    previous = session.env.get("SMART_ROUTER_CONFIG_VERSION")
    session.env["SMART_ROUTER_CONFIG_VERSION"] = version
    try:
        configs = _assert_published_config_matches_expectations(workspace.config())
        recorder.configure_session(session, ["configure", "--disable-databricks-ai-tools"])
        yield session, workspace, recorder, configs
    finally:
        if previous is None:
            session.env.pop("SMART_ROUTER_CONFIG_VERSION", None)
        else:
            session.env["SMART_ROUTER_CONFIG_VERSION"] = previous
        session.revert_machine_wide(
            f"{version}-revert",
            "Smart-router preset cleanup left machine-wide agent settings",
        )


@dataclass(frozen=True)
class SessionCase:
    agent: str
    launch_args: tuple[str, ...]
    task: FileTask
    observation: SessionObservation
    requests: tuple[RecordedRequest, ...]
    inference_request: RecordedRequest
    inference_response: RecordedResponse


@dataclass(frozen=True)
class SmartRoutingSessionResults:
    supported: dict[str, set[str]]
    defaults: dict[str, str]
    overrides: dict[str, str]
    no_model_override: dict[str, SessionCase]
    with_model_override: dict[str, SessionCase]


def _file_task(session, agent):
    task = claude_file_task(session) if agent == CLAUDE else FileTask(session)
    task.prompt += " Do not delegate."
    return task


def _run_session(session, recorder, agent, task, launch_args):
    evidence = SessionEvidence(session.home, agent)
    checkpoint = recorder.checkpoint()
    recorder.prepare_launch()
    with Terminal(session, "-".join(launch_args), list(launch_args)) as tui:
        tui.boot(timeout=150)
        tui.submit(task.prompt)
        tui.task(evidence, task)
        tui.exit_normally()
    return evidence.observe(task), recorder.requests_after(checkpoint)


def _assert_single_supported_validation(recorder, checkpoint, agent):
    [request] = [
        r for r in recorder.requests_after(checkpoint) if r.path == routing.VALIDATION_PATH
    ]
    options = request.payload["route_options"]
    assert options and {option["harness"] for option in options} == {agent}
    response = recorder.response_for(request)
    assert response.status_code == 200
    assert response.payload["is_supported"] is True


def _assert_published_config_matches_expectations(published):
    assert published["spec_version"] == 1
    assert published["default_agent"] == CodingAgent.CLAUDE_CODE
    entries = published["enabled_agents"]
    assert len(entries) == 2
    configs = Workspace.agent_configs(published)
    assert set(configs) == {CodingAgent.CLAUDE_CODE, CodingAgent.CODEX}
    agent_configs = {
        CLAUDE: configs[CodingAgent.CLAUDE_CODE],
        CODEX: configs[CodingAgent.CODEX],
    }

    for config in agent_configs.values():
        assert config["smart_routing"]["enabled"] is True
        assert config.get("tracing", {}).get("enabled", False) is False
        assert not config.get("smart_defaults") and not config.get("spend_tiers")
        assert set(config["models"]) == {"model_services"}, (
            "No MPS or schema source is allowed in this CUJ"
        )
        offered = config["models"]["model_services"]
        assert len(set(offered)) >= 2
        assert config["default_models"]["default_model"] in offered

    return agent_configs


def run_smart_routing_journeys(cuj) -> SmartRoutingSessionResults:
    """Run each live journey and collect the evidence used by the tests."""
    session, workspace, recorder = cuj
    published = workspace.config()
    agent_configs = _assert_published_config_matches_expectations(published)

    supported, defaults, overrides = {}, {}, {}
    for agent, config in agent_configs.items():
        offered = config["models"]["model_services"]
        supported[agent] = workspace.model_ids(agent)
        defaults[agent] = config["default_models"]["default_model"]
        overrides[agent] = next(model for model in offered if model != defaults[agent])

    recorder.configure_session(
        session,
        ["configure", "--disable-databricks-ai-tools"],
    )

    no_model_override, with_model_override = {}, {}
    for agent in AGENTS:
        task = _file_task(session, agent)
        observation, requests = _run_session(session, recorder, agent, task, (agent,))
        inference_request = task_inference_request(requests, agent, task.prompt)
        inference_request = served_inference_request(recorder, requests, inference_request, agent)
        no_model_override[agent] = SessionCase(
            agent=agent,
            launch_args=(agent,),
            task=task,
            observation=observation,
            requests=requests,
            inference_request=inference_request,
            inference_response=recorder.response_for(inference_request),
        )

        task = _file_task(session, agent)
        launch_args = (agent, "--model", overrides[agent])
        observation, requests = _run_session(session, recorder, agent, task, launch_args)
        inference_request = task_inference_request(requests, agent, task.prompt)
        inference_request = served_inference_request(recorder, requests, inference_request, agent)
        with_model_override[agent] = SessionCase(
            agent=agent,
            launch_args=launch_args,
            task=task,
            observation=observation,
            requests=requests,
            inference_request=inference_request,
            inference_response=recorder.response_for(inference_request),
        )

    return SmartRoutingSessionResults(
        supported=supported,
        defaults=defaults,
        overrides=overrides,
        no_model_override=no_model_override,
        with_model_override=with_model_override,
    )


@pytest.fixture(scope="class")
def completed_smart_routing_runs(cuj):
    """Run all live journeys once for this CUJ suite and return their captured evidence."""
    return run_smart_routing_journeys(cuj)


class TestCujAutoModelPicker(BaseCujTest):
    WORKSPACE_URL = "https://dbc-1a9622fc-2e91.cloud.databricks.com/"

    def test_codex_auto_picker_selects_main_model_for_completed_task(self, cuj):
        """Scenario: select Auto in Codex's native picker and choose a main model and effort.

        Expected: the chosen model and effort complete a file task while subagent routing stays on.
        After switching to a manual model, selecting Auto opens the main-model chooser again.
        The synthetic Auto ID never reaches gateway inference.
        """
        with smart_router_preset(cuj, SUBAGENT_AUTO_SAVINGS_V0) as (session, _, recorder, configs):
            default = configs[CODEX]["default_models"]["default_model"]
            alternate = next(
                model for model in configs[CODEX]["models"]["model_services"] if model != default
            )
            catalog = session.app_server_handshake(
                ["app-server", "--listen", "stdio://"],
                request=("model/list", {"cursor": None, "limit": 1000, "includeHidden": False}),
                name="codex-auto-model-labels",
            )["result"]["data"]
            alternate_row = next(row for row in catalog if row["model"] == alternate)
            alternate_label = alternate_row["displayName"]
            alternate_effort = alternate_row["supportedReasoningEfforts"][-1]["reasoningEffort"]
            assert alternate_label != alternate
            evidence = SessionEvidence(session.home, CODEX)
            recorder.prepare_launch()
            with Terminal(session, "codex-auto-picker", [CODEX]) as tui:
                tui.boot(timeout=150)
                tui.wait_for(
                    lambda screen: (
                        f"Auto ({default})" in screen and "smart router on" in screen.lower()
                    ),
                    "Auto selected at launch",
                )
                tui.submit("/model")
                tui.wait_for(
                    lambda screen: (
                        "select model" in screen.lower()
                        and re.findall(r"(?m)^\s*(?:[❯›>]\s*)?\d+[.)]\s+(\S+)", screen)[:1]
                        == ["Auto"]
                        and "All models" not in screen
                        and len(re.findall(r"(?m)^\s*(?:[❯›>]\s*)?\d+[.)]\s+\S", screen))
                        >= len(configs[CODEX]["models"]["model_services"]) + 1
                    ),
                    "Auto above all regular models in Codex's picker",
                )
                tui.choose("Select", "Auto")
                tui.choose("Choose the main model", alternate_label)
                tui.choose("Choose the reasoning effort", alternate_effort)
                tui.wait_for(
                    lambda screen: (
                        f"Auto ({alternate})" in screen and "smart router on" in screen.lower()
                    ),
                    "Auto footer with routing on and the selected main model",
                )
                task = _file_task(session, CODEX)
                checkpoint = recorder.checkpoint()
                tui.submit(task.prompt)
                tui.task(evidence, task)
                assert_inference_evidence(recorder, checkpoint, CODEX, task, alternate)
                model_requests = [
                    request
                    for request in recorder.requests_after(checkpoint)
                    if request.path == INFERENCE_PATHS[CODEX]
                    and request.payload.get("model") == alternate
                ]
                assert model_requests
                assert all(
                    request.payload.get("reasoning", {}).get("effort") == alternate_effort
                    for request in model_requests
                )
                assert not any(
                    request.path == ROUTING_PATH for request in recorder.requests_after(checkpoint)
                )
                tui.submit("/model")
                tui.choose("Select", alternate_label)
                tui.wait_for(
                    lambda screen: (
                        "Select Reasoning Level" in screen or "smart router off" in screen.lower()
                    ),
                    "manual model selection",
                )
                if "Select Reasoning Level" in tui.visible:
                    tui.send("\r", "accept the default reasoning level")
                tui.wait_for(
                    lambda screen: "smart router off" in screen.lower(),
                    "manual model with routing off",
                )
                tui.submit("/model")
                tui.choose("Select", "Auto")
                tui.choose("Choose the main model", alternate_label)
                tui.choose("Choose the reasoning effort", alternate_effort)
                tui.wait_for(
                    lambda screen: (
                        "smart router on" in screen.lower()
                        and "Select Reasoning Level" not in screen
                    ),
                    "Auto selected again with routing on",
                )
                tui.exit_normally()

    def test_auto_preset_starts_on_managed_default_and_toggles_routing(self, cuj):
        """Scenario: select the Auto preset, launch Claude, switch to manual, then back.

        Expected: Auto starts with the managed default and ON in its band and footer.
        Both show OFF for a regular model and ON after selecting a different Auto main model.
        The session sends one routes:validate request, answered HTTP 200 with is_supported true,
        and choosing Auto again reuses that verdict without another request.
        Launch preserves model metadata while retargeting the recording proxy.
        Model selections preserve the launched managed settings.
        The selected alternate main model serves a file task before and after restarting
        Claude without a model override. The existing
        preset journey also exercises Auto main/subagent inference and routing decisions.
        """
        with smart_router_preset(cuj, SUBAGENT_AUTO_SAVINGS_V0) as (
            session,
            workspace,
            recorder,
            configs,
        ):
            default = configs[CLAUDE]["default_models"]["default_model"]
            settings = json.loads(MANAGED_PATHS[0].read_text())
            assert settings["modelPicker"]["replaceBuiltInOptions"] is True
            picker_rows = settings["modelPicker"]["options"]
            auto_rows = [row for row in picker_rows if row["model"].startswith("ug-auto-")]
            assert len(auto_rows) == 1 and auto_rows[0]["label"] == "Auto"
            assert settings["modelOverrides"][auto_rows[0]["model"]] == default
            rows = [row for row in picker_rows if not row["model"].startswith("ug-auto-")]
            row = next(row for row in rows if row["model"] == default)
            label = row["label"].removeprefix("Claude ")
            alternate = next(row for row in rows if row["model"] != default)
            assert canonical_model(alternate["model"]) in {
                canonical_model(model) for model in configs[CLAUDE]["models"]["model_services"]
            }
            alternate_label = alternate["label"].removeprefix("Claude ")
            neighbor_label = next(
                row["label"].removeprefix("Claude ")
                for row in rows
                if row["model"] != alternate["model"]
            )

            def check_main_model_turn(tui):
                checkpoint = recorder.checkpoint()
                task = _file_task(session, CLAUDE)
                tui.submit(task.prompt)
                tui.task(evidence, task)
                assert_inference_evidence(recorder, checkpoint, CLAUDE, task, alternate["model"])
                assert not any(
                    request.path == ROUTING_PATH for request in recorder.requests_after(checkpoint)
                )

            validation_checkpoint = recorder.checkpoint()
            recorder.prepare_launch()
            evidence = SessionEvidence(session.home, CLAUDE)
            with Terminal(session, "auto-preset-toggles", [CLAUDE]) as tui:
                tui.boot(timeout=150)
                expected_settings = {
                    **settings,
                    "apiKeyHelper": settings["apiKeyHelper"].replace(
                        workspace.url.rstrip("/"), recorder.url
                    ),
                    "env": {
                        **settings["env"],
                        "ANTHROPIC_BASE_URL": settings["env"]["ANTHROPIC_BASE_URL"].replace(
                            workspace.url.rstrip("/"), recorder.url
                        ),
                    },
                }
                managed_before = MANAGED_PATHS[0].read_bytes()
                assert json.loads(managed_before) == expected_settings
                tui.wait_for(
                    lambda s: (
                        f"Auto ({label})" in "\n".join(s.splitlines()[-4:])
                        and _smart_router_band_shown(tui, enabled=True, first_prompt=False)
                        and _smart_router_hint_shown(tui, enabled=True)
                    ),
                    "startup Auto with the managed default and ON band and footer",
                )
                tui.submit("/model")
                tui.wait_for(lambda s: "Select model" in s, "the native model picker")
                auto_rows = [
                    line for line in tui.visible.splitlines() if re.search(r"\d+\.\s+Auto\b", line)
                ]
                assert len(auto_rows) == 1 and "✔" in auto_rows[0], tui.visible
                tui.choose("Select model", label)
                tui.wait_for(
                    lambda s: (
                        "Set model to" in s
                        and "Auto (" not in "\n".join(s.splitlines()[-4:])
                        and _smart_router_band_shown(tui, enabled=False, first_prompt=False)
                        and _smart_router_hint_shown(tui, enabled=False)
                    ),
                    "manual model with OFF band and footer",
                )
                tui.submit("/model auto")

                def main_model_focused(label):
                    # Claude draws the focused Select option in reverse video.
                    return any(
                        "".join(
                            cell.data for _, cell in sorted(line.items()) if cell.reverse
                        ).strip()
                        == label
                        for line in tui.screen.buffer.values()
                    )

                tui.wait_for(
                    lambda s: "Auto mode: Choose" in s and main_model_focused(label),
                    "the Auto selector focused on the current main model",
                )
                menu = tui.visible.split("Subagents will be smart routed.", 1)[1].splitlines()
                assert label in menu[1] and "▴" not in menu[1], tui.visible
                tui.send("\x1b[B", "focus " + alternate_label)
                tui.wait_for(
                    lambda _: main_model_focused(alternate_label), "the alternate main model"
                )
                tui.send("\r", "save " + alternate_label + " as the Auto main model")
                tui.wait_for(
                    lambda s: (
                        "Auto mode: Choose" not in s
                        and f"Auto ({alternate_label})" in "\n".join(s.splitlines()[-4:])
                        and _smart_router_band_shown(tui, enabled=True, first_prompt=False)
                        and _smart_router_hint_shown(tui, enabled=True)
                    ),
                    "the restored Auto ON band and footer",
                )
                assert "Auto mode: main model" not in " ".join(tui.visible.split())
                # TODO: Restore once Claude supports friendly Auto aliases in the header and /status.
                # assert "ug-auto" not in tui.visible
                check_main_model_turn(tui)
                tui.submit("/model auto")
                tui.wait_for(
                    lambda s: "Auto mode: Choose" in s and main_model_focused(alternate_label),
                    "the current Auto main model",
                )
                tui.send("\x1b[B", "focus another main model without selecting it")
                tui.wait_for(lambda s: main_model_focused(neighbor_label), "another model's focus")
                tui.send("\x1b", "dismiss the chooser without saving")
                tui.wait_for(
                    lambda s: (
                        "Auto mode: Choose" not in s
                        and f"Auto ({alternate_label})" in "\n".join(s.splitlines()[-4:])
                    ),
                    "the unchanged model after Escape",
                )
                tui.submit("/model auto")
                tui.wait_for(lambda s: main_model_focused(alternate_label), "the unchanged model")
                tui.send("\r", "save the unchanged Auto main model")
                tui.wait_for(
                    lambda s: (
                        "Auto mode: Choose" not in s and _smart_router_hint_shown(tui, enabled=True)
                    ),
                    "the unchanged Auto selection saved without reopening its selector",
                )
                assert "re-read the full conversation" not in " ".join(tui.visible.split())
                tui.exit_normally()
            _assert_single_supported_validation(recorder, validation_checkpoint, CLAUDE)
            recorder.prepare_launch()
            with Terminal(session, "auto-preset-restarted", [CLAUDE]) as tui:
                tui.boot(timeout=150)
                tui.wait_for(
                    lambda s: (
                        f"Auto ({alternate_label})" in "\n".join(s.splitlines()[-4:])
                        and _smart_router_hint_shown(tui, enabled=True)
                    ),
                    "the saved Auto main model after restart",
                )
                check_main_model_turn(tui)
                tui.exit_normally()
            assert MANAGED_PATHS[0].read_bytes() == managed_before


class TestCujSmartRouting(BaseCujTest):
    WORKSPACE_URL = "https://dbc-1a9622fc-2e91.cloud.databricks.com/"

    @pytest.mark.parametrize(
        "SMART_ROUTER_CONFIG_VERSION, agent",
        [(version, agent) for version in SMART_ROUTER_CONFIG_VERSIONS for agent in AGENTS]
        + [(SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL, CODEX)]
        + [(SUBAGENT_AUTO_SAVINGS_V0, agent) for agent in AGENTS],
    )
    def test_smart_router_preset_routes_first_prompt_then_explicit_native_subagent(
        self, cuj, agent, SMART_ROUTER_CONFIG_VERSION
    ):
        """Scenario: launch one agent with a preset, run a no-delegation file task, then ask for a subagent.

        Expected: the agent's resolved flags determine whether the first prompt is routed
        (one HTTP 200 decision matching the prompt, and the routed model serves inference),
        whether orchestrator context and smart-router attribution are present,
        and that no child session exists after the first prompt. A second prompt then makes
        a native child complete the delegated file task even when routing is disabled.
        When subagent routing is on, a decision correlated with the child task is recorded,
        the child's inference uses the selected model, and the recipe correlates with the
        launch turn; when off, no decision, recipe, or orchestrator context appears. Claude
        then reports no running background tasks. Blind presets show no routed-model
        notices or cards while the child runs or after it completes. For every Claude preset,
        /smart-router logs shows a nonempty session decision list, including when inline
        model details are hidden.
        After the completed child and parent turns, both agents under the Auto savings
        preset (and Codex under the blinded savings preset) show a numeric estimate when
        routing changed a model and omit it when every routed response used the main model.
        Savings may be zero or negative.
        The agent exits cleanly after closing the logs pane.
        """
        with smart_router_preset(cuj, SMART_ROUTER_CONFIG_VERSION) as (
            session,
            workspace,
            recorder,
            configs,
        ):
            flags = _preset_flags(SMART_ROUTER_CONFIG_VERSION, agent)
            subagent_routed = flags.subagent_routed
            first_prompt_routed = flags.first_prompt_routed
            orchestrator_enabled = flags.orchestrator_enabled
            supported = workspace.model_ids(agent)
            evidence = SessionEvidence(session.home, agent)
            existing_sessions = set(agent_sessions(session, agent))
            decisions_path = session.home / ".ucode" / f"{agent}-smart-routing-decisions.jsonl"
            original_decisions = read_jsonl(decisions_path)
            task = FileTask(session)
            task.prompt += " Do not delegate."
            checkpoint = recorder.checkpoint()
            recorder.prepare_launch()
            # A reminder scheduled to check on the subagent outlives it and blocks /exit.
            launch = (
                [agent, "--", "--disallowedTools", "ScheduleWakeup,CronCreate"]
                if agent == CLAUDE
                else [agent]
            )
            with Terminal(session, f"{SMART_ROUTER_CONFIG_VERSION}-{agent}", launch) as tui:
                tui.boot(timeout=150)
                tui.submit(task.prompt)
                tui.task(evidence, task)
                requests = recorder.requests_after(checkpoint)
                routes = [request for request in requests if request.path == ROUTING_PATH]
                assert len(routes) == int(first_prompt_routed), (agent, routes)
                expected_model = configs[agent]["default_models"]["default_model"]
                if first_prompt_routed:
                    assert routes[0].payload["task"]["prompt"] == task.prompt
                    response = recorder.response_for(routes[0])
                    assert response.status_code == 200
                    selections = response.payload["route_selection"]
                    assert len(selections) == 1
                    expected_model = selections[0]["route_option"]["model"]
                    options = routes[0].payload["route_options"]
                    offered = {canonical_model(option["model"]) for option in options}
                    assert options and all(option["harness"] == agent for option in options)
                    assert offered <= {canonical_model(model) for model in supported}
                    selected = canonical_model(expected_model)
                    assert selected in offered and selected.startswith("system.ai."), selected
                inference = task_inference_request(requests, agent, task.prompt)
                inference = served_inference_request(recorder, requests, inference, agent)
                assert canonical_model(inference.payload["model"]) == canonical_model(
                    expected_model
                )
                evidence.assert_applied(task, supported, expected=expected_model)
                if agent == CODEX:
                    if subagent_routed:
                        assert "x-codex-turn-metadata" in inference.headers, (
                            f"{agent}: missing x-codex-turn-metadata on parent inference"
                        )
                    launch_metadata = json.loads(
                        inference.headers.get("x-codex-turn-metadata", "{}")
                    )
                    assert "smart_router_recipe_name" not in inference.payload
                    if subagent_routed:
                        assert launch_metadata["agent_name"] == "/root"
                        assert launch_metadata["smart_router_state"] == "on"
                    else:
                        assert "smart_router_state" not in launch_metadata
                    assert inference.headers.get(
                        "databricks-smart-router-recipe"
                    ) == launch_metadata.get("smart_router_recipe_name")
                elif agent == CLAUDE:
                    launch_metadata = inference.payload
                    assert "databricks-smart-router-recipe" not in inference.headers
                else:
                    raise AssertionError(f"Unsupported agent: {agent}")
                launch_recipe = launch_metadata.get("smart_router_recipe_name")
                if subagent_routed:
                    assert (
                        isinstance(launch_recipe, str)
                        and launch_recipe.strip()
                        and launch_recipe != "DISABLED"
                    )
                    if first_prompt_routed:
                        assert routes[0].payload["route_selector"]["router_name"] == launch_recipe
                else:
                    assert "smart_router_recipe_name" not in launch_metadata
                assert (ORCHESTRATOR_CONTEXT.encode() in inference.body) == orchestrator_enabled, (
                    agent
                )
                assert not any(
                    is_child_session(agent, path, records)
                    for path, records in agent_sessions(session, agent).items()
                    if path not in existing_sessions
                ), agent

                child_task = FileTask(session)
                child_task.prompt = child_task.delegate_prompt
                decision_count = len(read_jsonl(decisions_path))
                checkpoint = recorder.checkpoint()
                existing_sessions = set(agent_sessions(session, agent))
                show_subagent_model = subagent_model_visible(
                    resolve_environment(
                        {"SMART_ROUTER_CONFIG_VERSION": SMART_ROUTER_CONFIG_VERSION}, agent=agent
                    )
                )

                def check_subagent_screen(screen):
                    if not show_subagent_model:
                        assert not re.search(
                            r"Selected Model\s*:|Launched Model\s*:|"
                            r"Using Unity Gateway Smart Router - Subagent|Smart Routing verified",
                            screen,
                        ), screen
                    return False

                tui.submit(child_task.prompt)
                # The parent can resume a finished child before replying; wait for its
                # reply so /tasks sees that run.
                tui.wait_until(
                    lambda: (
                        child_task.completed(session, agent, child=True)
                        and child_task.completed(session, agent)
                    ),
                    "completed native subagent file task and parent reply",
                    on_screen=check_subagent_screen,
                )
                check_subagent_screen("\n".join(tui.screen.display))
                children = {
                    path: records
                    for path, records in agent_sessions(session, agent).items()
                    if path not in existing_sessions and is_child_session(agent, path, records)
                }
                completed_children = {
                    path: records
                    for path, records in children.items()
                    if any(
                        child_task.value in answer for answer in assistant_answers(agent, records)
                    )
                }
                assert completed_children, (agent, children.keys())
                decisions = read_jsonl(decisions_path)[decision_count:]
                task_field = "task_sha256" if agent == CODEX else "task_name"
                decision_tasks = {decision[task_field] for decision in decisions}
                requests = recorder.requests_after(checkpoint)
                routes = []
                for request in requests:
                    if request.path != ROUTING_PATH:
                        continue
                    prompt = request.payload.get("task", {}).get("prompt")
                    if not isinstance(prompt, str):
                        continue
                    key = (
                        hashlib.sha256(prompt.encode("utf-8")).hexdigest()
                        if agent == CODEX
                        else prompt
                    )
                    if key in decision_tasks:
                        routes.append(request)
                assert bool(routes) == subagent_routed, (agent, routes)
                if subagent_routed:
                    assert_subagent_routed(
                        session,
                        agent,
                        child_task,
                        decision_ids={decision["decision_id"] for decision in decisions},
                    )
                    route_prompt = routes[0].payload["task"]["prompt"]
                    assert isinstance(route_prompt, str) and route_prompt.strip()
                    if agent == CLAUDE:
                        assert child_task.filename in route_prompt
                    response = recorder.response_for(routes[0])
                    assert response.status_code == 200
                    selections = response.payload["route_selection"]
                    assert len(selections) == 1
                    inference = task_inference_request(
                        requests,
                        agent,
                        route_prompt,
                        after=routes[0].sequence,
                    )
                    inference = served_inference_request(recorder, requests, inference, agent)
                    assert canonical_model(inference.payload["model"]) == canonical_model(
                        selections[0]["route_option"]["model"]
                    )
                    assert routes[0].payload["route_selector"]["router_name"] == launch_recipe
                    if agent == CODEX:
                        assert "x-codex-turn-metadata" in inference.headers, (
                            f"{agent}: missing x-codex-turn-metadata on child inference"
                        )
                        child_metadata = json.loads(inference.headers["x-codex-turn-metadata"])
                        assert child_metadata["agent_name"].startswith("/root/")
                        assert child_metadata["agent_name"].endswith("__sr_on")
                        assert "smart_router_recipe_name" not in inference.payload
                        assert (
                            inference.headers.get("databricks-smart-router-recipe") == launch_recipe
                        )
                    elif agent == CLAUDE:
                        child_metadata = inference.payload
                        assert "databricks-smart-router-recipe" not in inference.headers
                    else:
                        raise AssertionError(f"Unsupported agent: {agent}")
                    assert child_metadata.get("smart_router_recipe_name") == launch_recipe
                else:
                    assert read_jsonl(decisions_path) == original_decisions
                    assert not any(
                        "databricks-smart-router-recipe" in request.headers
                        or "smart_router_recipe_name" in request.payload
                        or ORCHESTRATOR_CONTEXT.encode() in request.body
                        for request in requests
                    ), agent
                    if agent == CODEX:
                        for request in requests:
                            metadata = json.loads(
                                request.headers.get("x-codex-turn-metadata", "{}")
                            )
                            assert "smart_router_recipe_name" not in metadata
                            assert "smart_router_state" not in metadata
                if agent == CLAUDE:
                    tui.wait_for_background_tasks()
                    tui.submit("/smart-router logs")
                    routed_count = r"\b[1-9]\d* routed prompts? this session\b"
                    tui.wait_for(
                        lambda screen: (
                            "Smart Router logs" in screen and re.search(routed_count, screen)
                        ),
                        "Smart Router logs with at least one recorded decision",
                    )
                    tui.send("\x1b", "close Smart Router logs")
                    tui.wait_for(
                        lambda screen: not re.search(routed_count, screen),
                        "the prompt after closing Smart Router logs",
                    )
                if flags.savings_enabled:
                    baseline = canonical_model(configs[agent]["default_models"]["default_model"])
                    # Routing can keep the main model. The matched native child turns above
                    # establish what actually ran; the prompt cannot guarantee a saving.
                    routed_models = {canonical_model(d["requested_model"]) for d in decisions}
                    model_changed = any(
                        model != baseline
                        for model in {canonical_model(expected_model), *routed_models}
                    )
                    tui.wait_for(
                        lambda screen: (
                            _claude_savings_matches_selection
                            if agent == CLAUDE
                            else _codex_savings_matches_selection
                        )(screen, model_changed=model_changed),
                        f"{agent} savings UI matching the actual routed model selection",
                        stable_for=0.5,
                    )
                    # Retain the native ANSI output before /exit clears the footer.
                    session.record(
                        f"{agent}-savings-ui.json",
                        {
                            "baseline_model": baseline,
                            "routed_models": sorted(routed_models),
                            "estimate_expected": model_changed,
                            "terminal": {"rows": tui.screen.lines, "columns": tui.screen.columns},
                            "transcript": "".join(tui.output),
                            "screen": tui.visible,
                        },
                    )
                tui.exit_normally()

    @pytest.mark.parametrize("SMART_ROUTER_CONFIG_VERSION", SMART_ROUTER_CONFIG_VERSIONS)
    def test_smart_router_preset_claude_status_band_and_hint_row_follow_launch_and_toggles(
        self, cuj, SMART_ROUTER_CONFIG_VERSION
    ):
        """Scenario: launch Claude with a preset, run one file task, then toggle /smart-router off and on.

        Expected: at launch the status band shows ON with the preset's routing scope and the
        prompt hint row ends with smart router ON. After the launch turn completes the band is
        hidden and the hint row still shows ON. Each toggle (off, then on) shows the matching
        band, flips the hint row immediately, and after a following completed file task the
        band is hidden again while the hint row keeps the toggled state. No delegation or
        background-task wait is involved.
        """
        with smart_router_preset(cuj, SMART_ROUTER_CONFIG_VERSION) as (session, _, recorder, _):
            first_prompt_routed = _preset_flags(
                SMART_ROUTER_CONFIG_VERSION, CLAUDE
            ).first_prompt_routed
            evidence = SessionEvidence(session.home, CLAUDE)
            task = FileTask(session)
            task.prompt += " Do not delegate."
            recorder.prepare_launch()
            with Terminal(session, f"{SMART_ROUTER_CONFIG_VERSION}-claude-band", [CLAUDE]) as tui:
                tui.boot(timeout=150)
                tui.wait_for(
                    lambda _: _smart_router_band_shown(
                        tui, enabled=True, first_prompt=first_prompt_routed
                    ),
                    "the ON Smart Router band with the preset's routing scope",
                )
                tui.wait_for(
                    lambda _: _smart_router_hint_shown(tui, enabled=True),
                    "smart router ON in the prompt hint row",
                )
                tui.submit(task.prompt)
                tui.task(evidence, task)
                tui.wait_for(
                    lambda _: (
                        _smart_router_band_hidden(tui)
                        and _smart_router_hint_shown(tui, enabled=True)
                    ),
                    "the Smart Router band hidden after the launch turn, with "
                    "smart router ON left in the prompt hint row",
                )
                for enabled in (False, True):
                    tui.submit(f"/smart-router {'on' if enabled else 'off'}")
                    tui.wait_for(
                        lambda _, enabled=enabled: _smart_router_band_shown(
                            tui, enabled=enabled, first_prompt=first_prompt_routed
                        ),
                        f"the {'ON' if enabled else 'OFF'} Smart Router band",
                    )
                    state = "ON" if enabled else "OFF"
                    # The hint row flips with the toggle itself, before any turn.
                    tui.wait_for(
                        lambda _, enabled=enabled: _smart_router_hint_shown(tui, enabled=enabled),
                        f"smart router {state} in the prompt hint row after the toggle",
                    )
                    # The band covers the toggle's first turn and is gone by the second;
                    # the hint row keeps the state.
                    follow_up = _file_task(session, CLAUDE)
                    tui.submit(follow_up.prompt)
                    tui.task(evidence, follow_up)
                    tui.wait_for(
                        lambda _, enabled=enabled: (
                            _smart_router_band_hidden(tui)
                            and _smart_router_hint_shown(tui, enabled=enabled)
                        ),
                        f"the {state} Smart Router band hidden by the second turn, with "
                        f"smart router {state} left in the prompt hint row",
                    )
                tui.exit_normally()

    @pytest.mark.parametrize(
        ("agent", "version"), [(CLAUDE, SUBAGENT_ORCH_V0_CLAUDE_ONLY), (CODEX, SUBAGENT_ORCH_V0)]
    )
    def test_supported_model_list_passes_startup_route_validation_and_routing_stays_on(
        self, cuj, agent, version
    ):
        """Scenario: launch the agent with the published model list.

        Expected: ug sends one routes:validate request with the session's route options for that
        agent, the Gateway answers HTTP 200 with is_supported true, and Smart Router stays ON
        without the unsupported warning (Claude's band and prompt hint row, Codex's footer).
        """
        with smart_router_preset(cuj, version) as (session, _, recorder, _):
            checkpoint = recorder.checkpoint()
            recorder.prepare_launch()
            with Terminal(session, f"startup-route-validation-supported-{agent}", [agent]) as tui:
                tui.boot(timeout=150)
                if agent == CLAUDE:
                    tui.wait_for(
                        lambda _: (
                            _smart_router_band_shown(tui, enabled=True, first_prompt=False)
                            and _smart_router_hint_shown(tui, enabled=True)
                        ),
                        "the ON Smart Router band and smart router ON in the prompt hint row",
                    )
                else:
                    tui.wait_for(
                        lambda _: any(
                            re.search(r"smart router\s+ON\b", line) for line in tui.screen.display
                        ),
                        "smart router ON in the Codex footer",
                    )
                assert not any("isn't supported" in line for line in tui.screen.display)
                tui.exit_normally()
            _assert_single_supported_validation(recorder, checkpoint, agent)

    @pytest.mark.parametrize("version", (FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0, SUBAGENT_ORCH_V0))
    def test_codex_app_server_route_command_prints_the_routers_first_prompt_pick(
        self, cuj, monkeypatch, version
    ):
        """Scenario: launch `ug codex app-server` with a routing file path, then run its command.

        Expected: a preset that routes Codex's first prompt writes the file. Its command, run
        with a prompt on stdin and only the file's env selecting the preset, sends one
        routes:select request for that prompt with Codex route options and prints the router's
        selection as the Codex model. A preset that leaves the first prompt unrouted writes no file.
        """
        with smart_router_preset(cuj, version) as (session, _, recorder, _):
            routing_file = session.home / f"{version}-first-prompt-routing.json"
            with monkeypatch.context() as patch:
                patch.setitem(
                    session.env, codex_first_prompt_util.ROUTING_FILE_ENV_VAR, str(routing_file)
                )
                session.app_server_handshake(
                    ["app-server", "--listen", "stdio://"], name=f"first-prompt-route-{version}"
                )
            if not _preset_flags(version, CODEX).first_prompt_routed:
                assert not routing_file.exists()
                return
            route = json.loads(routing_file.read_text())
            task = FileTask(session)
            checkpoint = recorder.checkpoint()
            with monkeypatch.context() as patch:
                # The client didn't launch ug, so only the file's env may select the preset.
                patch.delitem(session.env, "SMART_ROUTER_CONFIG_VERSION")
                for name, value in route["env"].items():
                    patch.setitem(session.env, name, value)
                printed = session.run(
                    *route["command"][1:], binary=Path(route["command"][0]), input_text=task.prompt
                ).stdout
            [request] = [r for r in recorder.requests_after(checkpoint) if r.path == ROUTING_PATH]
            assert request.payload["task"]["prompt"] == task.prompt
            assert all(option["harness"] == CODEX for option in request.payload["route_options"])
            response = recorder.response_for(request)
            assert response.status_code == 200
            [selection] = response.payload["route_selection"]
            assert canonical_model(printed.strip()) == canonical_model(
                selection["route_option"]["model"]
            )

    @pytest.mark.parametrize("agent", AGENTS)
    def test_agent_completes_real_first_prompt_file_task_without_model_override(
        self, completed_smart_routing_runs, agent
    ):
        case = completed_smart_routing_runs.no_model_override[agent]
        assert case.launch_args == (agent,)
        assert case.task.value not in case.task.prompt
        assert case.observation.turn is not None
        assert case.task.value in case.observation.turn.answer

    def test_managed_smart_routing_orchestrates_claude_without_routing_the_first_prompt(
        self, completed_smart_routing_runs
    ):
        case = completed_smart_routing_runs.no_model_override[CLAUDE]
        assert not [request for request in case.requests if request.path == ROUTING_PATH]
        assert ORCHESTRATOR_CONTEXT.encode() in case.inference_request.body

    def test_managed_smart_routing_orchestrates_codex_without_routing_the_first_prompt(
        self, completed_smart_routing_runs
    ):
        """Scenario: launch supported Codex with managed smart routing and run a no-delegation task.

        Expected: Codex's first prompt completes on the managed default without a routing
        request. Its inference carries the selected recipe and Smart Router Orchestrator context.
        """
        case = completed_smart_routing_runs.no_model_override[CODEX]
        assert not [request for request in case.requests if request.path == ROUTING_PATH]
        assert case.inference_request.headers["databricks-smart-router-recipe"]
        assert ORCHESTRATOR_CONTEXT.encode() in case.inference_request.body

    @pytest.mark.parametrize("agent", AGENTS)
    def test_admin_default_model_serves_the_first_prompt(self, completed_smart_routing_runs, agent):
        case = completed_smart_routing_runs.no_model_override[agent]
        expected = completed_smart_routing_runs.defaults[agent]
        assert canonical_model(case.inference_request.payload["model"]) == canonical_model(expected)
        assert case.inference_response.status_code == 200
        result = case.observation.assert_applied(
            case.task,
            completed_smart_routing_runs.supported[agent],
            expected=expected,
        )
        assert case.task.value in result["answer"]

    @pytest.mark.parametrize("agent", AGENTS)
    def test_with_model_override_bypasses_router_and_uses_requested_model(
        self, completed_smart_routing_runs, agent
    ):
        case = completed_smart_routing_runs.with_model_override[agent]
        expected = completed_smart_routing_runs.overrides[agent]
        assert case.launch_args == (agent, "--model", expected)
        assert not [request for request in case.requests if request.path == ROUTING_PATH]
        inference_model = case.inference_request.payload["model"]
        if agent == CLAUDE:
            assert inference_model == expected
        else:
            assert canonical_model(inference_model) == canonical_model(expected)
        assert case.inference_response.status_code == 200
        case.observation.assert_applied(
            case.task,
            completed_smart_routing_runs.supported[agent],
            expected=expected,
        )

    @pytest.mark.skip(reason="Requires a separate read-only workspace with routing disabled")
    def test_routing_disabled_fresh_sessions_use_defaults_without_router_decisions(self):
        """Covered when a second, preconfigured routing-disabled CUJ workspace is available."""
