- date: 2026-12-17
- test: `tests/test_agent_codex.py::TestCodexAppCatalog::test_cli_discovery_respects_equivalent_desktop_catalog_path`
- kind: caught regression
- PR: #2478

CLI discovery replaced the Desktop catalog reference when the path contained a
redundant `.` component. Discovery now uses the same path comparison as cleanup.
