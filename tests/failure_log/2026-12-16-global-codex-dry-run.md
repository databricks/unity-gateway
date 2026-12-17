- date: 2026-12-16
- test: `tests/test_published_agent_config.py::TestWindowsPublishedAgentConfig::test_windows_dry_run_from_file_succeeds`
- kind: caught regression
- PR: #2231

An intermediate implementation required credentials for a dry run. Preview now defers discovery.
