- date: 2026-12-07
- test: `tests/integration/test_ug_smart_routing_hooks.py::test_codex_routing_toggle_without_children_and_repeated_state`, `tests/integration/test_ug_smart_routing_hooks.py::test_smart_router_skill_turns_codex_subagent_routing_off[subagent_orch_v0]`, `tests/integration/test_ug_smart_routing_hooks.py::test_smart_router_skill_turns_codex_subagent_routing_back_on[subagent_orch_v0]`
- kind: change detector
- PR: #2204

`_toggle_with_skill` pins the session-controls dict that the routing-off toggle
writes; `ROUTER_POLICIES_VERSION` joined `SMART_ROUTING_ENV_KEYS`, so the flag-style
clear now also writes that key to "0". Added the key to the expected dict so the
toggle wait matches the real session-controls content. The toggle semantics the
tests guard are unchanged.
