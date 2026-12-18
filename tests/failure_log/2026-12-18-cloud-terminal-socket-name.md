- date: 2026-12-18
- test: `tests/test_cloud.py::test_resume_reattaches_without_starting_another_agent`
- kind: change detector
- PR: #2486

The tmux server now lives in a private `~/.ug-cloud` directory (via `TMUX_TMPDIR`) instead of tmux's
default /tmp directory. The test's attach assertions are unchanged; this entry covers the
real-tmux test, which now sets HOME and TMUX_TMPDIR itself and uses a short home so the socket
path fits a Unix socket address.
