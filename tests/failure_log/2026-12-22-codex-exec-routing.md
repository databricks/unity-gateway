- date: 2026-12-22
- test: `tests/test_cli.py::TestSubcommandRouting::test_codex_app_server_launch_routes`, `tests/test_cli.py::TestSubcommandRouting::test_codex_model_before_subcommand_routes_only_exec`
- kind: caught regression
- PR: pending

Native exec was classified as a utility command, clearing the Engineering routing
preset before launch. Exec now retains subagent routing and hands off to native
Codex with its original arguments. Tests now expect exec to route, including with
a pinned main model; review and app utilities remain unrouted. New component cases
exercise the real Typer command context and native launch boundary.

The relay-model exec case now also expects the existing relay warning: exec is
eligible for routing before explicit seat selection disables it. Relay selection
and the no-routing assertions are unchanged.
