- date: 2026-12-15
- test: `tests/test_agent_claude.py::TestClaudeLaunch::test_debug_file_last_nonempty_before_separator`
- kind: caught regression
- PR: #2428

Windows translated the marker's newline in text mode. Open the file in binary mode to preserve LF.
