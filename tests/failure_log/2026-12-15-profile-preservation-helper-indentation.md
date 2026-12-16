- date: 2026-12-15
- test: `tests/test_claude_desktop.py`
- kind: caught regression
- PR: #2424

The profile-preservation code was first inserted before the rest of
`configure_claude_desktop`, causing a collection-time `IndentationError`. It now runs inside the
complete configure function.
