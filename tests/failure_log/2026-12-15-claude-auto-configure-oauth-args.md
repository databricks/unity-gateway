- date: 2026-12-15
- test: `tests/test_custom_oauth.py::TestLaunchCustomOAuth::test_auto_configure_does_not_clear_custom_oauth`
- kind: change detector
- PR: #2392

An explicit default keyword changed the mocked call. The default path now keeps the original call shape.
