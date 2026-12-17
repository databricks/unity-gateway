- date: 2026-12-17
- test: `tests/test_claude_smart_routing_v2.py::test_prompt_launch_uses_its_own_revision_before_its_session_exists`
- kind: caught regression
- PR: #2475

Before a nested launch creates its controls directory, its inherited revision file belongs to the parent. Pass the launch selection to the prompt predicate instead of reading that parent record. The test consumes a capable child selector while retaining an incapable parent record.
