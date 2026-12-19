- date: 2026-12-19
- test: `tests/test_cloud.py::test_id_reopens_saved_session_after_stop`
- kind: caught regression
- PR: #2581

A live restart check showed a different terminal ID after reopening Codex. A direct resume now displays the original ID, which still resolves the same conversation.
