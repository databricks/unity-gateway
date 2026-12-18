- date: 2026-12-18
- test: `tests/test_published_agent_config.py::TestWindowsPublishedAgentConfig::test_windows_global_configure_rebuilds_claude_and_codex_and_writes_marker`
- kind: caught regression
- PR: #2470

Windows published configuration failed to install the gate module because its managed target was not allowlisted. The path is now admitted.
