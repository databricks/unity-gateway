- date: 2026-12-17
- test: `tests/test_codex_owner_contract.py::test_routing_off_makes_no_router_call`
- kind: change detector
- PR: #2513

The test pinned the pre-revision prompt gate through one fixed preset with the
orchestrator flag off. The shared predicate now reads the selected revision's
capability, and those sessions stay unrouted on every existing revision.
`test_prompt_route_revision_off_toggles_make_no_router_calls` covers the
no-router-call contract for both the orchestrator-off and the routing-off
toggles on both agents.
