- date: 2026-12-17
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #1982

New debug regression entries used full PR URLs where the log parser requires a numeric PR marker. Correct the entry fields without changing their recorded failures.
