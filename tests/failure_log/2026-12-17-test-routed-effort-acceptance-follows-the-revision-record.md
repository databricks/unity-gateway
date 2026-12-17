- date: 2026-12-17
- test: `tests/test_smart_routing_effort.py::test_routed_effort_acceptance_follows_the_revision_record`
- kind: change detector
- PR: #2517

The matrix expected a legacy no-selector routed shell exporting
`ENABLE_SMART_ROUTING_EFFORT=1` to accept the routed level on the flag alone.
Acceptance now follows the recorded revision, and the launch boundary records
it, so the hook-level no-record row drops the flag-only expectation; the
capable-revision, `_v0` and no-record rows are unchanged.
