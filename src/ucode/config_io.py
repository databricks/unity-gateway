"""File I/O, dry-run flag, backup/restore, deep-merge, dotenv parsing."""

from __future__ import annotations

import copy
import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TypedDict, cast

import tomlkit
import tomlkit.exceptions

from ucode import jsonc
from ucode.os_compatibility.file_io_cross_os import replace_file


class ToolSpec(TypedDict):
    binary: str
    package: str
    display: str
    config_path: Path
    backup_path: Path


APP_DIR = Path.home() / ".ucode"


def warn_once_marker_file(name: str) -> Path:
    """The state-dir marker recording that a one-time notice was already shown.

    Notices fire from routing hook subprocesses — one fresh process per hook
    event — so a process-local flag would repeat on every spawn. The marker is
    keyed by the notice name; its presence (not its contents) is the record.
    """
    return APP_DIR / "notices" / name


def warn_once_marker_shown(name: str) -> bool:
    """Whether the notice ``name`` already recorded its marker.

    OSError-guarded like every marker access: an unreadable notices directory
    drops only the notice, never the routing it accompanies.
    """
    try:
        return warn_once_marker_file(name).is_file()
    except OSError:
        return False


def record_warn_once_marker(name: str) -> None:
    """Record the notice ``name``'s marker, best-effort.

    An unwritable state dir simply repeats the notice later; that is safe.
    """
    try:
        marker = warn_once_marker_file(name)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("", encoding="utf-8")
    except OSError:
        pass


_dry_run = False


def set_dry_run(value: bool) -> None:
    global _dry_run
    _dry_run = bool(value)


def is_dry_run() -> bool:
    return _dry_run


def ensure_parent_dir(path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to create directory for {path}") from exc


def atomic_write_json(path: Path, payload: object, *, create_parent: bool = True) -> None:
    """Write ``payload`` as indented JSON to ``path`` atomically; raises RuntimeError.

    A closed temp file in the destination directory is renamed into place, so a
    crash, a full disk, or a concurrent reader never sees a half-written file.
    A raw writer: unlike ``write_json_file`` it does not honor dry-run, so
    callers that should be skipped under dry-run must guard the call themselves.
    """
    if create_parent:
        ensure_parent_dir(path)
    try:
        atomic_write_text(path, json.dumps(payload, indent=2))
    except OSError as exc:
        raise RuntimeError(f"Failed to write file: {path}") from exc


def atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically; raises OSError.

    A closed temp file in the destination directory is renamed into place, so a
    concurrent reader never sees a half-written value — the launch's session
    records may already be read by a hook process.
    """
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        replace_file(tmp_name, path)
    except OSError:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def write_private_text(path: Path, content: str) -> None:
    """Write a file that can hold a token so that only its owner can read it; raises OSError.

    An existing file is restricted before the new content goes in."""
    ensure_parent_dir(path)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        if os.name != "nt":
            os.chmod(path, 0o600)
        handle.truncate(0)
        handle.write(content)


def backup_existing_file(
    config_path: Path,
    backup_path: Path,
    *,
    has_ug_entries: Callable[[Path], bool] | None = None,
) -> bool:
    """Save the user's own config once, before ug first changes it.

    ``has_ug_entries`` tells ug's output from the user's file. Without it, a config ug created is
    saved as the user's original by the next write, and revert brings it back. A backup an earlier
    ug saved that way gives way to a file of the user's. Until then it stays, because it can hold
    the only copy of what they added to ug's config; revert takes ug's entries out of it."""
    if _dry_run:
        return False
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        if backup_path.exists() and (has_ug_entries is None or not has_ug_entries(backup_path)):
            return True
        if not config_path.exists() or (has_ug_entries is not None and has_ug_entries(config_path)):
            return False
        write_private_text(backup_path, config_path.read_text(encoding="utf-8"))
        return True
    except OSError as exc:
        raise RuntimeError(f"Failed to back up config from {config_path}") from exc


def prepare_revert(
    config_path: Path,
    backup_path: Path,
    *,
    read: Callable[[Path], dict],
    write: Callable[[Path, dict], None],
    without_ug_entries: Callable[[dict], dict],
) -> None:
    """Make ``restore_file`` leave exactly what is the user's: their original plus later additions.

    ``without_ug_entries`` takes a parsed config and returns it without what ug wrote. The result
    becomes the backup, or, when nothing is left, both files go. A file with nothing of ug's in it is
    copied as it is, so its formatting survives."""
    try:
        original, current = read(backup_path), read(config_path)
        if (
            backup_path.exists()
            and not original
            and backup_path.read_text(encoding="utf-8").strip()
        ):
            return  # It can't be read, so what is in it is unknown.
        base = without_ug_entries(copy.deepcopy(original))
        users = deep_merge_dict(copy.deepcopy(base), without_ug_entries(copy.deepcopy(current)))
        if users and users == original:
            return
        if users and users == current:
            write_private_text(backup_path, config_path.read_text(encoding="utf-8"))
            return
        if users:
            write(backup_path, users)
            return
        backup_path.unlink(missing_ok=True)
        if current and without_ug_entries(copy.deepcopy(current)) != current:
            config_path.unlink(missing_ok=True)
    except (OSError, UnicodeError) as exc:
        raise RuntimeError(f"Failed to prepare {config_path} for revert") from exc


def prepare_own_file_revert(
    config_path: Path, backup_path: Path, is_ugs: Callable[[Path], bool]
) -> None:
    """Never restore a backup of ug's own file, and remove that file when the user had none."""
    try:
        if is_ugs(backup_path):
            backup_path.unlink()
        if not backup_path.exists() and is_ugs(config_path):
            config_path.unlink()
    except OSError as exc:
        raise RuntimeError(f"Failed to prepare {config_path} for revert") from exc


def restore_file(config_path: Path, backup_path: Path, managed: bool) -> bool:
    try:
        if backup_path.exists():
            ensure_parent_dir(config_path)
            config_path.write_text(backup_path.read_text(encoding="utf-8"), encoding="utf-8")
            backup_path.unlink()
            return True
        if managed and config_path.exists():
            config_path.unlink()
            return True
        return False
    except OSError as exc:
        raise RuntimeError(f"Failed to restore config at {config_path}") from exc


def write_text_file(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    if _dry_run:
        from ucode.ui import console

        console.print(f"\n[bold]\\[dry run] {path}[/bold]\n{content}")
        return
    ensure_parent_dir(path)
    try:
        path.write_text(content, encoding=encoding)
    except OSError as exc:
        raise RuntimeError(f"Failed to write config file: {path}") from exc


def write_json_file(path: Path, payload: dict, *, private: bool = False) -> None:
    """Write ``payload`` as JSON. ``private`` is for a file that can hold a token."""
    content = json.dumps(payload, indent=2) + "\n"
    if _dry_run:
        from ucode.ui import console

        console.print(f"\n[bold]\\[dry run] {path}[/bold]\n{content}")
        return
    ensure_parent_dir(path)
    try:
        if private:
            write_private_text(path, content)
        else:
            path.write_text(content, encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"Failed to write config file: {path}") from exc


def deep_merge_dict(base: dict, overlay: dict) -> dict:
    """Recursively merge overlay into base; overlay wins for conflicting leaves.

    Mutates and returns base. Nested dicts are merged; everything else is replaced.
    """
    for key, val in overlay.items():
        if isinstance(val, dict) and isinstance(base.get(key), dict):
            deep_merge_dict(base[key], val)
        else:
            base[key] = val
    return base


def prune_key_paths(doc: dict, key_paths: list[list[str]]) -> bool:
    """Surgically remove each ``key_path`` from a nested dict, dropping emptied parents.

    ``key_paths`` is a list of paths like ``[["env", "ANTHROPIC_BASE_URL"], ["apiKeyHelper"]]``.
    Only the exact leaves are removed; sibling keys the user set themselves stay untouched, and a
    parent dict left empty by the removal is dropped too. Returns True if anything changed.

    Used to undo ucode's writes to an agent's *native* config file (which it shares with the
    user's own settings), where restoring a backup would clobber edits made since ucode first ran.
    """
    changed = False
    for path in key_paths:
        if _prune_one(doc, list(path)):
            changed = True
    return changed


def _prune_one(node: object, path: list[str]) -> bool:
    if not path or not isinstance(node, dict):
        return False
    mapping = cast("dict[str, object]", node)
    key = path[0]
    if key not in mapping:
        return False
    if len(path) == 1:
        mapping.pop(key, None)
        return True
    child = mapping.get(key)
    removed = _prune_one(child, path[1:])
    if removed and isinstance(child, dict) and not child:
        mapping.pop(key, None)
    return removed


def read_json_safe(path: Path, *, loads: Callable[[str], object] = json.loads) -> dict:
    # `path.exists()` is inside the try: stat-ing a file under a root-locked dir (e.g. a
    # root-owned /etc/codex) raises PermissionError, which must read as "absent/unreadable → {}"
    # rather than crash a launch that only wanted to merge into it.
    try:
        if not path.exists():
            return {}
        data = loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # ValueError: not UTF-8, or not JSON.
        return {}
    return data if isinstance(data, dict) else {}


def read_jsonc_safe(path: Path) -> dict:
    """``read_json_safe`` for agents that accept comments and trailing commas in their config.

    Read as plain JSON, such a file looks empty: ug would drop the user's settings from it, and miss
    its own entries when it backs the file up and reverts it."""
    return read_json_safe(path, loads=jsonc.loads)


def apply_json_mcp_diff(
    path: Path,
    key: str,
    add: dict[str, dict],
    remove: set[str],
    *,
    backup_path: Path | None = None,
    has_ug_entries: Callable[[Path], bool] | None = None,
    read: Callable[[Path], dict] = read_json_safe,
) -> set[str]:
    """Apply an ``add``/``remove`` MCP-server diff to the ``key`` map in a JSON config, in one
    read-modify-write. Shared by the agents whose MCP servers live in a JSON object keyed by name
    (cursor/gemini/kilo/opencode); the developer's own entries and every other key are kept.
    ``backup_path`` snapshots the file first when the agent keeps a revert backup. Returns the subset
    of ``remove`` names that were actually present (so callers can report only real removals)."""
    if backup_path is not None:
        backup_existing_file(path, backup_path, has_ug_entries=has_ug_entries)
    existing = read(path)
    servers = existing.get(key)
    if not isinstance(servers, dict):
        servers = {}
    removed = {name for name in remove if name in servers}
    for name in remove:
        servers.pop(name, None)
    servers.update(add)
    existing[key] = servers
    write_json_file(path, existing)
    return removed


def read_toml_safe(path: Path) -> tomlkit.TOMLDocument:
    # See read_json_safe: keep `path.exists()` inside the try so a PermissionError on a locked
    # parent directory is treated as an empty document rather than propagating.
    try:
        if not path.exists():
            return tomlkit.document()
        return tomlkit.parse(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, tomlkit.exceptions.TOMLKitError):
        return tomlkit.document()


def write_toml_file(path: Path, doc: tomlkit.TOMLDocument) -> None:
    content = tomlkit.dumps(doc)
    if _dry_run:
        from ucode.ui import console

        console.print(f"\n[bold]\\[dry run] {path}[/bold]\n{content}")
        return
    ensure_parent_dir(path)
    try:
        path.write_text(content, encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"Failed to write config file: {path}") from exc


def parse_dotenv(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE / KEY="VALUE" .env file, preserving insertion order.

    Comments and blank lines are dropped on round-trip. Lines that don't look
    like KEY=... are skipped. Leading whitespace (line indentation and spacing
    after the ``=``) is trimmed, but the exact characters up to the end of the
    line are preserved — including any trailing spaces — so a value such as
    ``token = abc123 `` keeps its trailing space.
    """
    if not path.exists():
        return {}
    env: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    for raw_line in text.splitlines():
        # Detect blank / comment lines on the fully-stripped form so trailing
        # spaces on value lines don't change which lines are skipped.
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            continue
        # Only strip *leading* whitespace from the line so the characters
        # between "=" and end-of-line (including trailing spaces) are preserved.
        key, _, val = raw_line.lstrip().partition("=")
        key = key.strip()
        if not key:
            continue
        val = val.lstrip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        env[key] = val
    return env


def write_dotenv(path: Path, env: dict[str, str], *, private: bool = False) -> None:
    """Write ``env`` as KEY="VALUE" lines. ``private`` is for a file that can hold a token."""
    content = "".join(f'{key}="{val}"\n' for key, val in env.items())
    if not private or _dry_run:
        write_text_file(path, content)
        return
    try:
        write_private_text(path, content)
    except OSError as exc:
        raise RuntimeError(f"Failed to write config file: {path}") from exc
