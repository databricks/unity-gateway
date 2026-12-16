- date: 2026-12-10
- test: `tests/test_claude_smart_routing_v2.py::test_savings_refresh_failure_preserves_cache_and_reports_fallback`
- kind: caught regression
- PR: #2247

The billing-invalidation change initially wrote an empty cache after a failed
hosted-only refresh. Return without writing when no custom price needs invalidation,
preserving the existing cold-cache behavior and avoiding unnecessary I/O.
