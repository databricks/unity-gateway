"""CUJ9: mixed model sources, native discovery, inference, and Claude-only routing."""

import json
import re
import shutil

import pytest

from tests.integration.utils.agents import claude, codex, copilot
from tests.integration.utils.constants import COPILOT_HEADLESS_FLAGS
from tests.integration.utils.evidence import (
    FileTask,
    agent_sessions,
    assert_completed_task_model,
    assert_no_session_registry_left,
    assert_no_terminal_api_error,
    is_child_session,
)
from tests.integration.utils.model_discovery import assert_picker_inventory
from tests.integration.utils.provider_catalog import (
    MODEL_SERVICE_PARENT_SCHEMA_HEADER,
    parse_anthropic_provider_page,
    parse_codex_provider_catalog,
)
from tests.integration.utils.terminal import AgentTerminal
from ucode.smart_routing.config import SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL

from .base import BaseCujTest
from .helpers.constants import (
    CLAUDE,
    CLAUDE_PROVIDER_FIXTURES,
    CLAUDE_SONNET_MODEL_SERVICE,
    CODEX,
    CODEX_LUNA_MODEL_SERVICE,
    COPILOT,
    SOURCE_CLAUDE_ALIAS,
    SOURCE_CODEX_ALIAS,
    SOURCE_CODEX_PROVIDER_MODEL,
    SOURCE_COPILOT_DEFAULT_MODEL,
    SOURCE_OPENAI_PROVIDER,
    SOURCE_OPENAI_TARGET,
    SOURCE_SCHEMA,
)
from .helpers.evidence import (
    SessionEvidence,
    assert_claude_headless_model,
    assert_inference_evidence,
    assert_served,
    claude_file_task,
    message_text,
    served_inference_request,
)
from .helpers.terminal import Terminal
from .helpers.workspace import Workspace

CUJ_NAME = "CUJ 9 · Model sources"
pytestmark = [pytest.mark.live, pytest.mark.managed, pytest.mark.workspace_isolated]

ROUTING_PATH = "/ai-gateway/routing/v1/routes:select"
CLAUDE_PROVIDER_CASE = "claude-provider"
CLAUDE_MODELS = {
    CLAUDE_PROVIDER_CASE: "Claude Haiku 5.5",
    CLAUDE_SONNET_MODEL_SERVICE: "Claude_Sonnet",
    SOURCE_CLAUDE_ALIAS: "Claude_Decoy",
    SOURCE_CODEX_ALIAS: "Codex_Decoy",
}
CODEX_MODELS = {
    SOURCE_CODEX_PROVIDER_MODEL: "GPT 6 Luna",
    CODEX_LUNA_MODEL_SERVICE: "Gpt_Luna",
    SOURCE_CODEX_ALIAS: "Codex_Decoy",
}
COPILOT_MODELS = {
    CLAUDE_PROVIDER_CASE: "databricks",
    SOURCE_COPILOT_DEFAULT_MODEL: "databricks-responses",
    SOURCE_CODEX_PROVIDER_MODEL: "databricks-responses",
}


def _resolved_model(model, source_contract):
    return source_contract[0] if model == CLAUDE_PROVIDER_CASE else model


def _resolved_models(models, source_contract):
    return {_resolved_model(model, source_contract): value for model, value in models.items()}


def _selected_claude_source(configs):
    claude_source = configs["CODING_AGENT_CLAUDE_CODE"]["models"]["sources"][0]
    providers = {
        f"{provider}.{target}": (provider, target)
        for provider, (target, _) in CLAUDE_PROVIDER_FIXTURES.items()
    }
    assert claude_source in providers, claude_source
    assert configs["CODING_AGENT_GITHUB_COPILOT"]["models"]["sources"][0] == claude_source
    return claude_source, *providers[claude_source]


def _assert_source_config(published):
    assert published["default_agent"] == "CODING_AGENT_CLAUDE_CODE", published
    configs = Workspace.agent_configs(published)
    claude_source, claude_provider, claude_target = _selected_claude_source(configs)
    sources_and_defaults = {
        "CODING_AGENT_CLAUDE_CODE": (
            [claude_source, CLAUDE_SONNET_MODEL_SERVICE, f"{SOURCE_SCHEMA}.*"],
            CLAUDE_SONNET_MODEL_SERVICE,
            True,
        ),
        "CODING_AGENT_CODEX": (
            [SOURCE_CODEX_PROVIDER_MODEL, CODEX_LUNA_MODEL_SERVICE, f"{SOURCE_SCHEMA}.*"],
            CODEX_LUNA_MODEL_SERVICE,
            False,
        ),
        "CODING_AGENT_GITHUB_COPILOT": (
            [
                claude_source,
                SOURCE_COPILOT_DEFAULT_MODEL,
                f"{SOURCE_OPENAI_PROVIDER}.*",
            ],
            SOURCE_COPILOT_DEFAULT_MODEL,
            False,
        ),
    }
    assert configs.keys() == sources_and_defaults.keys(), configs
    for agent, (sources, default, routing) in sources_and_defaults.items():
        config = configs[agent]
        assert config["models"]["sources"] == sources, (agent, config)
        assert config["default_models"]["default_model"] == default, (agent, config)
        assert config["smart_routing"]["enabled"] is routing, (agent, config)
        assert config["tracing"]["enabled"] is False, (agent, config)
    assert configs["CODING_AGENT_GITHUB_COPILOT"]["vscode_integration"]["enabled"] is False
    return claude_source, claude_provider, claude_target


@pytest.fixture(scope="class")
def source_contract(cuj):
    """Validate the workspace's published sources and independent upstream catalogs."""
    _, workspace, _ = cuj
    claude_source, claude_provider, claude_target = _assert_source_config(workspace.config())
    assert shutil.which(COPILOT), "Install the pinned Copilot CLI before running CUJ9"
    provider_targets = {}
    for provider, target in (
        (claude_provider, claude_target),
        (SOURCE_OPENAI_PROVIDER, SOURCE_OPENAI_TARGET),
    ):
        service = workspace.client.ai_gateway.get_model_provider_service(
            f"model-provider-services/{provider}"
        )
        assert service.config and service.config.allow_all_targets is not True, provider
        provider_targets[provider] = [item.model for item in service.config.targets or []]
        assert target in provider_targets[provider], provider
    for model in (
        CLAUDE_SONNET_MODEL_SERVICE,
        CODEX_LUNA_MODEL_SERVICE,
        SOURCE_COPILOT_DEFAULT_MODEL,
    ):
        service = workspace.client.ai_gateway.get_model_service(f"model-services/{model}")
        assert service.name == f"model-services/{model}", model
    headers = {MODEL_SERVICE_PARENT_SCHEMA_HEADER: SOURCE_SCHEMA}
    payload = workspace.client.api_client.do(
        "GET", "/ai-gateway/anthropic/v1/models", headers=headers, query={"limit": "1000"}
    )
    page = parse_anthropic_provider_page(payload)
    assert not page.has_more, "CUJ9's two-model schema unexpectedly needs pagination"
    assert {model for model, _ in page.models} == {
        claude.discovery_model_id(SOURCE_CLAUDE_ALIAS),
        claude.discovery_model_id(SOURCE_CODEX_ALIAS),
    }
    payload = workspace.client.api_client.do("GET", "/ai-gateway/codex/v1/models", headers=headers)
    assert set(parse_codex_provider_catalog(payload)) == {SOURCE_CODEX_ALIAS}
    return claude_source, provider_targets


@pytest.fixture(autouse=True)
def clean_source_case(cuj, source_contract):
    yield
    session, _, _ = cuj
    session.revert_machine_wide("sources-revert", "CUJ9 left machine-wide agent settings")


def _assert_no_routes(recorder, checkpoint):
    assert not [
        request for request in recorder.requests_after(checkpoint) if request.path == ROUTING_PATH
    ], "A source inference task unexpectedly invoked Smart Router"


def _codex_usage_results(session, previous_records):
    return [
        result
        for path, records in agent_sessions(session, CODEX).items()
        if not is_child_session(CODEX, path, records)
        for result in codex.completed_smart_router_results(
            records[previous_records.get(path, 0) :], "usage"
        )
    ]


def _copilot_request_contains_task(request, agent, task):
    """Copilot prefixes each user turn with a `<current_datetime>` block (its session log's
    `transformedContent`), so the shared exact-match helper never sees the bare prompt."""
    field = "messages" if agent == CLAUDE else "input"
    entries = request.payload.get(field)
    if not isinstance(entries, list):
        return False
    for entry in entries:
        if isinstance(entry, dict) and entry.get("role") == "user":
            text = message_text(entry.get("content", ""))
            text = re.sub(r"\A<current_datetime>.*?</current_datetime>\s*", "", text, flags=re.S)
            if text == task.prompt:
                return True
    return False


def _assert_copilot_inference(recorder, checkpoint, task, model, models):
    """The shared CUJ inference helper only knows Claude/Codex endpoint paths."""
    anthropic = models[model] == "databricks"
    path = "/ai-gateway/anthropic/v1/messages" if anthropic else "/ai-gateway/mlflow/v1/responses"
    requests = [
        request
        for request in recorder.requests_after(checkpoint)
        if request.method == "POST"
        and request.path == path
        and _copilot_request_contains_task(request, CLAUDE if anthropic else CODEX, task)
    ]
    assert requests, f"No Copilot inference at {path} contained the exact task prompt"
    for request in requests:
        assert request.payload["model"] == model, request.payload
        served = served_inference_request(recorder, requests, request, COPILOT)
        assert_served(recorder, served, model)


def _assert_copilot_selection(session, task, model, models):
    records = [
        records
        for records in agent_sessions(session, COPILOT).values()
        if any(task.value in answer for answer in copilot.assistant_answers(records))
    ]
    assert len(records) == 1, "Expected exactly one Copilot session completing this file task"
    # Copilot labels a hosted service without its `system.ai.` prefix and records the selection
    # at session start and again on the model change, so compare the distinct refs.
    ref = f"{models[model]}/{model.removeprefix('system.ai.')}"
    assert set(copilot.selected_models(records[0])) == {ref}


class TestModelSources(BaseCujTest):
    WORKSPACE_URL = "https://dbc-93fdd3cb-4b13.cloud.databricks.com"

    @pytest.mark.claude
    @pytest.mark.tui
    def test_sources_claude_discovers_mixed_models_and_uses_custom_default(
        self, cuj, source_contract
    ):
        """Scenario: configure Claude, inspect /model, and complete a default-model file task.

        Expected: the exact mixed-source picker includes the MPS deep link, custom service,
        and both schema-wildcard models. The custom default serves the completed task.
        """
        session, _, recorder = cuj
        models = _resolved_models(CLAUDE_MODELS, source_contract)
        recorder.configure_session(session, ["configure", "--skip-upgrade"])
        task = claude_file_task(session)
        task.prompt += " Do not delegate."
        evidence = SessionEvidence(session.home, CLAUDE)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        with Terminal(session, "sources-claude-discovery", [CLAUDE]) as tui:
            tui.boot()
            screen = tui.open_model_picker(
                model_visible=lambda text: all(
                    claude.model_in_picker(text, model, label) for model, label in models.items()
                )
            )
            assert_picker_inventory(screen, CLAUDE, dict[str, str | None](models))
            tui.submit(task.prompt)
            tui.task(evidence, task)
            tui.exit_normally()
        task.assert_completed(session, CLAUDE)
        assert_inference_evidence(recorder, checkpoint, CLAUDE, task, CLAUDE_SONNET_MODEL_SERVICE)
        _assert_no_routes(recorder, checkpoint)

    @pytest.mark.codex
    @pytest.mark.tui
    def test_sources_codex_discovers_mixed_models_and_uses_custom_default(self, cuj):
        """Scenario: configure Codex, inspect model/list and /model, then complete a file task.

        Expected: both inventories contain exactly the MPS deep link, custom service, and
        compatible schema-wildcard model. The custom default serves inference without routing.
        """
        session, _, recorder = cuj
        recorder.configure_session(session, ["configure", "--skip-upgrade"])
        models = session.codex_model_ids(["app-server", "--listen", "stdio://"])
        assert len(models) == len(set(models)) and set(models) == set(CODEX_MODELS), models
        task = FileTask(session)
        evidence = SessionEvidence(session.home, CODEX)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        with Terminal(session, "sources-codex-discovery", [CODEX]) as tui:
            tui.boot()
            screen = tui.open_codex_model_picker(
                model_visible=lambda text: all(
                    codex.model_in_picker(text, model, label)
                    for model, label in CODEX_MODELS.items()
                )
            )
            assert_picker_inventory(screen, CODEX, dict[str, str | None](CODEX_MODELS))
            tui.submit(task.prompt)
            tui.task(evidence, task)
            tui.exit_normally()
        assert_completed_task_model(session, CODEX, task.value, CODEX_LUNA_MODEL_SERVICE)
        assert_inference_evidence(recorder, checkpoint, CODEX, task, CODEX_LUNA_MODEL_SERVICE)
        _assert_no_routes(recorder, checkpoint)

    @pytest.mark.copilot
    @pytest.mark.tui
    def test_sources_copilot_discovers_mixed_models_and_uses_service_default(
        self, cuj, source_contract
    ):
        """Scenario: configure Copilot, inspect its live registry, and complete a TUI file task.

        Expected: the exact registry retains the Anthropic deep link, hosted service, and
        provider-wildcard GPT on their native wires. The hosted default completes inference,
        no routing occurs, and the credential-bearing registry is removed on exit.
        """
        session, _, recorder = cuj
        _, provider_targets = source_contract
        expected_models = _resolved_models(COPILOT_MODELS, source_contract)
        recorder.configure_session(session, ["configure", "--skip-upgrade"])
        task = FileTask(session)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        command = [
            str(session.binary),
            COPILOT,
            "--allow-all-tools",
            "--no-auto-update",
            "--disable-builtin-mcps",
        ]
        with AgentTerminal(session, COPILOT, command, "sources-copilot-discovery") as tui:
            tui.boot()
            paths = list(session.home.glob(".copilot/ug-providers-*.json"))
            assert len(paths) == 1, paths
            registry = json.loads(paths[0].read_text())
            models = [
                {key: row[key] for key in ("id", "wireModel", "provider")}
                for row in registry["models"]
            ]
            session.record("sources-copilot-models.json", models)
            expected = expected_models | {
                f"{SOURCE_OPENAI_PROVIDER}.{target}": "databricks-responses"
                for target in provider_targets[SOURCE_OPENAI_PROVIDER]
            }
            assert len(models) == len(expected), models
            # A hosted service is listed under its label, without the `system.ai.` prefix.
            assert {row["wireModel"]: row["provider"] for row in models} == expected, models
            assert all(
                row["id"] == row["wireModel"].removeprefix("system.ai.") for row in models
            ), models
            tui.submit(task.prompt)

            def completed(screen):
                assert_no_terminal_api_error(screen)
                assert "Do you want to proceed?" not in screen, screen
                return task.completed(session, COPILOT)

            tui.wait_for(completed, "completed native Copilot file task", timeout=240)
            tui.exit_normally()
        task.assert_completed(session, COPILOT)
        assert_completed_task_model(session, COPILOT, task.value, SOURCE_COPILOT_DEFAULT_MODEL)
        _assert_copilot_selection(session, task, SOURCE_COPILOT_DEFAULT_MODEL, expected_models)
        _assert_copilot_inference(
            recorder, checkpoint, task, SOURCE_COPILOT_DEFAULT_MODEL, expected_models
        )
        _assert_no_routes(recorder, checkpoint)
        assert_no_session_registry_left(session)

    @pytest.mark.claude
    @pytest.mark.parametrize("model", CLAUDE_MODELS)
    def test_sources_claude_inference_on_each_source_model(self, cuj, model, source_contract):
        """Scenario: configure and run a Claude print file task on each mixed-source model.

        Expected: the native final answer contains the hidden value, reports output tokens,
        and the exact requested provider or service receives successful gateway inference.
        """
        session, _, recorder = cuj
        model = _resolved_model(model, source_contract)
        recorder.configure_session(session, ["configure", "--skip-upgrade"])
        task = claude_file_task(session)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        result = session.run(
            CLAUDE,
            "--",
            "-p",
            task.prompt,
            "--output-format",
            "json",
            "--allowedTools",
            "Read",
            "--model",
            claude.discovery_model_id(model),
            timeout=240,
        )
        task.assert_headless_answer(CLAUDE, result)
        assert_claude_headless_model(result, claude.discovery_model_id(model))
        assert_inference_evidence(recorder, checkpoint, CLAUDE, task, model)
        _assert_no_routes(recorder, checkpoint)

    @pytest.mark.codex
    @pytest.mark.parametrize("model", CODEX_MODELS)
    def test_sources_codex_inference_on_each_source_model(self, cuj, model):
        """Scenario: configure and run a Codex exec file task on each mixed-source model.

        Expected: every deep link, custom service, and schema-wildcard selection produces
        a completed native answer and successful exact-model gateway inference without routing.
        """
        session, _, recorder = cuj
        recorder.configure_session(session, ["configure", "--skip-upgrade"])
        task = FileTask(session)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        result = session.run(
            CODEX,
            "--",
            "exec",
            "--skip-git-repo-check",
            "--json",
            task.prompt,
            "--model",
            model,
            timeout=240,
        )
        task.assert_headless_answer(CODEX, result)
        assert_completed_task_model(session, CODEX, task.value, model)
        assert_inference_evidence(recorder, checkpoint, CODEX, task, model)
        _assert_no_routes(recorder, checkpoint)

    @pytest.mark.claude
    @pytest.mark.tui
    @pytest.mark.parametrize("model", CLAUDE_MODELS)
    def test_sources_claude_smart_router_usage(self, cuj, model, source_contract, monkeypatch):
        """Scenario: run a source model and open Claude's native Smart Router usage.

        Expected: the exact source serves a completed file task and the native
        usage pane opens without reporting an unavailable estimate.
        """
        session, _, recorder = cuj
        model = _resolved_model(model, source_contract)
        monkeypatch.setitem(
            session.env,
            "SMART_ROUTER_CONFIG_VERSION",
            SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL,
        )
        recorder.configure_session(session, ["configure", "--skip-upgrade"])
        task = claude_file_task(session)
        task.prompt += " Do not delegate."
        evidence = SessionEvidence(session.home, CLAUDE)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        with Terminal(
            session,
            "sources-claude-savings",
            [CLAUDE, "--enable-smart-routing", "--model", claude.discovery_model_id(model)],
        ) as tui:
            tui.boot(timeout=150)
            tui.submit(task.prompt)
            tui.task(evidence, task)
            tui.wait_for_background_tasks()
            tui.submit("/smart-router usage")
            tui.wait_for(
                lambda screen: "Open Claude's Usage screen" in screen,
                "Claude Smart Router usage for the completed source task",
                stable_for=0.5,
            )
            session.record(
                f"sources-claude-accounting-{model}.json",
                {
                    "prices": [
                        json.loads(path.read_text())
                        for path in (session.home / ".ucode").glob(
                            "claude-v2-*/model-prices-*.json"
                        )
                    ],
                    "usage": [
                        json.loads(path.read_text())
                        for path in (session.home / ".ucode/claude-savings").glob("*/*.json")
                    ],
                },
            )
            assert "not available" not in " ".join(tui.visible.lower().split()), tui.visible
            session.record(
                "sources-claude-savings-ui.json",
                {"model": model, "screen": tui.visible, "transcript": "".join(tui.output)},
            )
            tui.send("\x1b", "close Smart Router usage")
            tui.wait_for(
                lambda screen: "Open Claude's Usage screen" not in screen,
                "the prompt after closing Smart Router usage",
            )
            tui.exit_normally()
        task.assert_completed(session, CLAUDE)
        assert_inference_evidence(recorder, checkpoint, CLAUDE, task, model)

    @pytest.mark.codex
    @pytest.mark.tui
    @pytest.mark.harness_latest
    @pytest.mark.parametrize("model", CODEX_MODELS)
    def test_sources_codex_smart_router_usage(self, cuj, model, monkeypatch):
        """Scenario: run a source model and invoke Codex's native Smart Router usage.

        Expected: the exact source serves a completed file task and the completed
        native usage result does not report an unavailable estimate.
        """
        session, _, recorder = cuj
        monkeypatch.setitem(
            session.env,
            "SMART_ROUTER_CONFIG_VERSION",
            SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL,
        )
        recorder.configure_session(session, ["configure", "--skip-upgrade"])
        task = FileTask(session)
        task.prompt += " Do not delegate."
        evidence = SessionEvidence(session.home, CODEX)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        with Terminal(
            session, "sources-codex-savings", [CODEX, "--enable-smart-routing", "--model", model]
        ) as tui:
            tui.boot(timeout=150)
            tui.submit(task.prompt)
            tui.task(evidence, task)
            validations = []
            for request in recorder.requests_after(checkpoint):
                if request.path.endswith("/routes:validate"):
                    response = recorder.response_for(request)
                    validations.append(
                        {
                            "request": request.payload,
                            "status": response.status_code,
                            "result": response.payload if response.status_code == 200 else None,
                        }
                    )
            session.record(f"sources-codex-routing-validation-{model}.json", validations)
            usage_records = {
                path: len(records) for path, records in agent_sessions(session, CODEX).items()
            }
            tui.submit("$smart-router usage")
            tui.wait_until(
                lambda: bool(_codex_usage_results(session, usage_records)),
                "the completed native Codex usage command",
            )
            reports = [
                result.get("report") for result in _codex_usage_results(session, usage_records)
            ]
            for report in reports:
                assert isinstance(report, str) and report.strip(), report
                assert "not available" not in " ".join(report.lower().split()), report
            tui.wait_for(lambda screen: "Smart Routing usage" in screen, "the native usage report")
            session.record(
                "sources-codex-savings-ui.json",
                {
                    "model": model,
                    "reports": reports,
                    "screen": tui.visible,
                    "transcript": "".join(tui.output),
                },
            )
            tui.exit_normally()
        task.assert_completed(session, CODEX)
        assert_completed_task_model(session, CODEX, task.value, model)
        assert_inference_evidence(recorder, checkpoint, CODEX, task, model)

    # TODO(AIGTWY-5588): investigate GPT luna on Copilot. The gateway rejects the
    # provider-service gpt-6-luna request with 400 "Unsupported native_api_type for
    # OpenAI v1 surface: mlflow/v1/responses"; re-enable once the route is fixed.
    @pytest.mark.skip(reason="TODO(AIGTWY-5588): investigate Copilot GPT luna 400")
    @pytest.mark.copilot
    @pytest.mark.parametrize("model", COPILOT_MODELS)
    def test_sources_copilot_inference_on_each_source_model(self, cuj, model, source_contract):
        """Scenario: configure and run a Copilot headless file task on every registered source.

        Expected: the MPS deep link, hosted service, and provider-wildcard model each serve
        a completed native answer on the exact model, without routing or leftover registries.
        """
        session, _, recorder = cuj
        models = _resolved_models(COPILOT_MODELS, source_contract)
        model = _resolved_model(model, source_contract)
        recorder.configure_session(session, ["configure", "--skip-upgrade"])
        task = FileTask(session)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        result = session.run(
            COPILOT, "--model", model, "-p", task.prompt, *COPILOT_HEADLESS_FLAGS, timeout=240
        )
        task.assert_headless_answer(COPILOT, result)
        assert_completed_task_model(session, COPILOT, task.value, model)
        _assert_copilot_selection(session, task, model, models)
        _assert_copilot_inference(recorder, checkpoint, task, model, models)
        _assert_no_routes(recorder, checkpoint)
        assert_no_session_registry_left(session)

    @pytest.mark.claude
    @pytest.mark.tui
    def test_sources_claude_routing_response_selects_an_expanded_source(self, cuj, source_contract):
        """Scenario: configure the Claude-only managed router and delegate a real TUI file task.

        Expected: at least one routing request occurs, every routes:select response is HTTP 200
        and selects an offered source model, and the native child and parent both finish.
        """
        session, _, recorder = cuj
        recorder.configure_session(session, ["configure", "--skip-upgrade"])
        task = FileTask(session)
        task.prompt = (
            f"Delegate to exactly one subagent: use the Read tool to read "
            f"{session.cwd / task.filename} and return its contents. "
            "Do not read it yourself. Wait for the subagent and reply with only its value."
        )
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        with Terminal(
            session,
            "sources-claude-routing",
            [CLAUDE, "--", "--disallowedTools", "ScheduleWakeup,CronCreate"],
        ) as tui:
            tui.boot(timeout=150)
            tui.submit(task.prompt)
            tui.wait_until(
                lambda: (
                    task.completed(session, CLAUDE, child=True) and task.completed(session, CLAUDE)
                ),
                "completed native routed child and parent file tasks",
            )
            tui.wait_for_background_tasks()
            tui.exit_normally()
        task.assert_completed(session, CLAUDE, child=True)
        task.assert_completed(session, CLAUDE)
        requests = recorder.requests_after(checkpoint)
        routes = [request for request in requests if request.path == ROUTING_PATH]
        assert routes, "No routing request was recorded for the delegated file task"
        expected_options = {
            claude.discovery_model_id(model)
            for model in _resolved_models(CLAUDE_MODELS, source_contract)
        }
        for route in routes:
            route_prompt = route.payload["task"]["prompt"]
            assert task.filename in route_prompt, route_prompt
            options = route.payload["route_options"]
            assert options and all(option["harness"] == CLAUDE for option in options), options
            offered = {option["model"] for option in options}
            assert offered <= expected_options, offered
            response = recorder.response_for(route)
            assert response.status_code == 200, response.status_code
            selections = response.payload["route_selection"]
            assert len(selections) == 1, selections
            selected = selections[0]["route_option"]["model"]
            assert selected in offered, selected
