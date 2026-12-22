- date: 2026-12-21
- test: `tests/test_cli.py::TestSubcommandRouting::test_workspace_codex_starts_without_routing_when_hooks_are_unavailable`
- kind: caught regression
- PR: #2611

A failed hook probe stopped Codex startup. An administrator policy disabling hooks also ran the probe. UG now checks policy when choosing the launch mode and starts Codex with routing off in either case.
