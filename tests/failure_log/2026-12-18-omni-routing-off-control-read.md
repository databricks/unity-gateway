- date: 2026-12-18
- test: `tests/test_smart_router_feedback.py::test_omni_switch_reports_unreadable_controls`
- kind: caught regression
- PR: #2432

The Omnigent switch printed raw filesystem or JSON errors when session controls
could not be read. Report the controls path and launcher-access guidance before
any collection or write. The permission-denied and malformed-file cases fail
before the fix and verify that the original file remains unchanged.
