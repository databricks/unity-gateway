"""Read recent entries from a Claude Code session transcript (JSONL)."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

NIL_UUID = "00000000-0000-0000-0000-000000000000"


def recent_entries(transcript_path: object, max_bytes: int) -> Iterator[dict]:
    """Parsed entries from the last ``max_bytes`` of the transcript, newest first.

    Yields nothing when the path is missing or unreadable. Lines that are not JSON objects,
    including the partial first line of the tail, are skipped.
    """
    if not isinstance(transcript_path, str) or not transcript_path:
        return
    try:
        with Path(transcript_path).open("rb") as transcript:
            transcript.seek(0, os.SEEK_END)
            transcript.seek(max(0, transcript.tell() - max_bytes))
            lines = transcript.read().splitlines()
    except (OSError, ValueError):
        # ValueError: a path with an embedded NUL byte.
        return
    for line in reversed(lines):
        try:
            entry = json.loads(line.decode("utf-8", errors="replace"))
        except (ValueError, RecursionError):
            continue
        if isinstance(entry, dict):
            yield entry


def active_branch(transcript_path: object, max_bytes: int) -> Iterator[dict]:
    """Entries on the conversation's active branch in the transcript tail, newest first.

    A rewind appends the new branch after the abandoned one, so this follows ``parentUuid``
    links instead of file order. It starts from the leaf Claude records in a ``last-prompt``
    entry when that entry is newer than every linked entry, and otherwise from the newest
    linked entry. A recorded leaf outside the tail yields nothing. Entries are parsed only as
    the walk reaches them.
    """
    entries = recent_entries(transcript_path, max_bytes)
    by_uuid: dict[str, dict] = {}
    leaf: object = None
    newest = None
    for entry in entries:
        if isinstance(entry.get("uuid"), str):
            newest = by_uuid[entry["uuid"]] = entry
            break
        if leaf is None and entry.get("type") == "last-prompt":
            leaf = entry.get("leafUuid")
            if not isinstance(leaf, str):
                return

    def find(uuid: object) -> dict | None:
        if not isinstance(uuid, str):
            return None
        while uuid not in by_uuid:
            entry = next(entries, None)
            if entry is None:
                return None
            if isinstance(entry.get("uuid"), str):
                by_uuid[entry["uuid"]] = entry
        return by_uuid[uuid]

    # Claude writes a nil leaf after an interrupted prompt; it names no entry.
    current = newest
    if isinstance(leaf, str) and leaf != NIL_UUID and newest is not None:
        current = find(leaf)
    seen: set[str] = set()
    while current is not None and current["uuid"] not in seen:
        seen.add(current["uuid"])
        yield current
        current = find(current.get("parentUuid"))
