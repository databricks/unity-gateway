- date: 2026-12-15
- test: `tests/test_published_agent_config.py::TestGlobalCli::test_static_catalog_reuses_configure_credentials`, `TestGlobalCli::test_preview_custom_codex_service_needs_no_credentials`
- kind: change detector
- PR: #2231

Static-catalog component replacements rejected the new optional include_bundled keyword despite unchanged static-catalog behavior. The call now omits that option for static lists and requests it only for unrestricted managed Desktop catalogs.
