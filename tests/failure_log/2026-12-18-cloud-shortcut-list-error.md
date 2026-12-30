- date: 2026-12-18
- test: `tests/test_cloud.py::test_saved_shortcut_reports_failed_sandbox_lookup`
- kind: caught regression
- PR: #2491

A failed Sandbox lookup for a saved shortcut was mistaken for a changed Sandbox. The original
lookup error now propagates before any agent starts.
