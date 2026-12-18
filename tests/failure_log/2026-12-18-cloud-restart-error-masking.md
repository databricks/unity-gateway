- date: 2026-12-18
- test: `tests/test_cloud.py::test_a_restart_error_is_not_hidden_by_another_start`
- kind: caught regression
- PR: #2491

A concurrent start hid quota, permission and other failures when the Sandbox had already moved
to pending. Resume now reconciles only a start-conflict response or timeout and preserves other
errors.
