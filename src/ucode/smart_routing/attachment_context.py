"""The attachment-context payload one ``routes:select`` request carries.

The user's machine may run an attachment resolver hook that fetches and
caches link and file metadata. This module loads that resolver and asks it for
the payload the Smart Router reads as routing features; ucode treats the
payload as an opaque JSON object. The resolver runs, and sees the
prompt, only when the user has installed one — and only on routed
``routes:select`` calls, so turning routing off is the hard limit on the
prompt's exposure. The resolver is user-owned code that routing
must never depend on: a missing file, an exception, a resolver that outlives
its budget, or a payload that is not plain JSON within the size cap each yield
``None``, and the request goes out without the payload. Nothing here ever logs
the payload or the prompt handed to the resolver.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

from ucode import metrics

# The routing budget the resolver contract gives itself. Loading and calling the
# resolver both run inside it, so a stuck import or call delays one routing call
# by at most this much and its daemon thread dies with the process.
RESOLVER_JOIN_S = 2.5
# The Smart Router caps a whole request at 262,144 bytes; the payload keeps the
# rest of that budget for the prompt, the instruction, and the route options.
MAX_PAYLOAD_BYTES = 131_072
DEFAULT_RESOLVER_DIR = Path.home() / ".local" / "share" / "attachment-context"
RESOLVER_ENV_VAR = "ATTACHMENT_CONTEXT_DIR"
RESOLVER_MODULE = "attachment_context_resolver"
_RESOLVER_THREAD = "attachment-context-resolver"

# The last load attempt, keyed by the opened file's identity and modification time: a failed
# import is not retried until the file changes, and a resolver installed or
# edited while this process runs is picked up by the next routing call.
_loaded: tuple[tuple[str, int, int, int], Any] | None = None
_load_lock = threading.Lock()
# The resolver thread of the latest call. While it is still running (an import
# or ``routing_context`` that never returns), later calls skip the resolver
# instead of waiting on it or leaking another stuck thread each.
_active: threading.Thread | None = None


class _ResolverSilencedStream:
    """A standard stream that drops what resolver threads write.

    Hooks answer on stdout, so a resolver ``print`` would corrupt the hook's JSON.
    Swapping ``sys.stdout`` only while the resolver runs is unsafe because an
    abandoned resolver outlives the swap; filtering by thread keeps every other
    writer's output intact for the whole process. Threads the resolver starts
    itself are not filtered, so the resolver contract forbids writing to the
    standard streams from them.
    """

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        if threading.current_thread().name == _RESOLVER_THREAD:
            return len(text)
        return self._stream.write(text)

    def writelines(self, lines: Any) -> None:
        if threading.current_thread().name != _RESOLVER_THREAD:
            self._stream.writelines(lines)

    def flush(self) -> None:
        if threading.current_thread().name != _RESOLVER_THREAD:
            self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _silence_resolver_output() -> None:
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is not None and not isinstance(stream, _ResolverSilencedStream):
            setattr(sys, name, _ResolverSilencedStream(stream))


def _resolver_path() -> Path:
    directory = os.environ.get(RESOLVER_ENV_VAR)
    return (Path(directory) if directory else DEFAULT_RESOLVER_DIR) / "resolver.py"


def _load_resolver(path: Path) -> Any:
    """The resolver module at ``path``, or ``None`` when it cannot be used."""
    global _loaded
    try:
        with path.open("rb") as source:
            info = os.fstat(source.fileno())
            if not _trusted_resolver(path, opened=info):
                return None
            key = (str(path), info.st_dev, info.st_ino, info.st_mtime_ns)
            with _load_lock:
                if _loaded is not None and _loaded[0] == key:
                    return _loaded[1]
            contents = source.read()
    except OSError:
        return None
    module: Any = None
    try:
        # Read and execute the checked file without reopening the path.
        code = compile(contents, str(path), "exec", dont_inherit=True)
        module = types.ModuleType(RESOLVER_MODULE)
        module.__file__ = str(path)
        # dataclasses, typing.get_type_hints and pickle look the module up by name.
        sys.modules[RESOLVER_MODULE] = module
        exec(code, module.__dict__)
    except Exception:
        module = None
    if module is not None and not callable(getattr(module, "routing_context", None)):
        module = None
    if module is None:
        sys.modules.pop(RESOLVER_MODULE, None)
    with _load_lock:
        _loaded = (key, module)
    return module


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


_WINDOWS_NOTICE = (
    "Unity Gateway: attachment context isn't supported on Windows: "
    "the resolver is never loaded and no payload is sent."
)


def _resolver_notice(path: Path) -> str:
    """The refusal notice for this platform.

    Windows names its unsupported platform; POSIX names the file and its
    directories, whose ownership or permissions refused the resolver.
    """
    if os.name == "nt":
        return _WINDOWS_NOTICE
    return (
        "Unity Gateway: the attachment-context resolver is not in use: "
        f"{path} or its directory is group- or world-writable, or not "
        "owned by the current user. Restrict both to the current user "
        "to send attachment context."
    )


def _current_uid() -> int:
    """The uid the ownership rule compares against; the test seam for foreign owners."""
    return os.getuid()


def _trusted_resolver(path: Path, *, opened: os.stat_result | None = None) -> bool:
    """Whether the resolver may run on this platform and file.

    The resolver receives the prompt, so it gets ssh's trust rule: the file,
    its directory and a symlink's target directory must be owned by the
    current user and writable by no one else. A refusal drops only the
    attachment payload — routing still runs without it. Windows exposes no
    POSIX ownership or mode bits to check, so attachment context is
    unsupported there: the resolver never loads and no payload is sent.
    """
    if os.name == "nt":
        return False
    try:
        # Resolve first: a symlinked resolver would stat the target while the
        # link's own directory went unchecked, so the ssh-style rule must cover
        # the file that actually gets executed — and both directories: a
        # group-writable one lets another user repoint a link at a different
        # file, the link's as much as the target's.
        resolved = path.resolve()
        current = resolved.stat()
        if opened is not None and not os.path.samestat(opened, current):
            return False
        stats = [current, resolved.parent.stat(), path.parent.stat()]
    except OSError:
        return False
    for stat_result in stats:
        if stat_result.st_uid != _current_uid():
            return False
        if stat_result.st_mode & 0o022:  # Group- or world-writable, as ssh refuses.
            return False
    return True


def _plain_json(payload: Any) -> dict[str, Any] | None:
    """``payload`` as plain JSON within the size cap, or ``None``.

    The request body is serialized later outside any error handling, so a value
    JSON cannot encode (a set, bytes, NaN, deep nesting) must be dropped here.
    Runs on the resolver thread, where any other failure also drops the payload.
    """
    if not isinstance(payload, dict):
        return None
    try:
        encoded = json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return None
    if len(encoded.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        return None
    return json.loads(encoded)


def _resolver_ready(path: Path, revision: str | None = None, *, marker: str | None = None) -> bool:
    """Whether the resolver may run: installed, solely owned, revision-enabled.

    A refusal drops only the attachment payload and never blocks routing. The
    routing calls run inside a live agent session whose TUI owns the terminal,
    so a refusal there stays silent — stderr written from under the TUI
    corrupts its display — and the launch surface, which runs before the TUI
    starts, owns the notice by passing its marker. Both surfaces share this one
    gate, so they can never disagree about when the resolver runs. A trusted
    resolver clears the launch marker here, so the next refusal after a fix
    warns again; the umask a shared machine commonly leaves (a group-writable
    directory) refuses a freshly installed resolver until its permissions
    tighten.
    """
    if not _is_file(path):
        return False
    if not _resolver_enabled(revision):
        return False
    if _trusted_resolver(path):
        clear_ownership_warning()
        return True
    if marker is not None:
        _warn_once(marker, _resolver_notice(path))
    return False


def _resolver_enabled(revision: str | None = None) -> bool:
    """Whether this session's revision sends attachment context at all.

    The retired flag's off value still opts the process out: the privacy
    tombstone in config honors it before any capability.
    """
    from ucode.smart_routing.config import (
        CAPABILITY_ATTACHMENT_CONTEXT,
        attachment_context_opted_out,
        revision_capabilities,
    )
    from ucode.smart_routing.session_env import session_revision

    if attachment_context_opted_out():
        return False
    selected = revision if revision is not None else session_revision()
    return CAPABILITY_ATTACHMENT_CONTEXT in revision_capabilities(selected)


def _routing_payload(
    prompt: str,
    session_id: Any,
    parent_session_id: Any,
    budget: float | None,
    path: Path,
) -> dict[str, Any] | None:
    """The readiness-checked resolver run; the caller has already gated it."""
    if budget is not None and budget <= 0:
        return None
    result: dict[str, Any] = {}

    def resolve() -> None:
        try:
            resolver = _load_resolver(path)
            if resolver is not None:
                raw = resolver.routing_context(prompt, session_id, parent_session_id)
                result["payload"] = _plain_json(raw)
        except Exception:
            # Any resolver failure just leaves the payload out; exceptions must
            # also stay off the thread's default stderr traceback, which could
            # echo prompt text.
            pass

    global _active
    wait = RESOLVER_JOIN_S if budget is None else min(RESOLVER_JOIN_S, budget)
    with _load_lock:
        busy = _active is not None and _active.is_alive()
        if not busy:
            _silence_resolver_output()
            thread = threading.Thread(target=resolve, daemon=True, name=_RESOLVER_THREAD)
            _active = thread
            thread.start()
    if busy:
        _record_fallback("an earlier resolver call is still running")
        return None
    thread.join(wait)
    if thread.is_alive():
        _record_fallback("the resolver timed out within its budget")
        return None
    return result.get("payload")


# The only notice surface: the launch, before any TUI owns the terminal.
_OWNERSHIP_MARKER = "launch-attachment-resolver-ownership"


def _warn_once(marker_name: str, notice: str) -> None:
    """Print a resolver refusal notice once per marker surface.

    The shared config_io helpers guard every marker access against OSError, so
    an unreadable or unwritable notices directory drops only the notice, never
    routing.
    """
    from ucode.config_io import record_warn_once_marker, warn_once_marker_shown

    if warn_once_marker_shown(marker_name):
        return
    record_warn_once_marker(marker_name)
    print(notice, file=sys.stderr)


def clear_ownership_warning() -> None:
    """Forget a shown ownership notice, so a later problem warns again.

    Called when the resolver is trusted: a fixed permission problem must not
    leave a stale marker silencing the next one. The unlink runs only when a
    marker exists, so a trusted resolver costs no syscalls per routing call.
    """
    from ucode.config_io import warn_once_marker_file

    for name in (_OWNERSHIP_MARKER,):
        try:
            marker = warn_once_marker_file(name)
            if marker.is_file():
                marker.unlink()
        except OSError:
            pass  # A missing marker is the goal; an unwritable dir repeats the notice.


def check_resolver_trust_once(revision: str | None = None) -> bool:
    """The launch-visible resolver trust check: trusted, or one notice.

    The routing calls themselves refuse silently — they run under a live
    TUI — so every launch (Claude, Codex and Cowork) calls this once, before
    the TUI starts, where the user actually reads the notice. It is the same
    readiness gate the routing calls use, carrying the launch's own marker.
    The check is advisory: like every resolver failure here, an exception (an
    unreadable path, a platform without the path flavour) drops the notice and
    never breaks the launch.
    """
    try:
        return _resolver_ready(_resolver_path(), revision, marker=_OWNERSHIP_MARKER)
    except Exception:  # noqa: BLE001 - the notice must never block a launch
        return False


def routing_payload(
    prompt: str,
    session_id: Any = None,
    parent_session_id: Any = None,
    *,
    budget: float | None = None,
    revision: str | None = None,
) -> dict[str, Any] | None:
    """The attachment payload for one routing call, or ``None``.

    Loading the resolver and calling ``routing_context(prompt, session_id,
    parent_session_id)`` run on a daemon thread joined for at most
    ``RESOLVER_JOIN_S`` seconds, or ``budget`` when the caller has less left.
    A resolver that hangs past the join is abandoned and routing continues
    without the payload.
    """
    path = _resolver_path()
    if not _resolver_ready(path, revision):
        return None
    return _routing_payload(prompt, session_id, parent_session_id, budget, path)


def _record_fallback(reason: str) -> None:
    # The reason is fixed text: the prompt and payload never reach metrics.
    metrics.failure(
        metrics.ATTACHMENT_CONTEXT_RESOLVE_OPERATION, reason, continued_with_fallback=True
    )


def routing_payload_within(
    timeout: float,
    prompt: str,
    session_id: Any = None,
    parent_session_id: Any = None,
    *,
    revision: str | None = None,
) -> tuple[dict[str, Any] | None, float]:
    """The payload and the request timeout left once resolving it took its share.

    Routing hooks run under a fixed hook timeout, so the resolver's time comes out
    of the routing request's own timeout instead of adding to it. Without a
    resolver the timeout is returned unchanged. A caller still inside its launch
    passes its own revision selection (the session record is not written yet);
    the hooks pass none and read their session's record.
    """
    path = _resolver_path()
    if not _resolver_ready(path, revision):
        return None, timeout
    started = time.monotonic()
    payload = _routing_payload(prompt, session_id, parent_session_id, None, path)
    return payload, max(1.0, timeout - (time.monotonic() - started))
