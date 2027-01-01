"""Smart-routing CUJ: execute once, then report each contract assertion separately."""

import json
import re
import subprocess
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.integration.utils.evidence import (
    FileTask,
    agent_sessions,
    assert_subagent_routed,
    assistant_answers,
    is_child_session,
    read_jsonl,
)
from tests.integration.utils.terminal import AgentTerminal
from ucode.constants import ENABLE_SUBAGENT_ROUTING_ENV_VAR
from ucode.smart_routing import codex_first_prompt_util, config, orchestrator, routing
from ucode.smart_routing.config import (
    FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0,
    SUBAGENT_AUTO_SAVINGS_V0,
    SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL,
    SUBAGENT_ORCH_V0,
    SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL,
    SUBAGENT_ORCH_V0_CLAUDE_ONLY,
    SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1,
    resolve_environment,
    subagent_model_visible,
)
from ucode.smart_routing.session_env import SESSION_ENV_VAR

from .base import BaseCujTest
from .helpers.constants import (
    CLAUDE,
    CODEX,
    CODEX_LUNA_MODEL,
    INFERENCE_PATHS,
    MANAGED_PATHS,
    CodingAgent,
)
from .helpers.evidence import (
    ROUTING_PATH,
    SessionEvidence,
    SessionObservation,
    assert_inference_evidence,
    assert_prompt_routes,
    assert_subagent_routing_evidence,
    canonical_model,
    claude_file_task,
    completed_codex_usage_reports,
    completed_turn,
    message_text,
    recorded_routes,
    served_inference_request,
    task_inference_request,
)
from .helpers.poll import poll
from .helpers.session import temporary_session_environment
from .helpers.terminal import Terminal
from .helpers.tui_request_recorder import RecordedRequest, RecordedResponse
from .helpers.workspace import Workspace

CUJ_NAME = "CUJ 4 · Smart routing"
pytestmark = pytest.mark.harness_latest

AGENTS = (CLAUDE, CODEX)
USAGE_BASE_URL = "https://usage-e2e.example.com"
USAGE_LINK_PREFIX = f"Full session breakdown (updates within 5m): {USAGE_BASE_URL}/sessions/"
ORCHESTRATOR_CONTEXT = "Smart Router Orchestrator is on for this session."
SMART_ROUTER_CONFIG_VERSIONS = (
    FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0,
    SUBAGENT_ORCH_V0,
    SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL,
)


def _named_claude_child_completion(sessions, existing, prompt, requested_model):
    """Return the assignment only after this child hands back and the parent answers."""
    for path, records in sessions.items():
        if path in existing or is_child_session(CLAUDE, path, records):
            continue
        prompts = [
            i
            for i, row in enumerate(records)
            if row.get("type") == "user"
            and message_text(row.get("message", {}).get("content")) == prompt
        ]
        if not prompts:
            continue
        for row in records[prompts[-1] + 1 :]:
            message = row.get("message", {})
            content = message.get("content", []) if isinstance(message, dict) else []
            if row.get("type") != "assistant" or not isinstance(content, list):
                continue
            for part in content:
                if (
                    not isinstance(part, dict)
                    or part.get("type") != "tool_use"
                    or part.get("name") != "Agent"
                ):
                    continue
                tool_input = part.get("input")
                if not isinstance(tool_input, dict):
                    continue
                selected = tool_input.get("model")
                if not isinstance(selected, str) or requested_model not in selected.lower():
                    continue
                assignment = tool_input.get("prompt")
                if not isinstance(assignment, str) or not assignment:
                    continue
                prefix = path.removesuffix(".jsonl") + "/subagents/agent-"
                for child_path, child_records in sessions.items():
                    if child_path in existing or not child_path.startswith(prefix):
                        continue
                    if not any(
                        child.get("type") == "user"
                        and message_text(child.get("message", {}).get("content")) == assignment
                        for child in child_records
                    ):
                        continue
                    if not any(
                        re.search(r"(?i)(?<!\w)(?:2|two)(?!\w)", answer)
                        for answer in assistant_answers(CLAUDE, child_records)
                    ):
                        continue
                    child_id = Path(child_path).stem.removeprefix("agent-")
                    for index, parent_row in enumerate(records[prompts[-1] + 1 :], prompts[-1] + 1):
                        parent_message = parent_row.get("message", {})
                        text = (
                            parent_message.get("content")
                            if isinstance(parent_message, dict)
                            else None
                        )
                        origin = parent_row.get("origin", {})
                        if (
                            parent_row.get("type") != "user"
                            or parent_row.get("isMeta") is not True
                            or not isinstance(origin, dict)
                            or origin.get("kind") != "peer"
                            or origin.get("from") != child_id
                            or not isinstance(text, str)
                            or not re.search(r"(?i)(?<!\w)(?:2|two)(?!\w)", text)
                        ):
                            continue
                        for final_row in records[index + 1 :]:
                            message = final_row.get("message", {})
                            if (
                                final_row.get("type") == "assistant"
                                and isinstance(message, dict)
                                and message.get("stop_reason") in ("end_turn", "stop_sequence")
                                and any(
                                    re.search(r"(?i)(?<!\w)(?:2|two)(?!\w)", answer)
                                    for answer in assistant_answers(CLAUDE, [final_row])
                                )
                            ):
                                return assignment
    return None


def _named_codex_child_completion(sessions, existing, prompt, requested_model):
    """Return the named child's assignment after its and the parent's turns finish."""
    task = SimpleNamespace(prompt=prompt, value="2")
    for path, records in sessions.items():
        if path in existing or is_child_session(CODEX, path, records):
            continue
        parent = completed_turn(CODEX, records, task)
        if parent is None:
            continue
        events = [
            (index, row.get("payload", {}).get("item", {}))
            for index, row in enumerate(records)
            if row.get("type") == "event_msg"
            and row.get("payload", {}).get("type") == "item_completed"
            and row.get("payload", {}).get("turn_id") == parent.turn_id
            and isinstance(row.get("payload", {}).get("item"), dict)
        ]
        parent_finish = next(
            index
            for index, row in enumerate(records)
            if row.get("type") == "event_msg"
            and row.get("payload", {}).get("type") == "task_complete"
            and row["payload"].get("turn_id") == parent.turn_id
        )
        for _, item in events:
            if item.get("type") != "SubAgentActivity" or item.get("kind") != "started":
                continue
            model = item.get("model")
            child_id = item.get("agent_thread_id")
            child_path = item.get("agent_path")
            if not isinstance(model, str) or requested_model not in model.lower():
                continue
            if not isinstance(child_id, str) or not isinstance(child_path, str):
                continue
            if not any(
                index < parent_finish
                and event.get("type") == "SubAgentActivity"
                and event.get("kind") == "completed"
                and event.get("agent_thread_id") == child_id
                for index, event in events
            ):
                continue
            for child_file, child_records in sessions.items():
                if child_file in existing or not is_child_session(CODEX, child_file, child_records):
                    continue
                metadata = next(
                    (
                        row.get("payload", {})
                        for row in child_records
                        if row.get("type") == "session_meta"
                    ),
                    {},
                )
                if (
                    metadata.get("id") != child_id
                    or metadata.get("parent_thread_id") != parent.session_id
                ):
                    continue
                if not any(
                    re.search(r"(?i)(?<!\w)(?:2|two)(?!\w)", answer)
                    for answer in assistant_answers(CODEX, child_records)
                ):
                    continue
                for row in child_records:
                    payload = row.get("payload", {})
                    if (
                        row.get("type") != "response_item"
                        or payload.get("type") != "agent_message"
                        or payload.get("recipient") != child_path
                    ):
                        continue
                    for part in payload.get("content", []):
                        if not isinstance(part, dict):
                            continue
                        text = part.get("text")
                        if (
                            part.get("type") == "input_text"
                            and isinstance(text, str)
                            and "\nPayload:\n" in text
                        ):
                            return text.split("\nPayload:\n", 1)[1]
                        if part.get("type") == "encrypted_content" and part.get(
                            "encrypted_content"
                        ):
                            return child_path.rsplit("/", 1)[-1]
    return None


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


def _claude_usage_link_is_visible(screen, session_id=None):
    docked = [line.partition("│")[2] for line in screen.splitlines() if "│" in line]
    if any("Open Claude's Usage screen" in line for line in docked):
        screen = "\n".join(docked)
    compact = "".join(screen.split())
    prefix = "".join(USAGE_LINK_PREFIX.split())
    identifier = (
        re.escape(session_id) if session_id else r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    )
    match = re.search(re.escape(prefix) + identifier, compact)
    requests = compact.find("Requests(completedresponses;newestlast)")
    return match is not None and (requests == -1 or match.end() <= requests)


def _claude_usage_report_is_visible(screen, *, model_changed, routed_models):
    """Require usage and request rows consistent with the observed routing decisions."""
    docked = [line.partition("│")[2] for line in screen.splitlines() if "│" in line]
    if any("Actual estimated cost:" in line for line in docked):
        # Native Claude can place a full pane beside the conversation and prompt.
        # Only the pane may supply the report's costs and routed model names.
        screen = "\n".join(docked)
    if re.search(r"(?m)^\s*❯", screen):
        return False
    patterns = (
        r"Actual estimated cost:\s+<?\$[\d,]+\.\d{4}\b",
        r"Baseline estimated cost:\s+<?\$[\d,]+\.\d{4}\b",
        r"Smart Routing\s+Est\.\s+(?:saved|extra cost)\s+<?\$[\d,]+\.\d{2}\s+\(\d+%\)",
        r"Open Claude's Usage screen",
        r"Requests\s+\(completed responses; newest last\)",
    )
    if not all(re.search(pattern, screen) for pattern in patterns):
        return False
    if not model_changed and not re.search(
        r"Smart Routing\s+Est\.\s+saved\s+\$0\.00\s+\(0%\)", screen
    ):
        return False
    history = re.split(r"Requests\s+\(completed responses; newest last\)", screen, maxsplit=1)[1]
    history = re.split(r"Usage\s+by\s+model", history, maxsplit=1)[0]
    return all(model.removeprefix("system.ai.") in history.split() for model in routed_models)


def _claude_agents_argv(session):
    """The argv of this session's `claude agents` process, or None before it starts."""
    table = subprocess.run(
        ["ps", "-eww", "-o", "args="], capture_output=True, text=True, check=True
    ).stdout
    for line in table.splitlines():
        argv = line.split()
        # `ug claude agents` itself carries no --settings; only the process it launched does.
        if str(session.home) in line and "agents" in argv and "--settings" in argv:
            return argv
    return None


def _answered_claude_session(session, prompt, value):
    """The ID of the one parent session sent `prompt` that has answered with `value`, or None.

    An agent-view job runs its subagent in the background, so the final answer follows the
    hand-back message, which `completed_turn` reads as the start of another turn.
    """
    ids = {
        row["sessionId"]
        for path, rows in agent_sessions(session, CLAUDE).items()
        if not is_child_session(CLAUDE, path, rows)
        and any(value in answer for answer in assistant_answers(CLAUDE, rows))
        for row in rows
        if row.get("type") == "user"
        and message_text(row.get("message", {}).get("content")) == prompt
    }
    assert len(ids) <= 1, "Prompt matched multiple Claude sessions"
    return ids.pop() if ids else None


def _completed_claude_child(session, session_id, task):
    return any(
        f"/{session_id}/subagents/" in path
        and any(task.value in answer for answer in assistant_answers(CLAUDE, rows))
        for path, rows in agent_sessions(session, CLAUDE).items()
    )


@dataclass(frozen=True)
class PresetFlags:
    subagent_routed: bool
    first_prompt_routed: bool
    orchestrator_enabled: bool


def _declined_spawns(decisions):
    """Decisions the price gate declined because the pick was not cheaper than the session."""
    return [d for d in decisions if str(d.get("rationale") or "").startswith("(declined)")]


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
    )


@contextmanager
def smart_router_preset(cuj, version=None):
    """Select a preset (the managed default for None) for one fresh ug configuration.

    Restores the env and machine-wide settings afterwards.
    """
    session, workspace, recorder = cuj
    previous = session.env.get("SMART_ROUTER_CONFIG_VERSION")
    if version is None:
        session.env.pop("SMART_ROUTER_CONFIG_VERSION", None)
    else:
        session.env["SMART_ROUTER_CONFIG_VERSION"] = version
    try:
        session.forget_claude_auto_main_model()
        configs = _assert_published_config_matches_expectations(workspace.config())
        recorder.configure_session(session, ["configure", "--disable-databricks-ai-tools"])
        yield session, workspace, recorder, configs
    finally:
        if previous is None:
            session.env.pop("SMART_ROUTER_CONFIG_VERSION", None)
        else:
            session.env["SMART_ROUTER_CONFIG_VERSION"] = previous
        session.revert_machine_wide(
            f"{version or 'managed-default'}-revert",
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
    routes: tuple[tuple[RecordedRequest, RecordedResponse], ...] = ()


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

    for agent_config in agent_configs.values():
        assert agent_config["smart_routing"]["enabled"] is True
        assert agent_config.get("tracing", {}).get("enabled", False) is False
        assert not agent_config.get("smart_defaults") and not agent_config.get("spend_tiers")
        assert set(agent_config["models"]) == {"model_services"}, (
            "No MPS or schema source is allowed in this CUJ"
        )
        offered = agent_config["models"]["model_services"]
        assert len(set(offered)) >= 2
        assert agent_config["default_models"]["default_model"] in offered

    return agent_configs


def run_smart_routing_journeys(cuj) -> SmartRoutingSessionResults:
    """Run each live journey and collect the evidence used by the tests."""
    session, workspace, recorder = cuj
    published = workspace.config()
    agent_configs = _assert_published_config_matches_expectations(published)

    supported, defaults, overrides = {}, {}, {}
    for agent, agent_config in agent_configs.items():
        offered = agent_config["models"]["model_services"]
        supported[agent] = workspace.model_ids(agent)
        defaults[agent] = agent_config["default_models"]["default_model"]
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
            routes=recorded_routes(recorder, requests),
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
def cuj(cuj):
    session, _, _ = cuj
    with temporary_session_environment(session, {"SMART_ROUTER_USAGE_BASE_URL": USAGE_BASE_URL}):
        yield cuj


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
                tui.choose_catalog_label("Select", alternate_label)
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
            # Proves the reset the next preset (or a rerun) relies on finds Claude's saved choice.
            assert session.forget_claude_auto_main_model() == 1


class TestCujSmartRouting(BaseCujTest):
    WORKSPACE_URL = "https://dbc-1a9622fc-2e91.cloud.databricks.com/"

    @pytest.mark.parametrize(
        "SMART_ROUTER_CONFIG_VERSION, agent",
        [
            (version, agent)
            for version in dict.fromkeys(
                (
                    *SMART_ROUTER_CONFIG_VERSIONS,
                    SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL,
                    SUBAGENT_AUTO_SAVINGS_V0,
                    config.DEFAULT_ENABLED_VERSION,
                )
            )
            for agent in AGENTS
        ],
    )
    def test_smart_router_preset_routes_first_prompt_then_explicit_native_subagent(
        self, cuj, agent, SMART_ROUTER_CONFIG_VERSION
    ):
        """Scenario: launch one agent with a preset, run a no-delegation file task, then ask for a subagent.

        Expected: the agent's resolved flags determine whether the first prompt is routed
        (one HTTP 200 decision matching the prompt, and the routed model serves inference),
        whether orchestrator context and smart-router attribution are present,
        and that no child session exists after the first prompt. A second prompt then makes
        a native child complete the delegated file task even when routing is disabled; when
        the price gate declines the routed pick as not cheaper than the session, the parent
        completes the task itself instead.
        When subagent routing is on, a decision correlated with the child task is recorded,
        the child's inference uses the selected model, and the recipe correlates with the
        launch turn; when off, no decision, recipe, or orchestrator context appears. Claude
        then reports no running background tasks. Blind presets show no routed-model
        notices or cards while the child runs or after it completes. For every Claude preset,
        /smart-router logs shows a nonempty session decision list, including when inline
        model details are hidden.
        For the default preset, Claude opens /smart-router usage before the first task
        with an empty state and no inference. Codex invokes $smart-router usage before
        the tasks and checks its empty report. After both tasks, each agent shows numeric
        costs, savings and request history; the Codex report excludes its requesting turn.
        The Codex footer shows an estimate when routing changed a model and omits it when
        every routed response used the main model. Savings may be zero or negative.
        The agent exits cleanly after closing its panes.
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
            preset_env = resolve_environment(
                {"SMART_ROUTER_CONFIG_VERSION": SMART_ROUTER_CONFIG_VERSION}, agent=agent
            )
            per_prompt_routed = config.prompt_route_selected(
                agent, SMART_ROUTER_CONFIG_VERSION, preset_env
            )
            check_usage = SMART_ROUTER_CONFIG_VERSION == config.DEFAULT_ENABLED_VERSION
            if check_usage:
                assert subagent_routed, "The default preset must enable routing for usage checks"
                assert not (agent == CODEX and first_prompt_routed), (
                    "The default now routes the first prompt; startup usage would consume it"
                )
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
                if agent == CLAUDE and check_usage:
                    usage_checkpoint = recorder.checkpoint()
                    tui.submit("/smart-router usage")
                    tui.wait_for(
                        lambda screen: (
                            "No completed requests yet." in " ".join(screen.split())
                            and "Open Claude's Usage screen" in screen
                            and _claude_usage_link_is_visible(screen)
                        ),
                        "Smart Router usage before the first task",
                        stable_for=0.5,
                    )
                    assert "Actual estimated cost:" not in tui.visible
                    assert "Baseline estimated cost:" not in tui.visible
                    session.record(
                        f"{SMART_ROUTER_CONFIG_VERSION}-claude-savings-startup-ui.json",
                        {
                            "preset": SMART_ROUTER_CONFIG_VERSION,
                            "terminal": {"rows": tui.screen.lines, "columns": tui.screen.columns},
                            "transcript": "".join(tui.output),
                            "screen": tui.visible,
                        },
                    )
                    tui.send("\x1b", "close empty Smart Router usage")
                    tui.wait_for(
                        lambda screen: "Open Claude's Usage screen" not in screen,
                        "the prompt after closing empty Smart Router usage",
                    )
                    assert not any(
                        request.path == INFERENCE_PATHS[CLAUDE]
                        for request in recorder.requests_after(usage_checkpoint)
                    ), "The local usage command must not make a model request"
                elif agent == CODEX and check_usage:
                    usage_records = {
                        path: len(records)
                        for path, records in agent_sessions(session, agent).items()
                    }
                    tui.submit("$smart-router usage")
                    tui.wait_until(
                        lambda: bool(completed_codex_usage_reports(session, usage_records)),
                        "the completed native Codex usage command before the first task",
                    )
                    reports = completed_codex_usage_reports(session, usage_records)
                    for report in reports:
                        assert "No completed requests yet." in report
                        assert "current command excluded" in report
                        assert re.search(
                            re.escape(USAGE_LINK_PREFIX)
                            + r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
                            report,
                        ), report
                        assert "$" not in report
                    tui.wait_for(
                        lambda screen: "No completed requests yet." in " ".join(screen.split()),
                        "the empty Codex usage report",
                    )
                    session.record(
                        f"{SMART_ROUTER_CONFIG_VERSION}-codex-savings-startup-ui.json",
                        {
                            "preset": SMART_ROUTER_CONFIG_VERSION,
                            "reports": reports,
                            "terminal": {"rows": tui.screen.lines, "columns": tui.screen.columns},
                            "transcript": "".join(tui.output),
                            "screen": tui.visible,
                        },
                    )
                    startup_routes = recorded_routes(recorder, recorder.requests_after(checkpoint))
                    if startup_routes:
                        assert_prompt_routes(startup_routes, "$smart-router usage")
                if check_usage:
                    checkpoint = recorder.checkpoint()
                tui.submit(task.prompt)
                tui.task(evidence, task)
                requests = recorder.requests_after(checkpoint)
                routes = [request for request in requests if request.path == ROUTING_PATH]
                if per_prompt_routed and not first_prompt_routed:
                    assert all(
                        task.prompt in request.payload.get("task", {}).get("prompt", "")
                        for request in routes
                    ), (agent, routes)
                    # Codex can lack a priced root; Claude must route the prompt.
                    if agent == CLAUDE or routes:
                        assert_prompt_routes(recorded_routes(recorder, requests), task.prompt)
                else:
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
                if orchestrator_enabled and per_prompt_routed and not first_prompt_routed:
                    assert any(
                        marker.encode() in inference.body
                        for marker in (
                            ORCHESTRATOR_CONTEXT,
                            orchestrator.COMPACT_WORKFLOW.splitlines()[0],
                            orchestrator.NATIVE_TURN_INSTRUCTION_PROMPT_ROUTE,
                        )
                    ), agent
                else:
                    assert (ORCHESTRATOR_CONTEXT.encode() in inference.body) == (
                        orchestrator_enabled
                    ), agent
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
                        child_task.completed(session, agent)
                        and (
                            child_task.completed(session, agent, child=True)
                            or _declined_spawns(read_jsonl(decisions_path)[decision_count:])
                        )
                    ),
                    "completed native subagent file task (or declined spawn) and parent reply",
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
                decisions = read_jsonl(decisions_path)[decision_count:]
                declined = _declined_spawns(decisions)
                if declined:
                    # The price gate kept the task in the parent because the live router's pick
                    # was not cheaper than the session model; that is a valid routing outcome.
                    assert subagent_routed and not completed_children, (agent, declined)
                    assert all(d["router_name"] == launch_recipe for d in declined), declined
                else:
                    assert completed_children, (agent, children.keys())
                requests = recorder.requests_after(checkpoint)
                # These launches list Codex's bundled catalog, so a GPT child spawns under its slug.
                routed_requests = assert_subagent_routing_evidence(
                    recorder,
                    requests,
                    agent,
                    [d for d in decisions if d not in declined],
                    bundled_catalog=True,
                )
                assert bool(routed_requests) == (subagent_routed and not declined), (
                    agent,
                    routed_requests,
                )
                if subagent_routed and not declined:
                    assert_subagent_routed(
                        session,
                        agent,
                        child_task,
                        decision_ids={decision["decision_id"] for decision in decisions},
                    )
                    if agent == CLAUDE:
                        assert (
                            child_task.filename in routed_requests[0][1].payload["task"]["prompt"]
                        )
                    for _decision, route, inference in routed_requests:
                        assert route.payload["route_selector"]["router_name"] == launch_recipe
                        if agent == CODEX:
                            assert "x-codex-turn-metadata" in inference.headers, (
                                f"{agent}: missing x-codex-turn-metadata on child inference"
                            )
                            child_metadata = json.loads(inference.headers["x-codex-turn-metadata"])
                            assert child_metadata["agent_name"].startswith("/root/")
                            assert child_metadata["agent_name"].endswith("__sr_on")
                            assert "smart_router_recipe_name" not in inference.payload
                            assert (
                                inference.headers.get("databricks-smart-router-recipe")
                                == launch_recipe
                            )
                        elif agent == CLAUDE:
                            child_metadata = inference.payload
                            assert "databricks-smart-router-recipe" not in inference.headers
                        else:
                            raise AssertionError(f"Unsupported agent: {agent}")
                        assert child_metadata.get("smart_router_recipe_name") == launch_recipe
                elif not declined:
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
                if check_usage:
                    baseline = canonical_model(configs[agent]["default_models"]["default_model"])
                    # Routing can keep the main model. The matched native child turns above
                    # establish what actually ran; the prompt cannot guarantee a saving.
                    # A declined pick never runs, so it has no request row.
                    routed_models = {
                        canonical_model(d["requested_model"])
                        for d in decisions
                        if d not in declined
                    }
                    model_changed = any(
                        model != baseline
                        for model in {canonical_model(expected_model), *routed_models}
                    )
                    session_id = evidence.completed(task).session_id
                    if agent == CLAUDE:
                        tui.submit("/smart-router usage")
                        tui.wait_for(
                            lambda screen: (
                                _claude_usage_report_is_visible(
                                    screen, model_changed=model_changed, routed_models=routed_models
                                )
                                and _claude_usage_link_is_visible(screen, session_id)
                            ),
                            "Smart Router usage matching the routed models and unchanged cost",
                            stable_for=0.5,
                        )
                    else:
                        tui.wait_for(
                            lambda screen: _codex_savings_matches_selection(
                                screen, model_changed=model_changed
                            ),
                            "Codex savings footer matching the actual routed model selection",
                            stable_for=0.5,
                        )
                        usage_records = {
                            path: len(records)
                            for path, records in agent_sessions(session, agent).items()
                        }
                        tui.submit("$smart-router usage")
                        tui.wait_until(
                            lambda: bool(completed_codex_usage_reports(session, usage_records)),
                            "the completed native Codex usage command after routed work",
                        )
                        for report in completed_codex_usage_reports(session, usage_records):
                            assert "current command excluded" in report
                            assert re.search(r"Actual estimated cost:\s+<?\$[\d,]+\.\d{4}", report)
                            assert re.search(
                                r"Baseline estimated cost:\s+<?\$[\d,]+\.\d{4}", report
                            )
                            assert re.search(
                                r"Est\. (?:saved|extra cost): <?\$[\d,]+\.\d{2} \(\d+%\)", report
                            )
                            assert f"{USAGE_LINK_PREFIX}{session_id}" in report
                            assert "Requests (newest last)" in report
                            assert report.index(USAGE_LINK_PREFIX) < report.index(
                                "Requests (newest last)"
                            )
                            model_usage = report.split("Usage by model\n", 1)[1]
                            assert all(
                                model.removeprefix("system.ai.") in model_usage
                                for model in routed_models
                            ), report
                            if not model_changed:
                                assert "Est. saved: $0.00 (0%)" in report
                        tui.wait_for(
                            lambda screen: "Actual estimated cost:" in screen,
                            "the priced Codex usage report",
                        )
                    # Retain the native ANSI output before /exit clears the footer.
                    session.record(
                        f"{SMART_ROUTER_CONFIG_VERSION}-{agent}-savings-ui.json",
                        {
                            "preset": SMART_ROUTER_CONFIG_VERSION,
                            "baseline_model": baseline,
                            "routed_models": sorted(routed_models),
                            "estimate_expected": agent == CLAUDE or model_changed,
                            "terminal": {"rows": tui.screen.lines, "columns": tui.screen.columns},
                            "transcript": "".join(tui.output),
                            "screen": tui.visible,
                        },
                    )
                    if agent == CLAUDE:
                        tui.send("\x1b", "close Smart Router usage")
                        tui.wait_for(
                            lambda screen: "Open Claude's Usage screen" not in screen,
                            "the prompt after closing Smart Router usage",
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

    def test_claude_agent_view_session_toggle_does_not_disable_sibling(self, cuj):
        """Agent view launches with the routing options; routing off in one session spares its sibling.

        Runs under the default Smart Router configuration, as a user gets it with no preset.
        """
        with smart_router_preset(cuj) as (session, _, recorder, _):
            recorder.prepare_launch()
            jobs = Path(session.env["CLAUDE_CONFIG_DIR"]) / "jobs"
            decisions_path = session.home / ".ucode" / "claude-smart-routing-decisions.jsonl"
            seed, off_task, routed_task = (FileTask(session) for _ in range(3))
            seed.prompt += " Do not delegate."
            with (
                ExitStack() as cleanup,
                Terminal(session, "agent-view-isolation", [CLAUDE, "agents"]) as view,
            ):
                view.boot(timeout=150)
                argv = _claude_agents_argv(session)
                subcommand = argv.index("agents")
                assert subcommand < argv.index("--settings") < len(argv) - 1
                assert subcommand < argv.index("--plugin-dir") < len(argv) - 1
                settings_path = Path(argv[argv.index("--settings") + 1])
                settings = json.loads(settings_path.read_text())
                assert settings["env"][ENABLE_SUBAGENT_ROUTING_ENV_VAR] == "1"
                assert Path(argv[argv.index("--plugin-dir") + 1]).is_dir()
                launch_controls = Path(settings["env"][SESSION_ENV_VAR])
                assert launch_controls.parent == settings_path.parent
                before = set(jobs.glob("*/state.json"))

                def stop_dispatched_jobs():
                    for state in set(jobs.glob("*/state.json")) - before:
                        session.run("stop", state.parent.name, binary=session.which("claude"))

                cleanup.callback(stop_dispatched_jobs)
                view.submit(seed.prompt)
                assert poll(
                    lambda: _answered_claude_session(session, seed.prompt, seed.value),
                    timeout=240,
                    interval=2,
                )
                assert poll(
                    lambda: len(set(jobs.glob("*/state.json")) - before) == 1,
                    timeout=60,
                    interval=2,
                )
                [job_a] = set(jobs.glob("*/state.json")) - before
                session_a = _answered_claude_session(session, seed.prompt, seed.value)

                with AgentTerminal(
                    session,
                    CLAUDE,
                    [str(session.which("claude")), "attach", job_a.parent.name],
                    "agent-view-session-a",
                ) as attached:
                    attached.boot(timeout=150)
                    attached.submit("/smart-router off")
                    attached.wait_for(
                        lambda screen: "Smart Router is off" in screen,
                        "session A routing off",
                        timeout=120,
                    )
                    defaults = json.loads(launch_controls.read_text())
                    own = json.loads(
                        (launch_controls.parent / "sessions" / f"{session_a}.json").read_text()
                    )
                    assert (
                        defaults.get(ENABLE_SUBAGENT_ROUTING_ENV_VAR) != "0"
                        and own[ENABLE_SUBAGENT_ROUTING_ENV_VAR] == "0"
                    )

                    before_b = set(jobs.glob("*/state.json"))
                    checkpoint = recorder.checkpoint()
                    decision_count = len(read_jsonl(decisions_path))
                    view.submit(routed_task.delegate_prompt)
                    assert poll(
                        lambda: (
                            _answered_claude_session(
                                session, routed_task.delegate_prompt, routed_task.value
                            )
                            and routed_task.completed(session, CLAUDE, child=True)
                        ),
                        timeout=240,
                        interval=5,
                    )
                    assert poll(
                        lambda: len(set(jobs.glob("*/state.json")) - before_b) == 1,
                        timeout=60,
                        interval=2,
                    )
                    session_b = _answered_claude_session(
                        session, routed_task.delegate_prompt, routed_task.value
                    )
                    assert session_b != session_a
                    assert _completed_claude_child(session, session_b, routed_task)
                    decisions = [
                        row
                        for row in read_jsonl(decisions_path)[decision_count:]
                        if row.get("session_id") == session_b
                    ]
                    routes = recorded_routes(recorder, recorder.requests_after(checkpoint))
                    assert decisions, "Session B recorded no subagent routing decision"
                    for decision in decisions:
                        matched = [
                            response
                            for request, response in routes
                            if request.payload.get("task", {}).get("prompt")
                            == decision["task_name"]
                        ]
                        assert matched, decision
                        for response in matched:
                            assert response.status_code == 200, response
                            assert response.payload["route_selection"], response.payload

                    checkpoint = recorder.checkpoint()
                    decision_count = len(read_jsonl(decisions_path))
                    attached.submit(off_task.delegate_prompt)
                    assert poll(
                        lambda: (
                            _answered_claude_session(
                                session, off_task.delegate_prompt, off_task.value
                            )
                            and off_task.completed(session, CLAUDE, child=True)
                        ),
                        timeout=240,
                        interval=5,
                    )
                    assert (
                        _answered_claude_session(session, off_task.delegate_prompt, off_task.value)
                        == session_a
                    )
                    assert _completed_claude_child(session, session_a, off_task)
                    assert not [
                        row
                        for row in read_jsonl(decisions_path)[decision_count:]
                        if row.get("session_id") == session_a
                    ]
                    requests = recorder.requests_after(checkpoint)
                    assert any(request.path == INFERENCE_PATHS[CLAUDE] for request in requests)
                    assert not any(request.path == ROUTING_PATH for request in requests)

    @pytest.mark.parametrize(
        ("agent", "requested_model"),
        # Claude accepts family aliases; Codex requires an ID from its offered model list.
        [(CLAUDE, "sonnet"), (CODEX, CODEX_LUNA_MODEL)],
    )
    def test_named_subagent_model_is_kept_and_not_routed(self, cuj, agent, requested_model):
        """Scenario: under subagent_orch_v0_router_policies_v1, ask for a named-model subagent.

        Expected: the leader names the requested model on the spawn, so the subagent keeps
        it. The spawn makes no routes:select request, and the child's inference is served
        on the named model family.
        """
        with smart_router_preset(cuj, SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1) as (
            session,
            workspace,
            recorder,
            configs,
        ):
            # The user's plain words: extra scaffolding (reply-exactly clauses,
            # markers) makes the server's explicit-model classifier bail out.
            prompt = f"pls spawn a {requested_model} subagent to run 1+1"
            if agent == CLAUDE:
                # Native forks inherit their model and deliberately bypass Smart Router.
                prompt += ' Use the Agent tool with subagent_type "general-purpose"; do not fork or resume.'
            checkpoint = recorder.checkpoint()
            recorder.prepare_launch()
            existing_sessions = set(agent_sessions(session, agent))

            with Terminal(session, f"named-model-{requested_model}-{agent}", [agent]) as tui:
                tui.boot(timeout=150)
                tui.submit(prompt)
                if agent == CLAUDE:

                    def completed_assignment():
                        return _named_claude_child_completion(
                            agent_sessions(session, agent),
                            existing_sessions,
                            prompt,
                            requested_model,
                        )

                    tui.wait_until(
                        completed_assignment,
                        f"the {requested_model} child handback and parent answer",
                        timeout=300,
                    )
                    requests = recorder.requests_after(checkpoint)
                    inference = task_inference_request(
                        requests, agent, completed_assignment(), after=checkpoint
                    )
                    served = served_inference_request(recorder, requests, inference, agent)
                    assert requested_model in str(served.payload.get("model", "")).lower(), (
                        served.payload
                    )
                    tui.wait_for_background_tasks()
                else:

                    def completed_assignment():
                        return _named_codex_child_completion(
                            agent_sessions(session, agent),
                            existing_sessions,
                            prompt,
                            requested_model,
                        )

                    tui.wait_until(
                        completed_assignment,
                        f"the {requested_model} child and parent to complete",
                        timeout=300,
                    )
                    requests = recorder.requests_after(checkpoint)
                    inference = task_inference_request(
                        requests, agent, completed_assignment(), after=checkpoint
                    )
                    served = served_inference_request(recorder, requests, inference, agent)
                    assert requested_model in str(served.payload.get("model", "")).lower(), (
                        served.payload
                    )
                tui.exit_normally()

            # A spawn that names a model is kept, so no routing request is made for it.
            routes = [
                request
                for request in recorder.requests_after(checkpoint)
                if request.path == ROUTING_PATH
            ]
            assert not routes, (agent, routes)

    @pytest.mark.parametrize("agent", [CLAUDE, CODEX])
    def test_router_policies_preset_sends_the_user_instruction_for_an_unnamed_spawn(
        self, cuj, agent
    ):
        """Scenario: under subagent_orch_v0_router_policies_v1, ask for a subagent that names no model.

        Expected: the spawn is routed, and its routes:select request opts into the
        router-policies-v1 policy layer and carries the human's prompt as
        latest_user_instruction. The router's selection is served as the child's model.
        """
        with smart_router_preset(cuj, SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1) as (
            session,
            workspace,
            recorder,
            configs,
        ):
            prompt = "pls spawn a subagent to run 1+1"
            if agent == CLAUDE:
                prompt += ' Use the Agent tool with subagent_type "general-purpose"; do not fork or resume.'
            checkpoint = recorder.checkpoint()
            recorder.prepare_launch()

            def spawn_route():
                requests = recorder.requests_after(checkpoint)
                return [request for request in requests if request.path == ROUTING_PATH]

            def child_inference_served():
                routes = spawn_route()
                if not routes:
                    return False
                requests = recorder.requests_after(checkpoint)
                try:
                    inference = task_inference_request(
                        requests,
                        agent,
                        routes[0].payload["task"]["prompt"],
                        after=routes[0].sequence,
                    )
                    served_inference_request(recorder, requests, inference, agent)
                except (AssertionError, LookupError):
                    return False
                return True

            with Terminal(session, f"unnamed-policy-{agent}", [agent]) as tui:
                tui.boot(timeout=150)
                tui.submit(prompt)
                tui.wait_until(spawn_route, "the unnamed subagent's routing decision", timeout=300)
                if agent == CLAUDE:
                    tui.wait_for(
                        lambda text: (
                            child_inference_served() and "waiting for it to report back" not in text
                        ),
                        "the routed child to report back",
                        timeout=300,
                    )
                    tui.wait_for_background_tasks()
                else:
                    tui.wait_until(
                        child_inference_served,
                        "the routed child's inference",
                        timeout=300,
                    )
                tui.exit_normally()

            routes = spawn_route()
            assert routes, (agent, recorder.requests_after(checkpoint))
            smart_router = routes[0].payload["route_selector"]["config"]["smart_router"]
            assert smart_router["policy_version"] == "router-policies-v1"
            assert smart_router["latest_user_instruction"].strip() == prompt.strip()
            response = recorder.response_for(routes[0])
            assert response.status_code == 200
            selections = response.payload["route_selection"]
            assert len(selections) == 1
            selected = canonical_model(selections[0]["route_option"]["model"])
            requests = recorder.requests_after(checkpoint)
            inference = task_inference_request(
                requests,
                agent,
                routes[0].payload["task"]["prompt"],
                after=routes[0].sequence,
            )
            inference = served_inference_request(recorder, requests, inference, agent)
            assert canonical_model(inference.payload["model"]) == selected

    @pytest.mark.parametrize("version", (FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0, SUBAGENT_ORCH_V0))
    def test_codex_app_server_route_command_prints_the_routers_first_prompt_pick(
        self, cuj, version
    ):
        """Scenario: launch `ug codex app-server` with a routing file path, then run its command.

        Expected: a preset that routes Codex's first prompt writes the file. Its command, run
        with a prompt on stdin and only the file's env selecting the preset, sends one
        routes:select request for that prompt with Codex route options and prints the router's
        selection as the Codex model. A preset that leaves the first prompt unrouted writes no file.
        """
        with smart_router_preset(cuj, version) as (session, _, recorder, _):
            routing_file = session.home / f"{version}-first-prompt-routing.json"
            with temporary_session_environment(
                session, {codex_first_prompt_util.ROUTING_FILE_ENV_VAR: str(routing_file)}
            ):
                session.app_server_handshake(
                    ["app-server", "--listen", "stdio://"], name=f"first-prompt-route-{version}"
                )
            if not _preset_flags(version, CODEX).first_prompt_routed:
                assert not routing_file.exists()
                return
            route = json.loads(routing_file.read_text())
            task = FileTask(session)
            checkpoint = recorder.checkpoint()
            # The client didn't launch ug, so only the file's env may select the preset.
            with temporary_session_environment(
                session, {"SMART_ROUTER_CONFIG_VERSION": None, **route["env"]}
            ):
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

    def test_managed_smart_routing_orchestrates_claude_with_a_per_prompt_route(
        self, completed_smart_routing_runs
    ):
        """The managed default's per-prompt route makes a routes:select for this turn only.

        The turn carries the orchestrator workflow in the form its verdict selects: the
        compact workflow for a delegating verdict, the run-it-yourself instruction for a
        native one, or the standing context when the route yields no verdict.
        """
        case = completed_smart_routing_runs.no_model_override[CLAUDE]
        assert_prompt_routes(case.routes, case.task.prompt)
        body = case.inference_request.body
        assert any(
            marker.encode() in body
            for marker in (
                ORCHESTRATOR_CONTEXT,
                orchestrator.COMPACT_WORKFLOW.splitlines()[0],
                orchestrator.NATIVE_TURN_INSTRUCTION_PROMPT_ROUTE,
            )
        )

    def test_managed_smart_routing_orchestrates_codex_first_prompt(
        self, completed_smart_routing_runs
    ):
        """Scenario: launch supported Codex with managed smart routing and run a no-delegation task.

        Expected: Codex's first prompt completes on the managed default with the selected recipe.
        The default's per-prompt route answers every select it makes for the prompt; when the
        hook has no priced root it makes none and the standing orchestrator context answers.
        """
        case = completed_smart_routing_runs.no_model_override[CODEX]
        assert case.inference_request.headers["databricks-smart-router-recipe"]
        body = case.inference_request.body
        if any(
            case.task.prompt in request.payload.get("task", {}).get("prompt", "")
            for request, _response in case.routes
        ):
            assert_prompt_routes(case.routes, case.task.prompt)
            assert any(
                marker.encode() in body
                for marker in (
                    ORCHESTRATOR_CONTEXT,
                    orchestrator.COMPACT_WORKFLOW.splitlines()[0],
                    orchestrator.NATIVE_TURN_INSTRUCTION_PROMPT_ROUTE,
                )
            )
        else:
            assert ORCHESTRATOR_CONTEXT.encode() in body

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
