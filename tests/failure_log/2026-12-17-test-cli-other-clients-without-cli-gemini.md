- date: 2026-12-17
- test: `tests/test_cli.py::TestConfigureAgentsForMcp::test_other_clients_without_cli_still_fail_before_prompt`
- kind: change detector
- PR: #2457

The test used Gemini as the client that must fail `ug mcp add --agents`
without its CLI. Gemini joined the config-writable clients, so with no CLI
its user MCP config is written directly and it is accepted instead — the
intended behavior change. The test now uses GitHub Copilot, which still
needs its CLI, and a sibling test asserts Gemini is accepted without it.
