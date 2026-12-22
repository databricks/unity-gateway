- date: 2026-12-17
- test: `tests/test_mcp.py::TestConfigureClientMcpServer::test_gemini_keeps_proxy`
- kind: change detector
- PR: #2457

The test asserted gemini registers MCP servers through `gemini mcp add` by
stubbing the CLI helpers, with no control over whether a `gemini` binary was
on PATH. Gemini joined the config-writable clients, so on a machine without
its CLI the registration now goes through the direct settings-file write
(the same fallback Claude and Codex already had) and the CLI helpers are
never called. The test now stubs `which` so the CLI path is chosen
deterministically; the fallback's proxy entry is asserted separately in
`TestApplyMcpServerChanges`.
