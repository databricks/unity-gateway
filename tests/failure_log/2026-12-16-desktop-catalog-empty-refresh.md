- date: 2026-12-16
- test: `tests/test_codex_desktop_routing.py::test_cli_refresh_removes_unavailable_workspace_models`
- kind: caught regression
- PR: #2231

Empty discovery produced an invalid empty catalog. Refresh now preserves the prior catalog.
