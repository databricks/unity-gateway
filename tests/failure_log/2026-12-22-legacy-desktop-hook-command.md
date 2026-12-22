- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_legacy_hook_command_is_a_successful_noop`
- kind: caught regression
- PR: #2617

A previously installed Desktop hook passed options removed from the CLI and exited with code 2, blocking subagent launches. Accept the legacy options and exit without routing.
