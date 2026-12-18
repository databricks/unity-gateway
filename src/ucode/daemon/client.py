"""Verified Unix domain socket client for talking to the Unity Gateway writer daemon.

Security invariants:
- Before connecting, verifies that the socket path is not a symlink and lives
  inside a root-owned, non-group/world-writable directory.
- After connecting and **before transmitting any access token**, verifies the
  kernel-reported peer UID of the server process (``LOCAL_PEERCRED`` /
  ``SO_PEERCRED``) against the allowed service UIDs (``_ugwriter`` and/or
  ``root``). A local attacker squatting a socket path cannot harvest tokens.
- Uses a single monotonic deadline across connect, send, and response read.
- Access tokens are never logged or embedded in raised exceptions.
"""

from __future__ import annotations

import socket
import sys
import time
from pathlib import Path

from ucode.daemon.config import DEFAULT_SOCKET_PATH
from ucode.daemon.peer_auth import (
    PeerAuthError,
    verify_connected_server_peer,
    verify_server_socket_path,
)
from ucode.daemon.protocol import (
    DEFAULT_SOCKET_TIMEOUT_SECONDS,
    DaemonRequest,
    DaemonResponse,
    read_bounded_line,
)

DEFAULT_WRITER_USERNAME = "_ugwriter"


def resolve_default_server_uids(writer_username: str = DEFAULT_WRITER_USERNAME) -> frozenset[int]:
    """Return the kernel UIDs trusted to run the privileged writer daemon (``_ugwriter`` + root)."""
    uids = {0}
    if sys.platform != "win32":
        try:
            import pwd

            uids.add(pwd.getpwnam(writer_username).pw_uid)
        except (ImportError, KeyError):
            pass
    return frozenset(uids)


class DaemonClient:
    """Authenticating IPC client for the privileged Unity Gateway writer daemon."""

    def __init__(
        self,
        socket_path: Path = DEFAULT_SOCKET_PATH,
        *,
        allowed_server_uids: frozenset[int] | None = None,
        expected_dir_owner_uid: int | None = 0,
        stop_at: Path | None = None,
        timeout_seconds: float = DEFAULT_SOCKET_TIMEOUT_SECONDS,
    ) -> None:
        self.socket_path = socket_path
        self.allowed_server_uids = (
            resolve_default_server_uids()
            if allowed_server_uids is None
            else frozenset(allowed_server_uids)
        )
        self.expected_dir_owner_uid = expected_dir_owner_uid
        self.stop_at = stop_at
        self.timeout_seconds = timeout_seconds

    def send(self, request: DaemonRequest) -> DaemonResponse:
        """Verify the daemon socket and peer UID, send ``request``, and return the response."""
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None or sys.platform == "win32":
            raise PeerAuthError("Unix domain socket IPC client is unsupported on this OS.")

        verify_server_socket_path(
            self.socket_path,
            expected_dir_owner_uid=self.expected_dir_owner_uid,
            allowed_socket_owner_uids=self.allowed_server_uids,
            stop_at=self.stop_at,
        )
        wire_bytes = request.to_wire_bytes()
        deadline = time.monotonic() + self.timeout_seconds

        def _remaining() -> float:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("Daemon IPC call exceeded total timeout.")
            return rem

        with socket.socket(af_unix, socket.SOCK_STREAM) as conn:
            conn.settimeout(_remaining())
            conn.connect(str(self.socket_path))
            # CRITICAL: verify server UID BEFORE sending a single byte (protects access_token).
            verify_connected_server_peer(conn, allowed_server_uids=self.allowed_server_uids)
            conn.settimeout(_remaining())
            conn.sendall(wire_bytes)
            resp_bytes = read_bounded_line(conn, total_timeout_seconds=_remaining())
            return DaemonResponse.from_wire_bytes(resp_bytes)

    def status(self) -> DaemonResponse:
        """Query non-secret daemon sync status."""
        return self.send(DaemonRequest(command="status"))

    def refresh(self, access_token: str) -> DaemonResponse:
        """Send a short-lived user OAuth access token to trigger a managed-config refresh."""
        return self.send(DaemonRequest(command="refresh", access_token=access_token))

    def sign_out(self) -> DaemonResponse:
        """Clear the calling user's active session state in the writer daemon."""
        return self.send(DaemonRequest(command="sign_out"))
