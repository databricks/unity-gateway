- date: 2026-12-28
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2700

Seven entries used an unrecognized pending PR field; record their PR number instead.
