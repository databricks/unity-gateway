"""OS-level peer authentication for local Unix domain sockets.

Provides mutual identity verification:
- Server side: extracts the connecting client's kernel-verified UID (and PID
  when available) via ``LOCAL_PEERCRED`` / ``LOCAL_PEERPID`` on macOS or
  ``SO_PEERCRED`` on Linux.
- Client side: before transmitting any bearer token, verifies the socket path
  and parent directory ownership/permissions AND verifies the connected server's
  peer UID so a local attacker cannot squat the socket path to harvest tokens.
"""

from __future__ import annotations

import os
import socket
import stat
import struct
import sys
from dataclasses import dataclass
from pathlib import Path

from ucode.daemon.config import MACOS_SYSTEM_SYMLINK_ANCESTORS, verify_secure_path

# macOS <sys/un.h> constants for Unix domain socket peer credentials.
_SOL_LOCAL = 0
_LOCAL_PEERCRED = 0x001
_LOCAL_PEERPID = 0x002
_XUCRED_VERSION = 0
_XUCRED_NGROUPS = 16
# struct xucred { u_int cr_version; uid_t cr_uid; short cr_ngroups; gid_t cr_groups[16]; };
# On macOS (64-bit little-endian): 4-byte uint, 4-byte uint, 2-byte short + 2-byte pad, 16*4-byte uint.
_XUCRED_FMT = "=IIh2x16I"


class PeerAuthError(PermissionError):
    """Raised when kernel peer credentials or socket path ownership fail verification."""


@dataclass(frozen=True)
class PeerCredentials:
    """Kernel-verified identity of the remote endpoint on a Unix domain socket."""

    uid: int
    gid: int | None = None
    pid: int | None = None


def get_peer_credentials(conn: socket.socket) -> PeerCredentials:
    """Return kernel-verified peer credentials for a connected Unix domain socket."""
    if sys.platform == "darwin":
        try:
            raw = conn.getsockopt(_SOL_LOCAL, _LOCAL_PEERCRED, struct.calcsize(_XUCRED_FMT))
            fields = struct.unpack(_XUCRED_FMT, raw)
            version, uid, ngroups = fields[0], fields[1], fields[2]
            if version != _XUCRED_VERSION:
                raise PeerAuthError(f"Unexpected macOS xucred version: {version}")
            gid = fields[3] if ngroups > 0 else None
        except OSError as exc:
            raise PeerAuthError(f"Could not read macOS LOCAL_PEERCRED: {exc}") from exc

        pid: int | None = None
        try:
            raw_pid = conn.getsockopt(_SOL_LOCAL, _LOCAL_PEERPID, struct.calcsize("i"))
            (pid,) = struct.unpack("i", raw_pid)
        except OSError:
            pid = None
        return PeerCredentials(uid=uid, gid=gid, pid=pid)

    if sys.platform.startswith("linux"):
        so_peercred = getattr(socket, "SO_PEERCRED", None)
        if so_peercred is None:
            raise PeerAuthError("SO_PEERCRED is unavailable on this Python build.")
        try:
            raw = conn.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("3i"))
            pid, uid, gid = struct.unpack("3i", raw)
        except OSError as exc:
            raise PeerAuthError(f"Could not read Linux SO_PEERCRED: {exc}") from exc
        return PeerCredentials(uid=uid, gid=gid, pid=pid)

    raise PeerAuthError(f"Unix socket peer authentication is unsupported on {sys.platform}.")


def verify_server_socket_path(
    socket_path: Path,
    *,
    expected_dir_owner_uid: int | None = 0,
    allowed_socket_owner_uids: frozenset[int] | None = None,
    stop_at: Path | None = None,
) -> None:
    """Verify the writer socket and its parent directories before connecting or sending tokens."""
    allow_symlinks = MACOS_SYSTEM_SYMLINK_ANCESTORS if stop_at is None else frozenset()
    try:
        verify_secure_path(
            socket_path.parent,
            expected_owner_uid=expected_dir_owner_uid,
            expect_dir=True,
            allow_symlink_ancestors=allow_symlinks,
            stop_at=stop_at,
        )
    except Exception as exc:
        raise PeerAuthError(f"Untrusted daemon socket directory: {exc}") from exc

    try:
        st = os.lstat(socket_path)
    except OSError as exc:
        raise PeerAuthError(f"Daemon socket is missing or inaccessible: {socket_path}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise PeerAuthError(f"Refusing symlink at daemon socket path: {socket_path}")
    if not stat.S_ISSOCK(st.st_mode):
        raise PeerAuthError(f"Path is not a Unix domain socket: {socket_path}")
    if allowed_socket_owner_uids is not None and st.st_uid not in allowed_socket_owner_uids:
        raise PeerAuthError(
            f"Untrusted daemon socket owner uid={st.st_uid} (expected one of "
            f"{sorted(allowed_socket_owner_uids)})."
        )


def verify_connected_server_peer(
    conn: socket.socket,
    *,
    allowed_server_uids: frozenset[int],
) -> PeerCredentials:
    """Verify the connected daemon process UID before transmitting any access token."""
    creds = get_peer_credentials(conn)
    if creds.uid not in allowed_server_uids:
        raise PeerAuthError(
            f"Refusing to send credentials to unexpected daemon peer uid={creds.uid} "
            f"(allowed: {sorted(allowed_server_uids)})."
        )
    return creds
