"""Process-level outbound network blocker for 100% offline mock CI runs.

When `UG_MOCK_BLOCK_OUTBOUND=1` is set, `install_socket_guard()` wraps Python's
`socket.socket.connect` and `connect_ex` so that ONLY loopback (`127.0.0.0/8`,
`::1`, `localhost`) and Unix domain sockets are permitted. Any attempt to open a
socket to a non-loopback address raises `ConnectionRefusedError` immediately.

Used alongside `HTTP_PROXY` / `HTTPS_PROXY` pointing to the loopback mock server,
which rejects `CONNECT` to any non-mocked external host with HTTP 403.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import threading
from typing import Any

_LOCK = threading.Lock()
_ORIG_CONNECT: Any = None
_ORIG_CONNECT_EX: Any = None
_INSTALLED = False

# Databricks / AI Gateway host suffixes intercepted by the loopback HTTPS test proxy.
INTERCEPTED_HOST_SUFFIXES: tuple[str, ...] = (
    ".cloud.databricks.com",
    ".azuredatabricks.net",
    ".gcp.databricks.com",
    ".staging.cloud.databricks.com",
    ".dev.databricks.com",
    ".databricks.mock",
)


def is_loopback_host(host: Any) -> bool:
    """Return True if *host* resolves syntactically to a loopback interface."""
    if not isinstance(host, str):
        return False
    cleaned = host.strip().lower().strip("[]")
    if cleaned in ("localhost", "localhost.", ""):
        return True
    try:
        ip = ipaddress.ip_address(cleaned)
        return ip.is_loopback
    except ValueError:
        return False


def should_intercept_host(host: str, extra_hosts: set[str] | None = None) -> bool:
    """Return True if *host* is a Databricks/AI Gateway workspace host handled by our mock."""
    cleaned = host.strip().lower().strip("[]")
    if not cleaned:
        return False
    if extra_hosts and cleaned in {h.lower() for h in extra_hosts}:
        return True
    return any(cleaned.endswith(suffix) for suffix in INTERCEPTED_HOST_SUFFIXES)


def _check_address(sock: socket.socket, address: Any) -> None:
    family = sock.family
    if family not in (socket.AF_INET, socket.AF_INET6):
        return
    if not isinstance(address, tuple) or not address:
        return
    host = address[0]
    port = address[1] if len(address) > 1 else 0
    if is_loopback_host(host):
        return
    raise ConnectionRefusedError(
        f"Outbound network blocked in offline mock mode (UG_MOCK_BLOCK_OUTBOUND=1): {host}:{port}"
    )


def install_socket_guard() -> bool:
    """Block all non-loopback Python TCP/UDP socket connections in this process."""
    global _ORIG_CONNECT, _ORIG_CONNECT_EX, _INSTALLED
    with _LOCK:
        if _INSTALLED:
            return False
        _ORIG_CONNECT = socket.socket.connect
        _ORIG_CONNECT_EX = socket.socket.connect_ex

        def _guarded_connect(self: socket.socket, address: Any) -> None:
            _check_address(self, address)
            return _ORIG_CONNECT(self, address)

        def _guarded_connect_ex(self: socket.socket, address: Any) -> int:
            _check_address(self, address)
            return _ORIG_CONNECT_EX(self, address)

        socket.socket.connect = _guarded_connect  # type: ignore[method-assign]
        socket.socket.connect_ex = _guarded_connect_ex  # type: ignore[method-assign]
        _INSTALLED = True
        return True


def uninstall_socket_guard() -> bool:
    """Restore original socket.connect / connect_ex (for tests)."""
    global _ORIG_CONNECT, _ORIG_CONNECT_EX, _INSTALLED
    with _LOCK:
        if not _INSTALLED:
            return False
        socket.socket.connect = _ORIG_CONNECT  # type: ignore[method-assign]
        socket.socket.connect_ex = _ORIG_CONNECT_EX  # type: ignore[method-assign]
        _ORIG_CONNECT = None
        _ORIG_CONNECT_EX = None
        _INSTALLED = False
        return True


def is_guard_installed() -> bool:
    with _LOCK:
        return _INSTALLED


def install_if_enabled() -> bool:
    """Install the socket guard if `UG_MOCK_BLOCK_OUTBOUND=1` is set in the environment."""
    if os.environ.get("UG_MOCK_BLOCK_OUTBOUND", "").strip() == "1":
        return install_socket_guard()
    return False
