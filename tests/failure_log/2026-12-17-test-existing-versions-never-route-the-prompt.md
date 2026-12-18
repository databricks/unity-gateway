- date: 2026-12-17
- test: `tests/test_codex_owner_contract.py::test_existing_versions_never_route_the_prompt`
- kind: change detector
- PR: #2513

The test kept its own three-version parametrization of the unrouted prompt.
The per-prompt route is revision-scoped, so the same versions parametrize the
replacement. `test_v0_revision_with_a_routing_launch_makes_no_router_call`
covers subagent_orch_v0, the routed_effort_v0 revision and the default savings
v1 on both agents: no router call, no claim, and each agent's standing answer.
