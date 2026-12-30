"""Offline checks for CUJ bearer minting, leak reporting, terminal waits, and task helpers."""

import gzip
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.e2e_cuj import test_cuj2_mps_mcp as cuj2
from tests.e2e_cuj import test_cuj3_mcp as mcp_registration
from tests.e2e_cuj import test_cuj9_model_sources as cuj9
from tests.e2e_cuj.base import bearer
from tests.e2e_cuj.helpers import constants
from tests.e2e_cuj.helpers import poll as poll_module
from tests.e2e_cuj.helpers.constants import (
    CLAUDE,
    CLAUDE_HAIKU_MODEL,
    CODEX,
    COPILOT,
    INFERENCE_PATHS,
    CodingAgent,
)
from tests.e2e_cuj.helpers.desktop import PERSONAL_DESKTOP_FILES, enable_claude_desktop
from tests.e2e_cuj.helpers.evidence import (
    assert_inference_evidence,
    assert_models,
    claude_file_task,
    served_inference_request,
    task_inference_request,
)
from tests.e2e_cuj.helpers.poll import poll
from tests.e2e_cuj.helpers.session import (
    MACHINE_WIDE_LEAK,
    MachineWideLeak,
    UserSession,
    dirty_runner_message,
    record_machine_wide_leak,
    temporary_session_environment,
)
from tests.e2e_cuj.helpers.skills import codex_exec_final_answer
from tests.e2e_cuj.helpers.terminal import Terminal
from tests.e2e_cuj.helpers.workspace import Workspace
from tests.e2e_cuj.test_cuj3_models import _catalog_display_names, _record_codex_catalog_mismatch


def _client(headers):
    return SimpleNamespace(config=SimpleNamespace(authenticate=lambda: headers))


def test_bearer_returns_the_token_from_the_authorization_header():
    assert bearer(_client({"Authorization": "Bearer minted-token"})) == "minted-token"


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Basic abc"}],
)
def test_bearer_rejects_a_missing_or_non_bearer_authorization(headers):
    with pytest.raises(RuntimeError, match="did not return a bearer token"):
        bearer(_client(headers))


def test_temporary_session_environment_restores_values_after_failure():
    session = SimpleNamespace(env={"existing": "before", "empty": "", "removed": "keep"})
    original = session.env.copy()
    with pytest.raises(RuntimeError, match="test failure"):
        with temporary_session_environment(
            session, {"existing": "during", "empty": None, "removed": None, "new": "value"}
        ):
            assert session.env == {"existing": "during", "new": "value"}
            raise RuntimeError("test failure")
    assert session.env == original


def test_refresh_bearer_keeps_a_journey_selected_workspace_bearer(tmp_path):
    session = UserSession(tmp_path, Path("/installed/ug"), tmp_path / "artifacts", "first")
    session.refresh_bearer("second")
    assert session.env["DATABRICKS_BEARER"] == "second"
    session.install_bearer("phase-b")
    session.refresh_bearer("third")
    assert session.env["DATABRICKS_BEARER"] == "phase-b"


def test_redact_scrubs_bearers_replaced_by_a_refresh_or_phase_switch(tmp_path):
    session = UserSession(tmp_path, Path("/installed/ug"), tmp_path / "artifacts", "first-token")
    session.refresh_bearer("second-token")
    session.install_bearer("phase-b-token")
    redacted = session.redact("first-token second-token phase-b-token")
    assert redacted == "<redacted> <redacted> <redacted>"


def test_desktop_setup_can_repeat_in_a_shared_cuj_home(tmp_path):
    session = UserSession(tmp_path, Path("/installed/ug"), tmp_path / "artifacts", "token")
    workspace = "https://workspace.example.com"
    config_library = enable_claude_desktop(session, workspace)
    unrelated = config_library / "other-profile.json"
    unrelated.write_bytes(b'{"userSetting":"keep"}')

    assert enable_claude_desktop(session, workspace) == config_library

    assert unrelated.read_bytes() == b'{"userSetting":"keep"}'
    for name, contents in PERSONAL_DESKTOP_FILES.items():
        assert (config_library / name).read_bytes() == contents
    assert Path(session.env["DATABRICKS_CONFIG_FILE"]).read_text() == (
        f"[cuj-managed]\nhost = {workspace}\nauth_type = databricks-cli\n"
    )


@pytest.mark.parametrize("conflict", ["Claude-3p", "Claude-3p/configLibrary"])
def test_desktop_setup_rejects_a_file_where_a_directory_is_needed(tmp_path, conflict):
    session = UserSession(tmp_path, Path("/installed/ug"), tmp_path / "artifacts", "token")
    path = Path(session.env["XDG_CONFIG_HOME"]) / conflict
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"keep")

    with pytest.raises(FileExistsError):
        enable_claude_desktop(session, "https://workspace.example.com")

    assert path.read_bytes() == b"keep"


def _leak_fixture(tmp_path, monkeypatch, leaked_names):
    managed = tmp_path / "etc"
    managed.mkdir()
    paths = tuple(managed / name for name in ("claude.json", "codex.toml"))
    for path in paths:
        if path.name in leaked_names:
            path.write_text("{}")
    monkeypatch.setattr(constants, "MANAGED_PATHS", paths)
    request = SimpleNamespace(
        config=SimpleNamespace(stash=pytest.Stash()),
        node=SimpleNamespace(nodeid="tests/e2e_cuj/test_x.py::TestLeaky"),
    )
    return request, paths


def test_teardown_leak_names_the_culprit(tmp_path, monkeypatch):
    request, paths = _leak_fixture(tmp_path, monkeypatch, {"claude.json"})

    record_machine_wide_leak(request)

    leak = request.config.stash[MACHINE_WIDE_LEAK]
    assert leak == MachineWideLeak("tests/e2e_cuj/test_x.py::TestLeaky", (str(paths[0]),))
    assert paths[0].exists(), "Leak handling must not touch machine-wide files"
    message = dirty_runner_message(leak)
    assert "TestLeaky" in message
    assert repr(str(paths[0])) in message


def test_clean_teardown_records_no_leak(tmp_path, monkeypatch):
    request, _ = _leak_fixture(tmp_path, monkeypatch, set())
    record_machine_wide_leak(request)
    leak = request.config.stash.get(MACHINE_WIDE_LEAK, None)
    assert leak is None
    assert dirty_runner_message(leak) == (
        "Existing machine-wide agent settings; use a clean disposable runner. Nothing was changed."
    )


# These fakes are shebang scripts that drive the tty with termios, which Windows lacks.
requires_pty = pytest.mark.skipif(sys.platform == "win32", reason="fake ug needs POSIX termios")


def _fake_ug(tmp_path, body):
    """A real executable standing in for `ug`, so the real PTY driver runs offline."""
    (tmp_path / "fake_ug.py").write_text(body)
    if sys.platform == "win32":
        script = tmp_path / "ug.cmd"
        script.write_text(f'@"{sys.executable}" "%~dp0fake_ug.py" %*\r\n')
    else:
        script = tmp_path / "ug"
        script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/fake_ug.py" "$@"\n')
        script.chmod(0o755)
    return UserSession(tmp_path, script, tmp_path / "artifacts", "token")


@requires_pty
@pytest.mark.parametrize(
    ("version", "review_hooks"),
    [
        ("0.154.0", False),
        ("0.165.0", False),
        ("0.165.0", True),
        ("0.174.0", False),
        ("0.174.0", True),
    ],
)
def test_codex_boot_waits_for_session_after_startup_draft(tmp_path, version, review_hooks):
    """Replay startup screens offline; the draft can precede native hook review."""
    cwd = tmp_path / "project with spaces"
    header = f"  >_ OpenAI Codex (v{version})\n     {cwd}"
    draft = header + "\n\n\n› Ask Codex to do anything\n\n  ? for shortcuts"
    if version == "0.154.0":
        draft = draft.replace(str(cwd), "loading")
    status = f"  GPT-6-Sol default · {cwd}"
    ready = header + f"\n\n› Ask Codex to do anything\n\n{status}\n  ? for shortcuts"
    if version == "0.174.0":
        ready = ready.replace(f"\n\n{status}", f"\n───\n\n===\n{status}")
    review = (
        "  Hooks need review\n  2 hooks are new or changed.\n"
        "  Hooks can run outside the sandbox after you trust them.\n\n"
        "› 1. Review hooks\n  2. Trust all and continue\n"
        "  3. Continue without trusting (hooks won't run)\n\n"
        "  enter confirm · esc skip"
    )
    if version == "0.174.0":
        review = ready + "\n\n" + review
    selected = review.replace("› 1.", "  1.").replace("  2.", "› 2.")
    session = _fake_ug(
        tmp_path,
        f"""import sys, time, tty
tty.setraw(sys.stdin.fileno())
def show(text):
    print("\\x1b[2J\\x1b[H" + text.replace("\\n", "\\r\\n"), end="", flush=True)
show({draft!r})
time.sleep(1.5)
if {review_hooks!r}:
    show({review!r})
    assert sys.stdin.read(3) == "\\x1b[B"
    show({selected!r})
    assert sys.stdin.read(1) == "\\r"
show({ready!r})
typed = ""
while True:
    key = sys.stdin.read(1)
    if key == "\\r":
        break
    typed += key
    show({ready!r}.replace("Ask Codex to do anything", typed))
assert typed == "ready check", repr(typed)
""",
    )
    with Terminal(session, "codex-startup", [], agent=CODEX) as tui:
        tui.boot(timeout=10)
        assert status in tui.visible
        tui.submit("ready check")
        tui.finish(timeout=5)


@pytest.mark.parametrize(
    ("args", "agent"),
    [([], None), ([], "gemini"), (["status"], None), ([CLAUDE], CODEX)],
)
def test_terminal_rejects_a_missing_unsupported_or_mismatched_agent(tmp_path, args, agent):
    session = UserSession(tmp_path, Path("/installed/ug"), tmp_path / "artifacts", "token")
    with pytest.raises(ValueError, match="requires a Claude or Codex command or bare ug agent"):
        Terminal(session, "rejected", args, agent=agent)


@pytest.mark.parametrize(
    ("agent", "prompt"),
    [(CLAUDE, "Do you want to proceed?"), (CODEX, "Would you like to run the following command?")],
)
def test_wait_until_rejects_a_permission_prompt(tmp_path, agent, prompt):
    session = _fake_ug(tmp_path, f"import time\nprint({prompt!r}, flush=True)\ntime.sleep(30)\n")
    with Terminal(session, "rejects", [], agent=agent) as tui:
        with pytest.raises(AssertionError, match="Unexpected permission request"):
            tui.wait_until(lambda: False, "never", timeout=10)


def test_wait_until_completes_when_done(tmp_path):
    done = tmp_path / "done"
    session = _fake_ug(
        tmp_path,
        "import pathlib, time\nprint('working', flush=True)\n"
        f"pathlib.Path({str(done)!r}).touch()\ntime.sleep(30)\n",
    )
    with Terminal(session, "completes", [], agent=CODEX) as tui:
        tui.wait_until(done.exists, "the done marker", timeout=10)
        assert "working" in tui.visible


def test_wait_until_lets_on_screen_answer_an_expected_dialog(tmp_path):
    done = tmp_path / "done"
    session = _fake_ug(
        tmp_path,
        "import pathlib, time\nprint('Allow this call?', flush=True)\ninput()\n"
        f"print('allowed', flush=True)\npathlib.Path({str(done)!r}).touch()\ntime.sleep(30)\n",
    )
    answered = []

    def approve(screen):
        if "Allow this call?" in screen and not answered:
            tui.send("\r", "allow the expected call")
            answered.append(screen)
            return True
        return False

    with Terminal(session, "approves", [], agent=CODEX) as tui:
        tui.wait_until(done.exists, "the approved call", timeout=10, on_screen=approve)
        assert len(answered) == 1
        assert "allowed" in tui.visible


@requires_pty
def test_wait_until_acknowledges_ready_billing_notices_and_observes_dismissal(tmp_path):
    """A rendered notice can precede its input handler and appear again for a child."""
    done = tmp_path / "done"
    script = tmp_path / "ug"
    script.write_text(
        f"""#!{sys.executable}
import sys
import termios
import time
import tty
from pathlib import Path

tty.setraw(sys.stdin.fileno())
for _ in range(2):
    print("\\x1b[2J\\x1b[HWe're changing auto mode to no longer charge for classifier requests", flush=True)
    print("Nothing breaks: auto mode keeps working", flush=True)
    print("Enter to continue · Esc to cancel", flush=True)
    time.sleep(0.2)
    termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    assert sys.stdin.read(1) == "\\r"
    print("\\x1b[2J\\x1b[HWorking", flush=True)
    time.sleep(0.8)
Path({str(done)!r}).touch()
time.sleep(30)
"""
    )
    script.chmod(0o755)
    session = UserSession(tmp_path, script, tmp_path / "artifacts", "token")
    with Terminal(session, "billing-notices", [], agent=CLAUDE) as tui:
        tui.wait_until(done.exists, "completed work after both billing notices", timeout=10)
        acknowledgements = [
            action
            for action in tui.actions
            if action["reason"] == "acknowledge auto-mode classifier billing notice"
        ]
        assert len(acknowledgements) == 2
        assert all(action["keys"] == "\r" for action in acknowledgements)
        assert "Enter to continue" not in tui.visible


@requires_pty
@pytest.mark.parametrize(
    "view",
    [
        "empty",
        "completed",
        "completed_empty_history",
        "completed_latest",
        "completed_latest_lowercase",
        "running_latest",
        "mixed_latest_lowercase",
        "mixed_latest",
        "scheduled_latest",
        "partial_latest",
        "empty_latest",
        "transcript_latest",
        "detail",
        "detail_lowercase",
        "routed_detail",
        "resumed",
        "running",
        "detail_running",
        "routed_detail_running",
        "detail_transcript",
        "mixed",
        "mixed_empty_history",
        "scheduled",
        "partial",
        "partial_empty_history",
        "nonempty_history",
        "transcript",
    ],
)
def test_claude_waits_for_background_task_completion_before_exit(tmp_path, view):
    """An offline terminal fixture requires /tasks, completion, Escape, then /exit."""
    views = {
        "empty": "No tasks currently running",
        "completed": (
            "Background\n\n  Completed (2)\n"
            "❯ ✔ ug_subagent_two   done · Haiku 4.5\n"
            "  ✔ ug_subagent_one   done · Sonnet 5\n\n"
            "↑/↓ to select · Enter to view · Esc to close"
        ),
        "detail": (
            "Background task update waiting while this panel is open\n"
            "agent › Read file contents\n"
            "✔ Completed · 13s · 12.8k tokens · 3 tools · Haiku 4.5\n\n"
            "Prompt\nPlease share the contents of the file you read.\n\n"
            "← to go back · Esc/Enter/Space to close · f to foreground"
        ),
        "detail_running": (
            "agent › Read file contents\n"
            "Running · 4s · 2 tools · Haiku 4.5\n\n"
            "Prompt\nPlease share the contents of the file you read.\n\n"
            "← to go back · Esc/Enter/Space to close · f to foreground"
        ),
        "running": (
            "Background\n\n  Running (1)\n❯ ug_subagent_one   running · Sonnet 5\n\n"
            "↑/↓ to select · Enter to view · Esc to close"
        ),
        "mixed": (
            "Background\n\n  Running (1)\n❯ ug_subagent_one   running · Sonnet 5\n"
            "  Completed (1)\n  ✔ ug_subagent_two   done · Haiku 4.5\n\n"
            "↑/↓ to select · Enter to view · Esc to close"
        ),
        "scheduled": (
            "Background\n\n  Scheduled (1)\n❯ scheduled task · Runs once in 1m\n"
            "  Completed (1)\n  ✔ ug_subagent_two   done · Haiku 4.5\n\n"
            "↑/↓ to select · Enter to view · Esc to close"
        ),
        "partial": (
            "Background\n\n  Completed (2)\n❯ ✔ ug_subagent_one   done · Sonnet 5\n\n"
            "↑/↓ to select · Enter to view · Esc to close"
        ),
        "transcript": ("Background\n\n  Completed (1)\n✔ ug_subagent_one   done · Sonnet 5\n\n❯"),
    }
    for name in ("detail", "detail_running"):
        views[f"routed_{name}"] = views[name].replace(
            "agent ›", "ug-smart-router:ucode-route-claude-haiku-4-5-83f7d1b2 ›"
        )
    views["detail_transcript"] = views["routed_detail"].split("← to go back")[0]
    for name in ("completed", "mixed", "partial"):
        views[f"{name}_empty_history"] = views[name].replace(
            "↑/↓ to select", "  Earlier in this session (0)\n\n↑/↓ to select"
        )
    views["nonempty_history"] = views["completed_empty_history"].replace(
        "Earlier in this session (0)", "Earlier in this session (1)"
    )
    for name in ("completed", "running", "mixed", "scheduled", "partial", "transcript"):
        views[f"{name}_latest"] = (
            views[name]
            .replace("Completed (2)", "Completed")
            .replace("Completed (1)", "Completed")
            .replace("↑/↓ to select", "↑/↓ to navigate")
        )
    views["completed_latest"] = views["completed_latest"].replace(
        "↑/↓ to navigate", "  Earlier in this session (0)\n\n↑/↓ to navigate"
    )
    views["partial_latest"] = views["partial_latest"].replace("done · Sonnet 5", "")
    views["empty_latest"] = (
        "Background\n\nCompleted\n\n↑/↓ to navigate · Enter to view · Esc to close"
    )
    # 2.1.341 lowercases the footer key names; running rows must still keep the wait open.
    for name in ("completed_latest", "mixed_latest", "detail"):
        views[f"{name}_lowercase"] = (
            views[name]
            .replace("Enter to view · Esc", "enter to view · esc")
            .replace("Esc/Enter/Space", "esc/enter/space")
        )
    views["resumed"] = views["mixed"]
    complete = view in (
        "empty",
        "completed",
        "completed_empty_history",
        "completed_latest",
        "completed_latest_lowercase",
        "nonempty_history",
        "detail",
        "detail_lowercase",
        "routed_detail",
        "resumed",
    )
    script = tmp_path / "ug"
    script.write_text(
        f"""#!{sys.executable}
import sys
import select
import termios
import time
import tty

print("❯", flush=True)
assert sys.stdin.readline().strip() == "/tasks"
print("Background tasks: scheduled task · Runs once in 1m", flush=True)
time.sleep(0.8)
previous = termios.tcgetattr(sys.stdin.fileno())
tty.setraw(sys.stdin.fileno())
print("\\x1b[2J\\x1b[H" + {views[view]!r}.replace("\\n", "\\r\\n"), flush=True)
if {view == "resumed"!r}:
    time.sleep(0.8)
    assert not select.select([sys.stdin], [], [], 0)[0], "Exited with a resumed child running"
    print("\\x1b[2J\\x1b[H" + {views["completed"]!r}.replace("\\n", "\\r\\n"), flush=True)
assert sys.stdin.read(1) == "\\x1b"
termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, previous)
print("\\x1b[2J\\x1b[H❯", flush=True)
assert sys.stdin.readline().strip() == "/exit"
"""
    )
    script.chmod(0o755)
    session = UserSession(tmp_path, script, tmp_path / "artifacts", "token")
    with Terminal(session, "waits-before-exit", [], agent=CLAUDE) as tui:
        if complete:
            tui.wait_for_background_tasks(timeout=5)
            tui.exit_normally()
            assert tui.child.exitstatus == 0
            close = next(
                action
                for action in tui.actions
                if action["reason"] == "close the completed background-task view"
            )
            assert views[view].splitlines()[0] in close["screen_before"]
            if view == "resumed":
                assert "Running (1)" not in close["screen_before"]
                assert "Completed (2)" in close["screen_before"]
        else:
            with pytest.raises(AssertionError, match="task view reporting no running tasks"):
                tui.wait_for_background_tasks(timeout=2)
            assert not tui.ended
            assert not any("/exit" in action["keys"] for action in tui.actions)


def test_mcp_list_poll_retries_a_failed_probe_until_rows_match(monkeypatch):
    monkeypatch.setattr(poll_module.time, "sleep", lambda seconds: None)
    healthy = "\n".join(
        rows[0] for rows in mcp_registration._expected_fixture_server_rows().values()
    )
    failed = healthy.replace(
        f"{CLAUDE}, {COPILOT}, {CODEX} connected",
        f"{CLAUDE}:failed {COPILOT}:enabled {CODEX}:enabled",
        1,
    )
    assert failed != healthy
    outputs = [failed, failed, healthy, "unused"]
    session = SimpleNamespace(
        run=lambda *args, timeout: SimpleNamespace(stdout=outputs.pop(0), stderr="")
    )
    output = mcp_registration._poll_mcp_list(session)
    assert output == f"{healthy}\n"
    assert outputs == ["unused"]


def test_claude_file_task_names_the_absolute_path_without_the_answer(tmp_path):
    session = UserSession(tmp_path, Path("/installed/ug"), tmp_path / "artifacts", "token")
    task = claude_file_task(session)
    path = session.cwd / task.filename
    assert path.read_text() == task.value + "\n"
    assert str(path) in task.prompt
    assert task.value not in task.prompt


def test_poll_returns_the_first_accepted_value():
    values = iter([0, 0, 2, 5])
    assert poll(lambda: next(values), timeout=10, interval=0) == 2


def test_poll_returns_the_last_value_at_the_timeout():
    calls = []
    assert poll(lambda: calls.append(1) or (0, 1), timeout=0, interval=0, done=all) == (
        0,
        1,
    )
    assert calls == [1]


def test_agent_configs_rejects_a_duplicate_agent():
    entry = {"agent": CodingAgent.CODEX, "config": {}}
    with pytest.raises(AssertionError, match="Duplicate enabled agents"):
        Workspace.agent_configs({"enabled_agents": [entry, entry]})
    assert Workspace.agent_configs({"enabled_agents": [entry]}) == {CodingAgent.CODEX: {}}


def _catalog_workspace(pages):
    calls = []
    # A parametrized list is shared by a test's reruns, so consume a copy.
    remaining = list(pages)

    def do(method, path, headers, query):
        calls.append((path, dict(headers), dict(query)))
        return remaining.pop(0)

    workspace = SimpleNamespace(client=SimpleNamespace(api_client=SimpleNamespace(do=do)))
    return workspace, calls


def test_codex_catalog_mismatch_records_only_bounded_request_evidence(tmp_path):
    def do(method, path, headers, response_headers):
        assert method == "GET"
        assert path == "/ai-gateway/codex/v1/models"
        assert headers == {"Databricks-Model-Service-Parent-Schema": "ug_e2e.models"}
        assert response_headers == ["X-Databricks-Request-Id", "X-Request-Id"]
        return {
            "X-Databricks-Request-Id": "request-123",
            "X-Request-Id": "Bearer private-token",
            "models": [{"slug": "ug_e2e.models.gemini_flash", "visibility": "list"}],
            "secret": "private-token",
        }

    workspace = SimpleNamespace(client=SimpleNamespace(api_client=SimpleNamespace(do=do)))
    session = UserSession(tmp_path, Path("/installed/ug"), tmp_path / "artifacts", "token")
    evidence = {}
    catalog = _catalog_display_names(workspace, CODEX, "ug_e2e.models", evidence=evidence)
    assert set(catalog) == {"ug_e2e.models.gemini_flash"}
    _record_codex_catalog_mismatch(session, evidence)

    text = (session.artifacts / "codex-parent-catalog-mismatch.json").read_text()
    record = json.loads(text)
    assert record["request_ids"] == {"X-Databricks-Request-Id": "request-123", "X-Request-Id": None}
    assert record["started_at"] <= record["completed_at"]
    assert record["parent_schema"] == "ug_e2e.models"
    assert "private-token" not in text


def test_codex_catalog_diagnostics_do_not_mask_storage_failure(tmp_path):
    session = UserSession(tmp_path, Path("/installed/ug"), tmp_path / "artifacts", "token")
    session.artifacts = tmp_path / "missing" / "artifacts"
    _record_codex_catalog_mismatch(session, {"started_at": "now"})
    assert not (session.artifacts / "codex-parent-catalog-mismatch.json").exists()


def _anthropic_page(models, last_id=None):
    return {
        "data": [{"id": model, "display_name": model.upper()} for model in models],
        "has_more": last_id is not None,
        "last_id": last_id,
    }


def test_catalog_display_names_follows_the_anthropic_cursor():
    workspace, calls = _catalog_workspace([_anthropic_page(["a"], "a"), _anthropic_page(["b"])])
    assert _catalog_display_names(workspace, CLAUDE, "ug_e2e.models") == {"a": "A", "b": "B"}
    assert [query for _, _, query in calls] == [
        {"limit": "1000"},
        {"limit": "1000", "after_id": "a"},
    ]
    assert calls[0][1]["Anthropic-Version"] == "2023-06-01"


@pytest.mark.parametrize(
    ("pages", "message"),
    [
        ([_anthropic_page(["a"], "a"), _anthropic_page(["a"], "b")], "Repeated catalog model"),
        ([_anthropic_page(["a"], "x"), _anthropic_page(["b"], "x")], "pagination cursor"),
    ],
)
def test_catalog_display_names_rejects_repeated_pages(pages, message):
    workspace, _ = _catalog_workspace(pages)
    with pytest.raises(AssertionError, match=message):
        _catalog_display_names(workspace, CLAUDE, "ug_e2e.models")


@pytest.fixture(params=["adaptive", "enabled"])
def thinking_display_exchange(request):
    model = "ug_e2e.models.claude_sonnet"
    task = SimpleNamespace(prompt="Read the task file")
    thinking = {"type": request.param, "display": "updates"}
    if request.param == "enabled":
        thinking["budget_tokens"] = 31999
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": task.prompt}],
        "tools": [{"name": "Read"}],
        "thinking": thinking,
        "output_config": {"effort": "high"},
    }
    requests = [
        SimpleNamespace(sequence=1, method="POST", path=INFERENCE_PATHS[CLAUDE], payload=payload),
        SimpleNamespace(
            sequence=2,
            method="POST",
            path=INFERENCE_PATHS[CLAUDE],
            payload={
                **payload,
                "thinking": {key: value for key, value in thinking.items() if key != "display"},
            },
        ),
    ]
    error = json.dumps(
        {
            "error_code": "BAD_REQUEST",
            "message": json.dumps(
                {
                    "message": f"thinking.{request.param}.display: "
                    "Input should be 'summarized', 'omitted'"
                }
            ),
        }
    ).encode()
    responses = [
        SimpleNamespace(status_code=400, headers={}, body=error),
        SimpleNamespace(status_code=200, headers={}, body=b"successful stream"),
    ]
    recorder = SimpleNamespace(
        requests_after=lambda checkpoint: requests,
        response_for=lambda request, timeout: responses[requests.index(request)],
    )
    return recorder, requests, responses, task, model


@pytest.mark.parametrize("contract", ["catalog", "routing"])
@pytest.mark.parametrize("compressed", [False, True])
def test_cuj_inference_accepts_verified_thinking_display_recovery(
    thinking_display_exchange, compressed, contract
):
    recorder, requests, responses, task, model = thinking_display_exchange
    if compressed:
        responses[0].body = gzip.compress(responses[0].body)
        responses[0].headers = {"content-encoding": "gzip"}
    if contract == "catalog":
        assert_inference_evidence(recorder, 0, CLAUDE, task, model)
    else:
        inference = task_inference_request(requests, CLAUDE, task.prompt)
        assert served_inference_request(recorder, requests, inference, CLAUDE) is requests[1]


@pytest.mark.parametrize(
    "failure",
    [
        "unrelated_400",
        "malformed_error",
        "server_error",
        "missing_retry",
        "failed_retry",
        "empty_retry",
        "changed_model",
        "changed_effort",
        "changed_budget",
        "changed_prompt",
        "display_retained",
        "wrong_display",
        "codex",
    ],
)
@pytest.mark.parametrize("contract", ["catalog", "routing"])
def test_cuj_inference_rejects_unverified_recovery(thinking_display_exchange, failure, contract):
    recorder, requests, responses, task, model = thinking_display_exchange
    agent = CLAUDE
    if failure == "unrelated_400":
        responses[0].body = responses[0].body.replace(b".display", b".other_field")
    elif failure == "malformed_error":
        responses[0].body = b"not JSON"
    elif failure == "server_error":
        responses[0].status_code = 500
    elif failure == "missing_retry":
        requests.pop()
    elif failure == "failed_retry":
        responses[1].status_code = 400
    elif failure == "empty_retry":
        responses[1].body = b""
    elif failure == "changed_model":
        requests[1].payload["model"] = "ug_e2e.models.claude_haiku"
    elif failure == "changed_effort":
        requests[1].payload["output_config"] = {}
    elif failure == "changed_budget":
        requests[1].payload["thinking"]["budget_tokens"] = 1000
    elif failure == "changed_prompt":
        requests[1].payload["messages"] = [{"role": "user", "content": "A different task"}]
    elif failure == "display_retained":
        requests[1].payload["thinking"] = {"type": "adaptive", "display": "updates"}
    elif failure == "wrong_display":
        requests[0].payload["thinking"] = {"type": "adaptive", "display": "summarized"}
    elif failure == "codex":
        agent = CODEX
        for request in requests:
            request.path = INFERENCE_PATHS[CODEX]
            request.payload["input"] = task.prompt
    with pytest.raises(AssertionError):
        if contract == "catalog":
            assert_inference_evidence(recorder, 0, agent, task, model)
        else:
            inference = task_inference_request(requests, agent, task.prompt)
            served_inference_request(recorder, requests, inference, agent)


@pytest.mark.parametrize("agent", [CLAUDE, CODEX])
def test_served_inference_request_keeps_successful_first_attempt(thinking_display_exchange, agent):
    recorder, requests, responses, _, _ = thinking_display_exchange
    responses[0].status_code = 200
    responses[0].body = b"successful stream"
    assert served_inference_request(recorder, requests, requests[0], agent) is requests[0]


@pytest.mark.parametrize(
    "error_envelope",
    ["json_message", "plain_message", "contextual_plain_message", "multiline_plain_message"],
)
@pytest.mark.parametrize(
    "failure",
    [
        None,
        "unrelated_error",
        "unrelated_validation_class",
        "different_binding_field",
        "unrelated_clause",
        "wrong_error_code",
        "missing_retry",
        "failed_retry",
        "empty_retry",
        "changed_model",
        "changed_effort",
        "changed_budget",
        "changed_prompt",
        "changed_tools",
        "changed_display",
        "binding_retained",
        "wrong_binding",
        "wrong_context",
        "interleaved_system",
        "interleaved_metadata",
        "claude",
    ],
)
def test_copilot_block_binding_recovery(thinking_display_exchange, failure, error_envelope):
    recorder, requests, responses, task, model = thinking_display_exchange
    rejected, retry = requests
    rejected.payload["thinking"] = {
        "type": "adaptive",
        "display": "summarized",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }
    retry.payload["thinking"] = {"type": "adaptive", "display": "summarized"}
    message = "thinking.adaptive.block_binding: Extra inputs are not permitted"
    if error_envelope == "json_message":
        message = json.dumps({"message": message})
    elif error_envelope == "contextual_plain_message":
        message = f"Validation error: {message} (request rejected)"
    elif error_envelope == "multiline_plain_message":
        message = "Validation error\n" + message.replace(": ", "\n  ")
    responses[0].body = json.dumps(
        {
            "error_code": "BAD_REQUEST",
            "message": message,
        }
    ).encode()
    agent = COPILOT
    if failure == "unrelated_error":
        responses[0].body = responses[0].body.replace(b"block_binding", b"unrelated")
    elif failure == "unrelated_validation_class":
        responses[0].body = responses[0].body.replace(
            b"Extra inputs are not permitted", b"Invalid value"
        )
    elif failure == "different_binding_field":
        responses[0].body = responses[0].body.replace(b"block_binding", b"block_binding_other")
    elif failure == "unrelated_clause":
        responses[0].body = responses[0].body.replace(
            b"Extra inputs are not permitted",
            b"Invalid value; other_field: Extra inputs are not permitted",
        )
    elif failure == "wrong_error_code":
        responses[0].body = responses[0].body.replace(b"BAD_REQUEST", b"OTHER_ERROR")
    elif failure == "missing_retry":
        requests.pop()
    elif failure == "failed_retry":
        responses[1].status_code = 400
    elif failure == "empty_retry":
        responses[1].body = b""
    elif failure == "changed_model":
        retry.payload["model"] = "other-model"
    elif failure == "changed_effort":
        retry.payload["output_config"] = {}
    elif failure == "changed_budget":
        retry.payload["max_tokens"] = 1
    elif failure == "changed_prompt":
        retry.payload["messages"] = [{"role": "user", "content": "different task"}]
    elif failure == "changed_tools":
        retry.payload["tools"] = []
    elif failure == "changed_display":
        retry.payload["thinking"].pop("display")
    elif failure == "binding_retained":
        retry.payload["thinking"]["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}
    elif failure == "wrong_binding":
        rejected.payload["thinking"]["block_binding"] = {"prefix_mismatch_behavior": "other"}
    elif failure == "wrong_context":
        retry.payload["metadata"] = {"session_id": "other-session"}
    elif failure in {"interleaved_system", "interleaved_metadata"}:
        unrelated = SimpleNamespace(
            sequence=2,
            method=rejected.method,
            path=rejected.path,
            payload={**retry.payload, failure.removeprefix("interleaved_"): "other context"},
        )
        requests.insert(1, unrelated)
        responses.insert(1, SimpleNamespace(status_code=200, headers={}, body=b"other stream"))
    elif failure == "claude":
        agent = CLAUDE
    if failure in {None, "interleaved_system", "interleaved_metadata"}:
        assert served_inference_request(recorder, requests, rejected, agent) is retry
        cuj9._assert_copilot_inference(recorder, 0, task, model, {model: "databricks"})
    else:
        with pytest.raises(AssertionError):
            served_inference_request(recorder, requests, rejected, agent)
        if agent == COPILOT:
            with pytest.raises(AssertionError):
                cuj9._assert_copilot_inference(recorder, 0, task, model, {model: "databricks"})


@pytest.mark.parametrize("context", ["system", "metadata"])
@pytest.mark.parametrize("changed_model", [False, True])
def test_served_inference_matches_retry_despite_interleaved_traffic(
    thinking_display_exchange, context, changed_model
):
    recorder, requests, responses, _, _ = thinking_display_exchange
    rejected, retry = requests
    unrelated = SimpleNamespace(
        sequence=2,
        method=rejected.method,
        path=rejected.path,
        payload={**retry.payload, context: "parent context"},
    )
    requests.insert(1, unrelated)
    responses.insert(1, SimpleNamespace(status_code=200, headers={}, body=b"parent stream"))
    if changed_model:
        retry.payload["model"] = "wrong model"
        with pytest.raises(AssertionError, match="changed more than the rejected field"):
            served_inference_request(recorder, requests, rejected, CLAUDE)
    else:
        assert served_inference_request(recorder, requests, rejected, CLAUDE) is retry


@pytest.mark.parametrize("delta", ["binding_only", "model", "other_field", "missing_retry"])
def test_copilot_unrecognized_error_reports_only_safe_retry_categories(
    thinking_display_exchange, delta
):
    recorder, requests, responses, _, _ = thinking_display_exchange
    rejected, retry = requests
    rejected.payload["thinking"] = {
        "type": "adaptive",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }
    retry.payload["thinking"] = {"type": "adaptive"}
    rejected.payload["system"] = retry.payload["system"] = "private-system"
    responses[0].body = b'{"error_code":"BAD_REQUEST","message":"Bearer private-token"}'
    if delta == "model":
        retry.payload["model"] = "private-model"
    elif delta == "other_field":
        retry.payload["private-key"] = "private-value"
    elif delta == "missing_retry":
        requests.pop()
    with pytest.raises(AssertionError) as failure:
        served_inference_request(recorder, requests, rejected, COPILOT)
    notes = str(failure.value.__notes__)
    assert "private" not in notes and "Bearer" not in notes
    assert f"'same_context_retry': {delta != 'missing_retry'}" in notes
    if delta != "missing_retry":
        assert f"'only_block_binding_removed': {delta == 'binding_only'}" in notes
        assert f"'other_fields_changed': {delta == 'other_field'}" in notes
        assert "'changed_thinking_fields': ['block_binding']" in notes


@pytest.fixture
def safeguards_exchange(thinking_display_exchange):
    recorder, requests, responses, task, model = thinking_display_exchange
    requests[0].payload["safeguards"] = {"enabled": True}
    requests[1].payload["safeguards"] = {"enabled": True}
    responses[1].status_code = 400
    responses[1].body = json.dumps(
        {
            "error_code": "BAD_REQUEST",
            "message": json.dumps({"message": "safeguards: Extra inputs are not permitted"}),
        }
    ).encode()
    requests.append(
        SimpleNamespace(
            sequence=3,
            method="POST",
            path=INFERENCE_PATHS[CLAUDE],
            payload={
                key: value for key, value in requests[1].payload.items() if key != "safeguards"
            },
        )
    )
    responses.append(SimpleNamespace(status_code=200, headers={}, body=b"successful stream"))
    return recorder, requests, responses, task, model


@pytest.mark.parametrize("contract", ["catalog", "routing"])
@pytest.mark.parametrize("compressed", [False, True])
def test_cuj_inference_accepts_chained_native_compatibility_recovery(
    safeguards_exchange, contract, compressed
):
    recorder, requests, responses, task, model = safeguards_exchange
    if compressed:
        for response in responses[:2]:
            response.body = gzip.compress(response.body)
            response.headers = {"content-encoding": "gzip"}
    if contract == "catalog":
        assert_inference_evidence(recorder, 0, CLAUDE, task, model)
    else:
        inference = task_inference_request(requests, CLAUDE, task.prompt)
        assert served_inference_request(recorder, requests, inference, CLAUDE) is requests[2]


def test_served_inference_accepts_safeguards_recovery_without_display_rejection(
    safeguards_exchange,
):
    recorder, requests, _, _, _ = safeguards_exchange
    assert served_inference_request(recorder, requests, requests[1], CLAUDE) is requests[2]


@pytest.mark.parametrize("contract", ["catalog", "routing"])
@pytest.mark.parametrize(
    "failure",
    [
        "missing_retry",
        "failed_retry",
        "empty_retry",
        "changed_model",
        "changed_effort",
        "changed_budget",
        "changed_prompt",
        "safeguards_retained",
        "unrelated_error",
        "missing_safeguards",
        "codex",
    ],
)
def test_cuj_inference_rejects_unverified_safeguards_recovery(
    safeguards_exchange, contract, failure
):
    recorder, requests, responses, task, model = safeguards_exchange
    agent = CLAUDE
    if failure == "missing_retry":
        requests.pop()
    elif failure == "failed_retry":
        responses[2].status_code = 400
    elif failure == "empty_retry":
        responses[2].body = b""
    elif failure == "changed_model":
        requests[2].payload["model"] = "different-model"
    elif failure == "changed_effort":
        requests[2].payload["output_config"] = {}
    elif failure == "changed_budget":
        requests[2].payload["thinking"] = {"type": "enabled", "budget_tokens": 1000}
    elif failure == "changed_prompt":
        requests[2].payload["messages"] = [{"role": "user", "content": "different task"}]
    elif failure == "safeguards_retained":
        requests[2].payload["safeguards"] = requests[1].payload["safeguards"]
    elif failure == "unrelated_error":
        responses[1].body = responses[1].body.replace(b"safeguards:", b"unrelated:")
    elif failure == "missing_safeguards":
        for request in requests:
            request.payload.pop("safeguards", None)
    elif failure == "codex":
        agent = CODEX
        for request in requests:
            request.path = INFERENCE_PATHS[CODEX]
            request.payload["input"] = task.prompt
    with pytest.raises(AssertionError):
        if contract == "catalog":
            assert_inference_evidence(recorder, 0, agent, task, model)
        else:
            inference = task_inference_request(requests, agent, task.prompt)
            served_inference_request(recorder, requests, inference, agent)


def _codex_retry_exchange(*statuses):
    """One Codex request per status, each resending the same request to the same model."""
    payload = {
        "model": "system.ai.gpt-6-luna",
        "instructions": "base instructions",
        "input": [{"role": "user"}],
        "tools": [{"name": "exec_command"}],
        "reasoning": {"effort": "medium"},
    }
    requests = [
        SimpleNamespace(
            sequence=number, method="POST", path=INFERENCE_PATHS[CODEX], payload=dict(payload)
        )
        for number, _ in enumerate(statuses, 1)
    ]
    responses = [
        SimpleNamespace(
            status_code=status,
            headers={},
            body=b'{"code": "FAILED"}' if status != 200 else b"successful stream",
        )
        for status in statuses
    ]
    recorder = SimpleNamespace(
        requests_after=lambda checkpoint: [r for r in requests if r.sequence > checkpoint],
        response_for=lambda request, timeout: responses[requests.index(request)],
        recorded_response=lambda request, timeout: responses[requests.index(request)],
    )
    return recorder, requests, responses


@pytest.mark.parametrize("status", [500, 502, 504])
def test_served_inference_accepts_codex_retry_after_gateway_5xx(status):
    recorder, requests, _ = _codex_retry_exchange(status, 200)
    assert served_inference_request(recorder, requests, requests[0], CODEX) is requests[1]


@pytest.mark.parametrize("agent", [CLAUDE, CODEX, COPILOT])
def test_served_inference_accepts_any_agents_retry_after_repeated_rate_limits(agent):
    recorder, requests, _ = _codex_retry_exchange(429, 429, 200)
    assert served_inference_request(recorder, requests, requests[0], agent) is requests[2]


def test_served_inference_accepts_codex_retry_after_repeated_5xx_and_interleaved_traffic():
    recorder, requests, _ = _codex_retry_exchange(502, 200, 502, 200)
    # Parent traffic on the same endpoint between the attempts is not the retry.
    requests[1].payload["input"] = [{"role": "user", "content": "parent turn"}]
    assert served_inference_request(recorder, requests, requests[0], CODEX) is requests[3]
    assert served_inference_request(recorder, requests, requests[2], CODEX) is requests[3]


@pytest.mark.parametrize("status", [429, 502])
@pytest.mark.parametrize(
    "failure",
    [
        "no_retry",
        "earlier_success",
        "retry_still_failing",
        "empty_retry",
        "retry_in_flight",
        "changed_input",
        "changed_effort",
        "changed_model",
        "other_path",
    ],
)
def test_served_inference_rejects_unverified_codex_recovery(status, failure):
    recorder, requests, responses = _codex_retry_exchange(status, 200)
    failed = 0
    if failure == "no_retry":
        requests.pop()
    elif failure == "earlier_success":
        # Only a later request can be the retry.
        recorder, requests, responses = _codex_retry_exchange(200, status)
        failed = 1
    elif failure == "retry_still_failing":
        responses[1].status_code = status
    elif failure == "empty_retry":
        responses[1].body = b""
    elif failure == "retry_in_flight":
        recorder.recorded_response = lambda request, timeout: None
    elif failure == "changed_input":
        requests[1].payload["input"] = [{"role": "user", "content": "different task"}]
    elif failure == "changed_effort":
        # Any field counts, not only the conversation: the whole request must match.
        requests[1].payload["reasoning"] = {"effort": "low"}
    elif failure == "changed_model":
        requests[1].payload["model"] = "system.ai.other"
    elif failure == "other_path":
        requests[1].path = "/other"
    with pytest.raises(AssertionError, match="status"):
        served_inference_request(recorder, requests, requests[failed], CODEX)


@pytest.mark.parametrize(("status", "agent"), [(403, CODEX), (404, CODEX), (502, CLAUDE)])
def test_served_inference_rejects_other_errors_even_when_a_retry_succeeds(status, agent):
    # Only a rate limit, or a gateway 5xx that Codex retried, is transient.
    recorder, requests, _ = _codex_retry_exchange(status, 200)
    with pytest.raises(AssertionError, match="status"):
        served_inference_request(recorder, requests, requests[0], agent)


def test_assert_models_maps_native_aliases():
    alias = "anthropic.claude-haiku-4-5-20251001-v1:0"
    assert_models([alias, CLAUDE_HAIKU_MODEL], CLAUDE_HAIKU_MODEL)
    with pytest.raises(AssertionError):
        assert_models([CLAUDE_HAIKU_MODEL, "system.ai.claude-sonnet-4-6"], CLAUDE_HAIKU_MODEL)


def _mcp_native_records(task, agent):
    calls, results = [], []
    for service, tool in mcp_registration.SERVICES.items():
        if agent == CLAUDE:
            calls.append(
                {
                    "type": "tool_use",
                    "id": tool,
                    "name": f"mcp__{mcp_registration.registered_name(service)}__{tool}",
                    "input": {"run_id": task.run_id},
                }
            )
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tool,
                    "content": json.dumps({"result": task.expected[tool]}),
                }
            )
        else:
            calls.append(
                {
                    "type": "function_call",
                    "call_id": tool,
                    "namespace": f"mcp__{mcp_registration.registered_name(service).replace('-', '_')}",
                    "name": tool,
                    "arguments": json.dumps({"run_id": task.run_id}),
                }
            )
            results.append(
                {
                    "type": "function_call_output",
                    "call_id": tool,
                    "output": "Wall time: 0.1 seconds\nOutput:\n"
                    + json.dumps({"result": task.expected[tool]}),
                }
            )
    if agent == CLAUDE:
        records = [
            {"type": "user", "sessionId": "s", "message": {"content": task.prompt}},
            {
                "type": "assistant",
                "sessionId": "s",
                "message": {"role": "assistant", "model": CLAUDE_HAIKU_MODEL, "content": calls},
            },
            {"type": "user", "message": {"content": results}},
            {
                "type": "assistant",
                "sessionId": "s",
                "message": {
                    "role": "assistant",
                    "id": "answer",
                    "model": CLAUDE_HAIKU_MODEL,
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": task.value}],
                },
            },
        ]
    else:
        records = [
            {"type": "session_meta", "payload": {"id": "s", "source": "cli"}},
            {"type": "turn_context", "payload": {"turn_id": "t", "model": "gpt-5"}},
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t"}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": task.prompt}},
            *({"type": "response_item", "payload": part} for part in calls + results),
            {
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": "t",
                    "last_agent_message": task.value,
                },
            },
        ]
    return records, calls, results


@pytest.mark.parametrize("agent", [CLAUDE, CODEX])
def test_mcp_completion_reads_full_native_receipts_without_an_assistant_copy(monkeypatch, agent):
    task = mcp_registration.McpFixtureTask()
    records, _, _ = _mcp_native_records(task, agent)
    monkeypatch.setattr(mcp_registration, "agent_sessions", lambda session, agent: {"s": records})

    assert all(receipt not in task.prompt for receipt in task.expected.values())
    assert task._receipts(agent, records) == task.expected
    assert task.completed(None, agent)


@pytest.mark.parametrize("agent", [CLAUDE, CODEX])
@pytest.mark.parametrize(
    "damage",
    [
        "truncated_receipt",
        "extra_result_field",
        "wrong_server",
        "wrong_tool",
        "wrong_run_id",
        "wrong_call_id",
        "missing_result",
        "result_before_call",
        "missing_completion",
        "failure_answer",
        "wrong_prompt",
        "child_session",
    ],
)
def test_mcp_completion_rejects_incomplete_or_unrelated_native_evidence(monkeypatch, agent, damage):
    task = mcp_registration.McpFixtureTask()
    records, calls, results = _mcp_native_records(task, agent)
    call, result = calls[-1], results[-1]
    content_key = "content" if agent == CLAUDE else "output"
    if damage == "truncated_receipt":
        result[content_key] = result[content_key].replace(
            task.expected["read_fixture"], task.expected["read_fixture"][:-1]
        )
    elif damage == "extra_result_field":
        result[content_key] = json.dumps(
            {"result": task.expected["read_fixture"], "error": "failed"}
        )
    elif damage == "wrong_server":
        key = "name" if agent == CLAUDE else "namespace"
        call[key] = call[key].replace("fixture_reader", "fixture_decoy")
    elif damage == "wrong_tool":
        call["name"] += "_other"
    elif damage == "wrong_run_id":
        call["input" if agent == CLAUDE else "arguments"] = (
            {"run_id": "other"} if agent == CLAUDE else '{"run_id":"other"}'
        )
    elif damage == "wrong_call_id":
        result["tool_use_id" if agent == CLAUDE else "call_id"] = "other"
    elif damage == "missing_result":
        result.clear()
    elif damage == "result_before_call":
        if agent == CLAUDE:
            records[1], records[2] = records[2], records[1]
        else:
            records[4:8] = records[6:8] + records[4:6]
    elif damage == "missing_completion":
        records.pop()
    elif damage == "failure_answer":
        answer = f"Could not {task.value}: timeout"
        if agent == CLAUDE:
            records[-1]["message"]["content"] = [{"type": "text", "text": answer}]
        else:
            records[-1]["payload"]["last_agent_message"] = answer
    elif damage == "wrong_prompt":
        if agent == CLAUDE:
            records[0]["message"]["content"] = "other prompt"
        else:
            records[3]["payload"]["message"] = "other prompt"
    elif damage == "child_session" and agent == CODEX:
        records[0]["payload"]["source"] = {"subagent": {}}
    path = "session/subagents/child.jsonl" if damage == "child_session" and agent == CLAUDE else "s"
    monkeypatch.setattr(mcp_registration, "agent_sessions", lambda session, agent: {path: records})

    assert not task.completed(None, agent)


def test_mcp_completion_rejects_failed_claude_tool_results(monkeypatch):
    task = mcp_registration.McpFixtureTask()
    records, _, results = _mcp_native_records(task, CLAUDE)
    results[-1]["is_error"] = True
    monkeypatch.setattr(mcp_registration, "agent_sessions", lambda session, agent: {"s": records})

    assert not task.completed(None, CLAUDE)


@pytest.mark.parametrize("agent", [CLAUDE, CODEX])
def test_mcp_completion_does_not_pool_results_from_different_sessions(monkeypatch, agent):
    task = mcp_registration.McpFixtureTask()
    first, _, first_results = _mcp_native_records(task, agent)
    second, _, second_results = _mcp_native_records(task, agent)
    first_results[0].clear()
    second_results[1].clear()
    monkeypatch.setattr(
        mcp_registration, "agent_sessions", lambda session, agent: {"s1": first, "s2": second}
    )

    assert not task.completed(None, agent)


@pytest.mark.parametrize(
    "native_apis, accepted",
    [
        (["openai/v1/responses"], False),
        (["openai/v1/chat/completions", "openai/v1/responses"], True),
        (["openai/v1/responses", "openai/v1/chat/completions"], True),
        (["openai/v1/chat/completions"], False),
        (["openai/v1/chat/completions", "openai/v1/responses", "openai/v1/embeddings"], False),
        ([], False),
        (None, False),
    ],
)
@pytest.mark.parametrize(
    "second_target_apis",
    [None, "same", ["openai/v1/chat/completions"]],
    ids=["one-target", "second-target-same-apis", "second-target-missing-api"],
)
def test_cuj2_mps_catalog_requires_fixture_apis(native_apis, accepted, second_target_apis):
    accepted = accepted and second_target_apis in (None, "same")
    claude_mps = constants.MODEL_PROVIDER_SERVICE_FIXTURES[CLAUDE]
    workspace, _ = _cuj2_catalog_workspace(claude_mps, native_apis, second_target_apis)
    if accepted:
        cuj2._assert_mps_catalog(workspace, claude_mps)
    else:
        with pytest.raises(AssertionError):
            cuj2._assert_mps_catalog(workspace, claude_mps)


def _cuj2_catalog_workspace(claude_mps, native_apis, second_target_apis):
    services = {}
    for agent, (name, model) in {
        **constants.MODEL_PROVIDER_SERVICE_FIXTURES,
        CLAUDE: claude_mps,
    }.items():
        name = f"model-provider-services/{name}"
        services[name] = SimpleNamespace(
            name=name,
            config=SimpleNamespace(
                allow_all_targets=False,
                provider_type=(
                    constants.CLAUDE_PROVIDER_FIXTURES[claude_mps[0]][1]
                    if agent == CLAUDE
                    else "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI"
                ),
                targets=[
                    SimpleNamespace(
                        model=f"{model}-{index}" if index else model,
                        native_api_types=["anthropic/v1/messages"]
                        if agent == CLAUDE
                        else native_apis
                        if index == 0 or second_target_apis == "same"
                        else second_target_apis,
                    )
                    for index in range(1 if second_target_apis is None else 2)
                ],
            ),
        )
    gateway = SimpleNamespace(
        list_model_provider_services=lambda **kwargs: services.values(),
        get_model_provider_service=services.__getitem__,
    )
    workspace = SimpleNamespace(client=SimpleNamespace(ai_gateway=gateway))
    return workspace, services


@pytest.mark.parametrize("provider", list(constants.CLAUDE_PROVIDER_FIXTURES))
@pytest.mark.parametrize("wrong_type", [False, True])
def test_cuj2_catalog_checks_selected_provider_type(provider, wrong_type):
    model, _ = constants.CLAUDE_PROVIDER_FIXTURES[provider]
    claude_mps = (provider, model)
    workspace, services = _cuj2_catalog_workspace(
        claude_mps, ["openai/v1/chat/completions", "openai/v1/responses"], None
    )
    if wrong_type:
        services[
            f"model-provider-services/{provider}"
        ].config.provider_type = "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI"
    if wrong_type:
        with pytest.raises(AssertionError):
            cuj2._assert_mps_catalog(workspace, claude_mps)
    else:
        cuj2._assert_mps_catalog(workspace, claude_mps)


@pytest.mark.parametrize("provider", list(constants.CLAUDE_PROVIDER_FIXTURES))
@pytest.mark.parametrize(
    "mismatch", [None, "copilot_provider", "copilot_model", "claude_model", "unknown"]
)
def test_cuj2_accepts_only_matching_published_provider_configs(provider, mismatch):
    model, _ = constants.CLAUDE_PROVIDER_FIXTURES[provider]
    pair = (provider, model)
    config = {
        "spec_version": 1,
        "default_agent": constants.CODING_AGENT_BY_CLI_NAME[CODEX],
        "enabled_agents": [
            cuj2.expected_agent_config(agent, pair) for agent in (CLAUDE, CODEX, COPILOT)
        ],
        "mcp_servers": {"names": [constants.SANDBOX_MCP_SERVICE_NAME]},
        "skills": {"names": [constants.FIXTURE_SUMMARY_SKILL_NAME]},
    }
    claude, _, copilot = [entry["config"] for entry in config["enabled_agents"]]
    if mismatch == "copilot_provider":
        copilot["models"]["model_provider_service"] = next(
            other for other in constants.CLAUDE_PROVIDER_FIXTURES if other != provider
        )
    elif mismatch == "copilot_model":
        copilot["default_models"]["default_model"] = "other-model"
    elif mismatch == "claude_model":
        claude["default_models"]["default_model"] = "other-model"
    elif mismatch == "unknown":
        claude["models"]["model_provider_service"] = "other.provider"
    if mismatch:
        with pytest.raises(AssertionError):
            cuj2._assert_cuj2_config(config)
    else:
        assert cuj2._assert_cuj2_config(config) == pair


@pytest.mark.parametrize("provider", list(constants.CLAUDE_PROVIDER_FIXTURES))
@pytest.mark.parametrize("mismatch", [None, "copilot", "claude_unknown"])
def test_cuj9_accepts_only_matching_published_provider_sources(provider, mismatch):
    target, _ = constants.CLAUDE_PROVIDER_FIXTURES[provider]
    source = f"{provider}.{target}"
    other = next(other for other in constants.CLAUDE_PROVIDER_FIXTURES if other != provider)
    other_source = f"{other}.{constants.CLAUDE_PROVIDER_FIXTURES[other][0]}"
    configs = {
        "CODING_AGENT_CLAUDE_CODE": {
            "models": {
                "sources": ["other.provider.model" if mismatch == "claude_unknown" else source]
            }
        },
        "CODING_AGENT_GITHUB_COPILOT": {
            "models": {"sources": [other_source if mismatch == "copilot" else source]}
        },
    }
    if mismatch:
        with pytest.raises(AssertionError):
            cuj9._selected_claude_source(configs)
    else:
        assert cuj9._selected_claude_source(configs) == (source, provider, target)


@pytest.mark.parametrize("provider", list(constants.CLAUDE_PROVIDER_FIXTURES))
def test_cuj9_resolves_provider_case_without_changing_other_models(provider):
    target, _ = constants.CLAUDE_PROVIDER_FIXTURES[provider]
    source = f"{provider}.{target}"
    contract = (source, {})
    assert cuj9._resolved_model(cuj9.CLAUDE_PROVIDER_CASE, contract) == source
    for models in (cuj9.CLAUDE_MODELS, cuj9.COPILOT_MODELS):
        expected = dict(models)
        expected[source] = expected.pop(cuj9.CLAUDE_PROVIDER_CASE)
        assert cuj9._resolved_models(models, contract) == expected


def test_cuj9_usage_results_ignore_previous_and_child_sessions(monkeypatch):
    def result(report):
        return {
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "item": {
                    "type": "DynamicToolCall",
                    "tool": "ug_smart_router",
                    "arguments": {"action": "usage"},
                    "status": "completed",
                    "success": True,
                    "content_items": [
                        {"type": "inputText", "text": json.dumps({"report": report})}
                    ],
                },
            },
        }

    child = {"type": "session_meta", "payload": {"source": {"subagent": {}}}}
    sessions = {"parent": [result("old"), result("new")], "child": [child, result("child")]}
    monkeypatch.setattr(cuj9, "agent_sessions", lambda session, agent: sessions)
    assert cuj9._codex_usage_results(None, {"parent": 1}) == [{"report": "new"}]


def test_cuj2_mcp_listing_retries_a_banner_only_claude_listing(tmp_path, monkeypatch):
    suffix = ".EXE" if sys.platform == "win32" else ""
    for agent in (CLAUDE, CODEX, COPILOT):
        (tmp_path / f"{agent}{suffix}").write_text("#!/bin/sh\n")
        (tmp_path / f"{agent}{suffix}").chmod(0o755)
    banner = "Checking MCP server health…\n\n\n"
    name = cuj2.registered_name(cuj2.SANDBOX_MCP_SERVICE_NAME)
    rows = f"{name}: ug mcp-proxy - ✓ Connected\n"
    copilot_rows = f"User servers:\n  {name} (http)\n"
    outputs = {CLAUDE: [banner, rows], CODEX: [rows], COPILOT: [copilot_rows]}
    calls = []

    def run(*args, binary, timeout):
        agent = Path(binary).stem
        calls.append(agent)
        return SimpleNamespace(stdout=outputs[agent].pop(0), stderr="")

    monkeypatch.setattr(poll_module.time, "sleep", lambda seconds: None)
    cuj2._assert_generated_mcp_listings(SimpleNamespace(env={"PATH": str(tmp_path)}, run=run))

    assert calls == [CLAUDE, CLAUDE, CODEX, COPILOT]


def _codex_events(*events):
    return "\n".join(json.dumps(event) for event in events)


def test_codex_exec_final_answer_reads_the_last_message_of_a_completed_turn():
    stdout = _codex_events(
        {"type": "item.completed", "item": {"type": "agent_message", "text": "I'll fetch it."}},
        {"type": "item.completed", "item": {"type": "command_execution", "command": "cat"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "ugsum-4c1e9a"}},
        {"type": "turn.completed", "usage": {}},
    )
    assert codex_exec_final_answer("Reading prompt from stdin...\n" + stdout) == "ugsum-4c1e9a"


def test_codex_exec_final_answer_is_empty_without_a_completed_turn():
    stdout = _codex_events(
        {"type": "item.completed", "item": {"type": "agent_message", "text": "ugsum-4c1e9a"}},
        {"type": "turn.failed", "error": {"message": "boom"}},
    )
    assert codex_exec_final_answer(stdout) == ""


@pytest.mark.parametrize("title_first", [True, False])
def test_cuj2_marker_request_ignores_title_generation(title_first):
    from tests.integration.utils.request_recorder import RecordedRequest, RecordedResponse

    marker = "CUJ2-CLAUDE-ROUTER-e11989dde085"
    prompt = cuj2._agent_prompt(marker)
    title = {
        "model": "claude-haiku-5-5",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"<session>\n{prompt}\n</session>\n\n"
                            "Write the title in the predominant language of the session — a stray word or "
                            "code token in another language doesn't change it, and neither does the English "
                            "of these instructions."
                        ),
                    }
                ],
            }
        ],
        "output_config": {
            "effort": "high",
            "format": {
                "type": "json_schema",
                "schema": {
                    "type": "object",
                    "properties": {"title": {"type": "string"}},
                    "required": ["title"],
                    "additionalProperties": False,
                },
            },
        },
    }
    primary = {
        "model": "claude-sonnet-5-5[1m]",
        "tools": [{"name": "read_file"}],
        "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
    }
    requests = [
        RecordedRequest(i, "POST", INFERENCE_PATHS[CLAUDE], {}, json.dumps(payload).encode())
        for i, payload in enumerate([title, primary] if title_first else [primary, title], 1)
    ]
    recorder = SimpleNamespace(
        requests_after=lambda checkpoint: requests,
        response_for=lambda request, timeout: RecordedResponse(200, {}, b"response"),
    )
    request = cuj2._served_marker_request(recorder, 0, CLAUDE, marker)
    assert request.payload["model"] == "claude-sonnet-5-5[1m]"


def _picker_fake_body(label_row, wrap):
    """A fake Codex 0.180.0-style native picker that answers arrow keys on a real PTY."""
    return f"""import sys, tty
tty.setraw(sys.stdin.fileno())
rows = [
    "Auto (current)  Choose your main model; smart-route subagents.",
    "GPT-6.1 Sol     Previous generation model for coding and everyday work.",
    {label_row!r} + "     Fast and affordable model for easier tasks.",
]
index = 0

def show():
    menu = "Select Model and Effort\\n\\n" + "\\n".join(
        ("› " if i == index else "  ") + str(i + 1) + ". " + row for i, row in enumerate(rows)
    ) + "\\n\\n  enter select"
    print("\\x1b[2J\\x1b[H" + menu.replace("\\n", "\\r\\n"), end="", flush=True)

show()
while True:
    key = sys.stdin.read(1)
    if key == "\\r":
        print("\\x1b[2J\\x1b[Hselected: " + rows[index], end="", flush=True)
        break
    assert key == "\\x1b" and sys.stdin.read(2) == "[B", repr(key)
    index = index + 1
    if {wrap!r}:
        index = index % len(rows)
    else:
        index = min(index, len(rows) - 1)
    show()
"""


@requires_pty
@pytest.mark.parametrize("picker_label", ["GPT-6-Luna", "GPT-6 Luna"])
def test_choose_catalog_label_selects_the_row_across_picker_renderings(tmp_path, picker_label):
    """The catalog displayName must select its row however the picker reformats separators.

    Codex 0.180.0 began rendering the catalog label "GPT-6-Luna" as "GPT-6 Luna" in its
    native picker; CUJ4's Auto main-model selection failed on the exact-substring match.
    """
    session = _fake_ug(tmp_path, _picker_fake_body(picker_label, wrap=False))
    with Terminal(session, "picker-label", [], agent=CODEX) as tui:
        tui.choose_catalog_label("Select", "GPT-6-Luna")
        assert "selected: " + picker_label in tui.visible


@requires_pty
@pytest.mark.parametrize(
    ("picker_label", "label"),
    [("GPT-6 Luna", "GPT-6.1-Luna"), ("GPT-61-Luna", "GPT-6-Luna"), ("GPT-61-Luna", "GPT-6")],
)
def test_choose_catalog_label_still_fails_without_a_matching_row(tmp_path, picker_label, label):
    """A label no row renders must still fail instead of selecting a look-alike version."""
    session = _fake_ug(tmp_path, _picker_fake_body(picker_label, wrap=True))
    with Terminal(session, "picker-label", [], agent=CODEX) as tui:
        with pytest.raises(AssertionError, match="Menu does not offer"):
            tui.choose_catalog_label("Select", label)
