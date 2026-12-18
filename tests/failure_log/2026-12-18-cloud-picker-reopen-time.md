- date: 2026-12-18
- test: `tests/test_cloud.py::test_picker_discovers_sessions_with_an_empty_cache`
- kind: change detector
- PR: #2487

Reopening a session now rewrites its shortcut with a fresh `opened_at`, which bare resume needs
to pick the newest agent. The test compared the whole record before and after, and now compares
everything except that timestamp, which is nondeterministic.
