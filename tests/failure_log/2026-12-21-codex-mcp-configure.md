- date: 2026-12-21
- test: `tests/integration/test_ug_configure_managed_mcp.py::test_managed_fixture_codex_global_mcp_in_system_config`
- kind: caught regression
- PR: #2611

MCP-only configure checked the protected hook runtime despite routing being off. Hook provisioning now requires the workspace's Codex routing opt-in.
