- date: 2026-12-22
- test: `tests/test_cli.py::TestCodexInteractiveInitialPrompts`
- kind: caught regression
- PR: #0

The native launch classifier suppressed routing for positional prompts, including
Isaac's leading flags/config before the forwarded prompt. Conversely, UG's forwarding
separator could incorrectly classify native commands as prompts. Fourteen new cases
fail against the original CLI and pass with native prompt classification. Native
subagent-only prompt launches retain the complete argv and real routing hooks in one
TUI process, preserving configuration, model precedence and trust. The existing policy
case now expects Codex's native positional prompt to route; Claude keeps its prior behavior.
