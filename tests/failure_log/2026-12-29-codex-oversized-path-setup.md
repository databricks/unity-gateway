- date: 2026-12-29
- test: `tests/test_compact_codex_hook.py::test_compact_hook_supersedes_stale_context_when_unavailable`
- kind: test bug
- PR: #2787

The test stopped growing its path at 3,000 UTF-8 bytes, which did not guarantee a
9,000-byte JSON representation on Windows. It now grows the path against the JSON
size that the precondition checks.
