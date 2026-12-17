- date: 2026-11-30
- test: `tests/test_agent_claude.py::TestGatewayModelsCache::test_custom_oauth_tolerates_extra_saved_state`
- kind: caught regression
- PR: #1951

Passing every saved OAuth key as a keyword raised TypeError; launch now uses the existing custom-OAuth token selector.
