- date: 2026-12-17
- test: `tests/test_smart_routing_config.py::test_routed_effort_acceptance_gates_by_revision_and_overrides`
- kind: change detector
- PR: #2517

The test pinned the retired on-value answering for an unknown selector. The
on-value maps at the launch boundary instead, so that row now asserts no
effort without a recorded revision; the explicit-off override row keeps the
user-facing opt-out, read from the effective environment, and the gate takes
that environment again.
