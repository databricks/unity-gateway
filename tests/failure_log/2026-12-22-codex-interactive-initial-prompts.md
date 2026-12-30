- date: 2026-12-22
- test: `tests/test_cli.py::TestCodexInteractiveInitialPrompts`
- kind: caught regression
- PR: #2651

The native launch classifier suppressed routing for positional prompts, including
Isaac's leading flags/config before the forwarded prompt. Conversely, UG's forwarding
separator could incorrectly classify native commands as prompts. Fourteen new cases
fail against the original CLI and pass with native prompt classification. Routed
prompt launches retain their interposer and forward config to the engine while native
TUI options retain model, permission and trust semantics. The existing policy
case now expects Codex's native positional prompt to route; Claude keeps its prior behavior.
