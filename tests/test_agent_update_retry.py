"""Exercise npm version resolution through a temporary command."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from tests.conftest import write_fake_executable


def test_version_lookup_recovers_from_timeout(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    write_fake_executable(
        tmp_path,
        "npm",
        f"""
import time
attempts = Path({str(attempts)!r})
count = int(attempts.read_text()) + 1 if attempts.exists() else 1
attempts.write_text(str(count))
if count == 1:
    print('registry secret must not leak', flush=True)
    print('registry secret must not leak', file=sys.stderr, flush=True)
    time.sleep(5)
print(json.dumps(['0.44.1', '0.45.0']))
""",
    )
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ.get("PATH", "")}
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from ucode.agent_updates import published_versions; print(published_versions('example', _timeout=3))",
        ],
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=True,
    )
    assert result.stdout.strip() == "['0.44.1', '0.45.0']"
    assert attempts.read_text() == "2"
    assert result.stderr
    assert "registry secret must not leak" not in result.stderr


def test_version_lookup_stops_after_two_timeouts(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    write_fake_executable(
        tmp_path,
        "npm",
        f"""
import time
attempts = Path({str(attempts)!r})
count = int(attempts.read_text()) + 1 if attempts.exists() else 1
attempts.write_text(str(count))
time.sleep(5)
""",
    )
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ.get("PATH", "")}
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from ucode.agent_updates import published_versions; print(published_versions('example', _timeout=3))",
        ],
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=True,
    )
    assert result.stdout.strip() == "[]"
    assert attempts.read_text() == "2"
    assert result.stderr


def test_version_lookup_reports_failure_without_leaking_output(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    write_fake_executable(
        tmp_path,
        "npm",
        f"""
attempts = Path({str(attempts)!r})
count = int(attempts.read_text()) + 1 if attempts.exists() else 1
attempts.write_text(str(count))
print('registry secret must not leak', file=sys.stderr)
sys.exit(1)
""",
    )
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ.get("PATH", "")}
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from ucode.agent_updates import published_versions; print(published_versions('example'))",
        ],
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=True,
    )
    assert result.stdout.strip() == "[]"
    assert attempts.read_text() == "1"
    assert "registry secret must not leak" not in result.stderr
    assert result.stderr
