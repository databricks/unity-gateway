- date: 2026-12-30
- test: `tests/e2e_cuj/test_cuj4_smart_routing.py::TestCujSmartRouting::test_smart_router_preset_routes_first_prompt_then_explicit_native_subagent[subagent_orch_v0_router_policies_v3-claude]`
- kind: test bug
- PR: #2843

The live router sometimes picks the session model (`system.ai.claude-opus-5-5`) for the explicit
subagent request. The price gate then declines the spawn ("Smart Router picked a model that is not
cheaper than this session"), records a `(declined)` decision and the parent does the task itself,
so the test waited 240 seconds for a child that never started. The test now accepts a declined
spawn: the parent must still complete the task, no child may run, and the declined decision must
name the launch recipe.
