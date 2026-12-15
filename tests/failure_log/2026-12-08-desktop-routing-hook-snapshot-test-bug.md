- date: 2026-12-08
- test: `tests/test_codex_desktop_routing.py::test_pending_route_cannot_audit_or_rewrite_after_invalidation`
- kind: test bug
- PR: #2231

The edited and missing hook cases initially referenced a callback-local value from the outer test, raising `NameError` after routing correctly failed open. Capture the hook bytes in the callback and compare the final file with that snapshot.

Historical: the named callback test no longer exists; current pending-selection checks use different invalidations.
