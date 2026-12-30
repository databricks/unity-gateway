- date: 2026-12-22
- test: `tests/test_cli.py::TestConfigureAgentsSelection::test_managed_config_respects_agent_selection`
- kind: test bug
- PR: #2617

The agent-selection fixture depended on the machine's installed MCP clients. Isolate client discovery so an installed Cursor does not change this test's expected reconciliation inputs.
