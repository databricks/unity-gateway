- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_managed_hook_supersedes_old_user_handler_without_double_routing`
- kind: test bug
- PR: #2231

The fixture wrote POSIX requirements while Windows reads its managed requirements path, leaving the user hook active. Point the isolated Windows managed path at the fixture file.
