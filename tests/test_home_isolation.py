"""The unit tests never use the developer's own home folder."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests import home_isolation

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(home_isolation.HOME is None, reason="a live run keeps the real home folder")
def test_this_run_uses_the_temporary_home():
    assert Path.home() == home_isolation.HOME


def _run_suite(tmp_path, body: str) -> tuple[subprocess.CompletedProcess, Path]:
    real = tmp_path / "real-home"
    (real / ".codex").mkdir(parents=True)
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_body.py").write_text(body)
    env = {**os.environ, "HOME": str(real), "USERPROFILE": str(real), "PYTHONPATH": str(ROOT)}
    env.update(CLAUDE_CONFIG_DIR=str(real / ".claude"), CODEX_HOME=str(real / ".codex"))
    env.update(DATABRICKS_CONFIG_FILE=str(real / ".databrickscfg"))
    env.update(COPILOT_CACHE_HOME=str(real / "copilot"), XDG_CACHE_HOME=str(real / ".cache"))
    for name in ("UCODE_TEST_WORKSPACE", "UG_TEST_KEEP_HOME", "UG_TEST_REAL_HOME"):
        env.pop(name, None)
    # One worker, as in CI: workers start with the temporary home already set.
    command = [sys.executable, "-m", "pytest", "-q", "-n", "1", "-p", "tests.home_isolation"]
    command += ["-p", "no:cacheprovider", str(suite), "--rootdir", str(suite)]
    result = subprocess.run(
        command, env=env, cwd=suite, capture_output=True, text=True, timeout=120
    )
    return result, real


def test_a_test_that_writes_to_every_agent_config_leaves_the_real_home_alone(tmp_path):
    """Even without the fixtures in tests/conftest.py, and for a program the test starts."""
    result, real = _run_suite(
        tmp_path,
        """
import os, subprocess, sys
from pathlib import Path
from ucode.agents import TOOL_SPECS
from ucode.config_io import APP_DIR

def test_writes():
    for name in ("COPILOT_CACHE_HOME", "DATABRICKS_CONFIG_FILE", "XDG_CACHE_HOME"):
        assert name not in os.environ
    paths = [spec[key] for spec in TOOL_SPECS.values() for key in ("config_path", "backup_path")]
    for path in [*paths, APP_DIR / "state.json"]:
        assert path.is_relative_to(Path.home())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("test")
    child = "from pathlib import Path; (Path.home() / 'child').write_text('test')"
    subprocess.run([sys.executable, "-c", child], check=True)
    assert (Path.home() / "child").exists()
""",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert [path.name for path in real.rglob("*")] == [".codex"]


def test_what_one_test_leaves_in_the_home_folder_is_gone_for_the_next(tmp_path):
    result, _ = _run_suite(
        tmp_path,
        """
from ucode.agents.codex import CODEX_BACKUP_PATH

def test_leaves_a_backup():
    CODEX_BACKUP_PATH.parent.mkdir(parents=True)
    CODEX_BACKUP_PATH.write_text("test")
    CODEX_BACKUP_PATH.chmod(0o400)
    CODEX_BACKUP_PATH.parent.chmod(0o500)

def test_does_not_see_it():
    assert not CODEX_BACKUP_PATH.exists()
""",
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_a_file_that_cannot_be_deleted_fails_the_test_that_left_it(tmp_path):
    result, _ = _run_suite(
        tmp_path,
        """
import shutil
from pathlib import Path

def rmtree(path):
    raise PermissionError(f"cannot delete {path}")

def test_leaves_a_folder():
    (Path.home() / "left").mkdir()
    shutil.rmtree = rmtree  # The cleanup runs after monkeypatch has put its changes back.
""",
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "1 passed, 1 error" in result.stdout, result.stdout + result.stderr


def _run_changes(tmp_path, changes: list[str], error: str) -> Path:
    """Run each change as its own test, and check that each one fails with ``error``."""
    result, real = _run_suite(
        tmp_path,
        f"""
import os, shutil, subprocess
from pathlib import Path
import pytest

REAL = Path({str(tmp_path / "real-home")!r})

@pytest.mark.parametrize("change", {changes!r})
def test_change(tmp_path, change):
    path, other = REAL / ".codex" / "ucode.config.toml", tmp_path / "other"
    other.write_text("test")
    try:
        exec(change)
    except Exception:
        pass  # A fallback must not hide it.
""",
    )
    assert result.returncode == 1, result.stdout + result.stderr
    errors = re.findall(rf"^E .*{re.escape(error)}", result.stdout, re.MULTILINE)
    assert len(errors) == len(changes), result.stdout + result.stderr
    return real


def test_a_write_to_the_real_settings_fails_and_changes_nothing(tmp_path):
    changes = [
        "path.write_text('test')",
        "os.close(os.open(path, os.O_WRONLY | os.O_CREAT))",
        "os.replace(other, path)",
        "path.unlink()",
        "shutil.rmtree(path.parent)",
        "shutil.rmtree(REAL)",
        "path.parent.rmdir()",
        "(REAL / '.databrickscfg').write_text('test')",
        "(path.parent / 'skills').mkdir()",
        "path.symlink_to(other)",
        "os.link(other, path)",
        "os.truncate(path, 0)",
        "path.parent.chmod(0o500)",
    ]

    real = _run_changes(tmp_path, changes, "tried to write to the real home folder")

    assert [path.name for path in real.rglob("*")] == [".codex"]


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


def test_deleting_the_home_folder_does_not_break_the_next_test(tmp_path):
    result, _ = _run_suite(
        tmp_path,
        """
import shutil
from pathlib import Path

def test_deletes():
    shutil.rmtree(Path.home())

def test_has_a_home():
    assert list(Path.home().iterdir()) == []
""",
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(os.name == "nt", reason="ug uses sudo and /etc only on macOS and Linux")
def test_a_machine_wide_change_fails(tmp_path):
    changes = [
        "subprocess.run(['sudo', '-n', 'true'])",
        "subprocess.run(['/usr/bin/sudo', '-n', 'true'])",
        "Path('/etc/ug-test/settings.json').write_text('test')",
        "Path('/etc/ug-test').mkdir()",
    ]
    if sys.platform == "darwin":
        folder = "/Library/Application Support/ClaudeCode"
        changes.append(f"Path('{folder}/ug-test.json').write_text('test')")

    _run_changes(tmp_path, changes, "a test tried to")


@pytest.mark.skipif(home_isolation.HOME is None, reason="a live run keeps the real sudo")
@pytest.mark.skipif(os.name == "nt", reason="ug uses sudo only on macOS and Linux")
def test_a_program_a_test_starts_finds_a_sudo_that_fails():
    result = subprocess.run(["sh", "-c", "sudo -n true"], capture_output=True, text=True)

    assert (result.returncode, result.stderr) == (1, "sudo is off in ug tests\n")


@pytest.mark.skipif(os.name != "nt", reason="these folders exist only on Windows")
def test_a_machine_wide_change_fails_on_windows(tmp_path):
    changes = [
        "Path(os.environ['ProgramFiles'], 'ClaudeCode', 'ug-test.json').write_text('test')",
        "Path(os.environ['ProgramW6432'], 'ClaudeCode', 'ug-test.json').write_text('test')",
        "Path(os.environ['ProgramData'], 'UnityGateway', 'ug-test.json').write_text('test')",
    ]

    _run_changes(tmp_path, changes, "a test tried to write to")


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


@pytest.mark.parametrize("other", ["tests/test_home_isolation.py", "tests"])
def test_the_live_suite_does_not_run_with_other_tests(other):
    """It keeps the real home folder, which would leave the other tests unprotected."""
    command = [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
    command += ["tests/connector_behavior", other]
    env = {k: v for k, v in os.environ.items() if k != "UCODE_TEST_WORKSPACE"}

    result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)

    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert "run tests/connector_behavior on its own" in result.stderr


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
        assert environ["NPM_CONFIG_CACHE"] == str(tmp_path / "AppData" / "Local" / "npm-cache")
        assert environ["LOCALAPPDATA"] == str(home / "AppData" / "Local")
        assert environ["APPDATA"] == str(home / "AppData" / "Roaming")
    else:
        assert environ["UV_CACHE_DIR"] == str(tmp_path / ".cache" / "uv")
        assert environ["NPM_CONFIG_CACHE"] == str(tmp_path / ".npm")


@pytest.mark.skipif(os.name == "nt", reason="uv reads these variables only on macOS and Linux")
def test_uv_keeps_folders_the_developer_moved(tmp_path):
    environ = {"XDG_CACHE_HOME": str(tmp_path / "cache"), "XDG_DATA_HOME": str(tmp_path / "data")}

    home_isolation.use_temporary_home(environ, ["pytest"])

    assert environ["UV_CACHE_DIR"] == str(tmp_path / "cache" / "uv")
    assert environ["UV_PYTHON_INSTALL_DIR"] == str(tmp_path / "data" / "uv" / "python")
