- date: 2026-12-16
- test: `tests/test_cli.py::TestSubcommandRouting::test_claude_mod_route_respects_session_controls`
- kind: change detector
- PR: #2468

The spawn routing budget passes its deadline to `route_claude_subagent`, so the mod route
hook now calls it with an extra `deadline` argument. The test pinned the exact call
signature and failed on the new argument; it now accepts any deadline while asserting the
rest of the call unchanged.
