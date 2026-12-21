"""Per-chat controls for native hooks. No prompts or credentials are persisted."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from ucode import config_io


def _path(agent: str, scope: str, session: object) -> Path:
    if not isinstance(session, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", session):
        raise ValueError("The agent did not supply a valid session ID.")
    key = hashlib.sha256(f"{scope}\0{session}".encode()).hexdigest()
    return config_io.APP_DIR / f"native-{agent}-sessions" / f"{key}.json"


def enabled(agent: str, scope: str, session: object, default: bool) -> bool:
    path = _path(agent, scope, session)
    try:
        path.stat()
    except FileNotFoundError:
        # Honor existing Claude opt-outs from before explicit on markers.
        return default and not path.with_suffix(".off").exists()
    return config_io.read_json_safe(path).get("enabled") is True


def control(agent: str, scope: str, session: object, default: bool, action: str) -> str:
    if action in {"on", "off"}:
        config_io.atomic_write_json(_path(agent, scope, session), {"enabled": action == "on"})
    elif action != "status":
        raise ValueError("Choose on, off or status.")
    return "on" if enabled(agent, scope, session, default) else "off"


def cleanup(agent: str) -> None:
    directory = config_io.APP_DIR / f"native-{agent}-sessions"
    if not directory.is_dir() or directory.is_symlink():
        return
    for marker in directory.iterdir():
        if re.fullmatch(r"[0-9a-f]{64}\.(?:json|off)", marker.name):
            marker.unlink(missing_ok=True)
