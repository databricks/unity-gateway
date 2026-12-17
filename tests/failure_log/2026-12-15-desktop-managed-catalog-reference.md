- date: 2026-12-15
- test: `tests/integration/test_ug_configure_managed.py::test_ug_configure_managed_codex`
- kind: change detector
- PR: #2231

Expect the dedicated Desktop catalog instead of the CLI catalog. Both catalogs must expose exactly the admin model list; bare app-server discovery and native TUI checks remain. Runtime advice again includes the remote restart command.
