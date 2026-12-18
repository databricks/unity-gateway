"""Per-terminal bookmarks in the signed-in user's Databricks workspace home."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import datetime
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

    from ucode.cloud_probe import _same_host
    from ucode.state import load_state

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
    # Every source the SDK would otherwise take from the environment is set explicitly.
    return WorkspaceClient(
        host=host,
        token=token,
        auth_type="pat",
        profile="DEFAULT",
        config_file=str(config_file),
    )


def _discover_codex_session(directory: str, started: Path) -> str | None:
    """Use only an unambiguous rollout created for this launch's directory and time."""
    root = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    since = started.stat().st_mtime - 1
    matches: set[str] = set()
    for path in root.rglob("rollout-*.jsonl"):
        try:
            if path.is_symlink() or path.stat().st_mtime < since:
                continue
            with path.open("rb") as stream:
                entry = json.loads(stream.readline(65536))
            if not isinstance(entry, dict) or entry.get("type") != "session_meta":
                continue
            payload = entry.get("payload")
            if not isinstance(payload, dict) or payload.get("cwd") != directory:
                continue
            timestamp = entry.get("timestamp") or payload.get("timestamp")
            if not isinstance(timestamp, str):
                continue
            created = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()
            if created < since:
                continue
            matches.add(str(uuid.UUID(payload["id"])))
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            continue
    return next(iter(matches)) if len(matches) == 1 else None


def save(key: str, terminal: str, agent: str, directory: str, session: str, phase: str) -> None:
    """Write the wrapper's minimal bookmark; its caller isolates failures and timeouts."""
    if not ID.fullmatch(key) or not ID.fullmatch(terminal):
        raise ValueError("Invalid cloud bookmark.")
    if (
        agent not in {"claude", "codex"}
        or not directory.startswith("/")
        or not directory.isprintable()
    ):
        raise ValueError("Invalid cloud bookmark.")
    if phase not in {"start", "exit"}:
        raise ValueError("Invalid cloud bookmark.")
    if session:
        session = str(uuid.UUID(session))
    elif phase == "exit" and agent == "codex":
        session = (
            _discover_codex_session(directory, Path.home() / ".ug-cloud" / f"{terminal}.started")
            or ""
        )
    title = ""
    if phase == "exit" and session:
        try:
            value = _title(agent, session)
            title = (
                agent_title({"agent": agent, "directory": directory}, value)
                if isinstance(value, str)
                else ""
            )
        except OSError:
            pass
    record = {"agent": agent, "directory": directory, "session": session or None, "title": title}
    data = json.dumps(record).encode()
    digest = hashlib.sha256(data).hexdigest()
    cache = Path.home() / ".ug-cloud" / f"{terminal}.saved-digest"
    try:
        if cache.read_text() == digest:
            return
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
        cache.write_text(digest)
    except OSError:
        pass
