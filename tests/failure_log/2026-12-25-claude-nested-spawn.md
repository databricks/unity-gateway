- date: 2026-12-25
- test: `tests/test_claude_smart_routing_v2.py::test_incident_nested_spawn_is_denied_before_routing`, `tests/test_claude_smart_routing_v2.py::test_incident_router_503_denies_routed_spawn`
- kind: caught regression
- PR: pending

Nested agents could spawn more agents, and failed or expired routing could launch on the session's root model. The hook and mod now deny those spawns. Existing tests that expected fallback or nested routing were updated to cover the new contract.
