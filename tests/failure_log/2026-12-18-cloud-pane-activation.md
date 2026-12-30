- date: 2026-12-18
- test: `tests/test_cloud.py::test_terminal_launch_refuses_when_attempt_activation_fails`
- kind: change detector
- PR: #2491

The tmux pane now publishes the attempt after the session is created. The test still verifies
that activation failures refuse the agent and leave the previous attempt intact.
