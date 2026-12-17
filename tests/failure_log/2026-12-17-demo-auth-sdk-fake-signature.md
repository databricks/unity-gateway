- date: 2026-12-17
- test: `tests/test_smart_router_demo_auth_ui.py::test_existing_sdk_cache_uses_the_normal_custom_oauth_function`
- kind: test bug
- PR: pending

The fake shared SDK fetch did not accept the profile/force_refresh keywords supplied by the existing launch wrapper. The fake now models that public signature while retaining the same cached-token and no-consent assertions.
