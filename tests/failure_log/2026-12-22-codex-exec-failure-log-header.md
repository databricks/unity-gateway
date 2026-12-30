- date: 2026-12-22
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2650

The exec-routing entry used a pending PR field, which the failure-log validator
rejects. It now records the actual PR number; the validator is unchanged.
