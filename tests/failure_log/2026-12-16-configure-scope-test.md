- date: 2026-12-16
- test: `tests/test_codex_hook_approval.py::test_configure_command_retries_native_approval_in_user_scopes`
- kind: test bug
- PR: #2231

The test expected global setup on a fixture without machine-wide Codex settings. It now verifies the documented refusal and no approval attempt.
