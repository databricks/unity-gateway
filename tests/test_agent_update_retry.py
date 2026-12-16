"""Tests for npm version lookup retries and diagnostics."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import write_fake_executable
from ucode.agent_updates import _published_versions


class FakeRunner:
    def __init__(self, *outcomes: subprocess.CompletedProcess[str] | Exception) -> None:
        self.outcomes = outcomes
        self.calls = 0

    def __call__(self, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        outcome = self.outcomes[self.calls]
        self.calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_version_lookup_recovers_from_timeout(capsys: pytest.CaptureFixture[str]) -> None:
    timeout = subprocess.TimeoutExpired("npm", 15, output="secret", stderr="secret")
    success = subprocess.CompletedProcess(["npm"], 0, stdout='["0.44.1", "0.45.0"]', stderr="")
    runner = FakeRunner(timeout, success)

    assert _published_versions("example", runner) == ["0.44.1", "0.45.0"]
    assert runner.calls == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "timed out" in captured.err
    assert "secret" not in captured.err


def test_version_lookup_stops_after_two_timeouts(capsys: pytest.CaptureFixture[str]) -> None:
    runner = FakeRunner(subprocess.TimeoutExpired("npm", 15), subprocess.TimeoutExpired("npm", 15))

    assert _published_versions("example", runner) == []
    assert runner.calls == 2
    assert capsys.readouterr().err.count("timed out") == 2


def test_version_lookup_reports_failure_without_leaking_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = FakeRunner(subprocess.CompletedProcess(["npm"], 1, stdout="secret", stderr="secret"))

    assert _published_versions("example", runner) == []
    assert runner.calls == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert "status 1" in captured.err
    assert "secret" not in captured.err


def test_no_eligible_version_warning_names_package_and_ceiling(tmp_path: Path) -> None:
    write_fake_executable(tmp_path, "npm", "print(json.dumps(['0.45.0', '0.46.0']))\n")
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ.get("PATH", "")}
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from ucode.agent_updates import latest_version_below; "
            "print(latest_version_below('@google/gemini-cli', (0, 45, 0)))",
        ],
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )
    assert result.stdout.strip() == "None"
    assert "@google/gemini-cli" in result.stderr
    assert "0.45.0" in result.stderr
