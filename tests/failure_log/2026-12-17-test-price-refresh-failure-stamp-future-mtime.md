- date: 2026-12-17
- test: `tests/test_claude_smart_routing_v2.py::test_recent_refresh_failure_skips_the_wait`
- kind: test bug
- PR: #2514

The test touched the failure stamp and then compared its mtime with the clock, so
a touch that landed a tick ahead of `time.time()` made the recency check reject
the stamp and the wait ran. No product code changed. The test now pins the mtime
one second in the past.
