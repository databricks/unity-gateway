- date: 2026-12-15
- test: `tests/test_cli.py::TestAuthTokenCommand::test_force_refresh_is_forwarded`
- kind: change detector
- PR: #2426

`ug auth-token` now passes a minimum remaining lifetime (the helper cache TTL) to the token fetch, and this test pinned the exact call. The fix adds the new argument to the expected call; the forwarded force-refresh assertion is unchanged.
