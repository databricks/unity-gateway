"""Lazy macOS Desktop app launch interceptor for Claude Desktop and Codex Desktop.

Runs inside the logged-in user's ``Aqua`` GUI session (``com.databricks.ugagent``)
and stays completely inactive until the user launches a gated Desktop app:
1. Watches for processes owned by the current user matching configured macOS
   Desktop app bundle IDs (default: Claude Desktop ``com.anthropic.claudefordesktop``
   and Codex / ChatGPT Desktop ``com.openai.codex``, ``com.openai.chat``).
2. If the ``_ugwriter`` daemon reports ``ready`` (active, non-expired session),
   takes no action—the app opens normally.
3. If the daemon reports ``signed_out`` or ``expired``, immediately quits the app
   (while pre-login deny baselines prevent any external inference during that
   window), prompts interactive Databricks OAuth sign-in, calls ``_ugwriter`` to
   apply elevated configuration, and relaunches the app once configured.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from ucode.daemon.agent import default_user_token_provider
from ucode.daemon.client import DaemonClient
from ucode.daemon.config import DaemonConfig, validate_bundle_id
from ucode.daemon.gate import (
    DaemonGateError,
    ForceLoginFn,
    TokenProviderFn,
    ensure_daemon_session,
    force_interactive_user_login,
)
from ucode.daemon.peer_auth import PeerAuthError
from ucode.daemon.protocol import DaemonProtocolError
from ucode.os_compatibility import subprocess_cross_os

logger = logging.getLogger(__name__)

# Known macOS executable path fragments for each supported Desktop app bundle ID.
_BUNDLE_EXECUTABLES: dict[str, tuple[str, ...]] = {
    "com.anthropic.claudefordesktop": ("/Claude.app/Contents/MacOS/Claude",),
    "com.openai.codex": ("/Codex.app/Contents/MacOS/Codex",),
    "com.openai.chat": ("/ChatGPT.app/Contents/MacOS/ChatGPT",),
}

_BUNDLE_DISPLAY_NAMES: dict[str, str] = {
    "com.anthropic.claudefordesktop": "Claude Desktop",
    "com.openai.codex": "Codex",
    "com.openai.chat": "ChatGPT",
}

DEFAULT_POLL_INTERVAL_SECONDS = 1.0
DEFAULT_FAILED_LAUNCH_COOLDOWN_SECONDS = 5.0
_QUIT_WAIT_TIMEOUT_SECONDS = 3.0
_QUIT_POLL_SECONDS = 0.15


@dataclass(frozen=True)
class RunningDesktopApp:
    """A running macOS Desktop app process owned by the current user."""

    bundle_id: str
    pid: int
    display_name: str


ListAppsFn = Callable[[tuple[str, ...]], list[RunningDesktopApp]]
QuitAppFn = Callable[[RunningDesktopApp], bool]
RelaunchAppFn = Callable[[str], bool]
NotifyFn = Callable[[str, str], None]


def list_running_gated_apps(bundle_ids: tuple[str, ...]) -> list[RunningDesktopApp]:
    """List running gated Desktop app main processes owned by the current UID."""
    if sys.platform != "darwin" or not bundle_ids:
        return []
    my_uid = os.getuid()
    res = subprocess_cross_os.run(
        ["/bin/ps", "-axo", "pid=,uid=,comm="],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    if res.returncode != 0:
        return []

    found_by_bundle: dict[str, RunningDesktopApp] = {}
    for line in res.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            uid = int(parts[1])
        except ValueError:
            continue
        if uid != my_uid or pid <= 1:
            continue
        comm = parts[2]
        for bid in bundle_ids:
            if bid in found_by_bundle:
                continue
            markers = _BUNDLE_EXECUTABLES.get(bid, ())
            if any(marker in comm for marker in markers):
                found_by_bundle[bid] = RunningDesktopApp(
                    bundle_id=bid,
                    pid=pid,
                    display_name=_BUNDLE_DISPLAY_NAMES.get(bid, bid),
                )
    return list(found_by_bundle.values())


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _pid_matches_bundle(pid: int, bundle_id: str) -> bool:
    """Re-verify ``pid`` still belongs to the expected Desktop app before sending SIGTERM."""
    if sys.platform != "darwin":
        return _pid_alive(pid)
    res = subprocess_cross_os.run(
        ["/bin/ps", "-p", str(pid), "-o", "uid=,comm="],
        capture_output=True,
        text=True,
        check=False,
        timeout=3,
    )
    if res.returncode != 0:
        return False
    markers = _BUNDLE_EXECUTABLES.get(bundle_id, ())
    my_uid = os.getuid()
    for line in res.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        try:
            uid = int(parts[0])
        except ValueError:
            continue
        if uid == my_uid and any(marker in parts[1] for marker in markers):
            return True
    return False


def quit_desktop_app(app: RunningDesktopApp) -> bool:
    """Gracefully quit ``app`` by validated bundle ID, falling back to SIGTERM on verified PID."""
    bid = validate_bundle_id(app.bundle_id)
    if sys.platform == "darwin":
        subprocess_cross_os.run(
            ["/usr/bin/osascript", "-e", f'quit app id "{bid}"'],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    deadline = time.monotonic() + _QUIT_WAIT_TIMEOUT_SECONDS
    while _pid_alive(app.pid) and time.monotonic() < deadline:
        time.sleep(_QUIT_POLL_SECONDS)
    if _pid_alive(app.pid) and _pid_matches_bundle(app.pid, bid):
        try:
            os.kill(app.pid, signal.SIGTERM)
        except OSError:
            pass
        term_deadline = time.monotonic() + 2.0
        while _pid_alive(app.pid) and time.monotonic() < term_deadline:
            time.sleep(_QUIT_POLL_SECONDS)
    return not _pid_alive(app.pid)


def relaunch_desktop_app(bundle_id: str) -> bool:
    """Relaunch a validated macOS Desktop app bundle ID in the user's GUI session."""
    bid = validate_bundle_id(bundle_id)
    if sys.platform != "darwin":
        return False
    res = subprocess_cross_os.run(
        ["/usr/bin/open", "-b", bid],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    return res.returncode == 0


def _sanitize_notification_text(text: str) -> str:
    return "".join(ch for ch in text if 0x20 <= ord(ch) <= 0x7E and ch not in ('"', "\\"))[:200]


def notify_macos_user(title: str, message: str) -> None:
    """Best-effort macOS desktop notification (strictly sanitized ASCII, never fatal)."""
    if sys.platform != "darwin":
        return
    clean_title = _sanitize_notification_text(title)
    clean_msg = _sanitize_notification_text(message)
    subprocess_cross_os.run(
        [
            "/usr/bin/osascript",
            "-e",
            f'display notification "{clean_msg}" with title "{clean_title}"',
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )


class DesktopLaunchGate:
    """Standby watcher that intercepts Desktop AI launches when unconfigured or expired."""

    def __init__(
        self,
        config: DaemonConfig,
        client: DaemonClient,
        *,
        list_apps_fn: ListAppsFn = list_running_gated_apps,
        quit_app_fn: QuitAppFn = quit_desktop_app,
        relaunch_app_fn: RelaunchAppFn = relaunch_desktop_app,
        notify_fn: NotifyFn = notify_macos_user,
        token_provider: TokenProviderFn = default_user_token_provider,
        force_login_fn: ForceLoginFn = force_interactive_user_login,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        failed_cooldown_seconds: float = DEFAULT_FAILED_LAUNCH_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.client = client
        self._list_apps = list_apps_fn
        self._quit_app = quit_app_fn
        self._relaunch_app = relaunch_app_fn
        self._notify = notify_fn
        self._token_provider = token_provider
        self._force_login_fn = force_login_fn
        self._poll_interval = poll_interval_seconds
        self._failed_cooldown = failed_cooldown_seconds
        self._clock = clock
        self._cooldown_until: dict[str, float] = {}
        self._last_silent_refresh_at: float | None = None

    def _maybe_silent_background_refresh(self) -> None:
        """While already ``ready``, silently re-sync on ``refresh_interval_seconds``.

        Never opens a browser and never runs while ``signed_out``/``expired``, so
        the daemon remains completely inactive at login while still picking up
        admin policy updates during an active session.
        """
        now = self._clock()
        if self._last_silent_refresh_at is not None and (
            now - self._last_silent_refresh_at
        ) < float(self.config.refresh_interval_seconds):
            return
        self._last_silent_refresh_at = now
        token = self._token_provider(self.config.workspace, False)
        if not token:
            return
        try:
            self.client.refresh(token)
        except (PeerAuthError, DaemonProtocolError, TimeoutError, OSError):
            pass
        finally:
            token = None

    def poll_once(self) -> str:
        """Check for gated Desktop apps and intercept if daemon session is unconfigured/expired.

        Returns a short status string for observability and testing:
        ``"idle"``, ``"allowed"``, ``"intercepted_and_relaunched"``, ``"blocked_auth_failed"``,
        or ``"daemon_unreachable"``.
        """
        if not self.config.desktop_apps:
            return "idle"

        running = self._list_apps(self.config.desktop_apps)
        if not running:
            return "idle"

        try:
            st = self.client.status()
        except (PeerAuthError, DaemonProtocolError, TimeoutError, OSError) as exc:
            logger.warning("Desktop gate could not reach writer daemon: %s", exc)
            # Fail-closed: quit the app if the daemon is down so it cannot run unconfigured.
            for app in running:
                self._quit_app(app)
            return "daemon_unreachable"

        if st.ok and st.status == "ready" and not st.expired:
            self._maybe_silent_background_refresh()
            return "allowed"

        # Daemon is signed_out or expired: block all detected gated apps first.
        now = self._clock()
        blocked_apps: list[RunningDesktopApp] = []
        for app in running:
            if now < self._cooldown_until.get(app.bundle_id, 0.0):
                self._quit_app(app)
                continue
            logger.info(
                "Blocking %s (pid=%s) because daemon status=%s; requiring Databricks sign-in.",
                app.display_name,
                app.pid,
                st.status,
            )
            self._quit_app(app)
            blocked_apps.append(app)

        if not blocked_apps:
            return "blocked_auth_failed"

        primary = blocked_apps[0]
        self._notify(
            "Unity Gateway Sign-In Required",
            f"Sign in to Databricks in your browser to configure and launch {primary.display_name}.",
        )

        try:
            ensure_daemon_session(
                self.config,
                target_label=primary.display_name,
                client=self.client,
                token_provider=self._token_provider,
                force_login_fn=self._force_login_fn,
                status_printer=lambda msg: logger.info("%s", msg),
            )
        except DaemonGateError as exc:
            logger.warning("Desktop gate blocked %s: %s", primary.display_name, exc)
            self._notify(
                "Unity Gateway Sign-In Incomplete",
                f"{primary.display_name} was not launched. Open it again when ready to sign in.",
            )
            until = self._clock() + self._failed_cooldown
            for app in blocked_apps:
                self._cooldown_until[app.bundle_id] = until
            return "blocked_auth_failed"

        # Configuration succeeded via _ugwriter: relaunch every blocked app.
        for app in blocked_apps:
            self._cooldown_until.pop(app.bundle_id, None)
            self._relaunch_app(app.bundle_id)
        return "intercepted_and_relaunched"

    def run_forever(self, *, stop_event: threading.Event | None = None) -> None:
        """Standby loop: zero login prompts at OS login; intercepts only on Desktop AI launch."""
        stopper = threading.Event() if stop_event is None else stop_event
        while not stopper.is_set():
            try:
                self.poll_once()
            except Exception:
                logger.exception("Unhandled error in DesktopLaunchGate poll loop.")
            if stopper.wait(timeout=self._poll_interval):
                break
