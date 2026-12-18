"""Privileged MDM daemon and per-user sign-in agent for Unity Gateway.

Keep package-level imports minimal and cross-OS safe: the privileged writer
service imports ``ucode.daemon.config``, ``protocol``, and ``peer_auth`` without
pulling in user-session agent code or POSIX-only modules on Windows.
"""

from ucode.daemon.config import DaemonConfig, DaemonConfigError, load_daemon_config
from ucode.daemon.protocol import (
    MAX_MESSAGE_BYTES,
    MAX_TOKEN_BYTES,
    PROTOCOL_VERSION,
    DaemonProtocolError,
    DaemonRequest,
    DaemonResponse,
)

__all__ = [
    "DaemonConfig",
    "DaemonConfigError",
    "DaemonProtocolError",
    "DaemonRequest",
    "DaemonResponse",
    "MAX_MESSAGE_BYTES",
    "MAX_TOKEN_BYTES",
    "PROTOCOL_VERSION",
    "load_daemon_config",
]
