- date: 2026-12-07
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2198

The native `/usage` fixture entry left its PR reference as `pending`. The log
validator requires a numeric reference. Set it to the published PR number;
the validator and product code are unchanged.
