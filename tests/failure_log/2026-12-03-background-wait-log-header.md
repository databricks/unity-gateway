- date: 2026-12-03
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2037

The new entries used descriptive PR placeholders, which the failure-log contract
rejects. Fill in the published PR number; the test and product behavior are unchanged.
