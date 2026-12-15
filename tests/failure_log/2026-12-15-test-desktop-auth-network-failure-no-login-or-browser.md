- date: 2026-12-15
- test: `tests/test_desktop_auth.py::test_network_failure_does_not_trigger_login_or_browser`
- kind: change detector
- PR: #2426

The Desktop helper now retries once on a network failure, so this test's single-call assumption no longer holds. The fix updates the call expectation; it still asserts that no login or browser starts.
