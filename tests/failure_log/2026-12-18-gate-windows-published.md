- date: 2026-12-18
- test: `tests/test_published_agent_config.py::TestWindowsPublishedAgentConfig::test_windows_global_configure_rebuilds_claude_and_codex_and_writes_marker`
- kind: caught regression
- PR: #2470

The stacked recipe branch now allows the exact gate module path so Windows published configuration can install it.
