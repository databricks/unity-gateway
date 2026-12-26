"""Component checks for folder diagnostics; native focus sampling still requires macOS."""

import json
import runpy
import subprocess
from pathlib import Path

import pytest

DIAGNOSTICS = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/cowork-inference/macos/diagnostics.py")
)


class FolderEvidenceDesktop:
    """Control only the external Accessibility boundary, not the collector."""

    def __init__(self, evidence, response):
        self.evidence = evidence
        self.response = response
        self.calls = []

    def ui(self, *args, timeout):
        self.calls.append((args, timeout))
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response

    def save(self, name, text):
        (self.evidence / name).write_text(text)


@pytest.mark.parametrize("focused", [True, False, None])
def test_folder_navigation_artifact_keeps_only_bounded_state(tmp_path, focused):
    response = {
        "appActive": True,
        "goToSheet": True,
        "pathFieldPresent": True,
        "pathFieldFocused": focused,
        "pickerReady": False,
        "selectedRows": 1,
        "sheetCount": 1_000_000,
        "prompt": "private prompt",
        "path": "/private/fixture-folder",
    }
    desktop = FolderEvidenceDesktop(tmp_path, json.dumps(response))
    DIAGNOSTICS["capture_folder_navigation"](desktop, "/private/fixture-folder", "before-confirm")
    assert desktop.calls == [(("folder-state", "/private/fixture-folder"), 3)]
    artifact = (tmp_path / "folder-before-confirm.json").read_text()
    state = json.loads(artifact)
    assert state["captureStatus"] == "available"
    assert state["pathFieldFocused"] is focused
    assert state["selectedRows"] == 1
    assert state["sheetCount"] == 100
    assert state["stage"] == "before-confirm"
    assert state["at"]
    assert state["requestId"] is None and state["sessionId"] is None
    assert "private prompt" not in artifact and "/private/fixture-folder" not in artifact


@pytest.mark.parametrize(
    "response",
    [
        RuntimeError("private native error"),
        subprocess.TimeoutExpired(["native-driver"], 3),
        "not JSON",
        "[]",
        '{"pathFieldFocused": "private value", "sheetCount": true}',
    ],
)
def test_unavailable_folder_capture_does_not_interrupt_caller(tmp_path, response):
    desktop = FolderEvidenceDesktop(tmp_path, response)
    DIAGNOSTICS["capture_folder_navigation"](
        desktop, "/private/fixture-folder", "picker-wait-finished"
    )
    assert desktop.calls == [(("folder-state", "/private/fixture-folder"), 3)]
    artifact = (tmp_path / "folder-picker-wait-finished.json").read_text()
    assert json.loads(artifact)["captureStatus"] == "unavailable"
    assert "private" not in artifact


def test_folder_capture_preserves_probe_stop(tmp_path):
    desktop = FolderEvidenceDesktop(tmp_path, DIAGNOSTICS["ProbeStopped"]())
    with pytest.raises(DIAGNOSTICS["ProbeStopped"]):
        DIAGNOSTICS["capture_folder_navigation"](
            desktop, "/private/fixture-folder", "before-confirm"
        )
    assert desktop.calls == [(("folder-state", "/private/fixture-folder"), 3)]


def test_folder_evidence_write_failure_is_nonfatal(tmp_path):
    desktop = FolderEvidenceDesktop(tmp_path / "missing-directory", "{}")
    DIAGNOSTICS["capture_folder_navigation"](desktop, "/private/fixture-folder", "after-confirm")
    assert desktop.calls == [(("folder-state", "/private/fixture-folder"), 3)]
