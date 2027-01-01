"""Linux-runnable checks for the macOS desktop Accessibility harness in tests/integration."""

import itertools
import json
import subprocess
from types import SimpleNamespace

import pytest

from tests.integration.utils import macos_app
from tests.integration.utils.macos_app import matches


class RecordingSession:
    """The UserSession surface the MacApp helpers use, without a live session."""

    def __init__(self, artifacts):
        self.artifacts = artifacts
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.runs = []

    def run(self, *args, timeout=120, ok=True, binary=None):
        self.runs.append({"argv": [str(binary), *args], "timeout": timeout, "ok": ok})
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def record(self, name, value):
        (self.artifacts / name).write_text(json.dumps(value, indent=2))


def mac_app(session, pid=1813, client=None):
    """A MacApp without an installed bundle; only its helper methods run."""
    app = macos_app.MacApp.__new__(macos_app.MacApp)
    app.session = session
    app.name = "chatgpt"
    app.launcher = []
    app.proc = SimpleNamespace(pid=pid)
    app.client = client
    return app


@pytest.mark.parametrize(
    ("row", "role", "label", "expected"),
    [
        (["AXButton", "Go to ChatGPT", "", ""], "AXButton", "Go to ChatGPT", True),
        (["AXButton", "", "Go to ChatGPT", ""], "AXButton", "Go to ChatGPT", True),
        (["AXButton", "", "", "Go to ChatGPT"], "AXButton", "Go to ChatGPT", True),
        (["AXButton", "Keep setting up", "", ""], "AXButton", "Go to ChatGPT", False),
        (["AXStaticText", "Go to ChatGPT", "", ""], "AXButton", "Go to ChatGPT", False),
        (["AXButton", "Keep setting up", "", ""], "AXButton", None, True),
        (["AXStaticText", "Skip setup?", "", ""], "AXButton", None, False),
    ],
)
def test_ax_rows_match_role_and_label(row, role, label, expected):
    assert matches(row, role, label) is expected


def test_click_waits_and_clicks_through_one_native_command(tmp_path):
    session = RecordingSession(tmp_path / "artifacts")
    app = mac_app(session, pid=1813, client=tmp_path / "macos-ax")

    app.click("AXButton", "Go to ChatGPT", timeout=120)
    app.click("AXTextArea", None)

    explicit, default = session.runs
    assert explicit["argv"] == [
        str(tmp_path / "macos-ax"),
        "click",
        "1813",
        "AXButton",
        "Go to ChatGPT",
        "120",
    ]
    assert explicit["timeout"] == 150
    assert default["argv"] == [
        str(tmp_path / "macos-ax"),
        "click",
        "1813",
        "AXTextArea",
        "",
        "60",
    ]
    assert default["timeout"] == 90


@pytest.mark.parametrize("scroll_to_bottom", [False, True])
def test_wait_for_text_uses_visible_scroll_control_only_when_requested(
    tmp_path, monkeypatch, scroll_to_bottom
):
    monkeypatch.setattr(macos_app.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(macos_app.time, "monotonic", lambda: 0)
    session = RecordingSession(tmp_path / "artifacts")
    app = mac_app(session, client=tmp_path / "macos-ax")
    answer = [["AXStaticText", "ug_123abc=76", "", ""]]
    trees = iter([[["AXButton", "Scroll to bottom", "", ""]], answer])
    app.read_tree = lambda: next(trees)

    assert (
        app.wait_for("AXStaticText", "ug_123abc=76", 300, scroll_to_bottom=scroll_to_bottom)
        == answer
    )

    assert len(session.runs) == int(scroll_to_bottom)
    if scroll_to_bottom:
        assert session.runs[0]["argv"][1:] == [
            "click",
            "1813",
            "AXButton",
            "Scroll to bottom",
            "10",
        ]


def test_wait_for_text_does_not_scroll_after_result_is_visible(tmp_path):
    session = RecordingSession(tmp_path / "artifacts")
    app = mac_app(session)
    tree = [["AXButton", "Scroll to bottom", "", ""], ["AXStaticText", "ug_123abc=76", "", ""]]
    app.read_tree = lambda: tree

    assert app.wait_for("AXStaticText", "ug_123abc=76", 300, scroll_to_bottom=True) == tree
    assert session.runs == []


@pytest.mark.parametrize("button_present", [False, True])
def test_wait_for_text_still_fails_at_original_deadline_after_scroll(
    tmp_path, monkeypatch, button_present
):
    clock = iter([0, 1, 301])
    monkeypatch.setattr(macos_app.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(macos_app.time, "sleep", lambda seconds: None)
    session = RecordingSession(tmp_path / "artifacts")
    app = mac_app(session)
    tree = (
        [["AXButton", "Scroll to bottom", "", ""]]
        if button_present
        else [["AXWebArea", "", "", ""]]
    )
    app.read_tree = lambda: tree

    with pytest.raises(AssertionError, match="never showed AXStaticText 'ug_123abc=76'"):
        app.wait_for("AXStaticText", "ug_123abc=76", 300, scroll_to_bottom=True)

    assert len(session.runs) == int(button_present)
    failure = json.loads((session.artifacts / "chatgpt-tree.json").read_text())
    assert failure == {"waiting_for": ["AXStaticText", "ug_123abc=76"], "tree": tree}


def test_wait_gone_returns_once_the_screen_leaves_the_element(tmp_path, monkeypatch):
    monkeypatch.setattr(macos_app.time, "sleep", lambda seconds: None)
    app = mac_app(RecordingSession(tmp_path / "artifacts"))
    trees = iter(
        [[["AXButton", "Go to ChatGPT", "", ""]], [["AXStaticText", "Skip setup?", "", ""]]]
    )

    def read_tree():
        tree = next(trees)
        app.ax_errors = []
        return tree

    app.read_tree = read_tree

    app.wait_gone("AXButton", "Go to ChatGPT", 60)


def test_wait_gone_keeps_waiting_while_the_traversal_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(macos_app.time, "sleep", lambda seconds: None)
    app = mac_app(RecordingSession(tmp_path / "artifacts"))
    # A busy app can return a partial tree with the button absent; that is not evidence the
    # dialog left until the traversal stops reporting AX errors.
    states = iter(
        [
            ([["AXApplication", "ChatGPT", "", ""]], ["children of AXApplication: cannotComplete"]),
            ([["AXButton", "Go to ChatGPT", "", ""]], []),
            ([["AXStaticText", "Skip setup?", "", ""]], []),
        ]
    )

    def read_tree():
        tree, app.ax_errors = next(states)
        return tree

    app.read_tree = read_tree

    app.wait_gone("AXButton", "Go to ChatGPT", 60)


def test_wait_gone_ignores_errors_beyond_the_web_content(tmp_path, monkeypatch):
    monkeypatch.setattr(macos_app.time, "sleep", lambda seconds: None)
    app = mac_app(RecordingSession(tmp_path / "artifacts"))
    # The app has window buttons whose children fetch fails on every traversal; once the web
    # content — where the journey targets live — was reached, those errors must not block the
    # absence conclusion.
    broken = ["children of AXButton at depth 2: AXError(rawValue: -25212)"]
    states = iter(
        [
            (
                [
                    ["AXApplication", "ChatGPT", "", ""],
                    ["AXWindow", "ChatGPT", "", ""],
                    ["AXWebArea", "ChatGPT", "", ""],
                    ["AXButton", "Go to ChatGPT", "", ""],
                ],
                broken,
            ),
            (
                [
                    ["AXApplication", "ChatGPT", "", ""],
                    ["AXWindow", "ChatGPT", "", ""],
                    ["AXWebArea", "ChatGPT", "", ""],
                    ["AXStaticText", "Skip setup?", "", ""],
                ],
                broken,
            ),
        ]
    )

    def read_tree():
        tree, app.ax_errors = next(states)
        return tree

    app.read_tree = read_tree

    app.wait_gone("AXButton", "Go to ChatGPT", 60)


def test_wait_gone_fails_with_the_ax_tree_when_the_dialog_stays(tmp_path, monkeypatch):
    clock = iter([0, 1000])
    monkeypatch.setattr(macos_app.time, "monotonic", lambda: next(clock))
    session = RecordingSession(tmp_path / "artifacts")
    app = mac_app(session)
    stuck = [["AXStaticText", "Skip setup?", "", ""], ["AXButton", "Go to ChatGPT", "", ""]]

    def read_tree():
        app.ax_errors = []
        return stuck

    app.read_tree = read_tree

    with pytest.raises(AssertionError, match="never dismissed AXButton 'Go to ChatGPT'"):
        app.wait_gone("AXButton", "Go to ChatGPT", 0)

    recorded = json.loads((session.artifacts / "chatgpt-tree.json").read_text())
    assert recorded == {
        "stuck_on": ["AXButton", "Go to ChatGPT"],
        "tree": stuck,
        "ax_errors": [],
    }


def test_app_environment_turns_off_the_app_sparkle_updater(tmp_path):
    session_env = {"HOME": "/session/home", "CODEX_HOME": "/session/home/.codex"}

    env = macos_app.app_environment(session_env, tmp_path)

    assert env["CODEX_SPARKLE_ENABLED"] == "false"
    assert env["HOME"] == "/session/home"
    assert "CODEX_SPARKLE_ENABLED" not in session_env


def test_adapter_startup_diagnostics_survive_log_tail(diagnostic_app):
    app = diagnostic_app
    entry = {"event": "entry", "sequence": 1, "argument_count": 7, "known_config_flag": True}
    with app:
        app.log.write_text(
            macos_app.CODEX_ADAPTER_LOG_PREFIX
            + json.dumps(entry)
            + "\n"
            + "normal app log\n" * 2000
        )

    report = json.loads((app.session.artifacts / "chatgpt-log.json").read_text())
    assert macos_app.CODEX_ADAPTER_LOG_PREFIX not in report["log"]
    assert report["adapter_diagnostics"]["records"] == [entry]


def test_adapter_file_records_survive_absent_gui_stderr(diagnostic_app, tmp_path):
    app = diagnostic_app
    app.session.home = tmp_path / "home"
    directory = app.session.home / ".ucode/codex-desktop"
    directory.mkdir(parents=True)
    entry = {"event": "dispatch", "sequence": 2, "mode": "session"}
    (directory / "adapter-123.log").write_text(
        macos_app.CODEX_ADAPTER_LOG_PREFIX + json.dumps(entry)
    )

    with app:
        pass

    report = json.loads((app.session.artifacts / "chatgpt-adapter-diagnostics.json").read_text())
    assert report["processes"][0]["pid"] == 123
    assert report["processes"][0]["records"] == [entry]


def test_adapter_capture_storage_error_preserves_ui_failure(diagnostic_app, tmp_path, monkeypatch):
    app = diagnostic_app
    app.session.home = tmp_path / "home"
    record = app.session.record

    def fail_adapter_record(name, value):
        if name.endswith("adapter-diagnostics.json"):
            raise OSError("diagnostic storage unavailable")
        record(name, value)

    monkeypatch.setattr(app.session, "record", fail_adapter_record)

    with pytest.raises(AssertionError, match="primary UI failure"):
        with app:
            raise AssertionError("primary UI failure")


def test_adapter_diagnostics_extract_escaped_metadata_without_surrounding_log_text():
    entry = {"event": "dispatch", "sequence": 2, "mode": "session", "command_index": 2}
    wrapped = json.dumps(
        {
            "message": macos_app.CODEX_ADAPTER_LOG_PREFIX + json.dumps(entry),
            "private": "private-wrapper-text",
        }
    )

    result = macos_app.codex_adapter_diagnostics(wrapped)

    assert result["marker_count"] == 1 and result["invalid_count"] == 0
    assert result["records"] == [entry]
    assert "private-wrapper-text" not in json.dumps(result)


@pytest.mark.parametrize(
    "changes",
    [
        {"argument_count": True},
        {"argument_count": 257},
        {"sequence": 65},
        {"mode": "private-path"},
        {"action": "off private-reason"},
        {"success": None},
        {"metadata": {"secret": "private-token"}},
        {"method": {"secret": "private-token"}},
    ],
)
def test_adapter_diagnostics_reject_non_schema_data(changes):
    record = {"event": "entry", "sequence": 1, **changes}

    result = macos_app.codex_adapter_diagnostics(
        macos_app.CODEX_ADAPTER_LOG_PREFIX + json.dumps(record)
    )

    assert result["records"] == [] and result["invalid_count"] == 1
    assert "private" not in json.dumps(result)


def test_adapter_diagnostics_are_bounded_and_retain_failed_tool_metadata():
    record = {"event": "tool_call", "sequence": 64, "action": "status", "success": False}
    line = macos_app.CODEX_ADAPTER_LOG_PREFIX + json.dumps(record)

    result = macos_app.codex_adapter_diagnostics("\n".join([line] * 300))

    assert result["marker_count"] == 300 and result["truncated"] is True
    assert len(result["records"]) == 256
    assert result["records"][0] == record


@pytest.mark.parametrize("state", ["dropped", "left", "stuck"])
def test_click_until_gone_repeats_a_dropped_click(tmp_path, monkeypatch, state):
    clock = itertools.count(0, 5)
    monkeypatch.setattr(macos_app.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(macos_app.time, "sleep", lambda seconds: None)
    session = RecordingSession(tmp_path / "artifacts")
    app = mac_app(session, client="macos-ax")
    dialog = [["AXButton", "Go to ChatGPT", "", ""]]
    clicks = []

    def run(*args, **kwargs):
        clicks.append(args)
        if state == "left" and len(clicks) == 2:
            raise AssertionError(
                "Fatal error: No AXButton labelled Go to ChatGPT (waited 2 seconds)"
            )

    def read_tree():
        app.ax_errors = []
        return dialog if state == "stuck" or len(clicks) < 2 else []

    session.run = run
    app.read_tree = read_tree

    if state == "stuck":
        with pytest.raises(AssertionError, match="never dismissed AXButton 'Go to ChatGPT'"):
            app.click_until_gone("AXButton", "Go to ChatGPT", 120)
        assert len(clicks) > 2
        assert json.loads((session.artifacts / "chatgpt-tree.json").read_text())["tree"] == dialog
    else:
        app.click_until_gone("AXButton", "Go to ChatGPT", 120)
        assert len(clicks) == 2
    assert clicks[0] == ("click", "1813", "AXButton", "Go to ChatGPT", "60")


@pytest.fixture
def diagnostic_app(tmp_path, monkeypatch):
    session = RecordingSession(tmp_path / "test_missing_window")
    session.env = {"SECRET_TOKEN": "private-session-token"}
    session.redact = lambda text: text
    app = mac_app(session, client=tmp_path / "macos-ax")
    app.version = "26.1218.42203"
    app.executable = tmp_path / "ChatGPT"
    app.log = tmp_path / "chatgpt.log"
    app.proc.returncode = None
    app.proc.poll = lambda: app.proc.returncode
    monkeypatch.setattr(macos_app.subprocess, "Popen", lambda *args, **kwargs: app.proc)
    monkeypatch.setattr(macos_app, "stop_process", lambda proc: setattr(proc, "returncode", 0))
    return app


def native_tree(*, windows=0, trusted=True, **overrides):
    metadata = {
        "ax_trusted": trusted,
        "running_application": True,
        "active": False,
        "hidden": False,
        "finished_launching": True,
        "windowserver_windows": windows,
        "windowserver_onscreen_windows": windows,
        "unexpected_prompt": "private-native-prompt",
        **overrides,
    }
    return subprocess.CompletedProcess(
        [],
        0,
        "AXApplication\tprivate-window-title\t\t\n",
        "AX diagnostics: " + json.dumps(metadata),
    )


def test_missing_window_failure_saves_correlated_private_lifecycle(diagnostic_app, monkeypatch):
    app = diagnostic_app
    monkeypatch.setenv("GITHUB_RUN_ID", "51182383619")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_REPOSITORY", "databricks/unity-gateway")
    monkeypatch.setenv("GITHUB_SHA", "be7180b397522f678d29d5b30cb950412358fac9")
    monkeypatch.setenv("UNRELATED_SECRET", "private-environment-token")
    monkeypatch.setattr(macos_app.subprocess, "run", lambda *args, **kwargs: native_tree(windows=1))

    with pytest.raises(AssertionError, match="never showed AXRadioButton 'Engineering'"):
        with app:
            app.wait_for("AXRadioButton", "Engineering", timeout=-1)

    text = (app.session.artifacts / "chatgpt-lifecycle.json").read_text()
    report = json.loads(text)
    assert report["ci"]["GITHUB_RUN_ID"] == "51182383619"
    assert report["ci"]["GITHUB_RUN_ATTEMPT"] == "1"
    assert report["ci"]["run_url"] == (
        "https://github.com/databricks/unity-gateway/actions/runs/51182383619/attempts/1"
    )
    assert report["ci"]["GITHUB_SHA"] == "be7180b397522f678d29d5b30cb950412358fac9"
    assert report["test_id"] == app.session.artifacts.name
    assert report["pid"] == app.proc.pid
    assert report["app_version"] == app.version
    assert [event["event"] for event in report["events"]] == ["launch", "tree", "exit"]
    launch, tree, exit_event = report["events"]
    assert tree["ax_windows"] == 0
    assert tree["windowserver_windows"] == 1
    assert tree["windowserver_onscreen_windows"] == 1
    assert tree["ax_trusted"] is True
    assert tree["helper_returncode"] == 0
    assert tree["process_returncode"] is None
    assert tree["duration_seconds"] >= 0
    assert launch["unix_seconds"] <= tree["unix_seconds"] <= exit_event["unix_seconds"]
    assert report["first_window_observed_seconds"]["windowserver_windows"] >= 0
    assert "ax_windows" not in report["first_window_observed_seconds"]
    assert exit_event["error_type"] == "AssertionError"
    assert exit_event["process_returncode"] is None  # Before harness cleanup, not its forced exit.
    assert "private-" not in text
    assert "unexpected_prompt" not in text


@pytest.mark.parametrize("failure", ["helper", "timeout", "process"])
def test_tree_diagnostics_preserve_original_failure(diagnostic_app, monkeypatch, failure):
    app = diagnostic_app
    denied = native_tree(trusted=False)
    error = (
        subprocess.CalledProcessError(1, ["macos-ax"], stderr=denied.stderr)
        if failure == "helper"
        else subprocess.TimeoutExpired(["macos-ax"], 60, stderr=denied.stderr.encode())
    )

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(macos_app.subprocess, "run", fail)
    with app:
        if failure == "process":
            app.proc.returncode = 42
        with pytest.raises(AssertionError if failure == "process" else type(error)) as caught:
            app.read_tree()
        if failure != "process":
            assert caught.value is error
        report = json.loads((app.session.artifacts / "chatgpt-lifecycle.json").read_text())
        tree = report["events"][-1]
        assert tree["event"] == "tree"
        assert tree["ax_windows"] is None
        assert tree["error_type"] == type(caught.value).__name__
        if failure in ("helper", "timeout"):
            assert tree["ax_trusted"] is False
        if failure == "helper":
            assert tree["helper_returncode"] == 1
        if failure == "process":
            assert tree["process_returncode"] == 42


def test_lifecycle_is_bounded_and_keeps_first_observed_window(diagnostic_app, monkeypatch):
    app = diagnostic_app
    result = native_tree(windows=1)
    result.stdout += "AXWindow\tprivate-window-name\t\t\n"
    monkeypatch.setattr(macos_app.subprocess, "run", lambda *args, **kwargs: result)
    with app:
        app.read_tree()
        first_seen = dict(app.first_windows)
        assert first_seen.keys() == {"ax_windows", "windowserver_windows"}
        monkeypatch.setattr(macos_app.subprocess, "run", lambda *args, **kwargs: native_tree())
        for _ in range(140):
            app.read_tree()
    report = json.loads((app.session.artifacts / "chatgpt-lifecycle.json").read_text())
    assert len(report["events"]) == 128
    assert report["events"][-2]["windowserver_windows"] == 0
    assert report["first_window_observed_seconds"] == first_seen


@pytest.mark.parametrize("failure", ["storage", "metadata"])
def test_telemetry_failure_never_masks_ui_failure(diagnostic_app, monkeypatch, failure):
    app = diagnostic_app
    result = native_tree()
    if failure == "metadata":
        result.stderr = "AX diagnostics: not-json-private-secret"
    else:
        record = app.session.record

        def fail_diagnostics(name, value):
            if name == "chatgpt-lifecycle.json":
                raise OSError("controlled diagnostic storage failure")
            record(name, value)

        monkeypatch.setattr(app.session, "record", fail_diagnostics)
    monkeypatch.setattr(macos_app.subprocess, "run", lambda *args, **kwargs: result)
    with pytest.raises(AssertionError, match="never showed AXRadioButton 'Engineering'"):
        with app:
            app.wait_for("AXRadioButton", "Engineering", timeout=-1)
    if failure == "metadata":
        report = json.loads((app.session.artifacts / "chatgpt-lifecycle.json").read_text())
        assert report["events"][-2]["metadata_invalid"] is True
        assert "private-secret" not in json.dumps(report)


def test_lifecycle_drops_private_text_in_known_metadata_keys(diagnostic_app, monkeypatch):
    app = diagnostic_app
    monkeypatch.setattr(
        macos_app.subprocess,
        "run",
        lambda *args, **kwargs: native_tree(hidden="private-known-key-text"),
    )

    with app:
        app.read_tree()

    text = (app.session.artifacts / "chatgpt-lifecycle.json").read_text()
    assert "private-known-key-text" not in text
    tree = json.loads(text)["events"][1]
    assert tree["hidden"] is None
    assert tree["running_application"] is True


def test_reveal_reopens_this_process_and_records_it(diagnostic_app, tmp_path):
    app = diagnostic_app
    app.bundle = tmp_path / "ChatGPT.app"

    with app:
        app.reveal()

    reveal = app.session.runs[-1]
    assert reveal["argv"] == [str(tmp_path / "macos-ax"), "reveal", "1813", str(app.bundle)]
    events = json.loads((app.session.artifacts / "chatgpt-lifecycle.json").read_text())["events"]
    assert [event["event"] for event in events] == ["launch", "reveal", "exit"]
    assert events[1]["helper_returncode"] == 0


def test_failed_reveal_is_recorded_before_it_fails(diagnostic_app, tmp_path):
    app = diagnostic_app
    app.bundle = tmp_path / "ChatGPT.app"
    app.session.run = lambda *args, **kwargs: SimpleNamespace(
        returncode=1, stdout="", stderr="Reopen started a second instance, PID 7"
    )

    with pytest.raises(AssertionError, match="second instance"):
        with app:
            app.reveal()

    events = json.loads((app.session.artifacts / "chatgpt-lifecycle.json").read_text())["events"]
    assert [event["event"] for event in events] == ["launch", "reveal", "exit"]
    assert events[1]["helper_returncode"] == 1


def test_timed_out_reveal_is_recorded_and_keeps_its_error(diagnostic_app, tmp_path):
    app = diagnostic_app
    app.bundle = tmp_path / "ChatGPT.app"

    def timed_out(*args, **kwargs):
        raise AssertionError("Command exceeded 60s")

    with pytest.raises(AssertionError, match="exceeded 60s"):
        with app:
            app.session.run = timed_out
            app.reveal()

    events = json.loads((app.session.artifacts / "chatgpt-lifecycle.json").read_text())["events"]
    assert [event["event"] for event in events] == ["launch", "reveal", "exit"]
    assert events[1]["helper_returncode"] is None
