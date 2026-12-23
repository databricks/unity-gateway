"""Native Codex v2 assignments must reach the routing hook as plaintext."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path

import pytest
from utils.agents import codex
from utils.evidence import (
    FileTask,
    agent_sessions,
    assert_subagent_routed,
    is_child_session,
    read_jsonl,
)
from utils.managed import use_managed_config_fixture
from utils.request_recorder import TuiRequestRecorder, served_inference_request
from utils.terminal import AgentTerminal

pytestmark = [
    pytest.mark.tui,
    pytest.mark.codex,
    pytest.mark.codex_smart_routing,
]

CODEX_NATIVE_START_MODEL = "gpt-5.6-terra"
CODEX_NATIVE_CATALOG_MODELS = ["gpt-5.6-terra", "gpt-6-luna", "gpt-6.1-sol"]


def _seed_user_owned_native_codex_settings(session) -> tuple[Path, bytes, bytes]:
    # The workspace catalog includes older models; this user-owned catalog forces v2.
    result = session.run("debug", "models", "--bundled", binary=session.which("codex"), timeout=60)
    models = json.loads(result.stdout)["models"]
    selected = [model for model in models if model["slug"] in CODEX_NATIVE_CATALOG_MODELS]
    assert {model["slug"] for model in selected} == set(CODEX_NATIVE_CATALOG_MODELS)
    assert all(model.get("multi_agent_version") == "v2" for model in selected)
    for model in selected:
        model["multi_agent_tools_in_code_mode"] = False

    codex_home = session.home / ".codex"
    codex_home.mkdir(parents=True, exist_ok=True)
    catalog = codex_home / "native-user-model-catalog.json"
    catalog.write_text(json.dumps({"models": selected}))

    # Observe actual native stdin without modifying the hook input or result.
    observer = codex_home / "record-pre-tool-use.py"
    hook_input = codex_home / "native-pre-tool-use.jsonl"
    observer.write_text(
        "import json, sys\n"
        f"with open({str(hook_input)!r}, 'a', encoding='utf-8') as output:\n"
        "    output.write(json.dumps(json.load(sys.stdin.buffer)) + '\\n')\n"
        "print('{}')\n"
    )
    config = codex_home / "config.toml"
    command = [sys.executable, str(observer)]
    command_line = subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
    config.write_text(
        f"model = {json.dumps(CODEX_NATIVE_START_MODEL)}\n"
        f"model_catalog_json = {json.dumps(str(catalog))}\n"
        "[[hooks.PreToolUse]]\n"
        'matcher = "Agent|.*spawn_agent$"\n'
        "[[hooks.PreToolUse.hooks]]\n"
        'type = "command"\n'
        f"command = {json.dumps(command_line)}\n"
    )
    return catalog, config.read_bytes(), catalog.read_bytes()


@pytest.mark.parametrize(
    ("model_args", "managed_catalog", "headless"),
    [
        pytest.param((), False, False, id="saved", marks=pytest.mark.live),
        pytest.param((), False, True, id="exec-stdin", marks=pytest.mark.live),
        pytest.param(
            ("--model", CODEX_NATIVE_CATALOG_MODELS[1]),
            False,
            False,
            id="split",
            marks=pytest.mark.live,
        ),
        pytest.param(
            ("--model=system.ai.gpt-6-luna",),
            True,
            False,
            id="managed-equals",
            marks=pytest.mark.managed_fixture,
        ),
    ],
)
def test_ug_codex_native_v2_plain_assignment_routing(
    live_session, workspace, model_args, managed_catalog, headless
):
    """Scenario: configure ug with a user-owned native v2 catalog that disables tools
    in code mode and an observer hook, then delegate one multiline file task with
    subagent-only routing and orchestration enabled. The managed variant configures UG's
    static catalog through the normal managed-fixture input, which ships as the
    overridable machine default in the system config.toml while the user-owned catalog
    keeps driving the launch. UG must expose the plaintext
    tool path. Launch with the saved model, split `--model VALUE`, or managed equals-form
    `--model=VALUE`. The headless variant approves the same hooks through the native
    TUI, exits, then pipes the task to native `exec --json -`.

    Expected: the native message contains the exact requested assignment, optionally enclosed
    by BEGIN and END lines; orchestration instructions may follow. Every routing request has a
    paired HTTP 200 response and matching decision. The request for the complete native message
    selects the model used by completed native child work. The parent stays on its selected
    model, overriding the saved model when explicitly supplied. Requests use the configured
    Databricks provider through the recorder and preserve the user's config, without
    user-supplied native feature flags. The observer sees the original task name; routed
    children carry the enabled attribution suffix. Headless stdout is JSONL; served
    parent and child inference requests carry the recipe and configured default model.
    """
    session = live_session
    task = FileTask(session)
    # Backslash copying and contract separator whitespace vary with the model.
    requested_assignment = task.prompt + '\nKeep this literal: café λ; "quotes", {braces}.'
    task_name = "ug_native_file"
    prompt = (
        f'Delegate to one native child with task_name "{task_name}". '
        "Omit the model argument from spawn_agent so Smart Router selects the model. "
        "Set message to exactly the assignment between BEGIN and END, preserving the newline.\n"
        f"BEGIN\n{requested_assignment}\nEND\n"
        "If required, append orchestration instructions after the assignment, starting with "
        '"Execution contract:" or "Delegated owner contract:" on a new line; '
        "do not append unrelated text. "
        "Do not read the file yourself. Wait for the child and return only its file value."
    )
    catalog, original_config, original_catalog = _seed_user_owned_native_codex_settings(session)
    if managed_catalog:
        use_managed_config_fixture(session, "codex_lifecycle_a")
    session.env["SMART_ROUTER_CONFIG_VERSION"] = "subagent_orch_v0"
    with TuiRequestRecorder(workspace) as recorder:
        session.run(
            "configure",
            "--agents",
            "codex",
            "--workspace",
            recorder.url,
            "--skip-upgrade",
            "--disable-databricks-ai-tools",
            timeout=240,
        )

        config = session.home / ".codex/config.toml"
        assert config.read_bytes() == original_config
        start_model = CODEX_NATIVE_START_MODEL
        provider_config = (
            session.home / ".codex/ucode.config.toml"
            if os.name == "nt"
            else Path("/etc/codex/managed_config.toml")
        )
        # The managed static list ships as the overridable machine default: the system
        # config.toml names it, and the developer's own config.toml catalog still wins.
        system_config = (
            Path(os.environ.get("ProgramData") or r"C:\ProgramData")
            / "OpenAI"
            / "Codex"
            / "config.toml"
            if os.name == "nt"
            else Path("/etc/codex/config.toml")
        )
        configured_catalog = None
        if managed_catalog:
            settings = tomllib.loads(system_config.read_text())
            configured_catalog = Path(settings["model_catalog_json"])
            managed_before = configured_catalog.read_bytes()
            models = json.loads(managed_before)["models"]
            assert [m["slug"] for m in models if m["visibility"] == "list"] == [
                "system.ai.gpt-5-6-terra",
                "system.ai.gpt-6-luna",
                "system.ai.gpt-6-1-sol",
            ]
            assert all(m.get("multi_agent_tools_in_code_mode") is not False for m in models)
            start_model = "system.ai.gpt-5-6-terra"
        launch_args = []
        if model_args:
            start_model = model_args[-1].removeprefix("--model=")
            launch_args = ["--enable-smart-routing", "--", *model_args]
        additional_dir = None
        if model_args and not managed_catalog:
            additional_dir = session.home / "additional native root"
            additional_dir.mkdir()
            launch_args.extend(
                ["--no-daemon", "--add-dir", str(additional_dir), "--sandbox", "workspace-write"]
            )
        session.record("launch-model.json", {"model": start_model, "args": launch_args})

        def completed_assignment():
            sessions = agent_sessions(session, "codex")
            parents = [
                records
                for path, records in sessions.items()
                if not is_child_session("codex", path, records)
            ]
            parent_turns = {
                row["payload"]["turn_id"]
                for records in parents
                for row in records
                if row.get("type") == "turn_context" and row.get("payload", {}).get("turn_id")
            }
            return any(codex.assistant_answers(records) for records in parents) and any(
                codex.completed_file_read_turns(records, task.filename, task.value) - parent_turns
                for path, records in sessions.items()
                if is_child_session("codex", path, records)
            )

        with AgentTerminal(
            session,
            "codex",
            [str(session.binary), "codex", *launch_args],
            "codex-native-v2-routing",
        ) as tui:
            tui.boot()
            request_checkpoint = recorder.checkpoint()
            if not headless:
                tui.submit(prompt)
                tui.wait_for_task(
                    task,
                    timeout=300,
                    completion=completed_assignment,
                    description="a completed parent answer and child file read",
                )
            tui.exit_normally()

        if headless:
            result = session.run(
                "codex",
                "--",
                "exec",
                "--json",
                "--skip-git-repo-check",
                "-",
                input_text=prompt + "\n",
                timeout=300,
            )
            events = [json.loads(line) for line in result.stdout.splitlines()]
            assert events and all(isinstance(event, dict) for event in events)
            task.assert_headless_answer("codex", result)
            assert completed_assignment(), "No completed native child file read and parent answer"

        hooks = read_jsonl(session.home / ".codex/native-pre-tool-use.jsonl")
        assignments = {
            row["tool_input"]["message"]
            for row in hooks
            if row.get("tool_input", {}).get("task_name") == task_name
            and isinstance(row["tool_input"].get("message"), str)
        }
        assert len(assignments) == 1, assignments
        native_assignment = assignments.pop()
        has_delimiters = native_assignment.startswith("BEGIN\n")
        start = len("BEGIN\n") if has_delimiters else 0
        assert native_assignment[start:].startswith(requested_assignment), native_assignment
        remainder = native_assignment[start + len(requested_assignment) :]
        if has_delimiters:
            assert remainder == "\nEND" or remainder.startswith("\nEND\n"), native_assignment
            remainder = remainder[len("\nEND") :]
        if remainder.strip():
            assert remainder.startswith("\n"), native_assignment
            contract = remainder.lstrip()
            assert contract.startswith(("Execution contract:", "Delegated owner contract:")), (
                native_assignment
            )
            assert contract.partition(":")[2].strip(), native_assignment

        routing_requests = [
            request
            for request in recorder.requests_after(request_checkpoint)
            if request.method == "POST" and request.path == "/ai-gateway/routing/v1/routes:select"
        ]
        assert routing_requests, "Codex made no live routes:select request"
        routing_outcomes = Counter()
        routing_prompts = []
        routing_receipts = []
        for request in routing_requests:
            route_prompt = request.payload["task"]["prompt"]
            assert isinstance(route_prompt, str), request.sequence
            response = recorder.response_for(request, timeout=240)
            assert response.status_code == 200, (request.sequence, response.status_code)
            selections = response.payload["route_selection"]
            assert (
                isinstance(selections, list)
                and len(selections) == 1
                and isinstance(selections[0], dict)
                and isinstance(selections[0].get("route_option"), dict)
            ), (request.sequence, response.payload)
            option = selections[0]["route_option"]
            assert option in request.payload["route_options"], request.sequence
            routing_prompts.append(route_prompt)
            routing_outcomes[
                (
                    hashlib.sha256(route_prompt.encode("utf-8")).hexdigest(),
                    len(route_prompt),
                    option["model"],
                )
            ] += 1
            routing_receipts.append(
                {
                    "sequence": request.sequence,
                    "request": request.payload,
                    "status": response.status_code,
                    "response": response.payload,
                }
            )
        session.record("codex-routing-responses.json", routing_receipts)
        assert native_assignment in routing_prompts, (
            "No route request carried the complete assignment"
        )
        if headless:
            requests = recorder.requests_after(request_checkpoint)
            inferences = [
                request
                for request in requests
                if request.method == "POST" and request.path == "/ai-gateway/codex/v1/responses"
            ]
            assert inferences, "No headless inference reached the gateway recorder"
            recipe_names = {
                request.payload["route_selector"]["router_name"] for request in routing_requests
            }
            inference_models = set()
            for request in inferences:
                served_inference_request(recorder, requests, request, "codex")
                metadata = json.loads(request.payload["client_metadata"]["x-codex-turn-metadata"])
                assert metadata["smart_router_recipe_name"] in recipe_names
                assert metadata["default_model"] == CODEX_NATIVE_START_MODEL
                inference_models.add(request.payload["model"])
            assert start_model in inference_models
            assert codex.routing_native_slugs([outcome[2] for outcome in routing_outcomes]) <= (
                inference_models
            )
        else:
            root_ids = {
                row["payload"]["id"]
                for path, records in agent_sessions(session, "codex").items()
                if not is_child_session("codex", path, records)
                for row in records
                if row.get("type") == "session_meta"
            }
            main_requests = []
            for request in recorder.requests_after(request_checkpoint):
                if request.method != "POST" or not request.path.endswith("/responses"):
                    continue
                metadata = request.payload.get("client_metadata", {})
                if metadata.get("thread_id") not in root_ids:
                    continue
                turn_metadata = json.loads(metadata["x-codex-turn-metadata"])
                assert turn_metadata["smart_router_state"] == "on", request.sequence
                response = recorder.response_for(request, timeout=240)
                main_requests.append(
                    {
                        "sequence": request.sequence,
                        "status": response.status_code,
                        "state": turn_metadata["smart_router_state"],
                    }
                )
            assert main_requests and any(request["status"] == 200 for request in main_requests)
            session.record("codex-main-routing-metadata.json", main_requests)

    # Native trust records may be added; user settings must remain intact.
    before, after = tomllib.loads(original_config.decode()), tomllib.loads(config.read_text())
    configured_hooks = before.pop("hooks")
    assert {key: after.get("hooks", {}).get(key) for key in configured_hooks} == configured_hooks
    assert {key: after.get(key) for key in before} == before
    assert catalog.read_bytes() == original_catalog
    if configured_catalog is not None:
        assert configured_catalog.read_bytes() == managed_before

    sessions = agent_sessions(session, "codex")
    parent_sessions = []
    child_sessions = []
    for path, records in sessions.items():
        metadata = next(
            (row["payload"] for row in records if row.get("type") == "session_meta"), None
        )
        if metadata is None:
            continue
        if is_child_session("codex", path, records):
            child_sessions.append((records, metadata))
        else:
            parent_sessions.append((records, metadata))

    decisions = read_jsonl(session.home / ".ucode/codex-smart-routing-decisions.jsonl")
    decision_outcomes = Counter(
        (row.get("task_sha256"), row.get("task_length"), row.get("router_model"))
        for row in decisions
    )
    assert routing_outcomes == decision_outcomes, (routing_outcomes, decision_outcomes)
    assignment_digest = hashlib.sha256(native_assignment.encode("utf-8")).hexdigest()
    assignment_decisions = [
        row
        for row in decisions
        if row.get("task_sha256") == assignment_digest
        and row.get("task_length") == len(native_assignment)
    ]
    assert assignment_decisions, "No routing decision matched the complete assignment"
    decision_ids = {row["decision_id"] for row in assignment_decisions}
    decision_parent_ids = {row["session_id"] for row in assignment_decisions}
    assert all("task_name" not in row for row in assignment_decisions)

    matching_parents = [
        (records, metadata)
        for records, metadata in parent_sessions
        if metadata["id"] in decision_parent_ids
    ]
    assert {metadata["id"] for _, metadata in matching_parents} == decision_parent_ids
    assert child_sessions
    parent_provider = {metadata["model_provider"] for _, metadata in matching_parents}
    child_provider = {metadata["model_provider"] for _, metadata in child_sessions}
    assert parent_provider == {"Databricks"}
    assert child_provider == parent_provider
    assert tomllib.loads(provider_config.read_text())["model_provider"] == "Databricks"

    matching_hooks = [
        row
        for row in hooks
        if row.get("session_id") in decision_parent_ids
        and row.get("tool_input", {}).get("message") == native_assignment
    ]
    assert matching_hooks, "No native hook carried the complete assignment"
    assert {row["session_id"] for row in matching_hooks} == decision_parent_ids
    for hook in matching_hooks:
        assert hook["tool_input"]["message"] == native_assignment
        assert hook["tool_input"]["task_name"] == task_name
    session.record("codex-native-v2-pre-tool-use.json", matching_hooks)

    parent_contexts = [
        row["payload"]
        for records, _ in matching_parents
        for row in records
        if row.get("type") == "turn_context"
    ]
    parent_turns = {row["turn_id"] for row in parent_contexts}
    child_contexts = [
        row["payload"]
        for records, _ in child_sessions
        for row in records
        if row.get("type") == "turn_context" and row["payload"]["turn_id"] not in parent_turns
    ]
    assert parent_contexts and child_contexts
    if additional_dir is not None:
        assert all(
            str(additional_dir) in context["sandbox_policy"].get("writable_roots", [])
            for context in parent_contexts
        )
    assert all(r.get("multi_agent_version") == "v2" for r in parent_contexts + child_contexts)
    parent_models = [
        (metadata["id"], codex.completed_task_models(records, None))
        for records, metadata in matching_parents
    ]
    assert parent_models and all(models == {start_model} for _, models in parent_models), (
        parent_models
    )

    child_paths = []
    child_ids = set()
    for records, metadata in child_sessions:
        child_path = metadata["source"]["subagent"]["thread_spawn"]["agent_path"]
        received_assignment = any(
            content.get("text", "").endswith(native_assignment)
            for row in records
            if row.get("type") == "response_item"
            and row.get("payload", {}).get("type") == "agent_message"
            and row["payload"].get("recipient") == child_path
            for content in row["payload"].get("content", [])
            if content.get("type") == "input_text"
        )
        if not received_assignment:
            continue
        child_paths.append(child_path)
        child_ids.add(metadata["id"])
    assert child_paths, "No native child received the complete assignment"
    assert all(path == f"/root/{task_name}__sr_on" for path in child_paths)
    assert_subagent_routed(
        session,
        "codex",
        task,
        decision_ids=decision_ids,
        child_ids=child_ids,
        file_read_evidence=True,
    )
