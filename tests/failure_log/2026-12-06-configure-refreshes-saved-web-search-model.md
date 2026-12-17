- date: 2026-12-06
- test: `tests/test_claude_search_discovery.py::test_claude_only_setup_preserves_explicit_search_model`
- kind: change detector
- PR: #2163

`configure_shared_state` now refreshes the saved `web_search_model` from the
discovered codex models when a full-discovery run selects a model. The saved
selection is UG-owned, not a persistent user override. Empty or failed discovery
preserves it, matching a cold skip-discovery launch. The test was renamed to
`test_claude_only_setup_refreshes_saved_search_model` and now asserts the
discovered model is persisted and used by the registered MCP.
