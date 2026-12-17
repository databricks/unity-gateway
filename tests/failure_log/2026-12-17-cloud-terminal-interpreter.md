- date: 2026-12-17
- test: `tests/test_cloud.py::test_cloud_terminal_survives_pipe_eof_and_replays_the_running_screen`
- kind: test bug
- PR: pending

The local macOS test ran the PTY client with the system Python 3.9. It kept waiting for
input after the child exited and the PTY returned EOF. The test now puts its Python
3.12 interpreter first on PATH, matching the Linux Sandbox used for the live check.
