- date: 2026-12-17
- test: `tests/test_cli.py::TestSubcommandRouting::test_claude_mod_route_refreshes_through_custom_oauth_client`
- kind: change detector
- PR: #2477

The exact mock call omitted the new optional re-auth keyword. The assertion now
checks that foreground routing retains re-authentication, forced refresh and the
configured custom-client identity. Background attachment pricing disables re-auth
through the same helper.
