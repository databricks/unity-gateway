- date: 2026-12-17
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2477

The new failure records retained a pending PR placeholder after publication.
Set their PR field to the published PR number required by the existing format
check. The format check is unchanged.
