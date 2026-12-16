- date: 2026-12-16
- test: `tests/test_codex_desktop_routing.py::test_revert_removes_legacy_handler_and_allows_fresh_on`
- kind: caught regression
- PR: #2231

Revert compared a user hook against the current command format. Six earlier revisions left hooks that survived revert and blocked a new opt-in. Explicit revert now recognizes the original model flags and older binding encodings and removes matching handlers individually. Edited and neighboring handlers stay in place.
