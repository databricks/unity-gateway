- date: 2026-12-10
- test: `tests/test_cli.py::TestWarmClaudeLaunchGatewayVerification::test_refresh_time_native_deny_keeps_final_permissions_without_discovery`
- kind: change detector
- PR: #2270

Removing mid-startup fallback recovery invalidated the fallback writer's permissions
assertion. The obsolete refresh-time case and its dedicated scaffolding were subsequently
removed. Unchanged native-deny selection remains covered by
`TestServerSideWebSearchOptIn::test_unchangeable_deny_keeps_gpt_search_and_warns` and
`test_project_settings_deny_keeps_gpt_search_and_warns` for normal and routed launches.
Policy changes during startup and fallback discovery after restart are not tested by
those cases.
