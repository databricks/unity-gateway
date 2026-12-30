- date: 2026-12-29
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2805

The reentry failure-log fixture appended explanatory text to its PR field, which the header validator rejects. The entry now uses the numeric PR field required by the contract.
