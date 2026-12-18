- date: 2026-12-18
- test: `tests/integration/test_ug_smart_routing_hooks.py::test_smart_routing_claude_route_subagent_hook`
- kind: change detector
- PR: #2536

The journey hook test pinned the route response's exact key set, so it failed when the response gained the decision id of the written session-log record — the pointer this PR adds whenever the record write succeeds, even when the route kept no explanation summary. Routing is unchanged. Both branches (the exact set and the routed-effort subset bound) now include `decision_id`, and the test asserts the pointer is present.
