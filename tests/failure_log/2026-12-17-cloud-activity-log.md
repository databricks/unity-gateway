- date: 2026-12-17
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #0

The new activity test log included a note on a numeric-only header line.
Moved the note into the entry body. Replace #0 when opening the PR.
