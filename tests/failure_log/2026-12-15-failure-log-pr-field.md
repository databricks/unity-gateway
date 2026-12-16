- date: 2026-12-15
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2289

Linux and Windows CI rejected the native-off failure logs because their PR fields used Markdown links. Both entries now use the documented PR-number format. The existing format check is unchanged.
