- date: 2026-12-06
- test: `tests/test_claude_gateway_catalog_reuse.py::test_cli_launch_threads_catalog_to_claude`
- kind: test bug
- PR: #2175

The loopback assertion treated HTTP header names as case-sensitive. The test now compares names case-insensitively, as HTTP requires.
