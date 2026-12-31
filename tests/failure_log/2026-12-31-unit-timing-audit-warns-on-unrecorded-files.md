- date: 2026-12-31
- test: `tests/test_integration_contract.py::test_unit_timing_audit_detects_materially_stale_weights`
- kind: change detector
- PR: #2859

The test expected a file missing from the weights never to be reported. That let a 495-test file stay unrecorded with no warning. The audit now counts an unrecorded file as zero recorded cases, so the test expects a 40-case new file to be reported and a 10-case one not to be.
