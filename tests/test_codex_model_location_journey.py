"""Journey: Codex launched with a model location routes subagents and first prompts to its own ids.

Scenario: `ug codex --model-location system.ai --enable-smart-routing` writes Codex's model list
from `system.ai`, and the router then picks a GPT model for a subagent spawn (and for the first
prompt). The launch hands those routes the same location, so the spawn/switch id must be the
`system.ai.*` id that Codex's list shows.
Expected: the router-selected model id on each path is a visible (`list`) entry of Codex's model
list. The bundled-catalog slug mapping is covered by the unit tests in `test_codex_routing.py`.

The gateway is a local HTTP fake of `routes:select` that picks the first offered GPT option. Codex's
list is the real `build_codex_catalog` output over a fake bundled catalog, since no Codex binary runs.
"""

from __future__ import annotations

import json
import shlex
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from typer.testing import CliRunner

from ucode import cli
from ucode.agents import codex_catalog as catalog
from ucode.smart_routing import codex_first_prompt_util, session_env
from ucode.smart_routing.codex_hooks import merge_pre_tool_use_hooks
from ucode.smart_routing.routing import ROUTING_PATH

MODEL_LOCATION = "system.ai"
MODELS = ["system.ai.gpt-6-1-terra", "system.ai.glm-5-2"]
PROMPT = "Review the scheduler change."


def _bundled_model(slug: str) -> dict:
    return {
        "slug": slug,
        "display_name": slug,
        "base_instructions": f"Prompt for {slug}",
        "model_messages": {"instructions_template": f"Template for {slug}"},
        "tool_mode": None,
        "input_modalities": ["text", "image"],
        "context_window": 272000,
        "priority": 99,
        "visibility": "list",
        "supported_reasoning_levels": [
            {"effort": "low", "description": "Low reasoning"},
            {"effort": "medium", "description": "Medium reasoning"},
        ],
        "default_reasoning_level": "medium",
    }


BUNDLED = [_bundled_model("gpt-6.1-terra"), _bundled_model("gpt-5.6-luna")]


def _codex_visible_slugs(names: list[str]) -> set[str]:
    """The model ids Codex's model list shows for a launch whose catalog is built from ``names``."""
    built = catalog.build_codex_catalog(BUNDLED, names)["models"]
    return {model["slug"] for model in built if model["visibility"] == "list"}


class _FakeGateway:
    """Serves `routes:select`, picks the first offered GPT option, and records each request."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                gateway.requests.append(body)
                if self.path != ROUTING_PATH:
                    self.send_error(404)
                    return
                offered = [option for option in body["route_options"] if "gpt" in option["model"]]
                pick = offered[0]
                reply = {
                    "route_selection": [
                        {
                            "route_option": {"model": pick["model"], "harness": pick["harness"]},
                            "params": {},
                        }
                    ],
                    "rationale": "A GPT model fits this task.",
                }
                data = json.dumps(reply).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> _FakeGateway:
        self.thread.start()
        return self

    def __exit__(self, *args) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def routing_env(tmp_path, monkeypatch):
    """Smart routing on for a Codex launch, with a fresh session and bearer token."""
    controls = tmp_path / "controls.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.setenv("DATABRICKS_BEARER", "launch-token")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    return controls


def _launch_state(gateway_url: str, model_location: str | None) -> dict:
    """The state `ug codex` launch hands to its hooks; the location is the launch's choice."""
    state: dict = {"workspace": gateway_url, "codex_models": list(MODELS)}
    if model_location:
        state["_codex_launch_parent_schema"] = model_location
    return state


def _spawn_hook_args(state: dict) -> list[str]:
    """The argv Codex runs for its PreToolUse spawn hook, after the ug executable."""
    [group] = merge_pre_tool_use_hooks([], state, available_models=MODELS)
    [hook] = group["hooks"]
    return shlex.split(hook["command"])[1:]


def test_subagent_spawn_model_is_in_codex_model_list_under_model_location(routing_env):
    """Scenario: `ug codex --model-location system.ai` routes a subagent spawn to a GPT model.
    Expected: the spawn's model is a `list` entry of Codex's model list built for `system.ai`.
    """
    with _FakeGateway() as gateway:
        args = _spawn_hook_args(_launch_state(gateway.url, MODEL_LOCATION))
        payload = {
            "session_id": "root-session",
            "tool_name": "multi_agent_v1__spawn_agent",
            "tool_input": {"task_name": "reviewer", "message": PROMPT},
        }

        result = CliRunner().invoke(cli.app, args, input=json.dumps(payload))

    assert result.exit_code == 0, result.output
    [request] = gateway.requests
    assert {option["model"] for option in request["route_options"]} == set(MODELS)
    spawn_model = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]["model"]
    assert spawn_model == "system.ai.gpt-6-1-terra"
    assert spawn_model in _codex_visible_slugs(MODELS)


def test_first_prompt_switch_model_is_in_codex_model_list_under_model_location(
    routing_env, tmp_path, monkeypatch
):
    """Scenario: the first prompt of the same launch is routed by the app-server route command.
    Expected: the printed model is a `list` entry of Codex's model list built for `system.ai`.
    """
    routing_file = tmp_path / "first-prompt-route.json"
    monkeypatch.setenv(codex_first_prompt_util.ROUTING_FILE_ENV_VAR, str(routing_file))
    # The first prompt is routed only when the full routing flag, not subagent-only, is on.
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "0")
    with _FakeGateway() as gateway:
        codex_first_prompt_util.write_routing_file(
            _launch_state(gateway.url, MODEL_LOCATION), MODELS
        )
        route = json.loads(routing_file.read_text())
        # The client runs the written command; ug's arguments start at the route subcommand.
        command = route["command"]
        command_args = command[command.index(codex_first_prompt_util.ROUTE_COMMAND) :]

        result = CliRunner().invoke(cli.app, command_args, input=PROMPT)

    assert result.exit_code == 0, result.output
    switch_model = result.stdout.strip()
    assert switch_model == "system.ai.gpt-6-1-terra"
    assert switch_model in _codex_visible_slugs(MODELS)
