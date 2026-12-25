- date: 2026-12-25
- test: `tests/test_claude_smart_routing_v2.py::test_incident_nested_spawn_is_denied_before_routing`
- kind: caught regression
- PR: #2697

Nested agents could spawn more agents while the orchestrator was on. The hook now denies nested Agent and Task calls in that state.
