- date: 2026-12-04
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2115

The default-routing failure-log entry used a pending PR placeholder, which the
existing header validator rejects. Record the assigned PR number.
