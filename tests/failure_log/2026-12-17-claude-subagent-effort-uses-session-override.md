- date: 2026-12-17
- test: `tests/test_claude_smart_routing_v2.py::test_claude_subagent_effort_uses_session_override`
- kind: change detector
- PR: #2510

The test pinned a session-control override of `ENABLE_SMART_ROUTING_EFFORT`
reaching a Claude subagent select, and the first-prompt decision staying
without effort. Acceptance now follows the session revision, so the override
moves only the legacy no-selector flag. Deleted: the subagent gate is covered
by the acceptance matrix in `tests/test_smart_routing_effort.py` and the
first-prompt case by its
`test_claude_first_prompt_drops_effort_on_a_capable_revision`.
