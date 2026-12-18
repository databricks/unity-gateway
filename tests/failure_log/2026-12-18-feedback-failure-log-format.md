- date: 2026-12-18
- test: `tests/test_failure_log.py::test_every_failure_log_entry_is_its_own_well_formed_file`
- kind: test bug
- PR: #2484

The new feedback failure notes used a URL in the PR header, which the documented format does not accept. The same format check caught URL headers in the later pane-replacement and direct-text successor notes. All affected headers now use the required PR number. Product code and component assertions are unchanged.
