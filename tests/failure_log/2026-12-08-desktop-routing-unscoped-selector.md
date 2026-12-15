- date: 2026-12-08
- test: `tests/test_codex_desktop_routing.py::test_selector_refuses_configure_without_saved_workspace_id`
- kind: caught regression
- PR: #2231

When saved state had no workspace ID, an extra native workspace selector could silently choose
another workspace on the same host. Configuration now refuses any selector when saved state has
no workspace ID.

Historical: the named no-saved-workspace-ID case is absent from the current shared fixture.
