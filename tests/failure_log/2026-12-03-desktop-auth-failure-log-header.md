- date: 2026-12-03
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2041

The Desktop DNS regression entry used an issue field instead of the required PR
field, failing the failure-log contract on Linux and Windows. Restore the required
header with the PR number. The contract failed locally before this correction and
passed afterward; no test assertions or product behavior changed.
