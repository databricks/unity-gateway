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
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path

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
    "attachment_revision": "subagent_orch_v3",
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


# The trust walk checks POSIX ownership and mode bits; Windows keeps its previous load.
POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="POSIX ownership and mode bits")


def install_resolver(monkeypatch, tmp_path, body: str) -> None:
    directory = tmp_path / "resolver-dir"
    directory.mkdir()
    calls = repr(str(tmp_path / "resolver-calls.jsonl"))
    release = repr(str(tmp_path / "resolver-release"))
    body = body.replace("CALLS_PATH", calls).replace("RELEASE_PATH", release)
    (directory / "resolver.py").write_text(body, encoding="utf-8")
    # A shared umask can leave the directory group-writable, which the trust check refuses.
    directory.chmod(0o700)
    (directory / "resolver.py").chmod(0o600)
    monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(directory))


def refusing_platform(monkeypatch, tmp_path) -> None:
    """The recording resolver, isolated notices, POSIX only."""
    from ucode import config_io

    install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
    monkeypatch.setattr(config_io, "APP_DIR", tmp_path)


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
        monkeypatch.setattr(prompt_route, "router_hook_token", lambda *a, **k: "token")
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
        monkeypatch.setattr(prompt_route, "router_hook_token", lambda *a, **k: "token")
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
    monkeypatch.setattr(prompt_route, "router_hook_token", lambda *a, **k: "token")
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


@pytest.mark.skipif(sys.platform == "win32", reason="Claude PTY routing is POSIX-only")
class TestPtyFirstPrompt:
    def test_first_prompt_thread_keeps_the_consumed_selector(self, monkeypatch, tmp_path):
        """The PTY's first-prompt thread still sees the revision after the selector is consumed.

        The launch consumes the environment's selector and keeps it in a scoped
        context; the serving thread runs in that context, so the capable
        revision still sends the payload with no session record yet.
        """
        from ucode.smart_routing import claude_pty, config

        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        captured = capture_select(monkeypatch, "claude")
        monkeypatch.setattr(v2, "list_anthropic_models", lambda *a, **k: (CLAUDE_MODELS, None))

        def route(prompt, session_id, deadline):
            decision = v2._route_claude_prompt(
                {"workspace": WS},
                "token",
                prompt,
                CLAUDE_MODELS,
                session_id=session_id,
                deadline=deadline,
            )
            return claude_pty.FirstPromptRoute(
                model=decision.model, display_model=decision.model, rationale=""
            )

        socket_path = tmp_path / "first.sock"
        stop, ready = threading.Event(), threading.Event()
        with config.version_scope():
            monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION")
            thread = claude_pty.serve_first_prompt_socket(
                socket_path,
                route,
                lambda *_args: None,
                stop,
                log=lambda message: ready.set() if message.startswith("[READY]") else None,
            )
        try:
            assert ready.wait(5)
            response = claude_pty.request_first_prompt_route(
                socket_path, {"session_id": "s1", "prompt": "review https://example.com/pr/1"}
            )
        finally:
            stop.set()
            thread.join(5)

        assert response["action"] == "block"
        assert smart_router_config(captured[0]).get("attachment_context") == PAYLOAD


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

    @POSIX_ONLY
    def test_replaced_resolver_is_reloaded_even_with_preserved_mtime(self, monkeypatch, tmp_path):
        install_resolver(monkeypatch, tmp_path, "def routing_context(*args): return {'v': 1}")
        path = tmp_path / "resolver-dir" / "resolver.py"
        assert attachment_context.routing_payload("first", agent=AGENT_CLAUDE) == {"v": 1}
        replacement = path.with_suffix(".new")
        replacement.write_text("def routing_context(*args): return {'v': 2}", encoding="utf-8")
        replacement.chmod(0o600)
        os.utime(replacement, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))
        replacement.replace(path)
        assert attachment_context.routing_payload("second", agent=AGENT_CLAUDE) == {"v": 2}

    def test_a_foreign_owned_resolver_is_not_loaded(self, monkeypatch, tmp_path):
        """A foreign-owned resolver is refused; the uid seam is the mock."""
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        if os.name == "nt" or os.getuid() == 0:
            pytest.skip("POSIX ownership is absent on Windows; root-owned files are always trusted")
        foreign = (tmp_path / "resolver-dir" / "resolver.py").stat().st_uid + 1
        monkeypatch.setattr(attachment_context, "_current_uid", lambda: foreign)

        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" not in smart_router_config(body)
        assert recorded_calls(tmp_path) == []

    @pytest.mark.parametrize(
        "untrusted", ["resolver-file", "resolver-directory", "symlink-target-directory"]
    )
    @POSIX_ONLY
    def test_a_resolver_not_solely_owned_is_not_loaded(self, monkeypatch, tmp_path, untrusted):
        """A group-writable resolver, directory or target is refused."""
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        # Group-writable stays trusted for the user's own group; a foreign group here.
        monkeypatch.setattr(attachment_context, "_user_private_group", lambda _gid: False)
        if untrusted == "resolver-file":
            resolver = tmp_path / "resolver-dir" / "resolver.py"
            resolver.chmod(resolver.stat().st_mode | 0o020)
        elif untrusted == "resolver-directory":
            (tmp_path / "resolver-dir").chmod((tmp_path / "resolver-dir").stat().st_mode | 0o020)
        else:
            # A symlinked resolver whose target sits in a group-writable directory.
            outside = tmp_path / "outside"
            outside.mkdir()
            target = outside / "target.py"
            target.write_text(
                (tmp_path / "resolver-dir" / "resolver.py").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            target.chmod(0o600)
            outside.chmod(outside.stat().st_mode | 0o020)
            (tmp_path / "resolver-dir" / "resolver.py").unlink()
            (tmp_path / "resolver-dir" / "resolver.py").symlink_to(target)

        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" not in smart_router_config(body)
        assert recorded_calls(tmp_path) == []

    @POSIX_ONLY
    def test_the_executed_file_is_the_one_the_trust_check_approved(
        self, monkeypatch, tmp_path, capsys
    ):
        """A path swapped between the open and the check must not run."""
        from pathlib import Path

        from ucode import config_io

        monkeypatch.setattr(config_io, "APP_DIR", tmp_path)

        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        resolver = tmp_path / "resolver-dir" / "resolver.py"
        # The swapped-in file: tight, solely owned, byte-identical to a trusted one.
        swap_directory = tmp_path / "swap-dir"
        swap_directory.mkdir()
        swap = swap_directory / "resolver.py"
        swap.write_text(resolver.read_text(encoding="utf-8"), encoding="utf-8")
        swap_directory.chmod(0o700)
        swap.chmod(0o600)
        resolve = Path.resolve

        def swapped(path, *args, **kwargs):
            return swap if path == resolver else resolve(path, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", swapped)
        body = claude_first_prompt(monkeypatch)
        assert "attachment_context" not in smart_router_config(body)
        assert recorded_calls(tmp_path) == []
        # An unreadable path refuses structurally: no permission blame.
        monkeypatch.setattr(
            Path, "resolve", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("unreadable"))
        )
        attachment_context.check_resolver_trust_once(AGENT_CLAUDE)
        notice = capsys.readouterr()
        assert "could not be read or verified" in notice.err
        assert "world-writable" not in notice.err

    @POSIX_ONLY
    def test_a_group_writable_symlink_hop_is_refused(self, monkeypatch, tmp_path, capsys):
        """A two-hop file chain's middle directory is checked, not just the ends."""
        refusing_platform(monkeypatch, tmp_path)
        monkeypatch.setattr(attachment_context, "_user_private_group", lambda _gid: False)
        resolver = tmp_path / "resolver-dir" / "resolver.py"
        first = tmp_path / "first-hop"
        first.mkdir()
        first.chmod(0o700)
        middle = tmp_path / "middle-hop"
        middle.mkdir()
        middle.chmod(middle.stat().st_mode | 0o020)
        final = first / "final.py"
        final.write_text(resolver.read_text(encoding="utf-8"), encoding="utf-8")
        final.chmod(0o600)
        middle.joinpath("second.py").symlink_to(final)
        resolver.unlink()
        resolver.symlink_to(middle / "second.py")

        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" not in smart_router_config(body)
        assert recorded_calls(tmp_path) == []
        # The notice names the refusing directory, not the resolver file.
        attachment_context.check_resolver_trust_once(AGENT_CLAUDE)
        notice = capsys.readouterr()
        assert str(middle) in notice.err
        assert str(resolver) not in notice.err

    @POSIX_ONLY
    @pytest.mark.parametrize("writable", ["link-holder", "l2-holder", "middle-hop"])
    def test_an_install_chain_checks_every_hop_holder(self, monkeypatch, tmp_path, writable):
        """Every hop's holder and a link's target directory are checked, at any depth."""
        refusing_platform(monkeypatch, tmp_path)
        monkeypatch.setattr(attachment_context, "_user_private_group", lambda _gid: False)
        real = tmp_path / "resolver-dir"
        link_holder = tmp_path / "link-holder"
        link_holder.mkdir()
        link_holder.chmod(0o700)
        link = link_holder / "link"
        link.symlink_to(real)
        install = tmp_path / "install"
        install.symlink_to(link)
        if writable == "l2-holder":
            l2_holder = tmp_path / "l2-holder"
            l2_holder.mkdir()
            l2_holder.chmod(0o777)
            (l2_holder / "l2").symlink_to(real)
            link.unlink()
            link.symlink_to(l2_holder / "l2")
        elif writable == "middle-hop":
            # The install path reaches `middle` through a link, off the resolved path.
            middle = tmp_path / "middle"
            middle.mkdir()
            (middle / "inner").symlink_to(real)
            install.unlink()
            install.symlink_to(middle)
            install = install / "inner"
            middle.chmod(0o770)
        else:
            link_holder.chmod(0o777)
        monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(install))

        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" not in smart_router_config(body)
        assert recorded_calls(tmp_path) == []

    @POSIX_ONLY
    @pytest.mark.parametrize("hop", ["file", "directory-chain"])
    def test_a_foreign_owned_symlink_hop_is_refused(self, monkeypatch, tmp_path, hop):
        """A link owned by another user (planted in a sticky directory) can be retargeted."""
        refusing_platform(monkeypatch, tmp_path)
        real = tmp_path / "resolver-dir"
        if hop == "file":
            install = tmp_path / "install"
            install.mkdir(mode=0o700)
            foreign = install / "resolver.py"
            foreign.symlink_to(real / "resolver.py")
        else:
            foreign = tmp_path / "second"
            foreign.symlink_to(real)
            install = tmp_path / "first"
            install.symlink_to(foreign)
        real_lstat = Path.lstat

        def lstat(self, *args, **kwargs):
            info = real_lstat(self, *args, **kwargs)
            if self != foreign:
                return info
            return os.stat_result([*list(info)[:4], os.getuid() + 1, *list(info)[5:]])

        monkeypatch.setattr(Path, "lstat", lstat)
        monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(install))

        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" not in smart_router_config(body)
        assert recorded_calls(tmp_path) == []

    @POSIX_ONLY
    def test_an_unreadable_component_is_named_in_the_notice(self, monkeypatch, tmp_path, capsys):
        refusing_platform(monkeypatch, tmp_path)
        real_lstat = Path.lstat

        def lstat(self, *args, **kwargs):
            if self == tmp_path:
                raise PermissionError("denied")
            return real_lstat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "lstat", lstat)

        assert attachment_context.check_resolver_trust_once(AGENT_CLAUDE) is False
        assert f"{tmp_path} could not be read" in capsys.readouterr().err

    @POSIX_ONLY
    def test_a_root_sticky_directory_is_allowed(self, monkeypatch, tmp_path):
        """Root's own sticky /tmp stays trusted as an ancestor, as ssh permits."""
        temp = os.stat(tempfile.gettempdir())
        if temp.st_uid != 0 or not temp.st_mode & 0o1000 or not temp.st_mode & 0o002:
            pytest.skip("this host's temp directory is not root's sticky /tmp")
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        assert attachment_context._trusted_resolver(attachment_context.resolver_path()) is None

        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" in smart_router_config(body)
        assert recorded_calls(tmp_path)

    @POSIX_ONLY
    @pytest.mark.parametrize("writable", ["ancestor", "holder-ancestor"])
    def test_every_walked_component_s_ancestors_are_checked(
        self, monkeypatch, tmp_path, capsys, writable
    ):
        """The climb covers hop holders' ancestors too; either refuses."""
        refusing_platform(monkeypatch, tmp_path)
        monkeypatch.setattr(attachment_context, "_user_private_group", lambda _gid: False)
        real = tmp_path / "resolver-dir"
        if writable == "ancestor":
            target = tmp_path
        else:
            shared = tmp_path / "shared"
            shared.mkdir()
            shared.chmod(shared.stat().st_mode | 0o020)
            holder = shared / "sub"
            holder.mkdir()
            holder.chmod(0o700)
            target = shared
            real = holder / "link"
            real.symlink_to(tmp_path / "resolver-dir")
        install = tmp_path / "install"
        install.symlink_to(real)
        monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(install))
        target.chmod(target.stat().st_mode | 0o020)

        body = claude_first_prompt(monkeypatch)
        assert "attachment_context" not in smart_router_config(body)
        assert recorded_calls(tmp_path) == []
        attachment_context.check_resolver_trust_once(AGENT_CLAUDE)
        assert str(target) in capsys.readouterr().err

    @POSIX_ONLY
    def test_a_relative_install_dir_climbs_its_real_ancestors(
        self, monkeypatch, tmp_path, tmp_path_factory
    ):
        """A relative dir must climb its real ancestors, not stop at "."."""
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        escape = tmp_path_factory.mktemp("escape") / "final.py"
        escape.write_text((tmp_path / "resolver-dir" / "resolver.py").read_text())
        escape.chmod(0o600)
        install = tmp_path / "s" / "resolver-dir"
        install.mkdir(parents=True)
        (install / "resolver.py").symlink_to(escape)
        monkeypatch.chdir(install.parent)
        monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, "resolver-dir")
        tmp_path.chmod(0o777)

        body = claude_first_prompt(monkeypatch)
        assert "attachment_context" not in smart_router_config(body)
        assert recorded_calls(tmp_path) == []

    @POSIX_ONLY
    def test_a_deleted_cwd_drops_the_payload(self, monkeypatch, tmp_path, capsys):
        """A relative dir whose cwd was deleted returns None, never raises."""
        from ucode.smart_routing import config as routing_config

        gone = tmp_path / "gone"
        gone.mkdir()
        monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, "resolver-dir")
        monkeypatch.chdir(gone)
        gone.rmdir()
        assert attachment_context.routing_payload("p", agent=AGENT_CLAUDE) is None
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT", "0")
        routing_config.warn_retired_attachment_flag()
        assert "None" not in capsys.readouterr().err

    @POSIX_ONLY
    def test_a_symlinked_install_directory_in_a_tight_holder_is_trusted(
        self, monkeypatch, tmp_path
    ):
        """A user-owned install symlink in a tight holder keeps sending its payload."""
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        holder = tmp_path / "holder"
        holder.mkdir()
        holder.chmod(0o700)
        link = holder / "install"
        link.symlink_to(tmp_path / "resolver-dir")
        monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(link))

        body = claude_first_prompt(monkeypatch)

        assert "attachment_context" in smart_router_config(body)
        assert recorded_calls(tmp_path)

    @POSIX_ONLY
    @pytest.mark.parametrize(
        ("gid_offset", "name", "members", "private"),
        [
            (0, "me", [], True),
            (0, "me", ["me"], True),
            (1, "me", [], False),
            (0, "other", [], False),
            (0, "me", ["other-user"], False),
        ],
        ids=["private", "lists-the-user", "gid-is-not-the-uid", "name-mismatch", "other-member"],
    )
    def test_the_user_private_group_convention(
        self, monkeypatch, gid_offset, name, members, private
    ):
        """gid == uid, named after the user, only the user listed; no enumeration ever runs."""
        import grp
        import pwd

        def no_enumeration():
            raise AssertionError("getpwall must never run")

        me = pwd.getpwuid(os.getuid()).pw_name
        group = (me if name == "me" else name, "x", os.getuid() + gid_offset)
        listed = [me if member == "me" else member for member in members]
        monkeypatch.setattr(pwd, "getpwall", no_enumeration)
        monkeypatch.setattr(attachment_context, "_private_group_verdicts", {})
        monkeypatch.setattr(grp, "getgrgid", lambda _gid: grp.struct_group((*group, listed)))
        assert attachment_context._user_private_group(os.getuid() + gid_offset) is private

    @POSIX_ONLY
    def test_the_users_own_group_writable_install_is_trusted(self, monkeypatch, tmp_path):
        """A 0775 user-private-group install sends payloads; another listed member refuses."""
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        import grp
        import pwd

        directory = tmp_path / "resolver-dir"
        directory.chmod(0o775)
        me = pwd.getpwuid(os.getuid())
        # The convention needs gid == uid; the directory's group stands in for it here.
        monkeypatch.setattr(attachment_context, "_private_gid", lambda: directory.stat().st_gid)

        def private_group(members):
            monkeypatch.setattr(attachment_context, "_private_group_verdicts", {})
            monkeypatch.setattr(
                grp, "getgrgid", lambda _gid: grp.struct_group((me.pw_name, "x", _gid, members))
            )

        private_group([])
        body = claude_first_prompt(monkeypatch)
        assert "attachment_context" in smart_router_config(body)
        before = recorded_calls(tmp_path)

        # The same 0775 directory whose group has another member is refused.
        private_group(["other-user"])
        body = claude_first_prompt(monkeypatch)
        assert "attachment_context" not in smart_router_config(body)
        assert recorded_calls(tmp_path) == before

        # World-writable refuses even for a private group.
        private_group([])
        directory.chmod(0o777)
        body = claude_first_prompt(monkeypatch)
        assert "attachment_context" not in smart_router_config(body)

    def test_the_refusal_hint_matches_the_cause(self, monkeypatch, tmp_path):
        if os.name == "nt" or os.getuid() == 0:
            pytest.skip("a foreign owner needs a non-root POSIX user")
        resolver = tmp_path / "resolver.py"
        resolver.write_text("")
        assert "chmod go-w" in attachment_context._resolver_notice(resolver)
        assert "sudo chmod go-w" in attachment_context._resolver_notice(Path("/etc"))
        monkeypatch.setattr(attachment_context, "_current_uid", lambda: os.getuid() + 1)
        notice = attachment_context._resolver_notice(resolver)
        assert "chown" in notice and "chmod" not in notice

    def test_the_ownership_hint_never_follows_a_symlink(self, monkeypatch, tmp_path):
        """A foreign-owned symlink's hint chowns the link (-h), a directory's stays plain."""
        if os.name == "nt" or os.getuid() == 0:
            pytest.skip("a foreign owner needs a non-root POSIX user")
        target = tmp_path / "target.py"
        target.write_text("")
        link = tmp_path / "resolver.py"
        link.symlink_to(target)
        directory = tmp_path / "resolver-dir"
        directory.mkdir()
        monkeypatch.setattr(attachment_context, "_current_uid", lambda: os.getuid() + 1)

        link_notice = attachment_context._resolver_notice(link)
        directory_notice = attachment_context._resolver_notice(directory)

        assert 'sudo chown -h "$USER"' in link_notice
        assert "chmod" not in link_notice
        assert 'sudo chown "$USER"' in directory_notice
        assert "chown -h" not in directory_notice

    @POSIX_ONLY
    def test_a_trusted_load_clears_only_its_own_surface_marker(self, monkeypatch, tmp_path):
        from ucode import config_io

        refusing_platform(monkeypatch, tmp_path)
        markers = {
            desktop: config_io.warn_once_marker_file(name)
            for desktop, name in (
                (False, attachment_context._OWNERSHIP_MARKER),
                (True, attachment_context._DESKTOP_MARKER),
            )
        }
        for loading_desktop in (False, True):
            for name in (attachment_context._OWNERSHIP_MARKER, attachment_context._DESKTOP_MARKER):
                config_io.record_warn_once_marker(name)
            monkeypatch.setattr(attachment_context, "_loaded", None)
            attachment_context.routing_payload_within(
                5.0, "task", agent=AGENT_CLAUDE, desktop=loading_desktop
            )
            assert [marker.exists() for marker in markers.values()] == [
                loading_desktop,
                not loading_desktop,
            ]

    @POSIX_ONLY
    def test_a_root_owned_install_is_trusted(self, monkeypatch, tmp_path):
        """A root-owned install is trusted like ssh's; writable bits refuse (stat mocked)."""
        # A root CI run has a private "root" group; pin it so 0o775 always refuses.
        monkeypatch.setattr(attachment_context, "_user_private_group", lambda _gid: False)

        class _StattedPath:
            # __fspath__ names a real non-symlink file; crafted stats carry the rule.
            def __init__(self, stat_result, fspath):
                self._stat_result = stat_result
                self._fspath = fspath

            def __fspath__(self):
                return str(self._fspath)

            def resolve(self):
                return self

            def stat(self):
                return self._stat_result

            lstat = stat
            parent = property(lambda self: self)

        plain = tmp_path / "resolver.py"
        plain.write_text("def routing_context(*args, **kwargs):\n    return None\n")

        def statted(uid, mode):
            return _StattedPath(os.stat_result((mode, 1, 2, 1, uid, 0, 0, 0, 0, 0)), plain)

        assert attachment_context._trusted_resolver(statted(0, 0o755)) is None
        assert attachment_context._trusted_resolver(statted(os.getuid(), 0o755)) is None
        assert attachment_context._trusted_resolver(statted(0, 0o775)) is not None
        assert attachment_context._trusted_resolver(statted(12345, 0o755)) is not None
        # Root's sticky exception is for directories; a sticky world-writable file still refuses.
        assert attachment_context._trusted_resolver(statted(0, stat.S_IFREG | 0o1777)) is not None

    @POSIX_ONLY
    def test_refusal_notice_is_launch_only_stderr_once_and_rewarns_after_a_fix(
        self, monkeypatch, tmp_path, capsys
    ):
        """The refusal notice: stderr, only at launch, once, re-warned after a fix."""
        from ucode import config_io

        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.setattr(config_io, "APP_DIR", tmp_path)
        monkeypatch.setattr(attachment_context, "_loaded", None)
        monkeypatch.setattr(attachment_context, "_active", None)
        resolver = tmp_path / "resolver-dir" / "resolver.py"
        shared_group = lambda _gid: False  # noqa: E731
        own_group = lambda _gid: True  # noqa: E731

        # Bad permissions: the PTY writes nothing; repairs restore the rule.
        monkeypatch.setattr(attachment_context, "_user_private_group", shared_group)
        resolver.chmod(resolver.stat().st_mode | 0o020)
        claude_first_prompt(monkeypatch)
        assert capsys.readouterr() == ("", "")
        assert not (tmp_path / "notices" / "launch-attachment-resolver-ownership").is_file()

        # The launch surface warns once, on stderr, never stdout.
        attachment_context.check_resolver_trust_once(AGENT_CLAUDE)
        launch_first = capsys.readouterr()
        assert "not in use" in launch_first.err
        assert launch_first.out == ""
        assert (tmp_path / "notices" / "launch-attachment-resolver-ownership").is_file()
        # And not repeated while the marker stands — not even by the PTY path.
        attachment_context.check_resolver_trust_once(AGENT_CLAUDE)
        assert capsys.readouterr().err == ""
        claude_first_prompt(monkeypatch)
        assert capsys.readouterr().err == ""

        # Fixing the permissions clears the marker; re-breaking warns anew.
        monkeypatch.setattr(attachment_context, "_user_private_group", own_group)
        resolver.chmod(0o600)
        assert attachment_context.check_resolver_trust_once(AGENT_CLAUDE) is True
        assert not (tmp_path / "notices" / "launch-attachment-resolver-ownership").exists()
        monkeypatch.setattr(attachment_context, "_user_private_group", shared_group)
        resolver.chmod(resolver.stat().st_mode | 0o020)
        attachment_context.check_resolver_trust_once(AGENT_CLAUDE)
        assert "not in use" in capsys.readouterr().err

        # A mid-session repair re-warns: the fresh load clears the marker.
        monkeypatch.setattr(attachment_context, "_user_private_group", own_group)
        resolver.chmod(0o600)
        body = claude_first_prompt(monkeypatch)
        assert "attachment_context" in smart_router_config(body)
        assert recorded_calls(tmp_path)
        assert not (tmp_path / "notices" / "launch-attachment-resolver-ownership").exists()
        monkeypatch.setattr(attachment_context, "_user_private_group", shared_group)
        resolver.chmod(resolver.stat().st_mode | 0o020)
        claude_first_prompt(monkeypatch)
        assert capsys.readouterr().err == ""
        attachment_context.check_resolver_trust_once(AGENT_CLAUDE)
        assert "not in use" in capsys.readouterr().err

    def test_absent_resolver_leaves_the_body_unchanged(self, monkeypatch):
        body = claude_first_prompt(monkeypatch)

        assert body["route_selector"] == {"router_name": routing.ROUTER_NAME}

    @pytest.mark.parametrize("routing_on", ["0", "1"], ids=["off", "on"])
    def test_routing_off_runs_no_resolver(self, monkeypatch, tmp_path, routing_on):
        """Routing off keeps the resolver away; the same launch with routing on runs it.

        No selector is set, so no preset expansion turns routing back on, and the
        retired true flag would admit the resolver exactly when routing is on.
        """
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT", "1")
        for flag in (v2.ENABLE_SMART_ROUTING_ENV_VAR, v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR):
            monkeypatch.setenv(flag, routing_on)

        captured, _ = _spawn(AGENT_CLAUDE, monkeypatch)

        sent = routing_on == "1"
        assert ("attachment_context" in smart_router_config(captured[0])) is sent
        assert (recorded_calls(tmp_path) != []) is sent
        assert (recorded_calls(tmp_path) != []) is sent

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
        monkeypatch.setattr(prompt_route, "router_hook_token", lambda *a, **k: "token")
        # The hook has only a little more than the request's reserve left.
        monkeypatch.setattr(
            prompt_route,
            "_routing_deadline",
            lambda started: time.monotonic() + attachment_context.ROUTE_REQUEST_RESERVE_S + 0.05,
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
            return captured, routing.SPAWN_ROUTE_BUDGET_S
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
            return captured, routing.SPAWN_ROUTE_BUDGET_S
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
        return captured, routing.SPAWN_ROUTE_BUDGET_S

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


def _spawn(agent, monkeypatch):
    """Route one Claude or Codex spawn and return the captured selects and the hook output."""
    captured = capture_select(monkeypatch, "claude" if agent == AGENT_CLAUDE else "codex")
    if agent == AGENT_CLAUDE:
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
    return captured, output


class TestPayloadPrivacy:
    @pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
    @pytest.mark.parametrize("opt_out", ["0", "off"])
    def test_exported_opt_out_runs_no_resolver(self, monkeypatch, tmp_path, agent, opt_out):
        """The exported off value keeps an installed resolver off a capable revision.

        The tombstone is read before any capability, so the user-owned resolver
        never sees the spawn prompt and the request carries no payload.
        """
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT", opt_out)
        captured, output = _spawn(agent, monkeypatch)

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
        captured, output = _spawn(agent, monkeypatch)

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
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        captured, output = _spawn(agent, monkeypatch)

        assert output is not None
        assert "attachment_context" not in smart_router_config(captured[0])
        assert recorded_calls(tmp_path) == []

    def test_unreadable_session_controls_fail_closed(self, monkeypatch, tmp_path):
        """Controls that cannot be read may hold the opt-out, so no prompt reaches the resolver."""
        controls = tmp_path / "env.json"
        controls.write_text("{not json")
        monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        captured, output = _spawn(AGENT_CLAUDE, monkeypatch)

        assert output is not None
        assert "attachment_context" not in smart_router_config(captured[0])
        assert recorded_calls(tmp_path) == []

    @pytest.mark.parametrize(
        ("flag", "sent"), [("1", True), ("", False)], ids=["legacy-opt-in", "no-opt-in"]
    )
    def test_no_selector_keeps_the_legacy_opt_in(self, monkeypatch, tmp_path, flag, sent):
        """With no selector and routing on, the retired flag's true value still opts in."""
        install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
        monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setenv("ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT", flag)

        captured, _ = _spawn(AGENT_CLAUDE, monkeypatch)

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


def test_declining_gate_time_still_comes_out_of_the_request_timeout(monkeypatch, tmp_path):
    """A slow gate that declines resolution still charges its time to the request."""
    monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(tmp_path))
    (tmp_path / "resolver.py").write_text("", encoding="utf-8")

    def slow_declining_gate(*args):
        time.sleep(0.3)
        return False

    monkeypatch.setattr(attachment_context, "_resolver_enabled", slow_declining_gate)
    payload, remaining = attachment_context.routing_payload_within(5.0, "task", agent=AGENT_CODEX)
    assert payload is None
    assert remaining < 4.8


def test_exhausted_budget_skips_the_gate(monkeypatch, tmp_path):
    monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(tmp_path))
    (tmp_path / "resolver.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(
        attachment_context,
        "_resolver_enabled",
        lambda *args: pytest.fail("the gate's reads ran with no budget left"),
    )
    assert attachment_context.routing_payload("task", agent=AGENT_CODEX, budget=0) is None


def test_gate_time_comes_out_of_the_join_budget(monkeypatch, tmp_path):
    """The retrying reads before the join are charged to the caller's budget."""
    monkeypatch.setenv(attachment_context.RESOLVER_ENV_VAR, str(tmp_path))
    (tmp_path / "resolver.py").write_text("", encoding="utf-8")

    def slow_gate(*args):
        time.sleep(0.3)
        return True

    joined = []
    monkeypatch.setattr(attachment_context, "_resolver_enabled", slow_gate)
    monkeypatch.setattr(
        attachment_context, "_routing_payload", lambda *args: joined.append(args[3]) or None
    )
    attachment_context.routing_payload("task", agent=AGENT_CODEX, budget=1.0)
    # Windows clocks tick coarsely, so the charged time can read a little under the sleep.
    assert joined[0] < 0.75


@POSIX_ONLY
def test_path_resolution_error_drops_only_attachment_context(monkeypatch, tmp_path):
    from pathlib import Path

    install_resolver(monkeypatch, tmp_path, CALL_RECORDING_RESOLVER)
    resolver = tmp_path / "resolver-dir" / "resolver.py"
    resolve = Path.resolve

    def invalid_path(path, *args, **kwargs):
        if path == resolver:
            raise RuntimeError("invalid resolver path")
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", invalid_path)
    body = claude_first_prompt(monkeypatch)
    assert "attachment_context" not in smart_router_config(body)
    assert recorded_calls(tmp_path) == []
