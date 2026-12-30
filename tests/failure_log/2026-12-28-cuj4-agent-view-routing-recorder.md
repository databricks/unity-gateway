- date: 2026-12-28
- test: `tests/e2e_cuj/test_cuj4_smart_routing.py::TestCujSmartRouting::test_claude_agent_view_session_toggle_does_not_disable_sibling`
- kind: test bug
- PR: #2672

Both attempts failed after the routed sibling and the disabled session completed: the test could
not find a tool-capable inference request containing the disabled child's exact delegated prompt.
That inference shape is not needed to check session routing. The test now matches the enabled
session's recorded routing calls and responses to its decisions, and checks that no routing call
occurs during the disabled session's completed task.
