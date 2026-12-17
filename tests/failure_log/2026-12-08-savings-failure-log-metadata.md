- date: 2026-12-08
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2237

The new savings failure records used `PR: pending` before the pull request existed.
CI requires a numeric PR reference. Both entries now name #2237; the validator
and product behavior are unchanged.
