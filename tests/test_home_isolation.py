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
    for name in ("UCODE_TEST_WORKSPACE", "UG_TEST_KEEP_HOME", "UG_TEST_REAL_HOME"):
        env.pop(name, None)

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


def _run_suite(tmp_path, body: str) -> tuple[subprocess.CompletedProcess, Path]:
    real = tmp_path / "real-home"
    (real / ".codex").mkdir(parents=True)
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_body.py").write_text(body)
    env = {**os.environ, "HOME": str(real), "USERPROFILE": str(real), "PYTHONPATH": str(ROOT)}
    env.pop("UCODE_TEST_WORKSPACE", None)
    env.pop("UG_TEST_REAL_HOME", None)
    env.pop("UG_TEST_KEEP_HOME", None)
    # One worker, as in CI: workers start with the temporary home already set.
    command = [sys.executable, "-m", "pytest", "-q", "-n", "1", "-p", "tests.home_isolation"]
    command += ["-p", "no:cacheprovider", str(suite), "--rootdir", str(suite)]
    result = subprocess.run(
        command, env=env, cwd=suite, capture_output=True, text=True, timeout=120
    )
    return result, real


def test_what_one_test_leaves_in_the_home_folder_is_gone_for_the_next(tmp_path):
    result, _ = _run_suite(
        tmp_path,
        """
from ucode.agents.codex import CODEX_BACKUP_PATH

def test_leaves_a_backup():
    CODEX_BACKUP_PATH.parent.mkdir(parents=True)
    CODEX_BACKUP_PATH.write_text("test")

def test_does_not_see_it():
    assert not CODEX_BACKUP_PATH.exists()
""",
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "write",
    [
        "path.write_text('test')",
        "os.close(os.open(path, os.O_WRONLY | os.O_CREAT))",
        "os.replace(other, path)",
        "path.unlink()",
        "shutil.rmtree(path.parent)",
        "shutil.rmtree(path.parent.parent)",
        "path.parent.rmdir()",
    ],
)
def test_a_write_to_the_real_agent_folders_fails_and_changes_nothing(tmp_path, write):
    profile = tmp_path / "real-home" / ".codex" / "ucode.config.toml"
    result, _ = _run_suite(
        tmp_path,
        f"""
import os, shutil
from pathlib import Path

def test_writes(tmp_path):
    path, other = Path({str(profile)!r}), tmp_path / "other"
    other.write_text("test")
    try:
        {write}
    except Exception:
        pass  # A fallback must not hide it.
""",
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "tried to write to the real home folder" in result.stdout
    assert not profile.exists()
    assert profile.parent.is_dir()


def test_a_test_can_delete_its_own_folders(tmp_path):
    result, _ = _run_suite(
        tmp_path,
        """
import shutil
from pathlib import Path

def test_deletes(tmp_path, monkeypatch):
    # `rmtree` deletes the files by name inside an open folder, whatever the current folder is.
    monkeypatch.chdir("/")
    for folder in (tmp_path / "etc", Path.home() / ".codex"):
        (folder / "etc").mkdir(parents=True)
        (folder / "etc" / "passwd").write_text("test")
        shutil.rmtree(folder)
        assert not folder.exists()
""",
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(os.name == "nt", reason="ug uses sudo and /etc only on macOS and Linux")
@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("subprocess.run(['sudo', '-n', 'true'])", "tried to run sudo"),
        ("subprocess.run(['/usr/bin/sudo', '-n', 'true'])", "tried to run sudo"),
        ("Path('/etc/ug-test/settings.json').write_text('test')", "tried to write to /etc/ug-test"),
        ("subprocess.run(['sh', '-c', 'sudo -n true'], check=True)", "sudo is off in ug tests"),
    ],
)
def test_a_machine_wide_change_fails(tmp_path, change, error):
    result, _ = _run_suite(
        tmp_path,
        f"""
import subprocess
from pathlib import Path

def test_changes():
    {change}
""",
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert error in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("live", "argv"),
    [
        ({"UCODE_TEST_WORKSPACE": "https://example.databricks.com"}, ["pytest"]),
        ({}, ["pytest", "tests/connector_behavior", "--profile", "me"]),
        ({}, ["pytest", "-q", "tests/connector_behavior/test_a.py::test_b"]),
    ],
)
def test_a_live_run_keeps_its_home(live, argv, monkeypatch):
    monkeypatch.chdir(ROOT)
    environ = {**live, "HOME": "/home/me"}

    assert home_isolation.use_temporary_home(environ, argv) is None
    # A pytest-xdist worker gets the same environment, but not the arguments.
    assert home_isolation.use_temporary_home(environ, ["-c"]) is None
    assert environ["HOME"] == "/home/me"


@pytest.mark.parametrize(
    "options",
    [
        ["--ignore=tests/connector_behavior"],
        ["--ignore", "tests/connector_behavior"],
        ["--deselect", "tests/connector_behavior/test_a.py::test_b"],
        ["-k", "not connector_behavior"],
        ["-k", "connector_behavior"],
    ],
)
def test_leaving_out_the_live_suite_keeps_the_protection(options, monkeypatch):
    monkeypatch.chdir(ROOT)
    environ = {}

    assert home_isolation.use_temporary_home(environ, ["pytest", "tests", *options]) is not None
    assert "UG_TEST_KEEP_HOME" not in environ


def test_uv_and_npm_keep_the_developers_downloads_and_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(home_isolation.Path, "home", lambda: tmp_path)
    (tmp_path / ".npmrc").write_text("registry=https://npm.example.com/")
    environ = {"NPM_CONFIG_USERCONFIG": "/etc/mine"}
    home_isolation.use_temporary_home(environ, ["pytest"])
    assert environ["NPM_CONFIG_USERCONFIG"] == "/etc/mine"

    environ = {}
    home = home_isolation.use_temporary_home(environ, ["pytest"])

    assert environ["NPM_CONFIG_USERCONFIG"] == str(tmp_path / ".npmrc")
    assert environ["HOME"] == environ["USERPROFILE"] == str(home) != str(tmp_path)
    if os.name == "nt":
        assert environ["UV_CACHE_DIR"] == str(tmp_path / "AppData" / "Local" / "uv" / "cache")
        assert environ["LOCALAPPDATA"] == str(home / "AppData" / "Local")
        assert environ["APPDATA"] == str(home / "AppData" / "Roaming")
    else:
        assert environ["UV_CACHE_DIR"] == str(tmp_path / ".cache" / "uv")
