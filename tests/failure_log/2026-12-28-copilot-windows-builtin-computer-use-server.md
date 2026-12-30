- date: 2026-12-28
- test: `tests/integration/test_ug_copilot_mcp.py::test_ug_mcp_add_copilot_registers_server_in_copilot_config`
- kind: test bug
- PR: #2743

On Windows, Copilot CLI 1.0.106 lists a built-in MCP server, `computer-use`, that 1.0.91 didn't. The
test expected only the developer's server to be left after `ug revert`. It now ignores servers whose
source is `builtin`; one that ug left behind would still fail it.
