- date: 2026-12-22
- test: `tests/test_cli.py::TestConfigureAgentsSelection::test_managed_selection_without_enabled_agents_across_scopes`
- kind: test bug
- PR: #2617

The shared agent-selection fixture observed Cursor on the test host. Isolate client discovery so the test covers only its configured agents.
