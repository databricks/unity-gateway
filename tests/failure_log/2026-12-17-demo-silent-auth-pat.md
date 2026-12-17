- date: 2026-12-17
- test: `tests/test_smart_router_demo_review.py::test_configured_pat_is_applied_before_fetch_and_environment_is_restored`
- kind: caught regression
- PR: pending

Diagnostic token acquisition used a launch helper that can initiate reauthentication/consent and missed PAT export. It now applies PAT in a precisely restored environment scope and uses only no-reauth CLI fetches or existing SDK grants. Cache refresh side effects are disclosed.
