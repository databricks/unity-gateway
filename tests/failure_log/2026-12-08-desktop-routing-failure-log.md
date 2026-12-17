- date: 2026-12-08
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2231

Two new failure-log entries retained a pending PR placeholder after the PR was
created. Replace it with the actual PR number required by the failure-log contract.
