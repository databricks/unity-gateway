- date: 2026-12-17
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2516

The prototype's local failure logs used a text placeholder for the PR number.
The entries now use the assigned numeric PR reference.
