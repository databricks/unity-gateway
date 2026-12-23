"""Claude launch directories outlive ug only for the background jobs that name them."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from ucode.smart_routing import claude_launch_directory as launch_directory


@pytest.fixture(autouse=True)
def _claude_config(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))


def _background_job(tmp_path: Path, directory: Path, name: str = "job-1") -> Path:
    job = tmp_path / "claude-config" / "jobs" / name
    job.mkdir(parents=True)
    flags = [
        "--settings",
        str(directory / "settings.json"),
        "--plugin-dir",
        str(directory / "plugin"),
    ]
    (job / "state.json").write_text(json.dumps({"respawnFlags": flags}))
    return job


def _crashed_launch(parent: Path) -> Path:
    """A directory a killed ug left behind: its owner lock is no longer held."""
    directory = parent / f"{launch_directory.LAUNCH_DIRECTORY_PREFIX}crashed"
    directory.mkdir()
    (directory / launch_directory._OWNER_LOCK).touch()
    (directory / "settings.json").write_text("{}")
    return directory


def test_directory_is_removed_on_exit_when_no_job_names_it(tmp_path):
    with launch_directory.persistent_launch_directory(tmp_path) as directory:
        (directory / "settings.json").write_text("{}")
        assert directory.parent == tmp_path
        assert directory.name.startswith(launch_directory.LAUNCH_DIRECTORY_PREFIX)

    assert not directory.exists()


def test_directory_is_removed_when_the_launch_fails(tmp_path):
    with pytest.raises(RuntimeError, match="setup failed"):
        with launch_directory.persistent_launch_directory(tmp_path) as directory:
            raise RuntimeError("setup failed")

    assert not directory.exists()


def test_directory_survives_exit_while_a_background_job_names_it(tmp_path):
    with launch_directory.persistent_launch_directory(tmp_path) as directory:
        (directory / "settings.json").write_text("{}")
        _background_job(tmp_path, directory)

    assert (directory / "settings.json").is_file()


def test_next_launch_prunes_it_once_the_job_is_gone(tmp_path):
    with launch_directory.persistent_launch_directory(tmp_path) as kept:
        job = _background_job(tmp_path, kept)
    (job / "state.json").unlink()

    with launch_directory.persistent_launch_directory(tmp_path) as current:
        assert current != kept
        assert not kept.exists()


def test_next_launch_keeps_a_directory_a_job_still_names(tmp_path):
    with launch_directory.persistent_launch_directory(tmp_path) as kept:
        _background_job(tmp_path, kept)

    with launch_directory.persistent_launch_directory(tmp_path):
        assert kept.is_dir()


def test_next_launch_prunes_what_a_killed_ug_left_behind(tmp_path):
    crashed = _crashed_launch(tmp_path)

    with launch_directory.persistent_launch_directory(tmp_path):
        assert not crashed.exists()


def test_a_crashed_launch_a_job_names_is_kept(tmp_path):
    crashed = _crashed_launch(tmp_path)
    _background_job(tmp_path, crashed)

    launch_directory.prune_stale_launch_directories(tmp_path)

    assert crashed.is_dir()


@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows cannot remove files another handle holds"
)
def test_prune_leaves_the_directory_of_a_running_launch(tmp_path):
    with launch_directory.persistent_launch_directory(tmp_path) as running:
        launch_directory.prune_stale_launch_directories(tmp_path)

        assert running.is_dir()


def test_prune_leaves_directories_it_does_not_own(tmp_path):
    # A relayed or print-mode launch's temporary directory has no owner lock.
    other = tmp_path / f"{launch_directory.LAUNCH_DIRECTORY_PREFIX}temporary"
    other.mkdir()
    unrelated = tmp_path / "price-cache"
    unrelated.mkdir()

    launch_directory.prune_stale_launch_directories(tmp_path)

    assert other.is_dir()
    assert unrelated.is_dir()


@pytest.mark.parametrize("ensure_ascii", [True, False], ids=["ascii-escaped", "raw-unicode"])
def test_job_state_names_a_directory_under_a_non_ascii_home(tmp_path, ensure_ascii):
    directory = tmp_path / "josé" / "claude-v2-abc"
    job = tmp_path / "claude-config" / "jobs" / "job-1"
    job.mkdir(parents=True)
    state = json.dumps({"respawnFlags": [str(directory / "plugin")]}, ensure_ascii=ensure_ascii)
    (job / "state.json").write_text(state, encoding="utf-8")

    assert launch_directory._named_by_background_job(directory, launch_directory._job_states())
