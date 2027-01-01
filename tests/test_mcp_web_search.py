"""Tests for the web_search stdio MCP server."""

from __future__ import annotations

import http.client
import io
import json
import ssl
import subprocess
import urllib.error
from typing import Any
from unittest.mock import Mock

import pytest

from ucode import databricks, mcp_web_search
from ucode.agents import claude

WS = "https://example.databricks.com"


def _mock_opener(monkeypatch, open_request):
    monkeypatch.setattr(
        mcp_web_search.urllib_request, "build_opener", lambda *_handlers: Mock(open=open_request)
    )


def _drive(requests: list[dict]) -> list[dict]:
    """Run `serve()` over a synthetic stdin and return parsed responses."""
    stdin = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
    stdout = io.StringIO()
    mcp_web_search.serve(stdin=stdin, stdout=stdout)
    out = stdout.getvalue().strip().splitlines()
    return [json.loads(line) for line in out]


class TestInitialize:
    def test_returns_protocol_and_server_info(self):
        responses = _drive([{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}])
        assert len(responses) == 1
        result = responses[0]["result"]
        assert result["protocolVersion"] == mcp_web_search.PROTOCOL_VERSION
        assert result["serverInfo"]["name"] == mcp_web_search.SERVER_NAME
        assert "tools" in result["capabilities"]


class TestNotifications:
    def test_initialized_notification_produces_no_response(self):
        responses = _drive([{"jsonrpc": "2.0", "method": "notifications/initialized"}])
        assert responses == []


class TestToolsList:
    def test_lists_web_search_tool(self):
        responses = _drive([{"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
        tools = responses[0]["result"]["tools"]
        assert len(tools) == 1
        assert tools[0]["name"] == "web_search"
        assert "web" in tools[0]["description"].lower()
        assert tools[0]["inputSchema"]["required"] == ["query"]


class TestToolsCallSuccess:
    def test_unwraps_responses_api_text(self, monkeypatch):
        captured: dict[str, Any] = {}

        def fake_call(query: str) -> dict:
            captured["query"] = query
            return {
                "output": [
                    {
                        "type": "reasoning",
                        "content": [{"type": "output_text", "text": "ignored"}],
                    },
                    {
                        "type": "message",
                        "content": [
                            {"type": "output_text", "text": "Hello,"},
                            {"type": "output_text", "text": " world."},
                        ],
                    },
                ]
            }

        monkeypatch.setattr(mcp_web_search, "_call_responses_api", fake_call)
        responses = _drive(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "web_search", "arguments": {"query": "anthropic news"}},
                }
            ]
        )
        result = responses[0]["result"]
        assert "isError" not in result
        assert result["content"] == [{"type": "text", "text": "Hello,\n world."}]
        assert captured["query"] == "anthropic news"


class TestToolsCallErrors:
    def test_missing_query_returns_tool_error(self, monkeypatch):
        responses = _drive(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "web_search", "arguments": {}},
                }
            ]
        )
        result = responses[0]["result"]
        assert result["isError"] is True
        assert "query" in result["content"][0]["text"].lower()

    def test_http_failure_surfaces_as_tool_error(self, monkeypatch):
        def boom(query: str) -> dict:
            raise RuntimeError("Responses API returned HTTP 500: oops")

        monkeypatch.setattr(mcp_web_search, "_call_responses_api", boom)
        responses = _drive(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "web_search", "arguments": {"query": "anything"}},
                }
            ]
        )
        result = responses[0]["result"]
        assert result["isError"] is True
        assert "HTTP 500" in result["content"][0]["text"]

    def test_empty_response_text_returns_tool_error(self, monkeypatch):
        monkeypatch.setattr(mcp_web_search, "_call_responses_api", lambda q: {"output": []})
        responses = _drive(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "web_search", "arguments": {"query": "x"}},
                }
            ]
        )
        assert responses[0]["result"]["isError"] is True

    def test_unknown_tool_name_returns_protocol_error(self):
        responses = _drive(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "not_a_real_tool", "arguments": {}},
                }
            ]
        )
        assert "error" in responses[0]
        assert responses[0]["error"]["code"] == -32602


class TestDroppedSearchTool:
    """The gateway echoes the tools it ran; a model that can't search gets `tools: []`."""

    @staticmethod
    def _call(monkeypatch, payload: dict) -> dict:
        monkeypatch.setattr(mcp_web_search, "_call_responses_api", lambda q: payload)
        responses = _drive(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "web_search", "arguments": {"query": "latest kernel"}},
                }
            ]
        )
        return responses[0]["result"]

    @staticmethod
    def _answer(**fields: Any) -> dict:
        message = {"type": "message", "content": [{"type": "output_text", "text": "From memory."}]}
        return {"model": "gpt-oss-120b-080525", "output": [message], **fields}

    def test_answer_without_the_search_tool_is_an_error(self, monkeypatch):
        result = self._call(monkeypatch, self._answer(tools=[]))
        assert result["isError"] is True
        assert "From memory." not in result["content"][0]["text"]
        assert "gpt-oss-120b" in result["content"][0]["text"]

    @pytest.mark.parametrize("tool_type", ["web_search", "web_search_preview"])
    def test_answer_with_the_search_tool_is_returned(self, monkeypatch, tool_type):
        result = self._call(monkeypatch, self._answer(tools=[{"type": tool_type}]))
        assert "isError" not in result
        assert result["content"] == [{"type": "text", "text": "From memory."}]


class TestProtocolErrors:
    def test_unknown_method(self):
        responses = _drive([{"jsonrpc": "2.0", "id": 8, "method": "frobnicate"}])
        assert responses[0]["error"]["code"] == -32601

    def test_invalid_json_emits_parse_error(self):
        stdin = io.StringIO("not json\n")
        stdout = io.StringIO()
        mcp_web_search.serve(stdin=stdin, stdout=stdout)
        line = stdout.getvalue().strip()
        payload = json.loads(line)
        assert payload["error"]["code"] == -32700


class TestExtractText:
    def test_concatenates_all_message_text_chunks(self):
        payload = {
            "output": [
                {
                    "type": "message",
                    "content": [
                        {"type": "output_text", "text": "a"},
                        {"type": "other", "text": "skip"},
                        {"type": "output_text", "text": "b"},
                    ],
                }
            ]
        }
        assert mcp_web_search._extract_response_text(payload) == "a\nb"

    def test_skips_non_message_items(self):
        payload = {
            "output": [
                {"type": "reasoning", "content": [{"type": "output_text", "text": "hidden"}]},
            ]
        }
        assert mcp_web_search._extract_response_text(payload) == ""


class TestCallResponsesApi:
    def test_missing_workspace_env(self, monkeypatch):
        monkeypatch.delenv("DATABRICKS_HOST", raising=False)
        monkeypatch.setenv("UCODE_WEB_SEARCH_MODEL", "x")
        with pytest.raises(RuntimeError, match="DATABRICKS_HOST"):
            mcp_web_search._call_responses_api("query")

    def test_missing_model_env(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_HOST", WS)
        monkeypatch.delenv("UCODE_WEB_SEARCH_MODEL", raising=False)
        with pytest.raises(RuntimeError, match="UCODE_WEB_SEARCH_MODEL"):
            mcp_web_search._call_responses_api("query")

    def test_posts_to_responses_endpoint(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_HOST", WS)
        monkeypatch.setenv("UCODE_WEB_SEARCH_MODEL", "databricks-gpt-5")
        monkeypatch.setattr(mcp_web_search, "get_databricks_token", lambda ws, profile=None: "tok")

        captured: dict[str, Any] = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"output": []}).encode("utf-8")

        def fake_urlopen(req, timeout):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["headers"] = dict(req.header_items())
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return FakeResponse()

        _mock_opener(monkeypatch, fake_urlopen)
        mcp_web_search._call_responses_api("hello")

        assert captured["url"] == f"{WS}/ai-gateway/codex/v1/responses"
        assert captured["method"] == "POST"
        assert captured["body"]["model"] == "databricks-gpt-5"
        assert captured["body"]["tools"] == [{"type": "web_search"}]
        assert captured["body"]["input"] == [{"role": "user", "content": "hello"}]
        # urllib lowercases header names in header_items
        auth_header = next(
            v for k, v in captured["headers"].items() if k.lower() == "authorization"
        )
        assert auth_header == "Bearer tok"


class TestConfiguredSearchAuthentication:
    @pytest.fixture(autouse=True)
    def isolated_auth(self, monkeypatch, tmp_path):
        # Only auth/network boundaries are replaced; registration, MCP dispatch, and CLI profile
        # token selection execute normally against config isolated from developer credentials.
        for name in (
            "DATABRICKS_BEARER",
            "DATABRICKS_BEARER_COMMAND",
            "DATABRICKS_CONFIG_PROFILE",
        ):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(tmp_path / "empty-databrickscfg"))
        monkeypatch.setattr(
            databricks, "run", Mock(side_effect=AssertionError("Unexpected CLI auth"))
        )
        self.auth_headers = []

        def search_response(request, timeout):
            self.auth_headers.append(request.get_header("Authorization"))
            return io.BytesIO(
                json.dumps(
                    {
                        "output": [
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "Search result"}],
                            }
                        ]
                    }
                ).encode()
            )

        _mock_opener(monkeypatch, search_response)

    def configure(self, monkeypatch, profile="workspace-profile"):
        entry = claude._web_search_mcp_entry(WS, "search-model", profile)
        for name, value in entry["env"].items():
            monkeypatch.setenv(name, value)
        # Pin the resolved CLI so token acquisition doesn't probe `databricks
        # --version` through the patched `run`; discovery is cached once per
        # process in production, not re-run on every token refresh.
        monkeypatch.setattr(databricks, "databricks_cli_path", lambda: "databricks")

    def search(self):
        return _drive(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "web_search", "arguments": {"query": "query"}},
                }
            ]
        )[0]["result"]

    @pytest.mark.parametrize("profile", ["workspace-profile", "custom-profile"])
    def test_search_refreshes_through_selected_cli_profile(self, monkeypatch, profile):
        self.configure(monkeypatch, profile)
        calls = []

        def cli_token(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(
                command,
                0,
                json.dumps({"access_token": f"token-{len(calls)}", "expires_in": 3600}),
                "",
            )

        monkeypatch.setattr(databricks, "run", cli_token)
        assert self.search() == {"content": [{"type": "text", "text": "Search result"}]}
        # A still-valid token is reused; once forgotten the CLI profile mints a new one.
        assert self.search() == {"content": [{"type": "text", "text": "Search result"}]}
        databricks.clear_databricks_token_cache()
        assert self.search() == {"content": [{"type": "text", "text": "Search result"}]}
        assert self.auth_headers == ["Bearer token-1", "Bearer token-1", "Bearer token-2"]
        assert [command[command.index("--profile") + 1] for command in calls] == [
            profile,
            profile,
        ]

    def test_cli_auth_timeout_returns_tool_error(self, monkeypatch):
        self.configure(monkeypatch, "custom-profile")
        calls = []

        def timed_out(command, **kwargs):
            calls.append((command, kwargs["timeout"]))
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        monkeypatch.setattr(databricks, "run", timed_out)
        result = self.search()
        assert result["isError"] is True
        assert "Failed to acquire Databricks token" in result["content"][0]["text"]
        assert self.auth_headers == []
        # The `auth login --help` probe times out too, so no `--no-browser` re-auth is attempted.
        assert [timeout for _, timeout in calls] == [15, 10]
        assert calls[1][0] == ["databricks", "auth", "login", "--help"]
        token_command = calls[0][0]
        assert token_command[token_command.index("--profile") + 1] == "custom-profile"
        # A timeout is transient, so the next search asks the CLI again rather than a memo.
        self.search()
        assert [timeout for _, timeout in calls] == [15, 10, 15]

    @pytest.mark.parametrize("profile", ["workspace-profile", "custom-profile"])
    def test_profile_auth_preserves_explicit_bearer_override(self, monkeypatch, profile):
        self.configure(monkeypatch, profile)
        monkeypatch.setenv("DATABRICKS_BEARER", "explicit-bearer")
        assert self.search() == {"content": [{"type": "text", "text": "Search result"}]}
        assert self.auth_headers == ["Bearer explicit-bearer"]


class TestCallResponsesApiConnectRetry:
    def _configure(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_HOST", WS)
        monkeypatch.setenv("UCODE_WEB_SEARCH_MODEL", "databricks-gpt-5")
        monkeypatch.setattr(mcp_web_search, "get_databricks_token", lambda ws, profile=None: "tok")

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"output": []}).encode("utf-8")

    def _network(self, monkeypatch, errors, *, send_error=None, header_error=None):
        attempts = []
        writes = []
        sleeps = []
        timeouts = []
        connections = []

        class Socket:
            def sendall(self, data):
                writes.append(data)
                if send_error is not None:
                    raise send_error

            def makefile(self, _mode):
                if header_error is not None:
                    raise header_error
                body = b'{"output": []}'
                return io.BytesIO(
                    b"HTTP/1.1 200 OK\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\n\r\n"
                    + body
                )

            def settimeout(self, timeout):
                timeouts.append(timeout)

            def close(self):
                pass

        def connect(connection):
            attempts.append(connection.timeout)
            connections.append(connection)
            if errors:
                raise errors.pop(0)
            connection.sock = Socket()

        monkeypatch.setattr(http.client.HTTPSConnection, "connect", connect)
        monkeypatch.setattr(mcp_web_search.time, "sleep", sleeps.append)
        return attempts, writes, sleeps, timeouts, connections

    @pytest.mark.parametrize(
        "error",
        [ssl.SSLEOFError("private TLS detail"), ConnectionRefusedError("private address")],
    )
    def test_connect_failure_retries_before_sending_post(self, monkeypatch, capsys, error):
        self._configure(monkeypatch)
        attempts, writes, sleeps, timeouts, _ = self._network(monkeypatch, [error])
        assert mcp_web_search._call_responses_api("hello") == {"output": []}
        assert len(attempts) == 2
        assert attempts == [10.0, 10.0]
        assert sleeps == [0.5]
        assert sum(data.startswith(b"POST ") for data in writes) == 1
        assert sum(b'"tools"' in data for data in writes) == 1
        assert 180 in timeouts
        logged = capsys.readouterr().err
        assert type(error).__name__ in logged
        assert "private" not in logged and "tok" not in logged

    def test_connect_failures_are_capped_at_three_attempts(self, monkeypatch):
        self._configure(monkeypatch)
        attempts, writes, sleeps, _, _ = self._network(
            monkeypatch, [ssl.SSLEOFError("handshake interrupted") for _ in range(3)]
        )
        with pytest.raises(RuntimeError, match="request failed"):
            mcp_web_search._call_responses_api("hello")
        assert len(attempts) == 3
        assert writes == []
        assert sleeps == [0.5, 1.0]

    @pytest.mark.parametrize(
        "error",
        [
            ssl.SSLCertVerificationError("invalid certificate"),
            ConnectionResetError("reset"),
            TimeoutError("connect timed out"),
        ],
    )
    def test_other_establishment_failures_are_not_retried(self, monkeypatch, error):
        self._configure(monkeypatch)
        attempts, writes, sleeps, _, _ = self._network(monkeypatch, [error])
        with pytest.raises(RuntimeError, match="request failed"):
            mcp_web_search._call_responses_api("hello")
        assert len(attempts) == 1
        assert writes == []
        assert sleeps == []

    def test_tls_eof_while_sending_is_not_retried(self, monkeypatch):
        self._configure(monkeypatch)
        attempts, writes, sleeps, _, _ = self._network(
            monkeypatch, [], send_error=ssl.SSLEOFError("POST interrupted")
        )
        with pytest.raises(RuntimeError, match="request failed"):
            mcp_web_search._call_responses_api("hello")
        assert len(attempts) == 1
        assert len(writes) == 1
        assert sleeps == []

    def test_tls_eof_while_reading_headers_is_not_retried(self, monkeypatch):
        self._configure(monkeypatch)
        attempts, writes, sleeps, _, _ = self._network(
            monkeypatch, [], header_error=ssl.SSLEOFError("response headers interrupted")
        )
        with pytest.raises(RuntimeError, match="request failed"):
            mcp_web_search._call_responses_api("hello")
        assert len(attempts) == 1
        assert sum(data.startswith(b"POST ") for data in writes) == 1
        assert sum(b'"tools"' in data for data in writes) == 1
        assert sleeps == []

    @pytest.mark.parametrize("bypass", [False, True])
    def test_https_proxy_and_bypass_are_preserved(self, monkeypatch, bypass):
        self._configure(monkeypatch)
        monkeypatch.setattr(
            mcp_web_search.urllib_request, "getproxies", lambda: {"https": "http://proxy.test:8123"}
        )
        monkeypatch.setattr(mcp_web_search.urllib_request, "proxy_bypass", lambda _host: bypass)
        _, writes, _, _, connections = self._network(monkeypatch, [])
        assert mcp_web_search._call_responses_api("hello") == {"output": []}
        assert connections[0].host == ("example.databricks.com" if bypass else "proxy.test")
        assert connections[0]._tunnel_host == (None if bypass else "example.databricks.com")
        assert sum(data.startswith(b"POST ") for data in writes) == 1

    @pytest.mark.parametrize(
        "error",
        [
            urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer")),
            urllib.error.URLError(TimeoutError("timed out")),
        ],
    )
    def test_post_send_failures_are_not_retried(self, monkeypatch, error):
        self._configure(monkeypatch)
        sleeps: list[float] = []
        monkeypatch.setattr(mcp_web_search.time, "sleep", sleeps.append)
        calls = []

        def fake_urlopen(req, timeout):
            calls.append(req)
            raise error

        _mock_opener(monkeypatch, fake_urlopen)
        with pytest.raises(RuntimeError, match="request failed"):
            mcp_web_search._call_responses_api("hello")
        assert len(calls) == 1
        assert sleeps == []

    @pytest.mark.parametrize("wrapped", [False, True])
    def test_tls_eof_while_reading_response_is_not_retried(self, monkeypatch, wrapped):
        self._configure(monkeypatch)
        requests = []

        class InterruptedResponse(self.FakeResponse):
            def read(self):
                error = ssl.SSLEOFError("response interrupted")
                raise urllib.error.URLError(error) if wrapped else error

        def open_request(request, timeout):
            requests.append(request)
            return InterruptedResponse()

        _mock_opener(monkeypatch, open_request)
        monkeypatch.setattr(mcp_web_search.time, "sleep", lambda _seconds: None)
        with pytest.raises(RuntimeError, match="request failed"):
            mcp_web_search._call_responses_api("hello")
        assert len(requests) == 1

    def test_http_error_is_not_retried(self, monkeypatch):
        self._configure(monkeypatch)
        sleeps: list[float] = []
        monkeypatch.setattr(mcp_web_search.time, "sleep", sleeps.append)
        calls = []

        def fake_urlopen(req, timeout):
            calls.append(req)
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"no"))

        _mock_opener(monkeypatch, fake_urlopen)
        with pytest.raises(RuntimeError, match="HTTP 502"):
            mcp_web_search._call_responses_api("hello")
        assert len(calls) == 1
        assert sleeps == []
