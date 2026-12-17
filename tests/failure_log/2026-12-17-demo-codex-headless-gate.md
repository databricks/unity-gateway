- date: 2026-12-17
- test: `tests/test_smart_router_demo_review.py::test_codex_demo_fails_before_content_auth_or_launcher`
- kind: caught regression
- PR: pending

Headless JSON Codex shapes are disabled by the existing launch predicate, so the requested ON arm was not routed. The demo now refuses unsupported capped Codex comparisons before side effects; doctor remains available.
