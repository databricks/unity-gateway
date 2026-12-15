- date: 2026-12-14
- test: `tests/test_codex_desktop_routing.py::test_normal_configure_releases_disabled_backup_after_workspace_change`
- kind: change detector
- PR: #2231

The assertion assumed opt-in and ordinary configure generate identical catalog
metadata. Desktop opt-in now exposes native collaboration to code mode, as CLI
routing already does. Ordinary configure retains native defaults. The test now
checks that exact difference while retaining the workspace-change, backup-release,
and off-preserves-configure assertions.

Superseded: configure now prepares Desktop collaboration metadata, while CLI catalog metadata stays isolated.
