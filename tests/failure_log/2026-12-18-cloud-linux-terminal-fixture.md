- date: 2026-12-18
- test: `tests/test_cloud.py::test_cloud_terminal_survives_pipe_eof_and_replays_the_running_screen`
- kind: change detector
- PR: #2491

The terminal wrapper now reads the Linux Sandbox boot ID. The host-level tmux test requires
Linux rather than treating a macOS host as a Linux Sandbox.
