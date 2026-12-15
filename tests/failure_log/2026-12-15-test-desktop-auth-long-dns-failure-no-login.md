- date: 2026-12-15
- test: `tests/test_desktop_auth.py::test_long_dns_failure_does_not_trigger_login`
- kind: change detector
- PR: #2426

Same cause as the network-failure entry: a DNS failure is now retried once before it surfaces, so the test pinned the old single call. The parametrized cases were updated for the retry; they still assert that no login or browser starts.
