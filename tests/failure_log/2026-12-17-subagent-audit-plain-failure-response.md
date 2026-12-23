- date: 2026-12-17
- test: `tests/test_subagent_audit.py::test_failed_spawn_is_recorded_without_poisoning_later_results`
- kind: caught regression
- PR: #2288

A plain-text `tool_response` on `PostToolUseFailure` was dropped when JSON decoding failed. Failed spawns now retain call identity without copying the response, and the recovery test covers missing and plain-text responses.
