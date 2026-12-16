- date: 2026-12-16
- test: `tests/test_codex_desktop_routing.py::test_policy_refresh_uses_one_snapshot_for_enablement_and_binding`
- kind: test bug
- PR: #2231

The regression passed an empty hook payload to runtime validation, which rejected it before checking the policy fingerprint. Use a normal synthetic Desktop session payload so the test reaches the stale-binding check.
