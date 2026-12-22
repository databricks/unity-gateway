"""Managed catalog discovery, default launches, and explicit model selection."""

import json
import os
import re
from datetime import UTC, datetime

import pytest

from tests.integration.utils.agents import claude, codex
from tests.integration.utils.evidence import (
    FileTask,
    assert_completed_task_model,
    assert_no_session_registry_left,
    assert_no_terminal_api_error,
    copilot_ref,
    copilot_selected_models,
)
from tests.integration.utils.model_discovery import assert_picker_inventory, claude_desktop_model_id
from tests.integration.utils.provider_catalog import (
    MODEL_SERVICE_PARENT_SCHEMA_HEADER,
    parse_anthropic_provider_page,
    parse_codex_provider_catalog,
)
from tests.integration.utils.request_recorder import assert_served, served_inference_request
from tests.integration.utils.terminal import AgentTerminal

from .base import BaseCujTest
from .catalog_discovery_expectations import (
    CLAUDE_DECOY,
    CLAUDE_DEFAULT,
    CLAUDE_MODELS,
    CODEX_DECOY,
    CODEX_DEFAULT,
    CODEX_MODELS,
    GEMINI_MODEL,
    MODEL_SCHEMA,
    OTHER_MODEL_SCHEMA,
)
from .helpers.constants import (
    CLAUDE,
    CODEX,
    COPILOT,
    FIXTURE_METADATA_MCP_SERVICE_NAME,
    FIXTURE_READER_MCP_SERVICE_NAME,
    INFERENCE_PATHS,
)
from .helpers.desktop import assert_claude_desktop_profile, enable_claude_desktop
from .helpers.evidence import (
    SessionEvidence,
    assert_claude_headless_model,
    assert_inference_evidence,
    claude_file_task,
)
from .helpers.terminal import Terminal

CUJ_NAME = "CUJ 3 · UC model discovery"

pytestmark = [pytest.mark.managed, pytest.mark.catalog_discovery, pytest.mark.workspace_isolated]


def _catalog_display_names(workspace, agent, schema, *, evidence=None):
    """Read a scoped catalog; Workspace.model_ids only supports system.ai."""
    headers = {MODEL_SERVICE_PARENT_SCHEMA_HEADER: schema}
    if agent == CODEX:
        response_headers = ["X-Databricks-Request-Id", "X-Request-Id"]
        started = datetime.now(UTC).isoformat()
        options = {"response_headers": response_headers} if evidence is not None else {}
        payload = workspace.client.api_client.do(
            "GET", "/ai-gateway/codex/v1/models", headers=headers, **options
        )
        if evidence is not None:
            evidence.update(
                started_at=started,
                completed_at=datetime.now(UTC).isoformat(),
                request_ids={
                    name: value
                    if isinstance(value := payload.get(name), str)
                    and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)
                    else None
                    for name in response_headers
                },
            )
        models = parse_codex_provider_catalog(payload)
        return {
            entry["slug"]: entry.get("display_name") or entry["slug"]
            for entry in payload["models"]
            if entry["slug"] in models
        }
    assert agent == CLAUDE, agent
    headers["Anthropic-Version"] = "2023-06-01"
    models, seen, cursor = {}, set(), None
    for _page in range(20):
        query = {"limit": "1000"}
        if cursor:
            query["after_id"] = cursor
        payload = workspace.client.api_client.do(
            "GET", "/ai-gateway/anthropic/v1/models", headers=headers, query=query
        )
        page = parse_anthropic_provider_page(payload)
        for model, display_name in page.models:
            assert model not in models, f"Repeated catalog model: {model}"
            models[model] = display_name
        if not page.has_more:
            return models
        cursor = page.last_id
        assert cursor and cursor not in seen, "Repeated catalog pagination cursor"
        seen.add(cursor)
    raise AssertionError("Anthropic catalog exceeded 20 pages")


def _record_codex_catalog_mismatch(session, evidence):
    metadata = {
        name: value if re.fullmatch(pattern, value := os.environ.get(name, "")) else None
        for name, pattern in (
            ("GITHUB_RUN_ID", r"[0-9]+"),
            ("GITHUB_RUN_ATTEMPT", r"[0-9]+"),
            ("GITHUB_JOB", r"[A-Za-z0-9_-]{1,100}"),
            ("GITHUB_SHA", r"[0-9a-fA-F]{40}"),
        )
    }
    try:
        session.record(
            "codex-parent-catalog-mismatch.json",
            {
                "test": "test_catalog_discovery_codex_picker_preserves_default",
                "path": "/ai-gateway/codex/v1/models",
                "parent_schema": MODEL_SCHEMA,
                "ci": metadata,
                **evidence,
            },
        )
    except Exception as error:
        print(f"Catalog diagnostics unavailable: {type(error).__name__}", flush=True)


@pytest.fixture(autouse=True)
def _revert_catalog_test_state(cuj):
    yield
    session, _, _ = cuj
    session.revert_machine_wide(
        "catalog-discovery-cleanup-revert", "Catalog CUJ teardown left machine-wide agent settings"
    )


class TestCatalogDiscovery(BaseCujTest):
    WORKSPACE_URL = "https://dbc-bbdd5508-648e.cloud.databricks.com"

    @pytest.mark.claude
    @pytest.mark.tui
    def test_catalog_discovery_claude_picker_preserves_default(self, cuj):
        """Scenario: configure, launch ug claude, inspect its picker, then submit a task.

        Expected: Claude Code lists Sonnet/Haiku/Kimi/GPT Luna/Gemini; decoys are absent.
        Dismissing the picker without a selection preserves Sonnet for the completed task.
        Desktop receives the same scoped Claude service IDs, including claude_haiku without
        a hyphen and Kimi/GPT/Gemini gateway aliases, with full entity names as labels.
        Desktop decides which names it accepts;
        unrelated profile data is preserved.
        """
        session, workspace, recorder = cuj
        config_library = enable_claude_desktop(session, workspace.url)
        recorder.configure_session(session, ["configure", "--skip-upgrade"])

        parent_catalog = _catalog_display_names(workspace, CLAUDE, MODEL_SCHEMA)
        decoy_catalog = _catalog_display_names(workspace, CLAUDE, OTHER_MODEL_SCHEMA)
        assert set(parent_catalog) == {
            claude.discovery_model_id(model) for model in CLAUDE_MODELS
        }, parent_catalog
        assert set(decoy_catalog) == {
            claude.discovery_model_id(CLAUDE_DECOY),
            claude.discovery_model_id(CODEX_DECOY),
        }, decoy_catalog
        default_display_name = parent_catalog[claude.discovery_model_id(CLAUDE_DEFAULT)]
        desktop_labels = {claude.discovery_model_id(model): model for model in CLAUDE_MODELS}
        assert_claude_desktop_profile(
            session,
            config_library,
            workspace.url,
            models=[
                {
                    "name": claude_desktop_model_id(model, custom_services=True),
                    "labelOverride": desktop_labels[model],
                }
                for model in parent_catalog
            ],
            custom_headers={
                "x-databricks-use-coding-agent-mode": "true",
                MODEL_SERVICE_PARENT_SCHEMA_HEADER.lower(): MODEL_SCHEMA,
            },
            mcp_services=(FIXTURE_METADATA_MCP_SERVICE_NAME, FIXTURE_READER_MCP_SERVICE_NAME),
        )

        task = claude_file_task(session)
        evidence = SessionEvidence(session.home, CLAUDE)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        with Terminal(session, "catalog-discovery-claude-picker", [CLAUDE]) as tui:
            tui.boot()
            picker_screen = tui.open_model_picker(
                model_visible=lambda screen: all(
                    claude.model_in_picker(screen, model, parent_catalog[model])
                    for model in parent_catalog
                )
            )
            assert_picker_inventory(picker_screen, CLAUDE, parent_catalog)
            for excluded in (CLAUDE_DECOY, CODEX_DECOY):
                assert excluded not in picker_screen, picker_screen
                assert excluded.rsplit(".", 1)[-1] not in picker_screen, picker_screen
            assert f"{default_display_name} · API Usage Billing" in tui.visible, tui.visible
            tui.submit(task.prompt)
            tui.task(evidence, task)
            tui.exit_normally()
        task.assert_completed(session, CLAUDE)
        assert_inference_evidence(recorder, checkpoint, CLAUDE, task, CLAUDE_DEFAULT)
        session.assert_not_routed()

    @pytest.mark.codex
    @pytest.mark.tui
    def test_catalog_discovery_codex_picker_preserves_default(self, cuj):
        """Scenario: configure, query Codex model/list, inspect its TUI picker, then submit a task.

        Expected: model/list and the picker expose only GPT Luna/Kimi, not Gemini or decoys.
        Dismissing the picker preserves GPT Luna for the completed task's selected model.
        """
        session, workspace, recorder = cuj
        recorder.configure_session(session, ["configure", "--skip-upgrade"])

        catalog_evidence = {}
        parent_catalog = _catalog_display_names(
            workspace, CODEX, MODEL_SCHEMA, evidence=catalog_evidence
        )
        if set(parent_catalog) != CODEX_MODELS:
            _record_codex_catalog_mismatch(session, catalog_evidence)
        decoy_catalog = _catalog_display_names(workspace, CODEX, OTHER_MODEL_SCHEMA)
        assert set(parent_catalog) == CODEX_MODELS, parent_catalog
        assert set(decoy_catalog) == {CODEX_DECOY}, decoy_catalog

        models = session.codex_model_ids(["app-server", "--listen", "stdio://"])
        assert len(models) == len(set(models)), models
        assert set(models) == CODEX_MODELS, models
        display_names = parent_catalog

        task = FileTask(session)
        evidence = SessionEvidence(session.home, CODEX)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        with Terminal(session, "catalog-discovery-codex-picker", [CODEX]) as tui:
            tui.boot()
            picker_screen = tui.open_codex_model_picker(
                model_visible=lambda screen: all(
                    codex.model_in_picker(screen, model, display_names[model])
                    for model in parent_catalog
                )
            )
            assert_picker_inventory(picker_screen, CODEX, display_names)
            for excluded in (GEMINI_MODEL, CLAUDE_DECOY, CODEX_DECOY):
                assert excluded not in picker_screen, picker_screen
                assert excluded.rsplit(".", 1)[-1] not in picker_screen, picker_screen
            tui.submit(task.prompt)
            tui.task(evidence, task)
            tui.exit_normally()
        assert_completed_task_model(session, CODEX, task.value, CODEX_DEFAULT)
        assert_inference_evidence(recorder, checkpoint, CODEX, task, CODEX_DEFAULT)
        session.assert_not_routed()

    @pytest.mark.claude
    @pytest.mark.tui
    def test_catalog_discovery_bare_ug_uses_claude_default(self, cuj):
        """Scenario: configure the managed workspace, launch bare ug, and submit its first task.

        Expected: Claude completes the task on Sonnet without an agent or model override.
        """
        session, workspace, recorder = cuj
        recorder.configure_session(session, ["configure", "--skip-upgrade"])
        default_display_name = _catalog_display_names(workspace, CLAUDE, MODEL_SCHEMA)[
            claude.discovery_model_id(CLAUDE_DEFAULT)
        ]
        task = claude_file_task(session)
        evidence = SessionEvidence(session.home, CLAUDE)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        with Terminal(session, "catalog-discovery-bare-ug-default", [], agent=CLAUDE) as tui:
            tui.boot()
            assert f"{default_display_name} · API Usage Billing" in tui.visible, tui.visible
            tui.submit(task.prompt)
            tui.task(evidence, task)
            tui.exit_normally()
        task.assert_completed(session, CLAUDE)
        assert_inference_evidence(recorder, checkpoint, CLAUDE, task, CLAUDE_DEFAULT)
        session.assert_not_routed()

    @pytest.mark.claude
    @pytest.mark.tui
    def test_catalog_discovery_claude_tui_uses_default(self, cuj):
        """Scenario: configure, launch ug claude, and submit its first task without opening a picker.

        Expected: Claude completes the task on the configured Sonnet default without overrides.
        """
        session, workspace, recorder = cuj
        recorder.configure_session(session, ["configure", "--skip-upgrade"])
        default_display_name = _catalog_display_names(workspace, CLAUDE, MODEL_SCHEMA)[
            claude.discovery_model_id(CLAUDE_DEFAULT)
        ]
        task = claude_file_task(session)
        evidence = SessionEvidence(session.home, CLAUDE)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        with Terminal(session, "catalog-discovery-claude-tui-default", [CLAUDE]) as tui:
            tui.boot()
            assert f"{default_display_name} · API Usage Billing" in tui.visible, tui.visible
            tui.submit(task.prompt)
            tui.task(evidence, task)
            tui.exit_normally()
        task.assert_completed(session, CLAUDE)
        assert_inference_evidence(recorder, checkpoint, CLAUDE, task, CLAUDE_DEFAULT)
        session.assert_not_routed()

    @pytest.mark.codex
    @pytest.mark.tui
    def test_catalog_discovery_codex_tui_uses_default(self, cuj):
        """Scenario: configure, launch ug codex, and submit its first task without opening a picker.

        Expected: Codex completes the task with GPT Luna selected, without a model override.
        """
        session, _, recorder = cuj
        recorder.configure_session(session, ["configure", "--skip-upgrade"])
        task = FileTask(session)
        evidence = SessionEvidence(session.home, CODEX)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        with Terminal(session, "catalog-discovery-codex-tui-default", [CODEX]) as tui:
            tui.boot()
            tui.submit(task.prompt)
            tui.task(evidence, task)
            tui.exit_normally()
        assert_completed_task_model(session, CODEX, task.value, CODEX_DEFAULT)
        assert_inference_evidence(recorder, checkpoint, CODEX, task, CODEX_DEFAULT)
        session.assert_not_routed()

    @pytest.mark.claude
    def test_catalog_discovery_claude_headless_uses_default(self, cuj):
        """Scenario: configure, then run ug claude -p with a file task and no model override.

        Expected: the print task completes with a Sonnet response.
        """
        session, _, recorder = cuj
        recorder.configure_session(session, ["configure", "--skip-upgrade"])
        task = claude_file_task(session)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        result = session.run(
            CLAUDE,
            "-p",
            task.prompt,
            "--output-format",
            "json",
            "--allowedTools",
            "Read",
            timeout=240,
        )
        task.assert_headless_answer(CLAUDE, result)
        assert_claude_headless_model(result, CLAUDE_DEFAULT)
        assert_inference_evidence(recorder, checkpoint, CLAUDE, task, CLAUDE_DEFAULT)
        session.assert_not_routed()

    @pytest.mark.codex
    def test_catalog_discovery_codex_headless_uses_default(self, cuj):
        """Scenario: configure, then run ug codex -- exec with a file task and no model override.

        Expected: the exec task completes with GPT Luna selected.
        """
        session, _, recorder = cuj
        recorder.configure_session(session, ["configure", "--skip-upgrade"])
        task = FileTask(session)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        result = session.run(
            CODEX, "--", "exec", "--skip-git-repo-check", "--json", task.prompt, timeout=240
        )
        task.assert_headless_answer(CODEX, result)
        assert_completed_task_model(session, CODEX, task.value, CODEX_DEFAULT)
        assert_inference_evidence(recorder, checkpoint, CODEX, task, CODEX_DEFAULT)
        session.assert_not_routed()

    @pytest.mark.claude
    @pytest.mark.parametrize("model", sorted(CLAUDE_MODELS - {CLAUDE_DEFAULT}))
    def test_catalog_discovery_claude_explicit_model_completes_task(self, cuj, model):
        """Scenario: configure, then run a Claude print task with another compatible scoped model.

        Expected: each Haiku/Kimi/GPT Luna task completes with the explicitly requested model.
        """
        session, _, recorder = cuj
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
        session.assert_not_routed()

    @pytest.mark.codex
    @pytest.mark.parametrize("model", sorted(CODEX_MODELS - {CODEX_DEFAULT}))
    def test_catalog_discovery_codex_explicit_model_completes_task(self, cuj, model):
        """Scenario: configure, then run a Codex exec task with another compatible scoped model.

        Expected: the Kimi task completes with the explicitly requested model selected.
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
        session.assert_not_routed()

    @pytest.mark.copilot
    @pytest.mark.tui
    def test_catalog_discovery_copilot_registry_and_default_task(self, cuj):
        """Scenario: configure, launch ug copilot, read its live model registry, then submit a
        task.

        Expected: the registry holds exactly the Claude-visible scoped services (Sonnet, Haiku, Kimi,
        GPT Luna and Gemini) under their full names on the gateway's Anthropic route, and not the
        other schema's decoys. The task completes on the managed default, claude_sonnet,
        whose Messages requests ask for its full name and reach a non-empty HTTP 200,
        allowing only the verified native block-binding compatibility retry; the
        credential-bearing registry is removed on exit.
        """
        session, _, recorder = cuj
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
        with AgentTerminal(session, COPILOT, command, "catalog-discovery-copilot") as tui:
            tui.boot()
            paths = list(session.home.glob(".copilot/ug-providers-*.json"))
            assert len(paths) == 1, paths
            registry = json.loads(paths[0].read_text())
            models = [
                {key: row[key] for key in ("id", "wireModel", "provider")}
                for row in registry["models"]
            ]
            session.record("catalog-discovery-copilot-models.json", models)
            # Copilot's wires follow model names; these service names fall back to Anthropic.
            assert {row["wireModel"]: row["provider"] for row in models} == dict.fromkeys(
                CLAUDE_MODELS, "databricks"
            ), models
            tui.submit(task.prompt)

            def completed(screen):
                assert_no_terminal_api_error(screen)
                assert "Do you want to proceed?" not in screen, screen
                return task.completed(session, COPILOT)

            tui.wait_for(completed, "completed native Copilot file task", timeout=240)
            tui.exit_normally()
        task.assert_completed(session, COPILOT)
        assert_completed_task_model(session, COPILOT, task.value, CLAUDE_DEFAULT)
        assert copilot_ref("databricks", CLAUDE_DEFAULT) in copilot_selected_models(session)
        requests = [
            request
            for request in recorder.requests_after(checkpoint)
            if request.method == "POST"
            and request.path == INFERENCE_PATHS[CLAUDE]
            and task.filename.encode() in request.body
        ]
        assert requests, "No Copilot Messages request carried the task"
        for request in requests:
            assert request.payload["model"] == CLAUDE_DEFAULT, request.payload
            served = served_inference_request(recorder, requests, request, COPILOT)
            assert_served(recorder, served, CLAUDE_DEFAULT)
        session.assert_not_routed()
        assert_no_session_registry_left(session)
