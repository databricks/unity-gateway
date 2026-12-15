- date: 2026-12-15
- test: `tests/test_custom_oauth.py::TestCustomClientCommand::test_custom_client_dispatches_with_explicit_scopes`
- kind: change detector
- PR: #2426

The command now passes the minimum remaining token lifetime through to the token fetch, and this test pinned the exact keyword arguments. The fix adds the new argument to the expected call; the dispatch behavior it checks is unchanged.
