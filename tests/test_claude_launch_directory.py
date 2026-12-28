"""A Claude launch directory outlives its ug only while a background job may name it."""

import os
import subprocess
import sys

from ucode.smart_routing.claude_launch_directory import _OWNER_LOCK, LAUNCH_DIRECTORY_PREFIX

_SETUP = """
import json, shutil, sys
from pathlib import Path
from ucode.smart_routing.claude_launch_directory import persistent_launch_directory, prune_stale_launch_directories
parent, config = map(Path, sys.argv[1:])
"""


def _env(tmp_path):
    return {**os.environ, "CLAUDE_CONFIG_DIR": str(tmp_path / "claude")}


def _run(tmp_path, code):
    subprocess.run(
        [sys.executable, "-c", _SETUP + code, str(tmp_path), str(tmp_path / "claude")],
        env=_env(tmp_path),
        timeout=120,
        check=True,
    )


def test_a_launch_directory_is_removed_when_ug_exits(tmp_path):
    _run(
        tmp_path,
        """
with persistent_launch_directory(parent) as directory:
    assert directory.is_dir()
assert not directory.exists()
""",
    )


def test_the_pruner_leaves_the_directory_of_a_running_ug(tmp_path):
    owner = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _SETUP
            + """
with persistent_launch_directory(parent) as directory:
    print(directory, flush=True)
    sys.stdin.readline()
""",
            str(tmp_path),
            str(tmp_path / "claude"),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=_env(tmp_path),
    )
    try:
        directory = tmp_path / owner.stdout.readline().strip()
        assert directory.is_dir()
        _run(tmp_path, "\nprune_stale_launch_directories(parent)\n")
        assert directory.is_dir()
        owner.communicate("\n", timeout=120)
        assert owner.returncode == 0
        assert not directory.exists()
    finally:
        if owner.poll() is None:
            owner.kill()
            owner.communicate()


def test_a_directory_a_background_job_names_stays_until_the_job_is_gone(tmp_path):
    _run(
        tmp_path,
        """
with persistent_launch_directory(parent) as directory:
    state = config / 'jobs' / 'a1b2c3d4' / 'state.json'
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({'respawnFlags': ['--settings', str(directory / 'settings.json')]}))
prune_stale_launch_directories(parent)
assert directory.is_dir()
shutil.rmtree(state.parent)
prune_stale_launch_directories(parent)
assert not directory.exists()
""",
    )


def test_a_job_state_that_cannot_be_read_defers_removal(tmp_path):
    _run(
        tmp_path,
        """
with persistent_launch_directory(parent) as directory:
    unreadable = config / 'jobs' / 'a1b2c3d4' / 'state.json'
    unreadable.mkdir(parents=True)
assert directory.is_dir()
prune_stale_launch_directories(parent)
assert directory.is_dir()
unreadable.rmdir()
prune_stale_launch_directories(parent)
assert not directory.exists()
""",
    )


def test_a_directory_is_not_prunable_before_its_owner_holds_the_lock(tmp_path):
    pending = tmp_path / f"{LAUNCH_DIRECTORY_PREFIX}pending"
    pending.mkdir()
    (pending / _OWNER_LOCK).touch()
    _run(tmp_path, "\nprune_stale_launch_directories(parent)\n")
    assert pending.is_dir()
