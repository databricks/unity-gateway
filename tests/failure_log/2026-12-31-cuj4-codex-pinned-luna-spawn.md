- date: 2026-12-31
- test: `tests/e2e_cuj/test_cuj4_smart_routing.py::TestCujSmartRouting::test_smart_router_preset_routes_first_prompt_then_explicit_native_subagent[subagent_orch_v0_router_policies_v3-codex]`
- kind: caught regression
- PR: #2856

Both attempts on main (run 52915164945, 63f33a2e) failed with `('codex', [])`: the child finished, but no routing decision was recorded. The gpt-6-1-sol root had called `spawn_agent` with `model:"system.ai.gpt-6-luna"`, and UG deliberately leaves a named model unrouted. The default Codex orchestrator context is about 5,000 tokens. Codex cuts the middle of an oversized hook output, so the root lost the skill's Codex adapter section ("omit `model`") but still saw the role table's "Codex default: Luna" column. The context header, which Codex always keeps, now states the spawn rule.
