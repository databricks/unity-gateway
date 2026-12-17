"""Per-terminal bookmarks in the signed-in user's Databricks workspace home."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
import time
import uuid
from pathlib import Path

from ucode.cloud_terminal import agent_title, tmux_argv
from ucode.os_compatibility.subprocess_cross_os import run

RECORD_ENV = "_UG_CLOUD_BOOKMARK"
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


def hooks() -> dict:
    """Only merge into this launch. The command stays stable across Codex approvals."""
    if not re.fullmatch(r"[0-9a-f]{32}/[0-9a-f]{32}", os.environ.get(RECORD_ENV, "")):
        return {}
    # As in cloud.target(), shared-host routing is not available in the preview.
    from ucode.workspace import workspace_headers

    if workspace_headers():
        return {}
    # Consume the launch marker once. The hook needs the record location, but a
    # nested ug launched by the agent must not install a writer for the same terminal.
    os.environ[RECORD_ENV] = "hook:" + os.environ[RECORD_ENV]
    command = shlex.join([sys.executable, "-I", "-m", "ucode.cloud_saved"])
    return {
        event: [{"hooks": [{"type": "command", "command": command, "timeout": 10}]}]
        for event in ("UserPromptSubmit", "Stop")
    }


def add_codex_hooks(config: dict) -> None:
    bookmarks = hooks()
    if bookmarks:
        config["features.hooks"] = True
    for event, groups in bookmarks.items():
        config.setdefault("hooks", {}).setdefault(event, []).extend(groups)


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


def _save(payload: dict) -> None:
    marker = os.environ[RECORD_ENV]
    if not marker.startswith("hook:"):
        return
    key, terminal = marker.removeprefix("hook:").split("/")
    if not ID.fullmatch(key) or not ID.fullmatch(terminal) or payload.get("agent_id"):
        return
    session = str(uuid.UUID(payload["session_id"]))
    tmux = tmux_argv(terminal)
    pane = run(
        [
            *tmux,
            "display-message",
            "-p",
            "-t",
            "=agent:",
            "#{@ug_cloud}:#{@ug_saved_digest}",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=2,
    )
    metadata, _, previous = pane.stdout.rstrip("\n").partition(":")
    agent, directory, expected = json.loads(bytes.fromhex(metadata))
    if expected and session != expected:
        return
    record = {"agent": agent, "directory": directory, "session": session}
    try:
        title = _title(agent, session)
        # Title generation may finish just after the first reply. Never fall
        # back to the pane's temporary preview of the user's message.
        if not previous and not title and payload.get("hook_event_name") == "Stop":
            for _ in range(8):
                time.sleep(0.25)
                if title := _title(agent, session):
                    break
    except OSError:
        title = ""
    record["title"] = agent_title(record, title) if isinstance(title, str) else ""
    data = json.dumps(record).encode()
    digest = hashlib.sha256(data).hexdigest()
    if previous == digest:
        return

    from databricks.sdk import WorkspaceClient
    from databricks.sdk.service.workspace import ImportFormat

    client = WorkspaceClient()
    root = folder(client.current_user.me().user_name or "", key)
    client.workspace.mkdirs(root)
    client.workspace.upload(
        f"{root}/{terminal}.json",
        data,
        format=ImportFormat.RAW,
        overwrite=True,
    )
    run(
        [*tmux, "set-option", "-t", "=agent:", "@ug_saved_digest", digest],
        check=True,
        capture_output=True,
        timeout=2,
    )


def main() -> None:
    # Bookmark failures cannot veto a prompt. Never echo payloads, paths or SDK diagnostics.
    try:
        from ucode import tls

        tls.apply()
        _save(json.load(sys.stdin))
    except Exception:
        print("ug could not save this cloud session for another computer.", file=sys.stderr)


if __name__ == "__main__":
    main()
