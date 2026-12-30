"""Unit checks for the integration harness's virtual terminal screen."""

import json
import os
import sys
import time
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

import pyte
import pytest

from tests.integration.utils.constants import MANAGED_MOD_WARNING_MARKER
from tests.integration.utils.harness import UserSession
from tests.integration.utils.terminal import AgentTerminal, TerminalProcess, TerminalScreen


def test_redacted_terminal_transcript_retains_wrapped_managed_mod_warning(tmp_path):
    session = UserSession(tmp_path, tmp_path, Path(sys.executable), tmp_path / "artifacts")
    output = "\x1b[33mrequires the current UG\x1b[0m\r\n\x1b[33m managed mods\x1b[0m"

    transcript = session.redact(output, strip_ansi=True)

    assert "".join(MANAGED_MOD_WARNING_MARKER.split()) in "".join(transcript.split())


@pytest.mark.parametrize("fail", [False, True])
def test_terminal_preserves_redacted_proxy_diagnostics_outside_screen(tmp_path, fail):
    root, project = tmp_path / "session", tmp_path / "project"
    root.mkdir()
    project.mkdir()
    session = UserSession(root, project, Path(sys.executable), tmp_path / "artifacts")
    session.env["DATABRICKS_BEARER"] = "test-secret-bearer"
    command = [
        str(session.binary),
        "-c",
        "import os, sys; "
        "from ucode.gateway_proxy import log_proxy_diagnostic; "
        "print('prompt-ready', flush=True); input(); "
        "log_proxy_diagnostic('request_start', request_id=os.environ['DATABRICKS_BEARER']); "
        "print('ordinary stderr remains visible', file=sys.stderr, flush=True); "
        "print('diagnostic-recorded', flush=True); input()",
    ]
    expected = (
        pytest.raises(RuntimeError, match="simulated test failure") if fail else nullcontext()
    )
    with expected:
        with TerminalProcess(session, "ug", command, "diagnostic-terminal") as terminal:
            terminal.wait_for(lambda screen: "prompt-ready" in screen, "initial prompt")
            terminal.send("\r", "emit proxy diagnostic")
            terminal.wait_for(lambda screen: "diagnostic-recorded" in screen, "diagnostic emitted")
            assert "ordinary stderr remains visible" in terminal.visible
            assert "[ucode-relay]" not in terminal.visible
            if fail:
                raise RuntimeError("simulated test failure")

    recorded = json.loads((session.artifacts / "diagnostic-terminal.json").read_text())
    assert "[ucode-relay]" not in recorded["transcript"]
    assert "test-secret-bearer" not in json.dumps(recorded)
    event = json.loads(recorded["proxy_diagnostics"].strip().removeprefix("[ucode-relay] "))
    assert isinstance(event.pop("timestamp_ms"), int)
    assert event == {"event": "request_start", "request_id": "<redacted>"}


def test_terminal_preserves_redacted_mcp_transport_diagnostics_on_failure(tmp_path):
    root, project = tmp_path / "session", tmp_path / "project"
    root.mkdir()
    project.mkdir()
    session = UserSession(root, project, Path(sys.executable), tmp_path / "artifacts")
    session.env["DATABRICKS_BEARER"] = 'synthetic-"secret'
    log_dir = session.home / ".ucode/mcp-proxy/component"
    log_dir.mkdir(parents=True)
    event = {
        "timestamp_ms": 123,
        "session_id": "session-one",
        "event": "transport",
        "phase": "connection.connect_tcp.failed",
        "error_type": "ConnectTimeout",
        "request_id": 'synthetic-"secret',
        "private_data": "private-prompt",
    }
    dropped = {
        "timestamp_ms": 124,
        "session_id": "backend",
        "event": "diagnostic_dropped",
        "dropped_count": 3,
    }
    (log_dir / "backend.log").write_text(
        "private backend message\n"
        + "mcp-diagnostic "
        + json.dumps(event)
        + "\n"
        + "mcp-diagnostic "
        + json.dumps(dropped)
        + "\n"
    )
    (log_dir / "transport.log").write_text("mcp-diagnostic " + json.dumps(event) + "\n")
    (log_dir / "transport.log.1").write_text("mcp-diagnostic " + json.dumps(dropped) + "\n")
    (log_dir / "transport.log.2").write_text("mcp-diagnostic " + json.dumps(dropped) + "\n")
    command = [str(session.binary), "-c", "print('ready', flush=True); input()"]
    with pytest.raises(RuntimeError, match="simulated failure"):
        with TerminalProcess(session, "ug", command, "mcp-diagnostics") as terminal:
            terminal.wait_for(lambda screen: "ready" in screen, "prompt")
            raise RuntimeError("simulated failure")
    recorded = json.loads((session.artifacts / "mcp-diagnostics.json").read_text())
    expected = {key: value for key, value in event.items() if key != "private_data"}
    expected["request_id"] = "<redacted>"
    assert recorded["mcp_transport_diagnostics"] == [
        {"backend": "component", "file": "backend.log", "events": [expected, dropped]},
        {"backend": "component", "file": "transport.log", "events": [expected]},
        {"backend": "component", "file": "transport.log.1", "events": [dropped]},
    ]
    assert 'synthetic-\\"secret' not in json.dumps(recorded)
    assert "private backend message" not in json.dumps(recorded)
    assert "private-prompt" not in json.dumps(recorded)


def test_terminal_preserves_redacted_router_validation_on_failure(tmp_path):
    root, project = tmp_path / "session", tmp_path / "project"
    root.mkdir()
    project.mkdir()
    session = UserSession(root, project, Path(sys.executable), tmp_path / "artifacts")
    session.env["DATABRICKS_BEARER"] = "synthetic-secret"
    log_dir = session.home / ".ucode/smart-router/sessions"
    log_dir.mkdir(parents=True)
    record = {
        "type": "route_validation",
        "validation_failed": True,
        "validation_failure_reason": "Smart Router didn't respond in time",
        "validation_diagnostics": "connect_dns_tcp=1ms, ttfb=4000ms+, request_id=synthetic-secret",
        "validation_ms": 4003,
    }
    other = {
        "type": "decision",
        "kind": "subagent",
        "tool_use_id": "toolu_1",
        "prompt": {"preview": "private-prompt"},
        "selected_model": "system.ai.claude-sonnet-5-5",
        "router_name": "stable",
        "routing_ms": 812,
        "rationale": "(declined) " + "x" * 185 + "synthetic-secret" + "y" * 100,
    }
    (log_dir / "codex-test.jsonl").write_text(json.dumps(record) + "\n" + json.dumps(other) + "\n")
    (log_dir / "broken.jsonl").write_text("{invalid}\n")
    command = [str(session.binary), "-c", "print('ready', flush=True); input()"]
    with pytest.raises(RuntimeError, match="simulated failure"):
        with TerminalProcess(session, "ug", command, "router-diagnostics") as terminal:
            terminal.wait_for(lambda screen: "ready" in screen, "prompt")
            raise RuntimeError("simulated failure")
    recorded = json.loads((session.artifacts / "router-diagnostics.json").read_text())
    assert recorded["route_validations"] == [
        {"read_error": "JSONDecodeError"},
        {
            "validation_failed": True,
            "validation_failure_reason": "Smart Router didn't respond in time",
            "validation_diagnostics": "connect_dns_tcp=1ms, ttfb=4000ms+, request_id=<redacted>",
            "validation_ms": 4003,
        },
    ]
    assert recorded["routing_decisions"] == [
        {
            "kind": "subagent",
            "tool_use_id": "toolu_1",
            "selected_model": "system.ai.claude-sonnet-5-5",
            "router_name": "stable",
            "routing_ms": 812,
            "rationale": ("(declined) " + "x" * 185 + "<redacted>" + "y" * 100)[:200],
        }
    ]
    assert "private-prompt" not in json.dumps(recorded)
    assert "synthetic-secret" not in json.dumps(recorded)


def _screen() -> TerminalScreen:
    return TerminalScreen(10, 2, lambda data: None)


def test_display_renders_text_like_pyte():
    screen = _screen()
    pyte.Stream(screen).feed("hi 世界")

    assert screen.display[0] == "hi 世界" + " " * 3
    assert screen.display == pyte.Screen.display.fget(screen)


def test_display_treats_an_empty_cell_as_a_space():
    screen = _screen()
    pyte.Stream(screen).feed("ab")
    screen.buffer[0][1] = screen.buffer[0][1]._replace(data="")

    assert screen.display[0] == "a" + " " * 9


class _TaskWaitTerminal:
    wait_for_task = AgentTerminal.wait_for_task

    def __init__(self, session, screens):
        self.agent = "claude"
        self.session = session
        self.screens = screens
        self.sent = []

    def approve_windows_command(self, screen):
        return False

    def send(self, keys, reason):
        self.sent.append((keys, reason))

    def wait_for(self, predicate, description, timeout):
        assert not any(predicate(screen) for screen in self.screens[:-1])
        assert predicate(self.screens[-1]), description


class _Task:
    filename = "input.txt"

    def __init__(self):
        self.asserted = False

    def completed(self, session, agent):
        return True

    def assert_completed(self, session, agent):
        self.asserted = True


def test_wait_for_task_custom_evidence_keeps_permission_handling(tmp_path):
    session = type("Session", (), {"cwd": tmp_path / "project"})()
    dialog = f'Do you want to proceed?\nfind {tmp_path} -name "input.txt" 2>/dev/null\n❯ 1. Yes'
    terminal = _TaskWaitTerminal(session, [dialog, "ready"])
    task = _Task()
    terminal.wait_for_task(task, completion=lambda: True)
    assert terminal.sent == [("\r", "allow read-only search for input.txt")]
    assert not task.asserted


def test_wait_for_task_default_still_asserts_parent_answer():
    terminal = _TaskWaitTerminal(None, ["ready"])
    task = _Task()
    terminal.wait_for_task(task)
    assert task.asserted


def test_wait_for_task_custom_evidence_does_not_hide_api_errors():
    terminal = _TaskWaitTerminal(None, ["unexpected status 401"])
    with pytest.raises(AssertionError, match="terminal API error"):
        terminal.wait_for_task(_Task(), completion=lambda: True)


class _Clock:
    # wait_for treats a 0.0 stability start as unset, so the clock never reads zero.
    start = 1000.0

    def __init__(self):
        self.now = self.start

    @property
    def elapsed(self):
        return self.now - self.start

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    return clock


@dataclass
class _McpReply:
    snapshot: str
    echo_delay: float = 0
    not_before: float = 0
    stream_chunks: tuple[tuple[float, str], ...] = ()


class _ScriptedCodexPty:
    idle_poll_seconds = 0.25

    def __init__(self, clock, replies):
        self.clock = clock
        self.replies = replies
        self.pending = []
        self.typed = []

    @property
    def enters(self):
        return [at for at, keys in self.typed if keys == "\r"]

    def _reply(self):
        return self.replies[min(len(self.enters), len(self.replies) - 1)]

    def send(self, keys):
        reply = self._reply()
        self.typed.append((self.clock.elapsed, keys))
        if keys == "\r":
            chunks = reply.stream_chunks or (
                (0, "\x1b[2J\x1b[H" + reply.snapshot.replace("\n", "\r\n")),
            )
            self.pending.extend(
                (max(self.clock.elapsed, reply.not_before) + delay, chunk)
                for delay, chunk in chunks
            )
        else:
            self.pending.append((self.clock.elapsed + reply.echo_delay, f"› {keys}"))
        self.pending.sort(key=lambda item: item[0])

    def read(self, timeout):
        if self.pending and self.pending[0][0] <= self.clock.elapsed:
            return self.pending.pop(0)[1]
        self.clock.now += self.idle_poll_seconds
        return None


class _McpInventoryTerminal(AgentTerminal):
    def __init__(self, pty):
        self.agent = "codex"
        self.child = pty
        self.screen = TerminalScreen(140, 60, pty.send)
        self.stream = pyte.Stream(self.screen)
        self.output = []
        self.actions = []
        self.ended = False


def _mcp_snapshot(status="connected", tool="describe_fixture", other_status="connected"):
    return (
        "🔌 MCP Tools\n\n"
        f"  • ug_e2e-tools-fixture_metadata: {status} (1 tool)\n"
        "    • Auth: Unsupported\n"
        f"    • Tools: {tool}\n"
        "    • Resources: (none)\n"
        "    • Resource templates: (none)\n\n"
        f"  • ug_e2e-tools-fixture_reader: {other_status} (1 tool)\n"
        "    • Auth: Unsupported\n"
        "    • Tools: read_fixture\n"
        "    • Resources: (none)\n"
        "    • Resource templates: (none)\n\n"
        "› Ask Codex to do anything\n"
    )


_MCP_SERVICES = {
    "ug_e2e.tools.fixture_metadata": "describe_fixture",
    "ug_e2e.tools.fixture_reader": "read_fixture",
}
_MCP_BUDGET = 120


def _inventory_actions(terminal):
    return [action for action in terminal.actions if action["reason"] == "codex-mcp-inventory"]


@pytest.mark.parametrize("starting_snapshots", [0, 1, 3])
def test_codex_mcp_inventory_refreshes_static_startup_snapshots(clock, starting_snapshots):
    from tests.integration.utils.mcp import open_codex_mcp_inventory

    pty = _ScriptedCodexPty(
        clock,
        [_McpReply(_mcp_snapshot("starting", other_status="starting"))] * starting_snapshots
        + [_McpReply(_mcp_snapshot())],
    )
    terminal = _McpInventoryTerminal(pty)
    inventory = open_codex_mcp_inventory(terminal, _MCP_SERVICES)
    assert len(pty.enters) == starting_snapshots + 1
    assert "fixture_metadata: connected (1 tool)" in inventory
    assert "fixture_reader: connected (1 tool)" in inventory
    assert "starting" not in inventory
    assert _inventory_actions(terminal) == [{"reason": "codex-mcp-inventory", "screen": inventory}]


@pytest.mark.parametrize(
    "snapshot",
    [
        _mcp_snapshot("failed"),
        _mcp_snapshot(tool="wrong_tool"),
        _mcp_snapshot(other_status="failed"),
        pytest.param(_mcp_snapshot("failed", other_status="starting"), id="failed-and-starting"),
        pytest.param(
            _mcp_snapshot(tool="wrong_tool", other_status="starting"), id="wrong-tool-and-starting"
        ),
        pytest.param(_mcp_snapshot("starting", other_status="failed"), id="starting-and-failed"),
    ],
)
def test_codex_mcp_inventory_rejects_failed_servers_and_wrong_tools(clock, snapshot):
    from tests.integration.utils.mcp import open_codex_mcp_inventory

    pty = _ScriptedCodexPty(clock, [_McpReply(snapshot)])
    terminal = _McpInventoryTerminal(pty)
    with pytest.raises(AssertionError, match="did not connect with the expected tools"):
        open_codex_mcp_inventory(terminal, _MCP_SERVICES)
    assert len(pty.enters) == 1
    assert _inventory_actions(terminal) == []


def test_codex_mcp_inventory_rejects_old_inventory_repainted_during_typing(clock):
    from tests.integration.utils.mcp import open_codex_mcp_inventory

    pty = _ScriptedCodexPty(clock, [_McpReply(_mcp_snapshot("failed"), not_before=10)])
    terminal = _McpInventoryTerminal(pty)
    pty.pending.append((0, "\x1b[2J\x1b[H" + _mcp_snapshot().replace("\n", "\r\n")))

    with pytest.raises(AssertionError, match="did not connect with the expected tools") as error:
        open_codex_mcp_inventory(terminal, _MCP_SERVICES)

    assert "fixture_metadata: failed (1 tool)" in str(error.value)
    assert "fixture_metadata: connected (1 tool)" not in str(error.value)
    assert len(pty.enters) == 1
    assert clock.elapsed >= 10
    assert _inventory_actions(terminal) == []


def test_codex_mcp_inventory_bounds_permanent_startup(clock):
    from tests.integration.utils.mcp import open_codex_mcp_inventory

    pty = _ScriptedCodexPty(clock, [_McpReply(_mcp_snapshot("starting"))])
    terminal = _McpInventoryTerminal(pty)
    with pytest.raises(AssertionError, match="did not connect with the expected tools"):
        open_codex_mcp_inventory(terminal, {"ug_e2e.tools.fixture_metadata": "describe_fixture"})
    assert len(pty.enters) > 1
    assert all(at < _MCP_BUDGET for at, _ in pty.typed)
    assert clock.elapsed <= _MCP_BUDGET
    assert _inventory_actions(terminal) == []


@pytest.mark.parametrize(
    "replies",
    [
        pytest.param(
            [_McpReply(_mcp_snapshot("starting"), not_before=_MCP_BUDGET - 1)],
            id="snapshot-just-before-deadline",
        ),
        pytest.param(
            [
                _McpReply(_mcp_snapshot("starting"), not_before=100),
                _McpReply(_mcp_snapshot(), echo_delay=18),
            ],
            id="echo-settles-at-deadline",
        ),
    ],
)
def test_codex_mcp_inventory_stops_submitting_once_the_budget_expires(clock, replies):
    from tests.integration.utils.mcp import open_codex_mcp_inventory

    pty = _ScriptedCodexPty(clock, replies)
    terminal = _McpInventoryTerminal(pty)
    with pytest.raises(AssertionError, match="did not connect with the expected tools") as error:
        open_codex_mcp_inventory(terminal, _MCP_SERVICES)
    assert "ug_e2e-tools-fixture_metadata: starting (1 tool)" in str(error.value)
    assert all(at < _MCP_BUDGET for at, _ in pty.typed)
    assert _inventory_actions(terminal) == []


@pytest.mark.parametrize("echo_delay, connects", [(10, True), (60, False)])
def test_codex_mcp_inventory_bounds_input_echo_by_the_remaining_budget(clock, echo_delay, connects):
    from tests.integration.utils.mcp import open_codex_mcp_inventory

    pty = _ScriptedCodexPty(
        clock,
        [
            _McpReply(_mcp_snapshot("starting"), not_before=100),
            _McpReply(_mcp_snapshot(), echo_delay=echo_delay),
        ],
    )
    terminal = _McpInventoryTerminal(pty)
    if connects:
        inventory = open_codex_mcp_inventory(terminal, _MCP_SERVICES)
        assert "fixture_metadata: connected (1 tool)" in inventory
    else:
        with pytest.raises(AssertionError, match="typed input") as error:
            open_codex_mcp_inventory(terminal, _MCP_SERVICES)
        assert "ug_e2e-tools-fixture_metadata: starting (1 tool)" in str(error.value)
        assert len(pty.enters) == 1
    assert clock.elapsed <= _MCP_BUDGET


@pytest.mark.parametrize("echo_delay", [10, _MCP_BUDGET + 1])
@pytest.mark.parametrize("starting_snapshots", [0, 1])
def test_codex_mcp_inventory_requires_fresh_echo_despite_visible_history(
    clock, echo_delay, starting_snapshots
):
    from tests.integration.utils.mcp import open_codex_mcp_inventory

    pty = _ScriptedCodexPty(
        clock,
        [_McpReply("› /mcp verbose\n\n" + _mcp_snapshot("starting"))] * starting_snapshots
        + [_McpReply(_mcp_snapshot(), echo_delay=echo_delay)],
    )
    terminal = _McpInventoryTerminal(pty)
    pty.pending.append((0, "› /mcp verbose\r\n"))
    terminal.read()

    if echo_delay < _MCP_BUDGET:
        inventory = open_codex_mcp_inventory(terminal, _MCP_SERVICES)
        assert "fixture_reader: connected (1 tool)" in inventory
        assert len(pty.enters) == starting_snapshots + 1
        typed_at = [at for at, keys in pty.typed if keys == "/mcp verbose"][-1]
        assert pty.enters[-1] >= typed_at + echo_delay
    else:
        with pytest.raises(AssertionError, match="typed input"):
            open_codex_mcp_inventory(terminal, _MCP_SERVICES)
        assert len(pty.enters) == starting_snapshots
        assert _inventory_actions(terminal) == []
    assert all(at < _MCP_BUDGET for at, _ in pty.typed)
    assert clock.elapsed <= _MCP_BUDGET


@pytest.mark.parametrize(
    "split_before", ["  • ug_e2e-tools-fixture_metadata", "    • Tools: read_fixture"]
)
def test_codex_mcp_inventory_waits_for_native_split_response(clock, split_before):
    from tests.integration.utils.mcp import open_codex_mcp_inventory

    snapshot = _mcp_snapshot().replace("\n", "\r\n")
    split_at = snapshot.index(split_before)
    # Codex 0.156 clears the previous composer before writing each response redraw.
    chunks = (
        (0, "\x1b[9;1H\x1b[J• Loading MCP inventory…\x1b[13;1H› Ask Codex to do anything"),
        (1, "\x1b[9;1H\x1b[J" + snapshot[:split_at]),
        (10, snapshot[split_at:]),
    )
    pty = _ScriptedCodexPty(clock, [_McpReply("", stream_chunks=chunks)])
    terminal = _McpInventoryTerminal(pty)
    inventory = open_codex_mcp_inventory(terminal, _MCP_SERVICES)
    assert "fixture_metadata: connected (1 tool)" in inventory
    assert "fixture_reader: connected (1 tool)" in inventory
    assert "• Tools: read_fixture" in inventory
    assert len(pty.enters) == 1
    assert clock.elapsed >= pty.enters[0] + 10
    assert _inventory_actions(terminal) == [{"reason": "codex-mcp-inventory", "screen": inventory}]


# Claude Code 2.1.353 renamed its workspace-trust dialog header and still defaults the
# selection to "No, exit"; captured in CI run 50398361083. Emulated with a real pty so boot
# must navigate to "Yes, I trust this folder" instead of accepting the default.
_TRUST_EMULATOR = """
import os, sys, termios, tty

fd = sys.stdin.fileno()
old = termios.tcgetattr(fd)
tty.setraw(fd)
options = ["No, exit", "Yes, I trust this folder"]
selected = 0


def render(markers):
    sys.stdout.write(
        "\\x1b[2J\\x1b[H"
        + "\\r\\n".join(
            [
                "✔ Starting Claude Code",
                " Trust this folder?",
                f" {os.getcwd()}",
                " Files here can run code without asking.",
                f" {markers[0]} {options[0]}",
                f" {markers[1]} {options[1]}",
                " enter to confirm · esc to cancel",
                "",
            ]
        )
    )
    sys.stdout.flush()


render(["❯", " "])
try:
    buffer = b""
    while True:
        buffer += sys.stdin.buffer.read(1)
        while buffer:
            if buffer.startswith(b"\\x1b[B"):
                buffer = buffer[3:]
                selected = min(selected + 1, len(options) - 1)
                render([" ", "❯"])
            elif buffer.startswith(b"\\r"):
                buffer = buffer[1:]
                if selected == 0:
                    sys.exit(3)
                sys.stdout.write(
                    "\\x1b[2J\\x1b[H" + "\\r\\n".join([" Claude Code", " ❯ ", ""])
                )
                sys.stdout.flush()
            elif buffer in (b"\\x1b", b"\\x1b["):
                break  # wait for the rest of the escape sequence
            else:
                buffer = buffer[1:]
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
"""


@pytest.mark.skipif(os.name == "nt", reason="emulator uses POSIX termios raw mode")
def test_boot_answers_claude_2_1_353_folder_trust_instead_of_the_default(tmp_path):
    root = tmp_path / "session"
    root.mkdir()
    (tmp_path / "project").mkdir()
    session = UserSession(root, tmp_path / "project", Path(sys.executable), tmp_path / "artifacts")
    with AgentTerminal(
        session, "claude", [sys.executable, "-c", _TRUST_EMULATOR], "trust-boot"
    ) as tui:
        # The emulator exits 3 if boot ever presses Enter on the "No, exit"
        # default, so reaching the ready prompt is itself the regression check.
        tui.boot()
