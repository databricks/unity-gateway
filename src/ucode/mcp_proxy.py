"""`ug mcp-proxy`: a stdio MCP server that bridges to a Databricks
streamable-HTTP MCP endpoint, injecting a freshly-minted OAuth bearer.

Every coding agent ucode configures points its Databricks MCP servers at this
one command (``ug mcp-proxy --url <endpoint> --profile <profile>``) as a
local **stdio** server. A lightweight relay (``mcp_proxy_runtime``) connects its
private pipes to a shared local backend (``mcp_proxy_daemon``), which runs the
bridge below independently for each agent connection. The proxy mints a fresh
token from the Databricks CLI profile on **every** upstream HTTP request via an
httpx ``Auth`` hook, so the bearer never goes stale mid-session.

This replaces the previous per-client header auth (static ``Bearer
${OAUTH_TOKEN}``, Claude ``headersHelper``, Cursor literal-token rewrites): one
uniform mechanism, token refresh in a single place, and the proxy is an
invisible implementation detail baked into each client's config.

MCP SDK compatibility (1.x and 2.x). The proxy uses the SDK's *2.x-native* call
shape — ``streamable_http_client(url, http_client=<AsyncClient>)`` — which both
mcp 1.28+ and mcp 2.x export (1.x's older ``streamablehttp_client`` is a thin
deprecated shim over it). mcp 1.x builds on ``httpx``, mcp 2.x on ``httpx2``. We
resolve whichever the installed SDK uses (see ``_httpx``) and build the client
and auth from that, so a single code path works against both — no version cap.
For SDK 2.x, the bridge also supplies the negotiated HTTP protocol header that
the SDK's ClientSession would normally attach. Modern per-request stdio metadata
is mirrored into HTTP version/method/name and declared parameter headers before transport.

Auth failures are terminal and are reported *fast*. When the Databricks CLI
can't mint a token (expired refresh token, logged-out profile), the proxy prints
the CLI's own message to stderr and exits ``AUTH_FAILURE_EXIT_CODE`` rather than
letting the client wait out its MCP startup timeout. Every server registered
against the same profile fails at once in that state, so a silent hang is
especially confusing -- the user needs to be told to re-run
``databricks auth login``.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import sys
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from importlib import import_module
from threading import Lock
from types import ModuleType, TracebackType
from typing import Protocol, Self, TextIO
from urllib.parse import parse_qs, urlsplit

import anyio
from anyio import to_thread
from mcp.client.streamable_http import streamable_http_client
from mcp.server.stdio import stdio_server
from mcp.shared.message import ClientMessageMetadata, SessionMessage

try:
    _mcp_inbound = import_module("mcp.shared.inbound")
except ImportError:  # mcp 1.x does not expose modern HTTP-binding helpers.
    _mcp_inbound = None

if _mcp_inbound is None:
    MCP_METHOD_HEADER = "mcp-method"
    MCP_NAME_HEADER = "mcp-name"
    MCP_PARAM_HEADER_PREFIX = "Mcp-Param-"
    MCP_PROTOCOL_VERSION_HEADER = "mcp-protocol-version"
    NAME_BEARING_METHODS = {
        "tools/call": "name",
        "prompts/get": "name",
        "resources/read": "uri",
    }

    def encode_header_value(value: str) -> str:
        if (
            re.fullmatch(r"[ -~]*", value)
            and value == value.strip()
            and not (value.startswith("=?base64?") and value.endswith("?="))
        ):
            return value
        return f"=?base64?{base64.b64encode(value.encode('utf-8')).decode('ascii')}?="

    def x_mcp_header_map(input_schema: object) -> dict[tuple[str, ...], str]:
        # shortcut: SDK 1.x fallback follows nested properties only; upgrade when it exports this helper.
        headers: dict[tuple[str, ...], str] = {}
        stack: list[tuple[tuple[str, ...], object]] = [((), input_schema)]
        while stack:
            path, node = stack.pop()
            if not isinstance(node, dict):
                continue
            token = node.get("x-mcp-header")
            if path and isinstance(token, str):
                headers[path] = token
            properties = node.get("properties")
            if isinstance(properties, dict):
                stack.extend(
                    ((*path, name), child)
                    for name, child in properties.items()
                    if isinstance(name, str)
                )
        return headers

    def mcp_param_headers(header_map, arguments):
        headers = {}
        for path, token in header_map.items():
            value = arguments
            for key in path:
                if not isinstance(value, dict) or key not in value:
                    value = None
                    break
                value = value[key]
            if value is None or not isinstance(value, str | int | float):
                continue
            try:
                rendered = "true" if value is True else "false" if value is False else str(value)
            except ValueError:
                continue
            headers[f"{MCP_PARAM_HEADER_PREFIX}{token}"] = encode_header_value(rendered)
        return headers
else:
    MCP_METHOD_HEADER = _mcp_inbound.MCP_METHOD_HEADER
    MCP_NAME_HEADER = _mcp_inbound.MCP_NAME_HEADER
    MCP_PARAM_HEADER_PREFIX = _mcp_inbound.MCP_PARAM_HEADER_PREFIX
    MCP_PROTOCOL_VERSION_HEADER = _mcp_inbound.MCP_PROTOCOL_VERSION_HEADER
    NAME_BEARING_METHODS = _mcp_inbound.NAME_BEARING_METHODS
    encode_header_value = _mcp_inbound.encode_header_value
    mcp_param_headers = _mcp_inbound.mcp_param_headers
    x_mcp_header_map = _mcp_inbound.x_mcp_header_map


from mcp.types import (
    InitializeResult,
    JSONRPCError,
    JSONRPCNotification,
    JSONRPCRequest,
    JSONRPCResponse,
)
from pydantic import ValidationError

from ucode.databricks import (
    ensure_pat_bearer,
    get_databricks_token,
    mcp_service_needs_connection_login,
    workspace_origin,
)
from ucode.mcp_connection_login import connection_from_url, run_connection_login
from ucode.telemetry import ucode_user_agent, ug_version
from ucode.ug_headers import ug_headers
from ucode.workspace import workspace_headers

# Exit code used when the proxy cannot continue. MCP clients surface a non-zero
# exit far more usefully than a timeout, so bail out instead of hanging.
AUTH_FAILURE_EXIT_CODE = 2
CONNECTION_AUTH_REQUIRED_ERROR_CODE = -32006
URL_ELICITATION_REQUIRED_ERROR_CODE = -32042
AUTHENTICATE_TOOL_NAME = "authenticate"
TOOLS_REFRESH_TIMEOUT_SECONDS = 5.0
MCP_CLIENT_USER_AGENT_HEADER = "User-Agent"
_HTTP_PRODUCT_CHARACTER = re.compile(r"[^!#$%&'*+.^_`|~0-9A-Za-z-]")
_MAX_CLIENT_PRODUCT_LENGTH = 64


def _client_user_agent(payload: JSONRPCRequest) -> str | None:
    """Return a safe HTTP product for an MCP initialize request's clientInfo."""
    if payload.method != "initialize" or not isinstance(payload.params, dict):
        return None
    client_info = payload.params.get("clientInfo")
    if not isinstance(client_info, dict):
        return None
    name = client_info.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    product = _HTTP_PRODUCT_CHARACTER.sub("_", name.strip()[:_MAX_CLIENT_PRODUCT_LENGTH])
    version = client_info.get("version")
    if isinstance(version, str) and version.strip():
        product += "/" + _HTTP_PRODUCT_CHARACTER.sub(
            "_", version.strip()[:_MAX_CLIENT_PRODUCT_LENGTH]
        )
    return ucode_user_agent(ug_version(), product)


def _httpx() -> ModuleType:
    """Return the httpx module the installed MCP SDK is built on.

    mcp 2.x moved from ``httpx`` to ``httpx2`` and passes an ``AsyncClient`` of
    that flavor into ``streamable_http_client``. We must construct our client and
    ``Auth`` from the *same* module the SDK uses, or the transport rejects it.
    Prefer ``httpx2`` (mcp 2.x) and fall back to ``httpx`` (mcp 1.x)."""
    # Imported dynamically: httpx2 ships only with mcp 2.x, so a static `import
    # httpx2` is unresolvable wherever mcp 1.x is installed. importlib keeps the
    # type checker out of it while the runtime picks the right flavor.
    from importlib import import_module

    try:
        return import_module("httpx2")
    except ImportError:
        return import_module("httpx")


def _json_object(content: bytes) -> dict | None:
    try:
        value = json.loads(content)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _json_rpc_error(content: bytes) -> dict | None:
    """The ``error`` member of a JSON-RPC error body, or ``None`` for any other body."""
    payload = _json_object(content)
    error = payload.get("error") if payload is not None else None
    if (
        not isinstance(error, dict)
        or type(error.get("code")) is not int
        or not isinstance(error.get("message"), str)
    ):
        return None
    return error


def _modern_request_headers(
    message: dict | None,
    tool_header_maps: dict[str, dict[tuple[str, ...], str]] | None = None,
) -> dict[str, str]:
    """Rebuild HTTP-only MCP headers from a modern JSON-RPC envelope."""
    if message is None:
        return {}
    params = message.get("params")
    if not isinstance(params, dict):
        return {}
    meta = params.get("_meta")
    version = (
        meta.get("io.modelcontextprotocol/protocolVersion") if isinstance(meta, dict) else None
    )
    method = message.get("method")
    if (
        not isinstance(version, str)
        or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version)
        or not isinstance(method, str)
        or not re.fullmatch(r"[!-~]+", method)
    ):
        return {}
    headers = {MCP_PROTOCOL_VERSION_HEADER: version, MCP_METHOD_HEADER: method}
    name_key = NAME_BEARING_METHODS.get(method)
    name = params.get(name_key) if name_key is not None else None
    if isinstance(name, str):
        try:
            headers[MCP_NAME_HEADER] = encode_header_value(name)
        except UnicodeEncodeError:
            return headers
    if method == "tools/call" and isinstance(tool_header_maps, dict):
        tool_name = params.get("name")
        arguments = params.get("arguments")
        if isinstance(tool_name, str) and isinstance(arguments, dict):
            headers.update(mcp_param_headers(tool_header_maps.get(tool_name, {}), arguments))
    return headers


def _validated_tool_header_map(schema: object) -> dict[tuple[str, ...], str]:
    """Return only safe, supported parameter-header annotations from a tool schema."""
    if not isinstance(schema, dict):
        return {}
    try:
        headers = x_mcp_header_map(schema)
    except (RecursionError, TypeError, ValueError):
        return {}
    seen: set[str] = set()
    for path, token in headers.items():
        property_schema = schema
        for name in path:
            properties = property_schema.get("properties")
            property_schema = properties.get(name) if isinstance(properties, dict) else None
            if not isinstance(property_schema, dict):
                return {}
        property_type = property_schema.get("type")
        if (
            not isinstance(token, str)
            or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", token)
            or not isinstance(property_type, str)
            or property_type not in {"string", "integer", "boolean"}
            or token.lower() in seen
        ):
            return {}
        seen.add(token.lower())
    return headers


def _gateway_http_client(httpx: ModuleType) -> type:
    """Return an HTTP client that rebuilds MCP routing headers and preserves JSON-RPC errors.

    The gateway pairs some JSON-RPC errors with an HTTP error status: the connection
    sign-in challenge is a 401 carrying a -32006 error whose message names the sign-in
    URL, rate limits are 429, and notification denials are 403. mcp 2.x reads such a
    body, but mcp 1.x raises on the status inside its transport task group, which ends
    the session before the agent sees the error. Answering with the error as an ordinary
    JSON-RPC reply gives both SDK majors 2.x's behavior. ``send`` wraps the auth flow, so
    its tools/call 401 connection-login retry still sees the original status. Modern
    stdio envelopes also lack HTTP-only routing metadata, which ``send`` rebuilds."""

    class _GatewayHttpClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.tool_header_maps: dict[str, dict[tuple[str, ...], str]] = {}

        async def send(self, request, *args, **kwargs):
            message = _json_object(await request.aread()) if request.method == "POST" else None
            if headers := _modern_request_headers(message, self.tool_header_maps):
                # Stdio carries the modern envelope, not ClientSession's HTTP-only metadata.
                # Stamp at the HTTP boundary so both SDK majors retain their transport behavior.
                for key in (
                    MCP_PROTOCOL_VERSION_HEADER,
                    MCP_METHOD_HEADER,
                    MCP_NAME_HEADER,
                ):
                    request.headers.pop(key, None)
                if message is not None and message.get("method") == "tools/call":
                    for key in list(request.headers.keys()):
                        if key.casefold().startswith(MCP_PARAM_HEADER_PREFIX.casefold()):
                            request.headers.pop(key, None)
                request.headers.update(headers)
            response = await super().send(request, *args, **kwargs)
            if (
                response.status_code < 400
                or request.method != "POST"
                or not response.headers.get("content-type", "")
                .lower()
                .startswith("application/json")
            ):
                return response
            try:
                content = await response.aread()
            except BaseException:
                await response.aclose()
                raise
            error = _json_rpc_error(content)
            if error is None or message is None:
                return response
            if message.get("id") is None:
                # A notification has no reply to carry the error; mcp 2.x drops it the same way.
                return httpx.Response(202, request=request)
            # The gateway may send `id: null` when it rejects a request early; use the request's id.
            headers = {"Content-Type": "application/json"}
            if session_id := response.headers.get("mcp-session-id"):
                headers["Mcp-Session-Id"] = session_id
            return httpx.Response(
                200,
                headers=headers,
                json={"jsonrpc": "2.0", "id": message["id"], "error": error},
                request=request,
            )

    return _GatewayHttpClient


class ProxyAuthError(RuntimeError):
    """The proxy could not mint a Databricks token, so it cannot serve requests.

    Kept distinct from a transport error: this one is terminal and actionable
    (the user must re-run `databricks auth login`), so `serve` reports it on
    stderr and exits rather than retrying."""


class ProxyTransportError(RuntimeError):
    """The upstream MCP transport failed or closed unexpectedly."""


class _ReceiveStream[T](Protocol):
    def __aiter__(self) -> AsyncIterator[T]: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool | None: ...


class _SendStream[T](Protocol):
    async def send(self, item: T, /) -> None: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool | None: ...


def _fail_fast(message: str) -> None:
    """Report a terminal proxy failure on stderr and exit non-zero.

    stdout is the MCP wire, so diagnostics must go to stderr — MCP clients
    surface a child's stderr when it fails to start."""
    print(f"ug mcp-proxy: {message}", file=sys.stderr, flush=True)
    raise SystemExit(AUTH_FAILURE_EXIT_CODE)


class _ConnectionLogin:
    """Run automatic login once per proxy session; explicit login may retry."""

    def __init__(
        self,
        url: str,
        workspace: str,
        profile: str | None,
        *,
        use_pat: bool = False,
        token_provider: Callable[[], str] | None = None,
        login_output: TextIO | None = None,
    ) -> None:
        self.url = url
        self.workspace = workspace
        self.profile = profile
        self.connection = None if use_pat else connection_from_url(url)
        self._login_attempted = False
        self._completed = False
        self._lock = Lock()
        self._token_provider = token_provider or (lambda: get_databricks_token(workspace, profile))
        self._login_output = login_output

    def supports_login(self) -> bool:
        """Check connection metadata without opening a browser."""
        if self.connection is None:
            return False
        try:
            token = self._token_provider()
        except RuntimeError:
            return False
        return mcp_service_needs_connection_login(self.workspace, token, self.connection)

    def is_login_url(self, url: str) -> bool:
        if self.connection is None:
            return False
        try:
            parsed = urlsplit(url)
            origin = urlsplit(workspace_origin(self.workspace))
            return (
                parsed.scheme == "https"
                and parsed.netloc.lower() == origin.netloc.lower()
                and parsed.path == "/mcp-service-login"
                and not parsed.fragment
                and parse_qs(parsed.query).get("name") == [self.connection]
            )
        except (ValueError, RuntimeError):
            return False

    def run_if_needed(self) -> bool:
        """Run automatic connection login once, returning whether the connection is ready."""
        return self._run_if_needed(check_service=True, retry=False)

    def authenticate_or_confirm_ready(self) -> bool:
        """Authenticate explicitly, including after earlier success or cancellation."""
        return self._run_if_needed(check_service=False, retry=True)

    def _run_if_needed(self, *, check_service: bool, retry: bool) -> bool:
        with self._lock:
            if self.connection is None:
                return False
            if self._completed and not retry:
                return True
            if check_service and not self.supports_login():
                return False
            if self._login_attempted and not retry:
                return False
            self._login_attempted = True
            self._completed = False
            options = {"stderr": self._login_output} if self._login_output is not None else {}
            ok, detail = run_connection_login(
                self.url, self.workspace, profile=self.profile, **options
            )
            if not ok:
                raise ProxyAuthError(f"connection login for '{self.connection}' failed: {detail}")
            self._completed = True
            return True


def _build_token_auth(
    url: str,
    workspace: str,
    profile: str | None,
    *,
    use_pat: bool = False,
    connection_login: _ConnectionLogin | None = None,
    token_provider: Callable[[], str] | None = None,
):
    """Inject workspace auth; tool-call 401s may trigger connection login.

    Initialization and discovery must never open connector login. Only an actual
    tools/call returning 401 can drive per-user sign-in, once per proxy session.
    JSON-RPC authentication errors are handled by the bridge below.
    """
    httpx = _httpx()
    mint_token: Callable[[], str] = (
        token_provider
        if token_provider is not None
        else lambda: get_databricks_token(workspace, profile)
    )
    # PAT auth has no interactive OAuth to drive, so never treat it as connection-backed.
    connection_login = connection_login or _ConnectionLogin(
        url, workspace, profile, use_pat=use_pat, token_provider=mint_token
    )

    async def _mint(request):
        # get_databricks_token honors the DATABRICKS_BEARER short-circuit and PAT
        # profiles internally. A RuntimeError means the session is dead (expired
        # refresh token, logged-out profile); raising from inside auth_flow would
        # tear through the transport's task group and stall the process, so
        # translate it into a terminal ProxyAuthError.
        try:
            token = await to_thread.run_sync(mint_token)
        except RuntimeError as exc:
            raise ProxyAuthError(str(exc)) from exc
        request.headers["Authorization"] = f"Bearer {token}"

    def _is_unauthorized(response) -> bool:
        return response is not None and response.status_code == 401

    class _DatabricksTokenAuth(httpx.Auth):
        def sync_auth_flow(self, request):
            # The proxy always drives this Auth from an httpx AsyncClient (see `_run`), so only
            # `async_auth_flow` is implemented. Fail loudly on the sync entry point so a future sync
            # client can't silently fall back to httpx's no-op default flow (which skips the bearer)
            # instead of injecting the token.
            raise ProxyAuthError("mcp-proxy auth is async-only; use it with an httpx AsyncClient")
            yield request  # unreachable — present only so httpx treats this as a generator

        async def async_auth_flow(self, request):
            await request.aread()
            await _mint(request)
            response = yield request
            if not _is_unauthorized(response) or use_pat or request.method != "POST":
                return
            try:
                payload = json.loads(request.content)
            except ValueError:
                return
            if (
                not isinstance(payload, dict)
                or payload.get("method") != "tools/call"
                or payload.get("id") is None
            ):
                return
            # Run the blocking browser login off the event loop so the bridge's
            # other pumps aren't starved while the user completes the sign-in.
            if not await to_thread.run_sync(connection_login.run_if_needed):
                return
            await _mint(request)
            yield request

    return _DatabricksTokenAuth()


class _McpBridge:
    """Bridge MCP messages and recover connection authentication failures."""

    def __init__(
        self,
        connection_login: _ConnectionLogin,
        set_client_user_agent: Callable[[str], None] | None = None,
        tool_header_maps: dict[str, dict[tuple[str, ...], str]] | None = None,
    ) -> None:
        self.connection_login = connection_login
        self.set_client_user_agent = set_client_user_agent or (lambda _value: None)
        self.tool_header_maps = tool_header_maps if tool_header_maps is not None else {}
        self.pending_requests: dict[int | str, SessionMessage] = {}
        self.protocol_version: str | None = None
        self.retried_requests: set[int | str] = set()
        self.authentication_required = False
        self.authentication_completed = False
        self.authentication_tool_available = False
        self._upstream_authentication_tool = False
        self._tools_refresh_waiters: list[anyio.Event] = []

    def _is_connection_auth_error(self, payload: JSONRPCResponse | JSONRPCError) -> bool:
        if self.connection_login.connection is None:
            return False
        if isinstance(payload, JSONRPCError):
            if payload.error.code == CONNECTION_AUTH_REQUIRED_ERROR_CODE:
                return True
            if payload.error.code != URL_ELICITATION_REQUIRED_ERROR_CODE:
                return False
            data = payload.error.data
            elicitations = data.get("elicitations") if isinstance(data, dict) else None
            # Mixed challenges may include policy approval that login must not replace.
            return (
                isinstance(elicitations, list)
                and bool(elicitations)
                and all(
                    isinstance(item, dict)
                    and item.get("mode") == "url"
                    and isinstance(item.get("url"), str)
                    and self.connection_login.is_login_url(item["url"])
                    for item in elicitations
                )
            )
        if payload.result.get("isError") is not True:
            return False
        content = payload.result.get("content")
        if not isinstance(content, list):
            return False
        return any(
            self.connection_login.is_login_url(url.rstrip(".,;)"))
            for item in content
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
            for url in re.findall(r"https://[^\s<>\"'`]+", item["text"])
        )

    def _authentication_tool(self) -> dict:
        connection = self.connection_login.connection or "this service"
        sign_in_requirement = (
            "Sign-in is required to discover this connector's tools. "
            "Call this tool to sign in before retrying discovery. "
            if self.authentication_required
            else ""
        )
        return {
            "name": AUTHENTICATE_TOOL_NAME,
            "description": (
                f"{sign_in_requirement}Sign in to the Unity Gateway {connection} connection. "
                "Call this when the user "
                "requests this service and its tools report missing or expired sign-in, or "
                "authentication is required to discover its tools. For an access denial, "
                "including an IP-address denial, try sign-in once before recommending "
                "administrator or network changes. If the denial persists after sign-in and "
                "retry, report the original error and stop retrying authentication. Do not use "
                "this for other generic tool failures. After sign-in, "
                "immediately retry the user's original request in the same turn using the newly "
                "available tools; do not ask the user to send another message."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        }

    def _authentication_tool_list_response(self, request_id: int | str) -> SessionMessage:
        return SessionMessage(
            JSONRPCResponse(
                jsonrpc="2.0",
                id=request_id,
                result={"tools": [self._authentication_tool()]},
            )
        )

    async def _with_authentication_tool(
        self, message: SessionMessage, request: JSONRPCRequest | None
    ) -> SessionMessage:
        payload = message.message
        if not isinstance(payload, JSONRPCResponse):
            return message
        tools = payload.result.get("tools")
        if not isinstance(tools, list):
            return message
        self.authentication_required = False
        if (
            request is None
            or not isinstance(request.params, dict)
            or not request.params.get("cursor")
        ):
            self._upstream_authentication_tool = False
        if any(
            isinstance(tool, dict) and tool.get("name") == AUTHENTICATE_TOOL_NAME for tool in tools
        ):
            self._upstream_authentication_tool = True
            self.authentication_tool_available = False
        if self._upstream_authentication_tool or payload.result.get("nextCursor"):
            return message
        if not await to_thread.run_sync(self.connection_login.supports_login):
            return message
        self.authentication_tool_available = True
        return SessionMessage(
            JSONRPCResponse(
                jsonrpc="2.0",
                id=payload.id,
                result={**payload.result, "tools": [*tools, self._authentication_tool()]},
            ),
            metadata=message.metadata,
        )

    async def _send_tool_list_response(
        self,
        message: SessionMessage,
        client: _SendStream[SessionMessage],
        request: JSONRPCRequest | None = None,
    ) -> None:
        payload = message.message
        if (
            isinstance(payload, (JSONRPCResponse, JSONRPCError))
            and payload.id is not None
            and self._is_connection_auth_error(payload)
            and not self._upstream_authentication_tool
        ):
            connection_error = (
                isinstance(payload, JSONRPCError)
                and payload.error.code == CONNECTION_AUTH_REQUIRED_ERROR_CODE
            )
            if not connection_error and not await to_thread.run_sync(
                self.connection_login.supports_login
            ):
                await client.send(message)
                return
            self.authentication_required = True
            self.authentication_completed = False
            self.authentication_tool_available = True
            response = self._authentication_tool_list_response(payload.id)
            response.metadata = message.metadata
            await client.send(response)
            self._mark_tools_refreshed()
            return
        await client.send(await self._with_authentication_tool(message, request))
        if isinstance(payload, JSONRPCResponse) and self.authentication_completed:
            self._mark_tools_refreshed()

    @staticmethod
    def _with_tool_list_changes(
        message: SessionMessage,
        original: SessionMessage | None,
    ) -> SessionMessage:
        payload = message.message
        request = original.message if original is not None else None
        if (
            not isinstance(payload, JSONRPCResponse)
            or not isinstance(request, JSONRPCRequest)
            or request.method != "initialize"
        ):
            return message

        result = dict(payload.result)
        capabilities = dict(result.get("capabilities") or {})
        tools = dict(capabilities.get("tools") or {})
        tools["listChanged"] = True
        capabilities["tools"] = tools
        result["capabilities"] = capabilities
        return SessionMessage(
            JSONRPCResponse(jsonrpc="2.0", id=payload.id, result=result),
            metadata=message.metadata,
        )

    def _mark_tools_refreshed(self) -> None:
        waiters, self._tools_refresh_waiters = self._tools_refresh_waiters, []
        for waiter in waiters:
            waiter.set()

    async def _handle_authentication_tool(
        self,
        request_id: int | str,
        client: _SendStream[SessionMessage],
    ) -> None:
        try:
            authenticated = await to_thread.run_sync(
                self.connection_login.authenticate_or_confirm_ready
            )
        except ProxyAuthError as exc:
            result = {
                "content": [{"type": "text", "text": str(exc)}],
                "isError": True,
            }
        else:
            if not authenticated:
                result = {
                    "content": [
                        {
                            "type": "text",
                            "text": "Authentication did not complete. Retry this tool after sign-in.",
                        }
                    ],
                    "isError": True,
                }
            else:
                self.authentication_required = False
                self.authentication_completed = True
                refreshed = anyio.Event()
                self._tools_refresh_waiters.append(refreshed)
                await client.send(
                    SessionMessage(
                        JSONRPCNotification(
                            jsonrpc="2.0",
                            method="notifications/tools/list_changed",
                        )
                    )
                )
                with anyio.move_on_after(TOOLS_REFRESH_TIMEOUT_SECONDS) as scope:
                    await refreshed.wait()
                if self.authentication_required:
                    text = (
                        "Sign-in finished, but this service still requires authentication. "
                        "Retry the authenticate tool to sign in again."
                    )
                elif scope.cancel_called:
                    if refreshed in self._tools_refresh_waiters:
                        self._tools_refresh_waiters.remove(refreshed)
                    text = (
                        "Authentication complete, but the tool list did not refresh before the "
                        "timeout. Retry the user's original request now. If its tools are still "
                        "unavailable, tell the user to start a new session."
                    )
                else:
                    text = (
                        "Authentication complete. Retry the user's original request now in this "
                        "same turn using the newly available tools. Do not ask the user to send "
                        "another message."
                    )
                result = {
                    "content": [{"type": "text", "text": text}],
                    "isError": self.authentication_required,
                }

        await client.send(
            SessionMessage(JSONRPCResponse(jsonrpc="2.0", id=request_id, result=result))
        )

    async def _authenticate_and_retry(
        self,
        request_id: int | str,
        original: SessionMessage,
        auth_error: SessionMessage,
        client: _SendStream[SessionMessage],
        upstream: _SendStream[SessionMessage],
    ) -> None:
        try:
            authenticated = await to_thread.run_sync(self.connection_login.run_if_needed)
        except ProxyAuthError:
            authenticated = False
        if authenticated:
            await upstream.send(original)
            return
        self.pending_requests.pop(request_id, None)
        self.retried_requests.discard(request_id)
        await client.send(auth_error)

    async def pump_client(
        self,
        source: _ReceiveStream[SessionMessage | Exception],
        dest: _SendStream[SessionMessage],
        client: _SendStream[SessionMessage] | None = None,
    ) -> None:
        async with source, dest:
            async with anyio.create_task_group() as tg:
                async for message in source:
                    if isinstance(message, Exception):
                        detail = " ".join(str(message).split()) or type(message).__name__
                        raise ProxyTransportError(
                            f"client MCP transport failed: {detail}"
                        ) from message
                    payload = message.message
                    if isinstance(payload, JSONRPCRequest) and payload.method == "initialize":
                        self.protocol_version = None
                        self.tool_header_maps.clear()
                    elif self.protocol_version and hasattr(ClientMessageMetadata, "headers"):
                        # MCP 2.x delegates negotiated HTTP headers to its session layer.
                        metadata = message.metadata or ClientMessageMetadata()
                        if isinstance(metadata, ClientMessageMetadata):
                            message = replace(
                                message,
                                metadata=replace(
                                    metadata,
                                    headers={
                                        **{
                                            key: value
                                            for key, value in (metadata.headers or {}).items()
                                            if key.casefold() != "mcp-protocol-version"
                                        },
                                        "mcp-protocol-version": self.protocol_version,
                                    },
                                ),
                            )
                    if isinstance(payload, JSONRPCRequest):
                        client_user_agent = _client_user_agent(payload)
                        if client_user_agent is not None:
                            self.set_client_user_agent(client_user_agent)
                        if (
                            client is not None
                            and (self.authentication_required or self.authentication_tool_available)
                            and not self._upstream_authentication_tool
                            and payload.method == "tools/call"
                            and isinstance(payload.params, dict)
                            and payload.params.get("name") == AUTHENTICATE_TOOL_NAME
                        ):
                            tg.start_soon(
                                self._handle_authentication_tool,
                                payload.id,
                                client,
                            )
                            continue
                        self.pending_requests[payload.id] = message
                    await dest.send(message)

    async def pump_upstream(
        self,
        source: _ReceiveStream[SessionMessage | Exception],
        dest: _SendStream[SessionMessage],
        upstream: _SendStream[SessionMessage],
    ) -> None:
        async with source, dest:
            async with anyio.create_task_group() as tg:
                async for message in source:
                    if isinstance(message, Exception):
                        detail = " ".join(str(message).split()) or type(message).__name__
                        raise ProxyTransportError(
                            f"upstream MCP transport failed: {detail}"
                        ) from message

                    payload = message.message
                    if (
                        isinstance(payload, JSONRPCNotification)
                        and payload.method == "notifications/tools/list_changed"
                    ):
                        self.tool_header_maps.clear()
                    original = None
                    if isinstance(payload, (JSONRPCResponse, JSONRPCError)):
                        original = self.pending_requests.get(payload.id)
                    if (
                        isinstance(payload, JSONRPCResponse)
                        and original is not None
                        and isinstance(original.message, JSONRPCRequest)
                        and original.message.method == "initialize"
                    ):
                        self.tool_header_maps.clear()
                        try:
                            initialized = InitializeResult.model_validate(payload.result)
                        except ValidationError:
                            pass
                        else:
                            version = initialized.model_dump(by_alias=True)["protocolVersion"]
                            if isinstance(version, str) and re.fullmatch(
                                r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version
                            ):
                                self.protocol_version = version
                    if self.connection_login.connection is not None:
                        message = self._with_tool_list_changes(message, original)
                    payload = message.message
                    if isinstance(payload, (JSONRPCResponse, JSONRPCError)):
                        request_id = payload.id
                        request = original.message if original is not None else None
                        if (
                            isinstance(request, JSONRPCRequest)
                            and request_id is not None
                            and request.method == "tools/call"
                            and not self._upstream_authentication_tool
                            and request_id not in self.retried_requests
                            and self._is_connection_auth_error(payload)
                        ):
                            self.retried_requests.add(request_id)
                            tg.start_soon(
                                self._authenticate_and_retry,
                                request_id,
                                original,
                                message,
                                dest,
                                upstream,
                            )
                            continue

                    if isinstance(payload, (JSONRPCResponse, JSONRPCError)):
                        self.pending_requests.pop(payload.id, None)
                        self.retried_requests.discard(payload.id)
                    request = original.message if original is not None else None
                    if (
                        isinstance(payload, (JSONRPCResponse, JSONRPCError))
                        and isinstance(request, JSONRPCRequest)
                        and request.method == "tools/list"
                    ):
                        if isinstance(payload, JSONRPCResponse):
                            if not isinstance(request.params, dict) or not request.params.get(
                                "cursor"
                            ):
                                self.tool_header_maps.clear()
                            tools = payload.result.get("tools")
                            if isinstance(tools, list):
                                for tool in tools:
                                    if not isinstance(tool, dict) or not isinstance(
                                        tool.get("name"), str
                                    ):
                                        continue
                                    name = tool["name"]
                                    schema = tool.get("inputSchema")
                                    header_map = _validated_tool_header_map(schema)
                                    if header_map:
                                        self.tool_header_maps[name] = header_map
                                    else:
                                        self.tool_header_maps.pop(name, None)
                        tg.start_soon(self._send_tool_list_response, message, dest, request)
                        continue
                    await dest.send(message)
        raise ProxyTransportError("upstream MCP transport closed unexpectedly")


async def _run(
    url: str,
    workspace: str,
    profile: str | None,
    use_pat: bool = False,
    *,
    stdin: anyio.AsyncFile[str] | None = None,
    stdout: anyio.AsyncFile[str] | None = None,
    token_provider: Callable[[], str] | None = None,
    login_output: TextIO | None = None,
    diagnostic: Callable[[str, dict], None] | None = None,
) -> None:
    httpx = _httpx()
    connection_login = _ConnectionLogin(
        url,
        workspace,
        profile,
        use_pat=use_pat,
        token_provider=token_provider,
        login_output=login_output,
    )
    auth = _build_token_auth(
        url,
        workspace,
        profile,
        use_pat=use_pat,
        connection_login=connection_login,
        token_provider=token_provider,
    )
    # 2.x-native shape: hand the transport a pre-built AsyncClient carrying our
    # per-request auth. Works on mcp 1.28+ and 2.x; `streamable_http_client`
    # yields a (read, write) pair in both.
    extra_headers = ug_headers()
    explicit_user_agent = any(key.casefold() == "user-agent" for key in extra_headers)

    async def record_request(request):
        assert diagnostic is not None
        previous_trace = request.extensions.get("trace")
        if getattr(previous_trace, "_ucode_mcp_diagnostic", None) is diagnostic:
            return
        request_id = secrets.token_hex(8)
        started = time.monotonic()
        method = request.method if request.method in {"GET", "POST", "DELETE"} else "OTHER"
        diagnostic("request_start", {"request_id": request_id, "method": method})

        async def trace(phase, info):
            if previous_trace is not None:
                await previous_trace(phase, info)
            if not phase.endswith(
                (
                    "connect_tcp.started",
                    "connect_tcp.complete",
                    "connect_tcp.failed",
                    "start_tls.started",
                    "start_tls.complete",
                    "start_tls.failed",
                    "send_request_headers.started",
                    "send_request_headers.complete",
                    "send_request_headers.failed",
                    "send_request_body.started",
                    "send_request_body.complete",
                    "send_request_body.failed",
                    "receive_response_headers.started",
                    "receive_response_headers.complete",
                    "receive_response_headers.failed",
                    "receive_response_body.started",
                    "receive_response_body.complete",
                    "receive_response_body.failed",
                    "response_closed.started",
                    "response_closed.complete",
                    "response_closed.failed",
                )
            ):
                return
            fields = {
                "request_id": request_id,
                "phase": phase,
                "elapsed_ms": round((time.monotonic() - started) * 1000),
            }
            if phase.endswith(".failed") and isinstance(info.get("exception"), BaseException):
                fields["error_type"] = type(info["exception"]).__name__
            if phase.endswith("receive_response_headers.complete"):
                response = info.get("return_value")
                if isinstance(response, tuple) and len(response) > 1 and type(response[1]) is int:
                    fields["status"] = response[1]
            diagnostic("transport", fields)

        trace.__dict__["_ucode_mcp_diagnostic"] = diagnostic
        request.extensions["trace"] = trace

    async with _gateway_http_client(httpx)(
        auth=auth,
        headers={**extra_headers, **workspace_headers(url)},
        **({"event_hooks": {"request": [record_request]}} if diagnostic is not None else {}),
        timeout=httpx.Timeout(
            connect=30.0,
            read=300.0,
            write=30.0,
            pool=30.0,
        ),
    ) as http_client:
        async with streamable_http_client(url, http_client=http_client) as streams:
            # mcp 1.x yields (read, write, get_session_id); mcp 2.x drops the
            # trailing callback and yields (read, write). Take the first two
            # positionally so both arities work — we don't use get_session_id.
            http_read, http_write = streams[0], streams[1]
            async with stdio_server(stdin=stdin, stdout=stdout) as (stdio_read, stdio_write):
                # Bidirectional bridge: client stdin -> Databricks, Databricks -> client stdout.
                bridge = _McpBridge(
                    connection_login,
                    None
                    if explicit_user_agent
                    else lambda value: http_client.headers.__setitem__(
                        MCP_CLIENT_USER_AGENT_HEADER, value
                    ),
                    http_client.tool_header_maps,
                )
                async with anyio.create_task_group() as tg:
                    tg.start_soon(bridge.pump_upstream, http_read, stdio_write, http_write)
                    await bridge.pump_client(stdio_read, http_write, stdio_write)
                    tg.cancel_scope.cancel()


def _preflight_token(workspace: str, profile: str | None) -> None:
    """Verify a Databricks token can be minted before opening the bridge.

    Raises ``RuntimeError`` (with the CLI's own message) when auth is dead. This
    is a plain synchronous call: ``get_databricks_token`` already bounds itself
    with subprocess timeouts, so it returns or fails on its own — the point here
    is only to *locate* the failure before the transport starts, where it can be
    reported instead of stalling the session."""
    get_databricks_token(workspace, profile)


def _unwrap_proxy_error(exc: BaseException) -> ProxyAuthError | ProxyTransportError | None:
    """Find a known proxy error in an exception (or ExceptionGroup) tree.

    anyio task groups wrap failures in ExceptionGroups, so failures raised
    inside the transport arrive nested rather than as themselves."""
    if isinstance(exc, (ProxyAuthError, ProxyTransportError)):
        return exc
    if isinstance(exc, _httpx().HTTPStatusError):
        # mcp 1.x raises this for an error status without a JSON-RPC body. Report only the
        # status: the exception text carries the full request URL.
        status = f"{exc.response.status_code} {exc.response.reason_phrase}".strip()
        return ProxyTransportError(f"the MCP server returned HTTP {status}")
    for nested in getattr(exc, "exceptions", ()) or ():
        found = _unwrap_proxy_error(nested)
        if found is not None:
            return found
    return None


def serve(url: str, workspace: str, profile: str | None = None, *, use_pat: bool = False) -> None:
    """Run the stdio<->streamable-HTTP MCP proxy until the client closes stdin.

    Authentication is checked up front: a dead profile is a terminal condition,
    and failing here (fast, with the CLI's own message) is far better than
    letting the client wait out its MCP startup timeout with no explanation.

    ``use_pat`` selects static personal-access-token auth: ``databricks auth
    token`` only reads OAuth caches, so a PAT profile's token must be exported as
    ``DATABRICKS_BEARER`` first (``ensure_pat_bearer``) — then every per-request
    mint takes that short-circuit. OAuth needs no such step."""
    if use_pat and not ensure_pat_bearer(profile):
        _fail_fast(
            "--use-pat is set but no personal access token was found for profile "
            f"'{profile or '<none>'}' in ~/.databrickscfg (expected auth_type = pat). "
            "Set DATABRICKS_BEARER, or reconfigure the profile."
        )

    # The per-connection sign-in is NOT driven before opening the bridge. The
    # bridge starts first and drives login only when this service reports missing
    # connection auth, via HTTP 401, MCP auth errors, or a service-scoped login URL. Services whose
    # connections are already authenticated, and services such as web search that
    # need no connection, never open a browser.

    # Pre-flight the token before opening the bridge. Without this, the first
    # token failure surfaces from inside the transport's task group, where it can
    # stall the process instead of erroring out.
    try:
        _preflight_token(workspace, profile)
    except RuntimeError as exc:
        _fail_fast(str(exc))

    try:
        anyio.run(_run, url, workspace, profile, use_pat)
    except BaseException as exc:  # noqa: BLE001 - re-raised unless it's a known proxy failure
        # Errors raised inside the transport arrive wrapped by its task group.
        # Report expected auth/transport failures without hiding programming bugs.
        proxy_error = _unwrap_proxy_error(exc)
        if proxy_error is None:
            raise
        _fail_fast(str(proxy_error))


__all__ = ["AUTH_FAILURE_EXIT_CODE", "ProxyAuthError", "ProxyTransportError", "serve"]
