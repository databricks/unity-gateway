- date: 2026-12-10
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2247

The Codex CUJ version entry used a plural, wrapped `tests` field. The failure-log
contract requires a single-line `test` field. Correct the entry; the existing
contract test covers the format.
