"""Launch a macOS app in the session environment and drive it as an Accessibility client."""

import json
import os
import platform
import plistlib
import re
import subprocess
import time
from collections import deque
from contextlib import suppress
from pathlib import Path

from .harness import codex_desktop_diagnostic_environment, process_group_options, stop_process

AX_CLIENT_SOURCE = Path(__file__).with_name("macos_ax.swift")
OSASCRIPT = Path("/usr/bin/osascript")
CODEX_ADAPTER_LOG_PREFIX = "UG_CODEX_DESKTOP_ADAPTER "


def app_environment(session_env: dict[str, str], artifacts: Path) -> dict[str, str]:
    """Keep the pinned app version and capture its routing hook handoff in CI artifacts."""
    return {
        **session_env,
        **codex_desktop_diagnostic_environment(artifacts),
        "CODEX_SPARKLE_ENABLED": "false",
    }


def codex_adapter_diagnostics(log: str) -> dict:
    enums = {
        "event": {
            "entry",
            "dispatch",
            "client_method",
            "settings_activity",
            "tool_injection",
            "registration",
            "tool_call",
            "error",
            "limit",
            "spawn_hook",
        },
        "mode": {"session", "passthrough"},
        "method": {
            "initialize",
            "config/read",
            "config/value/write",
            "config/batchWrite",
            "externalAgentConfig/import",
            "plugin/list",
            "plugin/install",
            "plugin/uninstall",
            "thread/start",
            "thread/resume",
            "thread/fork",
            "turn/start",
            "turn/steer",
            "turn/interrupt",
            "newConversation",
            "resumeConversation",
            "forkConversation",
            "sendUserMessage",
            "sendUserTurn",
            "other",
        },
        "ownership": {"adapter", "caller", "unavailable", "child", "unknown"},
        "registration": {"ready", "unavailable", "caller", "child", "unmatched", "error"},
        "action": {"on", "off", "status", "logs", "usage", "cancel", "other"},
        "error_kind": {"io", "value", "runtime", "unexpected"},
        "error_reason": {
            "invalid_thread_id",
            "missing_context",
            "cwd_missing",
            "project_override",
            "workspace_changed",
            "settings_changed",
            "unknown_resume",
            "static_state",
            "static_recipe",
            "model_provider",
            "request_overrides",
            "metadata_type",
            "cwd_changed",
            "other",
        },
        "setting": {
            "model",
            "model_reasoning_effort",
            "notice",
            "projects",
            "personality",
            "model_verbosity",
            "features",
            "model_provider",
            "model_providers",
            "model_catalog_json",
            "hooks",
            "responses_api_metadata",
            "approval_policy",
            "sandbox_mode",
            "sandbox_workspace_write",
            "permissions",
            "profile",
            "profiles",
            "mcp_servers",
            "history",
            "tui",
            "analytics",
            "check_for_update_on_startup",
            "notify",
            "other",
        },
        "stage": {"entry", "payload", "binding", "preflight", "selection", "return", "error"},
        "hook_reason": {
            "accepted",
            "invalid_payload",
            "invalid_launch",
            "invalid_cli",
            "invalid_binding",
            "invalid_transcript",
            "stale_config",
            "stale_policy",
            "stale_managed",
            "stale_hooks",
            "stale_system",
            "stale_user_config",
            "project_override",
            "disabled",
            "explicit_model",
            "state_changed",
            "policy_changed",
            "settings_changed",
            "models_changed",
            "managed_scope",
            "unsupported_tool",
            "missing_auth",
            "missing_candidates",
            "budget_expired",
            "no_decision",
            "unexpected",
            "other",
        },
        "binding_reason": {
            "root_path",
            "path_type",
            "path_permissions",
            "thread_id",
            "parent_size",
            "parent_json",
            "parent_schema",
            "parent_chain",
            "parent_changed",
            "controls_missing",
            "controls_environment",
            "proof_size",
            "proof_json",
            "proof_record_schema",
            "proof_schema",
            "cwd_missing",
            "cwd_changed",
            "project_override",
            "configuration",
            "digest_mismatch",
            "other",
        },
        "binding_target": {"root", "thread", "parent", "controls", "proof"},
    }
    bounds = {
        "sequence": (1, 64),
        "argument_count": (0, 256),
        "app_server_index": (-1, 256),
        "command_index": (-1, 256),
        "tool_count_before": (0, 256),
        "tool_count_after": (0, 256),
        "pending_count": (0, 16),
    }
    booleans = {
        "known_config_flag",
        "known_enable_flag",
        "known_disable_flag",
        "known_stdio_flag",
        "known_listen_flag",
        "known_startup_config_flag",
        "known_help_flag",
        "known_version_flag",
        "experimental_api",
        "success",
        "tracking_complete",
    }

    def valid(record):
        if not isinstance(record, dict) or not {"event", "sequence"} <= record.keys():
            return False
        for key, value in record.items():
            if key in enums and type(value) is str and value in enums[key]:
                continue
            if key in bounds and type(value) is int and bounds[key][0] <= value <= bounds[key][1]:
                continue
            if key in booleans and type(value) is bool:
                continue
            return False
        return True

    records = []
    markers = invalid = valid_count = 0
    decoder = json.JSONDecoder()
    for line in log.splitlines():
        for suffix in line.split(CODEX_ADAPTER_LOG_PREFIX)[1:]:
            markers += 1
            candidate = suffix.lstrip()[:4096]
            record = None
            for text in (candidate, candidate.replace('\\"', '"')):
                try:
                    record, _ = decoder.raw_decode(text)
                    break
                except ValueError:
                    continue
            if not valid(record):
                invalid += 1
                continue
            valid_count += 1
            if len(records) < 256:
                records.append(record)
    return {
        "marker_count": markers,
        "invalid_count": invalid,
        "records": records,
        "truncated": valid_count > len(records),
    }


def codex_adapter_file_diagnostics(home: Path) -> dict:
    directory = home / ".ucode/codex-desktop"
    report = {"processes": [], "read_errors": 0, "truncated": False}
    if not directory.is_dir():
        return report
    if not directory.resolve().is_relative_to(home.resolve()):
        return {**report, "outside_home": True}
    candidates = []
    for path in directory.glob("adapter-*.log"):
        match = re.fullmatch(r"adapter-([0-9]{1,16})\.log", path.name)
        if match is None or path.is_symlink() or not path.is_file():
            continue
        try:
            candidates.append((path.stat().st_mtime_ns, path, int(match[1])))
        except OSError:
            report["read_errors"] += 1
    report["truncated"] = len(candidates) > 16
    for _, path, pid in sorted(candidates, reverse=True)[:16]:
        try:
            with path.open("rb") as stream:
                data = stream.read(64 * 2048 + 1)
        except OSError:
            report["read_errors"] += 1
            continue
        report["processes"].append(
            {
                "pid": pid,
                "file_truncated": len(data) > 64 * 2048,
                **codex_adapter_diagnostics(data[: 64 * 2048].decode("utf-8", errors="replace")),
            }
        )
    return report


def matches(row: list[str], role: str, label: str | None) -> bool:
    """True when an AX row is a ``role`` element whose title, description or value is ``label``.

    A ``None`` label matches any element of the role, mirroring the native client's matcher."""
    return row[0] == role and label in (None, *row[1:])


class MacApp:
    # The AX calls that failed in the last read_tree traversal, reported by the native client.
    ax_errors: list[str] = []

    def __init__(self, session, bundle: Path, name: str, *, launcher: list[str] | None = None):
        assert bundle.is_dir(), f"{bundle} is not installed"
        self.session = session
        self.name = name
        info = plistlib.loads((bundle / "Contents/Info.plist").read_bytes())
        self.bundle = bundle
        self.version = info["CFBundleShortVersionString"]
        self.executable = bundle / "Contents/MacOS" / info["CFBundleExecutable"]
        self.launcher = launcher or []
        self.client = session.home.parent / "macos-ax"
        self.log = session.home.parent / f"{name}.log"

    def __enter__(self):
        self.session.run(
            "swiftc",
            "-O",
            "-o",
            str(self.client),
            str(AX_CLIENT_SOURCE),
            binary=Path("/usr/bin/xcrun"),
            timeout=600,
        )
        self.session.record(f"{self.name}-app.json", {"version": self.version})
        self.started = time.monotonic()
        self.observations: deque[dict] = deque(maxlen=128)
        self.first_windows: dict[str, float] = {}
        with self.log.open("w") as log:
            # The session environment gives the app the same HOME and CODEX_HOME as ug.
            self.proc = subprocess.Popen(
                [*self.launcher, str(self.executable)],
                env=app_environment(self.session.env, self.session.artifacts),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                **process_group_options(),
            )
        self._observe("launch")
        return self

    def __exit__(self, *exc):
        self._observe("exit", error_type=exc[0].__name__ if exc[0] else None)
        try:
            stop_process(self.proc)
        finally:
            log = self.session.redact(self.log.read_text(errors="replace"))
            self.session.record(
                f"{self.name}-log.json",
                {"log": log[-20000:], "adapter_diagnostics": codex_adapter_diagnostics(log)},
            )
            if home := getattr(self.session, "home", None):
                with suppress(OSError, RuntimeError, ValueError):
                    self.session.record(
                        f"{self.name}-adapter-diagnostics.json",
                        codex_adapter_file_diagnostics(home),
                    )

    def _observe(self, event: str, **fields) -> None:
        # Diagnostics must not replace a UI/process failure, even when storage is unavailable.
        with suppress(Exception):
            elapsed = time.monotonic() - self.started
            for key in ("ax_windows", "windowserver_windows"):
                if fields.get(key, 0):
                    self.first_windows.setdefault(key, elapsed)
            self.observations.append(
                {
                    "event": event,
                    "unix_seconds": time.time(),
                    "elapsed_seconds": elapsed,
                    "process_returncode": self.proc.poll(),
                    **fields,
                }
            )
            ci = {
                key: os.environ.get(key, "")[:160] or None
                for key in (
                    "GITHUB_RUN_ID",
                    "GITHUB_RUN_ATTEMPT",
                    "GITHUB_REPOSITORY",
                    "GITHUB_JOB",
                    "GITHUB_SHA",
                )
            }
            ci["run_url"] = (
                f"https://github.com/{ci['GITHUB_REPOSITORY']}/actions/runs/"
                f"{ci['GITHUB_RUN_ID']}/attempts/{ci['GITHUB_RUN_ATTEMPT']}"
                if all(
                    ci[key] for key in ("GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")
                )
                else None
            )
            self.session.record(
                f"{self.name}-lifecycle.json",
                {
                    "schema_version": 1,
                    "pid": self.proc.pid,
                    "test_id": self.session.artifacts.name[:160],
                    "app_version": self.version[:80],
                    "macos_version": platform.mac_ver()[0] or None,
                    "python_version": platform.python_version(),
                    "ci": ci,
                    "first_window_observed_seconds": self.first_windows,
                    "events": list(self.observations),
                },
            )

    def _observe_tree(self, started, result, tree, error_type) -> None:
        with suppress(Exception):
            metadata = dict.fromkeys(
                (
                    "ax_trusted",
                    "running_application",
                    "active",
                    "hidden",
                    "finished_launching",
                    "windowserver_windows",
                    "windowserver_onscreen_windows",
                )
            )
            try:
                if result is not None:
                    stderr = result.stderr or ""
                    if isinstance(stderr, bytes):
                        stderr = stderr.decode("utf-8", errors="replace")
                    for line in stderr.splitlines():
                        if line.startswith("AX diagnostics: ") and len(line) < 2048:
                            raw = json.loads(line.removeprefix("AX diagnostics: "))
                            for key in metadata:
                                value = raw.get(key)
                                if value is None or type(value) in (bool, int):
                                    metadata[key] = value
            except (ValueError, AttributeError):
                metadata["metadata_invalid"] = True
            self._observe(
                "tree",
                duration_seconds=time.monotonic() - started,
                helper_returncode=getattr(result, "returncode", None),
                error_type=error_type,
                ax_windows=sum(row[0] == "AXWindow" for row in tree) if tree is not None else None,
                ax_error_count=len(self.ax_errors) if tree is not None else None,
                **metadata,
            )

    def read_tree(self) -> list[list[str]]:
        """Each element's role, title, description and value.

        The native client reports failed AX calls on stderr; they are kept on ``ax_errors`` so
        the waiters can tell a partial tree of a busy app from the whole screen."""
        started = time.monotonic()
        result = tree = error_type = None
        try:
            assert self.proc.poll() is None, f"{self.name} exited with {self.proc.returncode}"
            result = subprocess.run(
                [str(self.client), "tree", str(self.proc.pid)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            )
            self.ax_errors = [
                line.removeprefix("AX error: ")
                for line in result.stderr.splitlines()
                if line.startswith("AX error: ")
            ]
            tree = [line.split("\t") for line in result.stdout.splitlines()]
            return tree
        except Exception as error:
            error_type = type(error).__name__
            if isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
                result = error
            raise
        finally:
            self._observe_tree(started, result, tree, error_type)

    def wait_for(
        self, role: str, label: str | None, timeout: float, *, scroll_to_bottom: bool = False
    ) -> list[list[str]]:
        """Wait for a ``role`` element labelled ``label`` (any label if None)."""
        deadline = time.monotonic() + timeout
        while True:
            tree = self.read_tree()
            if any(matches(row, role, label) for row in tree):
                return tree
            now = time.monotonic()
            if now > deadline:
                self.session.record(
                    f"{self.name}-tree.json", {"waiting_for": [role, label], "tree": tree}
                )
                raise AssertionError(f"{self.name} never showed {role} {label!r}")
            if scroll_to_bottom and any(
                matches(row, "AXButton", "Scroll to bottom") for row in tree
            ):
                self.click("AXButton", "Scroll to bottom", timeout=min(10, deadline - now))
            time.sleep(2)

    def click(self, role: str, label: str | None, timeout: float = 60) -> None:
        """Click the first ``role`` element labelled ``label`` (any label if None).

        One native command activates the app, waits for the target and clicks that same
        element, retrying its own traversal until ``timeout``. A busy app can no longer race
        the wait with a second traversal that returns an empty tree."""
        self.session.run(
            "click",
            str(self.proc.pid),
            role,
            label or "",
            f"{timeout:g}",
            binary=self.client,
            timeout=int(timeout) + 30,
        )

    def wait_gone(self, role: str, label: str | None, timeout: float) -> None:
        """Wait for a ``role`` element labelled ``label`` to disappear.

        The click that should remove it is verified instead of assumed. A traversal that never
        reached the app's web content — where every journey target lives — cannot prove the
        element gone, so such a failed traversal keeps the wait going; AX errors on elements
        beyond the web content do not, because the app has window buttons whose children fetch
        fails on every single traversal. A screen that never leaves the element fails with the
        stuck AX tree recorded as evidence."""
        deadline = time.monotonic() + timeout
        while True:
            tree = self.read_tree()
            settled = not self.ax_errors or any(row[0] == "AXWebArea" for row in tree)
            if settled and not any(matches(row, role, label) for row in tree):
                return
            if time.monotonic() > deadline:
                tree = self.read_tree()
                self.session.record(
                    f"{self.name}-tree.json",
                    {"stuck_on": [role, label], "tree": tree, "ax_errors": self.ax_errors},
                )
                raise AssertionError(f"{self.name} never dismissed {role} {label!r}")
            time.sleep(2)

    def click_until_gone(self, role: str, label: str | None, timeout: float) -> None:
        """Click a ``role`` element labelled ``label``, again while it stays on screen.

        The app can drop a click the native command reported: run 45532827343 clicked
        Go to ChatGPT once and the Skip setup? dialog was still up 120 seconds later. The click
        is repeated every 10 seconds until the element leaves; one that is still there at
        ``timeout`` fails with the stuck AX tree recorded."""
        deadline = time.monotonic() + timeout
        self.click(role, label)
        while True:
            try:
                self.wait_gone(role, label, 10)
                return
            except AssertionError as error:
                stuck = str(error) == f"{self.name} never dismissed {role} {label!r}"
                if not stuck or time.monotonic() > deadline:
                    raise
            try:
                self.click(role, label, timeout=2)
            except AssertionError as error:
                # The element can leave between the last traversal and this click.
                if f"Fatal error: No {role} labelled {label or ''}" not in str(error):
                    raise

    def reveal(self) -> None:
        """Activate the app and send it the reopen event a Dock click sends.

        The harness starts the executable directly, so the app never receives the launch-time
        activation LaunchServices gives it. The native command fails rather than drive a second
        instance if LaunchServices does not resolve the bundle to this process."""
        result = None
        try:
            result = self.session.run(
                "reveal",
                str(self.proc.pid),
                str(self.bundle),
                binary=self.client,
                timeout=60,
                ok=False,
            )
        finally:
            self._observe("reveal", helper_returncode=getattr(result, "returncode", None))
        assert result.returncode == 0, f"reveal failed:\n{result.stdout}\n{result.stderr}"

    def type_line(self, text: str, *, submit: bool = True) -> None:
        """Type with real keystrokes, optionally pressing Return."""
        enter = "key code 36\n" if submit else ""
        script = (
            "on run argv\n"
            'tell application "System Events"\n'
            "set frontmost of (first process whose unix id is (item 1 of argv as integer)) to true\n"
            "keystroke (item 2 of argv)\n"
            f"{enter}"
            "end tell\n"
            "end run"
        )
        self.session.run("-e", script, str(self.proc.pid), text, binary=OSASCRIPT, timeout=60)
