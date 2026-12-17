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

import itertools
import json
import threading
import time

import pytest

from ucode import state
from ucode.agents.desktop import cowork_routing
from ucode.constants import (
    AGENT_CLAUDE,
    AGENT_CODEX,
)
from ucode.smart_routing import (
    attachment_context,
    codex_routing,
    orchestrator,
    prompt_route,
    routing,
    session_env,
    v2,
)

WS = "https://example.databricks.com"
CLAUDE_MODELS = ["system.ai.claude-opus-4-8", "system.ai.claude-sonnet-5"]
CODEX_MODELS = ["system.ai.gpt-5-6-luna", "system.ai.gpt-5-6-sol"]
COWORK_MODEL = "system.ai.claude-sonnet-4-6"
COWORK_CONFIG = {
    "revision": "subagent_orch_v3",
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
MARKER = "attachment-payload-marker"
PAYLOAD = {
    "v": 4,
    "status": "ok",
    "items": [{"ref": "example.com/pr/1", "kind": "pr", "inherited_from_parent": False}],
    MARKER: True,
}


@pytest.fixture(autouse=True)
def drain_resolver_threads(tmp_path):
    """Release and drain resolver threads a test abandoned before the next test loads one."""
    yield
    (tmp_path / "resolver-release").touch()
    for thread in threading.enumerate():
        if thread.name == "attachment-context-resolver":
            thread.join(2)


def recorded_calls(tmp_path):
    """The ``routing_context`` calls the recording resolver received, in order."""
    calls = tmp_path / "resolver-calls.jsonl"
    if not calls.exists():
        return []
    return [tuple(json.loads(line)) for line in calls.read_text("utf-8").splitlines()]


def install_resolver(monkeypatch, tmp_path, body: str) -> None:
    directory = tmp_path / "resolver-dir"
    directory.mkdir()
    calls = repr(str(tmp_path / "resolver-calls.jsonl"))
    release = repr(str(tmp_path / "resolver-release"))
    body = body.replace("CALLS_PATH", calls).replace("RELEASE_PATH", release)
    (directory / "resolver.py").write_text(body, encoding="utf-8")
    monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(directory))


@pytest.fixture(autouse=True)
def _capable_revision(monkeypatch):
    """A revision that sends attachment context; nothing else changes.

    The explicit full-capability revision is used, not the default: the
    default carries no attachment capability.
    """
    monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v3")


CALL_RECORDING_RESOLVER = f"""
import json
def routing_context(prompt, session_id, parent_session_id=None):
    with open(CALLS_PATH, "a", encoding="utf-8") as calls:
        calls.write(json.dumps([prompt, session_id, parent_session_id]) + "\\n")
    return {PAYLOAD!r}
"""

RAISING_RESOLVER = """
def routing_context(prompt, session_id, parent_session_id=None):
    raise RuntimeError("resolver broke")
"""

# These block until the test creates the release file, so a test can tell
# routing finished first without timing it.
SLEEPING_RESOLVER = """
import os, time
def routing_context(prompt, session_id, parent_session_id=None):
    deadline = time.monotonic() + 5
    while not os.path.exists(RELEASE_PATH) and time.monotonic() < deadline:
        time.sleep(0.01)
    return {"v": 4}
"""

SLOW_IMPORT_RESOLVER = """
import os, time
deadline = time.monotonic() + 5
while not os.path.exists(RELEASE_PATH) and time.monotonic() < deadline:
    time.sleep(0.01)
def routing_context(prompt, session_id, parent_session_id=None):
    return {"v": 4}
"""


class _Captured(list):
    """Captured ``routes:select`` bodies, with each request's timeout in ``timeouts``."""

    def __init__(self) -> None:
        super().__init__()
        self.timeouts: list[float | None] = []


def capture_select(monkeypatch, model_by_harness: str):
    """Stub ``urlopen`` for the routing endpoints and capture request bodies."""
    captured = _Captured()

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data)
        if request.full_url.endswith(routing.VALIDATION_PATH):
            return _Response({"is_supported": True})
        captured.append(body)
        captured.timeouts.append(timeout)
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
        assert recorded_calls(tmp_path) == [("review https://example.com/pr/1", "sess-1", None)]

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
        assert recorded_calls(tmp_path) == [("review https://example.com/pr/1", "sess-2", None)]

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
        assert recorded_calls(tmp_path) == [("Inspect the parser", None, "parent-sess")]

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
        assert recorded_calls(tmp_path) == [("do the thing", None, "codex-sess")]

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
        config = dict(COWORK_CONFIG)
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
        assert recorded_calls(tmp_path) == [
            ("Read report.txt and return its value.", None, "cowork-sess")
        ]


def claude_first_prompt(monkeypatch):
    """Route one Claude first prompt through the real hook and return the request body."""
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
    return captured[0]


class TestPayloadDegradation:
    def test_a_revision_without_attachment_context_sends_nothing(self, monkeypatch, tmp_path):
        """A session whose revision does not enable attachment context sends no payload.

        The capability is revision-scoped: every _v0 preset and the default keep
        their behavior, and their routing requests carry no attachment payload
        even with a resolver installed.
        """
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v0")
        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" not in smart_router_config(body)
        assert recorded_calls(tmp_path) == []

    def test_absent_resolver_leaves_the_body_unchanged(self, monkeypatch):
        body = claude_first_prompt(monkeypatch)

        assert body["route_selector"] == {"router_name": routing.ROUTER_NAME}

    def test_routing_off_sends_nothing_and_runs_no_resolver(self, monkeypatch, tmp_path):
        """A session with routing off sends no request and runs no resolver.

        The payload only rides a routes:select, so routing off is the hard
        outer boundary of the privacy contract: the prompt hook makes no router
        call at all, and the user-owned resolver never receives the prompt.
        """
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        captured = capture_select(monkeypatch, "claude")
        # A capable revision, so only routing off keeps the resolver away.
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v3")
        for flag in (v2.ENABLE_SMART_ROUTING_ENV_VAR, v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR):
            monkeypatch.setenv(flag, "0")
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "1")
        output = orchestrator.hook_output(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "s1",
                "turn_id": "turn1",
                "prompt": "review https://example.com/pr/1",
            },
            agent=AGENT_CLAUDE,
            launch={"host": WS, "models": CLAUDE_MODELS},
        )
        assert output is not None
        assert captured == []
        assert recorded_calls(tmp_path) == []

    def test_raising_resolver_routes_without_the_payload(self, monkeypatch, tmp_path):
        install_resolver(monkeypatch, tmp_path, RAISING_RESOLVER)

        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" not in smart_router_config(body)

    @pytest.mark.parametrize(
        "resolver", [SLEEPING_RESOLVER, SLOW_IMPORT_RESOLVER], ids=["slow-call", "slow-import"]
    )
    def test_slow_resolver_routes_within_the_budget(self, monkeypatch, tmp_path, resolver):
        install_resolver(monkeypatch, tmp_path, resolver)
        monkeypatch.setattr(attachment_context, "RESOLVER_JOIN_S", 0.1)

        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" not in smart_router_config(body)
        # The resolver is still blocked, so routing did not wait for it to finish.
        assert any(t.name == "attachment-context-resolver" for t in threading.enumerate())

    @pytest.mark.parametrize(
        "resolver", [SLEEPING_RESOLVER, SLOW_IMPORT_RESOLVER], ids=["hung-call", "hung-import"]
    )
    def test_hung_resolver_does_not_stack_threads(self, monkeypatch, tmp_path, resolver):
        install_resolver(monkeypatch, tmp_path, resolver)
        monkeypatch.setattr(attachment_context, "RESOLVER_JOIN_S", 0.1)

        assert attachment_context.routing_payload("first", agent=AGENT_CODEX) is None
        assert attachment_context.routing_payload("second", agent=AGENT_CODEX) is None
        assert attachment_context.routing_payload("third", agent=AGENT_CODEX) is None

        alive = [t for t in threading.enumerate() if t.name == "attachment-context-resolver"]
        assert len(alive) == 1

    @pytest.mark.parametrize(
        "result",
        [
            "'not a dict'",
            "{'items': {1, 2}}",
            "{'score': float('nan')}",
            "{'blob': 'x' * 200_000}",
            "__import__('functools').reduce(lambda inner, _: {'a': inner}, range(100_000), {})",
            "type('Broken', (dict,), {'items': lambda self: 1 / 0})({'a': 1})",
        ],
        ids=["not-a-dict", "set", "nan", "oversized", "deeply-nested", "raising-items"],
    )
    def test_payload_that_is_not_plain_json_is_dropped(self, monkeypatch, tmp_path, result):
        install_resolver(
            monkeypatch,
            tmp_path,
            "def routing_context(prompt, session_id, parent_session_id=None):\n"
            f"    return {result}\n",
        )

        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" not in smart_router_config(body)

    def test_slow_resolver_never_takes_the_routing_requests_time(self, monkeypatch, tmp_path):
        install_resolver(monkeypatch, tmp_path, SLEEPING_RESOLVER)
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        monkeypatch.delenv("ROUTER_POLICIES_VERSION", raising=False)
        monkeypatch.setattr(prompt_route, "_router_hook_token", lambda *a, **k: "token")
        # The hook has only a little more than the request's reserve left.
        monkeypatch.setattr(
            prompt_route,
            "_routing_deadline",
            lambda started: time.monotonic() + prompt_route.MIN_ROUTE_REQUEST_S + 0.05,
        )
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
        assert len(captured) == 1
        assert "attachment_context" not in smart_router_config(captured[0])


class TestSpawnTimeouts:
    def route_spawn(self, path, monkeypatch):
        """Route one spawn on ``path``; return its captured requests and base timeout."""
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        if path == "claude":
            captured = capture_select(monkeypatch, "claude")
            v2.route_claude_subagent(
                {
                    "session_id": "parent-sess",
                    "tool_name": "Agent",
                    "tool_input": {"subagent_type": "general-purpose", "prompt": "Inspect it"},
                },
                workspace=WS,
                token="token",
                available_models=CLAUDE_MODELS,
            )
            return captured, v2.CLAUDE_ROUTE_SELECTION_TIMEOUT_S
        if path == "codex":
            captured = capture_select(monkeypatch, "codex")
            codex_routing.route_pre_tool_use(
                {
                    "session_id": "codex-sess",
                    "tool_name": "spawn_agent",
                    "tool_input": {"task_name": "worker", "message": "do the thing"},
                },
                workspace=WS,
                token="token",
                available_models=CODEX_MODELS,
            )
            return captured, codex_routing.REQUEST_TIMEOUT_S
        state.save_state(
            {"workspace": WS, "profile": "chosen", cowork_routing.ENABLED_STATE_KEY: True}
        )
        monkeypatch.setattr(cowork_routing, "get_databricks_token", lambda *a: "token")
        captured = capture_select(monkeypatch, "claude")
        cowork_routing.hook_output(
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
            dict(COWORK_CONFIG),
        )
        return captured, cowork_routing.ROUTE_TIMEOUT_SECONDS

    @pytest.mark.parametrize("path", ["claude", "codex", "cowork"])
    def test_slow_resolver_time_comes_out_of_the_request_timeout(self, monkeypatch, tmp_path, path):
        install_resolver(monkeypatch, tmp_path, SLEEPING_RESOLVER)
        monkeypatch.setattr(attachment_context, "RESOLVER_JOIN_S", 0.2)

        captured, base = self.route_spawn(path, monkeypatch)

        assert len(captured) == 1
        assert "attachment_context" not in smart_router_config(captured[0])
        # Slack for Windows' ~15.6 ms clock tick: the 0.2 s sleep can measure ~0.188 s,
        # while an unsubtracted timeout would sit at base and still fail this bound.
        assert captured.timeouts[0] <= base - 0.15


class TestFirstPromptTimeouts:
    @pytest.mark.parametrize("path", ["claude-pty", "codex-interposer", "codex-app-server"])
    def test_slow_resolver_time_comes_out_of_the_request_timeout(self, monkeypatch, tmp_path, path):
        from ucode.smart_routing import codex_first_prompt_util, codex_interposer

        install_resolver(monkeypatch, tmp_path, SLEEPING_RESOLVER)
        monkeypatch.setattr(attachment_context, "RESOLVER_JOIN_S", 0.2)
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        monkeypatch.delenv("ROUTER_POLICIES_VERSION", raising=False)
        prompt = "review https://example.com/pr/1"
        if path == "claude-pty":
            captured = capture_select(monkeypatch, "claude")
            v2._route_claude_prompt(
                {"workspace": WS}, "token", prompt, CLAUDE_MODELS, session_id="sess-9"
            )
            base = v2.CLAUDE_ROUTE_SELECTION_TIMEOUT_S
        elif path == "codex-interposer":
            captured = capture_select(monkeypatch, "codex")
            route = codex_interposer._first_turn_route_decision(
                WS, lambda: "token", CODEX_MODELS, log=lambda _line: None
            )
            route(prompt, "thread-1")
            base = codex_routing.REQUEST_TIMEOUT_S
        else:
            captured = capture_select(monkeypatch, "codex")
            monkeypatch.setattr(
                codex_first_prompt_util, "first_prompt_routing_enabled", lambda *a, **k: True
            )
            monkeypatch.setattr(codex_first_prompt_util, "_log", lambda _message: None)
            codex_first_prompt_util.route(
                prompt, workspace=WS, token=lambda: "token", available_models=CODEX_MODELS
            )
            base = codex_routing.REQUEST_TIMEOUT_S

        assert len(captured) == 1
        assert "attachment_context" not in smart_router_config(captured[0])
        # Slack for Windows' ~15.6 ms clock tick: the 0.2 s sleep can measure ~0.188 s,
        # while an unsubtracted timeout would sit at base and still fail this bound.
        assert captured.timeouts[0] <= base - 0.15


class TestResolverModule:
    def test_resolver_output_never_reaches_the_hook_streams(self, monkeypatch, tmp_path, capfd):
        install_resolver(
            monkeypatch,
            tmp_path,
            "import sys\nprint('resolver-noise at import')\n"
            "def routing_context(prompt, session_id, parent_session_id=None):\n"
            "    print('resolver-noise at call')\n"
            "    sys.stderr.write('resolver-noise on stderr')\n"
            "    return {'v': 4}\n",
        )

        body = claude_first_prompt(monkeypatch)
        print("hook output")

        out, err = capfd.readouterr()
        assert smart_router_config(body).get("attachment_context") == {"v": 4}
        assert "resolver-noise" not in out + err
        assert "hook output" in out

    def test_resolver_module_is_importable_by_name(self, monkeypatch, tmp_path):
        # pickle, like dataclasses and typing, finds a class through sys.modules.
        install_resolver(
            monkeypatch,
            tmp_path,
            "import pickle\nfrom dataclasses import asdict, dataclass\n"
            "@dataclass\nclass Item:\n    ref: str\n"
            "def routing_context(prompt, session_id, parent_session_id=None):\n"
            "    item = pickle.loads(pickle.dumps(Item('example.com/pr/1')))\n"
            "    return {'items': [asdict(item)]}\n",
        )

        body = claude_first_prompt(monkeypatch)

        assert smart_router_config(body).get("attachment_context") == {
            "items": [{"ref": "example.com/pr/1"}]
        }


class TestInterposerSession:
    def test_first_turn_resolves_with_the_thread_id(self, monkeypatch, tmp_path):
        from ucode.smart_routing import codex_interposer

        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        captured = capture_select(monkeypatch, "codex")
        route = codex_interposer._first_turn_route_decision(
            WS, lambda: "token", CODEX_MODELS, log=lambda _line: None
        )

        decision, error = route("review https://example.com/pr/1", "thread-1")

        assert decision is not None and error is None
        assert smart_router_config(captured[0]).get("attachment_context") == PAYLOAD
        assert recorded_calls(tmp_path) == [("review https://example.com/pr/1", "thread-1", None)]


class TestFirstPromptEntryPoints:
    def test_claude_launch_first_prompt_sends_the_payload(self, monkeypatch, tmp_path):
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        monkeypatch.delenv("ROUTER_POLICIES_VERSION", raising=False)
        captured = capture_select(monkeypatch, "claude")

        decision = v2._route_claude_prompt(
            {"workspace": WS},
            "token",
            "review https://example.com/pr/1",
            CLAUDE_MODELS,
            session_id="sess-9",
        )

        assert decision is not None
        assert smart_router_config(captured[0]) == {"attachment_context": PAYLOAD}
        assert recorded_calls(tmp_path) == [("review https://example.com/pr/1", "sess-9", None)]

    def test_codex_app_server_first_prompt_sends_the_payload(self, monkeypatch, tmp_path):
        from ucode.smart_routing import codex_first_prompt_util

        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.delenv("SMART_ROUTER_NAME", raising=False)
        monkeypatch.delenv("ROUTER_POLICIES_VERSION", raising=False)
        monkeypatch.setattr(
            codex_first_prompt_util, "first_prompt_routing_enabled", lambda *a, **k: True
        )
        monkeypatch.setattr(codex_first_prompt_util, "_log", lambda _message: None)
        captured = capture_select(monkeypatch, "codex")

        model = codex_first_prompt_util.route(
            "review https://example.com/pr/1",
            workspace=WS,
            token=lambda: "token",
            available_models=CODEX_MODELS,
        )

        assert model is not None
        assert smart_router_config(captured[0]) == {"attachment_context": PAYLOAD}
        assert recorded_calls(tmp_path) == [("review https://example.com/pr/1", None, None)]


class TestPayloadPrivacy:
    @pytest.mark.parametrize("opt_out", ["0", "off"])
    def test_claude_subagent_exported_opt_out_runs_no_resolver(
        self, monkeypatch, tmp_path, opt_out
    ):
        """The exported off value keeps an installed resolver off a capable revision.

        The tombstone is read before any capability, so the user-owned resolver
        never sees the spawn prompt and the request carries no payload.
        """
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT", opt_out)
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
        assert "attachment_context" not in smart_router_config(captured[0])
        assert recorded_calls(tmp_path) == []

    @pytest.mark.parametrize("opt_out", ["0", "off"])
    def test_codex_spawn_exported_opt_out_runs_no_resolver(self, monkeypatch, tmp_path, opt_out):
        """The exported off value keeps an installed resolver off a capable revision."""
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT", opt_out)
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
        assert "attachment_context" not in smart_router_config(captured[0])
        assert recorded_calls(tmp_path) == []

    @pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
    def test_session_control_opt_out_never_runs_the_resolver(self, monkeypatch, tmp_path, agent):
        """A stored off value in the session controls opts out, like an exported one.

        The gate reads the effective session environment, so a session that
        turned the resolver off through its controls keeps the resolver off a
        capable revision.
        """
        controls = tmp_path / "env.json"
        controls.write_text(json.dumps({"ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT": "0"}))
        monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        captured = capture_select(monkeypatch, "claude" if agent == AGENT_CLAUDE else "codex")

        if agent == AGENT_CLAUDE:
            output = v2.route_claude_subagent(
                {
                    "session_id": "parent-sess",
                    "tool_name": "Agent",
                    "tool_input": {
                        "subagent_type": "general-purpose",
                        "prompt": "Inspect the parser",
                    },
                },
                workspace=WS,
                token="token",
                available_models=CLAUDE_MODELS,
            )
        else:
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
        assert "attachment_context" not in smart_router_config(captured[0])
        assert recorded_calls(tmp_path) == []

    @pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
    def test_session_on_never_overrides_an_exported_opt_out(self, monkeypatch, tmp_path, agent):
        """A stored true value cannot hide the exported off value."""
        controls = tmp_path / "env.json"
        controls.write_text(json.dumps({"ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT": "1"}))
        monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT", "0")
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v3")
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        captured = capture_select(monkeypatch, "claude" if agent == AGENT_CLAUDE else "codex")

        if agent == AGENT_CLAUDE:
            output = v2.route_claude_subagent(
                {
                    "session_id": "parent-sess",
                    "tool_name": "Agent",
                    "tool_input": {
                        "subagent_type": "general-purpose",
                        "prompt": "Inspect the parser",
                    },
                },
                workspace=WS,
                token="token",
                available_models=CLAUDE_MODELS,
            )
        else:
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
        assert "attachment_context" not in smart_router_config(captured[0])
        assert recorded_calls(tmp_path) == []

    def test_unreadable_session_controls_fail_closed(self, monkeypatch, tmp_path):
        """Controls that cannot be read may hold the opt-out, so no prompt reaches the resolver."""
        controls = tmp_path / "env.json"
        controls.write_text("{not json")
        monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        captured = capture_select(monkeypatch, "claude")
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v3")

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
        assert "attachment_context" not in smart_router_config(captured[0])
        assert recorded_calls(tmp_path) == []

    @pytest.mark.parametrize(
        ("flag", "sent"), [("1", True), ("", False)], ids=["legacy-opt-in", "no-opt-in"]
    )
    def test_no_selector_keeps_the_legacy_opt_in(self, monkeypatch, tmp_path, flag, sent):
        """With no selector and routing on, the retired flag's true value still opts in."""
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        captured = capture_select(monkeypatch, "claude")
        monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT", flag)

        v2.route_claude_subagent(
            {
                "session_id": "parent-sess",
                "tool_name": "Agent",
                "tool_input": {"subagent_type": "general-purpose", "prompt": "Inspect the parser"},
            },
            workspace=WS,
            token="token",
            available_models=CLAUDE_MODELS,
        )

        assert ("attachment_context" in smart_router_config(captured[0])) is sent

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
                    "review https://example.com/pr/1", agent=AGENT_CODEX
                ),
            )

        assert decision is not None and error is None
        assert "attachment_context" in smart_router_config(captured[0])
        for line in logged:
            assert MARKER not in line, line
            assert "attachment_context" not in line, line
        for record in caplog.records:
            assert MARKER not in record.getMessage()

    def test_claude_hooks_log_no_payload(self, monkeypatch, tmp_path, caplog, capfd):
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)

        with caplog.at_level("DEBUG"):
            body = claude_first_prompt(monkeypatch)
            output = v2.route_claude_subagent(
                {
                    "session_id": "parent-sess",
                    "tool_name": "Agent",
                    "tool_input": {
                        "subagent_type": "general-purpose",
                        "prompt": "Inspect the parser",
                    },
                },
                workspace=WS,
                token="token",
                available_models=CLAUDE_MODELS,
            )

        assert smart_router_config(body).get("attachment_context") == PAYLOAD
        assert output is not None
        out, err = capfd.readouterr()
        for text in [out, err, *(record.getMessage() for record in caplog.records)]:
            assert MARKER not in text


def test_revision_gate_time_comes_out_of_the_request_budget(monkeypatch, tmp_path):
    from types import SimpleNamespace

    # An empty resolver directory keeps the real gate without running a real
    # resolver from the machine's default directory. The clock represents time
    # spent checking the file and revision record.
    monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(tmp_path))
    now = itertools.count(10.0, 0.4)
    monkeypatch.setattr(attachment_context, "time", SimpleNamespace(monotonic=lambda: next(now)))
    payload, remaining = attachment_context.routing_payload_within(5.0, "task", agent=AGENT_CODEX)
    assert payload is None
    assert 1.0 <= remaining < 5.0
