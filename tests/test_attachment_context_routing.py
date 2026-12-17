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
import os
import threading
import time
import types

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
    v2,
)

WS = "https://example.databricks.com"
CLAUDE_MODELS = ["system.ai.claude-opus-4-8", "system.ai.claude-sonnet-5"]
CODEX_MODELS = ["system.ai.gpt-5-6-luna", "system.ai.gpt-5-6-sol"]
COWORK_MODEL = "system.ai.claude-sonnet-4-6"
COWORK_CONFIG = {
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


# The resolver never loads on Windows: no ownership or mode bits to verify, so
# attachment context is unsupported there. Classes and tests whose premise is
# a loaded resolver skip on that platform; the ones checking it sends nothing
# keep running everywhere.
WINDOWS_SKIP = pytest.mark.skipif(
    os.name == "nt", reason="The resolver is refused on Windows; it never loads."
)


def install_resolver(monkeypatch, tmp_path, body: str) -> None:
    directory = tmp_path / "resolver-dir"
    directory.mkdir()
    calls = repr(str(tmp_path / "resolver-calls.jsonl"))
    release = repr(str(tmp_path / "resolver-release"))
    body = body.replace("CALLS_PATH", calls).replace("RELEASE_PATH", release)
    (directory / "resolver.py").write_text(body, encoding="utf-8")
    # A shared machine's umask can leave the directory group-writable, which the
    # trust check refuses; the resolver itself must stay solely the user's.
    directory.chmod(0o700)
    (directory / "resolver.py").chmod(0o600)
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
    pytestmark = WINDOWS_SKIP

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

    @WINDOWS_SKIP
    def test_replaced_resolver_is_reloaded_even_with_preserved_mtime(self, monkeypatch, tmp_path):
        install_resolver(monkeypatch, tmp_path, "def routing_context(*args): return {'v': 1}")
        path = tmp_path / "resolver-dir" / "resolver.py"
        assert attachment_context.routing_payload("first") == {"v": 1}
        replacement = path.with_suffix(".new")
        replacement.write_text("def routing_context(*args): return {'v': 2}", encoding="utf-8")
        replacement.chmod(0o600)
        os.utime(replacement, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))
        replacement.replace(path)
        assert attachment_context.routing_payload("second") == {"v": 2}

    def test_a_foreign_owned_resolver_is_not_loaded(self, monkeypatch, tmp_path):
        """A resolver owned by another user is refused, ssh-style.

        The mode bits are tight; only the ownership differs. Foreign files
        cannot be created without root, so the uid the check compares against
        is the single piece mocked.
        """
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        if os.name == "nt":
            pytest.skip("POSIX ownership does not exist on Windows")
        foreign = (tmp_path / "resolver-dir" / "resolver.py").stat().st_uid + 1
        monkeypatch.setattr(attachment_context, "_current_uid", lambda: foreign)

        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" not in smart_router_config(body)
        assert recorded_calls(tmp_path) == []

    @pytest.mark.parametrize(
        ("untrusted", "mode"),
        [
            ("resolver-file", 0o020),
            ("resolver-directory", 0o020),
            ("symlink-target-directory", 0o020),
        ],
    )
    def test_a_resolver_not_solely_owned_is_not_loaded(
        self, monkeypatch, tmp_path, untrusted, mode
    ):
        """A group-writable resolver, directory or symlink target is refused.

        The refusal drops only the attachment payload: routing still runs, and
        no resolver code sees the prompt. The symlink case pins that the check
        covers the file that actually executes — the target's directory — not
        just the link's own.
        """
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        if os.name == "nt":
            pytest.skip("POSIX mode bits do not exist on Windows")
        if untrusted == "resolver-file":
            (tmp_path / "resolver-dir" / "resolver.py").chmod(
                (tmp_path / "resolver-dir" / "resolver.py").stat().st_mode | mode
            )
        elif untrusted == "resolver-directory":
            (tmp_path / "resolver-dir").chmod((tmp_path / "resolver-dir").stat().st_mode | mode)
        else:
            # A resolver symlinked into the tight directory whose target lives
            # in a group-writable one: the executed file must be the one checked.
            outside = tmp_path / "outside"
            outside.mkdir()
            target = outside / "target.py"
            target.write_text(
                (tmp_path / "resolver-dir" / "resolver.py").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            target.chmod(0o600)
            outside.chmod(outside.stat().st_mode | mode)
            (tmp_path / "resolver-dir" / "resolver.py").unlink()
            (tmp_path / "resolver-dir" / "resolver.py").symlink_to(target)

        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" not in smart_router_config(body)
        assert recorded_calls(tmp_path) == []

    def test_refusal_notice_is_launch_only_stderr_once_and_rewarns_after_a_fix(
        self, monkeypatch, tmp_path, capsys
    ):
        """The ownership refusal: stderr, only at launch, once, re-warned after a fix.

        The routing calls run inside a live agent session whose TUI owns the
        terminal, so a first-prompt refusal there writes nothing — stderr from
        under the TUI corrupts its display. The launch, which runs before the
        TUI starts, owns the notice: once per install, fixing the permissions
        clears the marker, and breaking them again warns anew.
        """
        from ucode import config_io

        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        if os.name == "nt":
            pytest.skip("POSIX mode bits do not exist on Windows")
        monkeypatch.setattr(config_io, "APP_DIR", tmp_path)
        monkeypatch.setattr(attachment_context, "_loaded", None)
        monkeypatch.setattr(attachment_context, "_active", None)
        resolver = tmp_path / "resolver-dir" / "resolver.py"

        # Bad permissions: the PTY first-prompt path — the mod hook running
        # under the live TUI — writes nothing at all.
        resolver.chmod(resolver.stat().st_mode | 0o020)
        claude_first_prompt(monkeypatch)
        pty_first = capsys.readouterr()
        assert pty_first.err == ""
        assert pty_first.out == ""
        assert not (tmp_path / "notices" / "launch-attachment-resolver-ownership").is_file()

        # The launch surface warns once, on stderr, never stdout.
        attachment_context.check_resolver_trust_once()
        launch_first = capsys.readouterr()
        assert "not in use" in launch_first.err
        assert launch_first.out == ""
        assert (tmp_path / "notices" / "launch-attachment-resolver-ownership").is_file()
        # And not repeated while the marker stands — not even by the PTY path.
        attachment_context.check_resolver_trust_once()
        assert capsys.readouterr().err == ""
        claude_first_prompt(monkeypatch)
        assert capsys.readouterr().err == ""

        # Fixing the permissions clears the marker — the trusted read proves
        # the resolver works again — and breaking them once more warns anew.
        resolver.chmod(0o600)
        assert attachment_context.check_resolver_trust_once() is True
        assert not (tmp_path / "notices" / "launch-attachment-resolver-ownership").exists()
        resolver.chmod(resolver.stat().st_mode | 0o020)
        attachment_context.check_resolver_trust_once()
        again = capsys.readouterr()
        assert "not in use" in again.err
        assert again.out == ""

    def test_windows_never_loads_the_resolver(self, monkeypatch, tmp_path, capsys):
        """On Windows the resolver never loads: no ownership check, no payload.

        Windows exposes no POSIX ownership or mode bits to check, so rather
        than run an unverified resolver, attachment context is unsupported
        there and the payload is never sent.
        """
        from ucode import config_io

        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.setattr(config_io, "APP_DIR", tmp_path)
        # A platform seam rather than a global os.name patch: pathlib reads
        # os.name at Path() time, so faking it process-wide would make every
        # path a WindowsPath on a POSIX test host.
        fake_windows = types.SimpleNamespace(name="nt", environ=os.environ)
        monkeypatch.setattr(attachment_context, "os", fake_windows)

        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" not in smart_router_config(body)
        assert recorded_calls(tmp_path) == []
        # Under the live TUI the refusal stays silent; the launch surface
        # names the platform, not POSIX permissions.
        in_session = capsys.readouterr()
        assert in_session.err == ""
        assert in_session.out == ""
        assert attachment_context.check_resolver_trust_once() is False
        notice = capsys.readouterr()
        assert "isn't supported on Windows" in notice.err
        assert "group- or world-writable" not in notice.err
        assert notice.out == ""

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

    @WINDOWS_SKIP
    def test_raising_resolver_routes_without_the_payload(self, monkeypatch, tmp_path):
        install_resolver(monkeypatch, tmp_path, RAISING_RESOLVER)

        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" not in smart_router_config(body)

    @pytest.mark.parametrize(
        "resolver", [SLEEPING_RESOLVER, SLOW_IMPORT_RESOLVER], ids=["slow-call", "slow-import"]
    )
    @WINDOWS_SKIP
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
    @WINDOWS_SKIP
    def test_hung_resolver_does_not_stack_threads(self, monkeypatch, tmp_path, resolver):
        install_resolver(monkeypatch, tmp_path, resolver)
        monkeypatch.setattr(attachment_context, "RESOLVER_JOIN_S", 0.1)

        assert attachment_context.routing_payload("first") is None
        assert attachment_context.routing_payload("second") is None
        assert attachment_context.routing_payload("third") is None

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
    @WINDOWS_SKIP
    def test_payload_that_is_not_plain_json_is_dropped(self, monkeypatch, tmp_path, result):
        install_resolver(
            monkeypatch,
            tmp_path,
            "def routing_context(prompt, session_id, parent_session_id=None):\n"
            f"    return {result}\n",
        )

        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" not in smart_router_config(body)

    @WINDOWS_SKIP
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
    pytestmark = WINDOWS_SKIP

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
        assert captured.timeouts[0] <= base - 0.2


class TestFirstPromptTimeouts:
    pytestmark = WINDOWS_SKIP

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
        assert captured.timeouts[0] <= base - 0.2


class TestResolverModule:
    pytestmark = WINDOWS_SKIP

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
    pytestmark = WINDOWS_SKIP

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
    pytestmark = WINDOWS_SKIP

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
    pytestmark = WINDOWS_SKIP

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
