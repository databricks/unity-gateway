- date: 2026-12-17
- test: `tests/test_codex_remote_savings.py::test_cli_remote_attachment_keeps_savings_opt_in`
- kind: caught regression
- PR: pending

The native remote-terminal preflight reached Codex's prompt without starting the
savings collector. CLI subcommand suppression cleared the savings opt-in before
the adapter could see it. Preserve that opt-in for a remote terminal while keeping
routing disabled in its launcher. Fresh and resumed attachment fail before this
fix and pass afterward; explicit savings-off remains off.
