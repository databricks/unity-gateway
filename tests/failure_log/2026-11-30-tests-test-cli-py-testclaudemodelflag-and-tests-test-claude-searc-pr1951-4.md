- date: 2026-11-30
- test: `tests/test_cli.py::TestClaudeModelFlag` and `tests/test_claude_search_provider.py::test_launch_paths_receive_external_override`
- kind: change detector
- PR: #1951

The new startup HTTP request escaped argument-focused tests' network boundaries; those tests now isolate catalog I/O while preserving model and MCP argument assertions.
