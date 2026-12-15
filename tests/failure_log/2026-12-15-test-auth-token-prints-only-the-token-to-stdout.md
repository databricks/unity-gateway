- date: 2026-12-15
- test: `tests/test_cli.py::TestAuthTokenCommand::test_prints_only_the_token_to_stdout`
- kind: change detector
- PR: #2426

Same cause as the force-refresh entry: `ug auth-token` passes the minimum remaining lifetime, and this parametrized test pinned the exact call. The expected call now includes it; the stdout-only assertion is unchanged.
