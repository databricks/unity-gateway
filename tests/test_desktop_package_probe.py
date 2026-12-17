"""Package-probe diagnostics expose fixed phases, never arbitrary stderr."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

from ucode.agents.desktop.claude import (
    _DESKTOP_PACKAGE_PROBE_PHASES,
    _desktop_package_probe_diagnostics,
    _desktop_package_probe_timeout,
)


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        (None, "not-observed"),
        ("", "not-observed"),
        ("unrelated sensitive error", "not-observed"),
        ("UG_DESKTOP_PROBE_PHASE=unrecognized-sensitive-value", "not-observed"),
        ("prefix UG_DESKTOP_PROBE_PHASE=query-packages", "not-observed"),
        ("UG_DESKTOP_PROBE_PHASE=query-packages suffix", "not-observed"),
        ("UG_DESKTOP_PROBE_PHASE=query-packages\r\n", "query-packages"),
        ("UG_DESKTOP_PROBE_PHASE=query-manifest\n", "query-manifest"),
        (b"UG_DESKTOP_PROBE_PHASE=check-executable\r\n", "check-executable"),
        (
            b"UG_DESKTOP_PROBE_PHASE=query-packages\r\n"
            b"UG_DESKTOP_PROBE_PHASE=query-manifest\r\nprivate-\xff-value",
            "query-manifest",
        ),
    ],
)
def test_probe_phase_is_bounded_and_uses_last_observed_marker(stderr, expected):
    assert _desktop_package_probe_diagnostics(stderr)[0] == expected


def test_probe_phase_survives_real_subprocess_timeout():
    with pytest.raises(subprocess.TimeoutExpired) as captured:
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, time; "
                "print('UG_DESKTOP_PROBE_PHASE=query-manifest', file=sys.stderr, flush=True); "
                "time.sleep(30)",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    error = _desktop_package_probe_timeout(captured.value.stderr)
    assert "reading the Claude package manifest" in str(error)
    assert "Desktop package probe phase: query-manifest" in str(error)


def test_non_timeout_error_keeps_real_error_ahead_of_diagnostic_markers():
    stderr = "UG_DESKTOP_PROBE_PHASE=query-manifest\n" * 30 + "Appx service unavailable"
    phase, detail = _desktop_package_probe_diagnostics(stderr)
    assert phase == "query-manifest"
    assert detail == "Appx service unavailable"
    assert (
        _desktop_package_probe_diagnostics("UG_DESKTOP_PROBE_PHASE=private-value")[1]
        == "No error details returned"
    )
    assert len(_desktop_package_probe_diagnostics("x" * 600)[1]) == 500


@pytest.mark.parametrize("phase", _DESKTOP_PACKAGE_PROBE_PHASES)
def test_every_timeout_phase_reaches_windows_artifact_capture(phase):
    source = (Path(__file__).parents[1] / "scripts/cowork-inference/diagnostics.ps1").read_text()
    pattern = re.search(r"\$Line -notmatch '([^']+)'", source)
    assert pattern is not None
    error = _desktop_package_probe_timeout(f"UG_DESKTOP_PROBE_PHASE={phase}\n")
    captured = re.search(pattern[1], str(error))
    assert captured is not None
    assert captured[1] == phase
