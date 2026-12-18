"""Per-terminal bookmarks in the signed-in user's Databricks workspace home."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from pathlib import Path

from ucode.cloud_terminal import agent_title

ID = re.compile(r"[0-9a-f]{32}")


def namespace(row: dict) -> str | None:
    """A reused sandbox name must not inherit the old sandbox's conversations."""
    spec = row.get("spec")
    storage = spec.get("storage") if isinstance(spec, dict) else None
    name, created = row.get("name"), row.get("create_time")
    if not (
        isinstance(storage, dict)
        and storage.get("persistence_enabled") is True
        and isinstance(name, str)
        and isinstance(created, str)
        and created
    ):
        return None
    return hashlib.sha256(f"{name}\0{created}".encode()).hexdigest()[:32]


def claim_terminal(key: str | None, agent: str, session: str) -> str | None:
    """The terminal ID owned by one conversation of one Sandbox generation.

    Reopening it from any computer names the same tmux server, so a second reopen finds the
    first one's session instead of starting another writer. None without a generation.
    """
    if not key or not ID.fullmatch(key):
        return None
    return hashlib.sha256(f"{key}\0{agent}\0{session}".encode()).hexdigest()[:32]


def folder(user: str, key: str) -> str:
    if (
        not isinstance(user, str)
        or not user
        or "/" in user
        or user in (".", "..")
        or not user.isprintable()
        or not ID.fullmatch(key)
    ):
        raise ValueError("Invalid cloud bookmark location.")
    return f"/Users/{user}/.ug-cloud-{key}"


def _title(agent: str, session: str) -> str:
    """Read only named title entries. A live pane title can contain the user's prompt."""
    if agent == "codex":
        root = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
        index = root / "session_index.jsonl"
    else:
        root = Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        index = next((root / "projects").glob(f"*/{session}.jsonl"), None)
    if index is None or not index.is_file() or index.is_symlink():
        return ""
    # Bound the work even on long conversations. A title is optional.
    with index.open("rb") as stream:
        stream.seek(max(0, stream.seek(0, os.SEEK_END) - 256 * 1024))
        lines = stream.read(256 * 1024).splitlines()
    for line in reversed(lines):
        if agent == "claude" and not re.match(rb'^\s*\{\s*"type"\s*:\s*"(ai|custom)-title"', line):
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if agent == "codex" and entry.get("id") == session:
            return entry.get("thread_name") or ""
        if agent == "claude" and entry.get("sessionId") == session:
            return entry.get("customTitle") or entry.get("aiTitle") or ""
    return ""


def _workspace_client():
    """A client bound to the workspace this Sandbox was validated for, with its mounted token.

    The launcher already checked that the Sandbox's saved workspace, DEFAULT profile and token
    belong together. The SDK's own lookup would also read ambient DATABRICKS_* variables and
    profiles, which could send the bookmark, and the token, to another workspace.
    """
    import configparser

    from databricks.sdk import WorkspaceClient
    from databricks.sdk.config import Config

    from ucode.cloud_probe import _same_host
    from ucode.state import load_state
    from ucode.workspace import selector_headers, validate_workspace_id

    state = load_state()
    workspace = state.get("workspace")
    config_file = Path.home() / ".databrickscfg"
    config = configparser.ConfigParser(interpolation=None)
    config.read(config_file)
    host = config.defaults().get("host", "").strip()
    token = config.defaults().get("token", "").strip()
    if not (
        isinstance(workspace, str)
        and state.get("use_pat") is True
        and state.get("profile") == "DEFAULT"
        and token
        and _same_host(host, workspace)
    ):
        raise RuntimeError("The Sandbox credential does not match its workspace.")
    selected = state.get("workspace_id")
    if selected is not None:
        if not isinstance(selected, str) or not selected.strip():
            raise RuntimeError("The Sandbox workspace selector is invalid.")
        selected = validate_workspace_id(selected)
    # The SDK's generated requests can override custom headers with its config workspace ID.
    # Explicitly setting even the empty value prevents an ambient ID from selecting another workspace.
    config = Config(
        host=host,
        token=token,
        auth_type="pat",
        profile="DEFAULT",
        config_file=str(config_file),
        workspace_id=selected or "",
        custom_headers=selector_headers(selected),
    )
    return WorkspaceClient(config=config)


_PROC = Path("/proc")


class BookmarkRetry:
    """Bound repeated uploads while leaving the final exit update independent."""

    MAX_FAILURES = 12
    MAX_DELAY_SECONDS = 300

    def __init__(self) -> None:
        self.failures = 0
        self.next_attempt = 0.0

    def ready(self, now: float) -> bool:
        return self.failures < self.MAX_FAILURES and now >= self.next_attempt

    def failed(self, now: float) -> None:
        self.failures += 1
        self.next_attempt = now + min(2 ** (self.failures - 1), self.MAX_DELAY_SECONDS)


def _process_identity(pid: int) -> tuple[str, int] | None:
    try:
        stat = (_PROC / str(pid) / "stat").read_text().rsplit(") ", 1)[1].split()
        return stat[19], int(stat[1])
    except (OSError, IndexError, ValueError):
        return None


def _process_start(pid: int) -> str | None:
    identity = _process_identity(pid)
    return identity[0] if identity else None


def _descendants(parent: int) -> dict[int, tuple[str, int]]:
    identity = _process_identity(parent)
    pending = [(parent, identity)] if identity else []
    found: dict[int, tuple[str, int]] = {}
    while pending and len(found) < 4096:
        pid, expected = pending.pop()
        if pid in found or _process_identity(pid) != expected:
            continue
        found[pid] = expected
        try:
            tasks = list((_PROC / str(pid) / "task").iterdir())
        except OSError:
            continue
        for task in tasks:
            try:
                children = [int(child) for child in (task / "children").read_text().split()]
            except (OSError, ValueError):
                continue
            for child in children:
                current = _process_identity(child)
                if current and current[1] == pid:
                    pending.append((child, current))
    return found


def _is_codex_process(pid: int) -> bool:
    process = _PROC / str(pid)
    try:
        executable = (process / "exe").resolve(strict=True).name
    except OSError:
        executable = ""
    try:
        with (process / "cmdline").open("rb") as stream:
            command = os.fsdecode(stream.read(4096).split(b"\0", 1)[0])
    except OSError:
        command = ""
    return any(
        name == "codex" or name.startswith("codex-") for name in (executable, Path(command).name)
    )


def discover_codex_session(directory: str, parent: int, parent_start: str) -> str | None:
    """Associate only open, root rollouts with this pane's process tree."""
    if not parent_start or _process_start(parent) != parent_start:
        return None
    root = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    root = root.resolve()
    matches: set[str] = set()
    for pid, identity in _descendants(parent).items():
        if pid == os.getpid() or not _is_codex_process(pid) or _process_identity(pid) != identity:
            continue
        try:
            descriptors = list((_PROC / str(pid) / "fd").iterdir())
        except OSError:
            continue
        for descriptor in descriptors:
            try:
                path = descriptor.resolve(strict=True)
                if (
                    not path.is_relative_to(root)
                    or not path.name.startswith("rollout-")
                    or path.suffix != ".jsonl"
                ):
                    continue
                with path.open("rb") as stream:
                    entry = json.loads(stream.readline(65536))
                if not isinstance(entry, dict) or entry.get("type") != "session_meta":
                    continue
                payload = entry.get("payload")
                if not isinstance(payload, dict) or not isinstance(payload.get("cwd"), str):
                    continue
                source = payload.get("source")
                if payload.get("parent_thread_id") or payload.get("parentThreadId"):
                    continue
                if isinstance(source, dict) and any(
                    k.lower().replace("_", "") == "subagent" for k in source
                ):
                    continue
                if isinstance(source, str) and source.lower().replace("_", "") == "subagent":
                    continue
                if os.path.realpath(payload["cwd"]) != os.path.realpath(directory):
                    continue
                if _process_identity(pid) == identity:
                    matches.add(str(uuid.UUID(payload["id"])))
            except (OSError, ValueError, TypeError, KeyError):
                continue
    # Do not associate a process tree whose root disappeared or whose PID was recycled.
    if _process_start(parent) != parent_start:
        return None
    return next(iter(matches)) if len(matches) == 1 else None


def save(
    key: str,
    terminal: str,
    agent: str,
    directory: str,
    session: str,
    phase: str,
    attempt: str,
    parent: int,
    parent_start: str,
) -> str | None:
    """Write the current attempt's minimal bookmark under a per-terminal lock."""
    if not ID.fullmatch(key) or not ID.fullmatch(terminal) or not ID.fullmatch(attempt):
        raise ValueError("Invalid cloud bookmark.")
    if (
        agent not in {"claude", "codex"}
        or not directory.startswith("/")
        or not directory.isprintable()
    ):
        raise ValueError("Invalid cloud bookmark.")
    if phase not in {"start", "probe", "exit"}:
        raise ValueError("Invalid cloud bookmark.")
    if session:
        session = str(uuid.UUID(session))
    elif agent == "codex" and phase != "exit":
        session = discover_codex_session(directory, parent, parent_start) or ""
    if not session:
        return None

    state = Path.home() / ".ug-cloud"
    active = state / f"{terminal}.attempt"
    cache = state / f"{terminal}.{attempt}.saved-digest"
    conversation = claim_terminal(key, agent, session)
    assert conversation is not None
    title_cache = state / f"{conversation}.saved-title"
    from contextlib import ExitStack

    from ucode.config_io import atomic_write_text
    from ucode.os_compatibility.file_lock_cross_os import (
        acquire_exclusive_file_lock,
        release_file_lock,
    )

    with ExitStack() as locks:
        for name in (f"{terminal}.bookmark-lock", f"{conversation}.title-lock"):
            lock = locks.enter_context((state / name).open("a+"))
            acquire_exclusive_file_lock(lock, timeout=5)
            locks.callback(release_file_lock, lock)
        if active.read_text() != attempt:
            return None
        try:
            title = agent_title(
                {"agent": agent, "directory": directory}, title_cache.read_text(), clip=False
            )
        except OSError:
            title = ""
        if phase == "exit":
            try:
                value = _title(agent, session)
                if isinstance(value, str):
                    title = (
                        agent_title({"agent": agent, "directory": directory}, value, clip=False)
                        or title
                    )
            except OSError:
                pass
        record = {"agent": agent, "directory": directory, "session": session, "title": title}
        data = json.dumps(record).encode()
        digest = hashlib.sha256(data).hexdigest()
        try:
            if cache.read_text() == digest:
                return session
        except OSError:
            pass
        from databricks.sdk.service.workspace import ImportFormat

        client = _workspace_client()
        root = folder(client.current_user.me().user_name or "", key)
        client.workspace.mkdirs(root)
        client.workspace.upload(
            f"{root}/{terminal}.json", data, format=ImportFormat.RAW, overwrite=True
        )
        try:
            atomic_write_text(title_cache, title)
            atomic_write_text(cache, digest)
        except OSError:
            pass
        return session
