- date: 2026-12-15
- test: `tests/test_smart_router.py::test_native_off_reports_busy_controls_without_requesting_approval`
- kind: caught regression
- PR: #2289

A real competing lock made native off request command approval because `TimeoutError`
was handled as a general `OSError`. Handle contention separately with retry guidance;
the subprocess check requires an unchanged control file and a structured busy error.
