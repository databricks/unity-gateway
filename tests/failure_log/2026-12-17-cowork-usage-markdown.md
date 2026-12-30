- date: 2026-12-17
- test: `tests/native_claude/test_cowork_display.py::test_native_cowork_toggles_attribute_messages_requests`
- kind: caught regression
- PR: #2476

Cowork rendered the terminal-width usage table as Markdown, collapsing spaces and
interpreting underscores as emphasis. The Cowork report now uses the same escaped
Markdown table format as its routing logs while retaining the terminal report for Codex.
