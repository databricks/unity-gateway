- date: 2026-12-18
- test: `tests/test_cli.py::TestConfigureSharedStateCopilotCatalog::test_copilot_catalog_uses_the_current_credential_listing`
- kind: caught regression
- PR: #2530

Configure and live status omitted open models from Copilot's catalog when UC refused a
scoped credential, because the gateway listing was not available to the catalog lookup.
The lookup now includes that credential's gateway listing. UC and gateway caches are both
keyed by credential, so switching credentials in either order preserves each catalog.
