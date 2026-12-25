"""Per-user sign-in and background refresh agent (macOS ``LaunchAgent`` / logon helper).

Runs strictly as the logged-in standard user (never root, never ``_ugwriter``):
- Reads the admin-configured workspace URL from the verified root-owned daemon
  config (or from the verified daemon's ``status()`` response).
- Scrubs all ``DATABRICKS_*`` environment variables and calls the Databricks CLI
  user-OAuth cache directly without selecting M2M profiles from
  ``~/.databrickscfg`` and without binding the access token into metrics.
- Refresh tokens stay inside the user's session (``~/.databricks/token-cache.json``);
  only a short-lived 1-hour access token crosses the peer-verified Unix socket.
- Enforces a cooldown between interactive browser login prompts so declined or
  expired sessions re-prompt cleanly without spamming browser tabs.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from pathlib import Path

from ucode import databricks, tls
from ucode.daemon.client import DaemonClient, resolve_default_server_uids
from ucode.daemon.config import (
    DEFAULT_DAEMON_CONFIG_PATH,
    DEFAULT_REFRESH_INTERVAL_SECONDS,
    DaemonConfig,
    DaemonConfigError,
    load_daemon_config,
    validate_workspace_url,
)
from ucode.daemon.peer_auth import PeerAuthError
from ucode.daemon.protocol import DaemonProtocolError, DaemonResponse

logger = logging.getLogger(__name__)

DEFAULT_INTERACTIVE_PROMPT_COOLDOWN_SECONDS = 900.0  # 15 minutes between browser prompts
_DEFAULT_RETRY_BACKOFF_SECONDS = 60.0


def scrub_user_auth_overrides(env: MutableMapping[str, str] | None = None) -> None:
    """Clear all ``DATABRICKS_*`` env vars so SP/PAT/Azure overrides cannot hijack user OAuth."""
    target = os.environ if env is None else env
    for key in list(target.keys()):
        if key.startswith("DATABRICKS_"):
            target.pop(key, None)


TokenProvider = Callable[[str, bool], str | None]


def default_user_token_provider(workspace: str, allow_interactive: bool) -> str | None:
    """Fetch a short-lived user OAuth access token from the shared Databricks CLI cache.

    Calls ``databricks._get_databricks_token_for_profile`` directly with
    ``profile=None`` and ``untimed=True`` while temporarily scrubbing ``DATABRICKS_*``
    in ``os.environ`` (and restoring them on exit so in-process callers such as
    ``ug claude`` keep their caller environment intact).
    """
    saved_env = {k: v for k, v in os.environ.items() if k.startswith("DATABRICKS_")}
    scrub_user_auth_overrides()
    try:
        token = databricks._get_databricks_token_for_profile(
            workspace,
            None,
            force_refresh=False,
            browser_login=allow_interactive,
            allow_reauth=allow_interactive,
            untimed=True,
        )
    except Exception as exc:
        logger.info(
            "User token fetch (interactive=%s) did not complete: %s",
            allow_interactive,
            type(exc).__name__,
        )
        return None
    finally:
        for k, v in saved_env.items():
            os.environ[k] = v
    return token if isinstance(token, str) and token.strip() else None


@dataclass(frozen=True)
class SyncOutcome:
    """Non-secret summary of a single agent sync attempt."""

    ok: bool
    status: str
    changed: bool = False
    prompted_login: bool = False
    error: str | None = None


class UserSignInAgent:
    """Coordinates user OAuth sign-in and verified IPC refreshes with the writer daemon."""

    def __init__(
        self,
        workspace: str,
        client: DaemonClient,
        *,
        token_provider: TokenProvider = default_user_token_provider,
        refresh_interval_seconds: int = DEFAULT_REFRESH_INTERVAL_SECONDS,
        interactive_cooldown_seconds: float = DEFAULT_INTERACTIVE_PROMPT_COOLDOWN_SECONDS,
        retry_backoff_seconds: float = _DEFAULT_RETRY_BACKOFF_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.workspace = workspace
        self.client = client
        self._token_provider = token_provider
        self.refresh_interval_seconds = refresh_interval_seconds
        self._interactive_cooldown_seconds = interactive_cooldown_seconds
        self._retry_backoff_seconds = retry_backoff_seconds
        self._clock = clock
        self._last_prompt_at: float | None = None

    def _can_prompt_now(self) -> bool:
        if self._last_prompt_at is None:
            return True
        return (self._clock() - self._last_prompt_at) >= self._interactive_cooldown_seconds

    def sync_once(self, *, allow_interactive: bool = False) -> SyncOutcome:
        """Obtain a user access token and send a verified refresh request to the writer daemon."""
        # Always attempt silent cache/refresh first so signed-in users never see a browser flash.
        token = self._token_provider(self.workspace, False)
        prompted = False

        if not token and allow_interactive and self._can_prompt_now():
            self._last_prompt_at = self._clock()
            prompted = True
            token = self._token_provider(self.workspace, True)

        if not token:
            return SyncOutcome(
                ok=False,
                status="auth_required",
                prompted_login=prompted,
                error="No cached Databricks user session; interactive sign-in required.",
            )

        try:
            resp: DaemonResponse = self.client.refresh(token)
        except (PeerAuthError, DaemonProtocolError, TimeoutError, OSError) as exc:
            # Never echo raw token; PeerAuthError / OSError messages contain only path/UID info.
            return SyncOutcome(
                ok=False,
                status="ipc_error",
                prompted_login=prompted,
                error=str(exc),
            )
        finally:
            # Drop reference promptly; token is never written to disk or logged.
            token = None

        return SyncOutcome(
            ok=resp.ok,
            status=resp.status,
            changed=bool(resp.changed),
            prompted_login=prompted,
            error=resp.error,
        )

    def run_loop(
        self,
        *,
        stop_event: threading.Event | None = None,
        allow_interactive: bool = True,
    ) -> None:
        """Run an initial sync and then periodically refresh on ``refresh_interval_seconds``.

        When ``allow_interactive`` is True, expired or declined sessions re-prompt
        only once ``interactive_cooldown_seconds`` has elapsed.
        """
        stopper = threading.Event() if stop_event is None else stop_event
        while not stopper.is_set():
            outcome = self.sync_once(allow_interactive=allow_interactive)
            logger.info(
                "UG agent sync: ok=%s status=%s changed=%s prompted=%s",
                outcome.ok,
                outcome.status,
                outcome.changed,
                outcome.prompted_login,
            )
            if outcome.ok:
                wait_seconds = float(self.refresh_interval_seconds)
            elif outcome.status == "auth_required" and allow_interactive:
                # Sleep until the next prompt window (or refresh interval) instead of
                # spawning `databricks auth token` every minute while signed out.
                wait_seconds = min(
                    float(self.refresh_interval_seconds),
                    float(self._interactive_cooldown_seconds),
                )
            else:
                wait_seconds = min(
                    float(self.refresh_interval_seconds),
                    float(self._retry_backoff_seconds),
                )
            if stopper.wait(timeout=wait_seconds):
                break


def _resolve_config_or_daemon_status(
    config_path: Path,
    client: DaemonClient,
) -> tuple[str, int, DaemonClient]:
    """Load workspace and refresh interval from root-owned config, else verified daemon status."""
    try:
        cfg: DaemonConfig = load_daemon_config(config_path)
        tuned_client = DaemonClient(
            cfg.socket_path,
            allowed_server_uids=client.allowed_server_uids,
            expected_dir_owner_uid=client.expected_dir_owner_uid,
            stop_at=client.stop_at,
            timeout_seconds=client.timeout_seconds,
        )
        return cfg.workspace, cfg.refresh_interval_seconds, tuned_client
    except DaemonConfigError as exc:
        logger.warning(
            "Could not load daemon config from %s (%s); querying verified daemon status.",
            config_path,
            exc,
        )
        status = client.status()
        if not status.ok or not status.workspace:
            raise DaemonConfigError(
                "Could not read daemon config or query workspace from verified writer daemon."
            ) from None
        workspace = validate_workspace_url(status.workspace)
        return workspace, DEFAULT_REFRESH_INTERVAL_SECONDS, client


def main(argv: list[str] | None = None) -> int:
    """Entrypoint for ``python -I -m ucode.daemon.agent``."""
    tls.apply()
    scrub_user_auth_overrides()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if hasattr(os, "geteuid") and os.geteuid() in resolve_default_server_uids():
        print(
            "ug-signin-agent: refusing to run as root or the writer service account; "
            "run as the logged-in user.",
            file=sys.stderr,
        )
        return 2

    parser = argparse.ArgumentParser(
        prog="ug-signin-agent",
        description="Unity Gateway per-user OAuth sign-in and refresh agent.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_DAEMON_CONFIG_PATH,
        help="Path to the root-owned daemon configuration JSON.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single sync attempt and exit.",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="Allow opening a browser for Databricks OAuth login if not signed in.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Print sanitized daemon status and exit.",
    )
    parser.add_argument(
        "--status-json",
        action="store_true",
        help="Print sanitized daemon status as a single JSON object and exit.",
    )
    parser.add_argument(
        "--sign-in",
        action="store_true",
        help="Manually sign in to Databricks (or refresh config if already ready) via the daemon.",
    )
    parser.add_argument(
        "--sign-out",
        action="store_true",
        help="Sign out of the daemon session and restore pre-login deny baselines.",
    )
    parser.add_argument(
        "--watch-desktop",
        action="store_true",
        help="Standby mode (inactive at OS login): intercept gated Desktop app launches "
        "when unconfigured or expired, prompt Databricks login, refresh, and relaunch.",
    )
    args = parser.parse_args(argv)

    base_client = DaemonClient()
    try:
        workspace, refresh_interval, client = _resolve_config_or_daemon_status(
            args.config, base_client
        )
    except (DaemonConfigError, PeerAuthError, DaemonProtocolError, TimeoutError, OSError) as exc:
        print(f"ug-signin-agent: {exc}", file=sys.stderr)
        return 2

    if args.status or args.status_json:
        try:
            resp = client.status()
        except (PeerAuthError, DaemonProtocolError, TimeoutError, OSError) as exc:
            print(f"ug-signin-agent: {exc}", file=sys.stderr)
            return 1
        if args.status_json:
            print(
                json.dumps(
                    {
                        "ok": resp.ok,
                        "status": resp.status,
                        "workspace": resp.workspace,
                        "user": resp.user,
                        "update_time": resp.update_time,
                        "expires_at": resp.expires_at,
                        "expired": resp.expired,
                        "error": resp.error,
                    },
                    separators=(",", ":"),
                )
            )
        else:
            print(
                f"status={resp.status} workspace={resp.workspace} "
                f"user={resp.user or '-'} update_time={resp.update_time or '-'} "
                f"expires_at={resp.expires_at or '-'}"
            )
        return 0 if resp.ok else 1

    if args.sign_in:
        from ucode.daemon.gate import DaemonGateError, ensure_daemon_session

        try:
            cfg = load_daemon_config(args.config)
            ensure_daemon_session(
                cfg,
                target_label="Unity Gateway",
                client=client,
                refresh_if_ready=True,
            )
        except (DaemonConfigError, DaemonGateError) as exc:
            print(f"ug-signin-agent: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.sign_out:
        try:
            resp = client.sign_out()
        except (PeerAuthError, DaemonProtocolError, TimeoutError, OSError) as exc:
            print(f"ug-signin-agent: {exc}", file=sys.stderr)
            return 1
        if not resp.ok:
            print(f"ug-signin-agent: {resp.status}: {resp.error}", file=sys.stderr)
            return 1
        return 0

    if args.watch_desktop:
        from ucode.daemon.desktop_gate import DesktopLaunchGate

        try:
            cfg = load_daemon_config(args.config)
        except DaemonConfigError as exc:
            print(f"ug-signin-agent: {exc}", file=sys.stderr)
            return 2

        stop_event = threading.Event()

        def _handle_watch_signal(_signum: int, _frame: object) -> None:
            stop_event.set()

        signal.signal(signal.SIGTERM, _handle_watch_signal)
        signal.signal(signal.SIGINT, _handle_watch_signal)

        gate = DesktopLaunchGate(cfg, client)
        gate.run_forever(stop_event=stop_event)
        return 0

    agent = UserSignInAgent(
        workspace,
        client,
        refresh_interval_seconds=refresh_interval,
    )

    if args.once:
        outcome = agent.sync_once(allow_interactive=args.interactive)
        if not outcome.ok:
            print(f"ug-signin-agent: {outcome.status}: {outcome.error}", file=sys.stderr)
            return 1
        return 0

    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    agent.run_loop(stop_event=stop_event, allow_interactive=args.interactive)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
