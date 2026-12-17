- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_managed_on_off_preserves_policy_and_never_requests_approval`
- kind: test bug
- PR: #2231

The fixture wrote POSIX requirements while Windows reads its managed requirements path. Point the isolated Windows managed path at the same fixture file.
