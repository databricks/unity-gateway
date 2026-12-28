- date: 2026-12-25
- test: `tests/test_codex_desktop_routing.py::test_configure_applies_workspace_policy_without_persisting_user_opt_in`
- kind: change detector
- PR: #2700

Desktop configure now approves a usage hook in addition to the spawn hook; the test verifies both.
