"""Extra request headers from ``ug --header`` / ``UG_HEADERS``.

Lives outside ``ucode.agents`` so ``ucode.databricks``, which that package imports, can import it.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from ucode.constants import UG_HEADERS_ENV_VAR

_HEADER_NAME_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_SESSION_HEADERS: ContextVar[str | None] = ContextVar("ug_session_headers", default=None)

# The gateway records this header's value as the request's coding agent, ahead of User-Agent.
CODING_AGENT_HEADER = "Databricks-Custom-Coding-Agent"


def without_header(value: str, name: str) -> str:
    """``UG_HEADERS`` text ``value`` without its lines for header ``name``, in any case."""
    key = name.casefold()
    return "\n".join(
        line
        for line in value.splitlines()
        if line.strip() and line.partition(":")[0].strip().casefold() != key
    )


@contextmanager
def scoped_ug_headers(value: str) -> Iterator[None]:
    """Carry a shared backend session's headers into its auth worker threads."""
    token = _SESSION_HEADERS.set(value)
    try:
        yield
    finally:
        _SESSION_HEADERS.reset(token)


def _is_sendable_value(value: str) -> bool:
    """No control characters, and only Latin-1, which urllib and httpx encode header values as."""
    return all(char == "\t" or " " <= char <= "~" or "\x80" <= char <= "\xff" for char in value)


def parse_header_line(line: str) -> tuple[str, str] | None:
    """``(name, value)`` for one ``Name: value`` line, or ``None`` when it isn't a valid header."""
    name, separator, value = line.partition(":")
    name, value = name.strip(), value.strip()
    if not separator or not _HEADER_NAME_RE.fullmatch(name) or not value:
        return None
    return (name, value) if _is_sendable_value(value) else None


def published_agent_config_headers_warning(display: str) -> str:
    """Why ``display`` drops a launch's headers on a machine with a managed run."""
    return (
        f"{display} won't send your `ug --header` / UG_HEADERS headers: this machine's settings come "
        "from your workspace's published agent configuration, which doesn't support per-launch "
        "headers. Ask your admin to add them to the agent configuration's `http_headers`."
    )


def ug_headers(value: str | None = None) -> dict[str, str]:
    """``UG_HEADERS`` as ``{name: value}``, one ``Name: value`` per line.

    Invalid lines are skipped, so a bad inherited value never blocks a command. A later line
    replaces an earlier one with the same name in any case, so ``--header`` overrides an inherited
    value. Spread it first into a urllib header dict: urllib capitalizes names and keeps the last
    value, so ug's own headers listed after it win in any case."""
    headers: dict[str, tuple[str, str]] = {}
    if value is None:
        value = _SESSION_HEADERS.get()
    if value is None:
        value = os.environ.get(UG_HEADERS_ENV_VAR, "")
    for line in value.splitlines():
        parsed = parse_header_line(line)
        if parsed:
            headers[parsed[0].casefold()] = parsed
    return dict(headers.values())


def launch_headers_adder(
    reserved: Collection[str],
    request_headers_adder: Callable[[Any, bytes | None], Mapping[str, str]] | None = None,
) -> Callable[[Any, bytes | None], Mapping[str, str]] | None:
    """A local gateway proxy's per-request header hook: ``request_headers_adder``'s headers plus
    this launch's ``ug --header`` / ``UG_HEADERS``; None when there are none of either.

    The proxy replaces a request's header with an added one of the same name, so a launch header
    is added only when the request doesn't carry that name, and never over ``reserved`` (header
    names ug or an admin sets) or ``request_headers_adder``'s headers. ``UG_HEADERS`` is read now:
    the proxy's threads don't see this launch's ``--header`` value."""
    taken = {name.casefold() for name in reserved}
    launch = {name: value for name, value in ug_headers().items() if name.casefold() not in taken}
    if not launch:
        return request_headers_adder

    def headers(request_headers: Any, body: bytes | None) -> Mapping[str, str]:
        per_call = request_headers_adder(request_headers, body) if request_headers_adder else {}
        present = {name.casefold() for name in (*request_headers.keys(), *per_call)}
        return {
            **{name: value for name, value in launch.items() if name.casefold() not in present},
            **per_call,
        }

    return headers
