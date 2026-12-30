- date: 2026-12-18
- test: `tests/test_cloud.py::test_cloud_with_everything_it_needs_does_not_fall_back`
- kind: test bug
- PR: #2491

The control fixture closed its input before the PTY client could start tmux. The control keeps
input open until its tmux stub starts, while other fixture cases still receive EOF through
`communicate()`.
