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
import shlex
import stat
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
# Symlink hops the trust walk follows before refusing: a longer chain is a loop or an attempt.
_SYMLINK_HOP_LIMIT = 40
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


def resolver_path() -> Path | None:
    directory = os.environ.get(RESOLVER_ENV_VAR)
    base = Path(directory) if directory else DEFAULT_RESOLVER_DIR
    # Absolute, so a relative ATTACHMENT_CONTEXT_DIR climbs its real ancestors
    # instead of stopping at "."; the walk must check the real holders.
    try:
        return base.absolute() / "resolver.py"
    except OSError:
        # A deleted cwd answers absolute()'s getcwd; drop the payload.
        return None


def _load_resolver(path: Path, marker: str) -> Any:
    """The resolver module at ``path``, or ``None`` when it cannot be used."""
    global _loaded
    try:
        with path.open("rb") as source:
            info = os.fstat(source.fileno())
            if _trusted_resolver(path, opened=info) is not None:
                return None
            key = (str(path), info.st_dev, info.st_ino, info.st_mtime_ns)
            with _load_lock:
                if _loaded is not None and _loaded[0] == key:
                    return _loaded[1]
            # A trusted fresh load clears a stale refusal; a cached module was checked.
            clear_ownership_warning(marker)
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


def _resolver_notice(component: Path, *, structural: bool = False) -> str:
    """The refusal notice; a structural refusal names no permissions."""
    if structural:
        return (
            "Unity Gateway: the attachment-context resolver is not in use: "
            f"{component} could not be read or verified. Fix the path and its "
            "symlink chain, then launch again."
        )
    try:
        info = component.lstat()
        owner = info.st_uid
    except OSError:
        info = None
        owner = _current_uid()
    path = shlex.quote(str(component))
    if owner not in (0, _current_uid()):
        # A plain chown follows a symlink and re-owns its target, not the link.
        dash_h = "-h " if info is not None and stat.S_ISLNK(info.st_mode) else ""
        hint = f'sudo chown {dash_h}"$USER" {path}'
    else:
        hint = f"{'sudo ' if owner == 0 and _current_uid() != 0 else ''}chmod go-w {path}"
    return (
        "Unity Gateway: the attachment-context resolver is not in use: "
        f"{component} is world-writable, group-writable outside your "
        "private group, or not owned by you or root. Restrict it, and every "
        f"directory above it, to the current user to send attachment context, e.g. {hint}"
    )


class _StructuralRefusal(Path):
    """A path that refused the trust walk for a shape reason, not permissions."""


def _current_uid() -> int:
    """The uid the ownership rule compares against; the test seam for foreign owners."""
    return os.getuid()


def _private_gid() -> int:
    """The gid the user-private-group convention gives this user: their uid."""
    return os.getuid()


# A pure function of (gid, uid) that changes only when a group's name or members do, so it
# is cached for the process.
_private_group_verdicts: dict[tuple[int, int], bool] = {}


def _user_private_group(gid: int) -> bool:
    """The user-private-group convention, which needs no account enumeration: the gid is the
    user's uid, the group is named after the user, and only the user is listed in it. An
    account whose primary gid equals the user's uid is not detected (README).
    """
    if gid != _private_gid():
        return False
    key = (gid, _current_uid())
    if key not in _private_group_verdicts:
        try:
            import grp
            import pwd

            group = grp.getgrgid(gid)
            user = pwd.getpwuid(key[1]).pw_name
            verdict = group.gr_name == user and all(member == user for member in group.gr_mem)
        except (KeyError, OSError, ValueError):
            verdict = False
        _private_group_verdicts[key] = verdict
    return _private_group_verdicts[key]


def _trusted_resolver(path: Path, *, opened: os.stat_result | None = None) -> Path | None:
    """The refusing component, or None when the resolver may run: the file, every
    ancestor to /, every symlink on the path and in its chains (owner only), and each
    hop's holder and target must be owned by root or the user (ssh's StrictModes);
    world-writable refuses outside root's sticky dirs, group-writable outside the
    private group. Mode bits only: POSIX ACLs are not read."""

    def refusing(component: Path, info: os.stat_result, *, modes: bool) -> Path | None:
        if info.st_uid not in (0, _current_uid()):
            return component
        if not modes:  # A symlink's bits are meaningless; only its owner counts.
            return None
        # Root's own sticky DIRECTORIES (/tmp) carry world-write safely; a sticky file gets nothing.
        if (
            info.st_uid == 0
            and stat.S_ISDIR(info.st_mode)
            and info.st_mode & 0o1000
            and info.st_mode & 0o002
        ):
            return None
        if info.st_mode & 0o002:
            return component  # World-writable, outside root's sticky directories.
        if info.st_mode & 0o020 and not _user_private_group(info.st_gid):
            return component  # Group-writable outside the user's private group.
        return None

    if os.name == "nt":
        return None  # The ownership rules are POSIX; Windows keeps its previous load.
    where = path  # The component being examined, named if the walk cannot finish.
    try:
        # Check the link's and the target's directories and every hop between them.
        resolved = path.resolve()
        current = resolved.stat()
        # The file that passed the checks must be the one opened: a path swapped
        # between them would have its unchecked bytes read from the open handle.
        if opened is not None and not os.path.samestat(opened, current):
            return _StructuralRefusal(path)
        directories: dict[Path, None] = dict.fromkeys([path.parent, resolved.parent])
        hop = path
        for _ in range(_SYMLINK_HOP_LIMIT):
            if not os.path.islink(hop):
                break
            directories[hop] = None  # A link's owner can retarget it: checked below.
            where = hop
            target = os.readlink(hop)
            hop = Path(target) if os.path.isabs(target) else hop.parent / target
            directories[hop.parent] = None
        else:
            # A chain past the hop limit is a loop or an attempt, not an install.
            return _StructuralRefusal(where)
        if (failed := refusing(resolved, current, modes=True)) is not None:
            return failed
        # lstat each directory (a stat follows a symlink); every checked component's parent joins.
        queue = list(directories)
        seen: set[Path] = set()
        while queue:
            directory = queue.pop(0)
            if directory in seen:
                continue
            seen.add(directory)
            where = directory
            info = directory.lstat()
            queue.append(directory.parent)
            if stat.S_ISLNK(info.st_mode):
                if (failed := refusing(directory, info, modes=False)) is not None:
                    return failed
                # Follow the link's chain: each hop's holder and target join the walk.
                link_hop = directory
                for _ in range(_SYMLINK_HOP_LIMIT):
                    target = os.readlink(link_hop)
                    link_hop = Path(target) if os.path.isabs(target) else link_hop.parent / target
                    queue.extend((link_hop.parent, link_hop))
                    if not os.path.islink(link_hop):
                        break
                else:
                    # A chain past the hop limit is a loop or an attempt.
                    return _StructuralRefusal(link_hop)
            elif (failed := refusing(directory, info, modes=True)) is not None:
                return failed
        return None
    except (OSError, RuntimeError):
        return _StructuralRefusal(where)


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


def _resolver_ready(path: Path | None, agent: str, revision: str | None = None) -> bool:
    """Whether a routing call may try the resolver; the launch owns the trust notice."""
    return path is not None and _is_file(path) and _resolver_enabled(agent, revision)


# The least time the routing request keeps when the resolver runs first.
ROUTE_REQUEST_RESERVE_S = 5.0


def _resolver_enabled(agent: str, revision: str | None = None) -> bool:
    """Whether this session's revision sends attachment context at all.

    The retired flag's off value still opts the process out — exported or
    stored in the session controls — before the revision gate.
    """
    from ucode.smart_routing.config import (
        attachment_context_accepted,
        attachment_context_opted_out,
    )
    from ucode.smart_routing.session_env import effective_environment, session_revision

    # The process opt-out is checked on its own: a session control set to a true
    # value overlays the environment and must not hide an exported off value.
    if attachment_context_opted_out():
        return False
    # Strict: controls that cannot be read may hold the opt-out, so send nothing.
    try:
        environment = effective_environment(agent=agent, strict=True)
    except (OSError, UnicodeError, ValueError):
        return False
    if attachment_context_opted_out(environment):
        return False
    selected = revision if revision is not None else session_revision()
    return attachment_context_accepted(selected, environment)


def _routing_payload(
    prompt: str,
    session_id: Any,
    parent_session_id: Any,
    budget: float | None,
    path: Path,
    marker: str,
) -> dict[str, Any] | None:
    """The readiness-checked resolver run; the caller has already gated it."""
    if budget is not None and budget <= 0:
        return None
    result: dict[str, Any] = {}

    def resolve() -> None:
        try:
            resolver = _load_resolver(path, marker)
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
_DESKTOP_MARKER = "desktop-attachment-resolver-ownership"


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


def clear_ownership_warning(marker_name: str = _OWNERSHIP_MARKER) -> None:
    """Forget a shown ownership notice, so a fixed problem warns again.

    The launch surface runs it on every trusted launch; the load path only
    on a fresh load, never on the cached steady state.
    """
    from ucode.config_io import warn_once_marker_file

    try:
        marker = warn_once_marker_file(marker_name)
        if marker.is_file():
            marker.unlink()
    except OSError:
        pass  # A missing marker is the goal; an unwritable dir repeats the notice.


def check_resolver_trust_once(
    agent: str, revision: str | None = None, *, hooks_read_shell_env: bool = True
) -> bool:
    """The launch-visible trust check: trusted, or one notice; refusals stay
    silent and an exception never breaks the launch."""
    try:
        # Desktop hooks get no shell env, so they load the default directory.
        path = resolver_path() if hooks_read_shell_env else DEFAULT_RESOLVER_DIR / "resolver.py"
        if path is None or not _is_file(path) or not _resolver_enabled(agent, revision):
            return False
        # Each surface has its own marker: Desktop's warning must not mute the shell's.
        marker = _OWNERSHIP_MARKER if hooks_read_shell_env else _DESKTOP_MARKER
        refusing = _trusted_resolver(path)
        if refusing is None:
            clear_ownership_warning(marker)
            return True
        _warn_once(
            marker,
            _resolver_notice(refusing, structural=isinstance(refusing, _StructuralRefusal)),
        )
        return False
    except Exception:  # noqa: BLE001 - the notice must never block a launch
        return False


def routing_payload(
    prompt: str,
    session_id: Any = None,
    parent_session_id: Any = None,
    *,
    agent: str,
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
    if budget is not None and budget <= 0:
        return None
    started = time.monotonic()
    path = resolver_path()
    if path is None or not _resolver_ready(path, agent, revision):
        return None
    # The gate's retrying reads come out of the join budget.
    if budget is not None:
        budget -= time.monotonic() - started
    return _routing_payload(prompt, session_id, parent_session_id, budget, path, _OWNERSHIP_MARKER)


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
    agent: str,
    revision: str | None = None,
    desktop: bool = False,
) -> tuple[dict[str, Any] | None, float]:
    """The payload and the request timeout left once resolving it took its share.

    Routing hooks run under a fixed hook timeout, so the resolver's time comes out
    of the routing request's own timeout instead of adding to it. Without a
    resolver no payload is sent; file and revision checks still consume budget.
    A caller still inside its launch
    passes its own revision selection (the session record is not written yet);
    the hooks pass none and read their session's record.
    """
    started = time.monotonic()
    path = resolver_path()
    if path is None or not _resolver_ready(path, agent, revision):
        return None, max(1.0, timeout - (time.monotonic() - started))
    marker = _DESKTOP_MARKER if desktop else _OWNERSHIP_MARKER
    # The resolver may use only what remains of the caller's own time, never more.
    payload = _routing_payload(
        prompt, session_id, parent_session_id, timeout - (time.monotonic() - started), path, marker
    )
    return payload, max(1.0, timeout - (time.monotonic() - started))
