- date: 2026-12-30
- test: `tests/e2e_cuj/test_cuj4_smart_routing.py::TestCujSmartRouting::test_smart_router_preset_routes_first_prompt_then_explicit_native_subagent[subagent_orch_v0_router_policies_v3-claude]`
- kind: pending investigation
- PR: #2828

Scheduled flaky run 52726959022 failed with `assert bool(routed_requests) == subagent_routed`
(`('claude', [])`). The screen showed "Selecting a model… 8s", then "Smart Router could not route
subagent: routing failed; using the original model". The artifact recorded no routing decision.
The warning collapsed a spawn-budget timeout into "routing failed", so the artifact can't
distinguish a slow router from other failures. The warning now names the timeout. On recurrence,
the TUI screen shows which one it was. Other CUJ 4 failures in the same window (runs 52710319310,
52731592594) are the price-gate decline: the router picked the session's own model ("Defaulting
to baseline").
