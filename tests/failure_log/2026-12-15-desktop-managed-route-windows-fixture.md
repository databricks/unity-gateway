- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_managed_hook_routes_without_user_setup_and_honors_off`
- kind: test bug
- PR: #2231

The fixture wrote POSIX requirements while Windows reads its managed requirements path, so the route was correctly ignored. Point the isolated Windows managed path at the fixture file.
