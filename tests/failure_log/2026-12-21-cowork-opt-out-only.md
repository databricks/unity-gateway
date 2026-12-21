- date: 2026-12-21
- test: `tests/test_cowork_plugin.py::test_revert_reports_a_change_when_only_the_opt_out_file_remains`
- kind: test bug
- PR: #2621

A real Cowork registration caused the opt-out-only test to invoke its nonexistent
temporary Claude binary. The profile fixture now discovers accounts in the same
temporary Desktop directory so only the requested opt-out marker exists.
