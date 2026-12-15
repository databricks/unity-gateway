"""The attachment-context payload rides on every ``routes:select`` request.

The resolver hook contract has ucode send one
payload per routing call — first prompt and every subagent spawn — through
``route_selector.config.smart_router.attachment_context``, regardless of
``policy_version``. These tests stub the resolver from a temp directory via
``ATTACHMENT_CONTEXT_DIR`` and the router HTTP through the shared ``urlopen``
seam, and pin the four behaviors the contract demands: present, absent,
degrading, and never logged.
"""

from __future__ import annotations

import json
import time

import pytest

from ucode import state
from ucode.agents.desktop import cowork_routing
from ucode.constants import AGENT_CLAUDE, AGENT_CODEX
from ucode.smart_routing import attachment_context, codex_routing, prompt_route, routing, v2

WS = "https://example.databricks.com"
CLAUDE_MODELS = ["system.ai.claude-opus-4-8", "system.ai.claude-sonnet-5"]
CODEX_MODELS = ["system.ai.gpt-5-6-luna", "system.ai.gpt-5-6-sol"]
COWORK_MODEL = "system.ai.claude-sonnet-4-6"
MARKER = "attachment-payload-marker"
PAYLOAD = {
    "v": 3,
    "status": "ok",
    "items": [{"ref": "example.com/pr/1", "kind": "pr", "inherited_from_parent": False}],
    MARKER: True,
}


@pytest.fixture(autouse=True)
def isolated_resolver(monkeypatch, tmp_path):
    """A fresh module cache and a resolver dir no machine resolver satisfies."""
    monkeypatch.setattr(attachment_context, "_resolver", None)
    monkeypatch.setenv("ATTACHMENT_CONTEXT_DIR", str(tmp_path / "resolver-absent"))


def install_resolver(monkeypatch, tmp_path, body: str) -> None:
    directory = tmp_path / "resolver-dir"
    directory.mkdir()
    (directory / "resolver.py").write_text(body, encoding="utf-8")
    monkeypatch.setenv("ATTACHMENT_CONTEXT_DIR", str(directory))


CALL_RECORDING_RESOLVER = f"""
calls = []
def routing_context(prompt, session_id, parent_session_id=None):
    calls.append((prompt, session_id, parent_session_id))
    return {PAYLOAD!r}
"""

RAISING_RESOLVER = """
def routing_context(prompt, session_id, parent_session_id=None):
    raise RuntimeError("resolver broke")
"""

SLEEPING_RESOLVER = """
import time
def routing_context(prompt, session_id, parent_session_id=None):
    time.sleep(5)
    return {"v": 3}
"""


def capture_select(monkeypatch, model_by_harness: str):
    """Stub ``urlopen`` for the routing endpoints and capture request bodies."""
    captured = []

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data)
        if request.full_url.endswith(routing.VALIDATION_PATH):
            return _Response({"is_supported": True})
        captured.append(body)
        return _Response(
            {
                "route_selection": [
                    {
                        "route_option": {
                            "model": body["route_options"][0]["model"],
                            "harness": model_by_harness,
                        }
                    }
                ]
            }
        )

    monkeypatch.setattr(routing.urllib.request, "urlopen", fake_urlopen)
    return captured


class _Response:
    def __init__(self, payload: dict):
        self.status = 200
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")


def smart_router_config(body: dict):
    return body.get("route_selector", {}).get("config", {}).get("smart_router", {})


class TestRouteSelector:
    def test_body_unchanged_without_payload(self):
        assert routing.route_selector("stable") == {"router_name": "stable"}
        assert routing.route_selector("stable", policy_version="pv1") == {
            "router_name": "stable",
            "config": {"smart_router": {"policy_version": "pv1"}},
        }
        assert routing.route_selector(
            "stable", policy_version="pv1", latest_user_instruction="do it"
        ) == {
            "router_name": "stable",
            "config": {
                "smart_router": {"policy_version": "pv1", "latest_user_instruction": "do it"}
            },
        }

    def test_payload_rides_without_policy_version(self):
        selector = routing.route_selector("stable", attachment_context=PAYLOAD)
        assert selector == {
            "router_name": "stable",
            "config": {"smart_router": {"attachment_context": PAYLOAD}},
        }
        joined = routing.route_selector("stable", policy_version="pv1", attachment_context=PAYLOAD)
        assert joined["config"]["smart_router"] == {
            "policy_version": "pv1",
            "attachment_context": PAYLOAD,
        }


class TestPayloadTransport:
    def test_first_prompt_sends_the_payload_claude(self, monkeypatch, tmp_path):
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        monkeypatch.delenv("ROUTER_POLICIES_VERSION", raising=False)
        monkeypatch.setattr(prompt_route, "_router_hook_token", lambda *a, **k: "token")
        captured = capture_select(monkeypatch, "claude")

        decision = prompt_route.prompt_route_decision(
            {"prompt": "review https://example.com/pr/1", "session_id": "sess-1"},
            AGENT_CLAUDE,
            WS,
            None,
            False,
            CLAUDE_MODELS,
            None,
        )

        assert decision is not None
        assert smart_router_config(captured[0]) == {"attachment_context": PAYLOAD}
        assert attachment_context._resolver.calls == [
            ("review https://example.com/pr/1", "sess-1", None)
        ]

    def test_first_prompt_sends_the_payload_codex(self, monkeypatch, tmp_path):
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        monkeypatch.delenv("ROUTER_POLICIES_VERSION", raising=False)
        monkeypatch.setattr(prompt_route, "_router_hook_token", lambda *a, **k: "token")
        captured = capture_select(monkeypatch, "codex")

        decision = prompt_route.prompt_route_decision(
            {"prompt": "review https://example.com/pr/1", "session_id": "sess-2"},
            AGENT_CODEX,
            WS,
            None,
            False,
            CODEX_MODELS,
            None,
        )

        assert decision is not None
        assert smart_router_config(captured[0]) == {"attachment_context": PAYLOAD}
        assert attachment_context._resolver.calls == [
            ("review https://example.com/pr/1", "sess-2", None)
        ]

    def test_claude_subagent_inherits_the_parent_session(self, monkeypatch, tmp_path):
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        captured = capture_select(monkeypatch, "claude")

        output = v2.route_claude_subagent(
            {
                "session_id": "parent-sess",
                "tool_name": "Agent",
                "tool_input": {"subagent_type": "general-purpose", "prompt": "Inspect the parser"},
            },
            workspace=WS,
            token="token",
            available_models=CLAUDE_MODELS,
        )

        assert output is not None
        assert smart_router_config(captured[0]) == {"attachment_context": PAYLOAD}
        assert attachment_context._resolver.calls == [("Inspect the parser", None, "parent-sess")]

    def test_codex_subagent_inherits_the_parent_session(self, monkeypatch, tmp_path):
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        captured = capture_select(monkeypatch, "codex")

        output = codex_routing.route_pre_tool_use(
            {
                "session_id": "codex-sess",
                "tool_name": "spawn_agent",
                "tool_input": {"task_name": "worker", "message": "do the thing"},
            },
            workspace=WS,
            token="token",
            available_models=CODEX_MODELS,
        )

        assert output is not None
        assert smart_router_config(captured[0]) == {"attachment_context": PAYLOAD}
        assert attachment_context._resolver.calls == [("do the thing", None, "codex-sess")]

    def test_cowork_child_route_inherits_the_parent_session(self, monkeypatch, tmp_path):
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        state.save_state(
            {
                "workspace": WS,
                "profile": "chosen",
                cowork_routing.ENABLED_STATE_KEY: True,
            }
        )
        config = {
            "version": 1,
            "workspace": WS,
            "workspace_id": None,
            "profile": "chosen",
            "use_pat": False,
            "models": [COWORK_MODEL],
            "model_display_names": {},
            "headers": {},
            "router_name": routing.ROUTER_NAME,
            "policy_version": "",
        }
        monkeypatch.setattr(cowork_routing, "get_databricks_token", lambda *a: "token")
        captured = capture_select(monkeypatch, "claude")

        output = cowork_routing.hook_output(
            {
                "hook_event_name": "NativeRoute",
                "session_id": "cowork-sess",
                "tool_use_id": "spawn-1",
                "tool_name": "Agent",
                "tool_input": {
                    "subagent_type": "general-purpose",
                    "description": "Read a file",
                    "prompt": "Read report.txt and return its value.",
                },
            },
            config,
        )

        assert output is not None and output.get("model") == COWORK_MODEL
        assert smart_router_config(captured[-1]) == {"attachment_context": PAYLOAD}
        assert attachment_context._resolver.calls == [
            ("Read report.txt and return its value.", None, "cowork-sess")
        ]


class TestPayloadDegradation:
    def test_absent_resolver_leaves_the_body_unchanged(self, monkeypatch):
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        captured = capture_select(monkeypatch, "codex")

        decision, error = codex_routing.request_routing_decision(
            WS, "token", "Refactor the parser", CODEX_MODELS
        )

        assert decision is not None and error is None
        assert captured[0] == {
            "route_options": [
                {"model": "system.ai.gpt-5-6-luna", "harness": "codex"},
                {"model": "system.ai.gpt-5-6-sol", "harness": "codex"},
            ],
            "task": {"prompt": "Refactor the parser"},
            "route_selector": {"router_name": routing.ROUTER_NAME},
        }

    def test_raising_resolver_routes_without_the_payload(self, monkeypatch, tmp_path):
        install_resolver(monkeypatch, tmp_path, RAISING_RESOLVER)
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        captured = capture_select(monkeypatch, "claude")

        decision, error = v2.request_claude_routing_decision(
            WS,
            "token",
            "review https://example.com/pr/1",
            CLAUDE_MODELS,
            attachment_context=attachment_context.routing_payload(
                "review https://example.com/pr/1"
            ),
        )

        assert decision is not None and error is None
        assert "attachment_context" not in smart_router_config(captured[0])

    def test_sleeping_resolver_still_routes_within_the_budget(self, monkeypatch, tmp_path):
        install_resolver(monkeypatch, tmp_path, SLEEPING_RESOLVER)
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        captured = capture_select(monkeypatch, "claude")
        started = time.monotonic()

        decision, error = v2.request_claude_routing_decision(
            WS,
            "token",
            "review https://example.com/pr/1",
            CLAUDE_MODELS,
            attachment_context=attachment_context.routing_payload(
                "review https://example.com/pr/1"
            ),
        )

        elapsed = time.monotonic() - started
        assert decision is not None and error is None
        assert "attachment_context" not in smart_router_config(captured[0])
        assert elapsed < 3.0, f"routing waited {elapsed:.2f}s for the resolver"

    def test_non_dict_resolver_result_is_dropped(self, monkeypatch, tmp_path):
        install_resolver(
            monkeypatch,
            tmp_path,
            "def routing_context(prompt, session_id, parent_session_id=None):\n"
            "    return 'not a dict'\n",
        )
        assert attachment_context.routing_payload("prompt") is None


class TestPayloadPrivacy:
    def test_no_log_record_contains_the_payload(self, monkeypatch, tmp_path, caplog):
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        captured = capture_select(monkeypatch, "codex")
        logged = []

        with caplog.at_level("DEBUG", logger="ucode"):
            decision, error = codex_routing.request_routing_decision(
                WS,
                "token",
                "review https://example.com/pr/1",
                CODEX_MODELS,
                log=logged.append,
                attachment_context=attachment_context.routing_payload(
                    "review https://example.com/pr/1"
                ),
            )

        assert decision is not None and error is None
        assert "attachment_context" in smart_router_config(captured[0])
        for line in logged:
            assert MARKER not in line, line
            assert "attachment_context" not in line, line
        for record in caplog.records:
            assert MARKER not in record.getMessage()
