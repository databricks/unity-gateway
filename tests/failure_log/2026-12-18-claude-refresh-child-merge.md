- date: 2026-12-18
- test: `tests/test_cli.py::TestSubcommandRouting::test_claude_mod_route_uses_the_refresh_child_token`
- kind: change detector
- PR: #2477

Main moved routing token refresh into a bounded child. Keeping the old custom-client
assertions in the merged routing test raised `NameError` because its direct-call mock
no longer existed. Retain main's child-token assertion and check the saved client,
profile, scopes, forced refresh and login permission through the child entrypoint in
`test_custom_oauth.py::test_refresh_child_uses_saved_custom_oauth_client`.
