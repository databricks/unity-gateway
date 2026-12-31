- date: 2026-12-21
- test: `tests/test_native_claude_smart_router.py::test_revert_removes_only_unchanged_generated_agents`
- kind: caught regression
- PR: #2625

Windows writes generated Markdown with CRLF. Compare normalized bytes on cleanup so unchanged agents are removed and other edits survive.
