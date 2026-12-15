- date: 2026-12-15
- test: `tests/test_agent_codex.py::TestCodexAppCatalog::test_publish_refresh_and_reattach_preserve_settings_and_report_restart`
- kind: caught regression
- PR: #2231

Catalog publication, refresh and reattachment lost the actionable remote restart command. Restore the command while retaining no notification for unchanged catalogs.
