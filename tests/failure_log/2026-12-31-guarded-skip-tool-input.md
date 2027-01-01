- date: 2026-12-31
- test: `tests/test_claude_smart_routing_v2.py::test_guarded_skip_does_not_retain_unvalidated_tool_input`
- kind: caught regression
- PR: #2775

The skip logger retained unvalidated model and subagent fields, including nested prompt
text, even with an empty task. Pass only the session and tool-use IDs to the logger.
