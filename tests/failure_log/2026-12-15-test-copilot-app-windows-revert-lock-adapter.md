- date: 2026-12-15
- test: `tests/test_copilot_app_setup.py::TestEarlierBuildsTracing::test_revert_removes_ugs_windows_user_variables`
- kind: change detector
- PR: #2420

The Windows-revert component test sets `sys.platform` to `win32` while running on Linux. Revert now also takes the background-service file lock, so the simulation attempted to import the unavailable Windows-only `msvcrt` module. The test now stubs only the unrelated lock calls; file-lock behavior remains covered by its dedicated tests.
