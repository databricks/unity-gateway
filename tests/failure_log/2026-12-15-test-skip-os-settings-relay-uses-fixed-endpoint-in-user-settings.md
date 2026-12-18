- date: 2026-12-15
- test: `tests/test_agent_claude.py::TestWriteToolConfigManagedSettings::test_skip_os_settings_relay_uses_fixed_endpoint_in_user_settings`
- kind: change detector
- PR: #2420

This test expected any `UG_SKIP_OS_SETTINGS` launch to use the fixed MDM endpoint. Fixed mode now requires a verified installed managed endpoint or a managed configure path, so unmanaged opt-out keeps its dynamic relay. The revised test checks the dynamic URL; separate regressions cover a fresh launch from verified global managed config and refuse an occupied fixed port for unmanaged opt-out.
