- date: 2026-12-24
- test: `tests/test_codex_desktop_controls_recovery.py::test_project_provider_override_added_after_start_is_still_rejected`
- kind: test bug
- PR: [#2683](https://github.com/databricks/unity-gateway/pull/2683)

The initial project-override regression put the project in the fixture's Codex
home. That is a user configuration path, not a project override, and the project
guard intentionally excludes it. The test now uses a separate workspace below
the fixture root; production checks were not weakened.
