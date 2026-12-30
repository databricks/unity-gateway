"""Privacy and failure-artifact checks for Copilot app lifecycle evidence."""

import json
import subprocess
import sys
import time
from pathlib import Path

from tests.integration.utils.copilot_app import AppDesktop


class ArtifactSession:
    def __init__(self, path, *, fail_lifecycle=False):
        self.artifacts = path / "test_ug_configure_copilot_app_adds_databricks_models"
        self.artifacts.mkdir()
        self.home = path / "home"
        self.fail_lifecycle = fail_lifecycle
        self.attempted = []

    def record(self, name, value):
        self.attempted.append(name)
        if name == "copilot-app-lifecycle.json" and self.fail_lifecycle:
            raise OSError("artifact unavailable")
        (self.artifacts / name).write_text(json.dumps(value))

    def redact(self, text):
        return text


class Process:
    pid = 123
    returncode = None

    def poll(self):
        return self.returncode


class DesktopForArtifactCheck(AppDesktop):
    def __init__(self, session):
        super().__init__(session, "1.8.0")
        self.platform = "darwin"
        self.launched = [Process()]
        self.client = Path(sys.executable)

    def ui_pid(self):
        return 123

    def screenshot(self, name):
        pass

    def _stop(self):
        self._observe("quit", pids=[123])
        self.launched[0].returncode = -15


def test_ax_failure_metadata_reaches_artifact_without_private_labels(tmp_path):
    desktop = DesktopForArtifactCheck(ArtifactSession(tmp_path))
    desktop._observe("launch", pid=123, app_version="1.8.0")
    result = subprocess.CompletedProcess(
        [],
        0,
        stdout="private user label",
        stderr=(
            'AX diagnostics: {"ax_trusted": true, "windowserver_windows": 0, '
            '"private": "private account name"}\n'
            "AX error: private app contents\n"
        ),
    )
    desktop._observe_mac_tree(time.monotonic(), 123, result, None)
    desktop.__exit__(AssertionError, AssertionError("original failure"), None)

    artifact = (desktop.session.artifacts / "copilot-app-lifecycle.json").read_text()
    evidence = json.loads(artifact)
    for leaked in ("private user label", "private account name", "private app contents"):
        assert leaked not in artifact
    assert evidence["test_id"] == desktop.session.artifacts.name
    assert evidence["app_version"] == "1.8.0"
    events = {event["event"]: event for event in evidence["events"]}
    assert {"launch", "tree", "before_cleanup", "quit", "exit"} <= events.keys()
    assert events["before_cleanup"]["processes"] == [{"pid": 123, "returncode": None}]
    assert evidence["processes"] == [{"pid": 123, "returncode": -15}]
    tree = events["tree"]
    assert tree["pid"] == 123
    assert tree["helper_returncode"] == 0
    assert tree["ax_trusted"] is True
    assert tree["windowserver_windows"] == 0
    assert tree["windowserver_onscreen_windows"] is None
    assert tree["ax_error_count"] == 1
    assert events["exit"]["error_type"] == "AssertionError"


def test_artifact_write_failure_does_not_replace_original_failure(tmp_path):
    desktop = DesktopForArtifactCheck(ArtifactSession(tmp_path, fail_lifecycle=True))
    try:
        raise AssertionError("original failure")
    except AssertionError as error:
        assert desktop.__exit__(type(error), error, error.__traceback__) is None
    assert "copilot-app-lifecycle.json" in desktop.session.attempted


def test_tree_records_real_helper_exit(tmp_path):
    desktop = DesktopForArtifactCheck(ArtifactSession(tmp_path))
    desktop.tree()
    desktop.__exit__(AssertionError, AssertionError("original failure"), None)
    artifact = json.loads((desktop.session.artifacts / "copilot-app-lifecycle.json").read_text())
    tree = next(event for event in artifact["events"] if event["event"] == "tree")
    assert tree["pid"] == 123
    assert tree["helper_returncode"] is not None


def test_timed_out_helper_retains_partial_ax_metadata(tmp_path):
    desktop = DesktopForArtifactCheck(ArtifactSession(tmp_path))
    error = subprocess.TimeoutExpired(
        ["ax"], 60, stderr=b'AX diagnostics: {"ax_trusted": true, "windowserver_windows": 0}\n'
    )
    desktop._observe_mac_tree(time.monotonic(), 123, error, "TimeoutExpired")
    desktop.__exit__(AssertionError, AssertionError("original failure"), None)
    artifact = json.loads((desktop.session.artifacts / "copilot-app-lifecycle.json").read_text())
    tree = next(event for event in artifact["events"] if event["event"] == "tree")
    assert tree["error_type"] == "TimeoutExpired"
    assert tree["helper_returncode"] is None
    assert tree["ax_trusted"] is True
    assert tree["windowserver_windows"] == 0


def test_malformed_ax_metadata_is_recorded_without_raw_stderr(tmp_path):
    desktop = DesktopForArtifactCheck(ArtifactSession(tmp_path))
    result = subprocess.CompletedProcess([], 1, stdout="", stderr="AX diagnostics: private value")
    desktop._observe_mac_tree(time.monotonic(), 321, result, None)
    desktop.__exit__(AssertionError, AssertionError("original failure"), None)
    artifact = (desktop.session.artifacts / "copilot-app-lifecycle.json").read_text()
    assert "private value" not in artifact
    tree = next(event for event in json.loads(artifact)["events"] if event["event"] == "tree")
    assert tree["metadata_invalid"] is True
    assert tree["helper_returncode"] == 1
