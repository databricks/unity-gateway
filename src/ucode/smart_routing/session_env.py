"""Session-scoped environment overrides read by smart-routing hooks."""

from __future__ import annotations

import argparse
import errno
import json
import logging
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from ucode import metrics
from ucode.config_io import atomic_write_json, atomic_write_text
from ucode.constants import (
    AGENT_CLAUDE,
    CLAUDE_ORCHESTRATOR_EPOCH_ENV_VAR,
    ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT_ENV_VAR,
    ENABLE_SMART_ROUTING_ENV_VAR,
    ENABLE_SUBAGENT_ROUTING_ENV_VAR,
    SMART_ROUTING_CONFIG_KEYS,
    SMART_ROUTING_ENV_KEYS,
)
from ucode.os_compatibility.file_io_cross_os import open_text_read_shared
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock, release_file_lock
from ucode.smart_routing import routing
from ucode.smart_routing.config import resolve_environment

AUTO_MODEL = "ug-auto-codex"
SESSION_ENV_VAR = "UCODE_SESSION_ENV_FILE"
SESSION_DIRECTORY_PREFIX = "ug-session-env-"
SESSION_PYTHON_ENV_VAR = "UCODE_SMART_ROUTER_PYTHON"
# A Claude agent-view launch keeps one controls file per session in this directory beside the
# launch's, so turning routing off in one dispatched session leaves its siblings on. The mods
# read the directory from the settings env; Python finds it beside the launch controls.
SESSION_CONTROLS_DIRECTORY = "sessions"
SESSION_CONTROLS_DIR_ENV_VAR = "UCODE_SESSION_CONTROLS_DIR"
CLAUDE_SESSION_ID_ENV_VAR = "CLAUDE_CODE_SESSION_ID"
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
CONTROLS_READ_ATTEMPTS = 10
CONTROLS_READ_RETRY_SECONDS = 0.1
# The retired attachment flag is read again as a session opt-out, so controls
# files from older ugs keep it; a key ug genuinely stops reading is dropped.
_ALLOWED_KEYS = frozenset(
    {*SMART_ROUTING_CONFIG_KEYS, ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT_ENV_VAR}
)


class SessionFileWrites:
    """Stop background publication before cleanup, without waiting for network work."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._closed = False

    @contextmanager
    def publish(self) -> Iterator[bool]:
        with self._lock:
            yield not self._closed

    def close(self) -> None:
        with self._lock:
            self._closed = True


def start_session(
    env: MutableMapping[str, str] | None = None, *, directory: Path | None = None
) -> Path:
    """Create an empty override file and expose it to the launched harness."""
    target = os.environ if env is None else env
    path = (directory or Path(tempfile.mkdtemp(prefix=SESSION_DIRECTORY_PREFIX))) / "env.json"
    atomic_write_json(path, {})
    target.pop(CLAUDE_ORCHESTRATOR_EPOCH_ENV_VAR, None)
    target[SESSION_ENV_VAR] = str(path)
    # Preserve the virtualenv executable: resolving its symlink can select system Python.
    # The skill uses this interpreter with -m ucode.cli, independent of the tool's PATH.
    target[SESSION_PYTHON_ENV_VAR] = sys.executable
    return path


CODEX_APP_SERVER_PID_FILE = ".codex-app-server.pid"


def codex_app_server_root(*, create: bool) -> Path | None:
    """Return the private app-server root, rejecting unsafe ownership or permissions."""
    if not hasattr(os, "getuid"):
        return None
    uid = os.getuid()
    root = Path(tempfile.gettempdir()) / f"ug-codex-app-server-{uid}"
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
    try:
        info = root.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != uid
        or (os.name != "nt" and info.st_mode & 0o077)
    ):
        raise PermissionError(f"Unsafe app-server session directory: {root}")
    return root


def process_alive(pid: int) -> bool:
    """True while the recorded process exists; a foreign live process also counts as alive."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _write_pid_marker(directory: Path) -> None:
    atomic_write_json(directory / CODEX_APP_SERVER_PID_FILE, os.getpid())


def mark_codex_app_server_session(controls: Path) -> None:
    """Record the PID that survives the app-server exec.

    Writing the marker is idempotent: the directory is already marked at
    creation, and this re-record keeps any later ownership claim harmless.
    """
    _write_pid_marker(controls.parent)


def codex_app_server_session_directory() -> Path | None:
    """Create one private app-server launch directory when POSIX ownership is available."""
    root = codex_app_server_root(create=True)
    if root is None:
        return None
    directory = Path(tempfile.mkdtemp(prefix=SESSION_DIRECTORY_PREFIX, dir=root))
    # The marker must exist from creation on: prune only removes marked directories, so a
    # launch that fails after this point would otherwise leak its directory forever.
    try:
        _write_pid_marker(directory)
    except (OSError, RuntimeError):
        # An unmarked directory can never be pruned, so undo the creation instead of leaking.
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return directory


def prune_stale_codex_app_server_sessions() -> None:
    """Remove only owned exec-session directories whose recorded process has exited."""
    root = codex_app_server_root(create=False)
    if root is None:
        return
    for directory in root.glob(f"{SESSION_DIRECTORY_PREFIX}*"):
        marker = directory / CODEX_APP_SERVER_PID_FILE
        try:
            if directory.is_symlink() or marker.is_symlink():
                continue
            info = directory.stat()
            if info.st_uid != os.getuid():
                continue
            pid = int(marker.read_text(encoding="utf-8"))
            if pid <= 1 or process_alive(pid):
                continue
        except (OSError, ValueError, OverflowError):
            continue
        try:
            shutil.rmtree(directory)
        except FileNotFoundError:
            pass
        except OSError as exc:
            metrics.failure(metrics.COMMAND_OPERATION, exc, continued_with_fallback=True)
            logging.getLogger(__name__).warning("Could not remove a stale app-server session")


REVISION_RECORD_SUFFIX = ".revision"


def _retry_shared_read[ReadT](path: Path, read: Callable[[Path], ReadT]) -> ReadT:
    """One shared, retrying read: a plain read races the atomic replace on Windows."""
    attempts = CONTROLS_READ_ATTEMPTS
    while True:
        try:
            return read(path)
        except PermissionError:
            attempts -= 1
            if not attempts:
                raise
            time.sleep(CONTROLS_READ_RETRY_SECONDS)


def revision_record_path(controls: Path) -> Path:
    """The revision record, a per-session sibling of its controls file."""
    return controls.with_suffix(REVISION_RECORD_SUFFIX)


def _read_text(path: Path) -> str:
    with open_text_read_shared(path) as handle:
        return handle.read()


def _read_record(path: Path) -> str:
    """The revision record, read with the same shared-retry read as the controls."""
    return _retry_shared_read(path, _read_text)


def record_session_revision(name: str, *, env: Mapping[str, str] | None = None) -> None:
    """Record the revision this session's launch selected, beside its controls.

    The routing hooks read this record to gate revision-scoped behaviors. It is
    a private launch record — not a control, never in any environment — so a
    child launch can never reapply a preset over a session's overrides.
    """
    try:
        path = session_env_path(env)
    except RuntimeError:
        return
    try:
        # Atomic: a hook may already be reading the record, and a partial name
        # would silently drop the session's capabilities.
        atomic_write_text(revision_record_path(path), name)
    except (OSError, RuntimeError):
        # A missing record leaves revision-scoped behaviors off, never broken.
        pass


def recorded_session_revision(env: Mapping[str, str] | None = None) -> str | None:
    """The launch's recorded revision; None when its record is missing, empty, or unreadable."""
    try:
        return _read_record(revision_record_path(session_env_path(env))).strip() or None
    except (RuntimeError, OSError, UnicodeError):
        return None


def session_revision(env: Mapping[str, str] | None = None) -> str:
    """The revision this session runs.

    The launch's record beside the controls comes first; a live selector is
    visible only before the launch consumes it; the launch's scoped context
    (``selected_version``) covers the window after the consume and before the
    record exists. Hook subprocesses see none of those, so the record is theirs.
    """
    from ucode.smart_routing.config import (
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
        canonical_revision,
        scoped_version,
        selected_version,
    )

    source = os.environ if env is None else env
    recorded = recorded_session_revision(env)
    if recorded:
        return canonical_revision(recorded)

    # Fallback for the window before the record exists: the launch may still
    # hold a live selector or its scoped selection. A caller's own mapping is
    # read without the process environment, so an ambient selector it never
    # chose cannot grant capabilities.
    selector = source.get(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "").strip()
    return (
        canonical_revision(selector)
        if selector
        else (selected_version() if env is None else scoped_version())
    )


def session_env_path(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    value = source.get(SESSION_ENV_VAR, "").strip()
    if value:
        return Path(value)
    raise RuntimeError(
        "Smart Router controls are available only inside a smart-routed Claude or Codex session."
    )


def per_session_controls(launch_controls: Path, session_id: object) -> Path | None:
    """One Claude session's controls file; None if the launch shares one file or the id is invalid.

    Only an agent-view launch creates the directory. The id comes from a hook payload or the
    environment, so it must be a plain token before it names a file.
    """
    if (
        not keeps_controls_per_session(launch_controls)
        or not isinstance(session_id, str)
        or _SESSION_ID.fullmatch(session_id) is None
    ):
        return None
    return launch_controls.parent / SESSION_CONTROLS_DIRECTORY / f"{session_id}.json"


def keeps_controls_per_session(launch_controls: Path) -> bool:
    """Whether this launch is an agent-view launch, which keeps a controls file per session."""
    return (
        launch_controls.name == "env.json"
        and (launch_controls.parent / SESSION_CONTROLS_DIRECTORY).is_dir()
    )


def readable_controls(launch_controls: Path, session_id: object) -> Path:
    """The session's own controls once it has written them, else the launch's defaults."""
    own = per_session_controls(launch_controls, session_id)
    return own if own is not None and own.is_file() else launch_controls


def adopt_hook_session(payload: object) -> None:
    """Resolve this Claude hook's controls for the session named in its payload."""
    session_id = payload.get("session_id") if isinstance(payload, Mapping) else None
    if isinstance(session_id, str) and _SESSION_ID.fullmatch(session_id) is not None:
        os.environ[CLAUDE_SESSION_ID_ENV_VAR] = session_id


def auto_state_path(controls: Path) -> Path:
    return controls.with_suffix(".auto.json")


def validate_overrides(values: object) -> dict[str, str]:
    """Validate decoded session controls before using their routing overrides."""
    if not isinstance(values, dict) or any(
        key not in _ALLOWED_KEYS or not isinstance(value, str) for key, value in values.items()
    ):
        raise ValueError("invalid session environment")
    return values


def _read_validate(values: object) -> dict[str, str]:
    """Ignore obsolete control keys while preserving remaining overrides; writes stay strict."""
    if not isinstance(values, dict):
        raise ValueError("invalid session environment")
    kept: dict[str, str] = {}
    for key, value in values.items():
        if key not in _ALLOWED_KEYS:
            logging.getLogger(__name__).debug(
                "Dropping session control %r: this ug no longer reads it.", key
            )
            continue
        if not isinstance(value, str):
            raise ValueError("invalid session environment")
        kept[key] = value
    return kept


def _read(path: Path) -> dict[str, str]:
    with open_text_read_shared(path) as handle:
        return _read_validate(json.load(handle))


def _read_with_retry(path: Path) -> dict[str, str]:
    return _retry_shared_read(path, _read)


def session_routing_enabled(path: Path, *, retry: bool = True) -> bool:
    overrides = _read_with_retry(path) if retry else _read(path)
    return routing_enabled_from_overrides(overrides)


def routing_enabled_from_overrides(overrides: Mapping[str, str]) -> bool:
    """Read routing state from overrides already validated by this module."""
    return not all(
        overrides.get(key) == "0"
        for key in (ENABLE_SMART_ROUTING_ENV_VAR, ENABLE_SUBAGENT_ROUTING_ENV_VAR)
    )


def validation_result_path(session_controls: Path) -> Path:
    return session_controls.with_suffix(".validation.json")


def validation_dismissed_path(session_controls: Path) -> Path:
    return session_controls.with_suffix(".validation.dismissed")


def latest_user_instruction_path(session_controls: Path) -> Path:
    return session_controls.with_suffix(".instruction.json")


def write_latest_user_instruction(session_controls: Path, text: str | None) -> None:
    """Best-effort handoff of the human's latest turn from the interposer to hooks.

    The Codex interposer sees every human turn in its process while subagent
    routing runs in hook subprocesses, so this sibling file is the shared channel.
    A turn without plaintext clears it, so hooks never see a stale instruction.
    It is user content: read only here, never logged.
    """
    try:
        capped = routing.capped_user_instruction(text) if text else ""
        atomic_write_json(latest_user_instruction_path(session_controls), {"text": capped})
    except (OSError, RuntimeError):
        pass


def read_latest_user_instruction(session_controls: Path) -> str | None:
    """The human's latest turn, or None; never raises so routing cannot break."""
    try:
        with open_text_read_shared(latest_user_instruction_path(session_controls)) as handle:
            payload = json.load(handle)
    except (OSError, UnicodeError, ValueError):
        return None
    text = payload.get("text") if isinstance(payload, dict) else None
    return text if isinstance(text, str) and text.strip() else None


def read_validation_result(session_controls: Path) -> dict[str, Any] | None:
    try:
        with open_text_read_shared(validation_result_path(session_controls)) as handle:
            result = json.load(handle)
    except (OSError, UnicodeError, ValueError):
        return None
    return result if isinstance(result, dict) else None


def read_unsupported_validation(session_controls: Path) -> dict[str, Any] | None:
    """Return the startup validation result when it turned routing off, else None."""
    result = read_validation_result(session_controls)
    if (
        result is not None
        and result.get("routing_disabled") is True
        and result.get("logged") is not True
    ):
        return result
    return None


def validation_warning(result: dict[str, Any] | None) -> str | None:
    """Return the footer warning for a check that found a problem, else None."""
    if result is None:
        return None
    if result.get("validation_failed") is True:
        return "⚠ Smart Router couldn't validate this session's model list"
    if "validation_ms" in result:
        return "⚠ smart routing unsupported"
    return None


def effective_environment(
    env: Mapping[str, str] | None = None,
    *,
    agent: str,
    strict: bool = False,
    retry: bool = True,
) -> dict[str, str]:
    """Overlay the latest session controls on the hook process environment.

    A Claude session of an agent-view launch reads its own controls; the environment names it.
    """
    effective = resolve_environment(env, agent=agent)
    try:
        path = session_env_path(effective)
    except RuntimeError:
        return effective
    if agent == AGENT_CLAUDE:
        path = readable_controls(path, effective.get(CLAUDE_SESSION_ID_ENV_VAR))
    try:
        effective.update(_read_with_retry(path) if retry else _read(path))
    except (OSError, UnicodeError, ValueError) as exc:
        logging.getLogger(__name__).debug(
            "Smart Router could not read session controls at %s: %s", path, exc
        )
        if strict:
            raise
    return effective


def readable_environment(*, agent: str) -> dict[str, str] | None:
    """One strict read of the session's environment for the failure gate.

    None unless the controls path resolves, the file reads cleanly, and both routing flags hold
    a recognized value: an inherited ON must not mask a malformed session value.
    """
    try:
        path = session_env_path()
        # An agent-view session whose id names no controls file is unknown, not the launch's ON.
        if (
            agent == AGENT_CLAUDE
            and keeps_controls_per_session(path)
            and per_session_controls(path, os.environ.get(CLAUDE_SESSION_ID_ENV_VAR)) is None
        ):
            return None
        environment = effective_environment(agent=agent, strict=True)
    except (OSError, RuntimeError, UnicodeError, ValueError):
        return None
    flags = (
        environment.get(ENABLE_SMART_ROUTING_ENV_VAR),
        environment.get(ENABLE_SUBAGENT_ROUTING_ENV_VAR),
    )
    return environment if all(flag in (None, "0", "1") for flag in flags) else None


def set_session_environment(
    values: Mapping[str, str], *, env: Mapping[str, str] | None = None
) -> bool:
    """Atomically replace changed session overrides."""
    requested = validate_overrides(dict(values))
    return _replace_session_environment(requested, env=env) != requested


def disable_session_routing(*, env: Mapping[str, str] | None = None) -> bool:
    """Turn routing off and report whether this write performed the transition."""
    previous = _replace_session_environment(
        dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"),
        env=env,
        only_if_routing_enabled=True,
    )
    return routing_enabled_from_overrides(previous)


def _replace_session_environment(
    requested: dict[str, str],
    *,
    env: Mapping[str, str] | None,
    only_if_routing_enabled: bool = False,
) -> dict[str, str]:
    launch = session_env_path(env)
    # A session of an agent-view launch starts from the launch's controls and writes its own.
    session_id = (os.environ if env is None else env).get(CLAUDE_SESSION_ID_ENV_VAR)
    path = per_session_controls(launch, session_id)
    if path is None:
        if keeps_controls_per_session(launch):
            # Writing the launch's file would change the default every sibling session follows.
            raise RuntimeError(
                f"This launch keeps Smart Router controls per session, and {CLAUDE_SESSION_ID_ENV_VAR} "
                "does not name a valid session. Nothing was changed."
            )
        path = launch
    permission_help = (
        "Request native command approval to retry this command."
        if env is None
        else "Check that the launcher can access this session's controls."
    )

    def read_current() -> dict[str, str]:
        try:
            return _read_with_retry(path if path.is_file() else launch)
        except PermissionError as exc:
            raise RuntimeError(
                f"Permission denied reading Smart Router session controls at {path}. {permission_help}"
            ) from exc
        except (OSError, UnicodeError, ValueError) as exc:
            raise RuntimeError(f"Smart Router session controls at {path} are invalid.") from exc

    # A no-op needs only read access; writers recheck under the lock.
    current = read_current()
    if current == requested or (
        only_if_routing_enabled and not routing_enabled_from_overrides(current)
    ):
        return current
    # Lock a stable sibling: replacing the controls file must not release the lock.
    with ExitStack() as stack:
        try:
            lock = stack.enter_context(path.with_suffix(".lock").open("a+b"))
            acquire_exclusive_file_lock(lock, timeout=5)
        except TimeoutError as exc:
            raise RuntimeError(
                f"Smart Router session controls at {path} are busy. Retry the command."
            ) from exc
        except OSError as exc:
            raise RuntimeError(
                f"Could not lock Smart Router session controls at {path}. {permission_help}"
            ) from exc
        stack.callback(release_file_lock, lock)
        current = read_current()
        if current == requested or (
            only_if_routing_enabled and not routing_enabled_from_overrides(current)
        ):
            return current
        try:
            atomic_write_json(path, requested, create_parent=False)
        except (OSError, RuntimeError) as exc:
            # The atomic writer wraps mkdir and replacement failures, but not mkstemp failures.
            cause = exc.__cause__ if isinstance(exc, RuntimeError) else exc
            if isinstance(cause, PermissionError) or (
                isinstance(cause, OSError)
                and cause.errno in (errno.EACCES, errno.EPERM, errno.EROFS)
            ):
                raise RuntimeError(
                    f"Permission denied writing Smart Router session controls at {path}. "
                    f"{permission_help}"
                ) from exc
            raise RuntimeError(
                f"Error writing Smart Router session controls at {path}: {cause or exc}"
            ) from exc
        return current


def main() -> int:
    from ucode import tls

    tls.apply()
    parser = argparse.ArgumentParser(description="Apply native Smart Router session controls.")
    parser.add_argument("--disable-smart-routing", action="store_true", required=True)
    parser.parse_args()
    try:
        changed = disable_session_routing()
    except RuntimeError as exc:
        print(json.dumps({"error": str(exc)}))
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps({"changed": changed}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
