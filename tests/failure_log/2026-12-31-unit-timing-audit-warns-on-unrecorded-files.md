- date: 2026-12-31
- test: `tests/test_integration_contract.py::test_unit_timing_audit_detects_materially_stale_weights`
- kind: change detector
- PR: #2859

The test expected a file missing from the weights never to be reported. That let a 495-test file stay unrecorded with no warning. The audit now reports every file missing from the weights, since the planner only estimates it, so the test expects both a 40-case and an 8-case new file to be reported.
