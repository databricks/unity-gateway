- date: 2026-12-18
- test: `tests/test_cloud.py::test_terminal_launch_refuses_when_attempt_activation_fails`
- kind: test bug
- PR: #2491

The shell fixture tried to replace a symlinked system command by writing through the symlink.
It now creates symlinks only for tools that the test did not replace.
