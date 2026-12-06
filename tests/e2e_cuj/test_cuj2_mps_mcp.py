"""CUJ2: configure three real agents from per-agent MPS resources with one MCP."""

from __future__ import annotations

import json
import shutil
import tomllib
from dataclasses import asdict
from types import SimpleNamespace

import pytest
from databricks.sdk.service.catalog import ListModelProviderServicesRequestView

from tests.integration.utils.constants import COPILOT_HEADLESS_FLAGS
from tests.integration.utils.evidence import (
    FileTask,
    assert_completed_task_model,
    assert_no_session_registry_left,
    fresh_id,
)
from tests.owners import TestOwner
from ucode.config_io import parse_dotenv

from .base import BaseCujTest
from .helpers.constants import (
    CLAUDE,
    CLAUDE_PROVIDER_FIXTURES,
    CODEX,
    CODING_AGENT_BY_CLI_NAME,
    COPILOT,
    FIXTURE_SUMMARY_SKILL_NAME,
    INFERENCE_PATHS,
    MODEL_PROVIDER_SERVICE_FIXTURES,
    PROVIDER_HEADER,
    SANDBOX_MCP_SERVICE_NAME,
    WEB_SEARCH_MCP_SERVICE_NAME,
    WORKSPACE_POLICY_PATH,
)
from .helpers.desktop import PROFILE_ID, assert_claude_desktop_profile, enable_claude_desktop
from .helpers.evidence import (
    SessionEvidence,
    assert_served,
    served_inference_request,
    task_inference_request,
)
from .helpers.mcp import registered_name
from .helpers.poll import poll
from .helpers.terminal import Terminal
from .helpers.workspace import Workspace

CUJ_NAME = "CUJ 2 · MPS and named MCP"
ROUTING_PATH = "/ai-gateway/routing/v1/routes:select"

WORKSPACE_URL = "https://dbc-0dcf95cf-e357.cloud.databricks.com"
# One budget for the inference request to appear and for its response to complete.
INFERENCE_WAIT_SECONDS = 240


def expected_agent_config(agent: str, claude_mps: tuple[str, str]) -> dict:
    mps_name, model = (
        claude_mps if agent in (CLAUDE, COPILOT) else MODEL_PROVIDER_SERVICE_FIXTURES[agent]
    )
    config = {
        "models": {"model_provider_service": mps_name},
        "default_models": {"default_model": model},
        "smart_routing": {"enabled": False},
        "tracing": {"enabled": False},
    }
    if agent == COPILOT:
        config["vscode_integration"] = {"enabled": True}
    return {"agent": CODING_AGENT_BY_CLI_NAME[agent], "config": config}


def _assert_cuj2_config(config: dict) -> tuple[str, str]:
    claude = Workspace.agent_configs(config)[CODING_AGENT_BY_CLI_NAME[CLAUDE]]
    provider = claude["models"]["model_provider_service"]
    assert provider in CLAUDE_PROVIDER_FIXTURES, provider
    claude_mps = (provider, CLAUDE_PROVIDER_FIXTURES[provider][0])
    actual = Workspace.policy(config)
    actual.pop("name", None)
    # The published order of agents isn't a contract.
    actual["enabled_agents"] = sorted(actual.get("enabled_agents") or [], key=lambda e: e["agent"])
    expected = {
        "spec_version": 1,
        "default_agent": CODING_AGENT_BY_CLI_NAME[CODEX],
        "enabled_agents": sorted(
            (expected_agent_config(agent, claude_mps) for agent in (CLAUDE, CODEX, COPILOT)),
            key=lambda entry: entry["agent"],
        ),
        "mcp_servers": {"names": [SANDBOX_MCP_SERVICE_NAME]},
        "skills": {"names": [FIXTURE_SUMMARY_SKILL_NAME]},
    }
    assert actual == expected, config
    return claude_mps


def _assert_mps_catalog(workspace, claude_mps: tuple[str, str]) -> None:
    listed = list(
        workspace.client.ai_gateway.list_model_provider_services(
            parent="schemas/ug_e2e.providers",
            view=ListModelProviderServicesRequestView.FULL,
        )
    )
    listed_by_name = {
        item.name.removeprefix("model-provider-services/"): item for item in listed if item.name
    }
    for agent, (mps_name, model) in {**MODEL_PROVIDER_SERVICE_FIXTURES, CLAUDE: claude_mps}.items():
        service = workspace.client.ai_gateway.get_model_provider_service(
            f"model-provider-services/{mps_name}"
        )
        assert service.name and service.name.endswith(mps_name), service
        config = service.config
        assert config is not None, service
        targets = config.targets or []
        assert model in [target.model for target in targets], service
        assert config.allow_all_targets is not True, service
        expected_type = (
            CLAUDE_PROVIDER_FIXTURES[mps_name][1]
            if agent == CLAUDE
            else "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI"
        )
        provider_type = getattr(config.provider_type, "value", config.provider_type)
        assert provider_type == expected_type, config
        expected_apis = (
            ["anthropic/v1/messages"]
            if agent == CLAUDE
            else ["openai/v1/chat/completions", "openai/v1/responses"]
        )
        for target in targets:
            native_apis = [getattr(api, "value", api) for api in target.native_api_types or []]
            # The backend's ordering isn't a contract.
            assert sorted(native_apis) == sorted(expected_apis), target

        matching = listed_by_name.get(mps_name)
        assert matching is not None, [item.name for item in listed]
        listed_targets = matching.config.targets if matching.config else None
        assert sorted(target.model for target in listed_targets or []) == sorted(
            target.model for target in targets
        ), matching


def _assert_mcp_services(workspace) -> None:
    for name in (SANDBOX_MCP_SERVICE_NAME, WEB_SEARCH_MCP_SERVICE_NAME):
        service = workspace.client.ai_gateway.get_mcp_service(f"mcp-services/{name}")
        assert service.name and service.name.endswith(name), service


def _assert_configured_files(session, workspace_url: str, claude_mps: tuple[str, str]) -> None:
    installed = json.loads(WORKSPACE_POLICY_PATH.read_text(encoding="utf-8"))
    managed_config = installed.get("config")
    assert isinstance(managed_config, dict), installed
    assert _assert_cuj2_config(managed_config) == claude_mps

    claude_settings = session.home / ".claude" / "ucode-settings.json"
    assert claude_settings.is_file(), claude_settings
    settings = json.loads(claude_settings.read_text(encoding="utf-8"))
    claude_env = settings.get("env")
    assert isinstance(claude_env, dict), settings
    claude_provider, claude_model = claude_mps
    custom_headers = claude_env.get("ANTHROPIC_CUSTOM_HEADERS")
    assert isinstance(custom_headers, str), claude_env
    claude_headers = {}
    for line in custom_headers.splitlines():
        name, separator, value = line.partition(":")
        assert separator, line
        claude_headers[name.strip().casefold()] = value.strip()
    assert claude_headers[PROVIDER_HEADER] == claude_provider, claude_headers
    assert claude_env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == claude_model, claude_env
    assert claude_env["ANTHROPIC_BASE_URL"] == workspace_url.rstrip("/") + "/ai-gateway/anthropic"

    codex_path = session.home / ".codex" / "ucode.config.toml"
    assert codex_path.is_file(), codex_path
    codex_config = tomllib.loads(codex_path.read_text(encoding="utf-8"))
    assert codex_config["model_provider"] == "Databricks", codex_config
    codex_provider = codex_config["model_providers"]["Databricks"]
    assert codex_provider["wire_api"] == "responses", codex_provider
    assert codex_provider["base_url"] == workspace_url.rstrip("/") + "/ai-gateway/codex/v1"

    copilot_env = session.home / ".copilot" / "ucode.env"
    assert copilot_env.is_file(), copilot_env
    assert parse_dotenv(copilot_env).get("COPILOT_OFFLINE") == "true", copilot_env


def _mcp_name_listed(output: str, name: str) -> bool:
    dashed = registered_name(name)
    return any(name in line or dashed in line for line in output.splitlines())


def _assert_generated_mcp_listings(session) -> None:
    for agent in (CLAUDE, CODEX, COPILOT):
        binary = shutil.which(agent, path=session.env["PATH"])
        assert binary, f"Required agent is not on the isolated PATH: {agent}"

        def listing(binary=binary):
            result = session.run("mcp", "list", binary=binary, timeout=120)
            return f"{result.stdout}\n{result.stderr}"

        # `claude mcp list` sometimes exits after its health-check banner without any rows.
        output = poll(
            listing,
            timeout=60,
            interval=5,
            done=lambda text: _mcp_name_listed(text, SANDBOX_MCP_SERVICE_NAME),
        )
        assert _mcp_name_listed(output, SANDBOX_MCP_SERVICE_NAME), output
        assert not _mcp_name_listed(output, WEB_SEARCH_MCP_SERVICE_NAME), output


def _agent_prompt(marker: str) -> str:
    return f"Reply with a short greeting. Do not use tools. Request ID: {marker}."


def _served_marker_request(recorder, checkpoint: int, agent: str, marker: str):
    """The marker-bearing inference request the gateway answered with HTTP 200.

    Claude retries a request whose proxy-to-gateway connection failed (the recorder then
    records a 502 for the first attempt), so the first marker request is not always the
    one that was served. With no 200, return the first so its failure is asserted.
    """
    requests = recorder.requests_after(checkpoint)
    task_request = task_inference_request(requests, agent, _agent_prompt(marker), after=checkpoint)
    field = "messages" if agent == CLAUDE else "input"
    # Session-title requests can repeat the marker without performing the task.
    candidates = [
        request
        for request in requests
        if request.method == "POST"
        and request.path == INFERENCE_PATHS[agent]
        and request.payload.get(field) == task_request.payload.get(field)
        and request.payload.get("tools") == task_request.payload.get("tools")
    ]
    assert candidates, f"No {agent} inference request carried marker {marker}"
    # Stop at the first success: later requests resend the history (and so the marker),
    # and one the agent abandoned at exit never records a response to wait for.
    for request in candidates:
        if recorder.response_for(request, timeout=INFERENCE_WAIT_SECONDS).status_code == 200:
            return request
    return candidates[0]


def _assert_inference_request(recorder, request, *, provider: str, model: str, marker: str) -> None:
    assert request.headers[PROVIDER_HEADER] == provider
    assert marker.encode() in request.body, request.payload
    assert_served(recorder, request, model)


class _Cuj2Base(BaseCujTest):
    WORKSPACE_URL = WORKSPACE_URL


class TestCuj2Configuration(_Cuj2Base):
    @pytest.mark.owner(test_owner=TestOwner.MASONC08)
    def test_cuj_configuration(self, cuj):
        """Scenario: configure ug from the preconfigured three-agent MPS/MCP workspace.

        Expected: the read-only CodingAgentConfig selects the two exact MPS resources (Copilot
        shares the Claude one) and sandbox MCP; both native MPS APIs advertise their selected model, generated agent settings use
        the exact provider/model values, the complete Desktop profile/metadata match the
        Claude MPS contract with the readable Claude Haiku 5.5 label, and agent MCP listings
        exclude web_search.
        """
        session, workspace, _ = cuj
        published = workspace.config()
        claude_mps = _assert_cuj2_config(published)
        _assert_mps_catalog(workspace, claude_mps)
        _assert_mcp_services(workspace)
        claude_provider, claude_model = claude_mps
        config_library = enable_claude_desktop(session, workspace.url)

        configured = session.run(
            "configure",
            "--workspace",
            workspace.url,
            "--skip-upgrade",
            "--disable-databricks-ai-tools",
            timeout=300,
        )
        assert "Select coding agents to configure:" not in configured.stdout, configured.stdout
        _assert_configured_files(session, workspace.url, claude_mps)
        profile = json.loads((config_library / f"{PROFILE_ID}.json").read_text(encoding="utf-8"))
        desktop_models = profile["inferenceModels"]
        claude_targets = workspace.client.ai_gateway.get_model_provider_service(
            f"model-provider-services/{claude_provider}"
        ).config.targets
        assert sorted(model["name"] for model in desktop_models) == sorted(
            target.model for target in claude_targets
        ), desktop_models
        assert {
            "name": claude_model,
            "labelOverride": "Claude Haiku 5.5",
            "behavesAs": "claude-haiku-5-5",
        } in desktop_models
        assert_claude_desktop_profile(
            session,
            config_library,
            workspace.url,
            models=desktop_models,
            mcp_services=(SANDBOX_MCP_SERVICE_NAME,),
            custom_headers={
                "x-databricks-use-coding-agent-mode": "true",
                PROVIDER_HEADER: claude_provider,
            },
        )
        _assert_generated_mcp_listings(session)


class TestCuj2CodexInference(_Cuj2Base):
    @pytest.mark.owner(test_owner=TestOwner.MASONC08)
    def test_cuj_codex_inference(self, cuj):
        """Scenario: configure through the recorder and complete a real Codex inference.

        Expected: Codex sends a Responses request for gpt-6-luna with the
        ug_e2e.providers.openai target header and receives its paired HTTP 200 response; its
        parent transcript contains a completed turn with a nonempty answer to the greeting prompt.
        """
        session, workspace, recorder = cuj
        published = workspace.config()
        claude_mps = _assert_cuj2_config(published)
        _assert_mps_catalog(workspace, claude_mps)
        _assert_mcp_services(workspace)

        recorder.configure_session(
            session,
            [
                "configure",
                "--skip-upgrade",
                "--disable-databricks-ai-tools",
            ],
        )
        _assert_configured_files(session, workspace.url, claude_mps)
        _assert_generated_mcp_listings(session)

        recorder.prepare_launch()
        marker = f"CUJ2-CODEX-{fresh_id()}"
        task = SimpleNamespace(prompt=_agent_prompt(marker), value=None)
        evidence = SessionEvidence(session.home, CODEX)
        checkpoint = recorder.checkpoint()
        with Terminal(session, "cuj2-codex", [CODEX]) as tui:
            tui.boot()
            tui.submit(task.prompt)
            tui.wait_until(lambda: evidence.completed(task), "completed Codex task")
            tui.exit_normally()

        request = recorder.expect_request(
            method="POST",
            path=INFERENCE_PATHS[CODEX],
            after=checkpoint,
            timeout=INFERENCE_WAIT_SECONDS,
        )
        _assert_inference_request(
            recorder,
            request,
            provider=MODEL_PROVIDER_SERVICE_FIXTURES[CODEX][0],
            model=MODEL_PROVIDER_SERVICE_FIXTURES[CODEX][1],
            marker=marker,
        )
        turn = evidence.completed(task)
        assert turn is not None, "No completed Codex answer matched the greeting prompt"
        session.record("cuj2-codex-evidence", {"marker": marker, **asdict(turn)})


class TestCuj2CopilotInference(_Cuj2Base):
    @pytest.mark.owner(test_owner=TestOwner.XI_DB)
    def test_cuj_copilot_inference(self, cuj):
        """Scenario: configure through the recorder and run a real Copilot CLI headless file task
        with no `--model`.

        Expected: Copilot starts on the managed default Haiku 5.5 of the selected MPS,
        and completes the task with the file's value. Its Messages requests that carry the task
        name the MPS in the provider header and ask for that model. Each reaches a non-empty
        HTTP 200, allowing only a verified native block-binding compatibility retry;
        no session registry is left.
        """
        session, workspace, recorder = cuj
        claude_mps = _assert_cuj2_config(workspace.config())
        recorder.configure_session(
            session, ["configure", "--skip-upgrade", "--disable-databricks-ai-tools"]
        )
        _assert_configured_files(session, workspace.url, claude_mps)

        mps_name, model = claude_mps
        task = FileTask(session)
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        result = session.run(COPILOT, "-p", task.prompt, *COPILOT_HEADLESS_FLAGS, timeout=240)
        task.assert_headless_answer(COPILOT, result)
        assert_completed_task_model(session, COPILOT, task.value, model)

        requests = [
            request
            for request in recorder.requests_after(checkpoint)
            if request.method == "POST"
            and request.path == INFERENCE_PATHS[CLAUDE]
            and task.filename.encode() in request.body
        ]
        assert requests, "No Copilot Messages request carried the task"
        for request in requests:
            assert request.headers[PROVIDER_HEADER] == mps_name, request.headers
            assert request.payload["model"] == model, request.payload
            served = served_inference_request(recorder, requests, request, COPILOT)
            assert_served(recorder, served, model)
        assert_no_session_registry_left(session)
        session.record("cuj2-copilot-evidence", {"task": task.filename, "requests": len(requests)})


class TestCuj2ClaudeSmartRouting(_Cuj2Base):
    @pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
    def test_cuj_claude_mps_smart_routing_header(self, cuj):
        """A managed MPS reaches the real router during a Claude TUI first prompt."""
        session, workspace, recorder = cuj
        claude_mps = _assert_cuj2_config(workspace.config())
        recorder.configure_session(
            session, ["configure", "--skip-upgrade", "--disable-databricks-ai-tools"]
        )
        _assert_configured_files(session, workspace.url, claude_mps)
        settings = {
            "SMART_ROUTER_CONFIG_VERSION": "first_prompt_and_subagent_no_orch_v0",
        }
        previous = {key: session.env.get(key) for key in settings}
        session.env.update(settings)
        try:
            recorder.prepare_launch()
            marker = f"CUJ2-CLAUDE-ROUTER-{fresh_id()}"
            task = SimpleNamespace(prompt=_agent_prompt(marker), value=None)
            evidence = SessionEvidence(session.home, CLAUDE)
            checkpoint = recorder.checkpoint()
            with Terminal(
                session,
                "cuj2-claude-router",
                [CLAUDE, "--", "--disallowedTools", "ScheduleWakeup,CronCreate"],
            ) as tui:
                tui.boot(timeout=150)
                tui.submit(task.prompt)
                tui.wait_until(lambda: evidence.completed(task), "completed Claude task")
                route = recorder.expect_request(method="POST", path=ROUTING_PATH, after=checkpoint)
                assert route.payload["task"]["prompt"] == task.prompt
                assert route.headers[PROVIDER_HEADER] == claude_mps[0]
                response = recorder.response_for(route)
                assert response.status_code == 200
                selections = response.payload["route_selection"]
                assert len(selections) == 1, selections
                selected = selections[0]["route_option"]
                assert selected in route.payload["route_options"], selected
                assert selected["harness"] == CLAUDE, selected
                request = _served_marker_request(recorder, checkpoint, CLAUDE, marker)
                _assert_inference_request(
                    recorder,
                    request,
                    provider=claude_mps[0],
                    model=selected["model"],
                    marker=marker,
                )

                child = FileTask(session)
                child.prompt = child.delegate_prompt
                checkpoint = recorder.checkpoint()
                tui.submit(child.prompt)
                tui.wait_until(
                    lambda: (
                        child.completed(session, CLAUDE, child=True)
                        and child.completed(session, CLAUDE)
                    ),
                    "completed native subagent task and parent reply",
                )
                routes = [
                    request
                    for request in recorder.requests_after(checkpoint)
                    if request.method == "POST"
                    and request.path == ROUTING_PATH
                    and child.filename in request.payload.get("task", {}).get("prompt", "")
                ]
                assert routes, "No route request matched the delegated task"
                for route in routes:
                    assert route.headers[PROVIDER_HEADER] == claude_mps[0]
                    assert recorder.response_for(route).status_code == 200
                tui.wait_for_background_tasks()
                tui.exit_normally()
        finally:
            for key, value in previous.items():
                if value is None:
                    session.env.pop(key, None)
                else:
                    session.env[key] = value


class TestCuj2ClaudeInference(_Cuj2Base):
    @pytest.mark.owner(test_owner=TestOwner.MASONC08)
    def test_cuj_claude_inference(self, cuj):
        """Scenario: configure through the recorder and complete a real Claude inference.

        Expected: Claude sends a Messages request for Haiku 5.5 with the
        selected provider header and receives its paired HTTP 200 response; its
        parent transcript contains a completed turn with a nonempty answer to the greeting prompt.
        """
        session, workspace, recorder = cuj
        published = workspace.config()
        claude_mps = _assert_cuj2_config(published)
        _assert_mps_catalog(workspace, claude_mps)
        _assert_mcp_services(workspace)

        recorder.configure_session(
            session,
            [
                "configure",
                "--skip-upgrade",
                "--disable-databricks-ai-tools",
            ],
        )
        _assert_configured_files(session, workspace.url, claude_mps)
        _assert_generated_mcp_listings(session)

        recorder.prepare_launch()
        marker = f"CUJ2-CLAUDE-{fresh_id()}"
        task = SimpleNamespace(prompt=_agent_prompt(marker), value=None)
        evidence = SessionEvidence(session.home, CLAUDE)
        checkpoint = recorder.checkpoint()
        with Terminal(session, "cuj2-claude", [CLAUDE]) as tui:
            tui.boot()
            tui.submit(task.prompt)
            tui.wait_until(lambda: evidence.completed(task), "completed Claude task")
            tui.exit_normally()

        recorder.expect_request(
            method="POST",
            path=INFERENCE_PATHS[CLAUDE],
            after=checkpoint,
            timeout=INFERENCE_WAIT_SECONDS,
        )
        request = _served_marker_request(recorder, checkpoint, CLAUDE, marker)
        _assert_inference_request(
            recorder,
            request,
            provider=claude_mps[0],
            model=claude_mps[1],
            marker=marker,
        )
        turn = evidence.completed(task)
        assert turn is not None, "No completed Claude answer matched the greeting prompt"
        session.record("cuj2-claude-evidence", {"marker": marker, **asdict(turn)})
