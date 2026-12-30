- date: 2026-12-18
- test: `tests/test_cloud.py::test_cloud_with_everything_it_needs_does_not_fall_back`
- kind: test bug
- PR: #2491

The test closed the PTY client's stdin immediately, allowing it to exit before the stub tmux ran.
The helper now keeps input open until the child exits and supplies a stub for `stty`, preserving
the existing launch assertion without depending on process scheduling or the host PATH.
