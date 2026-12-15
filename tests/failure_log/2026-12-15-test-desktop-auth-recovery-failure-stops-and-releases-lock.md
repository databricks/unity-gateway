- date: 2026-12-15
- test: `tests/test_desktop_auth.py::test_recovery_failure_stops_and_releases_lock`
- kind: change detector
- PR: #2426

The initial network-failure and timeout cases now retry once, so the test's exact call count changed. The fix updates the expected count; the assertions that recovery stops and releases the lock are unchanged.
