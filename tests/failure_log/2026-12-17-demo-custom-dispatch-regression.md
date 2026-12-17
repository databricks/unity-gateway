- date: 2026-12-17
- test: `tests/test_cli.py::TestSubcommandRouting::test_claude_mod_route_refreshes_through_custom_oauth_client`
- kind: caught regression
- PR: pending

The first wide auth gate caught an early implementation bypassing the shared
custom-client dispatcher. The existing test was not changed. Launch now keeps
that dispatcher, with a scoped backend choice for persisted CLI profiles; this
preserves custom-profile refresh and does not mutate the configure-only selector.
The complete 3,492-test gate passed after the fix.
