"""Strict, bounded JSON-lines IPC protocol for the Unity Gateway writer daemon.

Security invariants:
- Only three commands are accepted: ``refresh``, ``status``, and ``sign_out``.
- Unknown fields are rejected so callers cannot smuggle workspace URLs, file
  paths, or config overrides.
- Payload sizes and token lengths are strictly capped before JSON parsing.
- Access tokens are never included in error messages, ``repr()``, or responses.
"""

from __future__ import annotations

import json
import socket
import time
from dataclasses import dataclass
from typing import Literal

PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 16 * 1024
MAX_TOKEN_BYTES = 8 * 1024
DEFAULT_SOCKET_TIMEOUT_SECONDS = 30.0

CommandName = Literal["refresh", "status", "sign_out"]

_ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "refresh": frozenset({"version", "command", "access_token"}),
    "status": frozenset({"version", "command"}),
    "sign_out": frozenset({"version", "command"}),
}


class DaemonProtocolError(ValueError):
    """Raised when an IPC message violates framing, size, or schema rules."""


@dataclass(frozen=True, repr=False)
class DaemonRequest:
    """Validated IPC request sent from a user-session client to the writer."""

    command: CommandName
    access_token: str | None = None
    version: int = PROTOCOL_VERSION

    def __repr__(self) -> str:
        has_token = self.access_token is not None
        return f"DaemonRequest(command={self.command!r}, version={self.version}, has_token={has_token})"

    def to_wire_bytes(self) -> bytes:
        payload: dict[str, object] = {
            "version": self.version,
            "command": self.command,
        }
        if self.access_token is not None:
            payload["access_token"] = self.access_token
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > MAX_MESSAGE_BYTES:
            raise DaemonProtocolError("IPC request exceeds maximum allowed size.")
        return encoded


@dataclass(frozen=True)
class DaemonResponse:
    """Sanitized response returned by the writer daemon (never contains tokens)."""

    ok: bool
    status: str
    error: str | None = None
    workspace: str | None = None
    user: str | None = None
    update_time: str | None = None
    changed: bool | None = None
    last_refresh_at: str | None = None
    expires_at: str | None = None
    expired: bool | None = None
    protocol_version: int = PROTOCOL_VERSION

    def to_wire_bytes(self) -> bytes:
        payload: dict[str, object] = {
            "protocol_version": self.protocol_version,
            "ok": self.ok,
            "status": self.status,
        }
        if self.error is not None:
            payload["error"] = self.error
        if self.workspace is not None:
            payload["workspace"] = self.workspace
        if self.user is not None:
            payload["user"] = self.user
        if self.update_time is not None:
            payload["update_time"] = self.update_time
        if self.changed is not None:
            payload["changed"] = self.changed
        if self.last_refresh_at is not None:
            payload["last_refresh_at"] = self.last_refresh_at
        if self.expires_at is not None:
            payload["expires_at"] = self.expires_at
        if self.expired is not None:
            payload["expired"] = self.expired
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > MAX_MESSAGE_BYTES:
            raise DaemonProtocolError("IPC response exceeds maximum allowed size.")
        return encoded

    @classmethod
    def from_wire_bytes(cls, raw: bytes) -> DaemonResponse:
        if len(raw) > MAX_MESSAGE_BYTES:
            raise DaemonProtocolError("IPC response exceeds maximum allowed size.")
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DaemonProtocolError("IPC response is not valid UTF-8 JSON.") from exc
        if not isinstance(obj, dict):
            raise DaemonProtocolError("IPC response must be a JSON object.")
        ok = obj.get("ok")
        status = obj.get("status")
        if not isinstance(ok, bool) or not isinstance(status, str):
            raise DaemonProtocolError(
                "IPC response missing required boolean 'ok' or string 'status'."
            )
        protocol_version = obj.get("protocol_version", PROTOCOL_VERSION)
        if not isinstance(protocol_version, int) or isinstance(protocol_version, bool):
            raise DaemonProtocolError("IPC response 'protocol_version' must be an integer.")
        error = obj.get("error")
        workspace = obj.get("workspace")
        user = obj.get("user")
        update_time = obj.get("update_time")
        changed = obj.get("changed")
        last_refresh_at = obj.get("last_refresh_at")
        expires_at = obj.get("expires_at")
        expired = obj.get("expired")
        for field_name, val in (
            ("error", error),
            ("workspace", workspace),
            ("user", user),
            ("update_time", update_time),
            ("last_refresh_at", last_refresh_at),
            ("expires_at", expires_at),
        ):
            if val is not None and not isinstance(val, str):
                raise DaemonProtocolError(f"IPC response field '{field_name}' must be a string.")
        for field_name, val in (("changed", changed), ("expired", expired)):
            if val is not None and not isinstance(val, bool):
                raise DaemonProtocolError(f"IPC response field '{field_name}' must be a boolean.")
        return cls(
            ok=ok,
            status=status,
            error=error,
            workspace=workspace,
            user=user,
            update_time=update_time,
            changed=changed,
            last_refresh_at=last_refresh_at,
            expires_at=expires_at,
            expired=expired,
            protocol_version=protocol_version,
        )


def validate_access_token(token: object) -> str:
    """Validate that a bearer token is a bounded, printable ASCII string without whitespace."""
    if not isinstance(token, str) or not token:
        raise DaemonProtocolError("Field 'access_token' must be a non-empty string.")
    raw = token.encode("utf-8")
    if len(raw) > MAX_TOKEN_BYTES:
        raise DaemonProtocolError("Field 'access_token' exceeds maximum allowed length.")
    # Reject control characters, whitespace, and non-ASCII bytes to prevent HTTP header injection.
    for ch in token:
        code = ord(ch)
        if code < 0x21 or code > 0x7E:
            raise DaemonProtocolError("Field 'access_token' contains disallowed characters.")
    return token


def parse_request_bytes(raw: bytes) -> DaemonRequest:
    """Parse and strictly validate a raw IPC request frame."""
    if len(raw) > MAX_MESSAGE_BYTES:
        raise DaemonProtocolError("IPC request exceeds maximum allowed size.")
    if not raw.strip():
        raise DaemonProtocolError("IPC request is empty.")
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DaemonProtocolError("IPC request is not valid UTF-8 JSON.") from exc
    if not isinstance(obj, dict):
        raise DaemonProtocolError("IPC request must be a JSON object.")

    version = obj.get("version", PROTOCOL_VERSION)
    if isinstance(version, bool) or version != PROTOCOL_VERSION:
        raise DaemonProtocolError(f"Unsupported IPC protocol version: expected {PROTOCOL_VERSION}.")

    command = obj.get("command")
    if not isinstance(command, str) or command not in _ALLOWED_FIELDS:
        raise DaemonProtocolError("Unknown or missing IPC command.")

    unknown = set(obj.keys()) - _ALLOWED_FIELDS[command]
    if unknown:
        raise DaemonProtocolError(
            f"Unexpected fields for command '{command}': {', '.join(sorted(unknown))}."
        )

    if command == "refresh":
        token = validate_access_token(obj.get("access_token"))
        return DaemonRequest(command="refresh", access_token=token, version=PROTOCOL_VERSION)
    if command == "status":
        return DaemonRequest(command="status", version=PROTOCOL_VERSION)
    return DaemonRequest(command="sign_out", version=PROTOCOL_VERSION)


def read_bounded_line(
    conn: socket.socket,
    *,
    max_bytes: int = MAX_MESSAGE_BYTES,
    total_timeout_seconds: float = DEFAULT_SOCKET_TIMEOUT_SECONDS,
) -> bytes:
    """Read a single newline-terminated frame from ``conn`` with hard byte and wall-time caps.

    Enforces a monotonic total deadline across all ``recv()`` calls so a slowloris
    client trickling 1 byte per ``recv`` cannot hold a worker open indefinitely.
    """
    deadline = time.monotonic() + total_timeout_seconds
    buf = bytearray()
    while len(buf) <= max_bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("IPC frame read exceeded total connection deadline.")
        conn.settimeout(remaining)
        chunk = conn.recv(min(4096, max_bytes + 1 - len(buf)))
        if not chunk:
            break
        nl = chunk.find(b"\n")
        if nl != -1:
            buf.extend(chunk[:nl])
            if len(buf) > max_bytes:
                raise DaemonProtocolError("IPC frame exceeds maximum allowed size.")
            return bytes(buf)
        buf.extend(chunk)
    if len(buf) > max_bytes:
        raise DaemonProtocolError("IPC frame exceeds maximum allowed size.")
    if not buf:
        raise DaemonProtocolError("Connection closed before receiving a frame.")
    return bytes(buf)
