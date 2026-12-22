- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_wildcard_policy_routes_fresh_global_user_without_cache`
- kind: caught regression
- PR: #2617

The managed hook reloaded raw wildcard sources and could not match them to the generated catalog. Filter concrete catalog models by source for fresh users without local state.
