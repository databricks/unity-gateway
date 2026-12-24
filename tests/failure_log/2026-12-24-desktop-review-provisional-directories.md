- date: 2026-12-24
- test: `tests/test_codex_desktop_controls_recovery.py::test_completed_thread_requests_leave_no_provisional_directories`
- kind: caught regression
- PR: [#2683](https://github.com/databricks/unity-gateway/pull/2683)

Successful starts, same-launch resumes and native error responses leaked provisional control directories. Their request lifecycle now releases provisional files; preparation exceptions also clean only their own temporary directory.
