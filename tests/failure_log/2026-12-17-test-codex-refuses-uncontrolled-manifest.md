- date: 2026-12-17
- test: `tests/test_smart_router_demo_review.py::test_codex_demo_fails_before_content_auth_or_launcher`
- kind: change detector
- PR: #2516

Codex supports a controlled worker and reviewer. A legacy launch without explicit delegation still fails before inference.
