- date: 2026-12-03
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2035

The native resume failure logs used descriptive text where the format requires a
numeric PR reference. Set those fields to the published PR number. Product code
and test assertions are unchanged.
