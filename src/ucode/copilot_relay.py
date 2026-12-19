"""Loopback relay for GitHub Copilot signed in with the developer's own Copilot seat.

ug's background service runs one of these for every Copilot client on the machine
(:mod:`ucode.copilot_seat_relay`), at ``http://127.0.0.1:<port>/copilot-seat-relay``: Copilot CLI
and VS Code send every Copilot API call there (``COPILOT_API_URL``), and the GitHub Copilot app its
inference (the managed ``copilotInferenceUrl``). Inference, the model catalog and Fusion's model
choice go to the workspace's AI Gateway: the caller's GitHub token stays in ``Authorization`` and a
Databricks token rides the swap header, with the Model Provider Service and the caller's Copilot
API host. Every other Copilot API call goes straight to that Copilot API host with the caller's
own headers. Copilot's OTLP export posts below the same base path: traces go to the gateway's OTel
route with a Databricks token in ``Authorization``, and metrics, which the gateway doesn't take,
get an empty success. Responses are relayed as they arrive, except that a gateway 403 becomes a 400
carrying the gateway's message, because Copilot hides 401 and 403 bodies but shows 400 bodies.

Security invariants:
  - The background service passes it only connections addressed to ``127.0.0.1:<port>``, from no
    browser origin, by processes of the user it runs as. The relay checks the address and origin
    again, and serves only paths below its base path segment (``session_secret``, a fixed name,
    not a secret: the managed settings file that names it is readable by every local user).
  - A Databricks token is added only on the exact gateway routes and the OTel trace route. A
    direct call, GitHub MCP below ``/github-mcp/`` included, carries no Databricks header and goes
    only to a GitHub Copilot API host, without following redirects.
  - Never logs header values or bodies.
"""

from __future__ import annotations

import enum
import hashlib
import hmac
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib import request as urllib_request
from urllib.parse import urlsplit

import httpx

from ucode.gateway_proxy import (
    AI_GATEWAY_TOKEN_HEADER,
    AUTHORIZATION_HEADER,
    HOP_BY_HOP_HEADERS,
    MODEL_PROVIDER_SERVICE_HEADER,
    TokenCache,
    _ProxyHandler,
    _start_proxy,
    log_proxy_diagnostic,
    log_token_refresh_failure,
)
from ucode.os_compatibility import subprocess_cross_os
from ucode.os_compatibility.system_cross_os import windows_system32_dir

GITHUB_COPILOT_API_HOST_HEADER = "x-databricks-github-copilot-api-host"

# Copilot API calls served by AI Gateway, by method and path below the session secret.
GATEWAY_ROUTES: Mapping[tuple[str, str], str] = {
    ("POST", "/chat/completions"): "/ai-gateway/openai/v1/chat/completions",
    ("POST", "/responses"): "/ai-gateway/openai/v1/responses",
    ("POST", "/v1/messages"): "/ai-gateway/anthropic/v1/messages",
    ("GET", "/meta"): "/ai-gateway/github-copilot/v1/meta",
    ("GET", "/models"): "/ai-gateway/v1/models",
    ("POST", "/auto"): "/ai-gateway/github-copilot/v1/auto",
}
# Where Copilot's OTLP exporter posts, below the session secret.
OTEL_PATH = "/ai-gateway/otel"
_OTEL_TRACES_CALL = ("POST", f"{OTEL_PATH}/v1/traces")
_OTEL_METRICS_CALL = ("POST", f"{OTEL_PATH}/v1/metrics")
# A session credential the exporter may send, which must not reach the gateway.
_OTEL_SESSION_CREDENTIAL_HEADER = "x-api-key"
# Headers the relay sets itself, which a launch's added headers can't replace.
_RESERVED_ADDED_HEADERS = frozenset(
    name.lower()
    for name in (
        AI_GATEWAY_TOKEN_HEADER,
        AUTHORIZATION_HEADER,
        MODEL_PROVIDER_SERVICE_HEADER,
        GITHUB_COPILOT_API_HOST_HEADER,
    )
)
# Below the base path: GitHub MCP, which Copilot reaches here through GITHUB_MCP_URL_OVERRIDE and
# the relay sends straight to the caller's Copilot API host below `/mcp/`.
GITHUB_MCP_PATH = "/github-mcp/"

_GITHUB_TOKEN_PREFIXES = ("gho_", "ghu_", "github_pat_", "tid=")
_COPILOT_API_HOST = re.compile(
    r"api(\.(individual|business|enterprise))?\.githubcopilot\.com"
    r"|copilot-api\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.ghe\.com"
)
_DATABRICKS_HEADER_PREFIXES = ("x-databricks-", "databricks-")

_GITHUB_COPILOT_USER_URL = "https://api.github.com/copilot_internal/user"
_GITHUB_LOOKUP_TIMEOUT = httpx.Timeout(10.0)
# A GitHub lookup that failed isn't retried for this long, so every request doesn't wait on it.
_GITHUB_MISS_TTL_S = 60.0
_GITHUB_UNREACHABLE_MISS_TTL_S = 10.0
_GITHUB_ORIGIN = "https://api.github.com/"
_WINDOWS_PROXY_TIMEOUT_S = 10.0
_WINDOWS_PROXY_SCRIPT = (
    f"$u=[Uri]'{_GITHUB_ORIGIN}';$p=[System.Net.WebRequest]::GetSystemWebProxy();"
    "@{Proxy=$p.GetProxy($u).AbsoluteUri;Bypassed=$p.IsBypassed($u)}|ConvertTo-Json -Compress"
)
_NO_COPILOT_HOST_MESSAGE = (
    "Unity Gateway couldn't find your GitHub Copilot API host. Sign in to GitHub "
    "Copilot again, then restart it."
)
_GITHUB_UNREACHABLE_MESSAGE = (
    "Unity Gateway couldn't reach GitHub to find your GitHub Copilot API host. If this machine "
    "reaches GitHub through a proxy, set HTTPS_PROXY (and NO_PROXY for hosts that should bypass "
    "it), then run ug copilot again."
)
_GITHUB_PROXY_AUTH_MESSAGE = (
    "Unity Gateway couldn't reach GitHub to find your GitHub Copilot API host: the proxy requires "
    "authentication. Set HTTPS_PROXY with the proxy's credentials, then run ug copilot again."
)


def copilot_api_host(url: object) -> str | None:
    """The host of ``url`` (a Copilot ``endpoints.api``), or None unless it is one of GitHub's
    Copilot API hosts over HTTPS on the default port."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme != "https"
        or parts.username is not None
        or parts.password is not None
        or port not in (None, 443)
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        return None
    host = parts.hostname or ""
    return host if _COPILOT_API_HOST.fullmatch(host) else None


def _copilot_cache_dir(platform: str, env: Mapping[str, str], home: Path) -> Path:
    # Copilot CLI's copilotCacheHome, in the same order, so the user cache is found where Copilot
    # wrote it (%LOCALAPPDATA%\copilot on Windows).
    if override := env.get("COPILOT_CACHE_HOME"):
        return Path(override)
    if platform == "darwin":
        return home / "Library" / "Caches" / "copilot"
    if platform == "win32":
        local_app_data = env.get("LOCALAPPDATA")
        return Path(local_app_data) / "copilot" if local_app_data else home / ".cache" / "copilot"
    if xdg := env.get("XDG_CACHE_HOME"):
        return Path(xdg) / "copilot"
    return home / ".cache" / "copilot"


def _copilot_user_cache_file() -> Path:
    return _copilot_cache_dir(sys.platform, os.environ, Path.home()) / "copilot-user-cache.json"


def _retrieved_at(entry: Mapping[str, object]) -> float:
    value = entry.get("retrievedAt")
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return float("-inf")


def cached_copilot_api_host(cache_file: Path | None = None) -> str | None:
    """The Copilot API host of the newest entry in Copilot's local user cache, or None."""
    path = cache_file or _copilot_user_cache_file()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    # The file is JSONC: whole-line `//` comments around a JSON object.
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("//")]
    try:
        payload = json.loads("\n".join(lines))
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    # Copilot CLI 1.0.127+ wraps the entries in `copilotUserCache` and nests each GitHub response
    # under `response`; earlier versions keep `endpoints` on top-level entries. Read both.
    wrapped = payload.get("copilotUserCache")
    entries = [*payload.values(), *(wrapped.values() if isinstance(wrapped, dict) else ())]
    best: tuple[float, str] | None = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        response = entry.get("response")
        endpoints = entry.get("endpoints") or (
            response.get("endpoints") if isinstance(response, dict) else None
        )
        host = copilot_api_host(endpoints.get("api")) if isinstance(endpoints, dict) else None
        if host and (best is None or _retrieved_at(entry) > best[0]):
            best = (_retrieved_at(entry), host)
    return best[1] if best else None


class GitHubUnreachableError(Exception):
    """GitHub couldn't be asked for the Copilot API host, and the local cache names none."""

    def __init__(self, *, proxy_auth: bool = False) -> None:
        super().__init__()
        self.proxy_auth = proxy_auth


def _http_proxy_url(proxy: str) -> str | None:
    if "://" not in proxy:
        # httpx and urllib read a scheme-less proxy such as proxy.corp:8080 as plain HTTP.
        proxy = f"http://{proxy}"
    return proxy.rstrip("/") if proxy.startswith(("http://", "https://")) else None


def _ask_windows_system_proxy() -> tuple[str | None, bool]:
    """The .NET system proxy, and whether that answer is definite (a failed probe is not)."""
    # .NET's system proxy evaluates PAC files and auto-detect, which urllib can't.
    powershell = windows_system32_dir() / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    try:
        completed = subprocess_cross_os.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_PROXY_SCRIPT],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=_WINDOWS_PROXY_TIMEOUT_S,
            check=False,
        )
        reply = json.loads(completed.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, False
    if not isinstance(reply, dict):
        return None, False
    if reply.get("Bypassed") is True:
        return None, True
    proxy = reply.get("Proxy")
    if not isinstance(proxy, str) or not proxy or proxy.rstrip("/") == _GITHUB_ORIGIN.rstrip("/"):
        return None, True
    return _http_proxy_url(proxy), True


_WINDOWS_PROXY_RETRY_S = 30.0
_windows_proxy_lock = threading.Lock()
# The last answer, and when it was a failed probe (None once it is definite).
_windows_proxy_memo: tuple[str | None, float | None] | None = None


def _windows_system_proxy() -> str | None:
    global _windows_proxy_memo
    with _windows_proxy_lock:
        if _windows_proxy_memo is not None:
            proxy, failed_at = _windows_proxy_memo
            if failed_at is None or time.monotonic() - failed_at < _WINDOWS_PROXY_RETRY_S:
                return proxy
        proxy, definite = _ask_windows_system_proxy()
        _windows_proxy_memo = (proxy, None if definite else time.monotonic())
        return proxy


def _github_proxy() -> str | None:
    """The proxy for api.github.com: urllib's environment and OS settings (HTTPS_PROXY, else
    ALL_PROXY), honouring NO_PROXY. On Windows with neither set, the .NET system proxy."""
    proxies = urllib_request.getproxies()
    if proxy := proxies.get("https") or proxies.get("all"):
        if urllib_request.proxy_bypass("api.github.com"):
            return None
        return _http_proxy_url(proxy)
    if sys.platform == "win32":
        return _windows_system_proxy()
    return None


class _GitHubMiss(enum.Enum):
    NO_HOST = enum.auto()
    UNREACHABLE = enum.auto()
    PROXY_AUTH = enum.auto()


def _is_tls_failure(exc: BaseException) -> bool:
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, ssl.SSLError):
            return True
        cause = cause.__cause__
    return False


class CopilotHostResolver:
    """Finds the caller's Copilot API host, once per GitHub credential.

    Asks GitHub (``/copilot_internal/user``, which Copilot itself calls on every launch) with the
    caller's own credential. When that isn't possible (a GHE.com account, VS Code's short-lived
    token, GitHub unreachable), it falls back to the newest entry of Copilot's local user cache,
    which Copilot writes before its first Copilot API call. Raises GitHubUnreachableError when
    GitHub couldn't be reached and the cache names no host."""

    def __init__(
        self, *, client: httpx.Client | None = None, cache_file: Path | None = None
    ) -> None:
        self._client = client
        self._cache_file = cache_file
        self._hosts: dict[str, str] = {}
        # Per credential: when GitHub last failed, how, and how long to remember that.
        self._missed: dict[str, tuple[float, _GitHubMiss, float]] = {}
        self._lock = threading.Lock()

    def __call__(self, authorization: str) -> str | None:
        key = hashlib.sha256(authorization.encode()).hexdigest()
        with self._lock:
            known = self._hosts.get(key)
            missed = self._missed.get(key)
        if known:
            return known
        if missed is not None and time.monotonic() - missed[0] < missed[2]:
            return self._answer_from_cache(missed[1], cached_copilot_api_host(self._cache_file))
        answer = self._from_github(authorization)
        if isinstance(answer, str):
            with self._lock:
                self._hosts[key] = answer
                self._missed.pop(key, None)
            return answer
        host = cached_copilot_api_host(self._cache_file)
        # The cache file can hold another account's newest entry, so it is never remembered
        # for this credential; a later GitHub answer can still replace it. A miss the cache
        # answers is only a slow GitHub, so it is not asked again as soon.
        ttl = _GITHUB_MISS_TTL_S if host is not None else _miss_ttl_s(answer)
        with self._lock:
            self._missed[key] = (time.monotonic(), answer, ttl)
        return self._answer_from_cache(answer, host)

    def _from_github(self, authorization: str) -> str | _GitHubMiss:
        """The host GitHub names, or how the lookup missed."""
        if not authorization.startswith(("Bearer gho_", "Bearer ghu_", "Bearer github_pat_")):
            return _GitHubMiss.NO_HOST
        headers = {AUTHORIZATION_HEADER: authorization, "Accept": "application/json"}
        proxy: str | None = None
        try:
            if self._client is not None:
                response = self._client.get(_GITHUB_COPILOT_USER_URL, headers=headers)
            else:
                proxy = _github_proxy()
                # A transport given explicitly skips httpx's environment proxies (already resolved
                # above) but keeps SSL_CERT_FILE / SSL_CERT_DIR.
                with httpx.Client(
                    timeout=_GITHUB_LOOKUP_TIMEOUT,
                    follow_redirects=False,
                    transport=httpx.HTTPTransport(proxy=proxy),
                ) as client:
                    response = client.get(_GITHUB_COPILOT_USER_URL, headers=headers)
        except httpx.TransportError as exc:
            log_proxy_diagnostic(
                "copilot_host_github", error=type(exc).__name__, proxied=proxy is not None
            )
            if _is_proxy_refusal(exc):
                return _GitHubMiss.PROXY_AUTH
            return _GitHubMiss.NO_HOST if _is_tls_failure(exc) else _GitHubMiss.UNREACHABLE
        except httpx.HTTPError:
            return _GitHubMiss.NO_HOST
        if response.status_code == 407:
            return _GitHubMiss.PROXY_AUTH
        if response.status_code != 200:
            return _GitHubMiss.NO_HOST
        try:
            payload = response.json()
        except ValueError:
            return _GitHubMiss.NO_HOST
        endpoints = payload.get("endpoints") if isinstance(payload, dict) else None
        host = copilot_api_host(endpoints.get("api")) if isinstance(endpoints, dict) else None
        return host or _GitHubMiss.NO_HOST

    @staticmethod
    def _answer_from_cache(miss: _GitHubMiss, host: str | None) -> str | None:
        if host is None and miss is not _GitHubMiss.NO_HOST:
            raise GitHubUnreachableError(proxy_auth=miss is _GitHubMiss.PROXY_AUTH)
        return host


def _is_proxy_refusal(exc: httpx.TransportError) -> bool:
    # A CONNECT the proxy refuses with 407 raises here instead of returning a 407 response.
    return isinstance(exc, httpx.ProxyError) and str(exc).startswith("407")


def _miss_ttl_s(miss: _GitHubMiss) -> float:
    return _GITHUB_MISS_TTL_S if miss is _GitHubMiss.NO_HOST else _GITHUB_UNREACHABLE_MISS_TTL_S


def _is_normalized(path: str) -> bool:
    # A fragment would miss the gateway routes and then be dropped on the way upstream. A percent escape
    # would miss them too, and an upstream that decodes it could serve a route the gateway never saw.
    if not path.startswith("/") or "\\" in path or "#" in path or "%" in path:
        return False
    return all(segment not in ("", ".", "..") for segment in path[1:].split("/"))


def _error_body(message: str, source: str | None = None) -> bytes:
    # Readable as both an OpenAI and an Anthropic error, whichever API Copilot called.
    error: dict[str, str] = {"type": "invalid_request_error", "message": message}
    if source:
        error["source"] = source
    return json.dumps({"type": "error", "error": error}).encode()


def _log_direct_request(method: str, path: str) -> None:
    log_proxy_diagnostic("copilot_direct_request", method=method, path=path)


class _CopilotRelayHandler(_ProxyHandler):
    # Set by the server factory.
    session_secret: str
    provider_service: str
    added_headers: Mapping[str, str]
    sign_in_hint: str
    copilot_host: Callable[[str], str | None]
    direct_base_url: Callable[[str], str]
    on_direct_request: Callable[[str, str], None]
    request_headers_adder: Callable[[Any, bytes | None], Mapping[str, str]] | None = None

    _api_host = ""
    _gateway_call = False

    def _handle(self) -> None:
        self._gateway_call = False
        raw_path, _, query = self.path.partition("?")
        if not _is_normalized(raw_path):
            self._reject(404, "This path is not served by the Unity Gateway Copilot relay.")
            return
        port = cast("tuple[str, int]", self.server.server_address)[1]
        if self.headers.get_all("Host") != [f"127.0.0.1:{port}"]:
            self._reject(403, "Requests must be addressed to the Unity Gateway Copilot relay.")
            return
        if self.headers.get("Origin") is not None:
            self._reject(403, "Browser requests are not served by the Unity Gateway Copilot relay.")
            return
        if self.headers.get("Transfer-Encoding") is not None:
            # Bodies are read by Content-Length only; the rest of a chunked body would be read
            # as the next request.
            self._send_json_error(
                411,
                "Unity Gateway's Copilot relay needs a Content-Length on request bodies.",
                close=True,
            )
            self._linger_close()
            return
        call = self._relay_path(raw_path)
        if call is None:
            self._reject(404, "This path is not served by the Unity Gateway Copilot relay.")
            return
        if self.headers.get("Upgrade") is not None or (self.command, call) == ("GET", "/responses"):
            # Copilot retries a refused WebSocket as a plain POST /responses.
            self._reject(426, "WebSockets are not served by the Unity Gateway Copilot relay.")
            return
        suffix = f"?{query}" if query else ""
        if (self.command, call) == _OTEL_METRICS_CALL:
            self._discard()
            return
        if (self.command, call) == _OTEL_TRACES_CALL:
            self.path = call + suffix
            super()._handle()
            return
        authorization = self._github_authorization()
        if authorization is None:
            self._reject(401, "Sign in to GitHub Copilot to use the Unity Gateway Copilot relay.")
            return
        try:
            host = self.copilot_host(authorization)
        except GitHubUnreachableError as exc:
            self._reject(
                400, _GITHUB_PROXY_AUTH_MESSAGE if exc.proxy_auth else _GITHUB_UNREACHABLE_MESSAGE
            )
            return
        if host is None:
            self._reject(400, _NO_COPILOT_HOST_MESSAGE)
            return
        if call.startswith(GITHUB_MCP_PATH):
            self._forward_direct(host, "/mcp/" + call.removeprefix(GITHUB_MCP_PATH) + suffix)
            return
        gateway_path = GATEWAY_ROUTES.get((self.command, call))
        if gateway_path is None:
            self._forward_direct(host, call + suffix)
            return
        self._api_host = host
        self._gateway_call = True
        self.path = gateway_path + suffix
        super()._handle()

    def _linger_close(self) -> None:
        # Send the rejection before discarding in-flight bytes; bound both the work and lifetime.
        deadline = time.monotonic() + 1.0
        remaining = 64 * 1024
        try:
            self.connection.shutdown(socket.SHUT_WR)
            while remaining:
                wait = deadline - time.monotonic()
                if wait <= 0:
                    break
                self.connection.settimeout(wait)
                data = self.connection.recv(min(8192, remaining))
                if not data:
                    break
                remaining -= len(data)
        except OSError:
            pass

    def _relay_path(self, path: str) -> str | None:
        """The Copilot API path below the session secret, or None when the secret is missing."""
        secret, sep, rest = path[1:].partition("/")
        if not sep or not hmac.compare_digest(secret.encode(), self.session_secret.encode()):
            return None
        return f"/{rest}"

    def _github_authorization(self) -> str | None:
        values = self.headers.get_all(AUTHORIZATION_HEADER) or []
        if len(values) != 1:
            return None
        scheme, _, credential = values[0].partition(" ")
        if scheme.lower() != "bearer" or not credential.startswith(_GITHUB_TOKEN_PREFIXES):
            return None
        return f"Bearer {credential}"

    def _databricks_headers(self) -> frozenset[str]:
        return frozenset(
            name.lower()
            for name in self.headers
            if name.lower().startswith(_DATABRICKS_HEADER_PREFIXES)
        )

    def _is_otel_export(self) -> bool:
        return self.path.split("?", 1)[0] == _OTEL_TRACES_CALL[1]

    def _forward_target(self, body: bytes | None) -> tuple[str, frozenset[str], str]:
        if self._is_otel_export():
            strip = self._databricks_headers() | {_OTEL_SESSION_CREDENTIAL_HEADER}
            return AUTHORIZATION_HEADER, strip, "copilot-otel"
        return AI_GATEWAY_TOKEN_HEADER, self._databricks_headers(), "copilot-gateway"

    def _request_headers(self, body: bytes | None) -> Mapping[str, str]:
        if self.request_headers_adder is None:
            return {}
        try:
            return self.request_headers_adder(self.headers, body)
        except Exception as exc:
            # The headers only label the request, so a failure must not cost the request.
            log_proxy_diagnostic("request_headers_failed", error=type(exc).__name__)
            return {}

    def _added_headers(self, body: bytes | None) -> dict[str, str]:
        extra = {
            name: value
            for name, value in self.added_headers.items()
            if name.lower() not in _RESERVED_ADDED_HEADERS
        }
        if self._is_otel_export():
            return extra
        launched = {name.lower() for name in extra}
        per_request = {
            name: value
            for name, value in self._request_headers(body).items()
            if name.lower() not in _RESERVED_ADDED_HEADERS and name.lower() not in launched
        }
        return {
            **extra,
            **per_request,
            MODEL_PROVIDER_SERVICE_HEADER: self.provider_service,
            GITHUB_COPILOT_API_HOST_HEADER: self._api_host,
        }

    def _on_refresh_failure(self, exc: RuntimeError) -> bool:
        self.cache.report_refresh_failure(exc)
        # Copilot hides the body of a 401 or 403, so the hint needs a status it shows.
        self._send_json_error(400, f"Databricks sign-in expired. {self.sign_in_hint}")
        return True

    def _auth_rejection_is_final(self, resp: httpx.Response) -> bool:
        if not self._gateway_call or resp.status_code != 403:
            return False
        return _classify_denial(_denial_bytes(resp)).final

    def _relay_response(self, resp: httpx.Response, **kwargs: Any) -> None:
        if not self._gateway_call or resp.status_code != 403:
            return super()._relay_response(resp, **kwargs)
        denial = _classify_denial(_denial_bytes(resp))
        log_proxy_diagnostic(
            "copilot_gateway_denial", request_id=kwargs.get("diagnostic_id"), source=denial.source
        )
        # Relayed through the base relay as a 400, so the error and byte counts are recorded.
        body = _error_body(denial.message, denial.source)
        denial = httpx.Response(
            400,
            headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
            stream=httpx.ByteStream(body),
        )
        return super()._relay_response(denial, **kwargs)

    def _forward_direct(self, host: str, path: str) -> None:
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length) if length else None
        stripped = HOP_BY_HOP_HEADERS | self._databricks_headers()
        headers = {
            name: value for name, value in self.headers.items() if name.lower() not in stripped
        }
        if not any(name.lower() == "accept-encoding" for name in headers):
            headers["Accept-Encoding"] = "identity"
        self.on_direct_request(self.command, path.split("?", 1)[0])
        # The base relay records metrics from these labels, and only the gateway path sets them.
        self._metric_labels = {"proxy_mode": self.metrics_proxy_mode, "http_method": self.command}
        try:
            with self.client.stream(
                self.command, self.direct_base_url(host) + path, headers=headers, content=body
            ) as resp:
                self._relay_response(resp)
        except (BrokenPipeError, ConnectionResetError):
            return
        except httpx.HTTPError as exc:
            log_proxy_diagnostic("copilot_direct_error", error_type=type(exc).__name__)
            self._send_json_error(502, "GitHub Copilot couldn't be reached.")

    def _drain(self) -> None:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length:
            self.rfile.read(length)

    def _discard(self) -> None:
        self._drain()
        try:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
        except OSError:
            pass

    def _reject(self, status: int, message: str) -> None:
        self._drain()
        self._send_json_error(status, message)

    def _send_json_error(self, status: int, message: str, *, close: bool = False) -> None:
        body = _error_body(message)
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if close:
                # Also makes this handler close the connection after the response.
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass


_GATEWAY_DENIAL_BODY_LIMIT = 64 * 1024
_GENERIC_GATEWAY_DENIAL = "Unity Gateway denied this request. Check your access to the model."
_GITHUB_DENIAL_HINT = (
    "Check your Copilot CLI policy setting at https://github.com/settings/copilot."
)
_GITHUB_MESSAGE_LIMIT = 300
# Databricks error codes of a denial that a fresh token can't change.
_POLICY_ERROR_CODES = frozenset({"PERMISSION_DENIED", "INVALID_PARAMETER_VALUE"})


class _Denial:
    """A 403 from a gateway call, read into the message Copilot shows and where it came from:
    ``gateway`` (a Databricks error body), ``github`` (GitHub's own body, passed through by the
    gateway on the catalog routes) or ``unknown``."""

    __slots__ = ("final", "message", "source")

    def __init__(self, source: str, message: str, *, final: bool) -> None:
        self.source = source
        self.message = message
        self.final = final


def _denial_bytes(resp: httpx.Response) -> bytes | None:
    """The 403 body up to the limit, or None when it is missing, oversized or unreadable."""
    buffer = bytearray()
    try:
        for chunk in resp.iter_bytes():
            buffer.extend(chunk)
            if len(buffer) > _GATEWAY_DENIAL_BODY_LIMIT:
                return None
    except httpx.HTTPError:
        return None
    return bytes(buffer)


def _github_denial(message: str) -> str:
    text = " ".join(message.split())[:_GITHUB_MESSAGE_LIMIT].rstrip(" .")
    return f"GitHub Copilot denied this request: {text}. {_GITHUB_DENIAL_HINT}"


def _classify_denial(body: bytes | None) -> _Denial:
    if not body:
        return _Denial("unknown", _GENERIC_GATEWAY_DENIAL, final=False)
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        message = payload.get("message")
        if not isinstance(message, str) or not message.strip():
            return _Denial("unknown", _GENERIC_GATEWAY_DENIAL, final=False)
        if "error_code" in payload:
            code = payload["error_code"]
            if not isinstance(code, str):
                return _Denial("unknown", _GENERIC_GATEWAY_DENIAL, final=False)
            return _Denial("gateway", message, final=code in _POLICY_ERROR_CODES)
        # GitHub's REST errors are `{"message": ...}` with no error code.
        return _Denial("github", _github_denial(message), final=True)
    try:
        text = body.decode("utf-8").strip()
    except UnicodeDecodeError:
        return _Denial("unknown", _GENERIC_GATEWAY_DENIAL, final=False)
    # The Copilot API answers a policy denial with one line of plain text.
    if text and not text.startswith("<") and "\n" not in text and text.isprintable():
        return _Denial("github", _github_denial(text), final=True)
    return _Denial("unknown", _GENERIC_GATEWAY_DENIAL, final=False)


def _https_base_url(host: str) -> str:
    return f"https://{host}"


def start_copilot_relay_proxy(
    workspace: str,
    token_provider: Callable[[bool], str],
    *,
    session_secret: str,
    provider_service: str,
    sign_in_hint: str,
    added_headers: Mapping[str, str] | None = None,
    request_headers_adder: Callable[[Any, bytes | None], Mapping[str, str]] | None = None,
    copilot_host: Callable[[str], str | None] | None = None,
    direct_base_url: Callable[[str], str] = _https_base_url,
    on_direct_request: Callable[[str, str], None] = _log_direct_request,
    on_refresh_failure: Callable[[BaseException], None] = log_token_refresh_failure,
    port: int = 0,
    handler_type: type[_CopilotRelayHandler] | None = None,
    bind: bool = True,
) -> tuple[ThreadingHTTPServer, TokenCache, httpx.Client]:
    """Start the seat relay for one Copilot session; Copilot's ``COPILOT_API_URL`` is
    ``http://127.0.0.1:<server.server_address[1]>/<session_secret>``, and its OTLP endpoint is that
    URL followed by :data:`OTEL_PATH`.

    ``added_headers`` go on every gateway call and OTel trace export, never on a direct one; they
    can't replace the credential, Model Provider Service or Copilot API host headers.
    :data:`GATEWAY_ROUTES` are the calls AI Gateway serves; every other call goes direct to the
    Copilot API host that ``copilot_host(authorization)`` finds for the caller (a
    :class:`CopilotHostResolver` by default), at ``direct_base_url(host)``.
    ``on_direct_request(method, path)`` sees each direct call's method and path, never its headers
    or body. ``port`` 0 binds an OS-assigned port; any other port fails when it is taken. Without
    ``bind``, ug's background service serves it on its shared ``port``."""
    return _start_proxy(
        workspace,
        token_provider,
        port,
        upstream_path="",
        token_header=AI_GATEWAY_TOKEN_HEADER,
        handler_type=handler_type or _CopilotRelayHandler,
        force_refresh_near_expiry=True,
        fallback_on_bind_error=False,
        handler_attrs={
            "session_secret": session_secret,
            "provider_service": provider_service,
            "added_headers": dict(added_headers or {}),
            "request_headers_adder": (
                staticmethod(request_headers_adder) if request_headers_adder else None
            ),
            "sign_in_hint": sign_in_hint,
            # staticmethod: a plain function on the handler class would bind as a method.
            "copilot_host": staticmethod(copilot_host or CopilotHostResolver()),
            "direct_base_url": staticmethod(direct_base_url),
            "on_direct_request": staticmethod(on_direct_request),
        },
        on_refresh_failure=on_refresh_failure,
        bind=bind,
    )
