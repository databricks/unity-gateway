import importlib.util
import io
import json
import os
import re
import runpy
import select
import signal
import socket
import ssl
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts/cowork-inference/macos"
redact = runpy.run_path(str(SCRIPTS / "diagnostics.py"))["redact"]
controls = runpy.run_path(str(SCRIPTS / "controls.py"))
matches_labels = controls["matches_labels"]
claude_unavailable_details = controls["claude_unavailable_details"]


@pytest.mark.parametrize(
    ("error", "details"),
    [
        ("Claude window is unavailable", ("window", 0)),
        ("Claude window is unavailable (AX error -25204)", ("window", -25204)),
        ("Claude window is unavailable (AX error 0)", ("window", 0)),
        ("Claude window is unavailable (AX error 123456789012)", None),
        ("Claude process is unavailable", ("process", 0)),
        ("Claude process is unavailable (AX error -25204)", ("process", -25204)),
        ("Control unavailable: Show sidebar", None),
        ("Accessibility service is unavailable", None),
        ("Claude window is unavailable (AX error -25204) extra", None),
        ("AXPress failed for Show sidebar: -25204", None),
    ],
)
def test_claude_unavailable_details(error, details):
    assert claude_unavailable_details(error) == details


def test_desktop_evidence_redacts_credentials_and_preserves_diagnostics(monkeypatch):
    monkeypatch.setenv("DATABRICKS_BEARER", "ci-secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-secret")
    text = (
        "failed ci-secret oauth-secret Authorization: Bearer unknown-secret "
        "eyJtest-header.test-payload.test-signature"
    )
    assert (
        redact(text) == "failed [REDACTED] [REDACTED] Authorization: Bearer [REDACTED] [REDACTED]"
    )
    assert redact("token sk-ant-oat01-unknown_secret-1") == "token [REDACTED]"
    fake_pat = "dapi" + "0" * 32 + "-2"  # built at runtime so it never looks like a token
    assert redact(f"pat {fake_pat} end") == "pat [REDACTED] end"
    assert redact("Claude responded: 48213") == "Claude responded: 48213"


@pytest.mark.parametrize("existing", [None, ["Read(secret/**)"], ["WebSearch"]])
def test_mcp_search_policy_restores_profile_bytes(tmp_path, existing):
    profile = tmp_path / "profile.json"
    backup = tmp_path / "profile.backup"
    data = {
        "inferenceProvider": "gateway",
        "managedMcpServers": [
            {"name": "web_search", "args": ["mcp-proxy"], "env": {"EXISTING": "preserved"}},
            {"name": "other", "args": ["other-server"]},
        ],
    }
    if existing is not None:
        data["disabledBuiltinTools"] = existing
    original = (json.dumps(data, indent=4) + "\n").encode()
    profile.write_bytes(original)
    script = SCRIPTS.parent / "desktop-policy.py"
    args = [sys.executable, str(script), "apply", str(profile), str(backup)]
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    actual = json.loads(profile.read_text())
    assert actual["managedMcpServers"] == [
        {
            "name": "web_search",
            "args": ["mcp-proxy"],
            "env": {"EXISTING": "preserved", "UCODE_RELAYED_PROXY_DIAGNOSTICS": "1"},
        },
        {"name": "other", "args": ["other-server"]},
    ]
    assert actual["disabledBuiltinTools"] == list(dict.fromkeys([*(existing or []), "WebSearch"]))
    assert backup.read_bytes() == original
    result = subprocess.run(
        [sys.executable, str(script), "restore", str(profile), str(backup)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert profile.read_bytes() == original
    assert not backup.exists()


def test_mcp_preflight_passes_connector_diagnostics_to_the_child():
    check = runpy.run_path(str(SCRIPTS.parent / "mcp-connect-check.py"))["check"]
    server = {
        "command": sys.executable,
        "args": [
            "-c",
            "import json,os; print(json.dumps({'id':1,'result':os.getenv('UCODE_RELAYED_PROXY_DIAGNOSTICS')}))",
        ],
        "env": {"UCODE_RELAYED_PROXY_DIAGNOSTICS": "1"},
    }
    result = check(server, {"PATH": os.environ.get("PATH", "")})
    assert result["initialized"]
    assert json.loads(result["stdout"])["result"] == "1"


@pytest.mark.parametrize("invalid", ["WebSearch", ["Read", 42]])
def test_mcp_search_policy_rejects_malformed_existing_rules(tmp_path, invalid):
    profile = tmp_path / "profile.json"
    backup = tmp_path / "profile.backup"
    original = json.dumps({"disabledBuiltinTools": invalid}).encode()
    profile.write_bytes(original)
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS.parent / "desktop-policy.py"),
            "apply",
            str(profile),
            str(backup),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert profile.read_bytes() == original
    assert not backup.exists()


def test_mcp_search_policy_refuses_to_overwrite_existing_backup(tmp_path):
    profile = tmp_path / "profile.json"
    backup = tmp_path / "profile.backup"
    original = b'{"inferenceProvider":"gateway"}'
    profile.write_bytes(original)
    backup.write_bytes(b"earlier backup")
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS.parent / "desktop-policy.py"),
            "apply",
            str(profile),
            str(backup),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert profile.read_bytes() == original
    assert backup.read_bytes() == b"earlier backup"


@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [
        (["AXButton", "Start task", "", "", "", "1", "0"], True),
        (["AXButton", "Start task", "", "", "", "0", "0"], False),
        (["AXButton", "Start task later", "", "", "", "1", "0"], False),
        (["Start task"], False),
        ([], False),
    ],
)
def test_desktop_control_wait_requires_exact_enabled_label(snapshot, expected):
    assert matches_labels(json.dumps([snapshot]), "Start task", enabled=True) is expected


@pytest.mark.parametrize("answer", ["48213", "48214", "Reply with 48213", ""])
@pytest.mark.parametrize("finished", [True, False])
def test_desktop_response_requires_exact_answer_and_completion(answer, finished):
    rows = [["AXStaticText", "", f"Claude responded: {answer}", "", "", "1", "0"]]
    if finished:
        rows.append(["AXStaticText", "", "Claude finished the response", "", "", "1", "0"])
    assert matches_labels(
        json.dumps(rows),
        ("Claude responded: 48213", "Claude finished the response"),
        require_all=True,
    ) is (answer == "48213" and finished)


@pytest.mark.parametrize("value", ["\n", "\n\n", "line one\nline two | value"])
def test_desktop_prompt_with_multiline_value_remains_accessible(value):
    snapshot = json.dumps([["AXTextArea", "", "Write your prompt to Claude", value, "", "1", "0"]])
    assert matches_labels(snapshot, "Write your prompt to Claude", enabled=True)


@pytest.fixture
def harness(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://workspace.example")
    monkeypatch.setenv("DATABRICKS_BEARER", "test-bearer")
    modules = {}
    for name in ("terminal", "probe"):
        spec = importlib.util.spec_from_file_location(
            f"macos_cowork_{name}", SCRIPTS / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        modules[name] = module
    (tmp_path / "macos-cowork-evidence").mkdir()
    return SimpleNamespace(**modules, root=tmp_path)


@pytest.mark.parametrize(
    ("operation", "error", "ax_status", "recorded_operation"),
    [
        ("pid", "Claude window is unavailable (AX error -25204)", -25204, "pid"),
        ("snapshot", "Claude window is unavailable", 0, "snapshot"),
        ("private-operation", "Claude window is unavailable", 0, "other"),
    ],
)
def test_accessibility_window_failure_retains_bounded_metadata(
    harness, monkeypatch, operation, error, ax_status, recorded_operation
):
    # Native Accessibility is unavailable; keep the real failure-to-artifact path.
    monkeypatch.setattr(
        harness.probe,
        "process",
        SimpleNamespace(
            run=lambda args, **kwargs: subprocess.CompletedProcess(args, 1, stderr=error)
        ),
    )
    with pytest.raises(RuntimeError, match="Claude window is unavailable"):
        harness.probe.ui(operation, "private-label", "private-prompt", wait_until_enabled=False)
    path = harness.probe.EVIDENCE / "accessibility-failures.jsonl"
    text = path.read_text()
    event = json.loads(text)
    assert event["operation"] == recorded_operation
    assert event["ax_status"] == ax_status
    assert event["at"]
    assert "private" not in text


def test_accessibility_capture_failure_preserves_original_error(harness, monkeypatch):
    monkeypatch.setattr(harness.probe, "EVIDENCE", harness.root / "missing")
    monkeypatch.setattr(
        harness.probe,
        "process",
        SimpleNamespace(
            run=lambda args, **kwargs: subprocess.CompletedProcess(
                args, 1, stderr="Claude window is unavailable (AX error -25204)"
            )
        ),
    )
    with pytest.raises(RuntimeError) as failure:
        harness.probe.ui("pid")
    assert str(failure.value) == "Claude window is unavailable (AX error -25204)"


def test_accessibility_capture_stays_bounded(harness, monkeypatch):
    path = harness.probe.EVIDENCE / "accessibility-failures.jsonl"
    path.write_text("x" * 16_384)
    monkeypatch.setattr(
        harness.probe,
        "process",
        SimpleNamespace(
            run=lambda args, **kwargs: subprocess.CompletedProcess(
                args, 1, stderr="Claude window is unavailable"
            )
        ),
    )
    with pytest.raises(RuntimeError, match="Claude window is unavailable"):
        harness.probe.ui("snapshot")
    assert path.stat().st_size == 16_384


def test_accessibility_capture_does_not_swallow_probe_stop(harness, monkeypatch):
    monkeypatch.setattr(
        harness.probe,
        "process",
        SimpleNamespace(
            run=lambda args, **kwargs: subprocess.CompletedProcess(
                args, 1, stderr="Claude window is unavailable"
            )
        ),
    )
    original_open = Path.open

    def open_with_stop(path, *args, **kwargs):
        if path.name == "accessibility-failures.jsonl":
            raise harness.probe.ProbeStopped("probe stopped")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_with_stop)
    with pytest.raises(harness.probe.ProbeStopped, match="probe stopped"):
        harness.probe.ui("snapshot")


def test_configure_reads_profile_from_current_home(harness, monkeypatch):
    monkeypatch.setattr(harness.probe.Path, "home", lambda: harness.root)
    monkeypatch.setattr(harness.probe, "MCP_SERVICE", "")
    monkeypatch.setattr(harness.probe, "RELAY", False)
    monkeypatch.setattr(harness.probe, "PROVIDER", "")
    profile = (
        harness.root / "Library/Application Support/Claude-3p/configLibrary/"
        "5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6.json"
    )
    profile.parent.mkdir(parents=True)
    profile.write_text(
        json.dumps(
            {"inferenceProvider": "gateway", "inferenceModels": [{"name": harness.probe.MODEL}]}
        )
    )
    monkeypatch.setattr(
        harness.probe,
        "process",
        SimpleNamespace(
            run=lambda args, **kwargs: subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        ),
    )
    assert harness.probe.configure() == harness.probe.MODEL
    assert (harness.root / ".databrickscfg").is_file()


@pytest.mark.parametrize(
    ("layout", "missing_control"),
    [
        ("cowork-tab", None),
        ("claude-tab", None),
        ("sidebar-cowork", None),
        ("sidebar-claude", None),
        ("sidebar-auto-opens", None),
        ("sidebar-invalid-element", None),
        ("claude-tab", "Scheduled"),
        ("claude-tab", "Write your prompt to Claude"),
        ("claude-tab", "Start task"),
        ("claude-tab", "New task - Claude"),
    ],
)
def test_cowork_navigation_requires_complete_task_screen(
    harness, monkeypatch, layout, missing_control
):
    task_rows = [
        ["AXButton", "", "Hide sidebar", "", "", "1", "0"],
        ["AXWebArea", "New task - Claude", "", "", "", "1", "0"],
        ["AXRadioButton", "", "Claude", "1", "", "1", "0"],
        ["AXButton", "Scheduled", "", "", "", "1", "0"],
        ["AXTextArea", "", "Write your prompt to Claude", "\n", "", "1", "0"],
        ["AXButton", "", "Start task", "", "", "0", "0"],
    ]
    task_snapshot = json.dumps([row for row in task_rows if missing_control not in row])
    cowork_tab = json.dumps([["AXButton", "", "Cowork", "", "", "1", "0"]])
    snapshot = task_snapshot if layout == "claude-tab" else cowork_tab
    if layout.startswith("sidebar-"):
        snapshot = json.dumps([["AXButton", "", "Show sidebar", "", "", "1", "0"]])
    now = 0

    def advance(seconds):
        nonlocal now
        now += seconds

    def native_ui(args, **kwargs):
        nonlocal snapshot
        operation, *labels = args[1:]
        if operation == "snapshot":
            return subprocess.CompletedProcess(args, 0, stdout=snapshot)
        if operation == "click" and labels == ["Show sidebar"]:
            snapshot = cowork_tab if layout == "sidebar-cowork" else task_snapshot
            if layout == "sidebar-auto-opens":
                return subprocess.CompletedProcess(
                    args, 1, stderr="Control unavailable: Show sidebar"
                )
            if layout == "sidebar-invalid-element":
                return subprocess.CompletedProcess(
                    args, 1, stderr="AXPress failed for Show sidebar: -25202"
                )
        elif operation == "click" and labels == ["Cowork"]:
            snapshot = task_snapshot
        else:
            pytest.fail(f"Unexpected native UI action: {args[1:]}")
        return subprocess.CompletedProcess(args, 0, stdout="clicked")

    # Native Accessibility is unavailable here; navigation and readiness checks stay real.
    monkeypatch.setattr(harness.probe, "process", SimpleNamespace(run=native_ui))
    monkeypatch.setattr(
        harness.probe, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance)
    )
    if missing_control:
        with pytest.raises(RuntimeError, match="Timed out waiting for"):
            harness.probe.open_cowork()
        assert now == 60
        assert (harness.root / "macos-cowork-evidence/last-ui.json").read_text() == task_snapshot
    else:
        assert harness.probe.open_cowork() == task_snapshot
        assert now == 0
        navigation = (harness.root / "macos-cowork-evidence/navigation-ui.json").read_text()
        assert matches_labels(navigation, ("Cowork", "Scheduled"), enabled=True)


@pytest.mark.parametrize(
    ("label", "status", "role", "enabled", "expected_error"),
    [
        ("Show sidebar", -25202, "AXButton", "1", None),
        ("Show sidebar", -25202, "AXButton", "0", "AXPress failed for Show sidebar: -25202"),
        ("Show sidebar", -25202, "AXStaticText", "1", "AXPress failed for Show sidebar: -25202"),
        ("Show sidebar", -25204, "AXButton", "1", "AXPress failed for Show sidebar: -25204"),
        ("Start task", -25202, "AXButton", "1", "AXPress failed for Start task: -25202"),
    ],
)
def test_stale_sidebar_press_requires_enabled_postcondition_without_replay(
    harness, monkeypatch, label, status, role, enabled, expected_error
):
    now = 0
    presses = []

    def advance(seconds):
        nonlocal now
        now += seconds

    def native_ui(args, **kwargs):
        if args[1] == "snapshot":
            return subprocess.CompletedProcess(
                args, 0, stdout=json.dumps([[role, "", "Hide sidebar", "", "", enabled, "0"]])
            )
        presses.append(args[1:])
        return subprocess.CompletedProcess(args, 1, stderr=f"AXPress failed for {label}: {status}")

    # Only the native AX boundary is controlled; the shared UI and bounded wait stay real.
    monkeypatch.setattr(harness.probe, "process", SimpleNamespace(run=native_ui))
    monkeypatch.setattr(
        harness.probe, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance)
    )
    if expected_error:
        with pytest.raises(RuntimeError, match=expected_error):
            harness.probe.ui("click", label, wait_until_enabled=False, timeout=3)
    else:
        harness.probe.ui("click", label, wait_until_enabled=False, timeout=3)
    assert presses == [["click", label]]
    assert now == (3 if label == "Show sidebar" and status == -25202 and expected_error else 0)


@pytest.mark.parametrize("stopped", [False, True])
def test_stale_sidebar_verification_spawn_failure_preserves_error(harness, monkeypatch, stopped):
    error = "AXPress failed for Show sidebar: -25202"
    failure = harness.probe.ProbeStopped("probe stopped") if stopped else OSError("cannot spawn")
    presses = []

    def native_ui(args, **kwargs):
        if args[1] == "snapshot":
            raise failure
        presses.append(args[1:])
        return subprocess.CompletedProcess(args, 1, stderr=error)

    monkeypatch.setattr(harness.probe, "process", SimpleNamespace(run=native_ui))
    with pytest.raises(type(failure) if stopped else RuntimeError) as raised:
        harness.probe.ui("click", "Show sidebar", wait_until_enabled=False)
    if stopped:
        assert raised.value is failure
    else:
        assert str(raised.value) == error
        assert raised.value.__cause__ is failure
    assert presses == [["click", "Show sidebar"]]


def test_new_task_recovers_a_stale_sidebar_press_without_replaying_it(harness, tasks, monkeypatch):
    snapshot = json.dumps([["AXButton", "", "Show sidebar", "", "", "1", "0"]])
    task_snapshot = json.dumps(
        [
            ["AXButton", "", "Hide sidebar", "", "", "1", "0"],
            ["AXButton", "New", "", "", "", "1", "0"],
            ["AXButton", "Scheduled", "", "", "", "1", "0"],
            ["AXWebArea", "New task - Claude", "", "", "", "1", "0"],
            ["AXTextArea", "", "Write your prompt to Claude", "", "", "1", "0"],
            ["AXButton", "", "Start task", "", "", "0", "0"],
        ]
    )
    presses = []

    def native_ui(args, **kwargs):
        nonlocal snapshot
        if args[1] == "snapshot":
            return subprocess.CompletedProcess(args, 0, stdout=snapshot)
        presses.append(args[2])
        if args[2] == "Show sidebar":
            snapshot = task_snapshot
            return subprocess.CompletedProcess(
                args, 1, stderr="AXPress failed for Show sidebar: -25202"
            )
        assert args[2] == "New"
        return subprocess.CompletedProcess(args, 0, stdout="clicked")

    monkeypatch.setattr(harness.probe, "process", SimpleNamespace(run=native_ui))
    assert tasks.new_task(harness.probe) == task_snapshot
    assert presses == ["Show sidebar", "New"]


@pytest.mark.parametrize("recovers", [True, False])
def test_accessibility_timeout_uses_remaining_wait_budget(harness, monkeypatch, recovers):
    now = 0
    calls = []
    snapshot = json.dumps([["AXButton", "Ready", "", "", "", "1", "0"]])

    def advance(seconds):
        nonlocal now
        now += seconds

    def snapshot_process(args, **kwargs):
        calls.append(kwargs["timeout"])
        if recovers and len(calls) == 2:
            return subprocess.CompletedProcess(args, 0, stdout=snapshot)
        advance(kwargs["timeout"])
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    # Accessibility calls require macOS; the polling and deadline logic stay real.
    monkeypatch.setattr(harness.probe, "process", SimpleNamespace(run=snapshot_process))
    monkeypatch.setattr(
        harness.probe, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance)
    )
    if recovers:
        assert harness.probe.wait_for("Ready", timeout=60) == snapshot
        assert calls == [45, 13]
    else:
        with pytest.raises(RuntimeError, match="Timed out waiting for Ready"):
            harness.probe.wait_for("Ready", timeout=60)
        assert now == 60
        assert calls == [45, 13]
        assert "timed out" in (harness.root / "macos-cowork-evidence/last-ui.json").read_text()
        state = json.loads((harness.probe.EVIDENCE / "wait-state.json").read_text())
        assert state["condition"]["labels"] == "Ready"
        assert state["elapsedSeconds"] == 60
        assert "timed out" in state["lastObservation"]


@pytest.mark.parametrize(
    ("restart", "relaunched_at"),
    [
        ("during", 100),
        # The marker landed after an earlier wait, e.g. during a click.
        ("between", 100),
        ("handled", 60),
        # The log rotated below the handled count before this restart.
        ("rotated", 100),
        (None, 60),
        # Repeated failures get one grace period, not an unbounded wait.
        ("looping", 180),
    ],
)
def test_wait_outlasts_desktop_relaunch_after_vm_startup_failure(
    harness, monkeypatch, restart, relaunched_at
):
    now = 0
    ready = json.dumps([["AXButton", "Show sidebar", "", "", "", "1", "0"]])
    marker = f"2026-12-05 00:42:50 [info] {harness.probe.VM_RESTART_MARKER}\n"
    vm_log = harness.root / harness.probe.VM_LOG
    vm_log.parent.mkdir(parents=True)
    vm_log.write_text(marker if restart in ("between", "handled") else "[VM:start] memory=4GB\n")
    handled = {"handled": 1, "rotated": 3}.get(restart, 0)
    monkeypatch.setattr(harness.probe, "handled_vm_restarts", handled)

    def advance(seconds):
        nonlocal now
        now += seconds

    def snapshot(*args, **kwargs):
        if restart == "rotated" and now == 10:
            vm_log.write_text("rotated\n")
        if (restart in ("during", "rotated") and now == 20) or restart == "looping":
            with vm_log.open("a") as log:
                log.write(marker)
        # Desktop drains its VM for a minute, then relaunches on its home page.
        if restart == "looping" or now < 100:
            raise RuntimeError("Claude process is unavailable")
        return ready

    monkeypatch.setattr(harness.probe.Path, "home", lambda: harness.root)
    monkeypatch.setattr(harness.probe, "ui", snapshot)
    monkeypatch.setattr(
        harness.probe, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance)
    )
    if restart in ("during", "between", "rotated"):
        assert harness.probe.wait_for("Show sidebar", timeout=60) == ready
    else:
        with pytest.raises(RuntimeError, match="Timed out waiting for Show sidebar"):
            harness.probe.wait_for("Show sidebar", timeout=60)
    assert now == relaunched_at


def test_short_successful_wait_does_not_overwrite_wait_evidence(harness, monkeypatch):
    now = 0
    snapshots = iter(["[]", json.dumps([["AXButton", "Ready", "", "", "", "1", "0"]])])
    previous = harness.probe.EVIDENCE / "wait-state.json"
    previous.write_text("previous failure")

    def advance(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(harness.probe, "ui", lambda *args, **kwargs: next(snapshots))
    monkeypatch.setattr(
        harness.probe, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance)
    )
    harness.probe.wait_for("Ready", timeout=60)
    assert previous.read_text() == "previous failure"


def _row(label, enabled="1"):
    return ["AXButton", "", label, "", "", enabled, "0"]


@pytest.mark.parametrize("initial", ["Model: Haiku", "Model: Haiku Extended"])
def test_model_selection_keeps_the_target_when_already_selected(harness, monkeypatch, initial):
    def unexpected_action(args, **kwargs):
        pytest.fail(f"Unexpected native UI action: {args[1:]}")

    # Native Accessibility is unavailable here; the selection decision stays real.
    monkeypatch.setattr(harness.probe, "process", SimpleNamespace(run=unexpected_action))
    snapshot = json.dumps([_row("Write your prompt to Claude"), _row(initial)])
    assert harness.probe.select_model(snapshot, "Haiku") == initial


@pytest.mark.parametrize("picker_works", [True, False])
def test_model_selection_switches_from_desktop_default(harness, monkeypatch, picker_works):
    now = 0
    snapshot = json.dumps([_row("Model: Claude Sonnet 3.7")])
    actions = []

    def advance(seconds):
        nonlocal now
        now += seconds

    def native_ui(args, **kwargs):
        nonlocal snapshot
        operation, *labels = args[1:]
        if operation == "snapshot":
            return subprocess.CompletedProcess(args, 0, stdout=snapshot)
        actions.append(labels[0])
        if labels == ["Model: Claude Sonnet 3.7"]:
            snapshot = json.dumps(
                [
                    _row("Model: Claude Sonnet 3.7"),
                    ["AXStaticText", "", "Haiku", "", "", "1", "0"],
                    ["AXRadioButton", "", "Haiku Fastest for quick answers", "", "", "1", "0"],
                ]
            )
        elif labels == ["Haiku Fastest for quick answers"]:
            snapshot = json.dumps([_row("Model: Haiku" if picker_works else "Model: Other")])
        return subprocess.CompletedProcess(args, 0, stdout="clicked")

    # Native Accessibility is unavailable here; picker navigation and waits stay real.
    monkeypatch.setattr(harness.probe, "process", SimpleNamespace(run=native_ui))
    monkeypatch.setattr(
        harness.probe, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance)
    )
    if picker_works:
        assert harness.probe.select_model(snapshot, "Haiku") == "Model: Claude Sonnet 3.7"
    else:
        with pytest.raises(RuntimeError, match="Timed out waiting for"):
            harness.probe.select_model(snapshot, "Haiku")
    assert actions == ["Model: Claude Sonnet 3.7", "Haiku Fastest for quick answers"]


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (["AXRadioButton", "", "Haiku Fastest", "", "", "1", "0"], "Haiku Fastest"),
        (["AXMenuItem", "Haiku", "", "", "", "1", "0"], "Haiku"),
        (["AXStaticText", "", "Haiku", "", "", "1", "0"], None),
        (["AXRadioButton", "", "Haiku Fastest", "", "", "0", "0"], None),
        (["AXRadioButton", "", "Haiku-dated Fastest", "", "", "1", "0"], None),
    ],
)
def test_model_option_requires_an_enabled_option_for_the_exact_label(row, expected):
    model_option_label = runpy.run_path(str(SCRIPTS / "controls.py"))["model_option_label"]
    assert model_option_label(json.dumps([row]), "Haiku") == expected


def test_model_selection_requires_an_enabled_model_picker(harness):
    snapshot = json.dumps([_row("Model: Haiku", enabled="0")])
    with pytest.raises(RuntimeError, match="did not show a model picker"):
        harness.probe.select_model(snapshot, "Haiku")


RELAY_HELPER_ARGS = ["claude-desktop-auth", "--relay", "--claude-binary", "/usr/local/bin/claude"]


@pytest.mark.parametrize(
    ("provider", "relay", "headers", "helper_args", "error"),
    [
        ("", False, {}, ["claude-desktop-auth"], None),
        ("", False, {"Databricks-Model-Service-Parent-Schema": "system.ai"}, [], None),
        ("", False, {"Databricks-Model-Provider-Service": "main.mps"}, [], "expected ''"),
        ("", False, {"Databricks-Model-Service-Parent-Schema": "main.x"}, [], "system.ai"),
        ("main.mps", False, {"Databricks-Model-Provider-Service": "main.mps"}, [], None),
        ("main.mps", False, {}, [], "expected 'main.mps'"),
        ("main.mps", False, {"Databricks-Model-Provider-Service": "main.other"}, [], "main.other"),
        (
            "main.mps",
            False,
            {"Databricks-Model-Provider-Service": "main.mps"},
            RELAY_HELPER_ARGS,
            "relay mode",
        ),
        (
            "main.relay",
            True,
            {"Databricks-Model-Provider-Service": "main.relay"},
            RELAY_HELPER_ARGS,
            None,
        ),
        (
            "main.relay",
            True,
            {"Databricks-Model-Provider-Service": "main.relay"},
            ["claude-desktop-auth"],
            "relay mode",
        ),
        (
            "main.relay",
            True,
            {"Databricks-Model-Provider-Service": "main.relay"},
            ["claude-desktop-auth", "--relay"],
            "Claude CLI binary",
        ),
        (
            "main.mps",
            False,
            {"Databricks-Model-Provider-Service": "main.mps"},
            ["claude-desktop-auth", "--claude-binary", "/usr/local/bin/claude"],
            "Claude CLI binary",
        ),
    ],
)
def test_profile_must_use_the_selected_model_source(
    harness, monkeypatch, provider, relay, headers, helper_args, error
):
    monkeypatch.setattr(harness.probe, "PROVIDER", provider)
    monkeypatch.setattr(harness.probe, "RELAY", relay)
    profile = {
        "inferenceProvider": "gateway",
        "inferenceCustomHeaders": headers,
        "inferenceCredentialHelperArgs": helper_args,
    }
    if error:
        with pytest.raises(RuntimeError, match=error):
            harness.probe.check_model_source(profile)
    else:
        harness.probe.check_model_source(profile)


@pytest.mark.parametrize(
    ("provider", "token"), [("", "token"), ("main.relay", ""), ("main.relay", " ")]
)
def test_relay_probe_requires_service_and_subscription_token(harness, monkeypatch, provider, token):
    monkeypatch.setattr(harness.probe, "PROVIDER", provider)
    monkeypatch.setattr(harness.probe, "RELAY", True)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", token)
    with pytest.raises(RuntimeError, match="CLAUDE_CODE_OAUTH_TOKEN"):
        harness.probe.configure()


@pytest.mark.parametrize(("returncode", "stdout"), [(1, "unexpected-output"), (0, "")])
def test_pat_setup_failure_retains_redacted_traceback(harness, monkeypatch, returncode, stdout):
    monkeypatch.setattr(harness.probe, "MCP_SERVICE", "system.ai.web_search")
    monkeypatch.setattr(harness.probe, "RELAY", False)
    stderr = (
        "desktop-pat.py call /api/2.0/token/create test-bearer\n"
        + "traceback context\n" * 50
        + "URLError: nodename nor servname provided, or not known"
    )
    # PAT creation needs the live workspace; exercise only the failed subprocess result.
    monkeypatch.setattr(
        harness.probe.process,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=returncode, stdout=stdout, stderr=stderr
        ),
    )
    with pytest.raises(RuntimeError, match="Could not mint the Desktop PAT"):
        harness.probe.configure()
    saved = (harness.probe.EVIDENCE / "desktop-pat-stderr.txt").read_text()
    assert saved == stderr.replace("test-bearer", "[REDACTED]")
    assert "desktop-pat.py call /api/2.0/token/create" in saved[:-500]
    assert "unexpected-output" not in saved


def test_probe_reads_its_model_source_from_the_environment(harness, monkeypatch):
    monkeypatch.setenv("UG_COWORK_PROVIDER", "main.relay")
    monkeypatch.setenv("UG_COWORK_MODEL", "claude-haiku-4-5-20251001")
    monkeypatch.setenv("UG_COWORK_RELAY", "true")
    spec = importlib.util.spec_from_file_location("macos_cowork_probe_env", SCRIPTS / "probe.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    assert (probe.PROVIDER, probe.MODEL, probe.RELAY) == (
        "main.relay",
        "claude-haiku-4-5-20251001",
        True,
    )
    assert harness.probe.MODEL == "system.ai.claude-haiku-4-5"


@pytest.mark.parametrize("label", [None, "Haiku"])
def test_target_model_label_is_unambiguous(harness, label):
    target = {"name": harness.probe.MODEL, "labelOverride": label}
    other = {"name": "system.ai.other-model", "labelOverride": "Other"}
    assert harness.probe.configured_model_label({"inferenceModels": [target, other]}) == (
        label or harness.probe.MODEL
    )


@pytest.mark.parametrize(
    ("model", "wire_id"),
    [
        ("system.ai.gpt-5", "anthropic-aigw-115121115116101109.097105.103112116045053[1m]"),
        ("main.models.custom", "main.models.custom"),
        ("claude-haiku-4-5", "claude-haiku-4-5"),
    ],
)
@pytest.mark.parametrize("provider", ["", "main.models.provider"])
def test_canonical_model_selects_its_desktop_wire_id(
    harness, monkeypatch, model, wire_id, provider
):
    monkeypatch.setattr(harness.probe, "MODEL", model)
    monkeypatch.setattr(harness.probe, "PROVIDER", provider)
    target_id = model if provider else wire_id
    profile = {"inferenceModels": [{"name": target_id, "labelOverride": "Requested model"}]}

    assert harness.probe.configured_model_label(profile) == "Requested model"


@pytest.mark.parametrize(
    ("model", "wire_id"),
    [
        ("system.ai.gpt-5", "anthropic-aigw-115121115116101109.097105.103112116045053[1m]"),
        ("main.models.custom", "main.models.custom"),
        ("claude-haiku-4-5", "claude-haiku-4-5"),
    ],
)
def test_desktop_model_id_helper_entrypoint(model, wire_id):
    converted = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS.parents[2] / "tests/integration/utils/model_discovery.py"),
            model,
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert converted.stdout.strip() == wire_id


@pytest.mark.parametrize("other", [{"name": "Haiku"}, {"name": "other", "labelOverride": "Haiku"}])
def test_target_model_rejects_duplicate_display_labels(harness, other):
    models = [{"name": harness.probe.MODEL, "labelOverride": "Haiku"}, other]
    with pytest.raises(RuntimeError, match="label is ambiguous"):
        harness.probe.configured_model_label({"inferenceModels": models})


@pytest.mark.parametrize("target_count", [0, 2])
def test_target_model_must_appear_exactly_once(harness, target_count):
    models = [{"name": harness.probe.MODEL}] * target_count
    with pytest.raises(RuntimeError, match="model missing or ambiguous"):
        harness.probe.configured_model_label({"inferenceModels": models})


@pytest.mark.skipif(os.name != "posix", reason="macOS probe uses POSIX signals and permissions")
@pytest.mark.parametrize("failure", ["launch", "cleanup", "native_log", "result"])
def test_probe_failures_preserve_evidence_and_restore_signals(harness, monkeypatch, failure):
    private = harness.root / "private"
    private.mkdir(mode=0o700)
    evidence = harness.root / "macos-cowork-evidence"
    profile = harness.root / (
        "Library/Application Support/Claude-3p/configLibrary/"
        "5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6.json"
    )
    profile.parent.mkdir(parents=True)
    profile.write_text(
        json.dumps(
            {
                "inferenceProvider": "gateway",
                "inferenceModels": [{"name": harness.probe.MODEL}],
            }
        )
    )
    if failure == "native_log":
        (evidence / "native.log").mkdir()
    if failure == "result":
        (evidence / "result.json").mkdir()

    def run_native(args, **kwargs):
        if Path(args[0]).name == "desktop-ui":
            raise OSError("Accessibility unavailable")
        return subprocess.CompletedProcess(args, 0, stdout="configured", stderr="")

    def terminate():
        raise PermissionError("Cannot terminate Claude test-bearer")

    def launch_native(args, **kwargs):
        assert stat.S_IMODE(os.fstat(kwargs["stdout"].fileno()).st_mode) == 0o600
        kwargs["stdout"].write("native test-bearer")
        if failure != "cleanup":
            raise OSError("Claude launch failed test-bearer")
        return SimpleNamespace(terminate=terminate)

    # Native UG/Claude/Accessibility boundaries are unavailable in this component test.
    monkeypatch.setattr(
        harness.probe, "process", SimpleNamespace(run=run_native, popen=launch_native)
    )
    monkeypatch.setattr(
        harness.probe,
        "sys",
        SimpleNamespace(platform="darwin", executable=sys.executable, modules=sys.modules),
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: harness.root))
    monkeypatch.setitem(sys.modules, harness.probe.__name__, harness.probe)
    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGALRM)}
    if failure == "result":
        with pytest.raises(OSError):
            harness.probe.main(private)
    else:
        assert harness.probe.main(private) == 1
        report = json.loads((evidence / "result.json").read_text())
        assert report["responseAsserted"] is False
        if failure == "cleanup":
            assert report["error"] == "Accessibility unavailable"
            assert report["cleanupError"] == "Cannot terminate Claude [REDACTED]"
        else:
            assert report["error"] == "Claude launch failed [REDACTED]"
        if failure == "native_log":
            assert report["logError"]
    assert {sig: signal.getsignal(sig) for sig in handlers} == handlers
    assert signal.alarm(0) == 0
    if failure == "native_log":
        assert (private / "native.log").read_text() == "native test-bearer"
    else:
        assert (evidence / "native.log").read_text() == "native [REDACTED]"
        assert not (private / "native.log").exists()


@pytest.mark.parametrize("relay", [True, False])
@pytest.mark.parametrize("expected_model", [None, "system.ai.gpt-6-luna"])
def test_terminal_forwards_only_the_probe_environment(harness, monkeypatch, relay, expected_model):
    monkeypatch.setenv("UNRELATED_SECRET", "unrelated")
    source = {
        "UG_COWORK_PROVIDER": "main.relay" if relay else "main.mps",
        "UG_COWORK_MODEL": "claude-haiku-4-5-20251001",
        "UG_COWORK_RELAY": "true" if relay else "false",
        "GITHUB_RUN_ID": "12345",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_JOB": "cowork-inference-macos",
        "GITHUB_SHA": "a" * 40,
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "databricks/unity-gateway",
    }
    if expected_model is not None:
        source["UG_COWORK_VERIFY_MODEL"] = expected_model
    else:
        monkeypatch.delenv("UG_COWORK_VERIFY_MODEL", raising=False)
    if relay:
        source["CLAUDE_CODE_OAUTH_TOKEN"] = "oauth-secret"
    else:
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    for key, value in source.items():
        monkeypatch.setenv(key, value)
    forwarded = {}

    def capture_environment(args, **kwargs):
        forwarded.update(json.loads((Path(args[-1]).parent / "environment.json").read_text()))
        raise OSError("Terminal launch failed")

    # Terminal.app is a native launch boundary unavailable on non-macOS runners.
    monkeypatch.setattr(harness.terminal, "process", SimpleNamespace(run=capture_environment))
    with pytest.raises(OSError, match="Terminal launch failed"):
        harness.terminal.run_terminal()
    expected = {
        "UCODE_TEST_WORKSPACE": "https://workspace.example",
        "DATABRICKS_BEARER": "test-bearer",
        "RUNNER_TEMP": str(harness.root),
        "GITHUB_ACTIONS": "true",
        "PATH": os.environ["PATH"],
        **source,
    }
    assert forwarded == expected


def test_terminal_launch_failure_removes_credentials_and_retains_diagnostics(harness, monkeypatch):
    def fail_to_open_terminal(args, **kwargs):
        private = Path(args[-1]).parent
        if os.name == "posix":
            assert stat.S_IMODE(private.stat().st_mode) == 0o700
            assert stat.S_IMODE((private / "environment.json").stat().st_mode) == 0o600
        (private / "output.txt").write_text("launch failed test-bearer")
        raise OSError("Terminal launch failed")

    # Terminal.app is a native launch boundary unavailable on non-macOS runners.
    monkeypatch.setattr(harness.terminal, "process", SimpleNamespace(run=fail_to_open_terminal))
    with pytest.raises(OSError, match="Terminal launch failed"):
        harness.terminal.run_terminal()
    assert not list(harness.root.glob("macos-probe-*"))
    text = (harness.root / "macos-cowork-evidence/terminal.txt").read_text()
    assert "launch failed [REDACTED]" in text
    assert "Terminal launch failed" in text
    assert "test-bearer" not in text


@pytest.mark.skipif(os.name != "posix", reason="macOS cleanup uses POSIX process groups")
@pytest.mark.parametrize("invalid_group", [True, False])
@pytest.mark.parametrize("launch_error", [True, False])
def test_cleanup_errors_still_remove_credentials_and_keep_logs(
    harness, monkeypatch, invalid_group, launch_error
):
    def open_terminal(args, **kwargs):
        if args[0] == "/bin/ps":
            return subprocess.CompletedProcess(args, 0, stdout="12345 S\n")
        private = Path(args[-1]).parent
        (private / "pid.txt").write_text("1" if invalid_group else "12345")
        (private / "status.txt").write_text("0")
        (private / "output.txt").write_text("terminal output test-bearer\n")
        (private / "native.log").write_text("Authorization: Bearer test-bearer")
        if launch_error:
            raise OSError("Original probe failure")
        return subprocess.CompletedProcess(args, 0)

    def deny_kill(*args):
        assert not invalid_group, "An invalid process group must never be signalled"
        raise PermissionError("Cannot signal process group")

    # Terminal launch and OS permission errors are controlled; cleanup stays real.
    monkeypatch.setattr(harness.terminal, "process", SimpleNamespace(run=open_terminal))
    monkeypatch.setattr(harness.terminal.os, "killpg", deny_kill)
    error_type = OSError if launch_error else RuntimeError
    error_message = "Original probe failure" if launch_error else "Terminal probe cleanup failed"
    with pytest.raises(error_type, match=error_message):
        harness.terminal.run_terminal()
    assert not list(harness.root.glob("macos-probe-*"))
    evidence = harness.root / "macos-cowork-evidence"
    text = (evidence / "terminal.txt").read_text()
    assert "terminal output [REDACTED]" in text
    assert ("Refusing" if invalid_group else "Cannot signal") in text
    if launch_error:
        assert "Original probe failure" in text
    assert (evidence / "native.log").read_text() == "Authorization: Bearer [REDACTED]"


def test_terminal_surfaces_wait_and_failure_diagnostics(harness, monkeypatch, capsys):
    def open_terminal(args, **kwargs):
        private = Path(args[-1]).parent
        (private / "output.txt").write_text(
            'Cowork wait: {"condition":"native task", "elapsedSeconds":300}\n'
            "Cowork probe error: parent turn did not complete\n"
            "unrelated native chatter\n"
        )
        (private / "status.txt").write_text("1")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(harness.terminal, "process", SimpleNamespace(run=open_terminal))
    assert harness.terminal.run_terminal() == 1
    console = capsys.readouterr().out
    assert "elapsedSeconds" in console and "parent turn did not complete" in console
    assert "unrelated native chatter" not in console


@pytest.mark.skipif(os.name != "posix", reason="macOS cleanup uses POSIX process groups")
@pytest.mark.parametrize(
    ("snapshot", "exit_code"),
    [("54321 S\n", 0), ("12345 Z\n12345 Z+\n", 0), ("12345 Z\n", 1)],
)
def test_terminal_denied_signal_preserves_exited_probe_status(
    harness, monkeypatch, snapshot, exit_code
):
    def native_boundary(args, **kwargs):
        if args[0] == "/bin/ps":
            assert args == ["/bin/ps", "-axo", "pgid=,stat="]
            assert kwargs["check"] and kwargs["timeout"] == 10
            return subprocess.CompletedProcess(args, 0, stdout=snapshot)
        private = Path(args[-1]).parent
        (private / "pid.txt").write_text("12345")
        (private / "status.txt").write_text(str(exit_code))
        return subprocess.CompletedProcess(args, 0)

    def denied_signal(group, sig):
        assert group == 12345 and sig == signal.SIGTERM
        raise PermissionError("Cannot signal")

    # Terminal and the macOS signal/inspection boundaries are controlled; cleanup stays real.
    monkeypatch.setattr(harness.terminal, "process", SimpleNamespace(run=native_boundary))
    monkeypatch.setattr(harness.terminal.os, "killpg", denied_signal)
    assert harness.terminal.run_terminal() == exit_code
    assert not list(harness.root.glob("macos-probe-*"))


@pytest.mark.skipif(os.name != "posix", reason="macOS cleanup uses POSIX process groups")
@pytest.mark.parametrize("inspection", ["empty", "malformed", "exit", "timeout"])
def test_denied_group_inspection_fails_closed(harness, monkeypatch, inspection):
    private = harness.root / "private"
    private.mkdir()
    (private / "pid.txt").write_text("12345")
    (private / "status.txt").write_text("0")

    def inspect_group(args, **kwargs):
        if inspection == "timeout":
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        if inspection == "exit":
            raise subprocess.CalledProcessError(1, args)
        return subprocess.CompletedProcess(
            args, 0, stdout="" if inspection == "empty" else "malformed"
        )

    def denied_signal(*args):
        raise PermissionError("Cannot signal")

    # Exercise the real cleanup while controlling the platform-only permission failure.
    monkeypatch.setattr(harness.terminal, "process", SimpleNamespace(run=inspect_group))
    monkeypatch.setattr(harness.terminal.os, "killpg", denied_signal)
    errors = harness.terminal.cleanup(private, "")
    assert len(errors) == 1
    assert "Cannot inspect probe process group 12345 after SIGTERM denied" in errors[0]
    assert not private.exists()


@pytest.mark.skipif(os.name != "posix", reason="macOS cleanup uses POSIX process groups")
def test_denied_signal_checks_real_process_group_liveness(harness, monkeypatch):
    private = harness.root / "private"
    private.mkdir()
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    (private / "pid.txt").write_text(str(child.pid))
    (private / "status.txt").write_text("0")

    def denied_signal(*args):
        raise PermissionError("Cannot signal")

    # Only the permission denial is simulated; ps inspects a real isolated process group.
    monkeypatch.setattr(harness.terminal.os, "killpg", denied_signal)
    try:
        with pytest.raises(RuntimeError, match="denied for live probe process group"):
            harness.terminal.stop_process_group(private)
        child.terminate()
        child.wait(timeout=5)
        harness.terminal.stop_process_group(private)
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)


@pytest.mark.skipif(os.name != "posix", reason="macOS cleanup uses POSIX process groups")
def test_terminal_timeout_stops_process_and_preserves_final_evidence(harness, monkeypatch):
    children = []
    child_code = """
import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[2])
from probe import stop_probe
from diagnostics import ProbeStopped

private = Path(sys.argv[1])
evidence = Path(os.environ['RUNNER_TEMP']) / 'macos-cowork-evidence'
(private / 'pid.txt').write_text(str(os.getpid()))
(private / 'native.log').write_text('native test-bearer')
signal.signal(signal.SIGTERM, stop_probe)
try:
    print('ready', flush=True)
    signal.pause()
except ProbeStopped as exc:
    (private / 'output.txt').write_text(str(exc) + ' test-bearer')
finally:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    (evidence / 'result.json').write_text('{"responseAsserted": false}')
    (private / 'status.txt').write_text('1')
"""

    def open_terminal_child(args, **kwargs):
        private = Path(args[-1]).parent
        child = subprocess.Popen(
            [sys.executable, "-c", child_code, str(private), str(SCRIPTS)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        children.append(child)
        assert select.select([child.stdout], [], [], 10)[0], "Child did not start"
        assert child.stdout.readline().strip() == "ready"
        return subprocess.CompletedProcess(args, 0)

    # Replace only Terminal.app; use a real isolated process and the probe's signal handler.
    monkeypatch.setattr(harness.terminal, "process", SimpleNamespace(run=open_terminal_child))
    monkeypatch.setattr(harness.terminal, "TERMINAL_TIMEOUT_SECONDS", 0)
    try:
        with pytest.raises(RuntimeError, match="Terminal probe did not finish"):
            harness.terminal.run_terminal()
        assert children[0].wait(timeout=5) == 0
        assert not list(harness.root.glob("macos-probe-*"))
        evidence = harness.root / "macos-cowork-evidence"
        assert json.loads((evidence / "result.json").read_text()) == {"responseAsserted": False}
        assert (evidence / "native.log").read_text() == "native [REDACTED]"
        text = (evidence / "terminal.txt").read_text()
        assert "SIGTERM" in text
        assert "[REDACTED]" in text
        assert "test-bearer" not in text
    finally:
        for child in children:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
            child.communicate(timeout=5)


@pytest.fixture
def tasks(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("macos_cowork_tasks", SCRIPTS / "tasks.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.Path, "home", lambda: tmp_path)
    return module


@pytest.mark.parametrize("capability", ["file", "skill", "mcp", "routing-on", "routing-off"])
def test_prepared_task_prompts_have_distinct_nonces(harness, tasks, monkeypatch, capability):
    profile = harness.root / harness.probe.DESKTOP_PROFILE
    profile.parent.mkdir(parents=True)
    profile.write_text(
        json.dumps(
            {
                "inferenceModels": [{"name": harness.probe.MODEL}],
                "managedMcpServers": [WEB_SEARCH_PROXY],
            }
        )
    )
    account = tasks.session_root() / "org/account"
    account.mkdir(parents=True)
    (account / "cowork_account_settings.json").write_text("{}")
    payload = json.dumps(
        {
            "plugins": [
                {
                    "id": tasks.PLUGIN_ID,
                    "enabled": True,
                    "installPath": str(harness.root / "installed"),
                }
            ]
        }
    )
    # Native CLI/plugin and connector processes are external; task preparation stays real.
    monkeypatch.setattr(tasks.shutil, "which", lambda _: "/installed/claude")
    monkeypatch.setattr(
        tasks,
        "process",
        SimpleNamespace(
            run=lambda args, **kwargs: subprocess.CompletedProcess(
                args, 0, stdout=payload, stderr=""
            )
        ),
    )
    first = tasks.prepare_task(capability, harness.probe)
    second = tasks.prepare_task(capability, harness.probe)
    base = tasks.FIXTURE["prompts"]["routing" if capability.startswith("routing-") else capability]
    for task in (first, second):
        prefix, prompt = task["prompt"].split(". ", 1)
        assert re.fullmatch(r"Task [0-9a-f]{8}", prefix)
        assert prompt == base
        assert not task.get("expected") or task["expected"] not in task["prompt"]
    assert first["prompt"] != second["prompt"]


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("returncode", [0, 1])
def test_routing_task_uses_cli_controls_without_a_file(
    harness, tasks, monkeypatch, enabled, returncode
):
    profile = harness.root / harness.probe.DESKTOP_PROFILE
    profile.parent.mkdir(parents=True)
    models = [harness.probe.MODEL, "system.ai.claude-sonnet-4-6"]
    profile.write_text(json.dumps({"inferenceModels": [{"name": model} for model in models]}))
    mode = "on" if enabled else "off"

    # The native CLI installation is external; task preparation stays real.
    def configure(args, **kwargs):
        assert args == [str(Path(sys.executable).parent / "ug"), "cowork-smart-routing", mode]
        return subprocess.run(
            [sys.executable, "-c", f"print('test-bearer', end=''); raise SystemExit({returncode})"],
            **kwargs,
        )

    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=configure))
    if returncode:
        with pytest.raises(RuntimeError, match="Could not configure Cowork Smart Routing"):
            tasks.prepare_task(f"routing-{mode}", harness.probe)
        return
    task = tasks.prepare_task(f"routing-{mode}", harness.probe)
    assert task["capability"] == "routing"
    assert task["routingEnabled"] is enabled
    assert task["candidates"] == models
    assert task["parentModel"] == harness.probe.MODEL
    assert task["prompt"].split(". ", 1)[1] == tasks.FIXTURE["prompts"]["routing"]
    assert not {"folder", "expectedFile", "expected"} & task.keys()
    assert not (harness.root / "Documents/CoworkProbe").exists()
    assert (harness.probe.EVIDENCE / "routing-configure.txt").read_text() == "[REDACTED]"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_activity_capture_tolerates_incomplete_native_transcripts(
    harness, tasks, monkeypatch, encoding
):
    label = "Read invoice · claude-haiku-5-5"
    transcript = harness.root / "native.jsonl"
    row = {"message": {"content": [{"name": "Agent", "input": {"description": label}}]}}
    transcript.write_text("\n" + json.dumps(row) + '\n{"partial":\n', encoding=encoding)
    snapshot = json.dumps([["AXButton", label, "", "", "", "1", "0"]])
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        save=harness.probe.save,
        ui=lambda *args, **kwargs: snapshot,
    )
    # Accessibility and screenshots require macOS; transcript parsing and artifact writes run here.
    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=lambda *args, **kwargs: None))
    tasks.capture_routing_activity(desktop, {"transcript": str(transcript)})
    captured = json.loads((desktop.EVIDENCE / "agent-detail-0-ui.json").read_text())
    assert captured[0][1] == label


def test_failed_routing_task_retains_original_error_when_activity_capture_fails(
    harness, tasks, monkeypatch
):
    prompt = "Delegate the file read"
    transcript = tasks.session_root() / "org/account/projects/session/current.jsonl"
    transcript.parent.mkdir(parents=True)
    text = (
        "\n".join(
            json.dumps(row)
            for row in [
                {"message": {"role": "user", "content": prompt}},
                {
                    "message": {
                        "role": "assistant",
                        "model": "system.ai.claude-sonnet-4-6",
                        "stop_reason": "end_turn",
                        "content": "wrong",
                    }
                },
            ]
        )
        + "\n"
    )
    transcript.write_text(text)
    task = {
        "capability": "routing",
        "routingEnabled": True,
        "folder": "selected-folder",
        "prompt": prompt,
        "expected": "hidden-value",
        "parentModel": "system.ai.claude-sonnet-4-6",
        "candidates": ["system.ai.claude-sonnet-4-6"],
        "startedAfter": "2020-01-01T00:00:00+00:00",
        "routerLogDirectory": str(harness.root / "routing-logs"),
    }
    desktop = SimpleNamespace(
        ui=lambda *args, **kwargs: "[]",
        wait_for=lambda *args, **kwargs: "[]",
        save=harness.probe.save,
        record_wait=harness.probe.record_wait,
    )
    # Routing does not need a folder; run the real evidence and activity parsers.
    monkeypatch.setattr(
        tasks, "select_folder", lambda *args: pytest.fail("unexpected folder selection")
    )
    with pytest.raises(RuntimeError, match="No completed native delegation receipt"):
        tasks.run_task(desktop, task, {})
    assert (harness.probe.EVIDENCE / "session.jsonl").read_text() == text
    assert (
        "No native agent activity labels"
        in (harness.probe.EVIDENCE / "agent-activity-error.txt").read_text()
    )


@pytest.mark.parametrize(
    ("restart", "failures", "error", "status", "task_page", "recovers"),
    [
        ("during", (2,), "Claude window is unavailable", "passed", "Invoice - Claude", True),
        (
            "during",
            (2,),
            "Claude window is unavailable (AX error -25204)",
            "passed",
            "Invoice - Claude",
            True,
        ),
        ("during", (3,), "Claude process is unavailable", "passed", "Invoice - Claude", True),
        (
            "during",
            (2,),
            "Accessibility service is unavailable",
            "passed",
            "Invoice - Claude",
            False,
        ),
        ("none", (2,), "Accessibility service is unavailable", "passed", "Invoice - Claude", False),
        (
            "during",
            (2,),
            "Accessibility service is unavailable",
            "pending",
            "Invoice - Claude",
            False,
        ),
        ("during", (2,), "Accessibility service is unavailable", "passed", None, False),
        ("submit", (2,), "Claude window is unavailable", "passed", "Invoice - Claude", True),
        ("prior", (2,), "Claude window is unavailable", "passed", "Invoice - Claude", False),
        ("none", (2,), "Claude window is unavailable", "passed", "Invoice - Claude", False),
        ("none", (3,), "Claude process is unavailable", "passed", "Invoice - Claude", False),
        ("during", (2,), "Claude window is unavailable", "pending", "Invoice - Claude", True),
        ("during", (2,), "Accessibility permission denied", "passed", "Invoice - Claude", False),
        (
            "during",
            (2,),
            "AXPress failed for Show sidebar: -25204",
            "passed",
            "Invoice - Claude",
            False,
        ),
        (
            "during",
            (2,),
            "wrapped: Claude window is unavailable (AX error -25204) extra",
            "passed",
            "Invoice - Claude",
            False,
        ),
        (
            "none",
            (2,),
            "Claude window is unavailable (AX error -25204)",
            "passed",
            "Invoice - Claude",
            False,
        ),
        (
            "during",
            (2,),
            "Claude window is unavailable (AX error -25204)",
            "pending",
            "Invoice - Claude",
            True,
        ),
        ("during", (2,), "Claude window is unavailable", "passed", None, False),
        ("during", (2,), "Claude window is unavailable (AX error -25204)", "passed", None, False),
        ("during", (2, 3), "Claude window is unavailable", "passed", "Invoice - Claude", False),
    ],
)
def test_completed_followup_recovers_a_snapshot_only_after_vm_restart(
    harness, tasks, monkeypatch, restart, failures, error, status, task_page, recovers
):
    transcript = harness.root / "session.jsonl"
    transcript.write_text("{}\n")
    router = harness.root / "router"
    router.mkdir()
    (router / "cowork-session.jsonl").write_text("{}\n")
    page = "Invoice - Claude"
    snapshot = json.dumps(
        [
            ["AXWebArea", page, "", "", "", "1", "0"],
            ["AXTextArea", "", "Write your prompt to Claude", "read once", "", "1", "0"],
        ]
    )
    submitted = []
    snapshots = []
    display_checks = []
    restart_count = [0]

    def ui(operation, *args, **kwargs):
        if operation == "pid":
            return "123"
        assert operation == "snapshot"
        snapshots.append(operation)
        if len(snapshots) in failures:
            if restart == "during":
                restart_count[0] = 1
            raise RuntimeError(error)
        return snapshot

    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        ui=ui,
        wait_for=lambda *args, **kwargs: snapshot,
        vm_restarts=lambda: restart_count[0],
        save=harness.probe.save,
    )
    task = {
        "capability": "routing",
        "routingEnabled": True,
        "followup": True,
        "taskPage": task_page,
        "prompt": "read once",
        "routerLogDirectory": str(router),
    }

    def type_followup(*args, **kwargs):
        if restart == "prior":
            restart_count[0] = 1

    def pointer_click(*args, **kwargs):
        submitted.append(args[2])
        if restart == "submit":
            restart_count[0] = 1

    monkeypatch.setattr(tasks, "type_followup", type_followup)
    monkeypatch.setattr(tasks, "pointer_click", pointer_click)
    monkeypatch.setattr(tasks, "runtime_task", lambda *args: object())
    statuses = iter([status, "passed"])
    monkeypatch.setattr(
        tasks,
        "inspect_sessions",
        lambda *args: {"status": next(statuses, "passed"), "transcript": str(transcript)},
    )
    monkeypatch.setattr(tasks, "capture_routing_activity", lambda *args: None)
    monkeypatch.setattr(tasks, "assert_routing_display", lambda *args: display_checks.append(True))
    report = {}
    if recovers:
        tasks.run_task(desktop, task, report)
        assert report["passed"] and report["responseAsserted"]
        assert report["routingDisplayVerified"]
        assert display_checks == [True]
        assert (desktop.EVIDENCE / "routing-live-1-ui.json").read_text() == snapshot
    else:
        with pytest.raises(RuntimeError) as failure:
            tasks.run_task(desktop, task, report)
        assert str(failure.value) == error
        assert not report.get("passed", False)
    assert submitted == ["Send message"]


def test_task_timing_artifact_retains_correlated_failure_without_private_content(
    harness, tasks, monkeypatch
):
    monkeypatch.setenv("GITHUB_RUN_ID", "12345")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("GITHUB_JOB", "cowork-inference-macos")
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "databricks/unity-gateway")
    task = {
        "capability": "routing",
        "followup": True,
        "taskPage": "private page",
        "prompt": "private prompt test-bearer",
        "sessionId": "12345678-1234-1234-1234-123456789abc",
    }
    desktop = SimpleNamespace(EVIDENCE=harness.probe.EVIDENCE)
    (desktop.EVIDENCE / "version.txt").write_text("4.23118.0\n")
    monkeypatch.setattr(tasks, "type_followup", lambda *args, **kwargs: None)
    desktop.ui = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("private UI failure"))
    desktop.wait_for = lambda *args, **kwargs: desktop.ui("snapshot")
    desktop.save = harness.probe.save
    with pytest.raises(RuntimeError, match="private UI failure"):
        tasks.run_task(desktop, task, {})
    text = (desktop.EVIDENCE / "phase-timing.jsonl").read_text()
    events = [json.loads(line) for line in text.splitlines()]
    assert [event["boundary"] for event in events] == ["start", "error"]
    assert all(event["session_id"] == "12345678-1234-1234-1234-123456789abc" for event in events)
    assert all(event["run_id"] == "12345" and event["run_attempt"] == "2" for event in events)
    assert all(event["job"] == "cowork-inference-macos" for event in events)
    assert all(event["commit"] == "a" * 40 for event in events)
    assert all(
        event["run_url"]
        == "https://github.com/databricks/unity-gateway/actions/runs/12345/attempts/2"
        for event in events
    )
    assert all(event["job_url"] is None for event in events)
    assert all(event["desktop_version"] == "4.23118.0" for event in events)
    assert all(
        event["python_version"] == ".".join(map(str, sys.version_info[:3])) for event in events
    )
    assert all(
        event[key] is None for event in events for key in ("child_id", "request_id", "trace_id")
    )
    assert "private" not in text and "test-bearer" not in text


@pytest.mark.parametrize(
    ("capture_mode", "initial_session"),
    [("ok", False), ("ok", True), ("io-error", False), ("io-timeout", False), ("alarm", False)],
)
def test_task_timing_does_not_change_success(
    harness, tasks, monkeypatch, capture_mode, initial_session
):
    session_id = "12345678-1234-1234-1234-123456789abc"
    transcript = harness.root / f"{session_id}.jsonl"
    transcript.write_text("{}\n")
    task = {
        "capability": "routing",
        "routingEnabled": False,
        "followup": True,
        "taskPage": "existing page",
        "prompt": "private prompt",
    }
    if initial_session:
        task["sessionId"] = session_id
    desktop = SimpleNamespace(
        wait_for=lambda *args, **kwargs: None,
        EVIDENCE=harness.probe.EVIDENCE,
        ui=lambda *args, **kwargs: "[]",
        save=harness.probe.save,
    )
    monkeypatch.setattr(tasks, "type_followup", lambda *args, **kwargs: None)
    monkeypatch.setattr(tasks, "pointer_click", lambda *args, **kwargs: None)
    monkeypatch.setattr(tasks, "runtime_task", lambda *args: object())
    monkeypatch.setattr(
        tasks, "inspect_sessions", lambda *args: {"status": "passed", "transcript": str(transcript)}
    )
    artifact = desktop.EVIDENCE / "phase-timing.jsonl"
    if capture_mode == "io-error":
        artifact.mkdir()
    elif capture_mode in {"alarm", "io-timeout"}:
        original_open = Path.open

        class BoundaryWriter:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                self.stream.__enter__()
                return self

            def __exit__(self, *args):
                return self.stream.__exit__(*args)

            def write(self, text):
                if json.loads(text)["boundary"] == "finish":
                    if capture_mode == "alarm":
                        raise tasks.ProbeStopped("SIGALRM")
                    raise TimeoutError("artifact I/O timeout")
                return self.stream.write(text)

        def open_with_alarm(path, *args, **kwargs):
            stream = original_open(path, *args, **kwargs)
            return BoundaryWriter(stream) if path == artifact else stream

        monkeypatch.setattr(Path, "open", open_with_alarm)
    report = {}
    if capture_mode == "alarm":
        with pytest.raises(TimeoutError, match="SIGALRM"):
            tasks.run_task(desktop, task, report)
    else:
        tasks.run_task(desktop, task, report)
    assert report["passed"] and report["responseAsserted"]
    if capture_mode == "ok":
        events = [json.loads(line) for line in artifact.read_text().splitlines()]
        assert [event["boundary"] for event in events] == [
            "start",
            "submitted",
            "observed",
            "finish",
        ]
        assert [event["session_id"] for event in events] == [
            session_id if initial_session else None,
            session_id if initial_session else None,
            session_id,
            session_id,
        ]
        assert "private prompt" not in artifact.read_text()


@pytest.mark.parametrize("alarm", [False, True])
def test_timing_version_read_distinguishes_io_timeout_from_probe_alarm(
    harness, tasks, monkeypatch, alarm
):
    original_open = Path.open

    def open_with_alarm(path, *args, **kwargs):
        if path.name == "version.txt":
            if alarm:
                raise tasks.ProbeStopped("SIGALRM")
            raise TimeoutError("artifact I/O timeout")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_with_alarm)
    if alarm:
        with pytest.raises(TimeoutError, match="SIGALRM"):
            with tasks.phase_timing(harness.probe, "task"):
                pass
    else:
        with tasks.phase_timing(harness.probe, "task"):
            pass
        events = [
            json.loads(line)
            for line in (harness.probe.EVIDENCE / "phase-timing.jsonl").read_text().splitlines()
        ]
        assert all(event["desktop_version"] is None for event in events)


def test_timing_samples_boundaries_before_metadata_io(harness, tasks, monkeypatch):
    now = [0.0]
    reads = []
    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: now[0]))
    original_open = Path.open

    class SlowVersion(io.StringIO):
        def read(self, size=-1):
            reads.append(size)
            now[0] += 7
            return super().read(size)

    def open_slow_version(path, *args, **kwargs):
        if path.name == "version.txt":
            return SlowVersion("4.23118.0")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_slow_version)
    with tasks.phase_timing(harness.probe, "task"):
        pass
    events = [
        json.loads(line)
        for line in (harness.probe.EVIDENCE / "phase-timing.jsonl").read_text().splitlines()
    ]
    assert [event["elapsed_seconds"] for event in events] == [0, 7]
    assert reads == [129]
    assert all(event["desktop_version"] == "4.23118.0" for event in events)


@pytest.mark.parametrize(
    ("action", "name", "phase"),
    [("off", "command", "off"), ("logs --id private-id", "logs-detail", "logs-detail")],
)
def test_session_command_timing_is_correlated_without_recording_arguments(
    harness, tasks, monkeypatch, action, name, phase
):
    session_id = "12345678-1234-1234-1234-123456789abc"
    transcript = harness.root / f"{session_id}.jsonl"
    transcript.write_text("")
    now = [0.0]
    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: now[0]))
    calls = iter([[], [{"message": {}}]])

    def read_records(path):
        rows = next(calls)
        if rows:
            now[0] += 2
        return rows

    monkeypatch.setitem(tasks.session_evidence, "read_records", read_records)
    monkeypatch.setitem(tasks.session_evidence, "command_output", lambda *args: "complete")

    def followup(*args, record, **kwargs):
        record("navigation-start")

    monkeypatch.setattr(tasks, "type_followup", followup)

    def send(*args, **kwargs):
        now[0] += 5

    def snapshot(*args, **kwargs):
        now[0] += 3
        return json.dumps([["AXStaticText", "complete", "", "", ""]])

    monkeypatch.setattr(tasks, "pointer_click", send)
    desktop = SimpleNamespace(
        wait_for=lambda *args, **kwargs: None,
        EVIDENCE=harness.probe.EVIDENCE,
        ui=snapshot,
        save=harness.probe.save,
    )
    tasks.run_session_command(desktop, transcript, action, ["complete"], name, task_page="page")
    text = (desktop.EVIDENCE / "phase-timing.jsonl").read_text()
    events = [json.loads(line) for line in text.splitlines()]
    assert [event["boundary"] for event in events] == [
        "start",
        "navigation-start",
        "snapshot-start",
        "snapshot-finish",
        "send-start",
        "submitted",
        "observed",
        "finish",
    ]
    assert all(event["phase"] == phase and event["session_id"] == session_id for event in events)
    elapsed = {event["boundary"]: event["elapsed_seconds"] for event in events}
    for start, end, minimum in [
        ("snapshot-start", "snapshot-finish", 3),
        ("send-start", "submitted", 5),
        ("submitted", "observed", 2),
        ("observed", "finish", 3),
    ]:
        assert elapsed[end] - elapsed[start] >= minimum
    assert "private-id" not in text


@pytest.mark.parametrize("native_format", ["system", "assistant"])
@pytest.mark.parametrize("defect", [None, "wrong-model", "inference"])
@pytest.mark.parametrize(
    ("model", "escaped"),
    [
        (
            "anthropic-aigw-115121115116101109.097105.103112116045054045049045115111108[1m]",
            "anthropic-aigw-115121115116101109.097105.103112116045054045049045115111108&#91;1m&#93;",
        ),
        ("team.models.my_model", "team.models.my&#95;model"),
        ("model&variant", "model&amp;variant"),
    ],
)
def test_session_command_checks_rendered_markdown_without_accepting_wrong_output(
    harness, tasks, monkeypatch, native_format, defect, model, escaped
):
    transcript = harness.root / "session.jsonl"
    transcript.write_text("")
    action = "logs --id abcd1234"
    selected = "different-model" if defect == "wrong-model" else escaped
    output = f"### Routing decision abcd1234\n\n| Selected | {selected} |"
    command = {"commandRun": {"command": "ug:smart-router", "args": action}}
    if native_format == "system":
        command.update(
            type="system",
            subtype="local_command",
            content=f"<local-command-stdout>{output}</local-command-stdout>",
        )
    else:
        command.update(type="assistant", message={"model": "<synthetic>", "content": output})
    records = [command]
    if defect == "inference":
        records.append({"type": "assistant", "message": {"model": "real-model"}})

    # Native input is unavailable here; keep transcript parsing and both output checks real.
    monkeypatch.setattr(tasks, "type_followup", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        tasks,
        "pointer_click",
        lambda *args, **kwargs: transcript.write_text("\n".join(map(json.dumps, records)) + "\n"),
    )
    desktop = SimpleNamespace(
        wait_for=lambda *args, **kwargs: None,
        ui=lambda *args: json.dumps(
            [["AXStaticText", f"Routing decision abcd1234 {model}", "", "", ""]]
        ),
        save=harness.probe.save,
    )
    expected = ["Routing decision abcd1234", model]
    if defect:
        error = (
            "did not complete locally"
            if defect == "wrong-model"
            else "unexpectedly invoked inference"
        )
        with pytest.raises(RuntimeError, match=error):
            tasks.run_session_command(desktop, transcript, action, expected, task_page="page")
    else:
        tasks.run_session_command(desktop, transcript, action, expected, task_page="page")


@pytest.mark.parametrize(("kind", "delay"), [("task", 301), ("command", 61)])
def test_timing_write_does_not_extend_default_deadlines(harness, tasks, monkeypatch, kind, delay):
    from contextlib import contextmanager

    now = [0.0]
    monkeypatch.setattr(
        tasks, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=lambda _: None)
    )

    @contextmanager
    def slow_timing(*args, **kwargs):
        def record(boundary, *args):
            if boundary == "submitted":
                now[0] += delay

        yield record

    monkeypatch.setattr(tasks, "phase_timing", slow_timing)
    monkeypatch.setattr(tasks, "select_folder", lambda *args: None)
    monkeypatch.setattr(tasks, "type_followup", lambda *args, **kwargs: None)
    monkeypatch.setattr(tasks, "pointer_click", lambda *args, **kwargs: None)
    monkeypatch.setitem(tasks.session_evidence, "read_records", lambda path: [])
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        wait_for=lambda *args, **kwargs: None,
        ui=lambda *args, **kwargs: "[]",
        save=lambda *args: None,
        record_wait=lambda *args: None,
    )
    if kind == "task":
        with pytest.raises(RuntimeError, match="No completed native task"):
            tasks.run_task(desktop, {"capability": "file", "prompt": "probe"}, {})
    else:
        with pytest.raises(RuntimeError, match="did not complete locally"):
            tasks.run_session_command(
                desktop, harness.root / "session.jsonl", "off", [], task_page="page"
            )
    assert now[0] == delay


def test_timing_artifact_rejects_untrusted_identifiers(harness, tasks, monkeypatch):
    for key in (
        "GITHUB_RUN_ID",
        "GITHUB_RUN_ATTEMPT",
        "GITHUB_JOB",
        "GITHUB_SHA",
        "GITHUB_SERVER_URL",
        "GITHUB_REPOSITORY",
    ):
        monkeypatch.setenv(key, "private-secret")
    with tasks.phase_timing(harness.probe, "task", "private-secret", "private-secret"):
        pass
    text = (harness.probe.EVIDENCE / "phase-timing.jsonl").read_text()
    assert "private-secret" not in text
    for line in text.splitlines():
        event = json.loads(line)
        assert all(
            event[key] is None
            for key in (
                "capability",
                "session_id",
                "run_id",
                "run_attempt",
                "job",
                "commit",
                "run_url",
                "job_url",
            )
        )


def test_timing_artifact_bounds_metadata(harness, tasks, monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://" + "a" * 254)
    monkeypatch.setenv("GITHUB_REPOSITORY", "a/b")
    (harness.probe.EVIDENCE / "version.txt").write_text("1" * 500)
    with tasks.phase_timing(harness.probe, "task"):
        pass
    events = [
        json.loads(line)
        for line in (harness.probe.EVIDENCE / "phase-timing.jsonl").read_text().splitlines()
    ]
    assert all(event["run_url"] is None and event["desktop_version"] is None for event in events)


@pytest.mark.parametrize("capability", ["file", "routing"])
def test_pending_native_task_retains_elapsed_state_without_extending_deadline(
    harness, tasks, monkeypatch, capsys, capability
):
    now = 0

    def advance(seconds):
        nonlocal now
        now += seconds

    clock = SimpleNamespace(monotonic=lambda: now, sleep=advance)
    monkeypatch.setattr(tasks, "time", clock)
    monkeypatch.setattr(harness.probe, "time", clock)
    monkeypatch.setattr(tasks, "select_folder", lambda *_: None)
    task = {
        "capability": capability,
        "routingEnabled": True,
        "routerLogDirectory": str(harness.root / "routing-logs"),
        "prompt": "read the hidden file test-bearer",
        "startedAfter": "2020-01-01T00:00:00+00:00",
    }
    transcript = tasks.session_root() / "org/account/projects/session/current.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({"message": {"role": "user", "content": task["prompt"]}}))
    desktop = SimpleNamespace(
        ui=lambda *args, **kwargs: json.dumps(
            [["AXWebArea", "Invoice - Claude", "", "", "", "1", "0"]]
        ),
        wait_for=lambda *args, **kwargs: "[]",
        save=harness.probe.save,
        record_wait=harness.probe.record_wait,
    )
    report = {}
    with pytest.raises(RuntimeError, match="successful tool evidence after"):
        tasks.run_task(desktop, task, report, deadline=3)
    assert now == 3 and report["submitted"]
    if capability == "routing":
        assert report["taskPage"] == "Invoice - Claude"
        assert (harness.probe.EVIDENCE / "task-page-ui.json").exists()
    assert report["session"]["status"] == "pending"
    assert report["session"]["transcript"] == str(transcript)
    state = json.loads((harness.probe.EVIDENCE / "wait-state.json").read_text())
    assert state["elapsedSeconds"] == 3
    assert state["lastObservation"]["transcript"] == str(transcript)
    assert "Cowork wait:" in capsys.readouterr().out


@pytest.mark.parametrize("snapshot", ["not-json", '[[] , ["AXWebArea"]]'])
@pytest.mark.parametrize("retained", [False, True])
def test_task_page_capture_ignores_invalid_snapshot(
    harness, tasks, monkeypatch, snapshot, retained
):
    # Malformed native Accessibility output must not erase a previously observed task.
    monkeypatch.setattr(
        harness.probe,
        "process",
        SimpleNamespace(
            run=lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, stdout=snapshot)
        ),
    )
    report = {"taskPage": "Invoice - Claude"} if retained else {}
    tasks.capture_task_page(harness.probe, report, snapshot=snapshot if retained else None)
    assert report.get("taskPage") == ("Invoice - Claude" if retained else None)
    if snapshot == "not-json":
        assert report["taskPageCaptureError"]


@pytest.mark.parametrize(
    "initial_page, final_page",
    [
        ("New task - Claude", "Invoice - Claude"),
        ("Invoice - Claude", "New task - Claude"),
        ("Provisional task - Claude", "Invoice - Claude"),
    ],
)
def test_successful_routing_task_retains_page_from_initial_or_final_snapshot(
    harness, tasks, monkeypatch, initial_page, final_page
):
    pages = iter([initial_page, final_page])

    def ui(operation, *args, **kwargs):
        if operation == "snapshot":
            return json.dumps([["AXWebArea", next(pages), "", "", "", "1", "0"]])
        return ""

    transcript = harness.root / "native.jsonl"
    transcript.write_text("{}")
    task = {
        "capability": "routing",
        "routingEnabled": True,
        "routerLogDirectory": str(harness.root / "routing-logs"),
        "prompt": "Read invoice",
    }
    desktop = SimpleNamespace(ui=ui, wait_for=lambda *args, **kwargs: "[]", save=harness.probe.save)
    # Native completion/model-display validation is covered independently; run real task orchestration.
    monkeypatch.setattr(tasks, "select_folder", lambda *args: None)
    monkeypatch.setattr(
        tasks, "inspect_sessions", lambda *args: {"status": "passed", "transcript": str(transcript)}
    )
    monkeypatch.setattr(tasks, "capture_routing_activity", lambda *args: None)
    monkeypatch.setattr(tasks, "assert_routing_display", lambda *args: None)
    report = {}
    tasks.run_task(desktop, task, report)
    assert report["passed"] and report["taskPage"] == "Invoice - Claude"
    assert json.loads((harness.probe.EVIDENCE / "response-ui.json").read_text())[0][1] == final_page
    assert (
        json.loads((harness.probe.EVIDENCE / "task-page-ui.json").read_text())[0][1]
        == "Invoice - Claude"
    )


@pytest.mark.parametrize(
    "pages",
    [
        ["Invoice - Claude"],
        ["New task - Claude", "Invoice - Claude"],
        ["Invoice - Claude", "Other - Claude"],
        ["New task - Claude"],
    ],
)
def test_toggle_command_failure_keeps_phase_evidence(harness, tasks, monkeypatch, pages):
    def unavailable(*args, **kwargs):
        raise RuntimeError("Claude process is unavailable test-bearer")

    monkeypatch.setattr(tasks, "run_session_command", unavailable)
    original = harness.probe.EVIDENCE
    report = {"session": {"transcript": str(harness.root / "parent.jsonl")}}
    monkeypatch.setattr(
        harness.probe,
        "ui",
        lambda *args: json.dumps([["AXWebArea", page, "", "", "", "1", "0"] for page in pages]),
    )
    tasks.capture_task_page(harness.probe, report)
    (original / "response-ui.json").write_text(json.dumps([["AXWebArea", "New task - Claude"]]))
    ambiguous = len([p for p in pages if p != "New task - Claude"]) != 1
    with pytest.raises(
        RuntimeError, match="Could not identify" if ambiguous else "Claude process is unavailable"
    ):
        tasks.run_session_toggles(harness.probe, {"routerLogDirectory": str(harness.root)}, report)
    assert harness.probe.EVIDENCE == original
    if ambiguous:
        assert report["togglePhases"] == []
        return
    phase = json.loads((original / "session-off/result.json").read_text())
    assert not phase["passed"] and not phase["nativeCommandVerified"]
    assert phase["error"] == "Claude process is unavailable [REDACTED]"


def test_wait_diagnostics_keep_clean_embedded_json_unchanged(harness):
    clean = '[["AXTextArea","Write your prompt to Claude"]]'
    assert harness.probe.redact_json_value({"ui": clean, "count": "3"}) == {
        "ui": clean,
        "count": "3",
    }


def test_wait_diagnostics_redact_ui_and_console(harness, capsys):
    snapshot = json.dumps(
        [["AXTextArea", "Authorization: Bearer\nfake-value", "Bearer quoted-value", "test-bearer"]]
    )
    harness.probe.record_wait("prompt editor", 0, snapshot)
    state = (harness.probe.EVIDENCE / "wait-state.json").read_text()
    console = capsys.readouterr().out
    for value in ("fake-value", "quoted-value", "test-bearer"):
        assert value not in state + console
    observation = json.loads(json.loads(state)["lastObservation"])
    assert observation[0][1:] == [
        "Authorization: Bearer [REDACTED]",
        "Bearer [REDACTED]",
        "[REDACTED]",
    ]
    assert json.loads(console.removeprefix("Cowork wait: "))["lastObservation"]
    harness.probe.save("last-ui.json", snapshot)
    saved_snapshot = (harness.probe.EVIDENCE / "last-ui.json").read_text()
    assert json.loads(saved_snapshot) == observation
    assert "fake-value" not in saved_snapshot and "quoted-value" not in saved_snapshot


def test_unreadable_desktop_log_does_not_fail_successful_toggles(harness, tasks, monkeypatch):
    (harness.probe.EVIDENCE / "response-ui.json").write_text(
        json.dumps([["AXWebArea", "Invoice - Claude"]])
    )
    logs = harness.root / "Library/Logs/Claude-3p"
    logs.mkdir(parents=True)
    unreadable = logs / "a.log"
    unreadable.write_text("unreadable")
    (logs / "b.log").write_text("available")
    read_bytes = Path.read_bytes

    def read_log(path):
        if path == unreadable:
            raise PermissionError("unreadable log")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read_log)
    monkeypatch.setattr(tasks, "run_session_command", lambda *args, **kwargs: None)
    followups = []

    def run_task(desktop, task, report):
        followups.append(task)
        report.update(passed=True)

    monkeypatch.setattr(tasks, "run_task", run_task)
    transcript = harness.root / "parent.jsonl"
    transcript.write_text(json.dumps({"uuid": "checkpoint"}) + "\n")
    task = {
        "capability": "routing",
        "startedAfter": "2020-01-01T00:00:00+00:00",
        "prompt": "Ask a child to say hello",
        "routerLogDirectory": str(harness.root),
    }
    report = {
        "taskPage": "Invoice - Claude",
        "session": {
            "transcript": str(transcript),
            "routingDecisions": [{"decision_id": "abcdefgh", "selected_model": "system.ai.model"}],
        },
    }
    tasks.run_session_toggles(harness.probe, task, report)
    assert all(phase["passed"] for phase in report["togglePhases"])
    assert [phase["routingEnabled"] for phase in followups] == [False, True]
    assert all(not {"expected", "expectedFile", "folder"} & phase.keys() for phase in followups)
    assert (
        harness.probe.EVIDENCE / "session-off/desktop-log-Library-Logs-Claude-3p-b.log"
    ).read_text() == "available"


def test_routing_capture_retains_matching_parent_child_and_decision(harness, tasks):
    parent = tasks.session_root() / "org/account/projects/session/current.jsonl"
    child = parent.parent / "current/subagents/agent-child.jsonl"
    unrelated = parent.parent / "other/subagents/agent-other.jsonl"
    history = harness.root / ".ucode/smart-router/sessions/cowork-current.jsonl"
    for path, text in (
        (parent, '"Delegate the file read"\n'),
        (child, '{"agentId":"child"}\n'),
        (history, '{"type":"decision"}\n'),
        (unrelated, '"unrelated"\n'),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    task = {
        "capability": "routing",
        "prompt": "Delegate the file read",
        "startedAfter": "2020-01-01T00:00:00+00:00",
        "routerLogDirectory": str(history.parent),
    }
    tasks.capture_sessions(harness.probe, task)
    files = list(harness.probe.EVIDENCE.iterdir())
    timing = harness.probe.EVIDENCE / "phase-timing.jsonl"
    events = [json.loads(line) for line in timing.read_text().splitlines()]
    assert [event["boundary"] for event in events] == ["start", "finish"]
    assert all(event["phase"] == "capture" for event in events)
    assert {path.read_text() for path in files if path != timing} == {
        parent.read_text(),
        child.read_text(),
        history.read_text(),
    }


@pytest.mark.parametrize(
    "recent, click_error, read_timeout",
    [
        (None, False, False),
        ("other", False, False),
        ("matching", False, False),
        ("matching", True, False),
        ("matching", False, True),
    ],
)
def test_folder_selection_handles_recent_menu_before_native_picker(
    harness, tasks, monkeypatch, recent, click_error, read_timeout
):
    labels = ["Project or folder"]
    folder = str(harness.root / "Documents/CoworkProbe")
    state = {"timeout": False, "allows": 0, "now": 0.0}

    def snapshot():
        rows = [["AXStaticText", label, "", "", "", "1", "0"] for label in labels]
        if "CoworkProbe selected" in labels:
            rows.append(["AXPopUpButton", "CoworkProbe", "", "", "", "1", "0"])
            rows.append(["AXTextArea", "", "Write your prompt to Claude", "", "", "1", "0"])
        return json.dumps(rows)

    def wait_for(expected, **kwargs):
        if read_timeout:
            return harness.probe.wait_for(expected, **kwargs)
        kwargs.pop("timeout", None)
        assert matches_labels(snapshot(), expected, **kwargs)
        return snapshot()

    def ui(operation, label=None, **kwargs):
        if operation == "snapshot":
            if read_timeout and not state["timeout"]:
                state["timeout"] = True
                state["now"] += 3
                raise subprocess.TimeoutExpired("snapshot", 3)
            return snapshot()
        if operation == "pid":
            return "123"
        assert operation == "click" and label in labels
        if label == "Allow":
            state["allows"] += 1
        menu = ["Add folder", folder if recent == "matching" else "/Users/runner/Other"]
        labels[:] = {
            "Project or folder": menu if recent else ["Add folders to this session"],
            "Select Folder": ["Allow Claude to access “CoworkProbe”?", "Allow"],
            "Allow": ["CoworkProbe selected"],
        }[label]

    # Native pointer/keyboard input is external; folder-selection control flow stays real.
    def native_input(args, **kwargs):
        if Path(args[0]).name == "desktop-pointer":
            target = folder if recent == "matching" else "Add folder"
            assert args[1:] == ["click", "123", "AXStaticText", target, "15"]
            if click_error:
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="Click failed")
            labels[:] = (
                ["Allow Claude to access “CoworkProbe”?", "Allow"]
                if recent == "matching"
                else ["Add folders to this session"]
            )
        else:
            assert args[0] == "/usr/bin/osascript"
            action, value = args[-2:]
            if action == "go-to-folder":
                labels[:] = ["Go to the folder:"]
            elif action == "path":
                assert value == folder
                labels[:] = [folder, "Go to:"]
            elif action == "return":
                labels[:] = ["Select Folder"]
            else:
                pytest.fail(f"Unexpected native keyboard action: {action}")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=native_input))
    if read_timeout:
        monkeypatch.setattr(harness.probe, "ui", ui)
        monkeypatch.setattr(harness.probe, "ui_deadline", 10, raising=False)
        monkeypatch.setattr(
            harness.probe,
            "time",
            SimpleNamespace(
                monotonic=lambda: state["now"],
                sleep=lambda seconds: state.__setitem__("now", state["now"] + seconds),
            ),
        )
    desktop = SimpleNamespace(TEMP=harness.root, ui=ui, wait_for=wait_for, save=harness.probe.save)
    if click_error:
        with pytest.raises(RuntimeError, match="click failed"):
            tasks.select_folder(desktop, {"folder": folder})
        assert not (harness.probe.EVIDENCE / "folder-selected.json").exists()
        return
    tasks.select_folder(desktop, {"folder": folder})
    assert state["allows"] == 1
    if read_timeout:
        assert state["timeout"] and state["now"] < 10 and harness.probe.ui_deadline == 10
    assert matches_labels(
        (harness.probe.EVIDENCE / "folder-selected.json").read_text(), "CoworkProbe selected"
    )


def test_mcp_task_restricts_native_search_only_while_desktop_runs(harness, tasks, monkeypatch):
    private = harness.root / "private"
    private.mkdir(mode=0o700)
    evidence = harness.probe.EVIDENCE
    (evidence / "configuration.json").write_text(json.dumps({"label": harness.probe.MODEL}))
    profile = (
        harness.root / "Library/Application Support/Claude-3p/configLibrary/"
        "5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6.json"
    )
    profile.parent.mkdir(parents=True)
    original = b'{"disabledBuiltinTools":["Read(secret/**)"],"managedMcpServers":[{"name":"web_search","args":["mcp-proxy"]}]}\n'
    profile.write_bytes(original)
    observed = []

    def prepare(*_):
        connector = json.loads(profile.read_text())["managedMcpServers"][0]
        assert connector["env"]["UCODE_RELAYED_PROXY_DIAGNOSTICS"] == "1"
        return {"capability": "mcp"}

    monkeypatch.setattr(tasks, "prepare_task", prepare)
    monkeypatch.setattr(tasks, "capture_sessions", lambda *_: None)

    def native_run(args, **kwargs):
        if len(args) > 1 and str(args[1]).endswith("desktop-policy.py"):
            return subprocess.run(args, **kwargs)
        raise OSError("Accessibility unavailable")

    def launch_native(*args, **kwargs):
        observed.append(json.loads(profile.read_text())["disabledBuiltinTools"])
        return SimpleNamespace(
            terminate=lambda: observed.append(
                json.loads(profile.read_text())["disabledBuiltinTools"]
            ),
            wait=lambda **kwargs: 0,
            poll=lambda: 0,
        )

    monkeypatch.setattr(
        harness.probe, "process", SimpleNamespace(run=native_run, popen=launch_native)
    )
    monkeypatch.setitem(sys.modules, "tasks", tasks)
    monkeypatch.setitem(sys.modules, harness.probe.__name__, harness.probe)
    monkeypatch.setattr(
        harness.probe,
        "sys",
        SimpleNamespace(platform="darwin", modules=sys.modules, executable=sys.executable),
    )
    if os.name == "nt":
        monkeypatch.setattr(
            harness.probe,
            "signal",
            SimpleNamespace(
                SIGTERM=signal.SIGTERM,
                SIGALRM=999,
                SIG_IGN=signal.SIG_IGN,
                signal=lambda *_: None,
                alarm=lambda *_: None,
            ),
        )
    assert harness.probe.main(private, "mcp") == 1
    assert observed == [["Read(secret/**)", "WebSearch"]] * 2
    assert profile.read_bytes() == original


@pytest.mark.skipif(os.name != "posix", reason="macOS probe uses POSIX signals and permissions")
@pytest.mark.parametrize("capture_failure", [False, True])
def test_task_diagnostics_preserve_report_and_independent_errors(
    harness, tasks, monkeypatch, capture_failure
):
    private = harness.root / "private"
    private.mkdir(mode=0o700)
    evidence = harness.probe.EVIDENCE
    (evidence / "configuration.json").write_text(json.dumps({"label": harness.probe.MODEL}))
    task = None
    transcript = tasks.session_root() / "org/account/projects/session/current.jsonl"
    transcript.parent.mkdir(parents=True)
    if capture_failure:
        (evidence / "file/native-session-0.jsonl").mkdir(parents=True)

    def native_ui(args, **kwargs):
        if Path(args[0]).name == "desktop-ui":
            raise OSError("Accessibility unavailable test-bearer")
        return subprocess.CompletedProcess(args, 0)

    def launch_native(*args, **kwargs):
        nonlocal task
        task = json.loads((evidence / "file/task.json").read_text())
        transcript.write_bytes(task["prompt"].encode("utf-8") + b" test-bearer \xff")
        modified = transcript.stat().st_mtime + 60
        os.utime(transcript, (modified, modified))
        return SimpleNamespace(terminate=lambda: None, wait=lambda **kwargs: 0, poll=lambda: 0)

    # Native app and Accessibility require macOS; task setup and diagnostic capture stay real.
    monkeypatch.setattr(
        harness.probe, "process", SimpleNamespace(run=native_ui, popen=launch_native)
    )
    monkeypatch.setitem(sys.modules, "tasks", tasks)
    monkeypatch.setitem(sys.modules, harness.probe.__name__, harness.probe)
    monkeypatch.setattr(
        harness.probe, "sys", SimpleNamespace(platform="darwin", modules=sys.modules)
    )
    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGALRM)}
    assert harness.probe.main(private, "file") == 1
    report = json.loads((evidence / "file/result.json").read_text())
    assert report["passed"] is False
    assert report["responseAsserted"] is False
    assert report["error"] == "Accessibility unavailable [REDACTED]"
    assert report["captureError"] == "Accessibility unavailable [REDACTED]"
    if capture_failure:
        assert "native-session-0.jsonl" in report["sessionCaptureError"]
    else:
        assert "sessionCaptureError" not in report
        assert (evidence / "file/native-session-0.jsonl").read_text() == (
            task["prompt"] + " [REDACTED] \ufffd"
        )
    assert harness.probe.EVIDENCE == evidence
    assert {sig: signal.getsignal(sig) for sig in handlers} == handlers
    assert signal.alarm(0) == 0


def test_macos_file_fixture_keeps_answer_out_of_prompt(tasks, tmp_path):
    task = tasks.prepare_task("file", SimpleNamespace(TEMP=tmp_path))
    assert Path(task["expectedFile"]).read_text() == task["expected"]
    assert task["expected"] not in task["prompt"]
    assert Path(task["expectedFile"]).parent == Path(task["folder"])


@pytest.mark.parametrize("listing", ["id", "pluginId", "name"])
@pytest.mark.parametrize("failure", [None, "exit", "outcome", "disabled"])
def test_macos_skill_install_checks_native_result(tasks, tmp_path, monkeypatch, listing, failure):
    account = tasks.session_root() / "org/account"
    account.mkdir(parents=True)
    (account / "cowork_account_settings.json").write_text("{}")
    logs = {}
    plugin = {"enabled": failure != "disabled", "installPath": str(tmp_path / "installed")}
    if listing == "name":
        plugin.update(name="cowork-probe", marketplace="cowork-probe-marketplace")
    else:
        plugin[listing] = tasks.PLUGIN_ID

    def native_plugin(args, **kwargs):
        assert kwargs["env"]["CLAUDE_CONFIG_DIR"] == str(account)
        result = {"outcome": "failed" if failure == "outcome" else "ok"}
        if args[1:3] == ["plugin", "list"]:
            result = {"data": {"plugins": [plugin]}}
        return subprocess.CompletedProcess(
            args,
            1 if failure == "exit" else 0,
            stdout=json.dumps(result) if kwargs.get("text") else json.dumps(result).encode(),
            stderr="diagnostic outside JSON" if kwargs.get("text") else b"diagnostic outside JSON",
        )

    # Native plugin installation is unavailable on Linux; fixture creation and validation stay real.
    monkeypatch.setattr(tasks.shutil, "which", lambda _: "/installed/claude")
    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=native_plugin))
    desktop = SimpleNamespace(TEMP=tmp_path, save=logs.__setitem__)
    if failure:
        with pytest.raises(RuntimeError):
            tasks.prepare_task("skill", desktop)
        return
    task = tasks.prepare_task("skill", desktop)
    source = tmp_path / "cowork-probe-marketplace/plugins/cowork-probe/skills/probe-summary"
    assert (source / "references/facts.txt").read_text() == task["expected"]
    assert task["expected"] not in task["prompt"]
    assert task["expected"] not in (source / "SKILL.md").read_text()
    assert task["expectedFile"] == str(
        tmp_path / "installed/skills/probe-summary/references/facts.txt"
    )
    assert "diagnostic outside JSON" in logs["skill-install-3.txt"]


@pytest.mark.parametrize(
    "copies, matches_source, found",
    [(0, True, False), (1, True, True), (1, False, False), (2, True, None), (2, False, False)],
)
def test_macos_skill_runtime_copy_must_match_installed_fixture(
    tasks, tmp_path, copies, matches_source, found
):
    source = tmp_path / "installed/skills/probe-summary/references/facts.txt"
    source.parent.mkdir(parents=True)
    source.write_text("unique-fixture-value")
    (source.parents[1] / "SKILL.md").write_text("Read references/facts.txt")
    runtime = tmp_path / "claude-hostloop-plugins"
    for index in range(copies):
        path = runtime / f"copy-{index}/1.0.0/skills/probe-summary/references/facts.txt"
        path.parent.mkdir(parents=True)
        path.write_bytes(source.read_bytes())
        (path.parents[1] / "SKILL.md").write_text(
            "Read references/facts.txt" if matches_source else "Different skill"
        )
    task = {"capability": "skill", "expectedFile": str(source)}
    if found is None:
        with pytest.raises(RuntimeError, match="Ambiguous"):
            tasks.runtime_task(task, runtime)
        return
    result = tasks.runtime_task(task, runtime)
    expected = runtime / "copy-0/1.0.0/skills/probe-summary/references/facts.txt"
    assert result == ({**task, "expectedFile": str(expected)} if found else None)


def test_macos_skill_runtime_copy_waits_for_partial_copy(tasks, tmp_path):
    source = tmp_path / "installed/skills/probe-summary/references/facts.txt"
    source.parent.mkdir(parents=True)
    source.write_text("unique-fixture-value")
    (source.parents[1] / "SKILL.md").write_text("Read references/facts.txt")
    runtime = tmp_path / "claude-hostloop-plugins"
    copy = runtime / "copy/1.0.0/skills/probe-summary/references/facts.txt"
    copy.parent.mkdir(parents=True)
    copy.write_bytes(source.read_bytes())
    task = {"capability": "skill", "expectedFile": str(source)}
    assert tasks.runtime_task(task, runtime) is None
    (copy.parents[1] / "SKILL.md").write_text("Read references/facts.txt")
    assert tasks.runtime_task(task, runtime)["expectedFile"] == str(copy)


def _mcp_profile(tmp_path, servers):
    library = tmp_path / "Library/Application Support/Claude-3p/configLibrary"
    library.mkdir(parents=True)
    (library / "5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6.json").write_text(
        json.dumps({"managedMcpServers": servers})
    )


WEB_SEARCH_PROXY = {
    "name": "web_search",
    "transport": "stdio",
    "args": [
        "mcp-proxy",
        "--url",
        "https://workspace.example/ai-gateway/mcp-services/system.ai.web_search",
    ],
}


@pytest.mark.parametrize(
    ("servers", "error"),
    [
        ([WEB_SEARCH_PROXY], None),
        ([], "missing the web_search connector"),
        ([WEB_SEARCH_PROXY, WEB_SEARCH_PROXY], "missing the web_search connector"),
        ([{**WEB_SEARCH_PROXY, "transport": "http"}], "does not proxy"),
        (
            [{**WEB_SEARCH_PROXY, "args": ["mcp-proxy", "--url", "https://other.example/x"]}],
            "does not proxy",
        ),
        ([{**WEB_SEARCH_PROXY, "args": ["mcp-proxy"]}], "does not proxy"),
    ],
)
def test_macos_mcp_task_requires_the_configured_web_search_connector(
    tasks, tmp_path, monkeypatch, servers, error
):
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://workspace.example/")
    _mcp_profile(tmp_path, servers)
    saved = {}

    def connect_check(args, **kwargs):
        assert Path(args[1]).name == "mcp-connect-check.py"
        return subprocess.CompletedProcess(args, 0, stdout='{"fullEnvironment": {}}', stderr="")

    # The connector check starts a live proxy; its result is diagnostic only.
    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=connect_check))
    desktop = SimpleNamespace(save=saved.__setitem__)
    if error:
        with pytest.raises(RuntimeError, match=error):
            tasks.prepare_task("mcp", desktop)
        return
    task = tasks.prepare_task("mcp", desktop)
    assert saved["mcp-connect.json"] == '{"fullEnvironment": {}}'
    assert (task["mcpServer"], task["mcpTool"]) == ("web_search", "web_search")
    assert task["prompt"].split(". ", 1)[1] == tasks.FIXTURE["prompts"]["mcp"]


@pytest.mark.parametrize("enabled", [True, False])
def test_macos_configure_selects_the_mcp_service_only_when_enabled(monkeypatch, enabled):
    if enabled:
        monkeypatch.setenv("UG_COWORK_MCP", "true")
    else:
        monkeypatch.delenv("UG_COWORK_MCP", raising=False)
    spec = importlib.util.spec_from_file_location("macos_cowork_probe_mcp", SCRIPTS / "probe.py")
    probe = importlib.util.module_from_spec(spec)
    monkeypatch.syspath_prepend(str(SCRIPTS))
    monkeypatch.setenv("RUNNER_TEMP", "/tmp")
    spec.loader.exec_module(probe)
    assert probe.MCP_SERVICE == ("system.ai.web_search" if enabled else "")


@pytest.mark.parametrize("label", [None, "Allow once", "Always allow"])
def test_macos_mcp_task_approves_a_connector_prompt(tasks, label, monkeypatch):
    rows = [["AXButton", label, "", "", "", "1", "0"]] if label else []
    clicks, report = [], {}

    def ui(*args, **kwargs):
        if args[0] == "snapshot":
            return json.dumps(rows)
        clicks.append(args[1])
        return "clicked"

    tasks.approve_tool_permission(SimpleNamespace(ui=ui), report)
    assert clicks == ([label] if label else [])
    assert report.get("toolPermission") == label


def test_macos_mcp_task_retries_when_the_prompt_closes_before_the_click(tasks):
    def ui(*args, **kwargs):
        if args[0] == "snapshot":
            return json.dumps([["AXButton", "Allow once", "", "", "", "1", "0"]])
        raise RuntimeError("no such control")

    report = {}
    tasks.approve_tool_permission(SimpleNamespace(ui=ui), report)
    assert "toolPermission" not in report


def test_macos_mcp_task_saves_recent_desktop_logs(tasks, tmp_path):
    logs = tmp_path / "Library/Logs/Claude-3p"
    logs.mkdir(parents=True)
    (logs / "mcp-server-web_search.log").write_text("x" * 10 + "connector started")
    old = logs / "main.log"
    old.write_text("stale")
    os.utime(old, (0, 0))
    proxy = tmp_path / ".ucode/mcp-proxy/session"
    proxy.mkdir(parents=True)
    (proxy / "backend.log").write_text("backend error")
    (proxy / "transport.log").write_text("current trace")
    (proxy / "transport.log.1").write_text("previous trace")
    (proxy / "transport.log.2").write_text("unrelated trace")
    saved = {}
    tasks.capture_desktop_logs(SimpleNamespace(save=saved.__setitem__), started=1)
    assert saved == {
        "desktop-log-Library-Logs-Claude-3p-mcp-server-web_search.log": "x" * 10
        + "connector started",
        "desktop-log-.ucode-mcp-proxy-session-backend.log": "backend error",
        "desktop-log-.ucode-mcp-proxy-session-transport.log": "current trace",
        "desktop-log-.ucode-mcp-proxy-session-transport.log.1": "previous trace",
    }


def test_macos_desktop_log_save_failure_is_not_swallowed(tasks, tmp_path):
    logs = tmp_path / "Library/Logs/Claude-3p"
    logs.mkdir(parents=True)
    (logs / "main.log").write_text("recent")

    def save(name, text):
        raise OSError("No space left on device")

    with pytest.raises(OSError, match="No space left"):
        tasks.capture_desktop_logs(SimpleNamespace(save=save), started=1)


@pytest.mark.parametrize("source", ["bearer", "bearer_command"])
def test_desktop_pat_is_minted_with_the_jobs_bearer_or_bearer_command(
    monkeypatch, tmp_path, source
):
    pat_script = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://workspace.example/")
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
    if source == "bearer":
        monkeypatch.setenv("DATABRICKS_BEARER", "job-bearer")
    else:
        # The staging lane has no static bearer, only a command that mints one per call.
        mint = tmp_path / "mint.py"
        mint.write_text("print('job-bearer')\n")
        monkeypatch.setenv("DATABRICKS_BEARER_COMMAND", f'"{sys.executable}" "{mint}"')
    sent = []

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(request, timeout):
        sent.append((request.full_url, request.get_header("Authorization")))
        return Response(b'{"token_value": "dapi-new", "token_info": {"token_id": "token-1"}}')

    # The Tokens API needs a live workspace; the bearer lookup stays real.
    monkeypatch.setattr(pat_script["urllib"].request, "urlopen", urlopen)
    pat_script["create"](tmp_path / "databrickscfg", "desktop-ci", tmp_path / "pat-id")
    assert sent == [("https://workspace.example/api/2.0/token/create", "Bearer job-bearer")]


def test_desktop_pat_profile_is_minted_on_disk_and_revoked(monkeypatch, tmp_path):
    pat_script = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://workspace.example/")
    monkeypatch.setenv("DATABRICKS_BEARER", "issuer-bearer")
    calls = []

    def workspace_api(path, payload, **kwargs):
        calls.append((path, payload))
        if path.endswith("/create"):
            return {"token_value": "dapi-new", "token_info": {"token_id": "token-1"}}
        return {}

    # The Tokens API needs a live workspace; profile and state handling stay real.
    monkeypatch.setitem(pat_script["create"].__globals__, "call", workspace_api)
    config, state = tmp_path / "databrickscfg", tmp_path / "pat-id"
    pat_script["create"](config, "desktop-ci", state)
    assert config.read_text() == (
        "[desktop-ci]\nhost = https://workspace.example\nauth_type = pat\ntoken = dapi-new\n"
    )
    if os.name == "posix":
        assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert state.read_text() == "token-1"
    assert "token-1" not in config.read_text()
    pat_script["revoke"](state)
    pat_script["revoke"](state)
    assert calls == [
        ("/api/2.0/token/create", {"lifetime_seconds": 7200, "comment": "ug-ci-cowork-desktop"}),
        ("/api/2.0/token/delete", {"token_id": "token-1"}),
    ]
    assert not state.exists()


def test_desktop_pat_revoke_retries_a_dropped_connection(monkeypatch, tmp_path):
    pat_script = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    calls = []

    def workspace_api(path, payload, **kwargs):
        calls.append((path, payload))
        if len(calls) == 1:
            raise pat_script["urllib"].error.URLError(ssl.SSLEOFError("EOF"))
        return {}

    # The Tokens API needs a live workspace; retry and state handling stay real.
    monkeypatch.setitem(pat_script["revoke"].__globals__, "call", workspace_api)
    monkeypatch.setattr(pat_script["time"], "sleep", lambda seconds: None)
    state = tmp_path / "pat-id"
    state.write_text("token-1")
    pat_script["revoke"](state)
    assert calls == [("/api/2.0/token/delete", {"token_id": "token-1"})] * 2
    assert not state.exists()


@pytest.mark.parametrize("status", [401, 403])
def test_desktop_pat_revoke_does_not_retry_an_api_rejection(monkeypatch, tmp_path, status):
    pat_script = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    error = pat_script["urllib"].error
    calls = []

    def workspace_api(path, payload, **kwargs):
        calls.append(path)
        raise error.HTTPError(path, status, "secret", {}, None)

    monkeypatch.setitem(pat_script["revoke"].__globals__, "call", workspace_api)
    state = tmp_path / "pat-id"
    state.write_text("token-1")
    with pytest.raises(RuntimeError) as failure:
        pat_script["revoke"](state)
    assert calls == ["/api/2.0/token/delete"]
    assert state.read_text() == "token-1"
    assert f"HTTP {status}" in str(failure.value) and "1 attempt(s)" in str(failure.value)
    assert "secret" not in str(failure.value)


@pytest.mark.parametrize(
    ("code", "body"),
    [
        (
            code,
            b'{"error_code":"RESOURCE_DOES_NOT_EXIST",'
            b'"message":"No valid token with ID token-1 found."}',
        )
        for code in (400, 404)
    ],
)
@pytest.mark.parametrize("truncated", [False, True])
def test_desktop_pat_revoke_retry_accepts_a_token_already_deleted(
    monkeypatch, tmp_path, code, body, truncated
):
    pat_script = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    error = pat_script["urllib"].error
    calls = []
    responses = []
    state = tmp_path / "pat-id"

    class TruncatedBody(io.BytesIO):
        def read(self, size=-1):
            raise pat_script["http"].client.IncompleteRead(b"partial-secret")

    def workspace_api(path, payload, **kwargs):
        calls.append(path)
        assert state.exists()
        if len(calls) == 1:
            raise error.URLError(ssl.SSLEOFError("EOF"))
        if truncated and len(calls) == 2:
            response = TruncatedBody()
        else:
            if truncated:
                assert responses[0].closed
            response = io.BytesIO(body)
        responses.append(response)
        raise error.HTTPError(path, code, "Not found", {}, response)

    monkeypatch.setitem(pat_script["revoke"].__globals__, "call", workspace_api)
    monkeypatch.setattr(pat_script["time"], "sleep", lambda seconds: None)
    state.write_text("token-1")
    pat_script["revoke"](state)
    assert calls == ["/api/2.0/token/delete"] * (3 if truncated else 2)
    assert all(response.closed for response in responses)
    assert not state.exists()


def test_desktop_pat_first_revoke_reports_a_missing_token(monkeypatch, tmp_path):
    pat_script = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    error = pat_script["urllib"].error

    def workspace_api(path, payload, **kwargs):
        raise error.HTTPError(path, 404, "Not found", {}, io.BytesIO(b"{}"))

    monkeypatch.setitem(pat_script["revoke"].__globals__, "call", workspace_api)
    state = tmp_path / "pat-id"
    state.write_text("token-1")
    with pytest.raises(RuntimeError, match=r"HTTPError \(HTTP 404\)"):
        pat_script["revoke"](state)
    assert state.exists()


def test_bearer_token_retries_a_dropped_connection(monkeypatch, capsys):
    bearer = runpy.run_path(str(SCRIPTS.parent / "bearer-token.py"))
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://workspace.example/")
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "client")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "secret")
    urls = []

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(request, timeout):
        urls.append(request.full_url)
        if len(urls) < 3:
            raise bearer["urllib"].error.URLError(ssl.SSLEOFError("EOF"))
        return Response(b'{"access_token": "fresh-token"}')

    # The OIDC endpoint needs a live workspace; the retry loop stays real.
    monkeypatch.setattr(bearer["urllib"].request, "urlopen", urlopen)
    monkeypatch.setattr(bearer["time"], "sleep", lambda seconds: None)
    bearer["main"]()
    assert urls == ["https://workspace.example/oidc/v1/token"] * 3
    assert capsys.readouterr().out == "fresh-token\n"


def test_connector_readiness_waits_for_new_connection(tmp_path):
    log = tmp_path / "main.log"
    log.write_text("[custom3p-mcp] connected { name: 'web_search' }\n")
    script = SCRIPTS.parent / "connector-readiness.py"
    proc = subprocess.Popen(
        [sys.executable, str(script), str(log), str(log.stat().st_size), "", "3"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        import time

        time.sleep(0.1)
        assert proc.poll() is None
        with log.open("a") as stream:
            stream.write(
                "[custom3p-mcp] connected { name: 'web_search', toolCount: 1, auth: 'stdio' }\n"
            )
        stdout, stderr = proc.communicate(timeout=4)
        assert proc.returncode == 0, stderr
        assert "[custom3p-mcp] connected" in stdout
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()


def test_connector_readiness_expired_deadline_reports_missing_connector(tmp_path):
    log = tmp_path / "main.log"
    log.write_text("still starting\n")
    result = subprocess.run(
        [sys.executable, str(SCRIPTS.parent / "connector-readiness.py"), str(log), "0", "", "0"],
        capture_output=True,
        text=True,
        check=False,
        timeout=3,
    )
    assert result.returncode != 0
    assert "web_search connector did not connect within the task deadline" in result.stderr


def test_connector_readiness_fails_fast_when_the_desktop_log_never_existed(tmp_path):
    log = tmp_path / "main.log"
    result = subprocess.run(
        [sys.executable, str(SCRIPTS.parent / "connector-readiness.py"), str(log), "0", "-", "5"],
        capture_output=True,
        text=True,
        check=False,
        timeout=3,
    )
    assert result.returncode != 0
    assert f"Desktop log not found at {log}" in result.stderr
    assert "cannot observe the web_search connector" in result.stderr


def test_connector_readiness_sentinel_prefix_hash_matches_the_real_hash(tmp_path):
    log = tmp_path / "main.log"
    log.write_text("startup\n")
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS.parent / "connector-readiness.py"),
            str(log),
            str(log.stat().st_size),
            "-",
            "1",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=3,
    )
    assert result.returncode != 0
    assert "web_search connector did not connect within the task deadline" in result.stderr


def test_connector_readiness_reports_proxy_connection_failure(tmp_path):
    log = tmp_path / "main.log"
    log.write_text(
        "[custom3p-mcp] connect failed — parked for retry { name: 'web_search', error: 'Connection closed' }\n"
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPTS.parent / "connector-readiness.py"), str(log), "0", "", "2"],
        capture_output=True,
        text=True,
        check=False,
        timeout=3,
    )
    assert result.returncode != 0
    assert "connect failed" in result.stderr and "Connection closed" in result.stderr


def test_connector_readiness_survives_a_parked_failure_until_the_lazy_retry(tmp_path):
    # A passing run parked the first connect and still reached the session with the
    # connector attached, so a parked failure must not end the wait early.
    log = tmp_path / "main.log"
    log.write_text(
        "[custom3p-mcp] connect failed — parked for retry { name: 'web_search', error: 'Connection closed' }\n"
    )
    script = SCRIPTS.parent / "connector-readiness.py"
    proc = subprocess.Popen(
        [sys.executable, str(script), str(log), str(log.stat().st_size), "", "5"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        import time

        time.sleep(0.1)
        assert proc.poll() is None
        with log.open("a") as stream:
            stream.write(
                "[custom3p-mcp] lazy reconnect attempt { server: 'web_search' }\n"
                "[custom3p-mcp] connected { name: 'web_search', toolCount: 1, auth: 'stdio' }\n"
            )
        stdout, stderr = proc.communicate(timeout=6)
        assert proc.returncode == 0, stderr
        assert "[custom3p-mcp] connected" in stdout
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()


def test_connector_readiness_accepts_replaced_log_longer_than_old_offset(tmp_path):
    import base64
    import hashlib

    log = tmp_path / "main.log"
    old = b"old log\n"
    digest = base64.b64encode(hashlib.sha256(old).digest()).decode()
    log.write_text("[custom3p-mcp] connected { name: 'web_search', toolCount: 1 }\n")
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS.parent / "connector-readiness.py"),
            str(log),
            str(len(old)),
            digest,
            "2",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=3,
    )
    assert result.returncode == 0, result.stderr
    assert "[custom3p-mcp] connected" in result.stdout


@pytest.mark.parametrize(
    "label, visible",
    [
        ("Read invoice · claude-haiku-5-5", True),
        ("Read invoice · system.ai.claude-haiku-5-5", True),
        ("Smart Router · Selected: system.ai.claude-haiku-5-5 · Reason: A clear target", True),
        ("Read invoice · claude-sonnet-5-5", False),
        ("Read invoice · claude-haiku-5-50", False),
        ("Read invoice · claude-haiku-5-5-other", False),
        ("claude-haiku-5-5", False),
        (None, False),
    ],
)
def test_native_routing_display_matches_selected_model(tasks, tmp_path, label, visible):
    decision = {
        "tool_use_id": "child-one",
        "selected_model": "system.ai.claude-haiku-5-5",
        "rationale": "This task has a clear target and limited scope.",
    }
    rows = [] if label is None else [["AXButton", label, "", "", "", "1", "0"]]
    (tmp_path / "response-ui.json").write_text(json.dumps(rows))
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "message": {
                    "content": [
                        {"id": "child-one", "name": "Agent", "input": {"description": label}}
                    ]
                }
            }
        )
        + "\n"
    )
    desktop = SimpleNamespace(EVIDENCE=tmp_path)
    result = {"routingDecisions": [decision], "transcript": str(transcript)}
    if visible:
        tasks.assert_routing_display(desktop, result)
    else:
        with pytest.raises(RuntimeError, match="child-one"):
            tasks.assert_routing_display(desktop, result, timeout=0)


@pytest.mark.parametrize(
    "cards,late_cards,visible",
    [
        (0, None, False),
        (1, None, False),
        (2, None, True),
        (0, 2, True),
        (1, 2, True),
        (0, 1, False),
    ],
)
def test_routing_display_requires_a_card_for_each_child(
    tasks, tmp_path, monkeypatch, cards, late_cards, visible
):
    model = "system.ai.claude-haiku-5-5"
    label = "Read invoice · Team Haiku"
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "message": {
                    "content": [
                        {"id": tool, "name": "Agent", "input": {"description": label}}
                        for tool in ("child-one", "child-two")
                    ]
                }
            }
        )
        + "\n"
    )
    snapshot = [["AXButton", label, "", "", "", "1", "0"]] * cards
    snapshot.append(["AXStaticText", label, "", "", "", "1", "0"])
    for filename in ("response-ui.json", "agent-activity-ui.json"):
        (tmp_path / filename).write_text(json.dumps(snapshot))
    result = {
        "transcript": str(transcript),
        "routingDecisions": [
            {"tool_use_id": tool, "selected_model": model, "display_model": "Team Haiku"}
            for tool in ("child-one", "child-two")
        ],
    }
    now = 0

    def advance(seconds):
        nonlocal now
        now += seconds

    def native_ui(*args, **kwargs):
        if now < 1:
            raise subprocess.TimeoutExpired("native snapshot", 1)
        rows = snapshot if now < 2 else [["AXButton", label, "", "", "", "1", "0"]] * late_cards
        return json.dumps(rows)

    # Only macOS Accessibility and elapsed time are controlled; real card counts stay required.
    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    desktop = SimpleNamespace(
        EVIDENCE=tmp_path,
        ui=native_ui,
        save=lambda name, text: (tmp_path / name).write_text(text),
    )
    timeout = 3 if late_cards is not None else 0
    if visible:
        tasks.assert_routing_display(desktop, result, timeout=timeout)
        if late_cards is not None:
            captured = json.loads((tmp_path / "agent-display-ui.json").read_text())
            assert sum(row[0] == "AXButton" for row in captured) == late_cards
    else:
        with pytest.raises(RuntimeError, match="child-one"):
            tasks.assert_routing_display(desktop, result, timeout=timeout)


def test_bearer_deadline_bounds_attempt_timeouts_and_backoff(monkeypatch, capsys):
    bearer = runpy.run_path(str(SCRIPTS.parent / "bearer-token.py"))
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://workspace.example")
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "client")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "sensitive")
    now = [0.0]
    timeouts = []

    def monotonic():
        return now[0]

    def sleep(seconds):
        now[0] += seconds

    def timeout(request, timeout):
        timeouts.append(timeout)
        now[0] += timeout
        raise TimeoutError("sensitive token-value")

    # The fake clock and network exercise the real retry policy without wall-clock delays.
    monkeypatch.setitem(
        bearer["main"].__globals__, "time", SimpleNamespace(monotonic=monotonic, sleep=sleep)
    )
    monkeypatch.setattr(bearer["urllib"].request, "urlopen", timeout)
    assert bearer["main"]() == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "3 attempt(s)" in output.err and "TimeoutError" in output.err
    assert "sensitive" not in output.err and "token-value" not in output.err
    assert len(timeouts) == 3 and timeouts[-1] < timeouts[0]
    assert now[0] <= 12 < 15


@pytest.mark.parametrize("status", [401, 403])
def test_bearer_auth_rejection_is_not_retried(monkeypatch, capsys, status):
    bearer = runpy.run_path(str(SCRIPTS.parent / "bearer-token.py"))
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://workspace.example")
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "client")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "secret")
    calls = []

    def denied(request, timeout):
        calls.append(request.full_url)
        raise bearer["urllib"].error.HTTPError(request.full_url, status, "secret", {}, None)

    monkeypatch.setattr(bearer["urllib"].request, "urlopen", denied)
    assert bearer["main"]() == 1
    output = capsys.readouterr()
    assert len(calls) == 1 and output.out == ""
    assert f"HTTP {status}" in output.err and "1 attempt(s)" in output.err
    assert "secret" not in output.err


def test_bearer_retries_503_then_succeeds(monkeypatch, capsys):
    bearer = runpy.run_path(str(SCRIPTS.parent / "bearer-token.py"))
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://workspace.example")
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "client")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "secret")
    calls = []

    def response(request, timeout):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise bearer["urllib"].error.HTTPError(request.full_url, 503, "secret", {}, None)
        return io.BytesIO(b'{"access_token":"fresh-token"}')

    monkeypatch.setattr(bearer["urllib"].request, "urlopen", response)
    monkeypatch.setattr(bearer["time"], "sleep", lambda _: None)
    bearer["main"]()
    output = capsys.readouterr()
    assert len(calls) == 2 and output.out == "fresh-token\n" and not output.err


@pytest.mark.parametrize("resolver_error", ["EAI_NONAME", "EAI_AGAIN"])
@pytest.mark.parametrize("failures", [1, 3])
def test_desktop_pat_create_retries_only_dns_before_writing_state(
    monkeypatch, tmp_path, resolver_error, failures
):
    pat = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    calls, waits = [], []
    config, state = tmp_path / "config", tmp_path / "state"
    failure = pat["urllib"].error.URLError(
        socket.gaierror(getattr(socket, resolver_error), "lookup failed")
    )

    def request(path, payload, **kwargs):
        calls.append(path)
        assert not config.exists() and not state.exists()
        if len(calls) <= failures:
            raise failure
        return {"token_info": {"token_id": "id"}, "token_value": "test-token"}

    # The workspace API is external; creation retries and credential-file writes stay real.
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://workspace.example")
    monkeypatch.setitem(pat["create"].__globals__, "call", request)
    monkeypatch.setattr(pat["time"], "sleep", waits.append)
    if failures == 3:
        with pytest.raises(pat["urllib"].error.URLError) as raised:
            pat["create"](config, "desktop-ci", state)
        assert raised.value is failure
        assert not config.exists() and not state.exists()
    else:
        pat["create"](config, "desktop-ci", state)
        assert state.read_text() == "id"
        assert "token = test-token" in config.read_text()
    assert len(calls) == min(failures + 1, 3)
    assert waits == ([2] if failures == 1 else [2, 4])


@pytest.mark.parametrize("reason", ["dropped", "timeout", "tls", "http503"])
def test_desktop_pat_create_never_retries_ambiguous_failure(monkeypatch, tmp_path, reason):
    pat = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    calls = []
    failure = {
        "dropped": pat["urllib"].error.URLError("response dropped"),
        "timeout": pat["urllib"].error.URLError(TimeoutError("timed out")),
        "tls": pat["urllib"].error.URLError(ssl.SSLEOFError("EOF")),
        "http503": pat["urllib"].error.HTTPError(
            "https://workspace.example", 503, "failed", {}, None
        ),
    }[reason]

    def request(path, payload, **kwargs):
        calls.append(path)
        raise failure

    monkeypatch.setitem(pat["create"].__globals__, "call", request)
    with pytest.raises(pat["urllib"].error.URLError):
        pat["create"](tmp_path / "config", "desktop-ci", tmp_path / "state")
    assert len(calls) == 1 and not (tmp_path / "state").exists()


def test_desktop_pat_revoke_exhaustion_is_redacted_and_preserves_state(monkeypatch, tmp_path):
    pat = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    calls = []

    def request(path, payload, **kwargs):
        calls.append(path)
        raise pat["urllib"].error.HTTPError(path, 503, "secret", {}, None)

    monkeypatch.setitem(pat["revoke"].__globals__, "call", request)
    monkeypatch.setattr(pat["time"], "sleep", lambda _: None)
    state = tmp_path / "state"
    state.write_text("id")
    with pytest.raises(RuntimeError) as error:
        pat["revoke"](state)
    assert len(calls) == 3 and state.exists()
    assert "3 attempt(s)" in str(error.value) and "HTTP 503" in str(error.value)
    assert "secret" not in str(error.value)


def test_bearer_deadline_interrupts_a_stuck_network_call(monkeypatch, capsys):
    import threading

    bearer = runpy.run_path(str(SCRIPTS.parent / "bearer-token.py"))
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://workspace.example")
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "client")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "secret")
    release = threading.Event()
    entered = threading.Event()

    def blocked(request, timeout):
        entered.set()
        release.wait(2)
        raise TimeoutError("secret")

    monkeypatch.setattr(bearer["urllib"].request, "urlopen", blocked)
    monkeypatch.setitem(bearer["main"].__globals__, "TOTAL_TIMEOUT", 0.2)
    try:
        assert bearer["main"]() == 1
        assert entered.is_set()
        output = capsys.readouterr()
        assert not output.out and "TimeoutError (deadline)" in output.err
        assert "1 attempt(s)" in output.err and "secret" not in output.err
    finally:
        release.set()


@pytest.mark.parametrize(
    ("code", "body"),
    [
        (404, b"{}"),
        (404, b'{"error_code":"NOT_FOUND","message":"Endpoint /api/2.0/token/delete not found"}'),
        (
            404,
            b'{"error_code":"RESOURCE_DOES_NOT_EXIST","message":"Endpoint /api/2.0/token/delete not found"}',
        ),
        (
            400,
            b'{"error_code":"RESOURCE_DOES_NOT_EXIST","message":"No valid token with ID other found."}',
        ),
    ],
)
def test_desktop_pat_revoke_keeps_state_for_ambiguous_missing_resource(
    monkeypatch, tmp_path, code, body
):
    pat = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    calls = []

    def request(path, payload, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            raise pat["urllib"].error.URLError(ConnectionResetError("dropped"))
        raise pat["urllib"].error.HTTPError(path, code, "not found", {}, io.BytesIO(body))

    monkeypatch.setitem(pat["revoke"].__globals__, "call", request)
    monkeypatch.setattr(pat["time"], "sleep", lambda _: None)
    state = tmp_path / "state"
    state.write_text("token-1")
    with pytest.raises(RuntimeError, match="HTTPError"):
        pat["revoke"](state)
    assert len(calls) == 2 and state.read_text() == "token-1"


@pytest.mark.parametrize("status", [429, 500, 503, 599])
def test_desktop_pat_revoke_retries_rate_limiting_and_server_errors(monkeypatch, tmp_path, status):
    pat = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    calls = []

    def request(path, payload, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            raise pat["urllib"].error.HTTPError(path, status, "rate limit", {}, None)
        return {}

    monkeypatch.setitem(pat["_revoke_with_retries"].__globals__, "call", request)
    monkeypatch.setattr(pat["time"], "sleep", lambda _: None)
    state = tmp_path / "state"
    state.write_text("token-1")
    pat["revoke"](state)
    assert len(calls) == 2 and not state.exists()


def test_desktop_pat_revoke_total_deadline_bounds_retry_budget(monkeypatch, tmp_path):
    pat = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    now = [0.0]
    deadlines = []

    def request(path, payload, *, deadline):
        deadlines.append(deadline)
        now[0] += min(20, deadline - now[0])
        raise TimeoutError("secret")

    def sleep(seconds):
        now[0] += seconds

    fake_clock = SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
    monkeypatch.setitem(pat["revoke"].__globals__, "time", fake_clock)
    monkeypatch.setitem(pat["revoke"].__globals__, "call", request)
    state = tmp_path / "state"
    state.write_text("token-1")
    with pytest.raises(RuntimeError) as error:
        pat["revoke"](state)
    assert state.exists() and len(deadlines) == 2
    assert now[0] <= 45 and "2 attempt(s)" in str(error.value)
    assert "TimeoutError" in str(error.value) and "secret" not in str(error.value)


def test_desktop_pat_revoke_stuck_call_hits_deadline_without_removing_state(monkeypatch, tmp_path):
    import threading

    pat = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    entered, release = threading.Event(), threading.Event()

    def request(path, payload, **kwargs):
        entered.set()
        release.wait(2)
        return {}

    monkeypatch.setitem(pat["revoke"].__globals__, "REVOKE_TOTAL_TIMEOUT", 0.2)
    monkeypatch.setitem(pat["revoke"].__globals__, "call", request)
    state = tmp_path / "state"
    state.write_text("token-1")
    try:
        with pytest.raises(RuntimeError, match="TimeoutError \\(deadline\\)"):
            pat["revoke"](state)
        assert entered.is_set() and state.exists()
    finally:
        release.set()


@pytest.mark.parametrize("status", [429, 500])
def test_bearer_non_retryable_http_status_fails_immediately(monkeypatch, capsys, status):
    bearer = runpy.run_path(str(SCRIPTS.parent / "bearer-token.py"))
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://workspace.example")
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "service-principal-id")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "secret")
    calls = []

    def denied(request, timeout):
        calls.append(request.full_url)
        raise bearer["urllib"].error.HTTPError(request.full_url, status, "secret", {}, None)

    monkeypatch.setattr(bearer["urllib"].request, "urlopen", denied)
    assert bearer["main"]() == 1
    output = capsys.readouterr()
    assert len(calls) == 1 and output.out == ""
    assert f"HTTP {status}" in output.err and "1 attempt(s)" in output.err
    assert "secret" not in output.err


def test_desktop_pat_truncated_absence_exhausts_retries_and_keeps_state(monkeypatch, tmp_path):
    pat = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    calls = []
    responses = []

    class TruncatedBody(io.BytesIO):
        def read(self, size=-1):
            raise pat["http"].client.IncompleteRead(b"partial-secret")

    def request(path, payload, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            raise pat["urllib"].error.URLError(ConnectionResetError("dropped"))
        response = TruncatedBody()
        responses.append(response)
        raise pat["urllib"].error.HTTPError(path, 404, "missing", {}, response)

    monkeypatch.setitem(pat["revoke"].__globals__, "call", request)
    monkeypatch.setattr(pat["time"], "sleep", lambda _: None)
    state = tmp_path / "state"
    state.write_text("token-1")
    with pytest.raises(RuntimeError) as error:
        pat["revoke"](state)
    assert calls == ["/api/2.0/token/delete"] * 3
    assert state.read_text() == "token-1" and all(response.closed for response in responses)
    assert "3 attempt(s)" in str(error.value) and "IncompleteRead" in str(error.value)
    assert "partial-secret" not in str(error.value)


@pytest.mark.parametrize(("bearer_seconds", "expected_timeout"), [(3, 3), (7, None)])
def test_desktop_pat_call_bounds_timeout_after_bearer_lookup(
    monkeypatch, bearer_seconds, expected_timeout
):
    pat = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    now = [39.0]
    timeouts = []

    def token(workspace):
        now[0] += bearer_seconds
        return "issuer"

    def response(request, timeout):
        timeouts.append(timeout)
        return io.BytesIO(b"{}")

    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://workspace.example")
    monkeypatch.setitem(pat["call"].__globals__, "get_databricks_token", token)
    monkeypatch.setitem(pat["call"].__globals__, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(pat["urllib"].request, "urlopen", response)
    if expected_timeout is None:
        with pytest.raises(TimeoutError):
            pat["call"]("/api/2.0/token/delete", {"token_id": "token-1"}, deadline=45)
        assert not timeouts
    else:
        assert pat["call"]("/api/2.0/token/delete", {"token_id": "token-1"}, deadline=45) == {}
        assert timeouts == [expected_timeout]


def test_desktop_pat_non_transient_absence_body_failure_is_not_retried(monkeypatch, tmp_path):
    pat = runpy.run_path(str(SCRIPTS.parent / "desktop-pat.py"))
    calls = []

    class UnreadableBody(io.BytesIO):
        def read(self, size=-1):
            raise PermissionError("private detail")

    response = UnreadableBody()

    def request(path, payload, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            raise pat["urllib"].error.URLError(ConnectionResetError("dropped"))
        raise pat["urllib"].error.HTTPError(path, 404, "missing", {}, response)

    monkeypatch.setitem(pat["revoke"].__globals__, "call", request)
    monkeypatch.setattr(pat["time"], "sleep", lambda _: None)
    state = tmp_path / "state"
    state.write_text("token-1")
    with pytest.raises(RuntimeError) as error:
        pat["revoke"](state)
    assert len(calls) == 2 and state.read_text() == "token-1" and response.closed
    assert "PermissionError" in str(error.value) and "private detail" not in str(error.value)


def test_followup_prompt_paste_preserves_spaces_and_punctuation(tasks, monkeypatch):
    prompt = (
        "Next task abc123. Use the Agent or Task tool.  Keep both spaces.\nReturn only its value."
    )
    copied = []
    pasted = []
    focused = False

    def native_input(args, **kwargs):
        nonlocal focused
        if Path(args[0]).name == "desktop-pointer":
            assert args[3:5] == ["AXTextArea", "Write your prompt to Claude"]
            focused = True
        elif args == ["/usr/bin/pbcopy"]:
            copied.append(kwargs["input"])
        else:
            assert args[0] == "/usr/bin/osascript"
            assert args[-2:] == ["paste", ""]
            if focused:
                pasted.extend(copied)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    # macOS input is external; verify the complete prompt crosses its clipboard boundary unchanged.
    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=native_input))
    desktop = SimpleNamespace(
        TEMP=Path("/runtime"),
        ui=lambda *args: (
            "123"
            if args == ("pid",)
            else json.dumps([["AXWebArea", "Invoice - Claude", "", "", "", "1", "0"]])
        ),
        wait_for=lambda *args, **kwargs: json.dumps(
            [["AXWebArea", "Invoice - Claude", "", "", "", "1", "0"]]
        ),
        wait_for_followup_prompt=lambda **kwargs: None,
    )
    tasks.type_followup(desktop, prompt, task_page="Invoice - Claude")
    assert pasted == [prompt]


@pytest.mark.parametrize(
    "current_page, recent_count, collapsed, snapshot_failure, invalid, recent_delay",
    [
        pytest.param(
            "File reading subagent task - Claude", 0, False, False, False, False, id="already-open"
        ),
        pytest.param(
            "File reading subagent task - Claude",
            2,
            False,
            False,
            False,
            False,
            id="already-open-duplicate-recents",
        ),
        pytest.param("New task - Claude", 1, False, False, False, False, id="restore-from-home"),
        pytest.param(
            "Other task - Claude", 1, False, False, False, False, id="restore-from-other-task"
        ),
        pytest.param("New task - Claude", 1, True, False, False, False, id="reveal-sidebar"),
        pytest.param("New task - Claude", 2, False, False, True, False, id="ambiguous-recents"),
        pytest.param("New task - Claude", 0, False, False, True, False, id="missing-recent"),
        pytest.param("New task - Claude", 1, False, True, False, False, id="transient-ax-failure"),
        pytest.param("New task - Claude", 1, False, False, False, True, id="recents-still-loading"),
    ],
)
def test_followup_keeps_the_completed_task_after_desktop_returns_home(
    harness,
    tasks,
    monkeypatch,
    current_page,
    recent_count,
    collapsed,
    snapshot_failure,
    invalid,
    recent_delay,
):
    task_page = "File reading subagent task - Claude"
    selected = current_page
    navigation = []
    delivered = []
    sidebar_open = not collapsed
    fail_snapshot = snapshot_failure
    snapshots = 0
    now = [0]

    def native_input(args, **kwargs):
        nonlocal selected, sidebar_open, fail_snapshot, snapshots
        if Path(args[0]).name == "desktop-ui" and args[1] == "snapshot":
            snapshots += 1
            if fail_snapshot:
                fail_snapshot = False
                return subprocess.CompletedProcess(args, 1, stderr="Transient AX snapshot failure")
            return json.dumps(
                [
                    [
                        "AXWindow",
                        task_page if selected == "New task - Claude" else selected,
                        "",
                        "",
                        "",
                        "1",
                        "0",
                    ],
                    ["AXWebArea", selected, "", "", "", "1", "0"],
                    ["AXTextArea", "", "Write your prompt to Claude", "", "", "1", "0"],
                    *(
                        [["AXButton", "", "", "", "File reading subagent task", "1", "0"]]
                        * (
                            recent_count
                            if sidebar_open and (not recent_delay or snapshots > 2)
                            else 0
                        )
                    ),
                    *([] if sidebar_open else [["AXButton", "Show sidebar", "", "", "", "1", "0"]]),
                ]
            )
        if Path(args[0]).name == "desktop-ui" and args[1] == "pid":
            return subprocess.CompletedProcess(args, 0, stdout="123")
        if Path(args[0]).name == "desktop-pointer" and args[3] == "AXButton":
            navigation.append(args[4])
            if args[4] == "Show sidebar":
                sidebar_open = True
            else:
                assert args[4] == "File reading subagent task" and recent_count == 1
                selected = task_page
        elif args[0] == "/usr/bin/osascript":
            delivered.append((selected, args[-1]))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    def native_process(args, **kwargs):
        result = native_input(args, **kwargs)
        return (
            subprocess.CompletedProcess(args, 0, stdout=result)
            if isinstance(result, str)
            else result
        )

    def advance(seconds):
        now[0] += seconds

    # Only macOS Accessibility/keyboard boundaries are external; task selection and input stay real.
    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=native_process))
    monkeypatch.setattr(harness.probe, "process", SimpleNamespace(run=native_process))
    monkeypatch.setattr(
        harness.probe, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=advance)
    )
    if invalid:
        with pytest.raises(
            RuntimeError,
            match="original Cowork task" if recent_count > 1 else "Timed out waiting",
        ):
            tasks.type_followup(harness.probe, "/smart-router logs", task_page=task_page)
        assert not delivered
    else:
        tasks.type_followup(harness.probe, "/smart-router logs", task_page=task_page)
        assert delivered == [(task_page, "/smart-router logs")]
        assert navigation == (
            []
            if current_page == task_page
            else (["Show sidebar"] if collapsed else []) + ["File reading subagent task"]
        )


@pytest.mark.parametrize("prompt", ["/smart-router logs", "Read the follow-up file"])
def test_followup_does_not_type_when_desktop_returns_home_during_composer_readiness(
    harness, tasks, monkeypatch, prompt
):
    snapshots = 0
    delivered = []
    now = [0]

    def native_ui(args, **kwargs):
        nonlocal snapshots
        if Path(args[0]).name == "desktop-ui" and args[1] == "snapshot":
            snapshots += 1
            page = "Invoice - Claude" if snapshots == 1 else "New task - Claude"
            return subprocess.CompletedProcess(
                args,
                0,
                stdout=json.dumps(
                    [
                        ["AXWebArea", page, "", "", "", "1", "0"],
                        ["AXTextArea", "", "Write your prompt to Claude", "", "", "1", "0"],
                    ]
                ),
            )
        delivered.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="123", stderr="")

    def advance(seconds):
        now[0] += seconds

    # Desktop restarts at the OS snapshot boundary while the real composer wait runs.
    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=native_ui))
    monkeypatch.setattr(harness.probe, "process", SimpleNamespace(run=native_ui))
    monkeypatch.setattr(
        harness.probe, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=advance)
    )
    with pytest.raises(RuntimeError, match="Timed out waiting"):
        tasks.type_followup(harness.probe, prompt, task_page="Invoice - Claude")
    assert not delivered


@pytest.mark.parametrize("page", ["New task - Claude", "Existing task - Claude"])
def test_initial_cowork_input_requires_the_new_task_web_area(harness, tasks, monkeypatch, page):
    snapshot = json.dumps(
        [
            ["AXWindow", "New task - Claude", "", "", "", "1", "0"],
            ["AXWebArea", page, "", "", "", "1", "0"],
            ["AXTextArea", "", "Write your prompt to Claude", "", "", "1", "0"],
            ["AXButton", "", "Start task", "", "", "0", "0"],
        ]
    )
    delivered = []
    now = [0]

    def native_ui(args, **kwargs):
        if args[1] == "snapshot":
            return subprocess.CompletedProcess(args, 0, stdout=snapshot)
        assert args[1:] == ["type", "Write your prompt to Claude", "Read the task file"]
        delivered.append(args[-1])
        now[0] = 2
        return subprocess.CompletedProcess(args, 0, stdout="typed")

    def advance(seconds):
        now[0] += seconds

    # Run real task orchestration and readiness; only macOS AX transport is external.
    monkeypatch.setattr(harness.probe, "process", SimpleNamespace(run=native_ui))
    monkeypatch.setattr(
        harness.probe, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=advance)
    )
    if page == "New task - Claude":
        with pytest.raises(RuntimeError, match="deadline expired before submission"):
            tasks.run_task(
                harness.probe,
                {"capability": "skill", "prompt": "Read the task file"},
                {},
                deadline=1,
            )
        assert delivered == ["Read the task file"]
    else:
        with pytest.raises(RuntimeError, match="Timed out waiting for New task - Claude"):
            tasks.run_task(
                harness.probe,
                {"capability": "skill", "prompt": "Read the task file"},
                {},
                deadline=1,
            )
        assert not delivered


@pytest.mark.parametrize("stage", ["navigation", "readiness", "focus", "input", "pre-send", "send"])
def test_command_survives_restart_without_duplicate_submission(harness, tasks, monkeypatch, stage):
    _exercise_lifecycle_command(harness, tasks, monkeypatch, stage)


@pytest.mark.parametrize(
    "defect",
    ["partial-input", "wrong-page", "no-receipt", "wrong-receipt", "wrong-output", "inference"],
)
def test_restart_cannot_substitute_input_context_or_completion(harness, tasks, monkeypatch, defect):
    _exercise_lifecycle_command(
        harness,
        tasks,
        monkeypatch,
        "input" if defect in {"partial-input", "wrong-page"} else "send",
        defect,
    )


def _exercise_lifecycle_command(harness, tasks, monkeypatch, stage, defect=None):
    page = "Invoice - Claude"
    text = "/smart-router logs"
    transcript = harness.root / "session.jsonl"
    transcript.write_text("")
    state = {"markers": 0, "faulted": False, "input": "", "sends": 0, "now": 0.0}
    output = "local logs complete"

    def fail(boundary):
        if stage == boundary and not state["faulted"]:
            state["markers"] += 1
            state["faulted"] = True
            raise RuntimeError("Claude window is unavailable")

    def snapshot():
        return json.dumps(
            [
                [
                    "AXWebArea",
                    "New task - Claude" if defect == "wrong-page" and state["faulted"] else page,
                    "",
                    "",
                    "",
                    "1",
                    "0",
                ],
                ["AXTextArea", "", "Write your prompt to Claude", state["input"], "", "1", "0"],
                ["AXStaticText", output, "", "", "", "1", "0"],
                ["AXButton", "Send message", "", "", "", "1", "0"],
            ]
        )

    def wait_for(*args, **kwargs):
        fail("navigation")
        return snapshot()

    def ready(**kwargs):
        assert kwargs["task_page"] == page
        fail("readiness")

    def native_input(args, **kwargs):
        if Path(args[0]).name == "desktop-pointer":
            if args[3] == "AXTextArea":
                fail("focus")
            else:
                state["sends"] += 1
                if defect != "no-receipt":
                    receipt = {
                        "type": "system",
                        "subtype": "local_command",
                        "commandRun": {
                            "command": "ug:smart-router",
                            "args": "on" if defect == "wrong-receipt" else "logs",
                        },
                        "content": f"<local-command-stdout>{'wrong' if defect == 'wrong-output' else output}</local-command-stdout>",
                    }
                    rows = [receipt]
                    if defect == "inference":
                        rows.append({"message": {"model": "real-model"}})
                    transcript.write_text("\n".join(map(json.dumps, rows)) + "\n")
                fail("send")
        else:
            assert args[0] == "/usr/bin/osascript"
            assert args[-2:] == ["text", text]
            state["input"] = text[:4] if not state["faulted"] or defect == "partial-input" else text
            fail("input")
            if defect != "partial-input":
                state["input"] = text
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    def ui(operation, **kwargs):
        if operation == "pid":
            return "123"
        assert operation == "snapshot"
        if not state["sends"]:
            fail("pre-send")
        return snapshot()

    def sleep(seconds):
        state["now"] += seconds

    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=native_input))
    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: state["now"], sleep=sleep))
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        TEMP=harness.root,
        ui=ui,
        wait_for=wait_for,
        wait_for_followup_prompt=ready,
        vm_restarts=lambda: state["markers"],
        save=harness.probe.save,
    )
    if defect:
        with pytest.raises(RuntimeError):
            tasks.run_session_command(desktop, transcript, "logs", [output], task_page=page)
        assert state["sends"] == (0 if defect in {"partial-input", "wrong-page"} else 1)
    else:
        tasks.run_session_command(desktop, transcript, "logs", [output], task_page=page)
        assert state["sends"] == 1 and state["input"] == text
        events = (harness.probe.EVIDENCE / "phase-timing.jsonl").read_text()
        assert text not in events and output not in events


@pytest.mark.parametrize("new_markers", [True, False])
def test_recovery_consumes_each_restart_marker_once_with_fixed_deadline(
    harness, tasks, monkeypatch, new_markers
):
    now = [0]
    state = {"markers": 0, "reads": 0}
    page = "Invoice - Claude"
    snapshot = json.dumps([["AXWebArea", page, "", "", "", "1", "0"]])

    def read(*args):
        state["reads"] += 1
        if state["reads"] <= 2:
            if new_markers or state["markers"] == 0:
                state["markers"] += 1
            raise RuntimeError("Claude window is unavailable")
        return snapshot

    def wait(*args, **kwargs):
        now[0] += 1
        return snapshot

    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: now[0]))
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        ui=read,
        wait_for=wait,
        vm_restarts=lambda: state["markers"],
    )
    recovery = tasks.VmRestartRecovery(desktop, deadline=10, page=page)
    assert recovery.snapshot() == snapshot
    if new_markers:
        assert recovery.snapshot() == snapshot
        assert recovery.recoveries == 2
    else:
        with pytest.raises(RuntimeError, match="window is unavailable"):
            recovery.snapshot()
        assert recovery.recoveries == 1
    assert recovery.deadline == 10
    now[0] = 10
    state["markers"] += 1
    with pytest.raises(RuntimeError, match="deadline"):
        recovery.reopen(RuntimeError("Claude window is unavailable"))


@pytest.mark.parametrize("capability", ["skill", "mcp", "routing"])
@pytest.mark.parametrize(
    "fault",
    ["submission", "identity", "identity-error", "identity-response", "pending", "response"],
)
def test_task_restart_keeps_original_execution(harness, tasks, monkeypatch, capability, fault):
    page = "Invoice - Claude"
    transcript = harness.root / "session.jsonl"
    transcript.write_text("{}\n")
    router = harness.root / "router"
    router.mkdir()
    (router / "cowork-session.jsonl").write_text("{}\n")
    state = {
        "markers": 0,
        "submitted": 0,
        "polls": 0,
        "faulted": False,
        "now": 0.0,
        "lost_window": False,
    }
    snapshot = json.dumps([["AXWebArea", page, "", "", "", "1", "0"]])

    def fail_once():
        state["markers"] += 1
        state["faulted"] = True
        raise RuntimeError("Claude window is unavailable")

    def ui(operation, *args, **kwargs):
        if operation == "click":
            state["submitted"] += 1
            if fault == "submission":
                fail_once()
        if operation == "snapshot" and state["submitted"] and fault == "identity-response":
            if state["polls"] < 2:
                return json.dumps([["AXWebArea", "New task - Claude", "", "", "", "1", "0"]])
            state.update(markers=1, faulted=True)
            return json.dumps([["AXWebArea", "Older task - Claude", "", "", "", "1", "0"]])
        if (
            operation == "snapshot"
            and state["submitted"]
            and fault in {"identity", "identity-error"}
            and not state["faulted"]
        ):
            state.update(markers=1, faulted=True)
            if fault == "identity-error":
                raise RuntimeError("Claude window is unavailable")
            return json.dumps([["AXWebArea", "Older task - Claude", "", "", "", "1", "0"]])
        if operation == "snapshot" and state["lost_window"]:
            state["lost_window"] = False
            raise RuntimeError("Claude window is unavailable")
        if operation == "snapshot" and state["polls"] > 1 and not state["faulted"]:
            fail_once()
        return snapshot

    def inspect(*args):
        assert state["submitted"] == 1
        state["polls"] += 1
        if fault == "pending" and state["polls"] == 1:
            state.update(markers=1, faulted=True, lost_window=True)
        return {
            "status": "pending" if state["polls"] == 1 else "passed",
            "transcript": str(transcript),
        }

    monkeypatch.setattr(
        tasks,
        "time",
        SimpleNamespace(
            monotonic=lambda: state["now"],
            sleep=lambda seconds: state.update(now=state["now"] + seconds),
        ),
    )
    monkeypatch.setattr(tasks, "select_folder", lambda *args: None)
    monkeypatch.setattr(tasks, "runtime_task", lambda task, root: task)
    monkeypatch.setattr(tasks, "inspect_sessions", inspect)
    monkeypatch.setattr(tasks, "capture_routing_activity", lambda *args: None)
    monkeypatch.setattr(tasks, "assert_routing_display", lambda *args: None)
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        ui=ui,
        wait_for=lambda *args, **kwargs: snapshot,
        vm_restarts=lambda: state["markers"],
        save=harness.probe.save,
    )
    task = {
        "capability": capability,
        "prompt": "private task",
        "routingEnabled": True,
        "routerLogDirectory": str(router),
    }
    if fault == "submission" and capability == "routing":
        task.update(followup=True, taskPage=page)
        monkeypatch.setattr(tasks, "type_followup", lambda *args, **kwargs: None)
        monkeypatch.setattr(tasks, "pointer_click", lambda *args, **kwargs: ui("click"))
    report = {}
    if (
        fault in {"identity", "identity-error", "identity-response"}
        or fault == "submission"
        and capability != "routing"
    ):
        with pytest.raises(RuntimeError, match="not identified"):
            tasks.run_task(desktop, task, report, deadline=50)
        assert state["submitted"] == 1
        assert state["polls"] == (2 if fault == "identity-response" else 1)
        assert state["now"] == (3 if fault == "identity-response" else 0)
        assert (harness.probe.EVIDENCE / "session.jsonl").read_text() == transcript.read_text()
        assert "taskPage" not in report and not report.get("passed")
        assert not (harness.probe.EVIDENCE / "task-page-ui.json").exists()
        return
    tasks.run_task(desktop, task, report, deadline=50)
    assert state["submitted"] == 1 and report["passed"]
    assert report["session"]["transcript"] == str(transcript)
    events = (harness.probe.EVIDENCE / "phase-timing.jsonl").read_text()
    assert "private task" not in events
    assert state["faulted"]
    if fault != "submission":
        assert "vm-recovery" in events


@pytest.mark.parametrize("phase", ["group", "detail"])
def test_routing_activity_restarts_only_its_read_only_navigation(
    harness, tasks, monkeypatch, phase
):
    page = "Invoice - Claude"
    transcript = harness.root / "session.jsonl"
    transcript.write_text(
        json.dumps(
            {"message": {"content": [{"name": "Agent", "input": {"description": "greeting"}}]}}
        )
    )
    state = {"markers": 0, "faulted": False, "clicks": [], "expanded": False}
    snapshot = json.dumps(
        [
            ["AXWebArea", page, "", "", "", "1", "0"],
            ["AXButton", "Ran 1 agent", "", "", "", "1", "0"],
            ["AXButton", "greeting", "", "", "", "1", "0"],
        ]
    )

    def ui(operation, *args, **kwargs):
        if operation.startswith("click"):
            state["clicks"].append(args[0])
            if args[0] == "Ran 1 agent":
                state["expanded"] = True
            if not state["faulted"] and args[0] == (
                "Ran 1 agent" if phase == "group" else "greeting"
            ):
                state.update(markers=1, faulted=True)
                raise RuntimeError("Claude window is unavailable")
        rows = json.loads(snapshot)
        if not state["expanded"]:
            rows = [row for row in rows if row[1] != "greeting"]
        return json.dumps(rows)

    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=lambda *args, **kwargs: None))
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        ui=ui,
        wait_for=lambda *args, **kwargs: snapshot,
        vm_restarts=lambda: state["markers"],
        save=harness.probe.save,
    )
    recovery = tasks.VmRestartRecovery(desktop, page=page)
    tasks.capture_routing_activity(desktop, {"transcript": str(transcript)}, recovery)
    assert recovery.recoveries == 1
    assert set(state["clicks"]) <= {"Ran 1 agent", "greeting"}
    assert (harness.probe.EVIDENCE / "agent-activity-ui.json").exists()


@pytest.mark.parametrize("inference", [True, False])
@pytest.mark.parametrize("stage", ["navigation", "model"])
def test_initial_navigation_and_model_selection_restart_before_input(
    harness, tasks, monkeypatch, inference, stage
):
    state = {"markers": 0, "faulted": False, "models": []}
    snapshot = json.dumps([["AXWebArea", "New task - Claude", "", "", "", "1", "0"]])

    def fail(boundary):
        if stage == boundary and not state["faulted"]:
            state.update(markers=1, faulted=True)
            raise RuntimeError("Claude window is unavailable")

    def navigate(*args, **kwargs):
        fail("navigation")
        return snapshot

    def select(snapshot, label):
        state["models"].append(label)
        fail("model")
        return "original picker"

    monkeypatch.setattr(tasks, "new_task", navigate)
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        wait_for=lambda *args, **kwargs: json.dumps(
            [["AXButton", "Continue", "", "", "", "1", "0"]]
        ),
        ui=lambda *args, **kwargs: "[]",
        open_cowork=navigate,
        select_model=select,
        vm_restarts=lambda: state["markers"],
        save=harness.probe.save,
    )
    report = {}
    tasks.prepare_desktop(desktop, report, "expected provider model", inference)
    assert report["initialModel"] == "original picker"
    assert set(state["models"]) == {"expected provider model"}
    assert "vm-navigation-restart" in (harness.probe.EVIDENCE / "phase-timing.jsonl").read_text()


@pytest.mark.parametrize(
    "interruption", ["restart", "unmarked-timeout", "unmarked-unavailable", "unmarked-generic"]
)
def test_inference_recovers_known_task_without_repeating_start(
    harness, tasks, monkeypatch, interruption
):
    page = "Invoice - Claude"
    state = {"markers": 0, "reads": 0, "now": 0.0}
    initial = json.dumps([["AXWebArea", page, "", "", "", "1", "0"]])
    completed = json.dumps(
        [
            ["AXWebArea", page, "", "", "", "1", "0"],
            ["AXStaticText", "Claude responded: 48213", "", "", "", "1", "0"],
            ["AXStaticText", "Claude finished the response", "", "", "", "1", "0"],
        ]
    )

    def read(*args, **kwargs):
        state["reads"] += 1
        if state["reads"] == 1:
            return initial
        if state["reads"] == 2:
            if interruption == "restart":
                state["markers"] = 1
            elif interruption == "unmarked-timeout":
                raise subprocess.TimeoutExpired("snapshot", 45)
            elif interruption == "unmarked-generic":
                raise RuntimeError("desktop-ui snapshot failed with AX status")
            raise RuntimeError("Claude window is unavailable")
        return completed

    monkeypatch.setattr(
        tasks,
        "time",
        SimpleNamespace(
            monotonic=lambda: state["now"],
            sleep=lambda seconds: state.update(now=state["now"] + seconds),
        ),
    )
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        ui=read,
        wait_for=lambda *args, **kwargs: initial,
        vm_restarts=lambda: state["markers"],
        save=harness.probe.save,
    )
    report = {}
    recovery = tasks.VmRestartRecovery(desktop, deadline=240)
    assert tasks.wait_for_inference(desktop, report, recovery) == completed
    assert report["vmRecoveries"] == (interruption == "restart")
    assert report["taskPage"] == page
    assert recovery.deadline == 240


def test_native_wait_and_transport_are_clamped_to_recovery_deadline(harness, tasks, monkeypatch):
    now = [0.0]
    calls = []

    def run(args, **kwargs):
        calls.append(kwargs["timeout"])
        now[0] += kwargs["timeout"]
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    clock = SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)
    )
    monkeypatch.setattr(harness.probe, "time", clock)
    monkeypatch.setattr(harness.probe, "process", SimpleNamespace(run=run))
    recovery = tasks.VmRestartRecovery(harness.probe, deadline=1)
    with recovery.budget(), pytest.raises(RuntimeError, match="Timed out"):
        harness.probe.wait_for("Ready", timeout=60)
    assert calls == [1]
    assert now[0] == 1
    assert not hasattr(harness.probe, "ui_deadline")


def test_card_assertion_rebuilds_read_only_activity_after_restart(harness, tasks, monkeypatch):
    page = "Invoice - Claude"
    label = "greeting · selected-model"
    transcript = harness.root / "session.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "message": {
                    "content": [{"id": "tool-1", "name": "Agent", "input": {"description": label}}]
                }
            }
        )
    )
    rows = [["AXWebArea", page, "", "", "", "1", "0"], ["AXButton", label, "", "", "", "1", "0"]]
    state = {"reads": 0, "markers": 0, "clicks": []}

    def ui(operation, *args, **kwargs):
        if operation == "snapshot":
            state["reads"] += 1
            if state["reads"] == 1:
                state["markers"] = 1
                raise RuntimeError("Claude window is unavailable")
        else:
            state["clicks"].append(args[0])
        return json.dumps(rows)

    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=lambda *args, **kwargs: None))
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        ui=ui,
        wait_for=lambda *args, **kwargs: json.dumps(rows),
        vm_restarts=lambda: state["markers"],
        save=harness.probe.save,
    )
    recovery = tasks.VmRestartRecovery(desktop, page=page)
    result = {
        "transcript": str(transcript),
        "routingDecisions": [{"tool_use_id": "tool-1", "selected_model": "selected-model"}],
    }
    tasks.assert_routing_display(desktop, result, recovery, timeout=3)
    assert recovery.recoveries == 1
    assert set(state["clicks"]) == {label}


def test_recovered_preparation_restores_new_task_model(harness, tasks, monkeypatch):
    page = "New task - Claude"
    state = {"markers": 0, "typed": 0, "input": "", "models": []}

    def ui(operation, *args, **kwargs):
        if operation == "type":
            state["typed"] += 1
            if state["typed"] == 1:
                state["markers"] = 1
                raise RuntimeError("Claude window is unavailable")
            state["input"] = args[1]
        return json.dumps(
            [
                ["AXWebArea", page, "", "", "", "1", "0"],
                ["AXTextArea", "", "Write your prompt to Claude", state["input"], "", "1", "0"],
            ]
        )

    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        ui=ui,
        wait_for=lambda *args, **kwargs: ui("snapshot"),
        select_model=lambda snapshot, model: state["models"].append(model),
        vm_restarts=lambda: state["markers"],
        save=harness.probe.save,
    )
    task = {"capability": "skill", "prompt": "private task", "modelLabel": "expected model"}
    recovery = tasks.VmRestartRecovery(desktop, page=page)
    tasks.prepare_task_input(desktop, task, {}, recovery)
    assert state["models"] == ["expected model"]
    assert state["input"] == task["prompt"]


@pytest.mark.parametrize("stage", ["sidebar", "recents", "page"])
@pytest.mark.parametrize(
    "restart_state", ["new-marker", "same-marker", "never-settles", "unrelated"]
)
def test_restart_during_reopen_keeps_marker_and_deadline_contract(
    harness, tasks, monkeypatch, stage, restart_state
):
    page = "Invoice - Claude"
    state = {"markers": 0, "reads": 0, "nested": False, "opened": False, "now": 0.0, "clicks": []}
    original = json.dumps([["AXWebArea", page, "", "", "", "1", "0"]])
    home = json.dumps(
        [
            ["AXWebArea", "New task - Claude", "", "", "", "1", "0"],
            ["AXButton", "Show sidebar", "", "", "", "1", "0"],
            ["AXButton", "Invoice", "", "", "", "1", "0"],
        ]
    )

    def ui(operation, *args):
        if operation == "pid":
            return "123"
        state["reads"] += 1
        if state["reads"] == 1:
            state["markers"] = 1
            raise RuntimeError("Claude window is unavailable")
        return original

    def wait(labels, **kwargs):
        state["now"] += min(0.1, max(0, desktop.ui_deadline - state["now"]))
        boundary = (
            "sidebar"
            if labels == "Show sidebar"
            else "recents"
            if labels == "Invoice"
            else "page"
            if labels == page
            else None
        )
        if boundary == stage and (not state["nested"] or restart_state == "never-settles"):
            state.update(nested=True, opened=False)
            if restart_state == "new-marker":
                state["markers"] += 1
            raise RuntimeError(
                "Unrelated AX error"
                if restart_state == "unrelated"
                else "Claude window is unavailable"
            )
        return original if state["opened"] or labels == page else home

    def native(args, **kwargs):
        state["clicks"].append(args[4])
        if args[4] == "Invoice":
            state["opened"] = True
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(
        tasks,
        "time",
        SimpleNamespace(
            monotonic=lambda: state["now"],
            sleep=lambda seconds: state.__setitem__("now", state["now"] + seconds),
        ),
    )
    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=native))
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        TEMP=harness.root,
        ui=ui,
        wait_for=wait,
        vm_restarts=lambda: state["markers"],
    )
    recovery = tasks.VmRestartRecovery(desktop, deadline=10, page=page)
    if restart_state in {"new-marker", "same-marker"}:
        assert recovery.snapshot() == original
        assert recovery.recoveries == 1
        assert state["markers"] == (2 if restart_state == "new-marker" else 1)
        # A completed episode cannot authorize another failure without fresh evidence.
        with pytest.raises(RuntimeError, match="window is unavailable"):
            recovery.reopen(RuntimeError("Claude window is unavailable"))
    elif restart_state == "never-settles":
        with pytest.raises(RuntimeError, match="operation deadline"):
            recovery.snapshot()
        assert state["now"] == 10
    else:
        with pytest.raises(RuntimeError, match="Unrelated AX error"):
            recovery.snapshot()
    assert recovery.deadline == 10
    assert set(state["clicks"]) <= {"Show sidebar", "Invoice"}


@pytest.mark.parametrize("visible_page", ["New task - Claude", "Unrelated task - Claude"])
@pytest.mark.parametrize("original_available", [True, False])
def test_successful_snapshot_after_restart_cannot_change_task_identity(
    harness, tasks, visible_page, original_available
):
    page = "Invoice - Claude"
    state = {"markers": 0, "reads": 0, "restored": False}
    original = json.dumps([["AXWebArea", page, "", "", "", "1", "0"]])

    def snapshot(*args):
        state["markers"] = 1
        state["reads"] += 1
        return (
            original
            if state["restored"]
            else json.dumps([["AXWebArea", visible_page, "", "", "", "1", "0"]])
        )

    def wait(labels, **kwargs):
        if not original_available:
            raise RuntimeError("Original task is unavailable")
        state["restored"] = True
        return original

    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        ui=snapshot,
        wait_for=wait,
        vm_restarts=lambda: state["markers"],
    )
    recovery = tasks.VmRestartRecovery(desktop, page=page)
    if original_available:
        assert recovery.snapshot() == original
        assert recovery.recoveries == 1
    else:
        with pytest.raises(RuntimeError, match="Original task"):
            recovery.snapshot()
    assert recovery.page == page


@pytest.mark.parametrize(
    "stage",
    [
        "after-allow",
        "wrong-folder",
        "delayed-prompt",
        "delayed-reprompt",
        "uncertain-allow",
        "stuck-prompt",
    ],
)
def test_file_preparation_handles_persisted_permission_without_regrant(
    harness, tasks, monkeypatch, stage
):
    folder = str(harness.root / "Documents/CoworkProbe")
    state = {
        "selected": stage in {"wrong-folder", "delayed-prompt"},
        "permission": False,
        "granted": stage == "wrong-folder",
        "menu": False,
        "markers": 0,
        "faulted": False,
        "allows": 0,
        "input": "",
        "paths": [],
        "picker": False,
        "go_to": False,
        "attempted_path": None,
        "reprompt_waiting": False,
        "now": 0.0,
    }

    def snapshot():
        rows = [
            ["AXWebArea", "New task - Claude", "", "", "", "1", "0"],
            ["AXTextArea", "", "Write your prompt to Claude", state["input"], "", "1", "0"],
            ["AXButton", "Start task", "", "", "", "1", "0"],
        ]
        if state["picker"]:
            if state["attempted_path"]:
                rows += [
                    ["AXStaticText", "/Other/CoworkProbe", "", "", "", "1", "0"],
                    ["AXStaticText", "Go to:", "", "", "", "1", "0"],
                ]
            else:
                rows += [
                    [
                        "AXStaticText",
                        "Go to the folder:" if state["go_to"] else "Add folders to this session",
                        "",
                        "",
                        "",
                        "1",
                        "0",
                    ]
                ]
            return json.dumps(rows)
        if stage == "delayed-prompt":
            rows += [["AXPopUpButton", "CoworkProbe", "", "", "", "1", "0"]]
        if state["reprompt_waiting"]:
            rows = [row for row in rows if row[0] != "AXTextArea"]
        if state["permission"]:
            rows = [row for row in rows if row[0] != "AXTextArea"]
            rows += [
                ["AXHeading", "Allow Claude to access “CoworkProbe”?", "", "", "", "1", "0"],
                ["AXButton", "Allow", "", "", "", "1", "0"],
            ]
        elif state["menu"]:
            rows += (
                [
                    ["AXButton", "Add folder", "", "", "", "1", "0"],
                    ["AXStaticText", folder, "", "", "", "1", "0"],
                ]
                if stage != "wrong-folder"
                else [
                    ["AXButton", "Add folder", "", "", "", "1", "0"],
                    ["AXStaticText", "/Other/CoworkProbe", "", "", "", "1", "0"],
                ]
            )
        elif state["selected"]:
            rows += [["AXPopUpButton", "CoworkProbe", "", "", "", "1", "0"]]
        else:
            rows += [["AXButton", "Project or folder", "", "", "", "1", "0"]]
        return json.dumps(rows)

    def fault():
        state.update(markers=1, faulted=True)
        raise RuntimeError("Claude window is unavailable")

    def wait(labels, **kwargs):
        kwargs.pop("timeout", None)
        if stage == "delayed-prompt" and state["permission"] or state["reprompt_waiting"]:
            stale = (
                snapshot()
                if state["reprompt_waiting"]
                else json.dumps([["AXPopUpButton", "CoworkProbe", "", "", "", "1", "0"]])
            )
            state["permission"] = True
            observations = iter([stale, snapshot()])
            clock = [0.0]
            monkeypatch.setattr(harness.probe, "ui", lambda *args, **kwargs: next(observations))
            monkeypatch.setattr(
                harness.probe,
                "time",
                SimpleNamespace(
                    monotonic=lambda: clock[0],
                    sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
                ),
            )
            selected = harness.probe.wait_for(labels, **kwargs)
            assert clock[0] > 0 and matches_labels(selected, "Allow", role="AXButton")
            return selected
        if (
            stage in {"after-allow", "delayed-reprompt"}
            and state["granted"]
            and not state["faulted"]
            and "Write your prompt to Claude" in labels
        ):
            fault()
        if not matches_labels(snapshot(), labels, **kwargs):
            raise RuntimeError("Expected folder UI is unavailable")
        return snapshot()

    def ui(operation, *args):
        if operation == "pid":
            return "123"
        if operation == "click":
            if args[0] == "Project or folder":
                state["menu"] = True
            elif args[0] == "Allow":
                state.update(
                    granted=True,
                    permission=stage in {"stuck-prompt", "uncertain-allow"},
                    selected=True,
                    allows=state["allows"] + 1,
                    reprompt_waiting=False,
                )
                if stage == "uncertain-allow" and not state["faulted"]:
                    fault()
        elif operation == "type":
            assert not state["permission"] and not state["reprompt_waiting"]
            state["input"] = args[1]
        return snapshot()

    def native(args, **kwargs):
        if args[0] == "/usr/bin/osascript":
            if args[-2] == "go-to-folder":
                state["go_to"] = True
            elif args[-2] == "path":
                state["attempted_path"] = args[-1]
        elif stage == "wrong-folder" and args[4] == "Add folder":
            state.update(menu=False, picker=True)
        elif args[3] == "AXPopUpButton":
            state["menu"] = True
        else:
            assert args[4] == folder
            state["paths"].append(folder)
            state.update(menu=False, selected=state["granted"], permission=not state["granted"])
            if stage == "delayed-reprompt" and state["faulted"]:
                state.update(reprompt_waiting=True, permission=False)
            elif stage == "uncertain-allow" and state["faulted"]:
                state["permission"] = True
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=native))
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        TEMP=harness.root,
        ui=ui,
        wait_for=wait,
        vm_restarts=lambda: state["markers"],
        save=harness.probe.save,
    )
    task = {"capability": "file", "folder": folder, "prompt": "private file task"}
    if stage == "stuck-prompt":
        desktop.probe_deadline = 0.5
        monkeypatch.setattr(
            tasks,
            "time",
            SimpleNamespace(
                monotonic=lambda: state["now"],
                sleep=lambda seconds: state.__setitem__("now", state["now"] + seconds),
            ),
        )
    recovery = tasks.VmRestartRecovery(desktop, page="New task - Claude")
    if stage == "stuck-prompt":
        with pytest.raises(RuntimeError, match="usable composer before the deadline"):
            tasks.prepare_task_input(desktop, task, {}, recovery)
        assert state["allows"] == 1 and not state["input"] and state["now"] == 0.5
    elif stage in {"wrong-folder", "uncertain-allow"}:
        with pytest.raises(
            RuntimeError, match="Allow delivery" if stage == "uncertain-allow" else "folder UI"
        ):
            tasks.prepare_task_input(desktop, task, {}, recovery)
        assert not state["input"] and state["allows"] == (stage == "uncertain-allow")
        if stage == "wrong-folder":
            assert state["picker"] and state["attempted_path"] == folder
        else:
            assert state["permission"] and len(state["paths"]) == 1
    else:
        tasks.prepare_task_input(desktop, task, {}, recovery)
        assert state["allows"] == (2 if stage == "delayed-reprompt" else 1)
        assert len(state["paths"]) == (1 if stage == "delayed-prompt" else 2)
        assert state["input"] == task["prompt"]


@pytest.mark.parametrize("operation", ["task", "command", "cards"])
def test_probe_deadline_is_authoritative_without_signal(harness, tasks, monkeypatch, operation):
    now = [0.0]
    submissions = []
    transcript = harness.root / "session.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "message": {
                    "content": [
                        {
                            "id": "tool-1",
                            "name": "Agent",
                            "input": {"description": "greeting · selected-model"},
                        }
                    ]
                }
            }
        )
    )
    snapshot = json.dumps([["AXWebArea", "Invoice - Claude", "", "", "", "1", "0"]])
    clock = SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)
    )
    monkeypatch.setattr(tasks, "time", clock)
    monkeypatch.setattr(tasks, "type_followup", lambda *args, **kwargs: None)
    monkeypatch.setattr(tasks, "pointer_click", lambda *args, **kwargs: submissions.append(True))
    monkeypatch.setattr(tasks, "runtime_task", lambda task, root: task)
    monkeypatch.setattr(tasks, "inspect_sessions", lambda *args: {"status": "pending"})
    desktop = SimpleNamespace(
        probe_deadline=0.5,
        EVIDENCE=harness.probe.EVIDENCE,
        ui=lambda *args, **kwargs: snapshot,
        wait_for=lambda *args, **kwargs: snapshot,
        vm_restarts=lambda: 0,
        save=harness.probe.save,
        record_wait=lambda *args: None,
    )
    if operation == "task":
        with pytest.raises(RuntimeError, match="No completed"):
            tasks.run_task(desktop, {"capability": "skill", "prompt": "private"}, {}, deadline=50)
    elif operation == "command":
        transcript.write_text("")
        with pytest.raises(RuntimeError, match="did not complete locally"):
            tasks.run_session_command(
                desktop, transcript, "logs", ["expected"], task_page="Invoice - Claude"
            )
        assert submissions == [True]
    else:
        recovery = tasks.VmRestartRecovery(desktop, page="Invoice - Claude")
        with pytest.raises(RuntimeError, match="deadline expired"):
            tasks.assert_routing_display(
                desktop,
                {
                    "transcript": str(transcript),
                    "routingDecisions": [
                        {"tool_use_id": "tool-1", "selected_model": "selected-model"}
                    ],
                },
                recovery,
                timeout=30,
            )
        assert not (harness.probe.EVIDENCE / "agent-display-error.txt").exists()
    assert now[0] == 0.5


def test_clipboard_input_uses_remaining_owner_budget(harness, tasks, monkeypatch):
    now = [0.0]
    calls = []
    snapshot = json.dumps([["AXWebArea", "Invoice - Claude", "", "", "", "1", "0"]])

    def native(args, **kwargs):
        calls.append((Path(args[0]).name, kwargs["timeout"]))
        if args[0] == "/usr/bin/pbcopy":
            now[0] += kwargs["timeout"]
            raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=native))
    desktop = SimpleNamespace(
        TEMP=harness.root,
        ui=lambda *args, **kwargs: "123",
        wait_for=lambda *args, **kwargs: snapshot,
        wait_for_followup_prompt=lambda **kwargs: None,
    )
    recovery = tasks.VmRestartRecovery(desktop, deadline=0.5, page="Invoice - Claude")
    with recovery.budget(), pytest.raises(subprocess.TimeoutExpired):
        tasks.type_followup(desktop, "private task", task_page="Invoice - Claude")
    assert ("pbcopy", 0.5) in calls
    assert all(seconds <= 0.5 for _, seconds in calls)
    assert now[0] == 0.5


def test_activity_recovery_preserves_an_already_expanded_group(harness, tasks, monkeypatch):
    page = "Invoice - Claude"
    label = "greeting · selected-model"
    transcript = harness.root / "session.jsonl"
    transcript.write_text(
        json.dumps({"message": {"content": [{"name": "Agent", "input": {"description": label}}]}})
    )
    state = {"markers": 0, "failed": False, "groups": 0, "details": 0}
    rows = [
        ["AXWebArea", page, "", "", "", "1", "0"],
        ["AXButton", "Ran 1 agent", "", "", "", "1", "0"],
        ["AXButton", label, "", "", "", "1", "0"],
    ]

    def ui(operation, *args, **kwargs):
        if operation.startswith("click"):
            if args[0] == "Ran 1 agent":
                state["groups"] += 1
                raise AssertionError("Expanded group must not be collapsed")
            state["details"] += 1
            if not state["failed"]:
                state.update(markers=1, failed=True)
                raise RuntimeError("Claude window is unavailable")
        return json.dumps(rows)

    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=lambda *args, **kwargs: None))
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        ui=ui,
        wait_for=lambda *args, **kwargs: json.dumps(rows),
        vm_restarts=lambda: state["markers"],
        save=harness.probe.save,
    )
    recovery = tasks.VmRestartRecovery(desktop, page=page)
    tasks.capture_routing_activity(desktop, {"transcript": str(transcript)}, recovery)
    assert recovery.recoveries == 1 and state["groups"] == 0 and state["details"] > 1
    saved = json.loads((harness.probe.EVIDENCE / "agent-activity-ui.json").read_text())
    assert any(row[0] == "AXButton" and row[1] == label for row in saved)


def test_restart_checkpoint_survives_log_rotation_without_reusing_old_marker(
    harness, tasks, monkeypatch
):
    log = harness.root / harness.probe.VM_LOG
    log.parent.mkdir(parents=True)
    marker = harness.probe.VM_RESTART_MARKER
    log.write_text(f"00:00:01 {marker}\n00:00:02 {marker}\n")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: harness.root))
    recovery = tasks.VmRestartRecovery(harness.probe)
    assert not recovery.new_restart()
    log.write_text(f"00:00:03 {marker}\n")
    assert harness.probe.vm_restarts() == 1
    assert recovery.new_restart()
    recovery.consume_restart(RuntimeError("Claude window is unavailable"))
    assert not recovery.new_restart()


@pytest.mark.skipif(os.name != "posix", reason="macOS probe uses POSIX signals and permissions")
def test_restart_between_lifecycle_stages_is_not_lost_or_consumed_twice(
    harness, tasks, monkeypatch
):
    state = {"markers": 0}
    desktop = harness.probe
    monkeypatch.setattr(desktop.sys, "platform", "darwin")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(
        desktop,
        "signal",
        SimpleNamespace(
            SIGTERM=signal.SIGTERM,
            SIGALRM=signal.SIGALRM,
            SIG_IGN=signal.SIG_IGN,
            signal=lambda *args: None,
            alarm=lambda *args: None,
        ),
    )
    monkeypatch.setattr(desktop, "vm_restarts", lambda: state["markers"])
    monkeypatch.setattr(desktop, "vm_restart_checkpoint", lambda: None)
    monkeypatch.setattr(
        desktop,
        "configure",
        lambda: (_ for _ in ()).throw(RuntimeError("Native setup unavailable")),
    )
    private = harness.root / "private"
    private.mkdir()
    assert desktop.main(private) == 1
    tasks.VmRestartRecovery(desktop)
    state["markers"] = 1
    preparation = tasks.VmRestartRecovery(desktop)
    assert preparation.new_restart()
    preparation.consume_restart(RuntimeError("Claude window is unavailable"))
    assert not tasks.VmRestartRecovery(desktop).new_restart()


def test_open_task_page_reuses_the_matching_snapshot(tasks):
    snapshot = json.dumps([["AXWebArea", "Invoice - Claude", "", "", "", "1", "0"]])
    snapshots = iter([snapshot])
    desktop = SimpleNamespace(wait_for=lambda *args, **kwargs: next(snapshots))
    assert tasks.open_task_page(desktop, "Invoice - Claude") == snapshot


@pytest.mark.parametrize("prompt", ["/smart-router logs", "Follow-up task"])
def test_followup_timing_separates_navigation_readiness_focus_and_input(
    harness, tasks, monkeypatch, prompt
):
    now = [0.0]
    page = "Invoice - Claude"
    snapshot = json.dumps(
        [
            ["AXWebArea", page, "", "", "", "1", "0"],
            ["AXTextArea", "", "Write your prompt to Claude", "", "", "1", "0"],
        ]
    )

    def native_process(args, **kwargs):
        # Only native macOS transport is external; orchestration and timing remain real.
        operation = Path(args[0]).name
        # Distinct native-operation delays expose misplaced boundaries without fixing call counts.
        now[0] += (
            2
            if operation == "desktop-ui" and args[1] == "snapshot"
            else 5
            if operation == "desktop-pointer"
            else 7
            if operation == "osascript"
            else 0
        )
        output = snapshot if Path(args[0]).name == "desktop-ui" and args[1] == "snapshot" else "123"
        return subprocess.CompletedProcess(args, 0, stdout=output, stderr="")

    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=native_process))
    monkeypatch.setattr(harness.probe, "process", SimpleNamespace(run=native_process))
    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: now[0]))
    with tasks.phase_timing(harness.probe, "logs", "routing") as record:
        tasks.type_followup(harness.probe, prompt, task_page=page, record=record)
    events = [
        json.loads(line)
        for line in (harness.probe.EVIDENCE / "phase-timing.jsonl").read_text().splitlines()
    ]
    elapsed = {event["boundary"]: event["elapsed_seconds"] for event in events}
    boundaries = [
        "navigation-start",
        "navigation-ready",
        "readiness-start",
        "composer-ready",
        "composer-focused",
        "input-start",
        "input-entered",
    ]
    timings = [elapsed[boundary] for boundary in boundaries]
    assert timings == sorted(timings)
    assert all(value >= 0 for value in timings)
    for start, end, minimum in [
        ("navigation-start", "navigation-ready", 2),
        ("readiness-start", "composer-ready", 2),
        ("composer-ready", "composer-focused", 5),
        ("input-start", "input-entered", 7),
    ]:
        assert elapsed[end] - elapsed[start] >= minimum
    assert prompt not in (harness.probe.EVIDENCE / "phase-timing.jsonl").read_text()


@pytest.mark.parametrize("action", ["off", "on", "logs", "logs --id abcd1234"])
@pytest.mark.parametrize("lost_window", ["initial", "visibility-poll"])
def test_completed_command_recovers_vm_restart_without_resubmitting(
    harness, tasks, monkeypatch, action, lost_window
):
    _exercise_command_window_restart(harness, tasks, monkeypatch, action, lost_window)


@pytest.mark.parametrize(
    "defect",
    ["no-restart", "wrong-output", "inference", "other-error", "second-loss", "wrong-page"],
)
def test_command_restart_recovery_preserves_failure_checks(harness, tasks, monkeypatch, defect):
    _exercise_command_window_restart(harness, tasks, monkeypatch, "logs", "initial", defect)


def _exercise_command_window_restart(
    harness,
    tasks,
    monkeypatch,
    action,
    lost_window,
    defect=None,
    reopen_seconds=0,
    probe_deadline=None,
    reopen_visible=True,
    send_seconds=0,
    receipt_at=None,
):
    transcript = harness.root / "session.jsonl"
    transcript.write_text("")
    page = "Invoice - Claude"
    output = "native command complete"
    completed = [
        {
            "type": "system",
            "subtype": "local_command",
            "commandRun": {
                "command": "ug:smart-router",
                "args": action,
            },
            "content": f"<local-command-stdout>{output}</local-command-stdout>",
        }
    ]
    if defect == "inference":
        completed.append({"message": {"model": "real-model"}})
    state = {"submitted": False, "restarts": 0, "reads": 0, "now": 0.0, "reopen_waited": False}
    sends = []
    recoveries = []
    visible = json.dumps(
        [
            ["AXWebArea", page, "", "", "", "1", "0"],
            ["AXStaticText", output, "", "", "", "1", "0"],
        ]
    )

    def send(*args, **kwargs):
        sends.append(action)
        state.update(
            submitted=True, restarts=0 if defect == "no-restart" or lost_window is None else 1
        )
        state["now"] += min(send_seconds, desktop.ui_deadline - state["now"])

    def snapshot(*args, **kwargs):
        if args and args[0] == "pid":
            return "123"
        if not state["submitted"]:
            return "[]"
        if lost_window is None:
            return visible
        state["reads"] += 1
        if lost_window == "visibility-poll" and state["reads"] == 1:
            return json.dumps([["AXWebArea", page, "", "", "", "1", "0"]])
        raise RuntimeError(
            "Unrelated AX error" if defect == "other-error" else "Claude window is unavailable"
        )

    def wait_for(labels, **kwargs):
        if state["submitted"]:
            recoveries.append(labels)
            if reopen_seconds and not state["reopen_waited"]:
                state["reopen_waited"] = True
                state["now"] += min(reopen_seconds, desktop.ui_deadline - state["now"])
        if defect == "wrong-page" and state["submitted"]:
            raise RuntimeError("Timed out waiting for original page")
        return (
            json.dumps([["AXWebArea", page, "", "", "", "1", "0"]])
            if defect == "second-loss" or not reopen_visible
            else visible
        )

    # Native input/AX transport is external; receipt validation and recovery stay real.
    monkeypatch.setattr(tasks, "type_followup", lambda *args, **kwargs: None)
    monkeypatch.setattr(tasks, "pointer_click", send)
    monkeypatch.setitem(
        tasks.session_evidence,
        "read_records",
        lambda _: (
            completed
            if state["submitted"] and (receipt_at is None or state["now"] >= receipt_at)
            else []
        ),
    )
    monkeypatch.setattr(
        tasks,
        "time",
        SimpleNamespace(
            monotonic=lambda: state["now"],
            sleep=lambda seconds: state.__setitem__("now", state["now"] + seconds),
        ),
    )
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        ui=snapshot,
        wait_for=wait_for,
        vm_restarts=lambda: state["restarts"],
        save=harness.probe.save,
    )
    if probe_deadline is not None:
        desktop.probe_deadline = probe_deadline
    if (
        defect
        or not reopen_visible
        or receipt_at is not None
        and probe_deadline is not None
        and receipt_at >= probe_deadline
        or probe_deadline is not None
        and probe_deadline < reopen_seconds
    ):
        with pytest.raises(RuntimeError, match="did not display" if not reopen_visible else None):
            tasks.run_session_command(
                desktop,
                transcript,
                action,
                ["wrong" if defect == "wrong-output" else output],
                task_page=page,
            )
    else:
        tasks.run_session_command(desktop, transcript, action, [output], task_page=page)
        assert json.loads((harness.probe.EVIDENCE / "command-ui.json").read_text()) == json.loads(
            visible
        )
    assert sends == [action]
    events = (harness.probe.EVIDENCE / "phase-timing.jsonl").read_text()
    assert output not in events and f"/smart-router {action}" not in events
    if lost_window is None:
        assert not recoveries
        assert state["now"] == min(receipt_at, probe_deadline)
        return
    if defect in {"no-restart", "wrong-output", "inference", "other-error"}:
        assert not recoveries
    else:
        assert recoveries and all(page in labels for labels in recoveries)
        assert len(recoveries) <= 2
    if reopen_seconds:
        assert state["reopen_waited"]
        assert state["now"] == (
            probe_deadline
            if probe_deadline is not None
            else reopen_seconds + (lost_window == "visibility-poll")
        )


@pytest.mark.parametrize("restart_before_continue", [False, True])
def test_initial_onboarding_waits_for_delayed_continue_even_after_restart(
    harness, tasks, monkeypatch, restart_before_continue
):
    state = {"reads": 0, "markers": 0, "accepted": False, "now": 0.0}
    ready = json.dumps([["AXWebArea", "New task - Claude", "", "", "", "1", "0"]])
    welcome = json.dumps([["AXButton", "Continue", "", "", "", "1", "0"]])

    def ui(operation, *args, **kwargs):
        if operation == "click":
            assert args[0] == "Continue"
            state["accepted"] = True
            return welcome
        state["reads"] += 1
        if restart_before_continue and state["reads"] == 2:
            state["markers"] = 1
            raise RuntimeError("Claude window is unavailable")
        return welcome if state["reads"] >= 4 else ready

    def open_cowork():
        assert state["accepted"], "Initial task UI cannot prove gateway onboarding was accepted"
        return ready

    clock = SimpleNamespace(
        monotonic=lambda: state["now"],
        sleep=lambda seconds: state.__setitem__("now", state["now"] + seconds),
    )
    monkeypatch.setattr(tasks, "time", clock)
    monkeypatch.setattr(harness.probe, "time", clock)
    monkeypatch.setattr(harness.probe, "ui", ui)
    monkeypatch.setattr(harness.probe, "vm_restarts", lambda: state["markers"])
    monkeypatch.setattr(harness.probe, "vm_restart_checkpoint", lambda: None)
    monkeypatch.setattr(harness.probe, "open_cowork", open_cowork)
    monkeypatch.setattr(harness.probe, "select_model", lambda *args: "expected model")
    report = {}
    tasks.prepare_desktop(harness.probe, report, "expected model", True)
    assert state["accepted"] and state["reads"] >= 4
    assert report["initialModel"] == "expected model"


@pytest.mark.parametrize("start_error", [True, False])
def test_inference_uncertain_start_does_not_adopt_unproven_old_response(
    harness, tasks, monkeypatch, start_error
):
    state = {"markers": 0, "starts": 0}
    old_response = json.dumps(
        [
            ["AXWebArea", "Old task - Claude", "", "", "", "1", "0"],
            ["AXStaticText", "Claude responded: 48213", "", "", "", "1", "0"],
            ["AXStaticText", "Claude finished the response", "", "", "", "1", "0"],
        ]
    )

    def ui(operation, *args, **kwargs):
        if operation == "click":
            assert args[0] == "Start task"
            state["starts"] += 1
            if start_error:
                state["markers"] = 1
                raise RuntimeError("Claude window is unavailable")
        if operation == "snapshot":
            state["markers"] = 1
        return old_response

    # Native input preparation has separate full-value/context regression coverage.
    monkeypatch.setattr(tasks, "prepare_task_input", lambda *args: None)
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        PROMPT="private inference input",
        ui=ui,
        vm_restarts=lambda: state["markers"],
    )
    report = {}
    with pytest.raises(RuntimeError, match="not identified before"):
        tasks.run_inference(desktop, report, "expected model")
    assert state["starts"] == 1 and "taskPage" not in report
    timing = harness.probe.EVIDENCE / "phase-timing.jsonl"
    events = timing.read_text() if timing.exists() else ""
    assert ("submission-uncertain" in events) == start_error
    assert desktop.PROMPT not in events
    assert not (harness.probe.EVIDENCE / "task-page-ui.json").exists()


@pytest.mark.parametrize(
    "boundary",
    [
        "context-loss",
        "final-readiness",
        "during-verification",
        "partial-final-draft",
        "pid-relaunch",
        "pid-swap",
    ],
)
def test_command_real_composer_readiness_recovers_restart_before_typing(
    harness, tasks, monkeypatch, boundary
):
    page = "Invoice - Claude"
    text = "/smart-router logs"
    state = {
        "reads": 0,
        "markers": 0,
        "input": "",
        "typed": 0,
        "now": 0.0,
        "draft_reads": 0,
        "faulted": False,
    }

    def native(args, **kwargs):
        if Path(args[0]).name == "desktop-ui":
            if args[1] == "pid":
                pid = "456" if state["faulted"] else "123"
                if (
                    boundary in {"pid-relaunch", "pid-swap"}
                    and state["typed"]
                    and not state["faulted"]
                ):
                    state["faulted"] = True
                    if boundary == "pid-relaunch":
                        state.update(markers=1, input=text[:4])
                return subprocess.CompletedProcess(args, 0, stdout=pid, stderr="")
            assert args[1] == "snapshot"
            state["reads"] += 1
            if state["typed"]:
                state["draft_reads"] += 1
            fault = not state["faulted"] and (
                boundary == "context-loss"
                and state["reads"] == 2
                or boundary in {"final-readiness", "partial-final-draft"}
                and state["typed"]
                or boundary == "during-verification"
                and state["draft_reads"] == 2
            )
            if fault:
                state.update(markers=1, faulted=True)
                if boundary in {"during-verification", "partial-final-draft"}:
                    state["input"] = text[:4]
            current = "New task - Claude" if fault and boundary == "context-loss" else page
            snapshot = json.dumps(
                [
                    ["AXWebArea", current, "", "", "", "1", "0"],
                    ["AXTextArea", "", "Write your prompt to Claude", state["input"], "", "1", "0"],
                    ["AXButton", "Send message", "", "", "", "1", "0"],
                ]
            )
            return subprocess.CompletedProcess(args, 0, stdout=snapshot, stderr="")
        if args[0] == "/usr/bin/osascript":
            state.update(input=text, typed=state["typed"] + 1)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    clock = SimpleNamespace(
        monotonic=lambda: state["now"],
        sleep=lambda seconds: state.__setitem__("now", state["now"] + seconds),
    )
    monkeypatch.setattr(tasks, "time", clock)
    monkeypatch.setattr(harness.probe, "time", clock)
    monkeypatch.setattr(tasks, "process", SimpleNamespace(run=native))
    monkeypatch.setattr(harness.probe, "process", SimpleNamespace(run=native))
    monkeypatch.setattr(harness.probe, "vm_restarts", lambda: state["markers"])
    monkeypatch.setattr(harness.probe, "vm_restart_checkpoint", lambda: None)
    recovery = tasks.VmRestartRecovery(harness.probe, deadline=60, page=page)
    if boundary == "pid-swap":
        with pytest.raises(RuntimeError, match="process changed while verifying"):
            tasks.prepare_command_input(harness.probe, "logs", "logs", page, recovery)
        assert state["markers"] == 0 and recovery.recoveries == 0
        assert state["typed"] == 1 and state["input"] == text
        return
    prepared_pid = tasks.prepare_command_input(harness.probe, "logs", "logs", page, recovery)
    assert recovery.recoveries == (boundary != "final-readiness")
    assert state["typed"] == (
        2 if boundary in {"during-verification", "partial-final-draft", "pid-relaunch"} else 1
    )
    assert state["input"] == text and recovery.deadline == 60
    assert not recovery.new_restart()
    if boundary == "pid-relaunch":
        assert prepared_pid == "456"


@pytest.mark.parametrize("operation", ["inference", "task"])
def test_pre_start_restart_verified_draft_does_not_poison_original_observation(
    harness, tasks, monkeypatch, operation
):
    state = {"markers": 0, "input": "", "starts": 0, "model": "expected model", "restored": []}
    prompt = "private inference input"
    page = "Original task - Claude"
    transcript = harness.root / "session.jsonl"
    transcript.write_text("{}\n")

    def snapshot():
        return json.dumps(
            [
                [
                    "AXWebArea",
                    page if state["starts"] else "New task - Claude",
                    "",
                    "",
                    "",
                    "1",
                    "0",
                ],
                ["AXTextArea", "", "Write your prompt to Claude", state["input"], "", "1", "0"],
                ["AXPopUpButton", "", f"Model: {state['model']}", "", "", "1", "0"],
                ["AXStaticText", "Claude responded: 48213", "", "", "", "1", "0"],
                ["AXStaticText", "Claude finished the response", "", "", "", "1", "0"],
            ]
        )

    def ui(action, *args, **kwargs):
        if action == "type":
            state["input"] = args[1]
        elif action == "click":
            assert state["model"] == "expected model"
            state["starts"] += 1
        return snapshot()

    def wait(label, **kwargs):
        if label == "Start task" and not state["markers"]:
            state.update(markers=1, model="reset model")
        return snapshot()

    def restore_model(snapshot, model):
        state["restored"].append(model)
        state["model"] = model

    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        PROMPT=prompt,
        ui=ui,
        wait_for=wait,
        vm_restarts=lambda: state["markers"],
        select_model=restore_model,
        save=harness.probe.save,
    )
    monkeypatch.setattr(tasks, "runtime_task", lambda task, root: task)
    monkeypatch.setattr(
        tasks, "inspect_sessions", lambda *args: {"status": "passed", "transcript": str(transcript)}
    )
    report = {}
    if operation == "inference":
        tasks.run_inference(desktop, report, "expected model")
    else:
        tasks.run_task(
            desktop,
            {"capability": "skill", "prompt": prompt, "modelLabel": "expected model"},
            report,
        )
        assert report["passed"]
    assert state["starts"] == 1 and report["taskPage"] == page
    assert state["restored"] == ["expected model"]


def test_preflight_acknowledges_only_the_checkpoint_actually_verified(harness, tasks, monkeypatch):
    page = "New task - Claude"
    state = {"markers": 0}
    snapshot = json.dumps(
        [
            ["AXWebArea", page, "", "", "", "1", "0"],
            ["AXTextArea", "", "Write your prompt to Claude", "private draft", "", "1", "0"],
        ]
    )
    desktop = SimpleNamespace(
        ui=lambda *args: snapshot,
        wait_for=lambda *args, **kwargs: snapshot,
        vm_restarts=lambda: state["markers"],
        save=harness.probe.save,
    )
    recovery = tasks.VmRestartRecovery(desktop, page=page)
    state["markers"] = 1
    verify = tasks.verify_prepared_input

    def verify_then_restart(*args):
        verify(*args)
        state["markers"] = 2

    monkeypatch.setattr(tasks, "verify_prepared_input", verify_then_restart)
    with pytest.raises(tasks.RestartedTaskPage, match="binding the prepared input process"):
        tasks.finish_input_preparation(
            desktop,
            recovery,
            "private draft",
            followup=False,
            recovered=False,
            capture=False,
            snapshot_name="draft.json",
        )
    assert recovery.markers == 0 and recovery.new_restart()


@pytest.mark.parametrize("read_error", ["generic", "timeout"])
def test_mcp_permission_read_retries_without_replaying_allow_or_renewing_deadline(
    harness, tasks, monkeypatch, read_error
):
    state = {"starts": 0, "allows": 0, "reads": 0, "now": 0.0}
    transcript = harness.root / "session.jsonl"
    transcript.write_text("{}\n")
    budgets = []

    def ui(action, *args, **kwargs):
        budgets.append(desktop.ui_deadline)
        if action == "click":
            if args[0] == "Start task":
                state["starts"] += 1
            else:
                assert args[0] == "Allow once"
                state["allows"] += 1
        if action == "snapshot" and state["starts"]:
            state["reads"] += 1
            if state["reads"] == 2:
                state["now"] += 2
                if read_error == "timeout":
                    raise subprocess.TimeoutExpired("snapshot", 2)
                raise RuntimeError("desktop-ui snapshot failed with transient AX status")
        page = "Original task - Claude" if state["starts"] else "New task - Claude"
        rows = [["AXWebArea", page, "", "", "", "1", "0"]]
        if state["starts"] and not state["allows"]:
            rows.append(["AXButton", "Allow once", "", "", "", "1", "0"])
        return json.dumps(rows)

    monkeypatch.setattr(
        tasks,
        "time",
        SimpleNamespace(
            monotonic=lambda: state["now"],
            sleep=lambda seconds: state.__setitem__("now", state["now"] + seconds),
        ),
    )
    monkeypatch.setattr(tasks, "runtime_task", lambda task, root: task)
    monkeypatch.setattr(
        tasks,
        "inspect_sessions",
        lambda *args: {
            "status": "passed" if state["allows"] else "pending",
            "transcript": str(transcript),
        },
    )
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        ui=ui,
        wait_for=lambda *args, **kwargs: "[]",
        vm_restarts=lambda: 0,
        save=harness.probe.save,
    )
    report = {}
    tasks.run_task(desktop, {"capability": "mcp", "prompt": "private draft"}, report, deadline=10)
    assert report["passed"] and report["toolPermission"] == "Allow once"
    assert state["starts"] == state["allows"] == 1
    assert state["now"] == 5 and set(budgets) == {10}


def test_mcp_permission_restart_navigation_failure_is_not_swallowed(harness, tasks):
    state = {"markers": 0}

    def ui(*args, **kwargs):
        state["markers"] = 1
        raise RuntimeError("Claude window is unavailable")

    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        ui=ui,
        wait_for=lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError("Original task is ambiguous")
        ),
        vm_restarts=lambda: state["markers"],
    )
    recovery = tasks.VmRestartRecovery(desktop, page="Original task - Claude")
    with recovery.budget(), pytest.raises(RuntimeError, match="Original task is ambiguous"):
        tasks.approve_tool_permission(desktop, {}, recovery)


@pytest.mark.parametrize("lost_window", ["initial", "visibility-poll"])
@pytest.mark.parametrize("probe_deadline", [None, 30])
def test_completed_command_reopen_can_outlast_render_window_with_fixed_outer_budget(
    harness, tasks, monkeypatch, lost_window, probe_deadline
):
    _exercise_command_window_restart(
        harness,
        tasks,
        monkeypatch,
        "logs",
        lost_window,
        reopen_seconds=61,
        probe_deadline=probe_deadline,
    )


def test_command_recovery_does_not_renew_a_started_render_window(harness, tasks, monkeypatch):
    _exercise_command_window_restart(
        harness,
        tasks,
        monkeypatch,
        "logs",
        "visibility-poll",
        reopen_seconds=61,
        reopen_visible=False,
    )


@pytest.mark.parametrize("owner_seconds", [30, 900])
@pytest.mark.parametrize("new_markers", [False, True])
def test_reopen_episode_uses_existing_vm_grace_without_renewal(
    harness, tasks, monkeypatch, owner_seconds, new_markers
):
    state = {"markers": 0, "now": 0.0, "waits": 0}
    seen_budgets = []

    def unavailable(*args, **kwargs):
        state["waits"] += 1
        seen_budgets.append(desktop.ui_deadline)
        state["now"] += min(30, desktop.ui_deadline - state["now"])
        if new_markers:
            state["markers"] += 1
        raise RuntimeError("Claude window is unavailable")

    monkeypatch.setattr(
        tasks,
        "time",
        SimpleNamespace(
            monotonic=lambda: state["now"],
            sleep=lambda seconds: state.__setitem__("now", state["now"] + seconds),
        ),
    )
    desktop = SimpleNamespace(
        EVIDENCE=harness.probe.EVIDENCE,
        wait_for=unavailable,
        VM_RESTART_GRACE_SECONDS=harness.probe.VM_RESTART_GRACE_SECONDS,
        vm_restarts=lambda: state["markers"],
    )
    recovery = tasks.VmRestartRecovery(
        desktop, deadline=owner_seconds, page="Original task - Claude"
    )
    state["markers"] = 1
    with pytest.raises(RuntimeError, match="operation deadline") as failure:
        recovery.reopen(RuntimeError("Claude window is unavailable"))
    assert "Claude window is unavailable" in str(failure.value.__cause__)
    assert state["now"] == min(owner_seconds, harness.probe.VM_RESTART_GRACE_SECONDS)
    assert set(seen_budgets) == {state["now"]}
    assert recovery.deadline == owner_seconds


@pytest.mark.parametrize("probe_deadline", [50, 200])
def test_command_receipt_budget_starts_after_single_send_attempt(
    harness, tasks, monkeypatch, probe_deadline
):
    _exercise_command_window_restart(
        harness,
        tasks,
        monkeypatch,
        "logs",
        None,
        probe_deadline=probe_deadline,
        send_seconds=20,
        receipt_at=70,
    )
