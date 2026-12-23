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


def _named_by_background_job(directory: Path) -> bool:
    """Whether a Claude background job records this directory in its respawn flags.

    The job state holds the ``--settings`` and ``--plugin-dir`` paths as JSON strings, so a
    substring match on the escaped path avoids depending on the rest of its layout.
    """
    needles = [json.dumps(str(directory), ensure_ascii=escaped)[1:-1] for escaped in (True, False)]
    for state in (_claude_config_dir() / "jobs").glob("*/state.json"):
        try:
            text = state.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(needle in text for needle in needles):
            return True
    return False


def prune_stale_launch_directories(parent: Path) -> None:
    """Remove launch directories whose ug has exited and that no background job names."""
    for directory in parent.glob(f"{LAUNCH_DIRECTORY_PREFIX}*"):
        lock_path = directory / _OWNER_LOCK
        if directory.is_symlink() or not lock_path.is_file():
            continue
        try:
            with open(lock_path, "a", encoding="utf-8") as lock:
                acquire_exclusive_file_lock(lock, timeout=0)
                try:
                    stale = not _named_by_background_job(directory)
                finally:
                    release_file_lock(lock)
        except (OSError, TimeoutError):
            continue
        if stale:
            shutil.rmtree(directory, ignore_errors=True)


@contextmanager
def persistent_launch_directory(parent: Path) -> Iterator[Path]:
    """A launch directory that stays after ug exits while a background job still names it.

    A session moved into Claude's agent view is respawned from the ``--settings`` and
    ``--plugin-dir`` paths of its launch, long after the ug that wrote them has exited.
    Any other launch directory is removed on exit, as a temporary directory would be,
    and one a killed ug left behind is pruned by the next launch.
    """
    prune_stale_launch_directories(parent)
    directory = Path(tempfile.mkdtemp(prefix=LAUNCH_DIRECTORY_PREFIX, dir=parent))
    lock = open(directory / _OWNER_LOCK, "a", encoding="utf-8")
    try:
        acquire_exclusive_file_lock(lock)
        try:
            yield directory
        finally:
            release_file_lock(lock)
    finally:
        lock.close()
        if not _named_by_background_job(directory):
            shutil.rmtree(directory, ignore_errors=True)
