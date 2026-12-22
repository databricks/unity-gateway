"""Initial argv prompts retain native routing controls and gateway attribution."""

import json
from pathlib import Path

import pytest
from test_ug_smart_routing_hooks import _toggle_with_skill
from utils.agents import codex
from utils.evidence import agent_sessions, fresh_id, is_child_session
from utils.request_recorder import TuiRequestRecorder, served_inference_request
from utils.terminal import AgentTerminal


def _roots(session):
    return [
        records
        for path, records in agent_sessions(session, "codex").items()
        if not is_child_session("codex", path, records)
    ]


def _wait_for_answer(tui, session, value):
    tui.wait_for(
        lambda _screen: any(
            value in answer
            for records in _roots(session)
            for answer in codex.assistant_answers(records)
        ),
        "completed initial-prompt task",
        timeout=240,
    )


def _assert_gateway_turn(recorder, checkpoint, instruction, value, state, *, routed):
    requests = recorder.requests_after(checkpoint)
    roots = [
        request
        for request in requests
        if request.method == "POST"
        and request.path.endswith("/responses")
        and json.loads(request.headers.get("x-codex-turn-metadata", "{}")).get("agent_name")
        == "/root"
    ]
    assert roots, [
        (request.path, request.headers.get("x-codex-turn-metadata")) for request in requests
    ]
    for request in roots:
        metadata = json.loads(request.headers["x-codex-turn-metadata"])
        assert metadata["smart_router_state"] == state
        assert metadata.get("smart_router_recipe_name")
        served_inference_request(recorder, requests, request, "codex")
    all_routes = [
        request for request in requests if request.path == "/ai-gateway/routing/v1/routes:select"
    ]
    if not routed:
        assert not all_routes, "Routing made a selection while disabled or model-pinned"
    routes = [
        request
        for request in all_routes
        if value in request.payload.get("task", {}).get("prompt", "")
    ]
    assert bool(routes) is routed
    selections = []
    for request in routes:
        policy = request.payload["route_selector"]["config"]["smart_router"]
        assert policy["policy_version"] == "router-policies-v1"
        assert policy["latest_user_instruction"].strip() == instruction.strip()
        response = recorder.response_for(request, timeout=120)
        assert response.status_code == 200
        selections.extend(
            row["route_option"]["model"] for row in response.payload["route_selection"]
        )
    return {
        "root_metadata": [
            json.loads(request.headers["x-codex-turn-metadata"]) for request in roots
        ],
        "root_models": sorted({request.payload["model"] for request in roots}),
        "selected_models": selections,
    }


@pytest.mark.live
@pytest.mark.codex
@pytest.mark.codex_smart_routing
def test_codex_initial_prompt_keeps_policy_metadata_and_feedback_off(live_session, workspace):
    """Scenario: Isaac flags/config precede an initial prompt, then a follow-up and $smart-router off.

    Expected: completed native child reads match live selections; every policy request carries
    the current user instruction. Actual root request headers change from on to off after the
    native control succeeds with feedback required, while startup validation reaches the gateway.
    """
    session = live_session
    session.env["SMART_ROUTER_CONFIG_VERSION"] = (
        "subagent_orch_v0_router_policies_v1_routed_effort_v0"
    )
    session.env["ISAAC_SMART_ROUTER_FEEDBACK"] = "1"
    session.env["ISAAC_FEEDBACK_SAMPLING_DISABLED"] = "1"
    temporary = session.home / "tmp"
    temporary.mkdir(exist_ok=True)
    session.env["TMPDIR"] = str(temporary)
    marker = fresh_id()
    tasks = []
    for index in range(3):
        name, value = f"{marker}-{index}.txt", f"VALUE_{marker}_{index}"
        (session.cwd / name).write_text(value + "\n")
        instruction = (
            f"Delegate to a new native child named check_{marker}_{index}. "
            f"Its task is to read only {name} and return its line. "
            "Omit the child's model argument. Do not read the file yourself. "
            "Wait for the child, then answer with its line."
        )
        tasks.append((name, value, instruction))
    with TuiRequestRecorder(workspace) as recorder:
        session.run(
            "configure",
            "--agents",
            "codex",
            "--user",
            "--workspace",
            recorder.url,
            "--skip-upgrade",
            "--disable-databricks-ai-tools",
            timeout=240,
        )
        launch_checkpoint = recorder.checkpoint()
        checkpoint = launch_checkpoint
        argv = [
            str(session.binary),
            "codex",
            "--dangerously-bypass-hook-trust",
            "--no-daemon",
            "-c",
            "tui.notifications=false",
            "--",
            "--approve-for-me",
            tasks[0][2],
        ]
        evidence = []
        with AgentTerminal(session, "codex", argv, "codex-initial-prompt") as tui:
            tui.boot()
            for index, (name, value, instruction) in enumerate(tasks):
                if index:
                    if index == 2:
                        _toggle_with_skill(
                            tui, session, "codex", enabled=False, orchestration_enabled=True
                        )
                    checkpoint = recorder.checkpoint()
                    tui.submit(instruction)
                _wait_for_answer(tui, session, value)
                summary = _assert_gateway_turn(
                    recorder,
                    checkpoint,
                    instruction,
                    name,
                    "off" if index == 2 else "on",
                    routed=index != 2,
                )
                children = [
                    records
                    for path, records in agent_sessions(session, "codex").items()
                    if is_child_session("codex", path, records)
                    and codex.completed_file_read_turns(records, name, value)
                ]
                assert children, "No native child completed the required file read"
                if index != 2:
                    selected = codex.routing_native_slugs(summary["selected_models"])
                    assert all(
                        codex.completed_task_models(records, value) & selected
                        for records in children
                    )
                evidence.append(summary)
            tui.exit_normally()
        validations = [
            request
            for request in recorder.requests_after(launch_checkpoint)
            if request.path == "/ai-gateway/routing/v1/routes:validate"
        ]
        assert validations, "Startup route validation did not reach the gateway"
        for request in validations:
            assert recorder.response_for(request, timeout=120).status_code == 200
        session.record("initial-prompt-gateway-evidence.json", evidence)


@pytest.mark.live
@pytest.mark.codex
@pytest.mark.codex_smart_routing
@pytest.mark.parametrize(
    "selection",
    ["attached", "attached-equals", "config", "profile", "bare-attached", "bare-config"],
)
def test_codex_initial_prompt_preserves_native_model_pin(live_session, workspace, selection):
    """Scenario: start an initial prompt with an attached model, config model or native profile.

    Expected: both initial argv and bare TUI launches complete on the selected model in
    actual gateway requests, without a routing selection replacing that explicit choice.
    """
    session = live_session
    model = "system.ai.gpt-6-luna"
    session.env["SMART_ROUTER_CONFIG_VERSION"] = (
        "subagent_orch_v0_router_policies_v1_routed_effort_v0"
    )
    initial_prompt = not selection.startswith("bare-")
    selection = selection.removeprefix("bare-")
    if selection == "profile":
        profile = Path(session.env["CODEX_HOME"]) / "initial-pin.config.toml"
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text(f"model = {json.dumps(model)}\n")
        options = ["-p", "initial-pin"]
    elif selection == "config":
        options = ["-c", f"model={json.dumps(model)}"]
    else:
        options = [("-m=" if selection == "attached-equals" else "-m") + model]
    value = f"PIN_{fresh_id()}"
    prompt = f"Reply with exactly {value}. Do not use any tools."
    with TuiRequestRecorder(workspace) as recorder:
        session.run(
            "configure",
            "--agents",
            "codex",
            "--user",
            "--workspace",
            recorder.url,
            "--skip-upgrade",
            "--disable-databricks-ai-tools",
            timeout=240,
        )
        checkpoint = recorder.checkpoint()
        with AgentTerminal(
            session,
            "codex",
            [str(session.binary), "codex", "--", *options, *([prompt] if initial_prompt else [])],
            "codex-initial-model-pin",
        ) as tui:
            tui.boot()
            if not initial_prompt:
                tui.submit(prompt)
            _wait_for_answer(tui, session, value)
            tui.exit_normally()
        evidence = _assert_gateway_turn(recorder, checkpoint, prompt, value, "on", routed=False)
        assert set(evidence["root_models"]) <= codex.routing_native_slugs([model]) | {model}
        assert not [
            request
            for request in recorder.requests_after(checkpoint)
            if request.path == "/ai-gateway/routing/v1/routes:select"
        ]
        session.record("initial-model-pin-gateway-evidence.json", evidence)
