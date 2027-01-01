- date: 2026-12-24
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2683

New task entries used placeholder text or Markdown links in the PR field. The
existing log grammar requires the plain numeric reference. Normalize only this
task's new entry headers to the real PR; keep the validator unchanged.
