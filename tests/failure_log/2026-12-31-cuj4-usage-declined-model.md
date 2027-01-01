- date: 2026-12-31
- test: `tests/e2e_cuj/test_cuj4_smart_routing.py::TestCujSmartRouting::test_smart_router_preset_routes_first_prompt_then_explicit_native_subagent[subagent_orch_v0_router_policies_v3-claude]`
- kind: test bug
- PR: #2857

When the price gate declined the subagent spawn (pick not cheaper than the session), the `/smart-router usage` check still required the declined pick's model in the request history. That model never ran, so the pane never showed it and the wait timed out (scheduled-flaky-tests run 52944697612). Declined decisions no longer count as routed models.
