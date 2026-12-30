- date: 2026-12-18
- test: `tests/test_cloud.py::test_tmux_activation_failure_reports_error_status`
- kind: caught regression
- PR: #2491

When activation moved into a new tmux pane, the client returned success despite the failed
launch. The pane now detaches its client with a nonzero status after reporting the error.
