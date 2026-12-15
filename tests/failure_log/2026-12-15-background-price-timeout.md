- date: 2026-12-15
- test: `tests/test_claude_smart_routing_v2.py::test_bounded_wait_keeps_the_full_request_timeout`
- kind: caught regression
- PR: #2247

Both Linux and Windows CI caught the background rates request inheriting the launch's
eight-second join timeout instead of its existing 30-second request timeout. A response
arriving after the join could no longer populate prices or clear the failure stamp.
Custom metadata now gets half the launch wait without shortening the background rates
request. App-server requests keep their shared startup deadline. The existing late-refresh
test also checks cache publication and stamp clearing after the launch stops waiting.
