"""Databricks workspace integration: CLI auth, token retrieval, model
discovery, Unity Gateway checks, and URL builders."""

from __future__ import annotations

import configparser
import contextvars
import functools
import hashlib
import io
import json
import logging
import logging.handlers
import os
import platform
import queue
import random
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Iterable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from email.message import Message
from enum import Enum
from http.client import HTTPException
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, NoReturn, TypeGuard, cast, overload
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import quote, urlencode, urlparse

if TYPE_CHECKING:
    import httpx

from ucode import config_io, metrics, tls
from ucode.codex_config import catalog_slugs
from ucode.config_io import APP_DIR
from ucode.constants import (
    AGENT_CLAUDE,
    AGENT_CODEX,
    AGENT_COPILOT,
    AGENT_VSCODE,
    API_ANTHROPIC_MESSAGES,
    API_GEMINI_GENERATE_CONTENT,
    API_MLFLOW_CHAT_COMPLETIONS,
    API_OPENAI_CHAT_COMPLETIONS,
    API_OPENAI_RESPONSES,
    MODEL_PROVIDER_SERVICE_HEADER,
    MODEL_SERVICE_PARENT_SCHEMA_HEADER,
)
from ucode.env import env_bool
from ucode.os_compatibility import subprocess_cross_os
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock
from ucode.smart_routing.routing import claude_discovery_model_id
from ucode.string_utils import unqualified_model_name
from ucode.telemetry import ucode_user_agent, ug_version
from ucode.ug_headers import ug_headers
from ucode.ui import (
    err_console,
    normalize_workspace_url,
    print_kv,
    print_note,
    print_section,
    print_success,
    print_warning,
    spinner,
    status_subprocess_stdout,
)
from ucode.workspace import (
    WorkspaceSelectionReason,
    response_workspace_mismatch,
    signin_redirect_reason,
    split_workspace_url,
    workspace_failure_reason,
    workspace_headers,
    workspace_id_args,
    workspace_key,
)

UNIX_DATABRICKS_INSTALL_URL = (
    "https://raw.githubusercontent.com/databricks/setup-cli/main/install.sh"
)
WINDOWS_DATABRICKS_WINGET_PACKAGE = "Databricks.DatabricksCLI"
UNITY_GATEWAY_DOCS_URL = "https://docs.databricks.com/aws/en/ai-gateway/overview-beta"
ANTHROPIC_MODELS_PATH = "/ai-gateway/anthropic/v1/models"
# v1.0.0 is the release that ships `databricks aitools`.
MIN_DATABRICKS_CLI_VERSION = (1, 0, 0)
# v1.11.0 fixes `fs cp` (create -> finalize), which the skills MCP uploads rely on.
SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION = (1, 11, 0)
TOKEN_REFRESH_INTERVAL_SECONDS = 1800
# Substrings the Databricks CLI emits when it loses the token-cache write lock
# to a concurrent `databricks auth token` (e.g. another ucode helper process
# refreshing the shared ~/.databricks/token-cache.json at the same instant).
# These are transient — the credential is fine, only the local write raced — so
# we retry rather than treat them as an expired session.
_TOKEN_CACHE_LOCK_MARKERS = ("cache update", "exit status 45")
_TOKEN_FETCH_MAX_ATTEMPTS = 4
# Only explicit credential refusals justify a negative memo; unknown CLI errors
# can be network, VPN, or service failures that the next call should retry.
_TOKEN_EXPIRED_MARKERS = (
    "invalid_grant",
    "invalid refresh token",
    "refresh token is invalid",
    "expired refresh token",
    "refresh token has expired",
)
_TOKEN_MISSING_MARKERS = (
    "no cached token",
    "no cached credentials",
    "cached token has no refresh token",
    "not configured for this host",
)
# `get_databricks_token` is called from many places during one launch, and each
# miss costs a CLI subprocess (plus a doomed re-auth when the profile is stale).
# A minted token is reused until this close to its expiry; a token whose JSON
# carries no expiry, and a failure, are only remembered briefly so long-lived
# processes (MCP/relay proxies) still notice a re-login done elsewhere.
_TOKEN_MEMO_EXPIRY_MARGIN_S = 300
_TOKEN_MEMO_DEFAULT_TTL_S = 60
_TOKEN_MEMO_FAILURE_TTL_S = 60
# End browser login before Codex's 180 s helper timeout.
_BROWSER_LOGIN_TIMEOUT_SECONDS = 150
_BROWSER_LOGIN_LOCK_PATH = APP_DIR / "auth-login.lock"
# 429 is a rate limit; 499, 502, 503 and 504 are transient gateway/proxy statuses that the
# Unity Catalog endpoints return intermittently under load. 500 is left out: it usually means a
# deterministic server bug that a retry won't fix. Retries back off 1 s, 2 s, 4 s (capped at
# 5 s) plus up to 25% jitter, or honor Retry-After up to 5 s.
_HTTP_GET_RETRYABLE_STATUS_CODES = frozenset({429, 499, 502, 503, 504})
_HTTP_GET_RETRY_BASE_SECONDS = 1.0
_HTTP_GET_RETRY_MAX_SECONDS = 5.0
_HTTP_GET_RETRY_AFTER_JITTER_SECONDS = 0.25
_ANTHROPIC_MODEL_DISCOVERY_SETUP_MAX_RETRIES = 2


@dataclass(frozen=True)
class AnthropicModelCatalog:
    """Models advertised by Unity Gateway's Anthropic endpoint."""

    model_ids: list[str]
    model_id_to_display_name: dict[str, str]
    error_msg: str | None = None
    model_id_to_description: dict[str, str] = field(default_factory=dict)
    # (max_input_tokens, max_tokens) for the models the gateway reports limits for; it reports 0
    # for unknown ones.
    model_id_to_limits: dict[str, tuple[int, int]] = field(default_factory=dict)
    raw_models: list[dict] | None = field(default=None, repr=False, compare=False)
    request_identity: str | None = field(default=None, repr=False, compare=False)


def _anthropic_request_identity(url: str, headers: dict[str, str]) -> str:
    # The models metadata endpoint does not use the inference coding-agent-mode header.
    request = urllib_request.Request(url, headers=headers)
    normalized_headers = sorted(
        (name.lower(), value)
        for name, value in request.header_items()
        if name.lower() != "x-databricks-use-coding-agent-mode"
    )
    identity = json.dumps((request.full_url, normalized_headers), separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(identity).hexdigest()


def _anthropic_request_headers(url: str, token: str, headers: dict[str, str]) -> dict[str, str]:
    return {
        **ug_headers(),
        **workspace_headers(url),
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        **headers,
    }


_CODEX_CATALOG_ROUTE_DISABLED = "codex/v1/models is not enabled for this workspace"


class CodexMpsModelCatalogUnavailable(RuntimeError):
    """The workspace does not expose the Codex model-catalog route."""


class CodexModelCatalogEmpty(RuntimeError):
    """The Codex model-catalog route answered with no models."""


class CodexCatalogSource(Enum):
    PROVIDER = (MODEL_PROVIDER_SERVICE_HEADER, "Provider")
    PARENT_SCHEMA = (MODEL_SERVICE_PARENT_SCHEMA_HEADER, "Parent schema")


def _debug_enabled() -> bool:
    return os.environ.get("UCODE_DEBUG") == "1"


_DEBUG_LOGGER: logging.Logger | None = None


def _get_debug_logger() -> logging.Logger | None:
    """Lazily configure a rotating file logger when UCODE_DEBUG=1.

    Returns the logger on first call (and caches it), or None if debug is
    disabled or the log file could not be opened. A one-time breadcrumb is
    printed to stderr so the user knows where to tail."""
    global _DEBUG_LOGGER
    if _DEBUG_LOGGER is not None or not _debug_enabled():
        return _DEBUG_LOGGER

    log_path = APP_DIR / "debug.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            log_path,
            maxBytes=1_000_000,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S")
        )
    except OSError:
        return None

    logger = logging.getLogger("ucode.debug")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    logger.propagate = False
    _DEBUG_LOGGER = logger
    err_console.print(f"[dim]\\[ucode debug] logging to {log_path}[/dim]")
    return _DEBUG_LOGGER


def _debug(label: str, detail: str) -> None:
    """When UCODE_DEBUG=1, append a timestamped entry to ~/.ucode/debug.log."""
    logger = _get_debug_logger()
    if logger is not None:
        logger.debug("%s: %s", label, detail)


_SECRET_KEY_PATTERN = re.compile(r"(token|secret|password|bearer|api_key|apikey)", re.IGNORECASE)


def _format_subprocess_result(
    result: subprocess.CompletedProcess[str],
) -> str:
    """Format a CompletedProcess for the debug log without leaking tokens.

    On success, stdout is suppressed (it often contains the access token).
    On failure, stdout/stderr are included truncated."""
    stderr = (result.stderr or "").strip()[:500]
    if result.returncode == 0:
        return f"rc=0 stderr={stderr!r}"
    stdout = (result.stdout or "").strip()[:500]
    return f"rc={result.returncode} stdout={stdout!r} stderr={stderr!r}"


def _scrub_databrickscfg(text: str) -> str:
    """Redact value of any INI key that looks secret-bearing."""
    out: list[str] = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if "=" in stripped and not stripped.startswith(("#", ";")):
            key = stripped.split("=", 1)[0].strip()
            if _SECRET_KEY_PATTERN.search(key):
                indent = line[: len(line) - len(stripped)]
                out.append(f"{indent}{key} = <redacted>")
                continue
        out.append(line)
    return "\n".join(out)


def _scrub_json(value: object) -> object:
    if isinstance(value, dict):
        return {
            k: (
                "<redacted>"
                if isinstance(k, str) and _SECRET_KEY_PATTERN.search(k)
                else _scrub_json(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_json(v) for v in value]
    return value


@functools.cache
def _log_auth_diagnostics() -> None:
    """Dump CLI version, profiles, and ~/.databrickscfg (scrubbed) to the debug log.

    No-op unless UCODE_DEBUG=1; cached so it runs at most once per process."""
    if not _debug_enabled():
        return

    try:
        version_result = _run_databricks_cli(
            ["--version"],
            runner=subprocess_cross_os.run,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
        )
        version = (version_result.stdout or version_result.stderr or "").strip()
        _debug("databricks --version", version[:200])
    except (OSError, subprocess.TimeoutExpired) as exc:
        _debug("databricks --version", f"exception: {type(exc).__name__}: {exc}")

    try:
        profiles_result = _run_databricks_cli(
            ["auth", "profiles", "--output", "json"],
            runner=subprocess_cross_os.run,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
        )
        _debug(
            "databricks auth profiles",
            f"rc={profiles_result.returncode} "
            f"stderr={(profiles_result.stderr or '').strip()[:300]!r}",
        )
        if profiles_result.returncode == 0 and profiles_result.stdout:
            try:
                payload = json.loads(profiles_result.stdout)
                _debug("profiles json", json.dumps(_scrub_json(payload))[:2000])
            except json.JSONDecodeError as exc:
                _debug("profiles json", f"decode error: {exc}")
    except (OSError, subprocess.TimeoutExpired) as exc:
        _debug("databricks auth profiles", f"exception: {type(exc).__name__}: {exc}")

    cfg_path = Path(os.environ.get("DATABRICKS_CONFIG_FILE") or "~/.databrickscfg").expanduser()
    try:
        if cfg_path.is_file():
            raw = cfg_path.read_text(encoding="utf-8", errors="replace")
            _debug(f"databrickscfg ({cfg_path})", _scrub_databrickscfg(raw)[:4000])
        else:
            _debug(f"databrickscfg ({cfg_path})", "not present")
    except OSError as exc:
        _debug(f"databrickscfg ({cfg_path})", f"read error: {exc}")


def _network_error_reason(error: object) -> str:
    """``network error: ...``, with what to do when it is a failed certificate verification."""
    if not tls.is_certificate_failure(error):
        return f"network error: {error}"
    # The OS store's verifier raises with a bare message, which prints as a tuple.
    args = getattr(error, "args", ())
    detail = str(args[0] if len(args) == 1 else error).rstrip(".")
    return (
        f"network error: certificate verification failed: {detail}. "
        f"{tls.certificate_failure_hint()}"
    )


def http_retry_delay(
    retry_after: str | None,
    retry_index: int,
    *,
    retry_after_max_seconds: float = _HTTP_GET_RETRY_MAX_SECONDS,
) -> float:
    if retry_after is not None:
        try:
            retry_after_seconds = float(retry_after)
        except ValueError:
            pass
        else:
            if retry_after_seconds >= 0:
                return min(retry_after_seconds, retry_after_max_seconds) + random.uniform(
                    0, _HTTP_GET_RETRY_AFTER_JITTER_SECONDS
                )

    backoff = min(
        _HTTP_GET_RETRY_BASE_SECONDS * (2 ** min(retry_index, 10)),
        _HTTP_GET_RETRY_MAX_SECONDS,
    )
    return backoff + random.uniform(0, min(backoff * 0.25, 0.5))


# Databricks stamps every authenticated API response with the caller's numeric workspace (org) id in
# this header, so any call ucode already makes reveals it with no dedicated lookup. Captured by
# hostname as responses go by; session-only, like the listing caches below.
_ORG_ID_HEADER = "X-Databricks-Org-Id"
_WORKSPACE_ORG_IDS: dict[str, str] = {}


def _capture_org_id(url: str, headers: Message | None) -> None:
    org_id = headers.get(_ORG_ID_HEADER) if headers is not None else None
    hostname = urlparse(url).hostname
    if org_id and hostname:
        _WORKSPACE_ORG_IDS[hostname] = org_id


def _workspace_response_failure(url: str, response: object) -> str | None:
    """A failure reason when ``response`` is the sign-in page or answers for another workspace.

    urllib follows a redirect to sign-in, which a multi-workspace host sends for a request that
    selects no workspace; the HTML it lands on would otherwise surface as invalid JSON.
    """
    geturl = getattr(response, "geturl", None)
    final_url = geturl() if callable(geturl) else None
    if (
        isinstance(final_url, str)
        and urlparse(final_url).path.startswith("/login")
        and not urlparse(url).path.startswith("/login")
    ):
        return signin_redirect_reason(url)
    headers = getattr(response, "headers", None)
    org_id = headers.get(_ORG_ID_HEADER) if isinstance(headers, Message) else None
    return response_workspace_mismatch(url, org_id)


def workspace_org_id(workspace: str) -> str | None:
    """The numeric workspace (org) id for ``workspace``, or None if no response has revealed it yet."""
    return _WORKSPACE_ORG_IDS.get(workspace_hostname(workspace))


def clear_workspace_org_id_cache() -> None:
    """Forget captured workspace org ids (used by tests, and after a workspace switch)."""
    _WORKSPACE_ORG_IDS.clear()


class _RejectCookiesPolicy(DefaultCookiePolicy):
    def set_ok(self, cookie, request) -> bool:
        return False


# The most recent 3xx response seen by this request, via a client response hook. A context
# variable keeps concurrent callers on the shared client from seeing each other's redirects.
_LAST_REDIRECT: contextvars.ContextVar[httpx.Response | None] = contextvars.ContextVar(
    "pooled_last_redirect", default=None
)
_HTTP_TRACE: contextvars.ContextVar[Callable[[str, dict[str, Any]], None] | None] = (
    contextvars.ContextVar("http_trace", default=None)
)


def _remember_redirect(response: httpx.Response) -> None:
    if 300 <= response.status_code < 400:
        _LAST_REDIRECT.set(response)


POOLED_HTTP_DISABLE_ENV_VAR = "UG_NO_POOLED_HTTP"


def _use_pooled_client() -> bool:
    """Whether `_http_open` may use the pooled client: only the default setup, the OS trust
    store with no http/https proxy configured (env or the macOS/Windows system settings).
    Everything else keeps urllib's own path, byte for byte with main. ``all_proxy`` doesn't
    count — urllib ignores it. ``UG_NO_POOLED_HTTP`` falls back to urllib everywhere."""
    if env_bool(POOLED_HTTP_DISABLE_ENV_VAR):
        return False
    if tls.effective_trust_store() != tls.TRUST_STORE_OS:
        return False
    proxies = urllib_request.getproxies()
    return not (proxies.get("http") or proxies.get("https"))


_HTTP_CLIENT: httpx.Client | None = None
_HTTP_CLIENT_PID: int | None = None
_HTTP_CLIENT_LOCK = threading.Lock()


def _reset_http_client_after_fork() -> None:
    global _HTTP_CLIENT, _HTTP_CLIENT_PID, _HTTP_CLIENT_LOCK
    _HTTP_CLIENT = None
    _HTTP_CLIENT_PID = os.getpid()
    _HTTP_CLIENT_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_http_client_after_fork)


def _get_http_client() -> httpx.Client:
    import httpx

    global _HTTP_CLIENT, _HTTP_CLIENT_PID
    pid = os.getpid()
    if _HTTP_CLIENT is not None and _HTTP_CLIENT_PID == pid:
        return _HTTP_CLIENT
    with _HTTP_CLIENT_LOCK:
        if _HTTP_CLIENT is None or _HTTP_CLIENT_PID != pid:
            # Before any SSL context is built — the client's and the transport's — so httpx's
            # default context verifies against the OS trust store tls.apply() selected for the
            # whole process. AGENTS.md: never pass an ssl context or verify= to a client.
            tls.apply()
            limits = httpx.Limits(max_connections=100, max_keepalive_connections=20)
            client = httpx.Client(
                # urllib's HTTPRedirectHandler stops after 10 redirects; httpx defaults to 20.
                max_redirects=urllib_request.HTTPRedirectHandler.max_redirections,
                transport=httpx.HTTPTransport(trust_env=True, limits=limits),
                # Only reached with no http/https proxy configured; trust_env stays off so
                # httpx never mounts ALL_PROXY (and socks proxies needing socksio) behind
                # our back.
                trust_env=False,
                event_hooks={"response": [_remember_redirect]},
                follow_redirects=True,
                cookies=CookieJar(policy=_RejectCookiesPolicy()),
            )
            _HTTP_CLIENT = client
            _HTTP_CLIENT_PID = pid
    return _HTTP_CLIENT


class _PooledResponse:
    def __init__(self, response: httpx.Response):
        self.status = response.status_code
        self.headers = Message()
        for name, value in response.headers.multi_items():
            self.headers.add_header(name, value)
        self._body = response.content
        self._url = str(response.url)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def geturl(self) -> str:
        return self._url

    def read(self) -> bytes:
        return self._body


def _os_error_reason(exc: BaseException) -> BaseException:
    """The first OSError behind an httpx error (what urllib would have put in URLError.reason),
    following __cause__/__context__; the deepest error when there's none."""
    seen: set[int] = set()
    current: BaseException | None = exc
    reason = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        reason = current
        if isinstance(current, OSError):
            return current
        current = current.__cause__ or current.__context__
    return reason


def _http_open(request: urllib_request.Request, *, timeout: float):
    trace = _HTTP_TRACE.get()
    if not _use_pooled_client():
        # Not the default setup (python trust store, or an http/https proxy configured): keep
        # urllib's own path — its proxy handling and trust store — exactly as main ran it.
        if trace:
            trace("transport.urllib", {})
        try:
            response = urllib_request.urlopen(request, timeout=timeout)
        except urllib_error.HTTPError as error:
            if trace and error.headers:
                trace("response.headers", {"headers": list(error.headers.items())})
            raise
        if trace:
            trace("response.headers", {"headers": list(response.headers.items())})
        return response
    import httpx

    if trace:
        trace("transport.pooled", {})

    request_headers = dict(request.header_items())
    header_names = {name.casefold() for name in request_headers}
    if "accept-encoding" not in header_names:
        request_headers["Accept-Encoding"] = "identity"
    if "connection" not in header_names:
        request_headers["Connection"] = "keep-alive"
    if "user-agent" not in header_names:
        # urllib's own default: '%d.%d' % sys.version_info[:2].
        request_headers["User-Agent"] = f"Python-urllib/{sys.version_info[0]}.{sys.version_info[1]}"
    httpx_request = httpx.Request(
        request.get_method(),
        request.full_url,
        # http.client encodes header values as latin-1; httpx would reject non-ascii ones.
        headers=[
            (name.encode("latin-1"), value.encode("latin-1"))
            for name, value in request_headers.items()
        ],
        # The only Request built with data is `_http_send_json`'s, which sends bytes or None.
        content=cast("bytes | None", request.data),
        extensions={
            "timeout": httpx.Timeout(timeout).as_dict(),
            **({"trace": trace} if trace else {}),
        },
    )
    try:
        # urllib's redirect_request re-issues GET/HEAD on any redirect, re-issues a POST
        # answered 301/302/303 as a bodiless GET, and raises HTTPError for every other
        # method or 307/308. Mirror that instead of letting httpx replay request bodies.
        method = httpx_request.method
        client = _get_http_client()
        response = client.send(httpx_request, follow_redirects=method in ("GET", "HEAD"))
        if method == "POST" and response.status_code in (301, 302, 303) and response.next_request:
            # httpx's next_request for a POST 301/302/303 is already that bodiless GET, with
            # cross-origin Authorization stripped.
            response = client.send(response.next_request, follow_redirects=True)
    except httpx.TooManyRedirects as exc:
        # urllib's redirect handler raises HTTPError when it exceeds its redirect budget, so
        # callers see a status-shaped failure, not a network one — carrying the LAST 3xx's
        # real code, reason, headers, and body, not a made-up status.
        last = _LAST_REDIRECT.get()
        if last is not None:
            pooled = _PooledResponse(last)
            raise urllib_error.HTTPError(
                request.full_url,
                pooled.status,
                last.reason_phrase,
                pooled.headers,
                io.BytesIO(pooled.read()),
            ) from exc
        raise urllib_error.HTTPError(
            request.full_url, 310, "Too Many Redirects", Message(), io.BytesIO(b"")
        ) from exc
    except httpx.RequestError as exc:
        raise urllib_error.URLError(_os_error_reason(exc)) from exc
    except httpx.HTTPError as exc:
        # Other transport-level httpx errors (the pool closed, a stream broke): urllib has no
        # counterpart, so surface them as network errors like the RequestError mapping above.
        raise urllib_error.URLError(exc) from exc

    pooled_response = _PooledResponse(response)
    if not 200 <= response.status_code < 300:
        raise urllib_error.HTTPError(
            pooled_response.geturl(),
            response.status_code,
            response.reason_phrase,
            pooled_response.headers,
            io.BytesIO(pooled_response.read()),
        )
    return pooled_response


@metrics.http_result
def _http_get_bytes(
    url: str,
    token: str,
    *,
    timeout: float = 10,
    max_retries: int = 0,
    headers: dict[str, str] | None = None,
) -> tuple[bytes | None, str | None]:
    """GET raw bytes. Returns (body, None) on success, (None, reason) on failure.

    ``max_retries`` opts individual callers into bounded retries (with backoff) for
    rate limits (429), transient gateway statuses (499, 502, 503, 504), and network failures.
    Other callers retain the original single-attempt behavior.

    Honors UCODE_DEBUG=1 to append status + truncated error body to ~/.ucode/debug.log.
    """
    if max_retries < 0:
        raise ValueError("max_retries must be non-negative")

    request_headers = {**ug_headers(), **workspace_headers(url), "Authorization": f"Bearer {token}"}
    request_headers.update(headers or {})
    request = urllib_request.Request(url, headers=request_headers)
    operation = metrics.api_operation(url)
    for attempt in range(max_retries + 1):
        request_started = time.perf_counter()
        status = None
        if attempt:
            metrics.record(metrics.HTTP_RETRY_COUNT, 1, api_operation=operation, http_method="GET")
        try:
            with _http_open(request, timeout=timeout) as response:
                status = response.status
                body = response.read()
                failure = _workspace_response_failure(url, response)
                if failure is None:
                    _capture_org_id(url, getattr(response, "headers", None))
            if failure is not None:
                _debug(f"GET {url}", failure)
                return None, failure
            _debug(f"GET {url}", f"HTTP 200, {len(body)} bytes")
            return body, None
        except urllib_error.HTTPError as exc:
            status = exc.code
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            except Exception:
                body = ""
            _debug(f"GET {url}", f"HTTP {exc.code} {exc.reason}")
            if _debug_enabled() and body:
                _debug("body", body[:4000])
            reason = f"HTTP {exc.code} {exc.reason}"
            # Surface the response body too — gateway auth failures return 400
            # with body `Invalid Token`, which is invisible without this.
            body_excerpt = body.strip()[:200]
            if body_excerpt:
                reason = f"{reason}: {body_excerpt}"
            reason = workspace_failure_reason(url, exc.code, body) or reason
            if exc.code not in _HTTP_GET_RETRYABLE_STATUS_CODES or attempt == max_retries:
                return None, reason
            retry_after = exc.headers.get("Retry-After") if exc.headers is not None else None
        except urllib_error.URLError as exc:
            _debug(f"GET {url}", f"URLError: {exc.reason}")
            reason = _network_error_reason(exc.reason)
            if attempt == max_retries:
                return None, reason
            retry_after = None
        except (OSError, HTTPException) as exc:
            # Read timeouts, malformed headers, and truncated bodies can escape urllib
            # without a URLError wrapper. Use the caller's existing retry budget.
            _debug(f"GET {url}", f"{type(exc).__name__}: {exc}")
            reason = f"network error: {exc}"
            if attempt == max_retries:
                return None, reason
            retry_after = None

        finally:
            metrics.record(
                metrics.HTTP_REQUEST_DURATION_MS,
                (time.perf_counter() - request_started) * 1000,
                api_operation=operation,
                http_method="GET",
                attempt=metrics.attempt_number(attempt + 1),
                http_status_code=status,
            )
            metrics.annotate(http_status_code=status)

        delay = http_retry_delay(retry_after, attempt)
        _debug(
            f"GET {url}",
            f"attempt {attempt + 1} failed: {reason}; retrying in {delay:.2f}s",
        )
        time.sleep(delay)

    raise AssertionError("unreachable")


def _http_get_json(
    url: str,
    token: str,
    *,
    timeout: float = 10,
    max_retries: int = 0,
    headers: dict[str, str] | None = None,
) -> tuple[dict | list | None, str | None]:
    """GET a JSON endpoint via `_http_get_bytes`, sharing its retries and failure reasons.

    Honors UCODE_DEBUG=1 to append status + truncated body to ~/.ucode/debug.log.
    """
    body, reason = _http_get_bytes(
        url,
        token,
        timeout=timeout,
        max_retries=max_retries,
        headers={"Accept": "application/json", **(headers or {})},
    )
    if body is None:
        return None, reason
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return None, "response was not valid UTF-8"
    if _debug_enabled():
        _debug("body", text[:4000])
    try:
        return json.loads(text), None
    except json.JSONDecodeError as exc:
        return None, f"response was not valid JSON ({exc.msg})"


@metrics.http_result
def _http_send_json(
    method: str,
    url: str,
    token: str,
    payload: dict | None,
    *,
    timeout: float = 10,
    allow_empty_body: bool = False,
    headers: dict[str, str] | None = None,
) -> tuple[dict | list | None, str | None]:
    """Send a request that may carry a JSON body, and decode a JSON response.

    Shared by `_http_post_json`, `_http_patch_json`, and `_http_delete` — the three differ only in
    verb, whether they send a body, and whether an empty response is success. Returns
    ``(payload, None)`` on success and ``(None, reason)`` on failure, like `_http_get_json`.

    ``allow_empty_body`` is for DELETE, whose success response is ``google.protobuf.Empty`` — an
    empty body there is the expected result, not a decode failure.
    """
    body_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    request_headers = {
        **ug_headers(),
        **workspace_headers(url),
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if body_bytes is not None:
        request_headers["Content-Type"] = "application/json"
    request_headers.update(headers or {})
    request = urllib_request.Request(url, data=body_bytes, method=method, headers=request_headers)
    request_started = time.perf_counter()
    status = None
    try:
        with _http_open(request, timeout=timeout) as response:
            status = response.status
            body = response.read().decode("utf-8")
            failure = _workspace_response_failure(url, response)
        if failure is not None:
            _debug(f"{method} {url}", failure)
            return None, failure
        _debug(f"{method} {url}", f"HTTP {response.status}, {len(body)} bytes")
        if _debug_enabled():
            _debug("body", body[:4000])
        if allow_empty_body and not body.strip():
            return None, None
        try:
            return json.loads(body), None
        except json.JSONDecodeError as exc:
            return None, f"response was not valid JSON ({exc.msg})"
    except urllib_error.HTTPError as exc:
        status = exc.code
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        except Exception:
            body = ""
        _debug(f"{method} {url}", f"HTTP {exc.code} {exc.reason}")
        if _debug_enabled() and body:
            _debug("body", body[:4000])
        reason = f"HTTP {exc.code} {exc.reason}"
        body_excerpt = body.strip()[:200]
        if body_excerpt:
            reason = f"{reason}: {body_excerpt}"
        reason = workspace_failure_reason(url, exc.code, body) or reason
        return None, reason
    except urllib_error.URLError as exc:
        _debug(f"{method} {url}", f"URLError: {exc.reason}")
        return None, _network_error_reason(exc.reason)
    except OSError as exc:
        # See `_http_get_json`: a bare socket timeout is an OSError, not a
        # URLError, and would otherwise escape the caller's error handling.
        _debug(f"{method} {url}", f"OSError: {exc}")
        return None, f"network error: {exc}"
    finally:
        metrics.record(
            metrics.HTTP_REQUEST_DURATION_MS,
            (time.perf_counter() - request_started) * 1000,
            api_operation=metrics.api_operation(url),
            http_method=method,
            attempt=metrics.attempt_number(1),
            http_status_code=status,
        )
        metrics.annotate(http_status_code=status)


def _http_post_json(
    url: str,
    token: str,
    payload: dict,
    *,
    timeout: float = 10,
    headers: dict[str, str] | None = None,
) -> tuple[dict | list | None, str | None]:
    """POST a JSON body to an endpoint. Returns (payload, None) on success,
    (None, reason) on failure. Mirrors `_http_get_json`."""
    return _http_send_json("POST", url, token, payload, timeout=timeout, headers=headers)


def _http_patch_json(
    url: str, token: str, payload: dict, *, timeout: int = 10
) -> tuple[dict | list | None, str | None]:
    """PATCH a JSON body to an endpoint. Returns (payload, None) on success,
    (None, reason) on failure."""
    return _http_send_json("PATCH", url, token, payload, timeout=timeout)


def _http_delete(
    url: str, token: str, *, timeout: int = 10
) -> tuple[dict | list | None, str | None]:
    """DELETE a resource. Returns (payload, None) on success, (None, reason) on failure.

    A successful delete returns ``google.protobuf.Empty``, which serializes as ``{}`` or an empty
    body depending on the gateway, so both count as success and yield ``(None, None)``. Callers
    should test ``reason`` rather than the payload.
    """
    return _http_send_json("DELETE", url, token, None, timeout=timeout, allow_empty_body=True)


# Workspace group whose members are workspace admins. `ucode setup` / `ucode publish` are restricted
# to this group because the coding-agent-config CRUD API enforces the same check server-side.
WORKSPACE_ADMIN_GROUP = "admins"


def _scim_me(workspace: str, token: str) -> dict | None:
    """Return the SCIM `Me` payload for the caller, or None on failure."""
    hostname = workspace_hostname(workspace)
    payload, _ = _http_get_json(f"https://{hostname}/api/2.0/preview/scim/v2/Me", token)
    return payload if isinstance(payload, dict) else None


def is_workspace_admin(workspace: str, token: str) -> bool | None:
    """Whether the caller is a workspace admin, via their SCIM `Me` group membership.

    Returns True/False, or None when the check itself could not be made (SCIM unreachable or a
    malformed response). Callers should treat None as "unknown" and proceed optimistically rather
    than blocking: the API enforces the same check server-side, so a false negative here would
    needlessly stop a legitimate admin, while a false positive just surfaces the server's
    PERMISSION_DENIED later.
    """
    payload = _scim_me(workspace, token)
    if payload is None:
        return None
    groups = payload.get("groups")
    if not isinstance(groups, list):
        # A well-formed `Me` for a user in no groups omits `groups` entirely, so this is a
        # definitive "not an admin" rather than a failed check.
        return False
    return any(
        isinstance(group, dict) and group.get("display") == WORKSPACE_ADMIN_GROUP
        for group in groups
    )


# Workspace-scoped budget listing. Account-level budget APIs need account auth, which ucode does not
# have; this endpoint resolves the workspace server-side from the caller's token.
_WORKSPACE_BUDGETS_API_PATH = "/api/ai-gateway/v2/workspace-metrics/budgets"


_PER_USER_ALERT_SCOPE = "ALERT_CONFIGURATION_SCOPE_TYPE_PER_USER"
_BLOCK_ACTION_TYPE = "BLOCK_USAGE"


def _has_per_user_block(entry: dict) -> bool:
    """Whether a raw budget entry has a per-user alert threshold that hard-blocks usage.

    True only when some alert is per-user scoped *and* carries a ``BLOCK_USAGE`` action; a per-user
    alert with only an email notification does not enforce spend routing.
    """
    for alert in entry.get("alert_configurations") or []:
        if not isinstance(alert, dict) or alert.get("scope_type") != _PER_USER_ALERT_SCOPE:
            continue
        for action in alert.get("action_configurations") or []:
            if isinstance(action, dict) and action.get("action_type") == _BLOCK_ACTION_TYPE:
                return True
    return False


def _per_user_block_threshold(entry: dict) -> Decimal | None:
    """The dollar amount a per-user hard block trips at, or None when there isn't one.

    Reads ``quantity_threshold`` off the same per-user ``BLOCK_USAGE`` alert that
    :func:`_has_per_user_block` gates on (``quantity_type`` is ``LIST_PRICE_DOLLARS_USD`` and
    ``time_period`` is ``MONTH``, so it's a per-user monthly dollar cap). Budget tiers are picked as
    percentages of this, so surfacing it lets the admin see the dollars a percentage stands for. A
    block alert without a parseable threshold yields None — the wizard just omits the dollar hint.
    """
    for alert in entry.get("alert_configurations") or []:
        if not isinstance(alert, dict) or alert.get("scope_type") != _PER_USER_ALERT_SCOPE:
            continue
        blocks = any(
            isinstance(action, dict) and action.get("action_type") == _BLOCK_ACTION_TYPE
            for action in alert.get("action_configurations") or []
        )
        if blocks:
            return _parse_decimal(alert.get("quantity_threshold"))
    return None


def list_workspace_budgets(workspace: str, token: str) -> tuple[list[dict], str | None]:
    """List the Unity Gateway budgets that apply to this workspace.

    Returns ``(budgets, reason)`` where each budget is
    ``{"id", "display_name", "has_per_user_block", "per_user_threshold"}``. ``reason`` is None on
    success, otherwise it explains why the list is empty. ucode never creates budgets — an admin picks
    an existing one to attach a spend-routing policy to. ``has_per_user_block`` lets the picker hide
    budgets that can't enforce spend routing (see ``_has_per_user_block``); ``per_user_threshold`` is
    the per-user monthly dollar cap (a ``Decimal``, or None when it can't be read) so the tier prompt
    can show what a tier percentage works out to in dollars.
    """
    hostname = workspace_hostname(workspace)
    url = f"https://{hostname}{_WORKSPACE_BUDGETS_API_PATH}"
    payload, reason = _http_get_json(url, token, timeout=30)
    if reason is not None:
        return [], reason
    if not isinstance(payload, dict):
        return [], "workspace budget listing returned an unexpected response shape"
    raw = payload.get("workspace_ai_gateway_budgets")
    if not isinstance(raw, list):
        return [], "workspace budget listing returned no budgets"
    budgets: list[dict] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        budget_id = entry.get("budget_configuration_id")
        if not isinstance(budget_id, str) or not budget_id:
            continue
        display_name = entry.get("display_name")
        budgets.append(
            {
                "id": budget_id,
                "display_name": display_name if isinstance(display_name, str) else "",
                "has_per_user_block": _has_per_user_block(entry),
                "per_user_threshold": _per_user_block_threshold(entry),
            }
        )
    if not budgets:
        return [], "workspace budget listing returned no budgets"
    return budgets, None


def get_usage_dashboard_url(workspace: str, token: str) -> str | None:
    """Return the caller's published usage dashboard URL, if available.

    This optional link must not prevent displaying spend limits when the dashboard
    is absent, inaccessible, or temporarily unavailable.
    """
    url = f"https://{workspace_hostname(workspace)}/api/ai-gateway/v2/usage-analytics-dashboard"
    payload, reason = _http_get_json(url, token)
    if reason is not None or not isinstance(payload, dict):
        return None
    dashboard_url = payload.get("dashboard_url")
    if isinstance(dashboard_url, str) and dashboard_url.strip():
        return dashboard_url.strip()
    return None


def get_current_user_name(workspace: str, token: str) -> str | None:
    """Return the current user's login (email) via SCIM `Me`, or None on failure.

    Databricks puts the workspace login in `userName`; fall back to the first
    `emails` entry for workspaces that diverge."""
    payload = _scim_me(workspace, token)
    if payload is None:
        return None
    user_name = payload.get("userName")
    if isinstance(user_name, str) and user_name.strip():
        return user_name.strip()
    emails = payload.get("emails")
    if isinstance(emails, list):
        for entry in emails:
            if isinstance(entry, dict) and isinstance(entry.get("value"), str):
                return entry["value"].strip()
    return None


@overload
def run(
    args: list[str] | str,
    *,
    check: bool = True,
    capture_output: bool = False,
    text: Literal[True],
    env: dict[str, str] | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]: ...


@overload
def run(
    args: list[str] | str,
    *,
    check: bool = True,
    capture_output: bool = False,
    text: Literal[False] = False,
    env: dict[str, str] | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[bytes]: ...


def run(
    args: list[str] | str,
    *,
    check: bool = True,
    capture_output: bool = False,
    text: bool = False,
    env: dict[str, str] | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    return subprocess_cross_os.run(
        args,
        check=check,
        capture_output=capture_output,
        text=text,
        env=env,
        timeout=timeout,
        **(
            {"stdin": subprocess.DEVNULL}
            if capture_output
            else {"stdout": status_subprocess_stdout()}
        ),
    )


def build_databricks_cli_env(workspace: str, profile: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["DATABRICKS_HOST"] = workspace
    if profile is None:
        env.pop("DATABRICKS_CONFIG_PROFILE", None)
    return env


def workspace_hostname(workspace: str) -> str:
    parsed = urlparse(normalize_workspace_url(workspace))
    if not parsed.hostname:
        raise RuntimeError(f"Unable to derive hostname from workspace URL: {workspace}")
    return parsed.hostname


def workspace_origin(workspace: str) -> str:
    """Return the workspace scheme and authority, preserving an explicit port."""
    parsed = urlparse(normalize_workspace_url(workspace))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise RuntimeError(f"Unable to derive origin from workspace URL: {workspace}")
    return f"{parsed.scheme}://{parsed.netloc}"


def _parse_databricks_cli_version(output: str) -> tuple[int, int, int] | None:
    # Example output: "Databricks CLI v0.299.2"
    match = re.search(r"v?(\d+)\.(\d+)\.(\d+)", output)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _iter_databricks_executables() -> list[str]:
    """Scan PATH, falling back to standard macOS installs when no CLI is found.

    A machine can have more than one `databricks` on PATH (e.g. a stale
    ``~/.local/bin/databricks`` shadowing a newer Homebrew install); this is the
    first step of discovering all of them so the caller can pick the best one
    instead of `shutil.which`'s first match. Returns absolute paths and does NOT
    dedupe — the same real binary can be reachable via more than one PATH entry
    (e.g. a symlink), and deduping by realpath is `_discover_databricks_clis`'s
    job. On POSIX a candidate must have the execute bit; on Windows PATHEXT is
    honored (a matching filename is runnable — there's no execute bit to test).
    macOS GUI apps inherit a PATH without Homebrew or user-local install directories.
    """
    if os.name == "nt":
        exts = tuple(e for e in os.environ.get("PATHEXT", "").split(os.pathsep) if e) or (
            ".exe",
            ".bat",
            ".cmd",
        )

        def perms_ok(_path: str) -> bool:
            return True
    else:
        exts = ("",)

        def perms_ok(path: str) -> bool:
            return os.access(path, os.X_OK)

    search_groups = [os.environ.get("PATH", "").split(os.pathsep)]
    if sys.platform == "darwin":
        search_groups.append(
            ["/opt/homebrew/bin", "/usr/local/bin", os.path.expanduser("~/.local/bin")]
        )
    from ucode.state import recorded_databricks_cli

    # The GitHub Copilot app starts `ug auth-token` and `ug otel-headers` with a PATH that may
    # lack the CLI's directory.
    if recorded := recorded_databricks_cli():
        search_groups.append([os.path.dirname(recorded)])

    found: list[str] = []
    seen_dirs: set[str] = {""}  # seed with "" so empty PATH entries are skipped
    for directories in search_groups:
        for directory in directories:
            if directory in seen_dirs:
                continue
            seen_dirs.add(directory)
            for ext in exts:
                candidate = os.path.join(directory, f"databricks{ext}")
                if os.path.isfile(candidate) and perms_ok(candidate):
                    found.append(os.path.abspath(candidate))
        if found:
            return found
    return found


_CLI_CACHE_SCHEMA = 1
_DBEXEC_LAUNCHER_RE = re.compile(
    r"""\A#!/(?:usr/)?bin/(?:env[ \t]+)?(?:ba)?sh[ \t]*\r?\n"""
    r"""(?:[ \t]*(?:#[^\n]*|export[ \t]+DBEXEC_LAUNCH_INSTALLED_TOOL=(?:'[A-Za-z0-9._-]+'|"[A-Za-z0-9._-]+"|[A-Za-z0-9._-]+))?[ \t]*\r?\n)*"""
    r"""[ \t]*exec[ \t]+(['"]?)([^\s'"]+)\1[ \t]+repo[ \t]+run[ \t]+(['"]?)([A-Za-z0-9._-]+)\3[ \t]+"\$@"[ \t]*\r?\n?\Z"""
)

_CLI_CACHE_LOCK = threading.Lock()
# Maps wrapper path -> (wrapper_stat, resolved_target, target_stat, expires_at).
_DBEXEC_TARGET_CACHE: dict[str, tuple[list[int] | None, str, list[int] | None, float]] = {}


def _cli_cache_now() -> float:
    return time.time()


def _cli_cache_path() -> Path:
    return config_io.APP_DIR / "databricks-cli-cache.json"


def _file_stat_key(path: str, *, include_mtime: bool = True) -> list[int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    if include_mtime:
        return [st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size]
    # dbexec bumps mtime on its CAS hardlink on every access for LRU tracking.
    return [st.st_dev, st.st_ino, st.st_size]


def _load_cli_cache() -> dict[str, Any]:
    empty: dict[str, Any] = {"schema": _CLI_CACHE_SCHEMA, "dbexec": {}}
    cache_path = _cli_cache_path()
    try:
        st = os.lstat(cache_path)
        if not stat.S_ISREG(st.st_mode):
            return empty
        if os.name != "nt" and (st.st_uid != os.geteuid() or (st.st_mode & 0o022)):
            return empty
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(raw, dict) or raw.get("schema") != _CLI_CACHE_SCHEMA:
        return empty
    entries = raw.get("dbexec")
    return {
        "schema": _CLI_CACHE_SCHEMA,
        "dbexec": dict(entries) if isinstance(entries, dict) else {},
    }


def _save_cli_cache(data: dict[str, Any]) -> None:
    if config_io.is_dry_run():
        return
    try:
        config_io.atomic_write_json(_cli_cache_path(), data)
    except (OSError, RuntimeError):
        pass


def _parse_dbexec_launcher(path: str) -> tuple[str, str] | None:
    if os.name == "nt" or not os.path.isabs(path):
        return None
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > 4096:
            return None
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = _DBEXEC_LAUNCHER_RE.fullmatch(text)
    if not match:
        return None
    dbexec_raw, tool_name = match.group(2), match.group(4)
    if (
        not os.path.isabs(dbexec_raw)
        or os.path.basename(dbexec_raw) != "dbexec"
        or not os.path.isfile(dbexec_raw)
        or not os.access(dbexec_raw, os.X_OK)
    ):
        return None
    return dbexec_raw, tool_name


def _resolve_dbexec_via_cli(dbexec_bin: str, tool_name: str) -> str | None:
    try:
        result = subprocess_cross_os.run(
            [dbexec_bin, "repo", "resolve", tool_name],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout or "{}")
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        return None
    if payload.get("env"):
        return None
    argv = payload.get("argv_prefix")
    if not isinstance(argv, list) or len(argv) != 1 or not isinstance(argv[0], str):
        return None
    target = argv[0]
    if not os.path.isabs(target) or not os.path.isfile(target) or not os.access(target, os.X_OK):
        return None
    return target


def _invalidate_dbexec_target(path: str) -> None:
    real = os.path.realpath(path) if os.path.isabs(path) else path
    with _CLI_CACHE_LOCK:
        _DBEXEC_TARGET_CACHE.pop(path, None)
        _DBEXEC_TARGET_CACHE.pop(real, None)
        data = _load_cli_cache()
        if real in data["dbexec"]:
            data["dbexec"].pop(real, None)
            _save_cli_cache(data)


def _record_dbexec_backoff(path: str, wrapper_stat: list[int] | None = None) -> None:
    real = os.path.realpath(path) if os.path.isabs(path) else path
    if wrapper_stat is None and os.path.isabs(path):
        wrapper_stat = _file_stat_key(real)
    expires_at = _cli_cache_now() + 60
    with _CLI_CACHE_LOCK:
        _DBEXEC_TARGET_CACHE[path] = (wrapper_stat, path, None, expires_at)
        if wrapper_stat is not None:
            data = _load_cli_cache()
            data["dbexec"][real] = {
                "wrapper_stat": wrapper_stat,
                "target": None,
                "expires_at": expires_at,
            }
            _save_cli_cache(data)


def _valid_dbexec_entry(
    entry: object, wrapper_stat: list[int], now: float
) -> tuple[str | None, list[int] | None, float, tuple[int, int, int] | None] | None:
    if not isinstance(entry, dict):
        return None
    expires_at = entry.get("expires_at")
    if not (
        isinstance(expires_at, (int, float))
        and now < expires_at
        and entry.get("wrapper_stat") == wrapper_stat
    ):
        return None
    target = entry.get("target")
    if target is None:
        return None, None, float(expires_at), None
    target_stat = entry.get("target_stat")
    if not (
        isinstance(target, str)
        and os.path.isabs(target)
        and isinstance(target_stat, list)
        and os.access(target, os.X_OK)
        and _file_stat_key(target, include_mtime=False) == target_stat
    ):
        return None
    ver = entry.get("version")
    parsed_ver = (
        (ver[0], ver[1], ver[2])
        if isinstance(ver, list) and len(ver) == 3 and all(isinstance(p, int) for p in ver)
        else None
    )
    return target, target_stat, float(expires_at), parsed_ver


def resolve_databricks_cli(path: str) -> str:
    """Resolve a ``dbexec`` wrapper script to its cached Databricks CLI binary.

    Keeps ``databricks_cli_path()`` returning the stable PATH entry for callers
    that persist or validate shared paths (MDM, desktop plugins), while execution
    sites bypass the ``dbexec`` launcher using a TTL-bounded disk cache under
    ``APP_DIR``. Skips bypassing when running as root so ``sudo`` never executes
    a path read from a user-writable cache, and falls back to ``path`` on any
    miss, non-wrapper binary, or resolution failure.
    """
    if os.name == "nt" or os.geteuid() == 0 or not os.path.isabs(path):
        return path
    now = _cli_cache_now()
    real = os.path.realpath(path)
    wrapper_stat = _file_stat_key(real)
    with _CLI_CACHE_LOCK:
        cached_mem = _DBEXEC_TARGET_CACHE.get(path)
    if cached_mem is not None:
        mem_wrapper_stat, cached_target, mem_target_stat, cached_expires = cached_mem
        if now < cached_expires and wrapper_stat == mem_wrapper_stat:
            if cached_target == path:
                return cached_target
            if (
                os.access(cached_target, os.X_OK)
                and _file_stat_key(cached_target, include_mtime=False) == mem_target_stat
            ):
                return cached_target
            _invalidate_dbexec_target(path)

    launcher = _parse_dbexec_launcher(path)
    if launcher is None:
        with _CLI_CACHE_LOCK:
            _DBEXEC_TARGET_CACHE[path] = (wrapper_stat, path, None, float("inf"))
        return path

    if wrapper_stat is not None:
        with _CLI_CACHE_LOCK:
            entry = _load_cli_cache()["dbexec"].get(real)
        valid = _valid_dbexec_entry(entry, wrapper_stat, now)
        if valid is not None:
            target, target_stat, expires_at, _ = valid
            resolved = path if target is None else target
            with _CLI_CACHE_LOCK:
                _DBEXEC_TARGET_CACHE[path] = (wrapper_stat, resolved, target_stat, expires_at)
            return resolved

    dbexec_bin, tool_name = launcher
    target = _resolve_dbexec_via_cli(dbexec_bin, tool_name)
    if target is None:
        # Short disk+memory backoff so failed resolves don't repeat on every helper call.
        _record_dbexec_backoff(path, wrapper_stat)
        return path

    expires_at = now + 3600
    target_stat = _file_stat_key(target, include_mtime=False)
    with _CLI_CACHE_LOCK:
        _DBEXEC_TARGET_CACHE[path] = (wrapper_stat, target, target_stat, expires_at)
        if wrapper_stat is not None and target_stat is not None:
            data = _load_cli_cache()
            prev = data["dbexec"].get(real)
            # Preserve cached version across a pure TTL refresh when the binary did not change.
            prev_ver = (
                prev.get("version")
                if isinstance(prev, dict)
                and prev.get("target") == target
                and prev.get("target_stat") == target_stat
                else None
            )
            record: dict[str, Any] = {
                "wrapper_stat": wrapper_stat,
                "target": target,
                "target_stat": target_stat,
                "expires_at": expires_at,
            }
            if prev_ver is not None:
                record["version"] = prev_ver
            data["dbexec"][real] = record
            _save_cli_cache(data)
    return target


def _cached_dbexec_version(wrapper_path: str, target_path: str) -> tuple[int, int, int] | None:
    real = os.path.realpath(wrapper_path)
    wrapper_stat = _file_stat_key(real)
    if wrapper_stat is None:
        return None
    with _CLI_CACHE_LOCK:
        entry = _load_cli_cache()["dbexec"].get(real)
    valid = _valid_dbexec_entry(entry, wrapper_stat, _cli_cache_now())
    if valid is not None and valid[0] == target_path:
        return valid[3]
    return None


def _store_dbexec_version(
    wrapper_path: str, target_path: str, version: tuple[int, int, int]
) -> None:
    real = os.path.realpath(wrapper_path)
    target_stat = _file_stat_key(target_path, include_mtime=False)
    if target_stat is None:
        return
    with _CLI_CACHE_LOCK:
        data = _load_cli_cache()
        entry = data["dbexec"].get(real)
        if (
            isinstance(entry, dict)
            and entry.get("target") == target_path
            and entry.get("target_stat") == target_stat
        ):
            entry["version"] = list(version)
            _save_cli_cache(data)


def _run_databricks_cli(
    args: Sequence[str],
    *,
    cli: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess:
    cli_path = databricks_cli_path() if cli is None else cli
    exec_path = resolve_databricks_cli(cli_path)
    exec_fn = run if runner is None else runner
    try:
        return exec_fn([exec_path, *args], **kwargs)
    except OSError:
        if exec_path == cli_path:
            raise
        _record_dbexec_backoff(cli_path)
        return exec_fn([cli_path, *args], **kwargs)


def _probe_databricks_cli_version(executable: str) -> tuple[int, int, int] | None:
    try:
        result = run(
            [executable, "--version"], check=False, capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    raw = result.stdout or result.stderr or ""
    output = (raw if isinstance(raw, str) else raw.decode(errors="replace")).strip()
    return _parse_databricks_cli_version(output)


def _read_databricks_cli_version(path: str) -> tuple[int, int, int] | None:
    """Run ``<path> --version`` and parse it. None on any subprocess or parse failure.

    Used only by discovery, which is what establishes ``path`` in the first
    place — every other caller reads a version through ``databricks_cli_path()``.
    """
    exec_path = resolve_databricks_cli(path)
    if exec_path != path:
        cached = _cached_dbexec_version(path, exec_path)
        if cached is not None:
            return cached
        parsed = _probe_databricks_cli_version(exec_path)
        if parsed is not None:
            _store_dbexec_version(path, exec_path, parsed)
            return parsed
        _record_dbexec_backoff(path)
    return _probe_databricks_cli_version(path)


# Process-lifetime cache of discovered `databricks` binaries as an ordered list,
# best-first: highest parseable version first, unparseable ones last, with PATH order
# preserved among equals. `databricks_cli_path` just reads the front. None means
# "not yet scanned" — distinct from an empty list, a cached "found nothing".
_DISCOVERED_DATABRICKS_CLIS_ORDERED: list[tuple[str, tuple[int, int, int] | None]] | None = None


def _discover_databricks_clis(
    *, use_cache: bool = True
) -> list[tuple[str, tuple[int, int, int] | None]]:
    """Find distinct `databricks` binaries in the search locations, ordered best-first.

    Dedupes by ``os.path.realpath`` (first PATH-order occurrence wins), so the
    same binary reachable via more than one PATH entry is only probed once.
    Version is None when the candidate's ``--version`` errors or its output can't
    be parsed. The result is sorted newest-version-first (unparseable last, PATH
    order kept among ties), so the front entry is the one to run. Cached for the
    life of the process; pass ``use_cache=False`` to force a fresh scan (which
    also refreshes the cache).
    """
    global _DISCOVERED_DATABRICKS_CLIS_ORDERED
    if use_cache and _DISCOVERED_DATABRICKS_CLIS_ORDERED is not None:
        return _DISCOVERED_DATABRICKS_CLIS_ORDERED

    seen_real: set[str] = set()
    discovered: list[tuple[str, tuple[int, int, int] | None]] = []
    for path in _iter_databricks_executables():
        real = os.path.realpath(path)
        if real in seen_real:
            continue
        seen_real.add(real)
        discovered.append((path, _read_databricks_cli_version(path)))

    # Best-first: highest version wins. A stable sort keeps PATH order among equal
    # versions, and the None-version sentinel (unparseable) sinks below every real one.
    discovered.sort(key=lambda pv: pv[1] or (-1, -1, -1), reverse=True)
    _DISCOVERED_DATABRICKS_CLIS_ORDERED = discovered
    return _DISCOVERED_DATABRICKS_CLIS_ORDERED


def _select_databricks_cli(
    minimum: tuple[int, int, int],
) -> tuple[str, tuple[int, int, int]] | tuple[None, None]:
    """The newest discovered CLI whose version is >= ``minimum``, or ``(None, None)``.

    Discovery is already ordered newest-first, so the first match is the newest
    one meeting ``minimum`` (ties resolve to the earliest on PATH).
    """
    for path, version in _discover_databricks_clis():
        if version is not None and version >= minimum:
            return path, version
    return None, None


def databricks_cli_path() -> str:
    """Absolute path to the `databricks` binary every subprocess call must use.

    A machine can have more than one `databricks` on PATH (e.g. a stale
    ``~/.local/bin/databricks`` shadowing a newer Homebrew install), and
    `shutil.which` only ever returns the first match — which may be the wrong
    one. Discovery instead orders every binary newest-first, so the front entry
    is the one to run. If PATH has no CLI on macOS, discovery checks standard
    Homebrew and user-local install directories for desktop GUI helpers.
    Its absolute path prevents later PATH changes from selecting another binary.
    Falls back to the bare name only when nothing is discovered at all —
    running it then raises FileNotFoundError, which callers surface as "CLI not
    installed". Cached via discovery — call ``clear_databricks_cli_cache()`` to
    force re-resolution (e.g. after installing/upgrading the CLI).
    """
    clis = _discover_databricks_clis()
    return clis[0][0] if clis else "databricks"


def clear_databricks_cli_cache() -> None:
    """Forget cached CLI discovery/resolution (used by tests, and after an install/upgrade)."""
    global _DISCOVERED_DATABRICKS_CLIS_ORDERED
    _DISCOVERED_DATABRICKS_CLIS_ORDERED = None
    with _CLI_CACHE_LOCK:
        _DBEXEC_TARGET_CACHE.clear()
        if not config_io.is_dry_run():
            try:
                _cli_cache_path().unlink(missing_ok=True)
            except OSError:
                pass
    with _AUTH_LOGIN_NO_BROWSER_SUPPORT_LOCK:
        _AUTH_LOGIN_NO_BROWSER_SUPPORT.clear()


def databricks_cli_installed() -> bool:
    """Whether any `databricks` binary was discovered."""
    return bool(_discover_databricks_clis())


def _windows_user_path() -> str | None:
    if sys.platform != "win32":
        return None

    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, "Path")
    except OSError:
        return None
    return value if isinstance(value, str) else None


def _refresh_windows_path() -> None:
    local_app_data = os.environ.get("LOCALAPPDATA")
    path = os.environ.get("PATH", "")
    entries = path.split(os.pathsep) if path else []
    persisted_path = _windows_user_path()
    candidates = persisted_path.split(os.pathsep) if persisted_path else []
    if local_app_data:
        candidates.insert(0, str(Path(local_app_data) / "Microsoft" / "WinGet" / "Links"))

    known = {os.path.normcase(entry) for entry in entries}
    new_entries = []
    for entry in candidates:
        expanded = os.path.expandvars(entry)
        normalized = os.path.normcase(expanded)
        if expanded and normalized not in known:
            new_entries.append(expanded)
            known.add(normalized)
    if not new_entries:
        return
    # Writing renames the inherited `Path` to `PATH` for child processes, so only write on change.
    os.environ["PATH"] = os.pathsep.join([*new_entries, *entries])
    clear_databricks_cli_cache()


@metrics.timed(metrics.DEPENDENCY_INSTALL_DURATION_MS, dependency="databricks_cli")
def _run_databricks_cli_installer(brew_subcommand: str = "install") -> None:
    metrics.annotate(action="update" if brew_subcommand == "upgrade" else "install")
    system = platform.system()
    try:
        if system == "Windows":
            winget = shutil.which("winget")
            if winget is None:
                raise RuntimeError(
                    "WinGet is required on Windows. Install App Installer, then run "
                    f"`winget install --exact --id {WINDOWS_DATABRICKS_WINGET_PACKAGE}`."
                )
            run(
                [
                    winget,
                    brew_subcommand,
                    "--exact",
                    "--id",
                    WINDOWS_DATABRICKS_WINGET_PACKAGE,
                    "--source",
                    "winget",
                    "--accept-package-agreements",
                    "--accept-source-agreements",
                ],
                timeout=240,
            )
            _refresh_windows_path()
        elif system == "Darwin" and shutil.which("brew"):
            run(["brew", brew_subcommand, "databricks/tap/databricks"], timeout=240)
        elif shutil.which("curl"):
            run(["sh", "-c", f"curl -fsSL {UNIX_DATABRICKS_INSTALL_URL} | sudo sh"], timeout=240)
        elif shutil.which("wget"):
            run(["sh", "-c", f"wget -qO- {UNIX_DATABRICKS_INSTALL_URL} | sudo sh"], timeout=240)
        else:
            raise RuntimeError("Neither curl nor wget is available.")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError) as exc:
        message = "Failed to install/upgrade Databricks CLI automatically."
        if system == "Windows" and isinstance(exc, RuntimeError):
            message += f"\n{exc}"
        raise RuntimeError(message) from exc
    # A binary may have just been installed/upgraded at a new (or the same) path;
    # drop any stale discovery/resolution so the next lookup re-scans PATH.
    clear_databricks_cli_cache()


def ensure_databricks_cli_version(
    minimum: tuple[int, int, int] = MIN_DATABRICKS_CLI_VERSION,
) -> None:
    discovery_was_cached = _DISCOVERED_DATABRICKS_CLIS_ORDERED is not None
    clis = _discover_databricks_clis()
    if discovery_was_cached and not any(
        version is not None and version >= minimum for _, version in clis
    ):
        # Recheck an insufficient result before upgrading: a prior probe may have failed,
        # or another process may have installed a CLI that meets this higher floor.
        clis = _discover_databricks_clis(use_cache=False)
    if not clis:
        raise RuntimeError("Failed to read Databricks CLI version.")

    parsed = [(path, version) for path, version in clis if version is not None]
    if not parsed:
        # Best-effort sample for the error message: the binary we'd run's raw
        # `--version` output (already known unparseable, but worth showing why).
        try:
            result = _run_databricks_cli(
                ["--version"],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            raw = result.stdout or result.stderr or ""
            output = (raw if isinstance(raw, str) else raw.decode(errors="replace")).strip()
        except (OSError, subprocess.TimeoutExpired) as exc:
            output = f"<error reading version: {exc}>"
        raise RuntimeError(
            f"Could not parse Databricks CLI version from `databricks --version` output: {output!r}"
        )

    newest_path, newest_version = max(parsed, key=lambda item: item[1])
    if newest_version < minimum:
        current = ".".join(str(n) for n in newest_version)
        required = ".".join(str(n) for n in minimum)
        print_warning(
            f"Databricks CLI v{current} is too old (need v{required} or newer). Upgrading..."
        )
        _run_databricks_cli_installer(brew_subcommand="upgrade")
        ensure_databricks_cli_version(minimum)
        return

    # Keep successful discovery for the remaining launch checks and auth calls.
    # Installers invalidate it after replacing a binary.


def databricks_cli_version() -> tuple[int, int, int] | None:
    """Return the version of the Databricks CLI that ``databricks_cli_path()``
    would run, or None if none was discovered / its version can't be
    read/parsed. Unlike ``ensure_databricks_cli_version`` this only reports —
    it never upgrades — so ``ucode doctor`` can decide what to recommend."""
    # Discovery is ordered best-first, so the front entry's version is the one
    # `databricks_cli_path()` would run.
    clis = _discover_databricks_clis()
    return clis[0][1] if clis else None


def upgrade_databricks_cli() -> bool:
    """Upgrade an already-installed Databricks CLI to the latest release.
    Returns True on success, False if the installer failed."""
    try:
        _run_databricks_cli_installer(brew_subcommand="upgrade")
    except RuntimeError:
        return False
    return True


def install_databricks_cli(
    minimum: tuple[int, int, int] = MIN_DATABRICKS_CLI_VERSION,
    *,
    skip_version_check: bool = False,
) -> None:
    """Ensure the Databricks CLI is installed and (unless skipped) new enough.

    ``skip_version_check`` is set on ``--skip-preflight`` launches: they trust a
    prior ``ucode configure`` and must not re-run the minimum-version gate, whose
    ``databricks aitools`` floor (v1.0.0) rejects a perfectly usable public-preview
    build (e.g. v0.299.2) as a false positive. A missing CLI is still installed —
    only the version *check* is bypassed."""
    if platform.system() == "Windows":
        _refresh_windows_path()

    if databricks_cli_installed():
        if not skip_version_check:
            ensure_databricks_cli_version(minimum)
        return

    print_section("Bootstrap")
    print_warning("`databricks` was not found. Installing Databricks CLI...")
    _run_databricks_cli_installer(brew_subcommand="install")

    if not _discover_databricks_clis(use_cache=False):
        raise RuntimeError(
            "Databricks CLI install completed, but `databricks` is still not on PATH."
        )
    if not skip_version_check:
        ensure_databricks_cli_version(minimum)


def install_ai_tools(agent_tokens: list[str], profile: str | None = None) -> None:
    """Install Databricks AI Tools for the given agents (e.g. ``claude-code``).

    Databricks AI Tools is the set of skills and plugins that teach coding
    agents how to work with Databricks (installed via ``databricks aitools``).
    Idempotent and best-effort: any failure only warns (surfacing the CLI's
    own error), since AI Tools aren't required to launch an agent."""
    if not agent_tokens:
        return

    agents_arg = ",".join(agent_tokens)
    try:
        with spinner(f"Installing Databricks AI Tools for {agents_arg}..."):
            _run_databricks_cli(
                [
                    "aitools",
                    "install",
                    "--agents",
                    agents_arg,
                    "--scope",
                    "global",
                ]
                + _profile_args(profile),
                check=True,
                capture_output=True,
                text=True,
                timeout=300,
            )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        # The CLI version is already guaranteed by ensure_databricks_cli_version,
        # so any failure here is something else (e.g. an agent binary missing
        # from PATH). Surface the CLI's own error rather than guessing a cause.
        detail = getattr(exc, "stderr", None) or ""
        if isinstance(detail, bytes):  # TimeoutExpired.stderr is bytes even with text=True
            detail = detail.decode(errors="replace")
        detail = detail.strip()
        reason = detail.splitlines()[-1] if detail else str(exc)
        print_warning(f"Could not install Databricks AI Tools: {reason}")
    else:
        print_success("Databricks AI Tools installed")


def _profile_args(profile: str | None) -> list[str]:
    """Return ``["--profile", profile]`` when set, otherwise an empty list.

    Centralizing this keeps every `databricks` CLI invocation in this module
    consistent when a workspace's `~/.databrickscfg` has more than one profile
    pointing at the same host."""
    return ["--profile", profile] if profile else []


def external_bearer_configured() -> bool:
    """Whether something outside ucode owns auth for this process.

    True when either hatch is set: ``DATABRICKS_BEARER`` (a pre-fetched bearer)
    or ``DATABRICKS_BEARER_COMMAND`` (one minted on demand). Both make an
    interactive login pointless, since ``get_databricks_token`` returns before
    it ever reaches the OAuth path."""
    return bool(
        os.environ.get("DATABRICKS_BEARER", "").strip()
        or os.environ.get("DATABRICKS_BEARER_COMMAND", "").strip()
    )


def save_databricks_cli_oauth_profile(
    workspace: str, profile: str, client_id: str, *, workspace_id: str | None = None
) -> None:
    """Persist the profile metadata normally written by ``databricks auth login``."""
    cfg_path = Path(os.environ.get("DATABRICKS_CONFIG_FILE") or "~/.databrickscfg").expanduser()
    parser = configparser.ConfigParser(default_section="@ucode-no-defaults@", interpolation=None)
    try:
        parser.read(cfg_path, encoding="utf-8")
        if parser.has_section(profile):
            parser.remove_section(profile)
        parser[profile] = {
            "host": workspace,
            "auth_type": "databricks-cli",
            "client_id": client_id,
        }
        if workspace_id:
            parser[profile]["workspace_id"] = workspace_id
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=cfg_path.parent, prefix=f".{cfg_path.name}.")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            parser.write(handle)
        os.replace(tmp_name, cfg_path)
    except (configparser.Error, OSError) as exc:
        raise RuntimeError(f"Could not save Databricks CLI profile '{profile}'.") from exc


def has_valid_databricks_auth(workspace: str, profile: str | None = None) -> bool:
    return check_databricks_auth(workspace, profile) is True


def check_databricks_auth(workspace: str, profile: str | None = None) -> bool | None:
    """Whether the workspace has valid credentials, or None when the CLI could not be run to check.

    None covers a CLI that fails to start (e.g. Windows `Access is denied` inside an agent sandbox)
    or times out, so callers can tell "unchecked" from "rejected".
    """
    # Auth owned elsewhere is valid by definition: skip the `databricks auth
    # token` shell-out (which only knows user-OAuth) and any login it triggers.
    if external_bearer_configured():
        return True
    _log_auth_diagnostics()
    # Mirror run_databricks_login: when ~/.databrickscfg has multiple
    # profiles for the same host, `databricks auth token --host …` refuses
    # to disambiguate without --profile, so resolve it from the host here.
    profile = profile or find_profile_name_for_host(workspace)
    # Only a memoized token short-circuits: a memoized failure must not stop the
    # caller's interactive login from being offered.
    memo_key = _token_memo_key(workspace, profile)
    memoized = _memoized_token(memo_key)
    if memoized is not None and memoized.token:
        return True
    with _token_inflight_lock(memo_key):
        # A negative memo is deliberately ignored, but another successful
        # fetch may have completed while this caller waited for the key.
        memoized = _memoized_token(memo_key)
        if memoized is not None and memoized.token:
            return True
        epoch = _token_cache_epoch()
        try:
            env = build_databricks_cli_env(workspace, profile)
            result = _run_databricks_cli(
                [
                    "auth",
                    "token",
                    "--host",
                    workspace,
                    *_profile_args(profile),
                    "--output",
                    "json",
                ],
                check=False,
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            _debug(
                "has_valid_databricks_auth",
                _format_subprocess_result(result),
            )
            if result.returncode != 0:
                return False
            data = json.loads(result.stdout or "{}")
            token = data.get("access_token")
            if not token:
                return False
            _remember_token(memo_key, token, _token_lifetime_s(data), _token_epoch=epoch)
            return True
        except json.JSONDecodeError as exc:
            _debug("has_valid_databricks_auth", f"exception: {type(exc).__name__}: {exc}")
            return False
        except (OSError, subprocess.TimeoutExpired) as exc:
            _debug("has_valid_databricks_auth", f"exception: {type(exc).__name__}: {exc}")
            return None


def list_profile_entries(*, strict: bool = False) -> list[dict]:
    """Return raw profile dicts ({"name", "host", "auth_type", ...}) from
    `databricks auth profiles --skip-validate`.

    Only local metadata is needed here. Validating every profile would contact unrelated
    workspaces and refresh their credentials before ug checks the selected workspace's auth.
    The returned ``valid`` field is not an authentication result and must not be used as one.

    Each profile is returned individually — duplicate hosts (multiple
    profiles pointing at the same workspace) appear as separate entries so the
    workspace picker can offer each profile by name. Order matches the CLI's
    own ordering.

    Returns ``[]`` on any failure (CLI missing, timeout, non-zero exit, JSON
    decode error). When ``UCODE_DEBUG=1`` each dropout path logs *why* the
    result was empty so a silently-disappearing workspace picker is
    diagnosable from ``~/.ucode/debug.log``. ``strict`` raises on lookup failure so
    configure cannot mistake an unreadable profile list for a new profile name.
    """
    lookup_error = "Could not read Databricks profiles. Run `databricks auth profiles` and retry."
    try:
        result = _run_databricks_cli(
            ["auth", "profiles", "--skip-validate", "--output", "json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _debug("list_profile_entries", f"subprocess error: {type(exc).__name__}: {exc}")
        if strict:
            raise RuntimeError(lookup_error) from exc
        return []
    if result.returncode != 0:
        _debug("list_profile_entries", _format_subprocess_result(result))
        if strict:
            raise RuntimeError(lookup_error)
        return []
    try:
        payload = json.loads(result.stdout or "{}")
    except ValueError as exc:
        _debug("list_profile_entries", f"json decode error: {exc}")
        if strict:
            raise RuntimeError(lookup_error) from exc
        return []
    profiles = payload.get("profiles") if isinstance(payload, dict) else None
    # The CLI emits null when no profiles exist.
    if profiles is None:
        profiles = []
    if strict and (
        not isinstance(payload, dict)
        or "profiles" not in payload
        or not isinstance(profiles, list)
        or any(not isinstance(p, dict) or not p.get("name") for p in profiles)
    ):
        _debug("list_profile_entries", "invalid profile list shape")
        raise RuntimeError(lookup_error)
    profiles = profiles or []
    entries = [p for p in profiles if isinstance(p, dict)]
    # The CLI infers implicit PAT auth only during validation. Retain ug's PAT
    # filtering and explicit --use-pat support without contacting those hosts.
    missing_auth_type = [p for p in entries if not p.get("auth_type")]
    if missing_auth_type and (config := _read_databrickscfg()) is not None:
        for entry in missing_auth_type:
            name = entry.get("name")
            if isinstance(name, str) and config.has_section(name):
                if config.get(name, "token", fallback="").strip():
                    entry["auth_type"] = "pat"
    return entries


def get_databricks_profiles() -> list[tuple[str, str]]:
    """Return [(host_url, profile_name), ...] from Databricks CLI profiles."""
    return profile_choices(list_profile_entries())


def profile_choices(profiles: list[dict]) -> list[tuple[str, str]]:
    """The non-PAT ``(host_url, profile_name)`` pairs among ``list_profile_entries`` results."""
    out: list[tuple[str, str]] = []
    pat = 0
    for p in profiles:
        host = (p.get("host") or "").rstrip("/")
        name = p.get("name")
        if not host or not name:
            continue
        if p.get("auth_type") == "pat":
            pat += 1
            continue
        out.append((host, name))

    _debug(
        "get_databricks_profiles",
        f"returned={len(out)} total={len(profiles)} pat={pat}",
    )
    return out


def find_profile_name_for_host(workspace: str) -> str | None:
    """Find the Databricks CLI profile name matching a workspace URL."""
    normalized = workspace.rstrip("/")
    for host, name in get_databricks_profiles():
        if host == normalized:
            return name
    return None


def find_profile_name_for_workspace(
    workspace: str, workspace_id: str | None, *, entries: list[dict] | None = None
) -> str | None:
    """Like :func:`find_profile_name_for_host`, preferring the profile for ``workspace_id``.

    On a host that serves several workspaces any of its profiles mints the account token ug needs,
    so another workspace's profile is the fallback.
    """
    if not workspace_id:
        return find_profile_name_for_host(workspace)
    normalized = workspace.rstrip("/")
    fallback: str | None = None
    for entry in entries if entries is not None else list_profile_entries():
        name = entry.get("name")
        host = str(entry.get("host") or "").rstrip("/")
        if not name or host != normalized or entry.get("auth_type") == "pat":
            continue
        if str(entry.get("workspace_id") or "") == workspace_id:
            return str(name)
        fallback = fallback or str(name)
    return fallback


def _new_profile_name(workspace: str, entries: list[dict]) -> str:
    label = (urlparse(workspace).hostname or "workspace").split(".")[0]
    taken = {str(entry.get("name")) for entry in entries if entry.get("name")}
    name = f"ug-{label}"
    suffix = 2
    while name in taken:
        name = f"ug-{label}-{suffix}"
        suffix += 1
    return name


def profile_auth_type(profile: str) -> str | None:
    """Return the auth_type of a Databricks CLI profile (e.g. "pat"), or None."""
    for p in list_profile_entries():
        if p.get("name") == profile:
            auth_type = p.get("auth_type")
            return auth_type if isinstance(auth_type, str) else None
    return None


def _read_databrickscfg() -> configparser.ConfigParser | None:
    """Read profiles without inheriting credentials from the ``[DEFAULT]`` profile."""
    cfg_path = Path(os.environ.get("DATABRICKS_CONFIG_FILE") or "~/.databrickscfg").expanduser()
    parser = configparser.ConfigParser(default_section="@ucode-no-defaults@", interpolation=None)
    try:
        if not parser.read(cfg_path, encoding="utf-8"):
            return None
    except (configparser.Error, OSError, UnicodeError):
        return None
    return parser


def _read_databrickscfg_token(profile: str) -> str | None:
    """Read the static PAT from its own profile, including ``[DEFAULT]`` when selected.

    `databricks auth token` only knows OAuth caches; for PAT profiles the PAT
    itself is the credential, stored in the config file.
    """
    parser = _read_databrickscfg()
    if parser is None or not parser.has_section(profile):
        return None
    token = (parser.get(profile, "token", fallback="") or "").strip()
    return token or None


def resolve_pat_token(profile: str | None) -> str | None:
    """Return the static PAT of a PAT-type Databricks CLI profile, or None.

    Only consulted when the user explicitly opted in via
    ``ucode configure --profile <name> --use-pat`` — ucode never picks up a
    PAT implicitly."""
    if profile and profile_auth_type(profile) == "pat":
        return _read_databrickscfg_token(profile)
    return None


def ensure_pat_bearer(profile: str | None, pat: str | None = None) -> bool:
    """Ensure ``DATABRICKS_BEARER`` holds a usable token for a ``--use-pat`` profile.

    If a non-empty bearer is already in the environment it wins (the CI escape
    hatch). Otherwise the profile's static PAT is exported — callers that have
    already resolved it (e.g. ``configure_shared_state``) pass it via ``pat`` to
    skip a redundant ``~/.databrickscfg`` read; everyone else lets this resolve
    it. An exported-but-*empty* ``DATABRICKS_BEARER`` is treated as absent —
    matching ``get_databricks_token``'s own ``.strip()`` check — so a stray
    ``export DATABRICKS_BEARER=`` does not shadow the PAT and silently force the
    OAuth path (which fails for PAT-only profiles).

    Returns ``True`` iff a usable bearer is now present in the environment."""
    if os.environ.get("DATABRICKS_BEARER", "").strip():
        return True
    pat = pat or resolve_pat_token(profile)
    if pat:
        os.environ["DATABRICKS_BEARER"] = pat
        return True
    return False


def apply_pat_environment(state: dict) -> None:
    """Export the configured profile's PAT as ``DATABRICKS_BEARER`` when the
    workspace was configured with ``--use-pat``.

    Every token fetch in this process (and in launched agent subprocesses,
    which inherit the environment) then takes the existing static-bearer
    short-circuit instead of the OAuth-only `databricks auth token` path.
    A non-empty bearer already present in the environment is left untouched."""
    if not state.get("use_pat"):
        return
    ensure_pat_bearer(state.get("profile"))


@metrics.timed(metrics.DATABRICKS_LOGIN_DURATION_MS, login_method="cli")
def run_databricks_login(
    workspace: str, profile: str | None = None, *, workspace_id: str | None = None
) -> None:
    """Run databricks auth login unconditionally.

    When ``profile`` is provided, it is passed via ``--profile``. Otherwise we
    fall back to looking up an existing profile by host so a stored session is
    refreshed in place rather than overwriting another profile's tokens.

    Existing profiles keep their workspace selection: their account token can authenticate
    another workspace on the same host. New profiles use ``workspace_id``. With no profile on
    that host yet, the login names a new one: without a name the CLI saves none outside a terminal,
    and its own default is shared by every workspace of the account."""
    metrics.mark_login()
    print_section("Databricks Login")
    print_kv("Workspace", workspace)
    print_note("A browser may open for `databricks auth login`.")
    try:
        entries = list_profile_entries(strict=True) if workspace_id else []
        profile_name = profile or find_profile_name_for_workspace(
            workspace, workspace_id, entries=entries
        )
        login_host = workspace_key(workspace, workspace_id)
        if workspace_id and profile_name:
            entry = next(
                (p for p in entries if p.get("name") == profile_name),
                None,
            )
            if entry is not None:
                saved_workspace = split_workspace_url(str(entry.get("host") or ""))
                if saved_workspace.host.lower() != split_workspace_url(workspace).host.lower():
                    raise RuntimeError(
                        f"Databricks CLI profile '{profile_name}' belongs to a different host "
                        f"({saved_workspace.host}). Use a profile for the selected workspace host "
                        "or a new profile name."
                    )
                # Login writes the profile; changing its selector would rebind a user's profile.
                saved_id = (
                    str(entry.get("workspace_id") or "").strip() or saved_workspace.workspace_id
                )
                login_host = workspace_key(workspace, saved_id)
        if workspace_id and profile_name is None:
            profile_name = _new_profile_name(workspace, entries)
        _run_databricks_cli(
            [
                "auth",
                "login",
                "--host",
                login_host,
                *_profile_args(profile_name),
            ],
            env=build_databricks_cli_env(workspace, profile_name),
            timeout=300,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError("`databricks auth login` failed.") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("`databricks auth login` timed out.") from exc
    finally:
        # Even a failed login may have replaced the profile's tokens.
        clear_databricks_token_cache()
    print_success("Databricks authentication complete")


def ensure_databricks_auth(
    workspace: str,
    profile: str | None = None,
    *,
    quiet: bool = False,
    workspace_id: str | None = None,
    on_login: Callable[[], None] | None = None,
) -> None:
    """Check auth and login only if needed (used by launch path).

    ``quiet`` suppresses the "already available" line for a caller that only needs a token before
    some later step re-authenticates and reports it — otherwise the same success prints twice. A
    login that actually runs is never silent.
    """
    with spinner("Checking Databricks auth..."):
        auth_is_valid = has_valid_databricks_auth(workspace, profile)
    if auth_is_valid:
        if not quiet:
            print_success(f"Databricks auth already available for {workspace}")
        return
    if on_login is not None:
        on_login()
    run_databricks_login(workspace, profile, workspace_id=workspace_id)


def _bearer_from_command(command: str) -> str:
    """Run ``DATABRICKS_BEARER_COMMAND`` and return the bearer it prints.

    Fails closed instead of falling through to OAuth: a caller that set this
    owns auth, and its profile usually carries no OAuth cache, so a fallback
    would report a misleading stale-login error instead of the real cause.
    Mirrors how ``auth-token --use-pat`` fails closed for the same reason."""
    _debug("get_databricks_token", "using DATABRICKS_BEARER_COMMAND")
    try:
        # Windows takes the command line as one string and lets CreateProcess
        # split it: shlex's POSIX rules would eat the backslashes in `C:\...`,
        # and posix=False would keep the quotes around a path with spaces. This
        # is the inverse of what build_auth_shell_command emits there.
        argv = command if os.name == "nt" else shlex.split(command)
        result = run(
            argv,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(
            f"DATABRICKS_BEARER_COMMAND could not be run: {type(exc).__name__}: {exc}. "
            f"Command: {command}"
        ) from exc
    # Deliberately not _format_subprocess_result: that includes stdout on a
    # non-zero exit, and this command's stdout is the bearer itself.
    stderr = (result.stderr or "").strip()[:500]
    _debug("bearer command", f"rc={result.returncode} stderr={stderr!r}")
    token = (result.stdout or "").strip()
    if result.returncode == 0 and token:
        return token
    # A non-zero exit fails closed even when something reached stdout: that is a
    # diagnostic, not a bearer, and forwarding it only resurfaces as a 401.
    reason = f"exited {result.returncode}" if result.returncode else "printed no token"
    detail = f" Stderr: {stderr}" if stderr else ""
    raise RuntimeError(f"DATABRICKS_BEARER_COMMAND {reason}. Command: {command}.{detail}")


@dataclass(frozen=True)
class _MemoizedToken:
    token: str | None
    error: str | None
    valid_until: float
    wall_valid_until: float
    # Duration of the real fetch that populated this memo when no timed observation
    # reported it (an untimed caller ran the fetch); the first timed caller that
    # reuses the token reports it and the field is cleared.
    unreported_fetch_ms: float | None = None
    reason: Literal["expired", "missing"] | None = None


_TOKEN_MEMO: dict[tuple[str, str | None], _MemoizedToken] = {}
_TOKEN_MEMO_LOCK = threading.Lock()
_TOKEN_IN_FLIGHT_LOCKS: dict[tuple[str, str | None], threading.Lock] = {}
_TOKEN_CACHE_EPOCH = 0
# Keyed by CLI path: whether `databricks auth login` accepts `--no-browser`.
_AUTH_LOGIN_NO_BROWSER_SUPPORT: dict[str, bool] = {}
_AUTH_LOGIN_NO_BROWSER_SUPPORT_LOCK = threading.Lock()


def clear_databricks_token_cache() -> None:
    """Forget memoized tokens and failures (after a login, and between tests)."""
    global _TOKEN_CACHE_EPOCH
    with _TOKEN_MEMO_LOCK:
        _TOKEN_CACHE_EPOCH += 1
        _TOKEN_MEMO.clear()


def _token_memo_key(workspace: str, profile: str | None) -> tuple[str, str | None]:
    return workspace.rstrip("/"), profile


def _token_inflight_lock(key: tuple[str, str | None]) -> threading.Lock:
    """Return the persistent single-flight lock for one workspace/profile key."""
    with _TOKEN_MEMO_LOCK:
        lock = _TOKEN_IN_FLIGHT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _TOKEN_IN_FLIGHT_LOCKS[key] = lock
        return lock


def _token_cache_epoch() -> int:
    with _TOKEN_MEMO_LOCK:
        return _TOKEN_CACHE_EPOCH


def _memoized_token(key: tuple[str, str | None]) -> _MemoizedToken | None:
    with _TOKEN_MEMO_LOCK:
        entry = _TOKEN_MEMO.get(key)
        if entry is None:
            return None
        # Monotonic time may pause during suspend; wall time catches expiry
        # during sleep, while monotonic time bounds reuse after clock rollback.
        if time.monotonic() >= entry.valid_until or time.time() >= entry.wall_valid_until:
            del _TOKEN_MEMO[key]
            return None
        return entry


def _token_lifetime_s(payload: dict) -> float | None:
    """Seconds until a token expires, using the earliest stated deadline.

    The earlier of ``expires_in`` and the absolute ``expiry`` wins, so a CLI
    that echoes the as-issued ``expires_in`` cannot stretch the memo past the
    token.
    """
    lifetimes: list[float] = []
    expires_in = payload.get("expires_in")
    if isinstance(expires_in, int | float) and not isinstance(expires_in, bool):
        lifetimes.append(float(expires_in))
    expiry = payload.get("expiry")
    if isinstance(expiry, str) and expiry:
        try:
            parsed = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            lifetimes.append(parsed.timestamp() - time.time())
    return min(lifetimes) if lifetimes else None


def _remember_token(
    key: tuple[str, str | None],
    token: str,
    lifetime_s: float | None,
    *,
    _token_epoch: int | None = None,
    unreported_fetch_ms: float | None = None,
) -> None:
    ttl = (
        lifetime_s - _TOKEN_MEMO_EXPIRY_MARGIN_S
        if lifetime_s is not None
        else _TOKEN_MEMO_DEFAULT_TTL_S
    )
    with _TOKEN_MEMO_LOCK:
        if _token_epoch is not None and _token_epoch != _TOKEN_CACHE_EPOCH:
            return
        if ttl <= 0:
            # A forced refresh can replace a still-valid memo with a token that
            # is already too close to expiry to reuse. Do not leave the older
            # token behind for subsequent non-forced callers.
            _TOKEN_MEMO.pop(key, None)
            return
        _TOKEN_MEMO[key] = _MemoizedToken(
            token, None, time.monotonic() + ttl, time.time() + ttl, unreported_fetch_ms
        )


def _take_unreported_fetch_duration(
    key: tuple[str, str | None], entry: _MemoizedToken
) -> float | None:
    """Return the memo entry's unreported fetch duration once, clearing it so the
    first timed caller that reuses an untimed fetch's token reports that fetch's
    duration as the launch's cache miss and later callers report plain hits."""
    with _TOKEN_MEMO_LOCK:
        if _TOKEN_MEMO.get(key) is not entry or entry.unreported_fetch_ms is None:
            return None
        _TOKEN_MEMO[key] = replace(entry, unreported_fetch_ms=None)
        return entry.unreported_fetch_ms


def _remember_token_failure(
    key: tuple[str, str | None],
    error: str,
    *,
    reason: Literal["expired", "missing"] | None = None,
    _token_epoch: int | None = None,
) -> None:
    with _TOKEN_MEMO_LOCK:
        if _token_epoch is not None and _token_epoch != _TOKEN_CACHE_EPOCH:
            return
        _TOKEN_MEMO[key] = _MemoizedToken(
            None,
            error,
            time.monotonic() + _TOKEN_MEMO_FAILURE_TTL_S,
            time.time() + _TOKEN_MEMO_FAILURE_TTL_S,
            reason=reason,
        )


def _auth_login_supports_no_browser(cli: str) -> bool:
    """Whether this CLI's `auth login` accepts ``--no-browser``; checked once per process.

    Current CLIs (v1.17-v1.19) reject the flag outright, so running the re-auth
    just spawns a guaranteed `unknown flag` failure. Fail closed: if ``--help``
    can't be read or fails, a login with the flag would not have worked either.
    """
    with _AUTH_LOGIN_NO_BROWSER_SUPPORT_LOCK:
        supported = _AUTH_LOGIN_NO_BROWSER_SUPPORT.get(cli)
        if supported is None:
            try:
                result = _run_databricks_cli(
                    ["auth", "login", "--help"],
                    cli=cli,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                supported = result.returncode == 0 and "--no-browser" in (
                    f"{result.stdout or ''}{result.stderr or ''}"
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                _debug("auth login --help", f"exception: {type(exc).__name__}: {exc}")
                supported = False
            _AUTH_LOGIN_NO_BROWSER_SUPPORT[cli] = supported
        return supported


def _browser_login(
    workspace: str,
    profile: str | None,
    env: dict[str, str],
    fetch: Callable[[], tuple[str, float | None]],
) -> tuple[str, float | None]:
    """Serialize browser sign-in across helpers sharing the CLI's callback port."""
    started = time.monotonic()
    _BROWSER_LOGIN_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _BROWSER_LOGIN_LOCK_PATH.open("a+b") as lock_file:
        acquire_exclusive_file_lock(lock_file)
        # Another helper may have signed in while we waited.
        token, lifetime_s = fetch()
        if token:
            return token, lifetime_s
        remaining = _BROWSER_LOGIN_TIMEOUT_SECONDS - (time.monotonic() - started)
        if remaining <= 0:
            return "", None
        try:
            # Keep login output off the helper's token-only stdout.
            metrics.mark_login()
            with metrics.measure(
                metrics.DATABRICKS_LOGIN_DURATION_MS,
                workspace=workspace,
                operation=metrics.DATABRICKS_LOGIN_OPERATION,
                login_method="cli",
            ):
                result = _run_databricks_cli(
                    [
                        "auth",
                        "login",
                        "--host",
                        workspace,
                        *_profile_args(profile),
                    ],
                    runner=subprocess_cross_os.run,
                    timeout=remaining,
                    stdin=subprocess.DEVNULL,
                    stdout=sys.stderr,
                    stderr=sys.stderr,
                    env=env,
                )
                metrics.annotate(process_exit_code=result.returncode)
                if result.returncode:
                    metrics.failure(
                        metrics.DATABRICKS_LOGIN_OPERATION,
                        subprocess.CalledProcessError(result.returncode, result.args),
                        login_method="cli",
                    )
        except (OSError, subprocess.TimeoutExpired) as exc:
            _debug("auth login", f"exception: {type(exc).__name__}: {exc}")
        return fetch()


def _get_databricks_token_for_profile(
    workspace: str,
    profile: str | None,
    *,
    force_refresh: bool,
    browser_login: bool,
    allow_reauth: bool = True,
    untimed: bool = False,
) -> str:
    memo_key = _token_memo_key(workspace, profile)
    if not force_refresh:
        memoized = _memoized_token(memo_key)
        if memoized is not None:
            _debug(
                "get_databricks_token",
                f"memoized {'token' if memoized.token else 'failure'} "
                f"profile={profile or '<none>'}",
            )
            if memoized.token:
                if not untimed:
                    _annotate_fetched_token(memo_key, memoized)
                return memoized.token
            if not browser_login:
                raise DatabricksLoginRequiredError(memoized.error, reason=memoized.reason)

    # The second memo check is required after waiting for another caller's
    # fetch. The lock is per workspace/profile, so unrelated profiles proceed.
    with _token_inflight_lock(memo_key):
        if not force_refresh:
            memoized = _memoized_token(memo_key)
            if memoized is not None:
                _debug(
                    "get_databricks_token",
                    f"memoized {'token' if memoized.token else 'failure'} "
                    f"profile={profile or '<none>'}",
                )
                if memoized.token:
                    if not untimed:
                        _annotate_fetched_token(memo_key, memoized)
                    return memoized.token
                if not browser_login:
                    raise DatabricksLoginRequiredError(memoized.error, reason=memoized.reason)
        token_epoch = _token_cache_epoch()
        return _fetch_databricks_token_for_profile(
            workspace,
            profile,
            force_refresh=force_refresh,
            browser_login=browser_login,
            allow_reauth=allow_reauth,
            token_epoch=token_epoch,
            record_unreported_duration=untimed,
        )


def _annotate_fetched_token(memo_key: tuple[str, str | None], memoized: _MemoizedToken) -> None:
    """Label the caller's timed observation for a token reused from the memo. A token
    minted by an untimed caller (the launch's speculation) reports that fetch's real
    duration as the cache miss instead of this call's near-instant cache hit."""
    duration_ms = _take_unreported_fetch_duration(memo_key, memoized)
    if duration_ms is None:
        metrics.annotate(in_process_cache_hit=True)
    else:
        metrics.record_awaited_duration(
            metrics.DATABRICKS_TOKEN_FETCH_DURATION_MS, round(duration_ms)
        )


def _fetch_databricks_token_for_profile(
    workspace: str,
    profile: str | None,
    *,
    force_refresh: bool,
    browser_login: bool,
    allow_reauth: bool = True,
    token_epoch: int,
    record_unreported_duration: bool = False,
) -> str:
    memo_key = _token_memo_key(workspace, profile)
    env = build_databricks_cli_env(workspace, profile)
    cmd_args = [
        "auth",
        "token",
        "--host",
        workspace,
        *_profile_args(profile),
        "--output",
        "json",
    ]
    if force_refresh:
        cmd_args.append("--force-refresh")

    _debug(
        "get_databricks_token.env",
        "set="
        + ",".join(sorted(k for k in env if k.startswith("DATABRICKS_") or k in {"BUNDLE_PROFILE"}))
        + f" profile={profile or '<none>'}",
    )

    # Treat unknown failures as transient unless the CLI explicitly identifies
    # invalid or missing credentials.
    transient_failure = True
    reason: Literal["expired", "missing"] | None = None
    fetch_started = time.perf_counter() if record_unreported_duration else None

    def _fetch() -> tuple[str, float | None, str]:
        """Return (access_token, lifetime_s, diagnostics). token is '' on failure."""
        nonlocal transient_failure, reason
        transient_failure = True
        reason = None
        try:
            result = _run_databricks_cli(
                cmd_args,
                check=False,
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            _debug("auth token", _format_subprocess_result(result))
            if result.returncode == 0:
                payload = json.loads(result.stdout or "{}")
                if not isinstance(payload, dict):
                    return "", None, "Databricks CLI token response is not a JSON object"
                return payload.get("access_token", ""), _token_lifetime_s(payload), ""
            diagnostics = f"{result.stderr or ''}\n{result.stdout or ''}"
            if any(marker in diagnostics.lower() for marker in _TOKEN_EXPIRED_MARKERS):
                reason = "expired"
            elif any(marker in diagnostics.lower() for marker in _TOKEN_MISSING_MARKERS):
                reason = "missing"
            transient_failure = reason is None
            return "", None, diagnostics
        except (subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            _debug("auth token", f"exception: {type(exc).__name__}: {exc}")
            return "", None, str(exc)

    def _fetch_with_lock_retry() -> tuple[str, float | None]:
        """Mint a token, retrying transient token-cache lock contention.

        Concurrent `databricks auth token` calls racing on the shared cache fail
        fast with a lock error (see ``_TOKEN_CACHE_LOCK_MARKERS``). The lock is
        held only for the brief cache write, so a short jittered backoff almost
        always wins the next attempt. A non-lock failure returns '' immediately
        so the caller can fall through to the re-auth path."""
        nonlocal transient_failure
        for attempt in range(_TOKEN_FETCH_MAX_ATTEMPTS):
            token, lifetime_s, diagnostics = _fetch()
            if token:
                return token, lifetime_s
            if not any(marker in diagnostics.lower() for marker in _TOKEN_CACHE_LOCK_MARKERS):
                return "", None
            _debug("auth token", f"cache-lock contention (attempt {attempt + 1}); retrying")
            transient_failure = True
            if attempt < _TOKEN_FETCH_MAX_ATTEMPTS - 1:
                time.sleep(random.uniform(0.05, 0.1 * (2**attempt)))
        return "", None

    token, lifetime_s = _fetch_with_lock_retry()
    if not token and browser_login and not transient_failure:
        # A desktop app's helper has no terminal to finish a non-browser login.
        token, lifetime_s = _browser_login(workspace, profile, env, _fetch_with_lock_retry)
    elif not token and allow_reauth and _auth_login_supports_no_browser(databricks_cli_path()):
        # Session may have expired — attempt non-interactive re-auth and retry once.
        _debug("auth token", "empty on first fetch; attempting auth login --no-browser")
        try:
            reauth = _run_databricks_cli(
                [
                    "auth",
                    "login",
                    "--host",
                    workspace,
                    *_profile_args(profile),
                    "--no-browser",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            _debug("auth login", _format_subprocess_result(reauth))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            # A failed re-auth changed nothing, so re-fetching would fail the same way.
            if isinstance(exc, subprocess.TimeoutExpired):
                transient_failure = True
            _debug("auth login", f"exception: {type(exc).__name__}: {exc}")
        else:
            if reauth.returncode == 0:
                token, lifetime_s = _fetch_with_lock_retry()
            else:
                _debug("auth login", f"returned non-zero status {reauth.returncode}")
    elif not token:
        _debug("auth token", "empty on first fetch; CLI has no `auth login --no-browser`")

    if not token:
        if transient_failure:
            raise RuntimeError(
                f"Databricks CLI returned no access token for {workspace}. "
                "Retry the request and check network connectivity or Databricks CLI diagnostics."
            )
        profile_name = profile or find_profile_name_for_host(workspace)
        args = ["databricks", "auth", "login", "--host", workspace, *_profile_args(profile_name)]
        error = cli_login_required_message(
            workspace, subprocess_cross_os.shell_command(args), reason
        )
        # A skipped or forced re-auth must not memoize the failure.
        if not force_refresh and allow_reauth:
            _remember_token_failure(memo_key, error, reason=reason, _token_epoch=token_epoch)
        raise DatabricksLoginRequiredError(error, reason=reason)
    _remember_token(
        memo_key,
        token,
        lifetime_s,
        _token_epoch=token_epoch,
        unreported_fetch_ms=(
            (time.perf_counter() - fetch_started) * 1000 if fetch_started is not None else None
        ),
    )
    return token


def fetch_databricks_token_untimed(
    workspace: str,
    profile: str | None = None,
) -> str:
    """The undecorated token fetch: the same implementation
    :func:`get_databricks_token` times and reports, for callers that must stay out of the
    token-fetch metrics (a failed best-effort fetch is reported by its own handler, not as
    a hard failure here). It never re-auths or opens a browser, and a credential failure
    raises :class:`DatabricksLoginRequiredError`."""
    return _fetch_databricks_token(
        workspace,
        profile,
        force_refresh=False,
        browser_login=False,
        allow_reauth=False,
        untimed=True,
    )


@metrics.timed(
    metrics.DATABRICKS_TOKEN_FETCH_DURATION_MS,
    token_source="cli",
    in_process_cache_hit=False,
    continued_with_fallback=True,
)
def fetch_databricks_token_without_reauth(
    workspace: str,
    profile: str | None = None,
) -> str:
    """The best-effort token fetch: it never re-auths or opens a browser, and a credential
    failure raises :class:`DatabricksLoginRequiredError` as a recovered error."""
    return _fetch_databricks_token(
        workspace,
        profile,
        force_refresh=False,
        browser_login=False,
        allow_reauth=False,
        untimed=False,
    )


def _fetch_databricks_token(
    workspace: str,
    profile: str | None,
    *,
    force_refresh: bool,
    browser_login: bool,
    allow_reauth: bool,
    untimed: bool,
) -> str:
    # ``DATABRICKS_BEARER`` is the CI escape hatch: when set, skip the
    # `databricks auth token` subprocess entirely and return the pre-fetched
    # bearer directly. Used by the e2e job, where the protected runner has
    # no `databricks auth login` cache and `databricks auth token` only knows
    # how to read user-OAuth caches (not M2M client_credentials). Mirrors the
    # same short-circuit baked into ``build_auth_shell_command``.
    bearer = os.environ.get("DATABRICKS_BEARER", "").strip()
    if bearer:
        metrics.annotate(token_source="environment")
        metrics.bind(workspace, bearer)
        _debug("get_databricks_token", "using DATABRICKS_BEARER env var")
        return bearer

    # ``DATABRICKS_BEARER_COMMAND`` is the same escape hatch in command form,
    # for callers whose bearer expires and has to be re-minted (an external
    # credential broker, a sidecar). A static env var cannot be rewritten in a
    # running process, so the command is re-run on every fetch instead.
    command = os.environ.get("DATABRICKS_BEARER_COMMAND", "").strip()
    if command:
        metrics.annotate(token_source="command")
        token = _bearer_from_command(command)
        metrics.bind(workspace, token)
        return token

    _log_auth_diagnostics()
    # See has_valid_databricks_auth: resolve the profile from the host when
    # the caller didn't supply one, so duplicate-host cfgs don't break us.
    profile = profile or find_profile_name_for_host(workspace)
    token = _get_databricks_token_for_profile(
        workspace,
        profile,
        force_refresh=force_refresh,
        browser_login=browser_login,
        allow_reauth=allow_reauth,
        untimed=untimed,
    )

    metrics.bind(workspace, token)
    return token


@metrics.timed(
    metrics.DATABRICKS_TOKEN_FETCH_DURATION_MS, token_source="cli", in_process_cache_hit=False
)
def get_databricks_token(
    workspace: str,
    profile: str | None = None,
    *,
    force_refresh: bool = False,
    browser_login: bool = False,
) -> str:
    """Fetch the workspace's Databricks token, timing and reporting the fetch.

    Best-effort callers that handle their own failures call
    :func:`fetch_databricks_token_untimed` instead, so a recovered speculation is not
    counted as a hard token-fetch failure and reports no duration observation of its
    own; the timed caller that reuses its token reports the fetch's duration as the
    launch's cache miss. Only the untimed path and
    :func:`fetch_databricks_token_without_reauth` skip the non-interactive re-auth."""
    return _fetch_databricks_token(
        workspace,
        profile,
        force_refresh=force_refresh,
        browser_login=browser_login,
        allow_reauth=True,
        untimed=False,
    )


def _extract_apps_payload(payload: object) -> list[dict]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        payload_dict = cast(dict[str, object], payload)
        raw_apps = payload_dict.get("apps") or []
        if isinstance(raw_apps, list):
            return [item for item in raw_apps if isinstance(item, dict)]
    raise RuntimeError("Databricks apps listing returned invalid JSON.")


class PermissionDeniedError(RuntimeError):
    """A workspace API returned an authorization failure (HTTP 403 / permission denied).

    Callers use this only to skip V2 MCP discovery gracefully instead of aborting setup (see the
    discovery wrappers in :mod:`ucode.mcp`), while other errors still surface.

    It deliberately does NOT try to distinguish a consumer-only identity (no `workspace-access`
    entitlement) from a workspace user missing a grant on a specific resource: no service exposes
    a signal that reliably tells them apart. The `workspace-access` entitlement is enforced with a
    named 403 only on guarded Unity Gateway / Model Serving *inference* and model-listing paths (which
    ucode already exercises at model setup, so a consumer is gated there) — NOT on the Apps / UC /
    Vector Search listing calls the MCP flow uses, which return an empty list or a generic ACL
    denial for a consumer."""


def cli_login_required_message(
    workspace: str, command: str, reason: Literal["expired", "missing"] | None = None
) -> str:
    if reason == "expired":
        prefix = f"Databricks login expired or invalid for {workspace}. Re-authenticate with:"
    else:
        prefix = f"No cached Databricks login for {workspace}. Sign in with:"
    return f"{prefix}\n  {command}"


class DatabricksLoginRequiredError(RuntimeError):
    """The Databricks CLI has no usable cached credentials for the workspace, so
    `databricks auth login` fixes it. The token fetch raises this instead of a plain
    RuntimeError when the CLI itself identified the credential failure, so best-effort
    callers can treat it as an expected miss rather than a hard failure."""

    def __init__(self, *args: object, reason: Literal["expired", "missing"] | None = None) -> None:
        super().__init__(*args)
        self.reason = reason


class AuthTokenError(RuntimeError):
    """The workspace rejected the access token *itself* — expired or invalid — as
    opposed to a valid identity missing a grant (:class:`PermissionDeniedError`).

    A ``--use-pat`` profile is never validated locally (the static PAT is exported
    as ``DATABRICKS_BEARER`` and returned unchecked), so a stale PAT only surfaces
    on the first real API call. Discovery callers let this propagate as a hard,
    actionable error instead of skipping the source, so an expired/invalid token
    is reported rather than looking like an empty workspace (AIGTWY-4843)."""


def raise_for_invalid_access_token(workspace: str, reason: str | None) -> None:
    """Raise a concise auth error for a rejected token; ignore other failures."""
    if reason and looks_like_definitive_auth_failure(reason):
        raise AuthTokenError("Your access token is expired or invalid.")


def _looks_like_cli_permission_error(stderr: str | None) -> bool:
    """Whether a Databricks CLI stderr indicates an authorization failure.

    The CLI exit code is generic, so we match on the stable markers the CLI/API emit
    for a denied workspace call rather than the status alone."""
    if not stderr:
        return False
    lowered = stderr.lower()
    if "permission" in lowered and ("denied" in lowered or "insufficient" in lowered):
        return True
    return "403" in lowered or "not authorized" in lowered or "unauthorized" in lowered


def _list_databricks_apps_over_http(workspace: str, profile: str | None) -> list[dict]:
    """List apps with ug's own requests, which carry the workspace selection.

    The CLI would select the workspace from its profile, which may be another workspace's profile
    on the same host.
    """
    token = get_databricks_token(workspace, profile)
    apps: list[dict] = []
    page_token: str | None = None
    while True:
        params = {"page_size": "1000", **({"page_token": page_token} if page_token else {})}
        payload, reason = _http_get_json(
            f"{workspace.rstrip('/')}/api/2.0/apps?{urlencode(params)}", token, timeout=30
        )
        if payload is None:
            if reason and ("HTTP 403" in reason or "permission" in reason.lower()):
                raise PermissionDeniedError("Not authorized to list Databricks apps.")
            raise RuntimeError(f"Failed to list Databricks apps ({reason}).")
        apps.extend(_extract_apps_payload(payload))
        next_token = payload.get("next_page_token") if isinstance(payload, dict) else None
        if not isinstance(next_token, str) or not next_token:
            return apps
        page_token = next_token


def list_databricks_apps(workspace: str, profile: str | None = None) -> list[dict]:
    if workspace_headers(workspace):
        return _list_databricks_apps_over_http(workspace, profile)
    env = build_databricks_cli_env(workspace)
    try:
        result = _run_databricks_cli(
            [
                "apps",
                "list",
                *_profile_args(profile),
                "--limit",
                "1000",
                "--output",
                "json",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        return _extract_apps_payload(json.loads(result.stdout or "[]"))
    except subprocess.CalledProcessError as exc:
        # A 403 here means the caller isn't authorized to list apps (a consumer-only identity, or
        # a workspace user without apps permission); raise PermissionDeniedError so callers can skip
        # discovery gracefully (AIGTWY-4471). Other CLI failures stay hard errors.
        if _looks_like_cli_permission_error(exc.stderr):
            raise PermissionDeniedError("Not authorized to list Databricks apps.") from exc
        raise RuntimeError("Failed to list Databricks apps via `databricks apps list`.") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Timed out while listing Databricks apps.") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError("Databricks apps listing returned invalid JSON.") from exc


def ug_binary() -> str:
    """Resolve the absolute path to the canonical `ug` executable.

    Agents persist the auth command into config files and re-run it on every
    token refresh, possibly from launchers without a full PATH (desktop GUIs).
    An absolute path keeps the helper working regardless of PATH. Falls back to
    the running launcher, then the bare name, when `ug` isn't on PATH."""
    return shutil.which("ug") or running_launcher() or "ug"


def running_launcher() -> str | None:
    """The absolute path of the `ug` (or `ucode`) launcher this process was started from."""
    launcher = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if launcher is None or launcher.stem.lower() not in ("ug", "ucode"):
        return None
    for candidate in (launcher, launcher.with_name(f"{launcher.name}.exe")):
        if candidate.is_file():
            return str(candidate.absolute())
    return None


def windows_ug_exe(ug: str, launcher: str | None) -> str | None:
    """``ug`` if it's an `.exe`, else ``launcher`` (the running `ug.exe`) if that is one: Node
    can't start a `.cmd`, `.bat` or bare name without a shell."""
    for candidate in (ug, launcher):
        if candidate and candidate.lower().endswith(".exe"):
            return candidate
    return None


def build_auth_token_argv(
    workspace: str, profile: str | None = None, *, use_pat: bool = False
) -> list[str]:
    """Argv for the cross-platform token helper: `ug auth-token ...`.

    Unlike the previous POSIX `databricks ... | jq` pipeline, this is a single
    executable with plain arguments — no `sh`, no `jq`, no shell quoting — so it
    runs identically on macOS, Linux, and Windows (issue #116). The DATABRICKS_BEARER
    short-circuit, its DATABRICKS_BEARER_COMMAND counterpart, and the PAT path all
    live inside `auth-token` itself."""
    argv = [ug_binary(), "auth-token", "--host", workspace.rstrip("/")]
    if profile:
        argv += ["--profile", profile]
    if use_pat:
        argv.append("--use-pat")
    return argv


def is_mcp_proxy_argv(command: object) -> bool:
    """Whether ``command`` is one ``build_mcp_proxy_argv`` made, not the public `mcp-proxy` tool."""
    return (
        isinstance(command, list)
        and command[1:2] == ["mcp-proxy"]
        and "--url" in command
        and "--host" in command
    )


def build_mcp_proxy_argv(
    url: str, workspace: str, profile: str | None = None, *, use_pat: bool = False
) -> list[str]:
    """Argv for the stdio MCP bridge: `ug mcp-proxy --url ... --host ...`.

    Every coding agent registers this single command as a local stdio MCP
    server instead of a per-client HTTP endpoint with a bearer header. The proxy
    connects a small stdio relay to the shared local backend, which forwards to
    ``url`` and mints a fresh OAuth token on each upstream request,
    so tokens never expire mid-session — the client only ever spawns a process,
    which keeps registration uniform across CLIs that disagree on HTTP-auth
    syntax. Like `build_auth_token_argv`, this resolves the absolute `ug`
    path and passes plain arguments (no shell), so it runs identically on every
    platform."""
    argv = [ug_binary(), "mcp-proxy", "--url", url, "--host", workspace.rstrip("/")]
    argv += workspace_id_args(workspace)
    if profile:
        argv += ["--profile", profile]
    if use_pat:
        argv.append("--use-pat")
    return argv


def build_auth_shell_command(
    workspace: str, profile: str | None = None, *, use_pat: bool = False
) -> str:
    """Single-line, shell-quoted form of :func:`build_auth_token_argv`.

    Used where a tool wants the helper as one command *string* (Claude Code's
    `apiKeyHelper`). On every platform this resolves to the `ug auth-token`
    executable rather than a POSIX shell pipeline, so no `sh`/`jq` is required."""
    return subprocess_cross_os.shell_command(
        build_auth_token_argv(workspace, profile, use_pat=use_pat)
    )


def build_otel_headers_argv(
    workspace: str, profile: str | None = None, *, use_pat: bool = False
) -> list[str]:
    """Argv for Claude Code's refreshing OTLP headers helper."""
    argv = [ug_binary(), "otel-headers", "--host", workspace.rstrip("/")]
    argv += workspace_id_args(workspace)
    if profile:
        argv += ["--profile", profile]
    if use_pat:
        argv.append("--use-pat")
    return argv


def build_otel_headers_shell_command(
    workspace: str, profile: str | None = None, *, use_pat: bool = False
) -> str:
    """Shell-quoted form of :func:`build_otel_headers_argv`."""
    return subprocess_cross_os.shell_command(
        build_otel_headers_argv(workspace, profile, use_pat=use_pat)
    )


# A model-service's `name` is `model-services/system.ai.<model-name>`; the
# part after the prefix is exactly the model string agents send (no
# `databricks-` infix — that only appears on the inner destination name).
_MODEL_SERVICE_NAME_PREFIX = "model-services/"
# The listing can return services from EVERY schema (e.g. `main.user.foo`,
# `temp.*`, internal DLT schemas). We only want the Databricks-managed
# foundation models under `system.ai`.
_MODEL_SERVICE_REQUIRED_PREFIX = "system.ai."
# Scope the listing to the `system.ai` schema via the `parent` query param
# (`schemas/{catalog}.{schema}`). Without it the endpoint walks the ENTIRE
# metastore — hundreds of unrelated services across dozens of ~2s pages, then
# discards all but `system.ai.*` client-side (a ~50s walk on a busy workspace).
# Parent-scoped, the same set comes back in a single page (~1s).
_MODEL_SERVICE_PARENT_SCHEMA = "schemas/system.ai"
# Without it the listing returns every service the caller can read, including ones they can't
# invoke, and a default picked from those fails every request with 403.
_INVOKE_MODEL_SERVICE_FILTER = 'can_perform("InvokeModelService")'
# Gateway-scoped tokens can use this when UC refuses them; older deployments may list models the
# caller cannot invoke, so the fallback warns that an invocation can return 403.
_GATEWAY_MODELS_PATH = "/ai-gateway/v1/models"
# Match the probe's UC budget because it may wait on discovery's gateway request.
_GATEWAY_MODELS_TIMEOUT = 10
_GATEWAY_MODELS_MAX_RETRIES = 2
# A provider service's listing only refines its declared APIs, so a slow gateway gets one short try
# rather than holding up the picker or the launch.
_GATEWAY_PROVIDER_LISTING_TIMEOUT = 5
# Recorded with `continued_with_fallback` when the gateway listing replaces a refused UC listing.
# It categorizes as `operation_failed`, not the UC failure's `http_403`, so it isn't de-duplicated
# into that failure.
_GATEWAY_MODEL_LISTING_FALLBACK = "model_services_forbidden_gateway_listing_used"

# Supported OSS chat families, matched by name substring. Add an entry to
# support a new family.
_OSS_MODEL_FAMILIES = ("kimi-", "glm-", "deepseek-")

# Image-generation and embedding models can share a chat family's name (`gemini-3-pro-image`,
# `gemini-embedding-001`), so family bucketing alone lets them in. They can't drive an agent's
# tool-calling session. Matched by name, like the families: advertised API types are advisory.
_NON_AGENT_MODEL_MARKERS = ("-image", "nano-banana", "embedding")


def is_agent_model(model_id: str) -> bool:
    """False for models discovery must not offer to a coding agent: image generation, embeddings."""
    name = model_id.rsplit(".", 1)[-1].lower()
    return not any(marker in name for marker in _NON_AGENT_MODEL_MARKERS)


# Claude model families ucode buckets, newest tier first. Each maps to a
# Claude Code family alias (ANTHROPIC_DEFAULT_<FAMILY>_MODEL). Add an entry to
# support a new family in both discovery paths (`claude-<family>-*` via the
# model-services listing and either `databricks-claude-<family>-*` or
# `system.ai.claude-<family>-*` via the Unity Gateway).
ANTHROPIC_FAMILIES = ("fable", "opus", "sonnet", "haiku")


def classify_model_family(model_id: str) -> str | None:
    """Bucket a model FQN into the family ucode keys its state by, or None if unrecognized.

    Mirrors how discovery buckets a model-services listing (see `discover_model_services`), so a
    model named in a managed config lands in the same bucket it would have from discovery. Returns
    one of ``ANTHROPIC_FAMILIES``, ``"codex"``, ``"gemini"``, or ``"oss"``. Matching is by name
    substring because neither the listing nor the config records a model's API dialect.
    """
    for family in ANTHROPIC_FAMILIES:
        if f"claude-{family}-" in model_id:
            return family
    if "gpt-" in model_id:
        return "codex"
    if "gemini-" in model_id:
        return "gemini"
    if any(oss in model_id for oss in _OSS_MODEL_FAMILIES):
        return "oss"
    return None


def _newest_claude_model_per_family(model_ids: list[str]) -> dict[str, str]:
    """Each Claude family's newest id from a listing, as both discovery paths pick it."""
    newest: dict[str, str] = {}
    for family in ANTHROPIC_FAMILIES:
        candidates = sorted(
            [m for m in model_ids if f"claude-{family}-" in m],
            reverse=True,
        )
        if candidates:
            newest[family] = candidates[0]
    return newest


# Per-family token limits (context window + max output tokens). These are a
# property of the model + its `/ai-gateway/mlflow/v1` route (the gateway rejects
# requests whose output exceeds the cap), not of any one agent — so every agent
# that serves OSS models reads this single table and translates it into its own
# config dialect. Both fields are provided because agents like OpenCode require
# context and output together. Keyed by family substring; add an entry to bound
# a new model.
_MODEL_TOKEN_LIMITS: dict[str, dict[str, int]] = {
    # GLM-4.6: 200k context, but the gateway caps output well below the model's
    # native 128k — pin 25k so requests aren't rejected.
    "glm": {"context": 200_000, "output": 25_000},
    # Limits from Databricks' supported-models page; the gateway rejects a larger output.
    "qwen35-122b": {"context": 256_000, "output": 25_000},
}


def model_token_limits(model_id: str) -> dict[str, int] | None:
    """Return ``{"context": ..., "output": ...}`` limits for ``model_id``, or None.

    Matches by family substring (e.g. any ``*glm*`` id). None means the model
    has no known limits and the agent should not pin any."""
    for family, limits in _MODEL_TOKEN_LIMITS.items():
        if family in model_id:
            return dict(limits)
    return None


@dataclass(frozen=True)
class ModelServiceEntry:
    """One Unity Catalog model service and the API types it advertises.

    ``api_types`` is advisory: the gateway serves some models on routes they don't list, so callers
    use it to exclude non-chat models. It picks a route only for a model of no known family that the
    user named (Pi). ``tool_calling`` and ``image_input`` are whether the listing says the model
    can call tools and take images, or None when it doesn't say."""

    id: str
    api_types: tuple[str, ...] = ()
    tool_calling: bool | None = None
    image_input: bool | None = None


def _model_service_api_types(service: dict, field: str = "supported_api_types") -> tuple[str, ...]:
    api_types = service.get(field)
    if not isinstance(api_types, list):
        return ()
    return tuple(t for t in api_types if isinstance(t, str))


def _model_service_capability(service: dict, name: str) -> bool | None:
    capabilities = service.get("capabilities")
    value = capabilities.get(name) if isinstance(capabilities, dict) else None
    return value if isinstance(value, bool) else None


def _model_service_tool_calling(service: dict) -> bool | None:
    return _model_service_capability(service, "function_calling")


def _model_service_id(service: dict, *, parent_schema: str | None = None) -> str | None:
    """Extract a model-service id in ``parent_schema`` (``system.ai`` by default).

    Returns None for services in any other schema."""
    name = service.get("name")
    if not isinstance(name, str):
        return None
    name = name.strip()
    if name.startswith(_MODEL_SERVICE_NAME_PREFIX):
        name = name[len(_MODEL_SERVICE_NAME_PREFIX) :]
    prefix = f"{parent_schema}." if parent_schema is not None else _MODEL_SERVICE_REQUIRED_PREFIX
    if not name.startswith(prefix):
        return None
    return name or None


# The model-services metastore listing REQUIRES a bounded `page_size`:
# unparameterized or large-page requests (verified against
# eng-ml-agent-platform.staging 2026-06-14) return `HTTP 499` with an empty
# body, while pages of 10–100 come back reliably. A page can still 499
# intermittently under load, so each gets a few retries before we give up.
_MODEL_SERVICES_PAGE_SIZE = 100
_MODEL_SERVICES_PAGE_RETRIES = 4

# Substrings that mark a failure reason (`HTTP <code> <phrase>: <body>`) as a 404 / NOT_FOUND:
# the HTTP status line and the Databricks `error_code` carried in the response body.
_NOT_FOUND_REASON_MARKERS = ("http 404", "not_found")


def _is_rejected_filter(reason: str | None) -> bool:
    """True when a model-services request failed because the server rejected its `filter`."""
    lowered = (reason or "").lower()
    # Other bad parameters (e.g. a custom `parent_schema`) also fail with INVALID_PARAMETER_VALUE;
    # only the filter rejection ("Unsupported filter. ...") justifies retrying unfiltered.
    return (
        lowered.startswith("http 400")
        and "invalid_parameter_value" in lowered
        and "unsupported filter" in lowered
    )


def _is_forbidden_reason(reason: str | None) -> bool:
    """True when a model-services request was refused with HTTP 403: the token's grants or scopes
    lack access, which a retry can't change."""
    return (reason or "").startswith("HTTP 403")


@metrics.http_result
def _get_model_services_page(
    url: str, token: str, *, retries: int = _MODEL_SERVICES_PAGE_RETRIES
) -> tuple[dict | list | None, str | None]:
    """GET one model-services page, retrying on failure.

    The endpoint intermittently 499/504s under load; a retry usually succeeds. A 403 is not
    retried. Returns the same (payload, reason) shape as ``_http_get_json`` — the last
    attempt's result when all retries are exhausted."""
    payload: dict | list | None = None
    reason: str | None = None
    for attempt in range(retries):
        if attempt:
            metrics.record(
                metrics.HTTP_RETRY_COUNT, 1, api_operation="model_services_list", http_method="GET"
            )
        with metrics.http_attempt(attempt + 1):
            payload, reason = _http_get_json(url, token, timeout=30)
        if payload is not None:
            return payload, None
        _debug("model-services page", f"attempt {attempt + 1}/{retries} failed: {reason}")
        if _is_rejected_filter(reason) or _is_forbidden_reason(reason):
            break
    return payload, reason


# UC results are credential-specific and can be shared by discovery callers in this process.
_MODEL_SERVICES_CACHE: dict[tuple[str, str], list[ModelServiceEntry]] = {}

# Same idea for the Model Provider Service listing (a different endpoint). It is workspace-wide and
# filtered per agent afterwards, so `ucode setup` would otherwise re-list it once per MPS-capable
# agent. Keyed by ``(workspace, parent)`` — a schema-scoped listing is a different result set than
# the metastore-wide one, so they must not share an entry.
_MODEL_PROVIDER_SERVICES_CACHE: dict[tuple[str, str], list[dict]] = {}


@dataclass
class _GatewayModelListingFlight:
    done: threading.Event = field(default_factory=threading.Event)
    entries: list[ModelServiceEntry] = field(default_factory=list)
    reason: str | None = "Unity Gateway model listing failed"


# The probe and discovery share a token-specific request when both fall back to the gateway.
_GATEWAY_MODEL_LISTING_CACHE: dict[tuple[str, str], list[ModelServiceEntry]] = {}
_GATEWAY_MODEL_LISTING_LOCK = threading.Lock()
_GATEWAY_MODEL_LISTING_IN_FLIGHT: dict[tuple[str, str], _GatewayModelListingFlight] = {}
# Credentials already warned that models came from the gateway listing. Discovery and the
# configure probe can each take the fallback, in either order, and the user should hear it once.
_GATEWAY_LISTING_WARNED: set[tuple[str, str]] = set()
# A launch resolves its provider service more than once; failures are kept too, so a down gateway
# costs one timeout per service.
_GATEWAY_PROVIDER_API_TYPES_CACHE: dict[
    tuple[str, str, str], tuple[dict[str, tuple[str, ...]], str | None]
] = {}


def cached_model_service_entries(workspace: str, token: str) -> list[ModelServiceEntry] | None:
    """Return this credential's cached UC or gateway model listing without a request."""
    key = (workspace, token)
    cached = _MODEL_SERVICES_CACHE.get(key)
    if cached is not None:
        return list(cached)
    with _GATEWAY_MODEL_LISTING_LOCK:
        cached = _GATEWAY_MODEL_LISTING_CACHE.get(key)
        return list(cached) if cached is not None else None


def clear_model_services_cache() -> None:
    """Forget cached model-service listings (used by tests, and after a workspace switch)."""
    _MODEL_SERVICES_CACHE.clear()
    _MODEL_PROVIDER_SERVICES_CACHE.clear()
    _MESSAGES_TRANSLATED_MODELS_CACHE.clear()
    with _GATEWAY_MODEL_LISTING_LOCK:
        _GATEWAY_MODEL_LISTING_CACHE.clear()
        _GATEWAY_LISTING_WARNED.clear()
    _GATEWAY_PROVIDER_API_TYPES_CACHE.clear()
    _RELAY_BACKED_MODEL_SERVICES_CACHE.clear()
    _RELAY_LOOKUP_FAILED_AT.clear()
    _CODEX_RELAY_LOOKUP_CACHE.clear()


def has_cached_model_provider_services(workspace: str, parent: str | None = None) -> bool:
    """True when :func:`list_model_provider_services` will answer from cache.

    Lets a caller skip a progress spinner it doesn't need: the cold listing takes over a second, so
    it deserves one, but repeating it per agent on an instant cache hit is just noise. Takes
    ``parent`` for the same reason the cache is keyed on it — a scoped listing is a separate entry.
    """
    return (workspace, parent or "") in _MODEL_PROVIDER_SERVICES_CACHE


def list_model_services(
    workspace: str,
    token: str,
    *,
    page_size: int = _MODEL_SERVICES_PAGE_SIZE,
    max_pages: int = 100,
    use_cache: bool = True,
) -> tuple[list[str], str | None]:
    """List all `system.ai.*` model ids via the UC model-services API (see
    :func:`list_model_service_entries`)."""
    entries, reason = list_model_service_entries(
        workspace, token, page_size=page_size, max_pages=max_pages, use_cache=use_cache
    )
    return [entry.id for entry in entries], reason


def list_model_service_entries(
    workspace: str,
    token: str,
    *,
    parent_schema: str | None = None,
    view: str | None = None,
    page_size: int = _MODEL_SERVICES_PAGE_SIZE,
    max_pages: int = 100,
    use_cache: bool = True,
    gateway_fallback: bool = True,
) -> tuple[list[ModelServiceEntry], str | None]:
    """List model services in ``parent_schema`` (``system.ai`` by default) via the UC API.

    Pages through ``/api/2.1/unity-catalog/model-services`` scoped to the
    requested schema (``parent=schemas/<catalog>.<schema>``) with a bounded
    ``page_size`` (the endpoint 499s without one) and returns the de-duplicated
    entries sorted by id. Returns (entries, reason); reason is None on success,
    otherwise it describes why the list is empty (HTTP/network error or no
    services). Scoping matters: the unscoped metastore listing walks every schema
    across dozens of ~2s pages (~50s on a busy workspace) only to keep the same
    requested schema's subset.

    When UC refuses the default-schema listing with HTTP 403 (for example, a token without the
    ``unity-catalog`` scope), the entries come from :func:`list_gateway_model_entries` instead;
    if that also fails, the UC reason is returned. ``gateway_fallback=False`` skips that fallback
    and its warning, for a caller that only wants what the UC listing says.

    ``view`` is the listing's ``view`` parameter. Only ``FULL`` reports the capabilities of a
    schema's own services, and it costs the server reads per row, so the default sends none.

    Successful default-schema results are memoized per workspace and credential for the life of the
    process. Pass ``use_cache=False`` to force a fresh walk. Other schemas and views bypass the
    cache.
    """
    parent = (
        f"schemas/{parent_schema}" if parent_schema is not None else _MODEL_SERVICE_PARENT_SCHEMA
    )
    use_cache = use_cache and parent == _MODEL_SERVICE_PARENT_SCHEMA and view is None
    if use_cache:
        cached = _MODEL_SERVICES_CACHE.get((workspace, token))
        if cached is not None:
            return list(cached), None

    origin = workspace_origin(workspace)
    entries: dict[str, ModelServiceEntry] = {}
    page_token: str | None = None
    seen_tokens: set[str] = set()
    last_reason: str | None = None
    # A first-page refusal the gateway listing may work around is reported once that fallback's
    # outcome is known, so the report says whether the listing recovered.
    deferred_failure_url: str | None = None
    service_filter: str | None = _INVOKE_MODEL_SERVICE_FILTER

    def get_page(url: str) -> tuple[dict | list | None, str | None]:
        nonlocal deferred_failure_url
        if page_token is not None or parent != _MODEL_SERVICE_PARENT_SCHEMA or not gateway_fallback:
            return _get_model_services_page(url, token)
        with metrics.http_failure_reported_by_caller():
            payload, reason = _get_model_services_page(url, token)
        deferred_failure_url = None
        if payload is None:
            if _gateway_listing_may_work_around(reason):
                deferred_failure_url = url
            else:
                metrics.failure(
                    metrics.api_operation(url),
                    reason or "unknown error",
                    continued_with_fallback=metrics.continuing_with_fallback(),
                )
        return payload, reason

    for _ in range(max_pages):
        params: dict[str, str] = {
            "parent": parent,
            "page_size": str(page_size),
        }
        if view:
            params["view"] = view
        if service_filter:
            params["filter"] = service_filter
        if page_token:
            params["page_token"] = page_token
        url = f"{origin}/api/2.1/unity-catalog/model-services?{urlencode(params)}"
        payload, reason = get_page(url)
        if (
            payload is None
            and service_filter
            and page_token is None
            and _is_rejected_filter(reason)
        ):
            # Deployments from before the `InvokeModelService` operation name reject this filter.
            # Listing unfiltered keeps setup working (the gateway still checks EXECUTE on each
            # request) but brings back defaults the caller may not invoke, so it is reported.
            _debug("model-services", f"invoke filter rejected; listing unfiltered: {reason}")
            metrics.failure(
                metrics.MODEL_SERVICE_DISCOVERY_OPERATION,
                "model_services_invoke_filter_rejected",
                continued_with_fallback=True,
            )
            del params["filter"]
            service_filter = None
            url = f"{origin}/api/2.1/unity-catalog/model-services?{urlencode(params)}"
            payload, reason = get_page(url)
        if payload is None:
            # Surface the failure only if we have nothing yet; a mid-pagination
            # blip still returns whatever we collected.
            last_reason = reason
            break
        data = cast(dict, payload) if isinstance(payload, dict) else {}
        for service in data.get("model_services", []):
            if isinstance(service, dict):
                model_id = _model_service_id(service, parent_schema=parent_schema)
                if model_id and model_id not in entries:
                    entries[model_id] = ModelServiceEntry(
                        model_id,
                        _model_service_api_types(service),
                        _model_service_tool_calling(service),
                        _model_service_capability(service, "image_input"),
                    )
        page_token = data.get("next_page_token") or None
        if not page_token:
            last_reason = None
            break
        if page_token in seen_tokens:
            break
        seen_tokens.add(page_token)

    listed = [entries[model_id] for model_id in sorted(entries)]
    listed_by_gateway = False
    if (
        not listed
        and gateway_fallback
        and parent == _MODEL_SERVICE_PARENT_SCHEMA
        and _gateway_listing_may_work_around(last_reason)
    ):
        listed, gateway_reason = list_gateway_model_entries(workspace, token, use_cache=use_cache)
        listed_by_gateway = bool(listed)
        if deferred_failure_url is not None:
            metrics.failure(
                metrics.api_operation(deferred_failure_url),
                last_reason or "unknown error",
                continued_with_fallback=bool(listed) or metrics.continuing_with_fallback(),
            )
        if listed:
            metrics.failure(
                metrics.MODEL_SERVICE_DISCOVERY_OPERATION,
                _GATEWAY_MODEL_LISTING_FALLBACK,
                continued_with_fallback=True,
            )
            _warn_gateway_listing_used(workspace, token)
        else:
            _debug("gateway models", f"fallback listing failed: {gateway_reason}")
    if listed:
        if use_cache and not listed_by_gateway:
            _MODEL_SERVICES_CACHE[(workspace, token)] = list(listed)
        return listed, None
    return [], last_reason or "model-services listing returned no models"


def list_gateway_model_entries(
    workspace: str, token: str, *, use_cache: bool = True
) -> tuple[list[ModelServiceEntry], str | None]:
    """List the caller's ``system.ai`` model services through Unity Gateway's model listing.

    Returns the same (entries, reason) shape as :func:`list_model_service_entries`. The gateway
    answers in a single unpaginated response. It fills ``api_types`` from its own model
    registry, so they can differ from UC's ``supported_api_types``, and a model missing from that
    registry has none. Successful results are memoized per workspace and token for the life of the
    process; pass ``use_cache=False`` to skip the memo and send a request, whose result refreshes
    it. A caller arriving while a request for the same key is in flight gets that request's result
    instead, even with ``use_cache=False``: that request started after the caller's decision to
    refresh, so its answer is as fresh as a second one would be.
    """
    key = (workspace, token)
    with _GATEWAY_MODEL_LISTING_LOCK:
        in_flight = _GATEWAY_MODEL_LISTING_IN_FLIGHT.get(key)
        if in_flight is None:
            cached = _GATEWAY_MODEL_LISTING_CACHE.get(key)
            if cached is not None and use_cache:
                return list(cached), None
            flight = _GATEWAY_MODEL_LISTING_IN_FLIGHT[key] = _GatewayModelListingFlight()
        else:
            flight = in_flight
    if in_flight is not None:
        flight.done.wait()
        return list(flight.entries), flight.reason
    try:
        # Keep gateway failures and status labels from obscuring the caller's UC failure report.
        with metrics.without_measurement(), metrics.http_failure_reported_by_caller():
            flight.entries, flight.reason = _fetch_gateway_model_entries(workspace, token)
    finally:
        with _GATEWAY_MODEL_LISTING_LOCK:
            if flight.entries:
                _GATEWAY_MODEL_LISTING_CACHE[key] = list(flight.entries)
            del _GATEWAY_MODEL_LISTING_IN_FLIGHT[key]
        flight.done.set()
    return list(flight.entries), flight.reason


def _warn_gateway_listing_used(workspace: str, token: str) -> None:
    key = (workspace, token)
    with _GATEWAY_MODEL_LISTING_LOCK:
        if key in _GATEWAY_LISTING_WARNED:
            return
        _GATEWAY_LISTING_WARNED.add(key)
    print_warning(
        "Unity Catalog refused the model-services listing (HTTP 403), so models were "
        "listed through Unity Gateway. Skills, MCP services, and custom model services "
        "call Unity Catalog and may not work. Older gateway deployments can list models you "
        "can't invoke; if a model returns HTTP 403, choose another."
    )


def _gateway_listing_may_work_around(reason: str | None) -> bool:
    """True for a UC 403 the gateway listing can work around: a refusal, not a rejected token."""
    reason = reason or ""
    return _looks_like_permission_failure(reason) and not looks_like_definitive_auth_failure(reason)


def _listed_by_gateway_after_refusal(workspace: str, token: str, reason: str | None) -> bool:
    """True when ``reason`` is such a refusal and the gateway listing returns models."""
    if not _gateway_listing_may_work_around(reason):
        return False
    entries, gateway_reason = list_gateway_model_entries(workspace, token)
    if not entries:
        _debug("gateway models", f"fallback probe failed: {gateway_reason}")
    return bool(entries)


def _fetch_gateway_model_entries(
    workspace: str, token: str
) -> tuple[list[ModelServiceEntry], str | None]:
    payload, reason = _http_get_json(
        f"{workspace_origin(workspace)}{_GATEWAY_MODELS_PATH}",
        token,
        timeout=_GATEWAY_MODELS_TIMEOUT,
        max_retries=_GATEWAY_MODELS_MAX_RETRIES,
    )
    if payload is None:
        return [], reason or "unknown error"
    data = payload.get("data") if isinstance(payload, dict) else None
    entries: dict[str, ModelServiceEntry] = {}
    for model in data if isinstance(data, list) else []:
        if not isinstance(model, dict):
            continue
        model_id = model.get("query_name")
        if not isinstance(model_id, str):
            continue
        model_id = model_id.strip()
        if model_id.startswith(_MODEL_SERVICE_REQUIRED_PREFIX) and model_id not in entries:
            entries[model_id] = ModelServiceEntry(
                model_id,
                _model_service_api_types(model, "api_types"),
                _model_service_tool_calling(model),
                _model_service_capability(model, "image_input"),
            )
    if not entries:
        return [], "Unity Gateway model listing returned no models"
    return [entries[model_id] for model_id in sorted(entries)], None


def list_gateway_provider_api_types(
    workspace: str, token: str, service_name: str
) -> tuple[dict[str, tuple[str, ...]], str | None]:
    """The API types Unity Gateway serves each model of Model Provider Service ``service_name`` on,
    keyed by the provider's own model id, and why listing failed.

    The listing is scoped by the provider-service header. Its types include the APIs the gateway
    translates a model to, not only the ones the service declares, so a model listed on Chat
    Completions is served there even when the service declares no Chat API for it.
    """
    key = (workspace, token, service_name)
    if (cached := _GATEWAY_PROVIDER_API_TYPES_CACHE.get(key)) is not None:
        return dict(cached[0]), cached[1]
    types, reason = _fetch_gateway_provider_api_types(workspace, token, service_name)
    _GATEWAY_PROVIDER_API_TYPES_CACHE[key] = (types, reason)
    return dict(types), reason


def _fetch_gateway_provider_api_types(
    workspace: str, token: str, service_name: str
) -> tuple[dict[str, tuple[str, ...]], str | None]:
    url = f"{workspace_origin(workspace)}{_GATEWAY_MODELS_PATH}"
    # Detached so the listing's status doesn't relabel the caller's measurement, which carries on
    # with the declared APIs when it fails.
    with metrics.without_measurement():
        with metrics.http_failure_reported_by_caller():
            payload, reason = _http_get_json(
                url,
                token,
                timeout=_GATEWAY_PROVIDER_LISTING_TIMEOUT,
                max_retries=0,
                headers={MODEL_PROVIDER_SERVICE_HEADER: service_name},
            )
        if payload is None:
            reason = reason or "unknown error"
            metrics.failure(metrics.api_operation(url), reason, continued_with_fallback=True)
            return {}, reason
    data = payload.get("data") if isinstance(payload, dict) else None
    types: dict[str, tuple[str, ...]] = {}
    for model in data if isinstance(data, list) else []:
        if not isinstance(model, dict) or not isinstance(model.get("query_name"), str):
            continue
        # Ids can name the model as `<service>.<model>`, as `provider_model_ids` reads them.
        model_id = model["query_name"].strip().removeprefix(f"{service_name}.")
        if model_id:
            types.setdefault(model_id, _model_service_api_types(model, "api_types"))
    return types, None


def _is_not_found_reason(reason: str | None) -> bool:
    """True when an HTTP reason describes a 404 / NOT_FOUND (a resource that isn't there)."""
    if not reason:
        return False
    lowered = reason.lower()
    return any(marker in lowered for marker in _NOT_FOUND_REASON_MARKERS)


def model_service_exists(
    workspace: str, token: str, full_name: str, *, max_pages: int = 100
) -> tuple[bool | None, str | None]:
    """Whether ``<catalog>.<schema>.<model>`` is a UC model service on this workspace.

    Used to quick-check a hand-typed custom model before an admin pins a config to it. Lists the
    model services in the typed name's own schema (``parent=schemas/<catalog>.<schema>``, the same
    scoped listing :func:`list_model_services` uses for ``system.ai``) and checks for the name.

    Returns ``(exists, reason)``:

    - ``True`` — the name is a model service in that schema.
    - ``False`` — the schema exists but has no such service, or the API returned 404/NOT_FOUND (the
      catalog or schema in the name doesn't exist, so the model can't either). Both are a definitive
      "no" the caller can re-prompt on.
    - ``None`` — the check couldn't run: a name that isn't a three-part UC path, or a non-404
      HTTP/network error. The caller treats this as "couldn't verify" rather than "doesn't exist" so
      a transient failure never blocks a valid model.

    Never cached: it targets a user schema, not the memoized ``system.ai`` walk.
    """
    parts = [part.strip() for part in full_name.split(".")]
    if len(parts) != 3 or not all(parts):
        return None, "a model service is named <catalog>.<schema>.<model>"
    catalog, schema, _model = parts
    normalized = f"{catalog}.{schema}.{_model}"
    parent = f"schemas/{catalog}.{schema}"
    hostname = workspace_hostname(workspace)
    page_token: str | None = None
    seen_tokens: set[str] = set()
    for _ in range(max_pages):
        params: dict[str, str] = {"parent": parent, "page_size": str(_MODEL_SERVICES_PAGE_SIZE)}
        if page_token:
            params["page_token"] = page_token
        url = f"https://{hostname}/api/2.1/unity-catalog/model-services?{urlencode(params)}"
        payload, reason = _get_model_services_page(url, token)
        if payload is None:
            # A 404 means the catalog/schema in the typed name doesn't exist on this workspace, so
            # neither can the model — a definitive "no". Every other failure (auth, 5xx, network) is
            # inconclusive: don't block a possibly-valid model on a blip.
            return (False, reason) if _is_not_found_reason(reason) else (None, reason)
        data = cast(dict, payload) if isinstance(payload, dict) else {}
        for service in data.get("model_services", []):
            if not isinstance(service, dict):
                continue
            name = service.get("name")
            if not isinstance(name, str):
                continue
            name = name.strip()
            if name.startswith(_MODEL_SERVICE_NAME_PREFIX):
                name = name[len(_MODEL_SERVICE_NAME_PREFIX) :]
            if name == normalized:
                return True, None
        page_token = data.get("next_page_token") or None
        if not page_token or page_token in seen_tokens:
            break
        seen_tokens.add(page_token)
    return False, None


def discover_claude_models_unbucketed(workspace: str, token: str) -> tuple[list[str], str | None]:
    """Every `system.ai.claude-*` id on the workspace, unbucketed.

    `discover_model_services` keeps only the newest id per family because the launch path pins one
    model per Claude family alias. An admin authoring a managed config needs the alternatives too
    (see `managed_setup.claude_family_candidates`), so this returns the full set without disturbing
    that shape.
    """
    ids, reason = list_model_services(workspace, token)
    if not ids:
        return [], reason
    return [m for m in ids if "claude-" in m.lower()], None


@metrics.timed(
    metrics.MODEL_SERVICE_DISCOVERY_DURATION_MS, reason_result=True, continued_with_fallback=True
)
def discover_model_services(
    workspace: str, token: str
) -> tuple[dict[str, str], list[str], list[str], list[str], str | None]:
    """Discover models via UC model-services (see ``list_model_service_entries``) and bucket them
    by family name.

    Returns (claude_models, codex_models, gemini_models, oss_models, reason):

    - ``claude_models`` maps ``fable``/``opus``/``sonnet``/``haiku`` to the
      newest matching ``system.ai.claude-*`` id (mirrors
      ``discover_claude_models``).
    - ``codex_models`` is the list of ``system.ai.*gpt-*`` ids, newest first.
    - ``gemini_models`` is the list of ``system.ai.*gemini-*`` ids, newest first.
    - ``oss_models`` is the list of OSS-model ``system.ai.*`` ids.

    Image-generation and embedding models are left out (see :func:`is_agent_model`).

    ``reason`` is None on success, else explains why nothing was found. Family
    bucketing is by name substring because the model-services API does not
    expose per-model API dialects.
    """
    metrics.annotate(cache_hit=(workspace, token) in _MODEL_SERVICES_CACHE)
    ids, reason = list_model_services(workspace, token)
    if not ids:
        return {}, [], [], [], reason

    ids = [m for m in ids if is_agent_model(m)]
    claude_models = _newest_claude_model_per_family(ids)

    codex_models = sorted([m for m in ids if "gpt-" in m], key=model_version_sort_key)
    gemini_models = sorted([m for m in ids if "gemini-" in m], key=model_version_sort_key)

    oss_models = [m for m in ids if any(family in m for family in _OSS_MODEL_FAMILIES)]

    if not (claude_models or codex_models or gemini_models or oss_models):
        sample = ", ".join(ids[:5]) or "only image or embedding models"
        return (
            {},
            [],
            [],
            [],
            (
                "model-services returned model ids but none matched "
                f"claude/gpt/gemini/oss families (got: {sample})"
            ),
        )
    return claude_models, codex_models, gemini_models, oss_models, None


# --- Managed coding-agent config (admin-authored, developer-read) -----------

# The workspace-admin authors a CodingAgentConfig via the Unity Gateway; developers read it
# (non-admin) through the List endpoint and apply it locally.
_CODING_AGENT_CONFIGS_API_PATH = "/api/ai-gateway/v2/coding-agent-configs"


def _managed_config_user_agent() -> str:
    """``ucode/<v>`` plus each configured agent's ``<agent>/<v>``, then the client platform.

    The fetch serves every agent, so it reports what ug configured on this machine: Claude Code and
    Codex from the OS-managed files ug wrote, and Copilot, which has none, from the version
    configure recorded. None of them probes an agent's ``--version`` on every fetch."""
    from ucode.agents import claude, codex, copilot  # the agent modules import this one
    from ucode.managed_files import ug_agent_token

    tokens: list[str] = []
    for agent, user_agent in (
        ("claude", claude.managed_user_agent()),
        ("codex", codex.managed_user_agent()),
        ("copilot", copilot.managed_user_agent()),
    ):
        token = ug_agent_token(user_agent or "", agent)
        if token:
            tokens.append(token)
    return ucode_user_agent(ug_version(), *tokens)


@metrics.timed(
    metrics.CODING_AGENT_CONFIG_FETCH_DURATION_MS, reason_result=True, continued_with_fallback=True
)
def fetch_managed_coding_agent_configs(
    workspace: str, token: str, *, include_opt_in: bool = False
) -> tuple[list[dict], str | None]:
    """List the workspace's managed CodingAgentConfig(s) via the Unity Gateway."""
    url = f"{workspace_origin(workspace)}{_CODING_AGENT_CONFIGS_API_PATH}"
    if include_opt_in:
        url = f"{url}?include_opt_in=true"
    payload, reason = _http_get_json(
        url, token, timeout=30, headers={"User-Agent": _managed_config_user_agent()}
    )
    if reason is not None:
        return [], reason
    if isinstance(payload, dict):
        configs = payload.get("coding_agent_configs") or []
    elif isinstance(payload, list):
        configs = payload
    else:
        return [], "coding-agent-configs listing returned an unexpected response shape"
    if not isinstance(configs, list):
        return [], "coding-agent-configs listing returned an unexpected response shape"
    return [c for c in configs if isinstance(c, dict)], None


# Untimed here: the caller in managed_config times the resolve under its own fallback semantics
# (an explicit --principal/--group failure is terminal, a self-resolve falls back to the listing).
def resolve_managed_coding_agent_config(
    workspace: str,
    token: str,
    *,
    principal: str | None = None,
    groups: Sequence[str] | None = None,
    include_opt_in: bool = False,
) -> tuple[dict | None, str | None]:
    """Resolve the CodingAgentConfig with overrides applied for a principal, groups, or the caller.

    ``principal`` takes precedence over ``groups``; with neither, the server resolves for the
    authenticated caller. Returns ``(config, None)``, ``(None, None)`` when the response carries no
    config, or ``(None, reason)`` on failure.
    """
    url = f"{workspace_origin(workspace)}{_CODING_AGENT_CONFIGS_API_PATH}:resolveCodingAgentConfig"
    target = (principal or "").strip()
    cleaned_groups = [g.strip() for g in groups or [] if g and g.strip()]
    query_params: list[tuple[str, str]] = []
    if target:
        query_params.append(("principal", target))
    elif cleaned_groups:
        query_params.extend(("groups", g) for g in cleaned_groups)
    if include_opt_in:
        query_params.append(("include_opt_in", "true"))
    if query_params:
        url = f"{url}?{urlencode(query_params)}"
    payload, reason = _http_get_json(
        url, token, timeout=30, headers={"User-Agent": _managed_config_user_agent()}
    )
    if reason is not None:
        return None, reason
    if not isinstance(payload, dict):
        return None, "coding-agent-configs resolve returned an unexpected response shape"
    config = payload.get("coding_agent_config")
    if config is None:
        return None, None
    if not isinstance(config, dict):
        return None, "coding-agent-configs resolve returned an unexpected response shape"
    return config, None


def fetch_model_recommendation(workspace: str, token: str) -> tuple[dict, str | None]:
    """Ask the Unity Gateway which agent and model the caller's budget tier allows.

    The request takes no parameters: the server matches the caller's live spend against the managed
    config's budget tiers and resolves the agent first, then that agent's model.
    """
    url = f"{workspace_origin(workspace)}{_CODING_AGENT_CONFIGS_API_PATH}:recommendModel"
    payload, reason = _http_post_json(url, token, {}, timeout=30)
    if reason is not None:
        return {}, reason
    if not isinstance(payload, dict):
        return {}, "recommendModel returned an unexpected response shape"
    return payload, None


# The gateway's per-model price catalog (USD per million tokens), sourced from the same Zippy data
# the server uses to bill external-model spend. We read it to estimate per-model cost from token
# counts, since no API returns per-model dollars directly.
_EXTERNAL_PROVIDER_MODELS_API_PATH = "/api/ai-gateway/v2/external-provider-models"
_EXTERNAL_PROVIDER_MODELS_PAGE_SIZE = 1000
_EXTERNAL_PROVIDER_MODELS_MAX_PAGES = 20


def fetch_external_model_prices(workspace: str, token: str) -> tuple[list[dict], str | None]:
    """List external-provider models and their `base_pricing` (USD per million tokens) via the gateway.

    Returns ``(models, reason)`` with each model the raw API entry; ``reason`` is non-None on failure
    (callers omit cost rather than fail).
    """
    origin = workspace_origin(workspace)
    base_url = f"{origin}{_EXTERNAL_PROVIDER_MODELS_API_PATH}"
    models: list[dict] = []
    page_token: str | None = None
    seen_tokens: set[str] = set()
    for _ in range(_EXTERNAL_PROVIDER_MODELS_MAX_PAGES):
        params: dict[str, str] = {"page_size": str(_EXTERNAL_PROVIDER_MODELS_PAGE_SIZE)}
        if page_token:
            params["page_token"] = page_token
        payload, reason = _http_get_json(f"{base_url}?{urlencode(params)}", token, timeout=30)
        if payload is None:
            # Return what we have if a later page blips; only the first-page failure is fatal.
            return (models, None) if models else ([], reason or "unknown error")
        if not isinstance(payload, dict):
            return [], "external-provider-models returned an unexpected response shape"
        for entry in payload.get("models") or []:
            if isinstance(entry, dict) and entry.get("model_name"):
                models.append(entry)
        page_token = payload.get("next_page_token") or None
        if not page_token or page_token in seen_tokens:
            break
        seen_tokens.add(page_token)
    if not models:
        return [], "external-provider-models listing returned no models"
    return models, None


# Per-token rates from the gateway's pay-per-token endpoint-rates API (see ``fetch_endpoint_rates``).
_ENDPOINT_RATES_QUERY_API_PATH = "/api/ai-gateway/v2/endpoint-rates:queryEndpointRates"
# The query endpoint accepts at most this many `model_sources` per request.
_ENDPOINT_RATES_QUERY_MAX_SOURCES = 200
_ENDPOINT_RATES_SHAPE_REASON = "endpoint-rates returned an unexpected response shape"


def _identified_rate_entries(payload: object) -> list[dict] | None:
    """The validated entries of an endpoint-rates response, or None when the shape is wrong.

    An unidentifiable entry cannot establish which cached prices should be removed.
    """
    if not isinstance(payload, dict):
        return None
    entries = payload.get("endpoint_rates", [])
    if not isinstance(entries, list) or any(
        not isinstance(entry, dict)
        or not isinstance(entry.get("model_source"), str)
        or not entry["model_source"].strip()
        for entry in entries
    ):
        return None
    return entries


def fetch_endpoint_rates(
    workspace: str,
    token: str,
    model_services: list[str],
    timeout: float = 30,
) -> tuple[list[dict], str | None]:
    """Fetch per-token rates for the requested model sources.

    Each rate carries ``model_service``, set from the queried ``model_source``.
    Models the caller cannot see are absent; failures return a non-None reason.
    """
    names = sorted({name for name in model_services if name.strip()})
    if not names:
        return [], "no model services to price"
    origin = workspace_origin(workspace)
    url = f"{origin}{_ENDPOINT_RATES_QUERY_API_PATH}"
    deadline = time.monotonic() + timeout
    rates: list[dict] = []
    for start in range(0, len(names), _ENDPOINT_RATES_QUERY_MAX_SOURCES):
        # Every chunk draws from the one budget; a slow earlier chunk leaves less for the next.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return [], "endpoint rates lookup timed out"
        sources = names[start : start + _ENDPOINT_RATES_QUERY_MAX_SOURCES]
        payload, reason = _http_post_json(url, token, {"model_sources": sources}, timeout=remaining)
        if reason is not None:
            return [], reason
        entries = _identified_rate_entries(payload)
        if entries is None:
            return [], _ENDPOINT_RATES_SHAPE_REASON
        rates.extend({**entry, "model_service": entry["model_source"]} for entry in entries)
    return rates, None


# The `update_mask` paths a config PATCH sends. The server rejects paths outside its mutable set,
# so this omits `spec_version` (an estore-internal format marker, still sent in the body; naming it
# in the mask is the 400 this fixes) and the reserved/deprecated fields (`display_name`, `tracing`,
# `budget_id`/`default_options`/`tiers`).
# Sending all owned paths lets a re-run clear an admin-removed field, since the server merges per path.
MANAGED_CONFIG_UPDATE_MASK_PATHS: tuple[str, ...] = (
    "default_agent",
    "enabled_agents",
    "mcp_servers",
    "skills",
    "smart_defaults",
)


def _coding_agent_config_url(workspace: str, name: str | None = None) -> str:
    """The collection URL, or one config's resource URL when ``name`` is given.

    ``name`` is the server-assigned resource name (``coding-agent-configs/{id}``), which the Get and
    Update paths template directly, so it is appended as-is rather than rebuilt from an id.
    """
    hostname = workspace_hostname(workspace)
    base = f"https://{hostname}{_CODING_AGENT_CONFIGS_API_PATH}"
    if name is None:
        return base
    # The resource name already carries the collection segment, so join on the API root.
    root = base.rsplit("/coding-agent-configs", 1)[0]
    return f"{root}/{name.strip().strip('/')}"


def create_coding_agent_config(
    workspace: str, token: str, config: dict
) -> tuple[dict | None, str | None]:
    """Create the workspace's managed CodingAgentConfig.

    v0 allows at most one config per workspace, so this fails with ALREADY_EXISTS when one is
    already defined; callers should update that one instead of creating a second.
    """
    url = _coding_agent_config_url(workspace)
    payload, reason = _http_post_json(url, token, config, timeout=30)
    if reason is not None:
        return None, reason
    if not isinstance(payload, dict):
        return None, "coding-agent-config create returned an unexpected response shape"
    return payload, None


def update_coding_agent_config(
    workspace: str,
    token: str,
    name: str,
    config: dict,
    *,
    update_mask: tuple[str, ...] = MANAGED_CONFIG_UPDATE_MASK_PATHS,
) -> tuple[dict | None, str | None]:
    """Update an existing managed CodingAgentConfig in place.

    Preferred over delete-then-create: the server applies the mask inside a single entity-store
    update, so the workspace is never left without a config if the write fails partway. ``name``
    identifies the config and is echoed in the body, which is what the API's path template expects.

    ``update_mask`` goes in the query string, not the body. The RPC's HTTP binding is
    ``patch: "…/{coding_agent_config.name=coding-agent-configs/*}"`` with ``body:
    "coding_agent_config"`` — the config *is* the whole body, so a mask nested inside it is parsed
    as an unknown config field and the server reports the mask as missing:

        Field 'update_mask' is required and must contain at least one subfield with a non-default
        value!

    It is also a ``google.protobuf.FieldMask``, whose JSON/query form is one comma-separated string
    rather than a ``{"paths": [...]}`` object.
    """
    query = urlencode({"update_mask": ",".join(update_mask)})
    url = f"{_coding_agent_config_url(workspace, name)}?{query}"
    body = {**config, "name": name}
    payload, reason = _http_patch_json(url, token, body, timeout=30)
    if reason is not None:
        return None, reason
    if not isinstance(payload, dict):
        return None, "coding-agent-config update returned an unexpected response shape"
    return payload, None


def delete_coding_agent_config(workspace: str, token: str, name: str) -> str | None:
    """Delete a managed CodingAgentConfig by resource name. Returns None on success, else a reason.

    Returns only the failure reason: a successful delete responds with ``Empty``, so there is no
    payload worth handing back.
    """
    url = _coding_agent_config_url(workspace, name)
    _, reason = _http_delete(url, token, timeout=30)
    return reason


# --- MCP services (parallel to model services) -----------------------------


# Canonical path segment of a Unity Gateway MCP-services endpoint
# (``https://<ws>/ai-gateway/mcp-services/<catalog>.<schema>.<service>``). This is
# the single source of truth: URL building (below), connection-backed detection
# (`mcp_connection_login.connection_from_url`), and URL-shape classification
# (`mcp.py`) all reference this one constant.
AIGW_MCP_SERVICES_SEGMENT = "/ai-gateway/mcp-services/"

_MCP_SERVICE_NAME_PREFIX = "mcp-services/"


def _mcp_service_full_name(service: dict, required_prefix: str | None) -> str | None:
    """Extract the full UC name from one mcp-service entry, or None if it
    doesn't live under ``required_prefix``."""
    name = service.get("name")
    if not isinstance(name, str):
        return None
    name = name.strip().removeprefix(_MCP_SERVICE_NAME_PREFIX)
    if required_prefix is not None and not name.startswith(required_prefix):
        return None
    return name


# Prefixes the reason for a strict MCP listing that failed after its first page, so callers never
# mistake a later page's HTTP 404 for a missing schema.
INCOMPLETE_LISTING_PREFIX = "incomplete listing: "


def list_mcp_services(
    workspace: str,
    token: str,
    parent: str | None = "system.ai",
    *,
    max_pages: int = 100,
    metadata: dict[str, dict] | None = None,
    on_services: Callable[[list[str]], None] | None = None,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
    strict: bool = False,
) -> tuple[list[str], str | None]:
    """List UC MCP services under ``parent`` (a ``<catalog>.<schema>`` ref).

    ``parent=None`` uses the existing metastore-wide list endpoint. That scope is
    currently documented as internal-only by UC; the workspace picker uses it
    opportunistically and can fall back to its schema walk if unavailable.

    ``metadata``, when provided, receives each accepted service's description and audit
    fields from the same list response. No per-service requests are made.

    Requests the ``BASIC`` view explicitly: only service names are needed to build
    the deterministic proxy URLs, and ``BASIC`` omits the source-connection
    resolution that makes ``FULL`` costlier (and adds Atlas load) at scale. The
    server already defaults to ``BASIC`` when ``view`` is unset; sending it keeps
    the cheap view even if that default ever changes.

    Pages through ``next_page_token`` so a schema with more services than one page
    (e.g. a whole-``system.ai`` pointer) isn't silently truncated.

    A non-None string indicates the listing call itself failed. Callers can inspect
    ``error`` for ``HTTP 404`` to distinguish "invalid location" from other failures.
    A scoped listing whose later page fails returns the services it already has with no error,
    unless ``strict`` is set. Strict mode reports every incomplete listing (a failed later page, a
    repeated page token, the page limit, or a malformed body) so a caller that removes servers
    missing from the listing never acts on a partial one. A later-page failure is prefixed with
    ``incomplete listing:`` so it never reads as a missing schema (``HTTP 404``).
    """
    hostname = workspace_hostname(workspace)
    expected_prefix = parent + "." if parent is not None else None
    seen_names: set[str] = set()
    page_token: str | None = None
    seen_tokens: set[str] = set()
    for _ in range(max_pages):
        stopped = None
        if cancel_event is not None and cancel_event.is_set():
            stopped = "MCP listing cancelled"
        elif deadline is not None and time.monotonic() >= deadline:
            stopped = "deadline exceeded while listing MCP services"
        if stopped:
            if strict and page_token:
                stopped = f"{INCOMPLETE_LISTING_PREFIX}{stopped}"
            return sorted(seen_names), stopped
        params: dict[str, str] = {"view": "BASIC"}
        if parent is not None:
            params["parent"] = f"schemas/{parent}"
        else:
            params["page_size"] = str(_UC_LIST_PAGE_SIZE)
        if page_token:
            params["page_token"] = page_token
        url = f"https://{hostname}/api/2.1/unity-catalog/mcp-services?{urlencode(params)}"
        timeout = max(1, min(10, int(deadline - time.monotonic() + 1))) if deadline else 30
        payload, reason = _http_get_json(url, token, timeout=timeout)
        if strict and not isinstance(payload, dict):
            failure = reason or "unexpected MCP listing response"
            if page_token:
                return sorted(seen_names), f"{INCOMPLETE_LISTING_PREFIX}{failure}"
            return sorted(seen_names), failure
        if payload is None:
            # An interrupted metastore listing is incomplete, even if earlier pages
            # returned services. Keep the scoped caller's existing behavior.
            if parent is None or not seen_names:
                return sorted(seen_names), reason
            break
        data = cast(dict, payload) if isinstance(payload, dict) else {}
        services = data.get("mcp_services") or []
        if not isinstance(services, list):
            if strict:
                failure = "unexpected MCP listing response"
                if page_token:
                    failure = f"{INCOMPLETE_LISTING_PREFIX}{failure}"
                return sorted(seen_names), failure
            services = []
        new_names: list[str] = []
        for service in services:
            if not isinstance(service, dict):
                continue
            full_name = _mcp_service_full_name(service, expected_prefix)
            if full_name:
                if full_name not in seen_names:
                    seen_names.add(full_name)
                    new_names.append(full_name)
                if metadata is not None:
                    metadata[full_name] = {
                        key: service.get(key)
                        for key in ("comment", "created_by", "create_time", "update_time")
                    }
        if on_services is not None and new_names:
            on_services(sorted(new_names))
        page_token = data.get("next_page_token") or None
        if not page_token:
            break
        if page_token in seen_tokens:
            if strict:
                return sorted(
                    seen_names
                ), f"{INCOMPLETE_LISTING_PREFIX}MCP listing repeated a page token"
            if parent is None:
                return sorted(seen_names), "MCP listing repeated a page token"
            break
        seen_tokens.add(page_token)
    else:
        if strict:
            return sorted(
                seen_names
            ), f"{INCOMPLETE_LISTING_PREFIX}MCP listing exceeded {max_pages} pages"
        if parent is None:
            return sorted(seen_names), f"MCP listing exceeded {max_pages} pages"
    return sorted(seen_names), None


def build_mcp_service_url(workspace: str, full_name: str) -> str:
    return f"{workspace}{AIGW_MCP_SERVICES_SEGMENT}{full_name}"


# Connection securable kinds that use per-user OAuth (U2M): the mcp-service only vends its tools
# after a one-time per-user sign-in to the backing SaaS. Mirrors the webapp's
# `hasGenericAccessTokenFlowKnownKinds`. A service with no source connection (e.g.
# `system.ai.web_search`) needs no sign-in — just the Databricks token.
OAUTH_U2M_CONNECTION_KINDS = frozenset(
    {
        "CONNECTION_HTTP_OAUTH_U2M_MAPPING",
        "CONNECTION_HTTP_DCR",
        "CONNECTION_SLACK_OAUTH_U2M_MAPPING",
    }
)


def get_mcp_service(
    workspace: str, token: str, full_name: str
) -> tuple[dict | list | None, str | None]:
    url = f"{workspace_origin(workspace)}/api/2.1/unity-catalog/mcp-services/{quote(full_name, safe='')}"
    return _http_get_json(url, token)


def get_mcp_service_user_credential(
    workspace: str, token: str, full_name: str, *, timeout: float = 10
) -> tuple[dict | list | None, str | None]:
    url = f"{workspace_origin(workspace)}/api/2.1/unity-catalog/mcp-services/{quote(full_name, safe='')}/user-credentials"
    return _http_get_json(url, token, timeout=timeout)


def mcp_service_needs_connection_login(workspace: str, token: str, full_name: str) -> bool:
    """Whether a Unity Gateway mcp-service is backed by a per-user OAuth (U2M) connection, and so
    needs a one-time connection sign-in before it vends tools.

    Reads the service's ``config.source_connection.securable_kind`` via a per-service GET (the
    listing omits it). No source connection (e.g. ``system.ai.web_search``), a non-U2M kind, or a
    failed lookup all return ``False`` — the safe default: such services work with only the
    Databricks token that ``ug mcp-proxy`` injects, and must not be pushed into a connection-login
    OAuth flow they can't complete (AIGTWY-4856)."""
    details, err = get_mcp_service(workspace, token, full_name)
    if err is not None or not isinstance(details, dict):
        return False
    kind = ((details.get("config") or {}).get("source_connection") or {}).get("securable_kind")
    return kind in OAUTH_U2M_CONNECTION_KINDS


# PROVISIONING and UPDATING are transient, so only these states mean tool calls will fail.
_BROKEN_MCP_CONNECTION_STATES = frozenset({"FAILED", "DEGRADED", "DELETING"})


class McpConnectionCheck(NamedTuple):
    """``problem`` describes a deleted or broken source connection; ``lookup_error`` is set when
    the status couldn't be read. Both are ``None`` for a usable connection or none at all."""

    problem: str | None
    lookup_error: str | None


def mcp_service_connection_problem(
    workspace: str, token: str, full_name: str
) -> McpConnectionCheck:
    """Check an mcp-service's source connection via a per-service GET (the ``BASIC`` listing
    omits it). A service without one (e.g. ``system.ai.web_search``) has no problem."""
    details, reason = get_mcp_service(workspace, token, full_name)
    if not isinstance(details, dict):
        return McpConnectionCheck(None, reason or "unexpected MCP service response")
    config = details.get("config")
    source = config.get("source_connection") if isinstance(config, dict) else None
    if not isinstance(source, dict):
        return McpConnectionCheck(None, None)
    if source.get("is_deleted"):
        return McpConnectionCheck("its connection was deleted", None)
    status = source.get("status")
    if status in _BROKEN_MCP_CONNECTION_STATES:
        return McpConnectionCheck(f"its connection is in state {status}", None)
    return McpConnectionCheck(None, None)


def build_skills_mcp_url(workspace: str, locations: list[str]) -> str:
    """Skills route with one ``?schema=`` scope per location. The trailing slash
    is required by the Envoy prefix even with no query params.

        []                        -> ``.../ai-gateway/skills/``
        ["main.default", "ml.a"]  -> ``.../ai-gateway/skills/?schema=main.default&schema=ml.a``
    """
    base = f"{workspace}/ai-gateway/skills/"
    if not locations:
        return base
    return base + "?" + urlencode([("schema", loc) for loc in locations])


# The provider types whose every API an agent can call: Anthropic Messages, OpenAI Responses and
# Chat Completions.
_MULTI_API_PROVIDER_TYPES = (
    "anthropic",
    "amazon_bedrock",
    "bedrock_mantle",
    "openai",
    "azure_openai",
    "microsoft_foundry",
)
GEMINI_ENTERPRISE_PROVIDER_TYPE = "gemini_enterprise"
# MPS routes preserve each tool's native API; custom providers must expose that same API.
_TOOL_PROVIDER_TYPES: dict[str, tuple[str, ...]] = {
    "claude": (
        "anthropic",
        "amazon_bedrock",
        "bedrock_mantle",
        "openai",
        "azure_openai",
        "microsoft_foundry",
        "custom",
    ),
    "codex": (
        "openai",
        "azure_openai",
        "microsoft_foundry",
        "amazon_bedrock",
        "bedrock_mantle",
        "custom",
    ),
    "gemini": (GEMINI_ENTERPRISE_PROVIDER_TYPE,),
    # Antigravity speaks the Gemini API and Chat Completions; see `agents/antigravity.py`.
    "antigravity": (*_MULTI_API_PROVIDER_TYPES, GEMINI_ENTERPRISE_PROVIDER_TYPE, "custom"),
    "copilot": (*_MULTI_API_PROVIDER_TYPES, GEMINI_ENTERPRISE_PROVIDER_TYPE, "github_copilot"),
    # These agents speak every API their providers serve, and call a Vertex service's Gemini models
    # on generateContent; see `agents/provider_models.py`.
    **dict.fromkeys(
        ("opencode", "kilo", "pi"), (*_MULTI_API_PROVIDER_TYPES, GEMINI_ENTERPRISE_PROVIDER_TYPE)
    ),
}
# Copilot Chat in VS Code can use the same provider types as Copilot CLI.
_TOOL_PROVIDER_TYPES["vscode"] = _TOOL_PROVIDER_TYPES["copilot"]
# Provider types whose Responses and Chat Completions models the gateway serves to Claude Code on
# its Messages route by translating, for the models its model catalog approves. Its Anthropic
# listing for the service names those models.
MESSAGES_TRANSLATED_PROVIDER_TYPES: tuple[str, ...] = ("openai", "azure_openai")

# Provider types that expose Bedrock-style model ids (e.g.
# `us.anthropic.claude-sonnet-4-6`, or region-less `anthropic.claude-*` on
# Mantle) instead of the agent's canonical model names, so ucode must pin them
# explicitly.
BEDROCK_PROVIDER_TYPES: tuple[str, ...] = ("amazon_bedrock", "bedrock_mantle")
MICROSOFT_FOUNDRY_PROVIDER_TYPE = "microsoft_foundry"
ANTHROPIC_PROVIDER_TYPE = "anthropic"
OPENAI_PROVIDER_TYPE = "openai"
GITHUB_COPILOT_PROVIDER_TYPE = "github_copilot"
# Provider types the gateway serves on its Anthropic Messages route.
ANTHROPIC_API_PROVIDER_TYPES: tuple[str, ...] = (ANTHROPIC_PROVIDER_TYPE, *BEDROCK_PROVIDER_TYPES)


def is_copilot_seat_relay(service: dict) -> bool:
    """True for a GitHub Copilot service that relays each developer's own Copilot seat."""
    return (
        bool(service.get("relayed"))
        and service.get("provider_type") == GITHUB_COPILOT_PROVIDER_TYPE
    )


# Each relayed provider type's subscription: the agents that can sign in to it, its name, and the
# agent named in the refusal. The fallback for an unknown relayed type keeps the Claude entry.
_SUBSCRIPTION_RELAYS: dict[str, tuple[tuple[str, ...], str, str]] = {
    ANTHROPIC_PROVIDER_TYPE: ((AGENT_CLAUDE,), "Claude", "Claude Code"),
    OPENAI_PROVIDER_TYPE: ((AGENT_CODEX,), "ChatGPT", "Codex"),
    GITHUB_COPILOT_PROVIDER_TYPE: (
        (AGENT_COPILOT, AGENT_VSCODE),
        "GitHub Copilot",
        "GitHub Copilot",
    ),
}


def tool_supports_provider_type(tool: str, provider_type: str) -> bool:
    """True when ``tool``'s API dialect can be backed by ``provider_type``."""
    return provider_type in _TOOL_PROVIDER_TYPES.get(tool, ())


def _provider_type_tag(provider_type: str | None) -> str:
    """Shorten `EXTERNAL_MODEL_PROVIDER_TYPE_ANTHROPIC` to `anthropic`."""
    if not isinstance(provider_type, str):
        return ""
    prefix = "EXTERNAL_MODEL_PROVIDER_TYPE_"
    tag = provider_type[len(prefix) :] if provider_type.startswith(prefix) else provider_type
    return tag.lower()


# The listing is paginated; a metastore with more services than one page silently truncated before
# this was honored, making services on later pages look nonexistent.
_PROVIDER_SERVICES_PAGE_SIZE = 100
_PROVIDER_SERVICES_MAX_PAGES = 50
_PROVIDER_SERVICES_MAX_RETRIES = 2


def list_model_provider_services(
    workspace: str, token: str, *, parent: str | None = None, use_cache: bool = True
) -> tuple[list[dict], str | None]:
    """List Unity Catalog Model Provider Services on the workspace.

    Returns ``(services, reason)`` where each service is
    ``{"name": "<catalog>.<schema>.<service>", "provider_type": "anthropic"|...,
    "targets": [model_id, ...], "target_api_types": {model_id: (api_type, ...)},
    "allow_all_targets": bool, "relayed": bool}``.
    ``targets`` is the provider-side model ids the service exposes (used to pin
    Bedrock model names); ``target_api_types`` holds the APIs each target declares
    (``native_api_types``, e.g. ``openai/v1/embeddings``). ``relayed`` is True for a credential-less
    Anthropic, OpenAI or GitHub Copilot service (a Claude, ChatGPT or GitHub Copilot subscription
    relay). A non-None
    ``reason`` means the listing call itself failed.

    Pages through the endpoint: a metastore with more services than fit on one page used to have the
    remainder silently dropped, so a service that plainly existed looked absent. ``parent`` scopes
    the listing to one ``catalog.schema`` — the metastore-wide default is documented as an internal,
    likely-to-be-deprecated scope, so prefer passing it when the schema is known.

    A successful result is memoized per workspace for the life of the process, like the
    model-services listing: the listing is workspace-wide (filtered per agent afterwards by
    :func:`service_usable_for_tool`), so without the memo `ucode setup` re-lists it once per
    MPS-capable agent. Pass ``use_cache=False`` to force a fresh call.
    """
    # Keyed by workspace *and* parent: a `parent`-scoped listing holds only that schema's services,
    # so caching it under the workspace alone would serve a partial list to an unscoped caller (and
    # vice versa) — a service that plainly exists would look absent, the same failure pagination was
    # added to fix.
    cache_key = (workspace, parent or "")
    if use_cache:
        cached = _MODEL_PROVIDER_SERVICES_CACHE.get(cache_key)
        if cached is not None:
            # A fresh list of fresh dicts each time: callers treat the result as theirs (the wizard
            # filters it per agent), so handing out the cached objects would let one caller's edit
            # reach the next.
            return [dict(service) for service in cached], None

    origin = workspace_origin(workspace)
    services: list[dict] = []
    page_token: str | None = None
    seen_tokens: set[str] = set()
    last_reason: str | None = None
    for _ in range(_PROVIDER_SERVICES_MAX_PAGES):
        params: dict[str, str] = {"page_size": str(_PROVIDER_SERVICES_PAGE_SIZE)}
        if parent:
            params["parent"] = f"schemas/{parent}"
        if page_token:
            params["page_token"] = page_token
        url = f"{origin}/api/2.1/unity-catalog/model-provider-services?{urlencode(params)}"
        payload, reason = _http_get_json(
            url, token, timeout=30, max_retries=_PROVIDER_SERVICES_MAX_RETRIES
        )
        if payload is None:
            # Surface the failure only if we have nothing yet; a mid-pagination blip still
            # returns whatever was collected.
            last_reason = reason
            break
        data = cast(dict, payload) if isinstance(payload, dict) else {}
        for service in data.get("model_provider_services") or []:
            entry = _provider_service_entry(service)
            if entry is not None:
                services.append(entry)
        page_token = data.get("next_page_token") or None
        if not page_token:
            last_reason = None
            break
        if page_token in seen_tokens:
            break
        seen_tokens.add(page_token)

    if not services and last_reason is not None:
        return [], last_reason
    services.sort(key=lambda s: s["name"])
    if use_cache:
        _MODEL_PROVIDER_SERVICES_CACHE[cache_key] = [dict(service) for service in services]
    return services, None


def _provider_service_entry(raw_service: object) -> dict | None:
    """Normalize one listing entry, or None when it isn't usable."""
    if not isinstance(raw_service, dict):
        return None
    # A bare isinstance narrows to dict[Never, Never], which rejects string keys.
    service = cast("dict[str, object]", raw_service)
    raw_name = service.get("name")
    if not isinstance(raw_name, str) or not raw_name:
        return None
    # The API returns `model-provider-services/<catalog>.<schema>.<name>`.
    full_name = raw_name.split("/", 1)[1] if "/" in raw_name else raw_name
    raw_config = service.get("config")
    config = cast("dict[str, object]", raw_config) if isinstance(raw_config, dict) else {}
    targets: list[str] = []
    target_api_types: dict[str, tuple[str, ...]] = {}
    raw_targets = config.get("targets")
    for target in raw_targets if isinstance(raw_targets, list) else []:
        if not isinstance(target, dict):
            continue
        entry = cast("dict[str, object]", target)
        model_id = entry.get("model")
        if isinstance(model_id, str) and model_id:
            targets.append(model_id)
            api_types = entry.get("native_api_types")
            if isinstance(api_types, list):
                target_api_types[model_id] = tuple(t for t in api_types if isinstance(t, str))
    # Relayed = credential-less Anthropic, OpenAI or GitHub Copilot (subscription relay). Only
    # whether it's relayed matters here; the tier (Max vs Team/Enterprise, or the Copilot plan) is
    # governed server-side, so they launch identically.
    relayed = any(
        isinstance(cfg, dict) and "relayed" in cfg
        for cfg in (config.get("anthropic"), config.get("openai"), config.get("github_copilot"))
    )
    raw_type = config.get("provider_type")
    return {
        "name": full_name,
        "provider_type": _provider_type_tag(raw_type if isinstance(raw_type, str) else None),
        "targets": targets,
        "target_api_types": target_api_types,
        "allow_all_targets": bool(config.get("allow_all_targets")),
        "relayed": relayed,
    }


def get_model_provider_service(
    service_name: str, workspace: str, token: str, *, timeout: float = 30
) -> tuple[dict | None, str | None]:
    """Fetch one provider service by its full `catalog.schema.name`, bypassing the listing.

    The listing is paginated and metastore-wide, so any gap in it (a page we failed to fetch, a
    server-side filter) makes a service that plainly exists look absent. Addressing it directly
    removes that whole class of false negative.
    """
    origin = workspace_origin(workspace)
    url = f"{origin}/api/2.1/unity-catalog/model-provider-services/{service_name}"
    payload, reason = _http_get_json(url, token, timeout=timeout)
    if payload is None:
        return None, reason
    entry = _provider_service_entry(payload)
    if entry is None:
        return None, "model-provider-service response had an unexpected shape"
    return entry, None


def get_model_service(
    service_name: str, workspace: str, token: str, *, timeout: float = 30
) -> tuple[dict | None, str | None]:
    """Fetch one model service, with its routing config, by full ``catalog.schema.name``."""
    origin = workspace_origin(workspace)
    url = f"{origin}/api/2.1/unity-catalog/model-services/{quote(service_name, safe='.')}"
    payload, reason = _http_get_json(url, token, timeout=timeout)
    if not isinstance(payload, dict):
        return None, reason or "model-service response had an unexpected shape"
    return payload, None


def model_service_backing_model(service: dict) -> str | None:
    """The foundation model behind ``service``'s first live primary destination, if it has one."""
    routing = (service.get("config") or {}).get("routing") or {}
    destinations = routing.get("destinations")
    for destination in destinations if isinstance(destinations, list) else []:
        if (
            not isinstance(destination, dict)
            or destination.get("is_deleted")
            or not (destination.get("traffic_percentage") or 0) > 0
        ):
            continue
        model = (destination.get("pay_per_token_config") or {}).get("model")
        if isinstance(model, str) and model:
            return model.removeprefix("models/")
    return None


def model_service_primary_providers(service: dict) -> list[str]:
    """The Model Provider Services behind ``service``'s live primary destinations."""
    providers: list[str] = []
    for destination in _model_service_primary_destinations(service, strict=False) or []:
        provider = (destination.get("external_model_config") or {}).get("model_provider_service")
        if isinstance(provider, str) and provider:
            providers.append(provider.removeprefix("model-provider-services/"))
    return providers


def _model_service_providers(service: dict) -> list[str]:
    """Model providers that can receive traffic from this service."""
    providers: list[str] = []
    destinations = _model_service_primary_destinations(service, strict=False) or []
    destinations.extend(_model_service_fallback_destinations(service) or [])
    for destination in destinations:
        if not isinstance(destination, dict) or destination.get("is_deleted"):
            continue
        external = destination.get("external_model_config")
        provider = external.get("model_provider_service") if isinstance(external, dict) else None
        if isinstance(provider, str) and provider:
            providers.append(provider.removeprefix("model-provider-services/"))
    return list(dict.fromkeys(providers))


def _model_service_primary_destinations(service: dict, *, strict: bool = True) -> list[dict] | None:
    config = service.get("config")
    routing = config.get("routing") if isinstance(config, dict) else None
    if not isinstance(routing, dict):
        return None
    primary = routing.get("destinations")
    if not isinstance(primary, list) or not primary:
        return None
    destinations = []
    for destination in primary:
        if not isinstance(destination, dict):
            if strict:
                return None
            continue
        if destination.get("is_deleted"):
            continue
        traffic = destination.get("traffic_percentage")
        if traffic is None:
            traffic = 100 if len(primary) == 1 else 0
        if not isinstance(traffic, (int, float)):
            if strict:
                return None
            continue
        if traffic > 0:
            destinations.append(destination)
    return destinations


def _model_service_fallback_destinations(service: dict) -> list | None:
    config = service.get("config")
    routing = config.get("routing") if isinstance(config, dict) else None
    if not isinstance(routing, dict):
        return None
    fallback = routing.get("fallback") or {}
    if not isinstance(fallback, dict) or not isinstance(fallback.get("destinations", []), list):
        return None
    # A zero-share fallback never serves a request, so every consumer skips it:
    # billing resolution, the pay-per-token-only check, and relay detection.
    destinations = [
        destination
        for destination in fallback.get("destinations", [])
        if not (isinstance(destination, dict) and destination.get("traffic_percentage") == 0)
    ]
    budget_fallbacks = routing.get("budget_fallbacks") or []
    if not isinstance(budget_fallbacks, list):
        return None
    for entry in budget_fallbacks:
        if not isinstance(entry, dict):
            return None
        destination = entry.get("destination")
        if not (isinstance(destination, dict) and destination.get("traffic_percentage") == 0):
            destinations.append(destination)
    return destinations


def model_service_destination_models(
    service: dict, *, pay_per_token_only: bool = False
) -> list[str] | None:
    """Backing IDs for every primary and fallback, optionally requiring hosted billing."""
    destinations = _model_service_primary_destinations(service)
    fallbacks = _model_service_fallback_destinations(service)
    if destinations is None or fallbacks is None:
        return None
    destinations.extend(fallbacks)
    models = []
    for destination in destinations:
        if not isinstance(destination, dict):
            return None
        if destination.get("is_deleted"):
            continue
        configs = [
            destination[key]
            for key in (
                "external_model_config",
                "pay_per_token_config",
            )
            if key in destination
        ]
        if len(configs) != 1 or not isinstance(configs[0], dict):
            return None
        if pay_per_token_only and "pay_per_token_config" not in destination:
            return None
        target = configs[0]
        if "external_model_config" in destination:
            target = target.get("target")
        model = target.get("model") if isinstance(target, dict) else None
        if not isinstance(model, str) or not model:
            return None
        models.append(model.removeprefix("models/"))
    return list(dict.fromkeys(models)) or None


class RelayLookup(Enum):
    """Whether a model service routes to the requested subscription provider."""

    RELAYED = "relayed"
    NOT_RELAYED = "not_relayed"
    UNKNOWN = "unknown"  # a lookup failed, so the answer isn't known yet


# The relay proxy asks per request, so a slow or failing workspace mustn't stall each one.
_RELAY_LOOKUP_TIMEOUT_S = 5
_RELAY_LOOKUP_RETRY_AFTER_S = 60

# Service kinds keep model-service answers separate from provider-wide answers.
_RELAY_BACKED_MODEL_SERVICES_CACHE: dict[tuple[str, str, str], bool] = {}
_RELAY_LOOKUP_FAILED_AT: dict[tuple[str, str, str], float] = {}


def custom_model_parts(model: str) -> list[str]:
    """The UC parts of a model source: three name a model service, four an MPS source whose
    model part may itself contain dots (``catalog.schema.mps.us.anthropic.claude-opus-5-5``)."""
    if not isinstance(model, str):
        return []
    parts = model.removesuffix("[1m]").split(".", 3)
    if len(parts) not in (3, 4) or parts[0] == "system" or not all(parts):
        return []
    return parts


def custom_model_services(models: list[str]) -> list[str]:
    """The entries of ``models`` that name a customer model service (``catalog.schema.name``,
    not ``system.*``). Preserve context suffixes used by the caller."""
    return [model for model in models if len(custom_model_parts(model)) == 3]


def subscription_relay_candidates(models: list[str]) -> list[str]:
    """Custom model services and provider-qualified targets that may need Claude OAuth."""
    return [model for model in models if custom_model_parts(model)]


def model_service_relay_lookup(workspace: str, token: str, model: str) -> RelayLookup:
    """Whether a model service or provider-qualified target needs Claude subscription auth.

    Model services must have a live primary destination on a relayed Anthropic MPS.
    Provider-qualified targets share their provider's cached result and retry window.

    Such a service only accepts a credential-swapped request (the caller's subscription OAuth plus
    the Databricks token in the swap header). A relayed OpenAI (ChatGPT) MPS needs a different
    credential, so it doesn't count. Confirmed answers are cached for the process; after a failed
    lookup the answer stays UNKNOWN, without a refetch, for ``_RELAY_LOOKUP_RETRY_AFTER_S``.
    """
    parts = custom_model_parts(model)
    if not parts:
        return RelayLookup.NOT_RELAYED
    name = ".".join(parts)
    service_kind = "model_provider_service" if len(parts) == 4 else "model_service"
    key = (workspace, service_kind, ".".join(parts[:3]))
    if key in _RELAY_BACKED_MODEL_SERVICES_CACHE:
        return (
            RelayLookup.RELAYED
            if _RELAY_BACKED_MODEL_SERVICES_CACHE[key]
            else RelayLookup.NOT_RELAYED
        )
    failed_at = _RELAY_LOOKUP_FAILED_AT.get(key)
    if failed_at is not None and time.monotonic() - failed_at < _RELAY_LOOKUP_RETRY_AFTER_S:
        return RelayLookup.UNKNOWN
    lookup = _fetch_model_service_relay_lookup(
        name, workspace, token, ANTHROPIC_PROVIDER_TYPE, False
    )
    if lookup is RelayLookup.UNKNOWN:
        _RELAY_LOOKUP_FAILED_AT[key] = time.monotonic()
    else:
        _RELAY_LOOKUP_FAILED_AT.pop(key, None)
        _RELAY_BACKED_MODEL_SERVICES_CACHE[key] = lookup is RelayLookup.RELAYED
    return lookup


def model_services_need_subscription_relay(workspace: str, token: str, models: list[str]) -> bool:
    """True when any model in ``models`` routes to a Claude subscription relay. An unknown answer
    counts as not relayed, which keeps the gateway-auth behavior."""
    return any(
        model_service_relay_lookup(workspace, token, model) is RelayLookup.RELAYED
        for model in models
    )


CODEX_RELAY_LOOKUP_MAX_AGE_S = 24 * 60 * 60
_CODEX_RELAY_LOOKUP_CACHE: dict[tuple[str, str, str], tuple[RelayLookup, float]] = {}


def codex_model_service_relay_lookup(
    workspace: str, token: str, model: str, *, use_cache: bool
) -> RelayLookup:
    """Check primary and fallback destinations for a ChatGPT subscription relay."""
    parts = custom_model_parts(model)
    if not parts:
        return RelayLookup.NOT_RELAYED
    name = ".".join(parts)
    service_kind = "model_provider_service" if len(parts) == 4 else "model_service"
    key = (workspace, service_kind, ".".join(parts[:3]))
    cached = _CODEX_RELAY_LOOKUP_CACHE.get(key)
    if use_cache and cached and time.monotonic() < cached[1]:
        return cached[0]
    result = _fetch_model_service_relay_lookup(name, workspace, token, OPENAI_PROVIDER_TYPE, True)
    ttl = (
        _RELAY_LOOKUP_RETRY_AFTER_S
        if result is RelayLookup.UNKNOWN
        else CODEX_RELAY_LOOKUP_MAX_AGE_S
    )
    _CODEX_RELAY_LOOKUP_CACHE[key] = (result, time.monotonic() + ttl)
    return result


def _fetch_model_service_relay_lookup(
    name: str, workspace: str, token: str, provider_type: str, include_fallbacks: bool
) -> RelayLookup:
    parts = custom_model_parts(name)
    if len(parts) == 3:
        service, reason = get_model_service(name, workspace, token, timeout=_RELAY_LOOKUP_TIMEOUT_S)
        if service is None:
            _debug("relay detection", f"{name}: {reason}")
            return RelayLookup.UNKNOWN
        providers = (
            _model_service_providers(service)
            if include_fallbacks
            else model_service_primary_providers(service)
        )
    else:
        providers = [".".join(parts[:3])]
    lookup = RelayLookup.NOT_RELAYED
    for provider in providers:
        entry, reason = get_model_provider_service(
            provider, workspace, token, timeout=_RELAY_LOOKUP_TIMEOUT_S
        )
        if entry is None:
            _debug("relay detection", f"{provider}: {reason}")
            lookup = RelayLookup.UNKNOWN
        elif entry.get("relayed") and entry.get("provider_type") == provider_type:
            return RelayLookup.RELAYED
    return lookup


# The group every workspace user belongs to. USE_SCHEMA granted to it (directly or inherited from
# the catalog) is what lets an arbitrary developer pull a config that routes through an MPS in that
# schema; without it they hit "User does not have USE_SCHEMA on Schema <catalog>.<schema>".
_ALL_WORKSPACE_USERS_GROUP = "account users"


def all_users_can_use_schema(workspace: str, token: str, schema_full_name: str) -> bool | None:
    """Whether the `account users` group has USE_SCHEMA on ``<catalog>.<schema>``.

    Uses UC's effective-permissions API, so a USE_SCHEMA inherited from a catalog-level grant counts.
    Returns True/False, or None when the check itself could not be made (API unreachable or an
    unexpected shape) — callers treat None as "unknown" and skip the warning rather than cry wolf.

    A False here is only a heuristic: a workspace may instead grant access through team groups or
    individual users, so callers must warn rather than block on it.
    """
    hostname = workspace_hostname(workspace)
    principal = quote(_ALL_WORKSPACE_USERS_GROUP)
    url = (
        f"https://{hostname}/api/2.1/unity-catalog/effective-permissions/"
        f"schema/{schema_full_name}?principal={principal}"
    )
    payload, reason = _http_get_json(url, token, timeout=30)
    if reason is not None or not isinstance(payload, dict):
        return None
    for assignment in payload.get("privilege_assignments") or []:
        if not isinstance(assignment, dict):
            continue
        for entry in assignment.get("privileges") or []:
            if isinstance(entry, dict) and entry.get("privilege") in (
                "USE_SCHEMA",
                "ALL_PRIVILEGES",
            ):
                return True
    return False


def is_model_provider_feature_unavailable(reason: str | None) -> bool:
    """True when a model-provider-services API failure means the workspace
    simply hasn't enabled the feature (HTTP 400 "feature is not available"),
    as opposed to a transient or auth error. Callers use this to fall back to
    Databricks models silently rather than surfacing a scary error.
    """
    return bool(reason) and "feature is not available" in reason.lower()


def list_tool_provider_services(
    tool: str, workspace: str, token: str
) -> tuple[list[str], str | None]:
    """Provider-service names whose provider type matches ``tool``'s API dialect.

    Returns ``(names, reason)``; ``reason`` is non-None when the listing failed.
    """
    choices, reason = tool_provider_service_choices(tool, workspace, token)
    return [name for name, _label in choices], reason


def tool_provider_service_choices(
    tool: str, workspace: str, token: str
) -> tuple[list[tuple[str, str]], str | None]:
    """Like :func:`list_tool_provider_services`, as ``(name, picker label)`` pairs."""
    services, reason = list_model_provider_services(workspace, token)
    if reason is not None:
        return [], reason
    usable_services: list[dict] = []
    gateway_down = False
    unchecked = 0
    for s in services:
        usable = service_usable_for_tool(tool, s)
        if not usable and _reads_gateway_listing(tool, s):
            # After one failed listing the rest would likely fail too, each costing a timeout.
            if gateway_down:
                unchecked += 1
                continue
            enriched, listing_reason = with_gateway_api_types(s, workspace, token)
            gateway_down = listing_reason is not None
            usable = service_usable_for_tool(tool, enriched)
        if usable:
            usable_services.append(s)
    if gateway_down:
        print_warning(
            "Unity Gateway's model listing failed, so provider services whose models only the "
            "gateway translates aren't listed. Name one with --provider to check it directly."
            + (f" ({unchecked} more not checked.)" if unchecked else "")
        )
    if tool == "claude":
        usable_services = _drop_services_claude_is_not_served_on(usable_services, workspace, token)
    return [(s["name"], provider_service_label(s)) for s in usable_services], None


def _drop_services_claude_is_not_served_on(
    services: list[dict], workspace: str, token: str
) -> list[dict]:
    """Keep a Messages-translated service only when the gateway serves Claude Code one of its
    models, so the picker never offers a service that launch would refuse. A listing that fails
    or times out says nothing about the service, so it stays, with a warning, as launch does."""
    translated = [
        s for s in services if s.get("provider_type") in MESSAGES_TRANSLATED_PROVIDER_TYPES
    ]
    if not translated:
        return services

    def served(service: dict) -> tuple[list[str], str | None]:
        with metrics.without_measurement():
            return claude_translated_targets(workspace, token, service["name"], service)

    # Each listing runs in a copy of this context, so request headers carry over. Up to 16 run at
    # once, each within its wall-clock deadline, so the picker usually waits one deadline at most.
    with ThreadPoolExecutor(max_workers=min(len(translated), 16)) as pool:
        jobs = [pool.submit(contextvars.copy_context().run, served, s) for s in translated]
        results = {
            s["name"]: cast("tuple[list[str], str | None]", job.result())
            for s, job in zip(translated, jobs, strict=True)
        }
    unserved = {name for name, (targets, reason) in results.items() if not targets and not reason}
    unverified = {name: reason for name, (_targets, reason) in results.items() if reason}
    if unverified:
        names = ", ".join(f"'{name}'" for name in sorted(unverified))
        print_warning(
            f"Couldn't check which models the gateway serves Claude Code on {names} "
            f"({next(iter(unverified.values()))}); listing them anyway."
        )
    return [s for s in services if s["name"] not in unserved]


def provider_service_label(service: dict) -> str:
    """A service's name, marked when it relays a GitHub Copilot subscription: Copilot lists those
    beside API-key services, and each developer signs in to them with their own seat."""
    name = service.get("name", "")
    if is_copilot_seat_relay(service):
        return f"{name} (GitHub Copilot subscription)"
    return name


def _provider_service_unusable_reason(tool: str, service: dict, service_name: str) -> str | None:
    """Why ``tool`` can't route through ``service``, or None when it can."""
    provider_type = service.get("provider_type", "")
    if not tool_supports_provider_type(tool, provider_type):
        # A GitHub Copilot service only works as a subscription relay, not as a provider to route to.
        routable = [
            name
            for name in _TOOL_PROVIDER_TYPES.get(tool, ())
            if name != GITHUB_COPILOT_PROVIDER_TYPE
        ]
        supported = ", ".join(routable) or "none"
        return (
            f"Model provider service '{service_name}' is a '{provider_type}' provider, "
            f"which {tool} can't route to (supported: {supported})."
        )
    if service.get("relayed"):
        relay_tools, subscription, display = _SUBSCRIPTION_RELAYS.get(
            provider_type, _SUBSCRIPTION_RELAYS[ANTHROPIC_PROVIDER_TYPE]
        )
        if tool not in relay_tools:
            return (
                f"Model provider service '{service_name}' relays a {subscription} subscription, "
                f"which only {display} can use. Pick a Model Provider Service with an API key "
                f"for {tool}."
            )
        if tool == AGENT_CLAUDE and provider_type in MESSAGES_TRANSLATED_PROVIDER_TYPES:
            # An unknown relayed type falls back to the Claude entry, but the gateway translates
            # Messages only for API-key services.
            return (
                f"Model provider service '{service_name}' relays a subscription, which Claude "
                f"Code can't use on a '{provider_type}' provider. Pick a Model Provider Service "
                f"with an API key for {tool}."
            )
    elif provider_type == GITHUB_COPILOT_PROVIDER_TYPE:
        return (
            f"Model provider service '{service_name}' is a GitHub Copilot provider that doesn't "
            "relay a subscription, which ug can't route to."
        )
    if not service.get("allow_all_targets") and not provider_targets_for_tool(tool, service):
        return (
            f"Model provider service '{service_name}' exposes no compatible models for {tool} — "
            "add compatible targets, enable allow_all_targets, or pick a different service."
        )
    return None


# The API types that serve Chat Completions; `agents/provider_models.py` reads them too.
CHAT_COMPLETIONS_API_TYPES = (API_OPENAI_CHAT_COMPLETIONS, API_MLFLOW_CHAT_COMPLETIONS)
# Key under which a provider service carries the gateway listing's API types per target, from
# `list_gateway_provider_api_types`. It widens what the service declares, never narrows it.
GATEWAY_TARGET_API_TYPES = "gateway_target_api_types"


def provider_targets_for_tool(tool: str, service: dict) -> list[str]:
    """Return declared targets compatible with the tool's provider API."""
    targets = service.get("targets") or []
    if tool in ("claude", "codex"):
        api_types = {API_ANTHROPIC_MESSAGES} if tool == "claude" else {API_OPENAI_RESPONSES}
        if tool == "claude" and service.get("provider_type") in MESSAGES_TRANSLATED_PROVIDER_TYPES:
            # Candidates only: the gateway's Anthropic listing decides which it translates.
            api_types |= {API_OPENAI_RESPONSES, API_OPENAI_CHAT_COMPLETIONS}
        target_api_types = service.get("target_api_types") or {}
        return [target for target in targets if api_types & set(target_api_types.get(target) or ())]
    if tool == "antigravity" and service.get("provider_type") != GEMINI_ENTERPRISE_PROVIDER_TYPE:
        # Outside Gemini Enterprise, Antigravity CLI speaks only Chat Completions. A target that
        # declares no APIs is kept for the model's own check to decide.
        target_api_types = service.get("target_api_types") or {}
        gateway_api_types = service.get(GATEWAY_TARGET_API_TYPES) or {}
        return [
            target
            for target in targets
            if not target_api_types.get(target)
            or {*target_api_types[target], *gateway_api_types.get(target, ())}
            & set(CHAT_COMPLETIONS_API_TYPES)
        ]
    return targets


def _reads_gateway_listing(tool: str, service: dict) -> bool:
    # Antigravity's Chat Completions also covers models the gateway translates, which the service
    # doesn't declare, so the gateway's listing decides them.
    provider_type = service.get("provider_type", "")
    return (
        tool == "antigravity"
        and provider_type != GEMINI_ENTERPRISE_PROVIDER_TYPE
        and tool_supports_provider_type(tool, provider_type)
        and not service.get("relayed")
    )


def with_gateway_api_types(service: dict, workspace: str, token: str) -> tuple[dict, str | None]:
    """``service`` with the gateway listing's API types per target, and why listing failed; a
    failed listing leaves the declared APIs alone."""
    gateway_types, reason = list_gateway_provider_api_types(workspace, token, service["name"])
    if reason is not None:
        _debug("gateway models", f"provider service listing failed: {reason}")
    return {**service, GATEWAY_TARGET_API_TYPES: gateway_types}, reason


def service_usable_for_tool(tool: str, service: dict) -> bool:
    """True when ``tool`` can actually route through ``service`` (see
    :func:`_provider_service_unusable_reason`)."""
    return _provider_service_unusable_reason(tool, service, service.get("name", "")) is None


def resolve_provider_service(
    tool: str, service_name: str, workspace: str, token: str
) -> tuple[dict | None, str | None]:
    """Validate that ``service_name`` exists and is usable by ``tool``.

    Returns ``(service, error)``. On success ``service`` is the full service
    dict (``name``/``provider_type``/``targets``/``allow_all_targets``) and
    ``error`` is None. On failure ``service`` is None and ``error`` is an
    actionable message: the feature is off, the listing failed, the service
    doesn't exist, or its provider type isn't one ``tool`` can route to (e.g.
    pointing claude at an OpenAI service).
    """
    services, reason = list_model_provider_services(workspace, token)
    if is_model_provider_feature_unavailable(reason):
        return None, "Model Provider Service feature is not available yet for this workspace."
    if reason is not None:
        return None, f"Could not list model provider services: {reason}"
    match = next((s for s in services if s["name"] == service_name), None)
    if match is None:
        # Don't conclude "not found" from a listing that may be incomplete — a named service can be
        # fetched directly. Only when that 404s is it really absent.
        match, get_reason = get_model_provider_service(service_name, workspace, token)
        if match is None:
            usable = [
                s["name"] for s in services if tool_supports_provider_type(tool, s["provider_type"])
            ]
            suffix = f" Available for {tool}: {', '.join(usable)}." if usable else ""
            detail = f" ({get_reason})" if get_reason and "404" not in get_reason else ""
            return None, f"Model provider service '{service_name}' was not found.{detail}{suffix}"
    if _reads_gateway_listing(tool, match):
        match, _ = with_gateway_api_types(match, workspace, token)
    unusable = _provider_service_unusable_reason(tool, match, service_name)
    if unusable is not None:
        return None, unusable
    return match, None


# A Model Provider Service exposes Claude under per-family target ids: Bedrock as provider-side
# slugs (`us.anthropic.claude-sonnet-4-6`, `global.anthropic.claude-opus-4-8`, region-less
# `anthropic.claude-opus-4-8`), Anthropic as canonical names (`claude-sonnet-5`). Either way we map
# each target to a Claude family and keep the best id per family. Claude Code takes one default per
# family; users switch to any other listed id at runtime with `/model <full-id>` or `--model`.
_BEDROCK_CLAUDE_FAMILIES = ("opus", "sonnet", "haiku")
# When the same model/version is offered under several cross-region inference
# profiles, prefer the broadest-routing one as the pinned default.
_BEDROCK_REGION_RANK = {"global": 5, "us": 4, "eu": 3, "apac": 2, "": 1}


def _bedrock_target_family(
    model_id: str, families: tuple[str, ...] = _BEDROCK_CLAUDE_FAMILIES
) -> str | None:
    lowered = model_id.lower()
    if "claude" not in lowered:
        return None
    return next((fam for fam in families if fam in lowered), None)


def _bedrock_region_rank(model_id: str) -> int:
    """Rank a target's cross-region inference profile (`us.`/`eu.`/`global.`/
    region-less) so ties on model version resolve deterministically."""
    head = model_id.lower().split("anthropic.", 1)[0].rstrip(".")
    return _BEDROCK_REGION_RANK.get(head, 0)


def _bedrock_sort_key(model_id: str) -> tuple:
    """Order targets best-first: highest model version, then preferred region."""
    version = tuple(int(n) for n in re.findall(r"\d+", model_id))
    return (version, _bedrock_region_rank(model_id))


def map_claude_family_models(
    targets: list[str], families: tuple[str, ...] = _BEDROCK_CLAUDE_FAMILIES
) -> dict[str, str]:
    """Map a service's Claude targets to ``{family: model_id}`` for ``families``, by default
    opus/sonnet/haiku.

    Chooses the highest-versioned id per family and, on a version tie, the broadest-routing region
    profile (Bedrock targets carry a region prefix; canonical Anthropic ids rank equal, so version
    alone decides). Targets that don't name a Claude family are ignored, so a mixed catalog (e.g. a
    Bedrock service also exposing Titan embeddings) yields only the Claude families.
    """
    best_key: dict[str, tuple] = {}
    result: dict[str, str] = {}
    for model_id in targets:
        family = _bedrock_target_family(model_id, families)
        if not family:
            continue
        key = _bedrock_sort_key(model_id)
        if family not in best_key or key > best_key[family]:
            best_key[family] = key
            result[family] = model_id
    return result


# Claude Code sizes its context window from a `[1m]` id hint; gpt-oss's window is far below 1M.
_GPT_1M_MODEL_RE = re.compile(
    r"^(?:anthropic-aigw-[0-9a-fA-F]{8}-)?(?:system\.ai\.)?(?:databricks-)?gpt-\d[a-z0-9.-]*$"
)


def maybe_add_gpt_1m_suffix(model: str) -> str:
    """Add Claude Code's `[1m]` hint to GPT ids except gpt-oss; return other ids unchanged."""
    return f"{model}[1m]" if _GPT_1M_MODEL_RE.match(model) else model


# A bare launch pins the first tier the service offers, so it never dead-ends on a model the
# gateway 403s. Sonnet first: it's Claude Code's own default tier, so we keep that balanced default
# rather than jumping to opus, then fall back to the next offered tier when sonnet isn't allowed.
_CLAUDE_LAUNCH_TIER_PREFERENCE = ("sonnet", "opus", "haiku")


def resolve_provider_launch_model(model: str | None, provider_models: dict[str, str]) -> str | None:
    """Pick the model a provider-routed Claude session starts on, or None if it declares none.

    ``provider_models`` maps the Claude families a service declares to their target ids (see
    ``map_claude_family_models``). With an explicit ``model`` (``ucode claude --model``) the user's
    choice wins: a family alias resolves to that tier's declared target (erroring when the service
    doesn't offer it), any other value is trusted as a raw target id the service allows. Without one,
    pin the service's preferred offered tier (``_CLAUDE_LAUNCH_TIER_PREFERENCE``), falling back
    to ``default`` for custom deployment names with no recognizable family.

    We always pin a concrete offered target rather than letting Claude Code fall back to its own
    launch default: that default (observed: ``claude-sonnet-5``) isn't guaranteed to be in a curated
    service's allowlist, so deferring to it can 403, while an offered tier can't. The relayed and
    non-relayed paths resolve identically; the user can still switch tiers in-session via ``/model``.
    """
    if model:
        if model in ANTHROPIC_FAMILIES:
            target = provider_models.get(model)
            if not target:
                available = (
                    ", ".join(sorted(set(provider_models) & set(ANTHROPIC_FAMILIES))) or "none"
                )
                raise RuntimeError(
                    f"This Model Provider Service does not offer a '{model}' model "
                    f"(available families: {available})."
                )
            return target
        return model
    return next(
        (
            provider_models[fam]
            for fam in _CLAUDE_LAUNCH_TIER_PREFERENCE
            if provider_models.get(fam)
        ),
        provider_models.get("default"),
    )


_UC_LIST_PAGE_SIZE = 200
_UC_LIST_MAX_PAGES = 50
_SCHEMA_PROBE_WORKERS = 16
_UC_LIST_HTTP_TIMEOUT = 10
_WALK_POLL_INTERVAL = 0.05
_PROBE_FAILED = object()
# Most MCP services live outside `system.ai`, so this workspace-wide walk needs
# enough time to enumerate them; a slow workspace still degrades to partial
# results once the budget is exceeded instead of hanging indefinitely.
_MCP_SERVICES_WALK_DEADLINE_SECONDS = 30.0
_MCP_SERVICES_WALK_TIMEOUT_REASON = "deadline exceeded while listing MCP services"
# Skip UC catalogs whose schemas almost never carry user-callable functions
# you'd want to expose as agent tools.
_UC_FUNCTIONS_SKIP_CATALOGS = frozenset(
    {"__databricks_internal", "hive_metastore", "samples", "system"}
)


def _paginated_json_items(
    base_url: str,
    token: str,
    *,
    items_key: str,
    extra_params: dict[str, str] | None = None,
    page_size: int = _UC_LIST_PAGE_SIZE,
    max_pages: int = _UC_LIST_MAX_PAGES,
    timeout: int = 30,
) -> tuple[list[dict], str | None]:
    """Walk a Databricks `next_page_token` listing and return all items.

    Returns (items, reason). Items are dicts; reason is None on success or a
    short description of why the walk stopped early.
    """
    items: list[dict] = []
    page_token: str | None = None
    seen_tokens: set[str] = set()
    last_reason: str | None = None
    for _ in range(max_pages):
        params: dict[str, str] = {"max_results": str(page_size)}
        if extra_params:
            params.update(extra_params)
        if page_token:
            params["page_token"] = page_token
        url = f"{base_url}?{urlencode(params)}"
        payload, reason = _http_get_json(url, token, timeout=timeout)
        if payload is None:
            last_reason = reason
            break
        data = cast(dict, payload) if isinstance(payload, dict) else {}
        raw = data.get(items_key) or []
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict):
                    items.append(item)
        page_token = data.get("next_page_token") or None
        if not page_token or page_token in seen_tokens:
            break
        seen_tokens.add(page_token)
    return items, last_reason


def walk_catalog_schemas[T](
    workspace: str,
    token: str,
    *,
    deadline: float,
    probe: Callable[[str, str], T],
    collect: Callable[[T, int, int], None],
    skip_catalogs: frozenset[str] = _UC_FUNCTIONS_SKIP_CATALOGS,
    max_workers: int = _SCHEMA_PROBE_WORKERS,
    cancel_event: threading.Event | None = None,
) -> str | None:
    """Discover every user `<catalog>.<schema>` in the workspace and probe each one in parallel.

    Catalogs are listed first. Schema listings and per-schema probes then share a bounded worker
    pool, so a service or skill can appear while other catalogs are still being enumerated.
    Work stops at `deadline` (an absolute `time.monotonic()` value) or on cancellation.
    The caller supplies two callables and owns whatever they accumulate:

      - `probe(catalog, schema) -> result`: fetch one schema's data (e.g. its MCP services).
      - `collect(result, done, total)`: handle each probe result as it lands — accumulating,
        de-duping, streaming. `total` is the number of schemas discovered so far and may grow
        while catalog listings continue.

    Returns None when every discovered schema was probed, or a reason when discovery is empty or
    the deadline leaves work unfinished."""
    cancel_event = cancel_event or threading.Event()

    def should_stop() -> bool:
        return cancel_event.is_set() or time.monotonic() > deadline

    hostname = workspace_hostname(workspace)

    catalogs, catalogs_reason = _paginated_json_items(
        f"https://{hostname}/api/2.1/unity-catalog/catalogs",
        token,
        items_key="catalogs",
        timeout=_UC_LIST_HTTP_TIMEOUT,
    )
    if not catalogs:
        return catalogs_reason or "no UC catalogs found"

    catalog_names = [
        c["name"]
        for c in catalogs
        if isinstance(c.get("name"), str) and c["name"] and c["name"] not in skip_catalogs
    ]
    if not catalog_names:
        return "no user UC catalogs found"
    if time.monotonic() > deadline:
        return "deadline exceeded while listing UC catalogs"

    catalog_jobs: queue.Queue[str] = queue.Queue()
    probe_jobs: queue.Queue[tuple[str, str]] = queue.Queue()
    results: queue.Queue[tuple[str, Any, str]] = queue.Queue()
    finished = threading.Event()
    worker_count = max(1, max_workers)
    catalog_workers = max(1, worker_count // 2)
    catalogs_remaining = len(catalog_names)
    schemas_total = 0
    schemas_done = 0

    for catalog in catalog_names:
        catalog_jobs.put(catalog)

    def worker(list_catalogs: bool) -> None:
        while not finished.is_set() and not should_stop():
            if list_catalogs:
                try:
                    catalog = catalog_jobs.get_nowait()
                except queue.Empty:
                    list_catalogs = False
                    continue
                kind = "catalog"
            else:
                try:
                    catalog, schema = probe_jobs.get(timeout=_WALK_POLL_INTERVAL)
                except queue.Empty:
                    continue
                kind = "probe"
            try:
                if kind == "catalog":
                    value = _paginated_json_items(
                        f"https://{hostname}/api/2.1/unity-catalog/schemas",
                        token,
                        items_key="schemas",
                        extra_params={"catalog_name": catalog},
                        timeout=_UC_LIST_HTTP_TIMEOUT,
                    )
                else:
                    value = probe(catalog, schema)
            except Exception:  # noqa: BLE001
                value = _PROBE_FAILED
            results.put((kind, value, catalog))

    # Reserve workers for catalog enumeration so a busy catalog's probes cannot hide later
    # catalogs. Once catalogs are exhausted, those workers help drain the probe queue.
    for index in range(worker_count):
        threading.Thread(target=worker, args=(index < catalog_workers,), daemon=True).start()

    try:
        while (catalogs_remaining or schemas_done < schemas_total) and not should_stop():
            try:
                kind, value, catalog = results.get(timeout=_WALK_POLL_INTERVAL)
            except queue.Empty:
                continue
            if kind == "catalog":
                catalogs_remaining -= 1
                if value is not _PROBE_FAILED:
                    schemas, _ = value
                    for schema in schemas:
                        name = schema.get("name")
                        if isinstance(name, str) and name and name != "information_schema":
                            schemas_total += 1
                            probe_jobs.put((catalog, name))
            else:
                schemas_done += 1
                if value is not _PROBE_FAILED:
                    collect(value, schemas_done, schemas_total)
    finally:
        finished.set()

    if time.monotonic() > deadline and (catalogs_remaining or schemas_done < schemas_total):
        return "deadline exceeded while listing UC schemas"
    if not schemas_total:
        return "no UC schemas found"

    return None


def list_all_mcp_services(
    workspace: str,
    token: str,
    *,
    deadline_seconds: float = _MCP_SERVICES_WALK_DEADLINE_SECONDS,
    on_progress: Callable[[int, int, int], None] | None = None,
    on_services: Callable[[list[str]], None] | None = None,
    cancel_event: threading.Event | None = None,
    metadata: dict[str, dict] | None = None,
) -> tuple[list[str], str | None]:
    """Return sorted unique MCP-service full names across the workspace.

    Try the paginated metastore listing first, then fall back to the schema walk
    if the first page is unavailable. Both paths share the wall-clock budget.

    `on_services` streams newly found names per page on the fast path, with metadata
    ready before each callback. `on_progress` retains its schema-count contract by
    selecting the fallback walk when provided."""
    deadline = time.monotonic() + deadline_seconds
    names: set[str] = set()

    # `on_progress` reports schemas (not pages), so preserve its existing
    # semantics by using the schema walk for callers that request it.
    if on_progress is None:
        fast_names, fast_reason = list_mcp_services(
            workspace,
            token,
            parent=None,
            metadata=metadata,
            on_services=on_services,
            deadline=deadline,
            cancel_event=cancel_event,
        )
        if fast_reason is None:
            return fast_names, None if fast_names else "no MCP services found"
        if (
            fast_names
            or time.monotonic() >= deadline
            or (cancel_event is not None and cancel_event.is_set())
        ):
            return fast_names, fast_reason
        if looks_like_definitive_auth_failure(fast_reason):
            return [], fast_reason

    def probe(catalog, schema):
        details: dict[str, dict] = {}
        kwargs = {"metadata": details} if metadata is not None else {}
        result = list_mcp_services(workspace, token, f"{catalog}.{schema}", **kwargs)
        return result, details

    def collect(result, schemas_done, schemas_total):
        (found, _), details = result
        if metadata is not None:
            metadata.update(details)
        new = [n for n in found if n not in names]
        names.update(found)
        if on_progress is not None:
            on_progress(schemas_done, schemas_total, len(names))
        if on_services is not None and new:
            on_services(sorted(new))

    reason = walk_catalog_schemas(
        workspace, token, deadline=deadline, probe=probe, collect=collect, cancel_event=cancel_event
    )
    if reason is not None:
        if reason.startswith("deadline exceeded"):
            return sorted(names), _MCP_SERVICES_WALK_TIMEOUT_REASON
        return [], reason
    if not names:
        return [], "no MCP services found"
    return sorted(names), None


def _anthropic_models_url(workspace: str, params: dict[str, str] | None = None) -> str:
    return f"{workspace_origin(workspace)}{ANTHROPIC_MODELS_PATH}?{urlencode(params or {'limit': '1000'})}"


def _get_anthropic_models_json(
    workspace: str,
    token: str,
    *,
    parent_schema: str | None = None,
    provider: str | None = None,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
    timeout: float = 10,
    max_retries: int = _ANTHROPIC_MODEL_DISCOVERY_SETUP_MAX_RETRIES,
) -> tuple[dict | list | None, str | None, str]:
    if provider is not None:
        headers = {**(headers or {}), MODEL_PROVIDER_SERVICE_HEADER: provider}
    elif parent_schema is not None:
        headers = {**(headers or {}), MODEL_SERVICE_PARENT_SCHEMA_HEADER: parent_schema}
    url = _anthropic_models_url(workspace, params)
    headers = _anthropic_request_headers(url, token, headers or {})
    identity = _anthropic_request_identity(url, headers)
    payload, reason = _http_get_json(
        url,
        token,
        max_retries=max_retries,
        headers=headers,
        **({"timeout": timeout} if timeout != 10 else {}),
    )
    return payload, reason, identity


@metrics.timed(
    metrics.CLAUDE_GATEWAY_CATALOG_REFRESH_DURATION_MS,
    reason_result=True,
    continued_with_fallback=True,
    cache_hit=False,
)
def fetch_anthropic_gateway_models(
    workspace: str,
    token: str,
    *,
    headers: dict[str, str],
    catalog: AnthropicModelCatalog | None = None,
) -> tuple[list[dict] | None, str | None]:
    """Fetch every page without holding launch beyond the refresh deadline."""
    if catalog is not None and catalog.raw_models is not None:
        url = _anthropic_models_url(workspace)
        request_headers = _anthropic_request_headers(url, token, headers)
        if catalog.request_identity == _anthropic_request_identity(url, request_headers):
            metrics.annotate(cache_hit=True)
            return catalog.raw_models, None
    return _anthropic_gateway_models_within(
        workspace, token, headers, 2.0, "Claude gateway model catalog refresh deadline exceeded"
    )


def _anthropic_gateway_models_within(
    workspace: str, token: str, headers: dict[str, str], seconds: float, deadline_reason: str
) -> tuple[list[dict] | None, str | None]:
    """Every page of the gateway's Anthropic listing, or ``deadline_reason`` once ``seconds`` of
    wall-clock time pass, even mid-response."""
    deadline = time.monotonic() + seconds
    result: Future[tuple[list[dict] | None, str | None]] = Future()

    def fetch() -> None:
        if result.set_running_or_notify_cancel():
            try:
                result.set_result(
                    _fetch_anthropic_gateway_models(
                        workspace, token, headers, deadline, deadline_reason
                    )
                )
            except BaseException as exc:
                result.set_exception(exc)

    context = contextvars.copy_context()
    threading.Thread(target=context.run, args=(fetch,), daemon=True).start()
    try:
        return result.result(timeout=max(0, deadline - time.monotonic()))
    except FutureTimeoutError:
        return None, deadline_reason


_NO_ANTHROPIC_GATEWAY_MODELS = "AI Gateway returned no Anthropic models"


def _valid_anthropic_models(models: list) -> list[dict]:
    return [
        model
        for model in models
        if isinstance(model, dict) and isinstance(model.get("id"), str) and model["id"]
    ]


def _fetch_anthropic_gateway_models(
    workspace: str,
    token: str,
    headers: dict[str, str],
    deadline: float,
    deadline_reason: str = "Claude gateway model catalog refresh deadline exceeded",
) -> tuple[list[dict] | None, str | None]:
    models: list[dict] = []
    cursors: set[str] = set()
    params = {"limit": "1000"}
    for _ in range(100):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, deadline_reason
        payload, reason, _ = _get_anthropic_models_json(
            workspace, token, headers=headers, params=params, timeout=remaining, max_retries=0
        )
        if payload is None:
            return None, reason
        data = payload if isinstance(payload, dict) else {}
        page = data.get("data")
        if not isinstance(page, list):
            return None, "AI Gateway returned an invalid Anthropic model catalog"
        models.extend(_valid_anthropic_models(page))
        if not data.get("has_more"):
            return (models, None) if models else (None, _NO_ANTHROPIC_GATEWAY_MODELS)
        cursor = data.get("last_id")
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            return None, "AI Gateway returned an invalid Anthropic pagination cursor"
        cursors.add(cursor)
        params["after_id"] = cursor

    return None, "Unity Gateway Anthropic model catalog exceeded 100 pages"


def list_anthropic_models(workspace: str, token: str) -> tuple[list[str], str | None]:
    """List every model id advertised by Unity Gateway's Anthropic endpoint.

    Claude Code's native gateway discovery consumes this same catalog, so callers
    using that mode must not apply ucode's legacy ``databricks-claude-*`` family
    validation.
    """
    catalog = list_anthropic_model_catalog(workspace, token)
    return catalog.model_ids, catalog.error_msg


_NO_ANTHROPIC_MODEL_IDS = "Unity Gateway returned no Anthropic model ids"


def _positive_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def list_anthropic_model_catalog(
    workspace: str,
    token: str,
    *,
    parent_schema: str | None = None,
    provider: str | None = None,
) -> AnthropicModelCatalog:
    """Return advertised Anthropic model ids and their optional display metadata."""
    payload, reason, identity = _get_anthropic_models_json(
        workspace,
        token,
        parent_schema=parent_schema,
        provider=provider,
    )
    if payload is None:
        return AnthropicModelCatalog(model_ids=[], model_id_to_display_name={}, error_msg=reason)

    data = cast(dict, payload) if isinstance(payload, dict) else {}
    page = data.get("data", [])
    catalog = anthropic_model_catalog_from_models(page)
    if isinstance(page, list) and not data.get("has_more"):
        models = _valid_anthropic_models(page)
        if models:
            return replace(catalog, raw_models=models, request_identity=identity)
    return catalog


def anthropic_model_catalog_from_models(models: list) -> AnthropicModelCatalog:
    """Convert gateway model entries into the catalog used by routed launches."""
    model_ids: list[str] = []
    display_names: dict[str, str] = {}
    descriptions: dict[str, str] = {}
    limits: dict[str, tuple[int, int]] = {}
    seen: set[str] = set()
    for model in models:
        if not isinstance(model, dict):
            continue
        model_id = model.get("id")
        if isinstance(model_id, str) and model_id and model_id not in seen:
            seen.add(model_id)
            model_ids.append(model_id)
            display_name = model.get("display_name")
            if isinstance(display_name, str) and display_name:
                display_names[model_id] = display_name
            description = model.get("description")
            if isinstance(description, str) and description:
                descriptions[model_id] = description
            max_input, max_output = model.get("max_input_tokens"), model.get("max_tokens")
            if _positive_int(max_input) and _positive_int(max_output):
                limits[model_id] = (max_input, max_output)
    if model_ids:
        return AnthropicModelCatalog(
            model_ids=model_ids,
            model_id_to_display_name=display_names,
            model_id_to_description=descriptions,
            model_id_to_limits=limits,
        )
    return AnthropicModelCatalog(
        model_ids=[],
        model_id_to_display_name={},
        error_msg=_NO_ANTHROPIC_MODEL_IDS,
    )


def discover_claude_models(workspace: str, token: str) -> tuple[dict[str, str], str | None]:
    """Discover Claude families on this workspace's Unity Gateway.

    Returns (models_by_family, reason). reason is None on success; otherwise it
    describes why the dict is empty (HTTP error, network error, or no models
    matching the expected naming convention).
    """
    payload, reason, _ = _get_anthropic_models_json(workspace, token)
    if payload is None:
        return {}, reason

    data = cast(dict, payload) if isinstance(payload, dict) else {}
    raw_ids = [
        m["id"]
        for m in data.get("data", [])
        if isinstance(m.get("id"), str) and not m["id"].endswith("-anthropic")
    ]

    result = _newest_claude_model_per_family(raw_ids)
    if result:
        return result, None
    if not raw_ids:
        return {}, "Unity Gateway returned no Claude model ids"
    sample = ", ".join(raw_ids[:5])
    families = ",".join(ANTHROPIC_FAMILIES)
    return {}, (
        "Unity Gateway returned model ids but none matched "
        f"`*-claude-{{{families}}}-*` (got: {sample})"
    )


def fetch_unity_gateway_claude_models(workspace: str, token: str) -> dict[str, str]:
    """Backwards-compatible wrapper that discards the diagnostic reason."""
    models, _ = discover_claude_models(workspace, token)
    return models


# Drops a `<catalog>.<schema>.` or `<region>.anthropic.` prefix, a region-less `anthropic.`,
# `databricks-` and a trailing `[...]` hint:
#   system.ai.claude-sonnet-4-6     -> claude-sonnet-4-6
#   us.anthropic.claude-sonnet-4-6  -> claude-sonnet-4-6
#   anthropic.claude-opus-4-8       -> claude-opus-4-8
#   databricks-claude-sonnet-4-6    -> claude-sonnet-4-6
#   system.ai.claude-opus-4-7[1m]   -> claude-opus-4-7
#   main.ucode.claude_haiku         -> claude_haiku
#   gpt-5.5                         -> gpt-5.5 (one dot is a version, not a schema)
# A region prefix is dotted on Bedrock (`us.anthropic.`) and slashed on Azure (`eu/gpt-5.6-luna`).
_BARE_MODEL_NAME_PATTERN = re.compile(
    r"^(?:[^.\[]+\.[^.\[]+\.)?(?:[^/.\[]+/)?(?:anthropic\.)?(?:databricks-)?(?P<name>[^\[]*)"
)


def bare_model_name(model: str) -> str:
    """``model`` lowercased, without its catalog/schema, provider service or region prefix,
    ``anthropic.`` and ``databricks-`` prefixes, or ``[...]`` hint."""
    name = unqualified_model_name(model.lower().split("[", 1)[0])
    match = _BARE_MODEL_NAME_PATTERN.match(name)
    return match.group("name") if match else ""


def model_version_sort_key(name: str) -> tuple:
    """Sort endpoint names so newer model versions come first.

    Endpoint names embed a dotted version as dash-separated digits, e.g.
    `databricks-gemini-3-5-flash` (3.5) or `databricks-gemini-3-flash` (3.0).
    Plain alphabetical sorting buries `3-5-flash` below `2-5-flash`; this key
    groups by the non-numeric prefix, orders by version descending, then falls
    back to the remaining text so ties stay stable and deterministic.
    """
    tokens = name.split("-")
    start = next((i for i, tok in enumerate(tokens) if tok.isdigit()), None)
    if start is None:
        # No version segment — sort these after versioned ones, alphabetically.
        # The leading 1 keeps the whole group below every versioned name (0).
        return (1, name, (), "")
    end = start
    while end < len(tokens) and tokens[end].isdigit():
        end += 1
    version = tuple(int(tok) for tok in tokens[start:end])
    # Pad to a fixed width so (3,) compares as (3, 0) — i.e. 3.0 < 3.5.
    padded = (version + (0, 0, 0))[:3]
    prefix = "-".join(tokens[:start])
    suffix = "-".join(tokens[end:])
    # Negate version components for descending order within a prefix group.
    return (0, prefix, tuple(-v for v in padded), suffix)


# Groups: major, minor, and what follows them and an optional release date.
_CLAUDE_VERSION = re.compile(
    rf"claude-(?:{'|'.join(ANTHROPIC_FAMILIES)})-(\d+)(?:-(\d{{1,2}})(?=-|$))?(?:-\d{{8}})?(-.+)?"
)


def older_claude_models(
    newest: Collection[str], listed: Iterable[str], *, oldest: tuple[int, int]
) -> list[str]:
    """The listed Claude models beyond each family's ``newest``, from version ``oldest`` on.

    For agents that pick a model by its name, so they can offer more than one per family."""

    def supported(model: str) -> bool:
        match = _CLAUDE_VERSION.fullmatch(bare_model_name(model))
        if match is None or (int(match[1]), int(match[2] or 0)) < oldest:
            return False
        # Databricks' own names can end in more, such as `claude-fable-5-1-pre-efs-zdr`. A custom
        # service's can't: `claude-opus-4-5-distill` may not be a Claude model.
        return match[3] is None or model.startswith(_MODEL_SERVICE_REQUIRED_PREFIX)

    return sorted(
        (m for m in listed if m not in newest and supported(m)), key=model_version_sort_key
    )


def discover_endpoints_with_api_type(
    workspace: str,
    token: str,
    api_type: str,
    *,
    sort_key=None,
) -> tuple[list[str], str | None]:
    """List endpoint names whose served_entities expose api_type with v2 support.

    Returns (endpoints, reason). reason is None on success; otherwise it
    describes why the list is empty. `sort_key` overrides the default
    alphabetical ordering of the returned names.
    """
    hostname = workspace_hostname(workspace)
    payload, reason = _http_get_json(
        f"https://{hostname}/api/2.0/serving-endpoints:foundation-models", token
    )
    if payload is None:
        return [], reason

    data = cast(dict, payload) if isinstance(payload, dict) else {}
    endpoints = data.get("endpoints", [])
    out: list[str] = []
    saw_endpoint_without_v2 = False
    for ep in endpoints:
        name = ep.get("name", "")
        entities = ep.get("config", {}).get("served_entities", [])
        api_types: set[str] = set()
        any_v2 = False
        for se in entities:
            fm = se.get("foundation_model", {})
            if fm.get("ai_gateway_v2_supported") is True:
                any_v2 = True
                api_types.update(fm.get("api_types", []))
        if not any_v2 and entities:
            saw_endpoint_without_v2 = True
        if api_type in api_types:
            out.append(name)
    if out:
        return sorted(out, key=sort_key), None
    if not endpoints:
        return [], "foundation-models listing returned no endpoints"
    if saw_endpoint_without_v2:
        return [], (
            f"no endpoint exposes api_type `{api_type}` with "
            "`ai_gateway_v2_supported=true` (workspace has v1-only endpoints)"
        )
    return [], f"no endpoint exposes api_type `{api_type}`"


def _fetch_endpoints_with_api_type(workspace: str, token: str, api_type: str) -> list[str]:
    """Backwards-compatible wrapper that discards the diagnostic reason."""
    endpoints, _ = discover_endpoints_with_api_type(workspace, token, api_type)
    return endpoints


def discover_gemini_models(workspace: str, token: str) -> tuple[list[str], str | None]:
    # Order newest model version first so `default_model()` (which picks the
    # first entry) launches e.g. gemini-3.5-flash rather than gemini-2.5-flash.
    listed, reason = discover_endpoints_with_api_type(
        workspace, token, API_GEMINI_GENERATE_CONTENT, sort_key=model_version_sort_key
    )
    models = [m for m in listed if is_agent_model(m)]
    if listed and not models:
        return [], "the workspace's Gemini endpoints are all image or embedding models"
    return models, reason


def discover_codex_models(workspace: str, token: str) -> tuple[list[str], str | None]:
    # Order newest model version first (like `discover_gemini_models`), so the picker's top choice
    # and default is e.g. gpt-5-4 rather than the alphabetically-first gpt-5.
    return discover_endpoints_with_api_type(
        workspace, token, API_OPENAI_RESPONSES, sort_key=model_version_sort_key
    )


def fetch_gemini_models(workspace: str, token: str) -> list[str]:
    models, _ = discover_gemini_models(workspace, token)
    return models


def fetch_codex_models(workspace: str, token: str) -> list[str]:
    models, _ = discover_codex_models(workspace, token)
    return models


class GatewayProbe(NamedTuple):
    reachable: bool
    detail: str
    resource_available: bool = False
    conclusive: bool = True
    # True when UC refused the listing and Unity Gateway's listing showed the models instead.
    listed_by_gateway: bool = False


_MODEL_SERVICE_PROBE_PAGE_SIZE = 50
_MODEL_SERVICE_PROBE_MAX_PAGES = 20
# The endpoint intermittently returns HTTP 499/504 under load; retry so a transient blip
# doesn't abort a launch. Two retries add about 1 s then 2 s (plus jitter) before giving up.
_MODEL_SERVICE_PROBE_MAX_RETRIES = 2
_MODEL_SERVICE_PROBE_TIMEOUT = 10
_MODEL_SERVICE_EMPTY_DETAIL = (
    "reachable, no accessible model services returned; "
    "check USE CATALOG on system, and USE SCHEMA and EXECUTE on system.ai"
)


@metrics.timed(metrics.MODEL_SERVICE_ACCESS_CHECK_DURATION_MS)
def _probe_model_services(workspace: str, token: str) -> GatewayProbe:
    base = f"{workspace_origin(workspace)}/api/2.1/unity-catalog/model-services"
    page_token: str | None = None
    for page in range(_MODEL_SERVICE_PROBE_MAX_PAGES):
        params: dict[str, object] = {"page_size": _MODEL_SERVICE_PROBE_PAGE_SIZE}
        if page_token:
            params["page_token"] = page_token
        url = f"{base}?{urlencode(params)}"
        # The failure is reported below, once the gateway fallback has decided whether it recovered.
        with metrics.http_failure_reported_by_caller():
            payload, reason = _http_get_json(
                url,
                token,
                timeout=_MODEL_SERVICE_PROBE_TIMEOUT,
                max_retries=_MODEL_SERVICE_PROBE_MAX_RETRIES,
            )
        if payload is None:
            # A token limited to the gateway is refused the UC listing, but configure only needs
            # to know the gateway serves the caller a model; otherwise report the UC reason.
            listed_by_gateway = page == 0 and _listed_by_gateway_after_refusal(
                workspace, token, reason
            )
            if reason:
                metrics.failure(
                    metrics.api_operation(url), reason, continued_with_fallback=listed_by_gateway
                )
            if page > 0:
                return GatewayProbe(True, "reachable", conclusive=False)
            if listed_by_gateway:
                return GatewayProbe(
                    reachable=True,
                    detail="reachable, accessible model service returned",
                    resource_available=True,
                    listed_by_gateway=True,
                )
            return GatewayProbe(False, reason or "unknown error")
        if isinstance(payload, dict) and payload.get("model_services"):
            return GatewayProbe(True, "reachable, accessible model service returned", True)
        page_token = payload.get("next_page_token") if isinstance(payload, dict) else None
        if not page_token:
            return GatewayProbe(True, _MODEL_SERVICE_EMPTY_DETAIL)
    return GatewayProbe(True, "reachable", conclusive=False)


def _raise_unity_gateway_auth_failure(workspace: str, reason: str) -> NoReturn:
    raise RuntimeError(
        f"Databricks rejected the access token for {workspace} ({reason}). "
        f"Try:\n"
        f"  databricks auth logout --host {workspace}\n"
        f"  databricks auth login --host {workspace}"
    )


def _raise_unity_gateway_scope_failure(workspace: str, reason: str) -> NoReturn:
    raise RuntimeError(
        f"The access token for {workspace} is missing an OAuth scope required by the "
        f"Unity Gateway APIs ({reason}). Re-authenticate to mint a token with the needed "
        f"scopes:\n"
        f"  databricks auth login --host {workspace}"
    )


def _raise_model_service_permission_failure(workspace: str, model_service_reason: str) -> NoReturn:
    raise RuntimeError(
        "Databricks Unity Gateway model service access could not be verified on "
        f"{workspace} ({model_service_reason}). Listing Unity Catalog model services requires "
        "USE CATALOG on `system`, and USE SCHEMA and EXECUTE on `system.ai`."
    )


# Probes that returned an accessible model service, keyed by (workspace, token) so a re-login or a
# different credential probes again. `ucode codex` configures once for auto-setup and again on the
# launch path; re-probing a gateway that just answered only gives the flaky listing another chance
# to fail. Failures, empty listings, and inconclusive results are never cached.
_GATEWAY_PROBE_CACHE: dict[tuple[str, str], GatewayProbe] = {}


def clear_gateway_probe_cache() -> None:
    """Forget successful gateway probes (used by tests)."""
    _GATEWAY_PROBE_CACHE.clear()


def probe_unity_gateway_capabilities(workspace: str, token: str) -> GatewayProbe:
    """Return the model service probe, raising if model service access can't be verified."""
    cache_key = (workspace, token)
    cached = _GATEWAY_PROBE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    model_service_probe = _probe_model_services(workspace, token)
    if model_service_probe.resource_available:
        _GATEWAY_PROBE_CACHE[cache_key] = model_service_probe
        if model_service_probe.listed_by_gateway:
            _warn_gateway_listing_used(workspace, token)
    if model_service_probe.reachable:
        # resource_available, reachable-but-empty, and inconclusive are all non-fatal: the
        # caller surfaces the detail as a warning when no accessible model service came back.
        return model_service_probe

    reason = model_service_probe.detail
    if isinstance(reason, WorkspaceSelectionReason):
        raise RuntimeError(reason)
    if looks_like_definitive_auth_failure(reason):
        _raise_unity_gateway_auth_failure(workspace, reason)
    if _looks_like_scope_failure(reason):
        _raise_unity_gateway_scope_failure(workspace, reason)
    if _looks_like_permission_failure(reason):
        _raise_model_service_permission_failure(workspace, reason)

    if _looks_like_transient_failure(reason):
        raise RuntimeError(
            "Could not verify Databricks Unity Gateway on this workspace: the model services "
            f"request failed ({reason}). This is usually transient; retry the command, or pass "
            "--skip-preflight to launch without this check."
        )

    if _is_not_found_reason(reason):
        raise RuntimeError(
            "Databricks Unity Gateway is not enabled on this workspace: model services "
            f"({reason}) are not available. See {UNITY_GATEWAY_DOCS_URL}"
        )
    raise RuntimeError(
        f"Could not verify Databricks Unity Gateway model services on {workspace} "
        f"({reason}). See {UNITY_GATEWAY_DOCS_URL}"
    )


_HTTP_STATUS_REASON_RE = re.compile(r"^HTTP (\d{3})\b")


def _looks_like_transient_failure(reason: str) -> bool:
    """True when a failure reason is one ``_http_get_bytes`` retries (a status in
    ``_HTTP_GET_RETRYABLE_STATUS_CODES`` or a network error), rather than a definitive
    answer about the workspace."""
    if reason.startswith("network error:"):
        return True
    match = _HTTP_STATUS_REASON_RE.match(reason)
    return match is not None and int(match.group(1)) in _HTTP_GET_RETRYABLE_STATUS_CODES


def looks_like_definitive_auth_failure(reason: str) -> bool:
    """True when the token itself is rejected (expired or invalid).

    Matches a 401, an invalid-token 400 (the Unity Gateway's `Invalid Token`), or a
    403 whose body reports an invalid access token (Unity Catalog rejects a stale
    PAT this way, e.g. `HTTP 403 Forbidden: ...Invalid access token...`). A *plain*
    403 with no token-invalid wording is left to the scope and permission routing,
    since it can mean a missing OAuth scope or Unity Catalog grants, not a bad token.
    """
    lowered = reason.lower()
    if "http 401" in lowered:
        return True
    return "invalid token" in lowered or "invalid access token" in lowered


def _looks_like_scope_failure(reason: str) -> bool:
    """True for a 403 that reports the OAuth *token* is missing a required scope.

    Matched to the OAuth-token wording so a PAT's permission 403 -- which
    re-login cannot fix -- is not misrouted to the re-login hint and instead
    falls through to the grant guidance.
    """
    lowered = reason.lower()
    return "http 403" in lowered and "oauth token" in lowered and "required scopes" in lowered


def _looks_like_permission_failure(reason: str) -> bool:
    return "HTTP 403" in reason


def _parse_decimal(value: object) -> Decimal | None:
    if isinstance(value, str) and value.strip():
        try:
            return Decimal(value.strip())
        except InvalidOperation:
            return None
    if isinstance(value, int):
        return Decimal(value)
    return None


# ---------------------------------------------------------------------------
# URL builders (Unity Gateway v2 only — no fallback to /serving-endpoints)
# ---------------------------------------------------------------------------


def build_otel_traces_endpoint(workspace: str) -> str:
    """Return the Unity Gateway OTLP HTTP trace endpoint for ``workspace``."""
    return f"{workspace.rstrip('/')}/ai-gateway/otel/v1/traces"


def build_tool_base_url(tool: str, workspace: str) -> str:
    if tool == "codex":
        return f"{workspace}/ai-gateway/codex/v1"
    if tool == "claude":
        return f"{workspace}/ai-gateway/anthropic"
    if tool in ("gemini", "antigravity"):
        return f"{workspace}/ai-gateway/gemini"
    if tool == "opencode":
        raise RuntimeError(
            "OpenCode has multiple base URLs — use build_opencode_base_urls() instead."
        )
    if tool == "copilot":
        raise RuntimeError(
            "Copilot has multiple base URLs — use build_copilot_base_urls() instead."
        )
    if tool == "pi":
        raise RuntimeError("Pi has multiple base URLs — use build_pi_base_urls() instead.")
    raise RuntimeError(f"Unsupported tool '{tool}'.")


def _fetch_codex_model_catalog(
    workspace: str,
    token: str,
    *,
    source: CodexCatalogSource,
    identifier: str,
) -> dict:
    header_name, kind = source.value
    payload, reason = _http_get_json(
        f"{build_tool_base_url('codex', workspace)}/models",
        token,
        max_retries=2,
        headers={header_name: identifier},
    )
    if reason:
        message = f"Could not discover Codex models for {identifier}: {reason}"
        if _CODEX_CATALOG_ROUTE_DISABLED in reason.lower():
            raise CodexMpsModelCatalogUnavailable(message)
        raise RuntimeError(message)
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        raise RuntimeError(f"{kind} {identifier} returned an invalid Codex model catalog.")
    if not payload["models"]:
        raise CodexModelCatalogEmpty(f"{kind} {identifier} returned no Codex models.")
    return payload


def _anthropic_listing(workspace: str, token: str, **source: str) -> tuple[list[str], str | None]:
    """The Anthropic-catalog models for ``source`` (``provider=`` or ``parent_schema=``), and why
    listing failed. An empty listing is not a failure.
    """
    listing = list_anthropic_model_catalog(workspace, token, **source)
    reason = listing.error_msg
    return listing.model_ids, None if reason == _NO_ANTHROPIC_MODEL_IDS else reason


def _codex_listing(
    workspace: str,
    token: str,
    source: CodexCatalogSource,
    identifier: str,
) -> tuple[list[str], str | None]:
    """The Codex-catalog models for ``identifier``, and why listing failed. An empty listing is
    not a failure.
    """
    try:
        catalog = _fetch_codex_model_catalog(workspace, token, source=source, identifier=identifier)
    except CodexModelCatalogEmpty:
        return [], None
    except RuntimeError as exc:
        return [], str(exc)
    return catalog_slugs(catalog), None


def probe_model_usage(
    workspace: str, token: str, *, harness: str, model: str, provider: str | None, output_limit: int
) -> str | None:
    """Send one billable inference request and return the reason if usage cannot be verified."""
    base = build_tool_base_url(harness, workspace_origin(workspace))
    headers = {MODEL_PROVIDER_SERVICE_HEADER: provider} if provider else {}
    if harness == "claude":
        headers["anthropic-version"] = "2023-06-01"
        body = {
            "model": model,
            "max_tokens": output_limit,
            "messages": [{"role": "user", "content": "Say OK."}],
        }
        path = "/v1/messages"
    elif harness == "codex":
        body = {
            "model": model,
            "max_output_tokens": output_limit,
            "input": "Say OK.",
        }
        path = "/responses"
    else:
        raise ValueError(f"Unsupported probe harness: {harness}")
    payload, reason = _http_post_json(base + path, token, body, headers=headers, timeout=45)
    if reason:
        return reason
    if not isinstance(payload, dict) or not isinstance(payload.get("usage"), dict):
        return "Probe returned no inference usage."
    return None


def list_anthropic_provider_models(
    workspace: str, token: str, service_name: str
) -> tuple[list[str], str | None]:
    return _anthropic_listing(workspace, token, provider=service_name)


# Discovery and launch both ask which of a Messages-translated service's models the gateway serves
# Claude Code, so one listing per service and credential answers both. Only a listing that serves
# a model is kept, so a failed or empty one is asked again.
_MESSAGES_TRANSLATED_MODELS_CACHE: dict[tuple[str, str, str], list[str]] = {}
# Discovery lists these services before the picker opens, and launch before Claude Code starts,
# so a slow gateway mustn't hold either.
MESSAGES_TRANSLATED_LISTING_TIMEOUT = 5.0


def _decode_gateway_model_alias(model_id: str) -> str:
    """The id behind an alias the gateway puts on listed ids that name neither Claude nor
    Anthropic. Only an exact re-encoding is decoded, so a model that merely starts with the
    alias prefix is left alone."""
    original = model_id.removeprefix("anthropic-aigw-").partition("-")[2]
    return original if original and claude_discovery_model_id(original) == model_id else model_id


@metrics.timed(
    metrics.MESSAGES_TRANSLATED_LISTING_DURATION_MS,
    reason_result=True,
    continued_with_fallback=True,
    cache_hit=False,
)
def messages_translated_served_models(
    workspace: str, token: str, service_name: str
) -> tuple[list[str], str | None]:
    """The models the gateway's Anthropic listing serves for ``service_name``, and why listing
    failed. An empty listing is not a failure; a malformed or incomplete one is."""
    key = (workspace, token, service_name)
    cached = _MESSAGES_TRANSLATED_MODELS_CACHE.get(key)
    if cached is not None:
        metrics.annotate(cache_hit=True)
        return list(cached), None
    models, reason = _anthropic_gateway_models_within(
        workspace,
        token,
        {MODEL_PROVIDER_SERVICE_HEADER: service_name},
        MESSAGES_TRANSLATED_LISTING_TIMEOUT,
        f"the listing took over {MESSAGES_TRANSLATED_LISTING_TIMEOUT:g} seconds",
    )
    if reason == _NO_ANTHROPIC_GATEWAY_MODELS:
        reason = None
    # The listing may alias an id and name a model as `<service>.<model>`; targets use the bare id.
    served = list(
        dict.fromkeys(
            _decode_gateway_model_alias(model["id"]).removeprefix(f"{service_name}.")
            for model in models or []
        )
    )
    if served:
        _MESSAGES_TRANSLATED_MODELS_CACHE[key] = served
    return list(served), reason


def claude_translated_targets(
    workspace: str, token: str, service_name: str, service: dict
) -> tuple[list[str], str | None]:
    """The models Claude Code can pin on Messages-translated ``service``: its candidate targets
    the gateway serves, or, for an allow-all service none of whose targets are served, whatever the
    gateway serves. Also returns why listing failed."""
    served, reason = messages_translated_served_models(workspace, token, service_name)
    allowed = [
        target for target in provider_targets_for_tool("claude", service) if target in served
    ]
    return allowed or (served if service.get("allow_all_targets") else []), reason


def list_codex_provider_models(
    workspace: str, token: str, service_name: str
) -> tuple[list[str], str | None]:
    return _codex_listing(workspace, token, CodexCatalogSource.PROVIDER, service_name)


def list_anthropic_schema_models(
    workspace: str, token: str, schema: str
) -> tuple[list[str], str | None]:
    return _anthropic_listing(workspace, token, parent_schema=schema)


def list_codex_schema_models(
    workspace: str, token: str, schema: str
) -> tuple[list[str], str | None]:
    return _codex_listing(workspace, token, CodexCatalogSource.PARENT_SCHEMA, schema)


_ProviderListing = tuple[list[str], str | None]

# Agents whose providers speak both the Anthropic and the OpenAI APIs, so they list every model
# of a Bedrock service rather than one API's.
EVERY_API_PROVIDER_LISTING_TOOLS = frozenset({"copilot", "vscode", "opencode", "kilo", "pi"})


def _unmeasured(listing: Callable[[], _ProviderListing]) -> _ProviderListing:
    with metrics.without_measurement():
        return listing()


def list_provider_service_models(
    workspace: str,
    token: str,
    service_name: str,
    provider_type: str,
    *,
    every_api: bool = False,
) -> tuple[list[str], str | None]:
    """The models the gateway lists for Model Provider Service ``service_name``, and why listing
    failed. An empty listing is not a failure.

    Anthropic-API providers use the Anthropic catalog; other providers use the Codex catalog. A
    Bedrock service's Anthropic catalog has only its Claude models, and its Codex catalog the
    others, so ``every_api``, for an agent that speaks both APIs, lists both. If one of them
    fails, its reason comes back with the other's models, so callers can warn that some are
    missing. A workspace without the Codex catalog route has no others to list, unless there's
    no Claude model either.
    """

    if every_api and provider_type in BEDROCK_PROVIDER_TYPES:
        listings: list[Callable[[], _ProviderListing]] = [
            functools.partial(list_anthropic_provider_models, workspace, token, service_name),
            functools.partial(list_codex_provider_models, workspace, token, service_name),
        ]
        # Each listing runs in a copy of this context, so request headers carry over, detached
        # from the caller's measurement so the two don't relabel it at once.
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [
                pool.submit(contextvars.copy_context().run, _unmeasured, listing)
                for listing in listings
            ]
            # Context.run's result type doesn't reach the Future, so restore it here.
            (claude, claude_reason), (others, others_reason) = [
                cast("_ProviderListing", job.result()) for job in jobs
            ]
        if claude and others_reason and _CODEX_CATALOG_ROUTE_DISABLED in others_reason.lower():
            # A workspace without the Codex catalog route has no other models to list.
            others_reason = None
        reasons = [
            f"{api} listing: {reason}"
            for api, reason in (("Claude", claude_reason), ("other models'", others_reason))
            if reason is not None
        ]
        return [*claude, *others], "; ".join(reasons) or None
    if provider_type in ANTHROPIC_API_PROVIDER_TYPES:
        return list_anthropic_provider_models(workspace, token, service_name)
    return list_codex_provider_models(workspace, token, service_name)


def build_opencode_base_urls(workspace: str) -> dict[str, str]:
    return {
        "anthropic": build_tool_base_url("claude", workspace) + "/v1",
        "gemini": build_tool_base_url("gemini", workspace) + "/v1beta",
        "oss": f"{workspace}/ai-gateway/mlflow/v1",
        "openai": build_tool_base_url("codex", workspace),
    }


def build_pi_base_urls(workspace: str) -> dict[str, str]:
    # Pi speaks each model family's native API dialect to its dedicated gateway
    # path (verified end-to-end). Each `api` type appends its own path suffix:
    #
    # - anthropic-messages       appends `/v1/messages`
    # - openai-responses         appends `/responses`
    # - google-generative-ai     appends `/v1beta/models/{id}:streamGenerateContent`
    # - openai-completions       appends `/chat/completions`
    #
    # So the baseUrls below stop just before the suffix Pi will tack on.
    # Compat flags are applied per provider in agents/pi.py.
    return {
        "claude": build_tool_base_url("claude", workspace),
        "openai": build_tool_base_url("codex", workspace),
        "gemini": build_tool_base_url("gemini", workspace) + "/v1beta",
        "chat": f"{workspace}/ai-gateway/mlflow/v1",
    }


def build_copilot_base_url(workspace: str) -> str:
    # Copilot appends `/responses` or `/chat/completions`; both use this gateway base.
    return f"{workspace}/ai-gateway/mlflow/v1"


def build_shared_base_urls(workspace: str) -> dict[str, str | dict[str, str]]:
    urls: dict[str, str | dict[str, str]] = {
        "codex": build_tool_base_url("codex", workspace),
        "claude": build_tool_base_url("claude", workspace),
        "gemini": build_tool_base_url("gemini", workspace),
        "opencode": build_opencode_base_urls(workspace),
        "copilot": build_copilot_base_url(workspace),
        "pi": build_pi_base_urls(workspace),
        "antigravity": build_tool_base_url("antigravity", workspace),
    }
    return urls
