- date: 2026-12-21
- test: `tests/test_native_claude_smart_router.py::test_refresh_replaces_owned_agents_and_removes_stale_models`
- kind: test bug
- PR: #2625

The test installed Claude against a fixture state while the CLI's all-target selector
read a different state. Both now see the same configured workspace and preference.
