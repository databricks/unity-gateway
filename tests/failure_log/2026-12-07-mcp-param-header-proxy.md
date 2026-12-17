- date: 2026-12-07
- test: `tests/test_mcp_proxy.py::test_modern_stdio_tool_call_rebuilds_param_header_for_sdk_server`
- kind: caught regression
- PR: #2121

The proxy rebuilt MCP protocol, method, and name headers from a modern stdio envelope but did not
forward `x-mcp-header` tool arguments as `Mcp-Param-*` headers. The real SDK server rejected the
call with `-32020`; the proxy now caches header annotations from `tools/list` and rebuilds those
headers for `tools/call`, which the test verifies against the SDK server.
