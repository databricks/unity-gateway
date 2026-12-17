- date: 2026-12-09
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2259

The two proxy regression records used a placeholder PR field. The failure-log contract
requires a numeric PR reference, so Linux and Windows CI rejected both records. Fill in
the actual PR number without changing the format validator or proxy security behavior.
