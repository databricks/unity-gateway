- date: 2026-12-17
- test: `tests/test_cloud.py::test_terminal_state_trusts_only_the_pane_exit_record`
- kind: caught regression
- PR: #2486

The live probe treated a missing tmux command or a permission error as an ended agent.
Only confirmed server absence now enables transcript resume.
