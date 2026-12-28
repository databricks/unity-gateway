"""A Claude launch directory outlives its ug only while a background job may name it."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ucode.smart_routing.claude_launch_directory import _OWNER_LOCK, LAUNCH_DIRECTORY_PREFIX

# Each helper runs as its own ug process: it reads the Claude config directory (where the jobs
# live) from the environment, and a real process holds the owner's lock as ug does.
_OWNER = """
import sys
from pathlib import Path
from ucode.smart_routing.claude_launch_directory import persistent_launch_directory

with persistent_launch_directory(Path(sys.argv[1])) as directory:
    print(directory, flush=True)
    sys.stdin.readline()
"""
_PRUNE = """
import sys
from pathlib import Path
from ucode.smart_routing.claude_launch_directory import prune_stale_launch_directories

prune_stale_launch_directories(Path(sys.argv[1]))
"""


class _Setup:
    def __init__(self, tmp_path):
        self.parent = tmp_path / "ucode"
        self.parent.mkdir()
        self.config = tmp_path / "claude"
        home = tmp_path / "home"
        self.env = {
            **os.environ,
            "CLAUDE_CONFIG_DIR": str(self.config),
            "HOME": str(home),
            "USERPROFILE": str(home),
        }
        self.owners = []

    def start_ug(self):
        """A ug holding a launch directory until it is told to exit."""
        process = subprocess.Popen(
            [sys.executable, "-c", _OWNER, str(self.parent)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=self.env,
        )
        self.owners.append(process)
        return _Ug(process)

    def prune(self):
        subprocess.run(
            [sys.executable, "-c", _PRUNE, str(self.parent)],
            env=self.env,
            timeout=120,
            check=True,
        )

    def write_job(self, name, flags):
        state = self.config / "jobs" / name / "state.json"
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({"respawnFlags": flags}), encoding="utf-8")
        return state.parent


class _Ug:
    def __init__(self, process):
        self._process = process
        reported = process.stdout.readline().strip()
        assert reported, "ug did not report its launch directory"
        self.directory = Path(reported)

    def exit(self):
        self._process.communicate("\n", timeout=120)
        assert self._process.returncode == 0


@pytest.fixture
def setup(tmp_path):
    setup = _Setup(tmp_path)
    yield setup
    for process in setup.owners:
        process.kill()
        process.communicate()


def test_a_launch_directory_is_removed_when_ug_exits(setup):
    ug = setup.start_ug()
    assert ug.directory.is_dir()

    ug.exit()

    assert not ug.directory.exists()


def test_the_pruner_leaves_the_directory_of_a_running_ug(setup):
    ug = setup.start_ug()

    setup.prune()

    assert ug.directory.is_dir()
    ug.exit()
    assert not ug.directory.exists()


def test_a_directory_a_background_job_names_stays_until_the_job_is_gone(setup):
    ug = setup.start_ug()
    job = setup.write_job("a1b2c3d4", ["--settings", str(ug.directory / "settings.json")])

    ug.exit()
    setup.prune()

    assert ug.directory.is_dir()
    shutil.rmtree(job)
    setup.prune()
    assert not ug.directory.exists()


def test_a_job_state_that_cannot_be_read_defers_removal(setup):
    ug = setup.start_ug()
    # A directory in place of state.json fails to read as a transient I/O error would, so the
    # scan cannot rule out that this job names the launch directory.
    unreadable = setup.config / "jobs" / "a1b2c3d4" / "state.json"
    unreadable.mkdir(parents=True)

    ug.exit()
    assert ug.directory.is_dir()
    setup.prune()
    assert ug.directory.is_dir()

    unreadable.rmdir()
    setup.prune()
    assert not ug.directory.exists()


def test_a_directory_is_not_prunable_before_its_owner_holds_the_lock(setup):
    # The state a launch is in after it creates its lock file and before it locks the file.
    pending = setup.parent / f"{LAUNCH_DIRECTORY_PREFIX}pending"
    pending.mkdir()
    (pending / _OWNER_LOCK).touch()

    setup.prune()

    assert pending.is_dir()
