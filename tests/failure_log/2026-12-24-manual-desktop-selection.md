- date: 2026-12-24
- test: `tests/test_integration_contract.py::test_managed_integration_ci_is_blocking`
- kind: change detector
- PR: pending

The check required the aggregate gate's condition to end immediately after its fork guard.
Manual Desktop-only runs now intentionally exclude that aggregate gate. Keep the required
always/fork guards, and verify event coverage by evaluating every job condition across full
and platform-specific dispatches, pull requests, fork-triggered runs, pushes and schedules.
