- date: 2026-12-18
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2548

The filter repair's failure-log entry used descriptive text in its PR field,
where the log contract requires a numbered reference. This failed the same
existing format check on Linux and Windows. The entry now names #2548; the
format check and product assertions are unchanged.
