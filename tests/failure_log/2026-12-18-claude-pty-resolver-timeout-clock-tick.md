- date: 2026-12-18
- test: `tests/test_attachment_context_routing.py::TestFirstPromptTimeouts::test_slow_resolver_time_comes_out_of_the_request_timeout[claude-pty]`
- kind: test bug
- PR: #2533

Windows' coarse monotonic clock measured the test's 0.2 s fake-resolver sleep as ~0.188 s, so the exact `base - 0.2` bound flaked (assert 19.812 <= 19.8) with no product change. The bound now keeps 0.05 s of slack for the ~15.6 ms clock tick and still fails when the resolver time is not subtracted, proved by mutation on `attachment_context.py`'s `routing_payload_within`. The same-named spawn-path copy in `TestSpawnTimeouts` got the identical bound; the two are not duplicates — they cover disjoint entry points and all six instances are collected.
