- date: 2026-12-16
- test: `tests/test_custom_oauth.py::TestLaunchCustomOAuth::test_auto_configure_does_not_clear_custom_oauth`
- kind: caught regression
- PR: #2437

Forwarding an explicit false discovery option changed the existing Claude auto-configure call shape. Omit the option when false.
