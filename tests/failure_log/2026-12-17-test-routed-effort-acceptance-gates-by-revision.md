- date: 2026-12-17
- test: `tests/test_smart_routing_config.py::test_routed_effort_acceptance_gates_by_revision_and_overrides`
- kind: change detector
- PR: TBD-registry

The test pinned the two-argument acceptance gate: the retired effort flag
answering for an unknown selector and a session-control off beating a capable
revision. The flag is retired, so acceptance follows the recorded revision
alone — renamed to `test_routed_effort_acceptance_gates_by_revision`, with the
unknown selector asserting no effort and the override rows dropped.
