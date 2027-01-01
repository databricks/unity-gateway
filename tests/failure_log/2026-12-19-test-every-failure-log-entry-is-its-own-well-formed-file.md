- date: 2026-12-19
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2581

The new entries still contained a placeholder for the PR number. Filled in the number after opening the PR.
