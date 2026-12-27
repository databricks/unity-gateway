"""Lazy, fail-closed launch gate between user AI invocation and the MDM writer daemon.

When a machine has no root-owned ``daemon.json`` installed, every helper here is
a fast no-op so ordinary non-MDM ``ug`` users see zero behavior change.

On a daemon-managed machine:
- Before launching a governed CLI agent (``claude``, ``codex``) or relaunching a
  blocked Desktop app, queries the verified ``_ugwriter`` daemon's ``status()``.
- If the session is ``ready`` (within ``session_ttl_seconds``), launch proceeds
  immediately with zero prompts.
- If the session is ``signed_out`` or ``expired``, pauses the launch, requires
  interactive Databricks browser sign-in (forcing a fresh ``databricks auth login``
  when expired), sends the short-lived access token to ``_ugwriter`` to apply
  elevated configuration, and only allows launch after ``_ugwriter`` succeeds.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ucode import databricks
from ucode.daemon.agent import default_user_token_provider, scrub_user_auth_overrides
from ucode.daemon.client import DaemonClient
from ucode.daemon.config import (
    DEFAULT_DAEMON_CONFIG_PATH,
    DaemonConfig,
    DaemonConfigError,
    load_daemon_config,
)
from ucode.daemon.peer_auth import PeerAuthError
from ucode.daemon.protocol import DaemonProtocolError, DaemonResponse
from ucode.os_compatibility import subprocess_cross_os

logger = logging.getLogger(__name__)


class DaemonGateError(RuntimeError):
    """Raised when the MDM daemon gate blocks an AI launch (fail-closed)."""


ForceLoginFn = Callable[[str], None]
TokenProviderFn = Callable[[str, bool], str | None]


def force_interactive_user_login(workspace: str) -> None:
    """Force a fresh host-scoped browser OAuth sign-in via ``databricks auth login``.

    Passes a scrubbed environment copy without ``--profile`` so existing PAT or M2M
    profiles in ``~/.databrickscfg`` are never rewritten and the caller's ``os.environ``
    is preserved untouched.
    """
    env = dict(os.environ)
    scrub_user_auth_overrides(env)
    env["DATABRICKS_HOST"] = workspace
    cmd = [databricks.databricks_cli_path(), "auth", "login", "--host", workspace]
    try:
        res = subprocess_cross_os.run(cmd, env=env, timeout=300, check=False)
        if res.returncode != 0:
            raise RuntimeError("`databricks auth login` failed.")
    finally:
        databricks.clear_databricks_token_cache()


def load_active_daemon_config(
    config_path: Path = DEFAULT_DAEMON_CONFIG_PATH,
    *,
    expected_owner_uid: int | None = 0,
    stop_at: Path | None = None,
) -> DaemonConfig | None:
    """Return the validated daemon config if this machine is daemon-managed, else None.

    If the config file exists on disk but fails security validation (e.g. symlink
    or tampered permissions), raises ``DaemonGateError`` (fail-closed) rather than
    silently bypassing enforcement.
    """
    if not config_path.exists() and not config_path.is_symlink():
        return None
    try:
        return load_daemon_config(
            config_path,
            expected_owner_uid=expected_owner_uid,
            stop_at=stop_at,
        )
    except DaemonConfigError as exc:
        raise DaemonGateError(
            f"Unity Gateway MDM daemon configuration is invalid ({exc}); refusing launch."
        ) from exc


@dataclass(frozen=True)
class GateResult:
    """Outcome of checking or satisfying the lazy MDM daemon gate."""

    managed: bool
    refreshed: bool
    status: str
    user: str | None = None
    expires_at: str | None = None


def ensure_daemon_session(
    config: DaemonConfig,
    *,
    target_label: str,
    client: DaemonClient | None = None,
    token_provider: TokenProviderFn = default_user_token_provider,
    force_login_fn: ForceLoginFn = force_interactive_user_login,
    status_printer: Callable[[str], None] | None = None,
    refresh_if_ready: bool = False,
) -> GateResult:
    """Ensure ``_ugwriter`` has an active, non-expired configuration for the current user.

    When ``refresh_if_ready`` is True (used by manual "Refresh Config Now" in the
    menu bar), also performs a refresh against Databricks even when ``status`` is
    already ``ready``.

    Raises :class:`DaemonGateError` (fail-closed) if the daemon is unreachable,
    the user cancels sign-in, or the elevated config refresh fails.
    """
    ipc = DaemonClient(config.socket_path) if client is None else client
    printer = status_printer or (lambda msg: print(msg, file=sys.stderr))

    try:
        st: DaemonResponse = ipc.status()
    except (PeerAuthError, DaemonProtocolError, TimeoutError, OSError) as exc:
        raise DaemonGateError(
            f"Unity Gateway MDM daemon is not reachable ({exc}); refusing to launch {target_label}."
        ) from exc

    if not st.ok:
        raise DaemonGateError(
            f"Unity Gateway MDM daemon rejected status check ({st.status}: {st.error}); "
            f"refusing to launch {target_label}."
        )

    if st.status == "ready" and not st.expired and not refresh_if_ready:
        return GateResult(
            managed=True,
            refreshed=False,
            status="ready",
            user=st.user,
            expires_at=st.expires_at,
        )

    is_expired = st.status in ("expired", "expired_unenforced") or bool(st.expired)
    if st.status != "ready":
        reason = (
            "your Unity Gateway session has expired"
            if is_expired
            else "this machine has not been configured for your user yet"
        )
        printer(
            f"Databricks sign-in required before launching {target_label} ({reason}). "
            "Opening browser..."
        )

    token: str | None = None
    if is_expired:
        # Expired TTL requires a fresh interactive sign-in rather than reusing a cached token.
        try:
            force_login_fn(config.workspace)
        except Exception as exc:
            raise DaemonGateError(
                f"Databricks sign-in failed or was cancelled ({type(exc).__name__}); "
                f"refusing to launch {target_label}."
            ) from exc
        token = token_provider(config.workspace, False)
    else:
        # First-time launch: reuse an already-cached user OAuth token if valid, else open browser.
        token = token_provider(config.workspace, False)
        if not token:
            token = token_provider(config.workspace, True)

    if not token:
        raise DaemonGateError(
            f"Databricks sign-in did not complete; refusing to launch {target_label}."
        )

    try:
        resp = ipc.refresh(token)
    except (PeerAuthError, DaemonProtocolError, TimeoutError, OSError) as exc:
        raise DaemonGateError(
            f"Failed to configure system via Unity Gateway daemon ({exc}); "
            f"refusing to launch {target_label}."
        ) from exc
    finally:
        token = None

    if not resp.ok:
        raise DaemonGateError(
            f"Unity Gateway daemon could not apply configuration ({resp.status}: {resp.error}); "
            f"refusing to launch {target_label}."
        )

    logger.info("Daemon gate refreshed managed config before launching %s.", target_label)
    return GateResult(
        managed=True,
        refreshed=True,
        status=resp.status,
        user=resp.user,
        expires_at=resp.expires_at,
    )


def ensure_daemon_ready_for_cli_launch(
    tool: str,
    *,
    config_path: Path = DEFAULT_DAEMON_CONFIG_PATH,
    client: DaemonClient | None = None,
    token_provider: TokenProviderFn = default_user_token_provider,
    force_login_fn: ForceLoginFn = force_interactive_user_login,
    expected_owner_uid: int | None = 0,
    stop_at: Path | None = None,
) -> GateResult:
    """Gate a ``ug <tool>`` CLI launch when the machine is governed by the MDM daemon."""
    if sys.platform == "win32":
        return GateResult(managed=False, refreshed=False, status="unmanaged")
    config = load_active_daemon_config(
        config_path,
        expected_owner_uid=expected_owner_uid,
        stop_at=stop_at,
    )
    if config is None or tool not in config.agents:
        return GateResult(managed=False, refreshed=False, status="unmanaged")
    return ensure_daemon_session(
        config,
        target_label=tool,
        client=client,
        token_provider=token_provider,
        force_login_fn=force_login_fn,
    )
