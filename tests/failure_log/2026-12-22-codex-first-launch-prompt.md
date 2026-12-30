- date: 2026-12-22
- test: `tests/test_cli.py::TestCodexInteractiveInitialPrompts::test_first_launch_discovers_commands_after_install`
- kind: caught regression
- PR: #2651

Probing a missing Codex binary before bootstrap cached a failed lookup and
disabled routing for the first one-word prompt. Check known commands early
and classify new command names using the installed binary after bootstrap.
