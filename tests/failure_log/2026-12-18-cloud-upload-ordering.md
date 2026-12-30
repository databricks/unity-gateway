- date: 2026-12-18
- test: `tests/test_cloud.py::test_bookmark_uploads_do_not_hold_terminal_exit`
- kind: change detector
- PR: #2491

The timing assertion pinned host performance. A blocked helper and explicit release now prove
that the terminal records its exit before the upload returns.
