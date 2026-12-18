- date: 2026-12-18
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2537

New entries used a nonnumeric pending PR marker, which the existing format validator rejects.
They now use the numeric PR number.
