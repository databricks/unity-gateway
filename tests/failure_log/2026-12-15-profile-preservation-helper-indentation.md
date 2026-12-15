- date: 2026-12-15
- test: `tests/test_claude_desktop.py`
- kind: caught regression

The new profile-field ownership helper was inserted before the rest of
`configure_claude_desktop`, causing a collection-time `IndentationError`. The helper now
follows the complete configure function.
