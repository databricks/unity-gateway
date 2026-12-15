- date: 2026-12-15
- test: `tests/test_cli.py::TestAuthTokenCommand::test_host_and_profile_override_state`
- kind: change detector
- PR: #2426

Same cause as the force-refresh entry: the expected token call now includes the minimum remaining lifetime. The assertion that the host and profile arguments override saved state is unchanged.
