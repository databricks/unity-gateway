- date: 2026-12-17
- test: `tests/test_agent_codex.py::TestCodexAppCatalog::test_reconfigure_without_desktop_catalog_removes_only_ug_catalog`
- kind: caught regression
- PR: #2478

Reconfigure left the old Desktop model list active when the new workspace list was
empty, or left the file behind after a provider switch. Both paths now retire the
UG-owned catalog without removing a user-supplied list.
