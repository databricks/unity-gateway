- date: 2026-12-18
- test: `tests/test_claude_smart_routing_v2.py::test_savings_refresh_failure_preserves_cache_and_reports_fallback`
- kind: test bug
- PR: #2555

Two local runs recorded an extra savings refresh failure during different
cache scenarios. The launcher fixture used for demo handoff tests can end
its synthetic Claude process before a background price fetch finishes.
Isolate those launch tests from price refresh and retain the full metrics
assertions in the pricing tests.
