- date: 2026-12-17
- test: `tests/test_cloud.py::test_cloud_without_live_terminal_warns_and_runs_the_original_terminal`
- kind: caught regression
- PR: #2486

An image with tmux but no python3 would exit 127 before reaching script. The launcher
checks both tools before starting the PTY client and keeps transcript resume available.
