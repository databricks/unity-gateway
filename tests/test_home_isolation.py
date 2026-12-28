"""The unit tests never use the developer's own home folder."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import home_isolation

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(home_isolation.HOME is None, reason="a live run keeps the real home folder")
def test_this_run_uses_the_temporary_home():
    assert Path.home() == home_isolation.HOME


def test_a_test_that_writes_to_every_agent_config_leaves_the_real_home_alone(tmp_path):
    """Even without the fixtures in tests/conftest.py, and for a program the test starts."""
    real = tmp_path / "real-home"
    real.mkdir()
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_writes.py").write_text(
        """
import subprocess, sys
from pathlib import Path
from ucode.agents import TOOL_SPECS
from ucode.config_io import APP_DIR

def test_writes():
    paths = [spec[key] for spec in TOOL_SPECS.values() for key in ("config_path", "backup_path")]
    for path in [*paths, APP_DIR / "state.json"]:
        assert path.is_relative_to(Path.home())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("test")
    child = "from pathlib import Path; (Path.home() / 'child').write_text('test')"
    subprocess.run([sys.executable, "-c", child], check=True)
    assert (Path.home() / "child").exists()
"""
    )
    env = {**os.environ, "HOME": str(real), "USERPROFILE": str(real), "PYTHONPATH": str(ROOT)}
    env.update(CLAUDE_CONFIG_DIR=str(real / ".claude"), CODEX_HOME=str(real / ".codex"))
    env.pop("UCODE_TEST_WORKSPACE", None)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "tests.home_isolation",
            "-p",
            "no:cacheprovider",
        ]
        + [str(suite), "--rootdir", str(suite)],
        env=env,
        cwd=suite,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert list(real.iterdir()) == []


def test_a_live_run_keeps_its_home():
    environ = {"UCODE_TEST_WORKSPACE": "https://example.databricks.com", "HOME": "/home/me"}

    assert home_isolation.use_temporary_home(environ) is None
    assert environ["HOME"] == "/home/me"
