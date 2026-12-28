"""Claude launch directories that a backgrounded session can outlive."""

from __future__ import annotations

import json
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock, release_file_lock
from ucode.smart_routing.orchestrator import _claude_config_dir

LAUNCH_DIRECTORY_PREFIX = "claude-v2-"
# Held by the ug process that owns the directory; the OS drops it when that process dies.
_OWNER_LOCK = ".owner.lock"
# Created once the owner holds the lock. The pruner only considers directories that carry it, so
# a directory is never removable in the gap between its lock file being created and locked.
_PUBLISHED = ".published"


def _job_states() -> list[str]:
    """The text of every Claude background job's state.

    Raises OSError when a state exists but cannot be read, since a job that cannot be read may
    still name a directory.
    """
    jobs = _claude_config_dir() / "jobs"
    try:
        entries = list(jobs.iterdir())
    except FileNotFoundError:
        return []
    texts = []
    for entry in entries:
        if not entry.is_dir():  # a file such as pins.json beside the job directories
            continue
        try:
            texts.append((entry / "state.json").read_text(encoding="utf-8", errors="replace"))
        except FileNotFoundError:
            continue  # the job was removed since the listing
    return texts


def _possibly_named_by_background_job(directory: Path) -> bool:
    """Whether a Claude background job records this directory in its respawn flags.

    The job state holds the ``--settings`` and ``--plugin-dir`` paths as JSON strings, so a
    substring match on the escaped path avoids depending on the rest of its layout. A scan
    that cannot read every job cannot rule a reference out, so it counts as one.
    """
    try:
        job_states = _job_states()
    except OSError:
        return True
    needles = [json.dumps(str(directory), ensure_ascii=escaped)[1:-1] for escaped in (True, False)]
    return any(needle in text for text in job_states for needle in needles)


def prune_stale_launch_directories(parent: Path) -> None:
    """Remove launch directories whose ug has exited and that no background job names."""
    candidates = [
        directory
        for directory in parent.glob(f"{LAUNCH_DIRECTORY_PREFIX}*")
        if not directory.is_symlink() and (directory / _PUBLISHED).is_file()
    ]
    for directory in candidates:
        try:
            with open(directory / _OWNER_LOCK, "a", encoding="utf-8") as lock:
                acquire_exclusive_file_lock(lock, timeout=0)
                try:
                    # Read fresh under the lock: a ug that just exited may have backgrounded a job.
                    if _possibly_named_by_background_job(directory):
                        continue
                finally:
                    release_file_lock(lock)
        except OSError:  # includes the TimeoutError of a directory a live ug still owns
            continue
        # Removed once the lock file is closed, which Windows requires.
        shutil.rmtree(directory, ignore_errors=True)


@contextmanager
def persistent_launch_directory(parent: Path) -> Iterator[Path]:
    """A launch directory that stays after ug exits while a background job still names it.

    A session moved into Claude's agent view is respawned from the ``--settings`` and
    ``--plugin-dir`` paths of its launch, long after the ug that wrote them has exited.
    Any other launch directory is removed on exit, as a temporary directory would be,
    and one a killed ug left behind is pruned by the next launch. A directory a job may
    name stays until a later launch can read every job.
    """
    prune_stale_launch_directories(parent)
    directory = Path(tempfile.mkdtemp(prefix=LAUNCH_DIRECTORY_PREFIX, dir=parent))
    lock = open(directory / _OWNER_LOCK, "a", encoding="utf-8")
    try:
        acquire_exclusive_file_lock(lock)
        (directory / _PUBLISHED).touch()
        try:
            yield directory
        finally:
            release_file_lock(lock)
    finally:
        lock.close()
        if not _possibly_named_by_background_job(directory):
            shutil.rmtree(directory, ignore_errors=True)
