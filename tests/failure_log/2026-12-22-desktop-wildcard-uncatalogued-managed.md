- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_wildcard_without_catalog_fresh_managed_user_uses_source_discovery`
- kind: caught regression
- PR: #2617

Fresh managed users without a catalog or personal cache could not resolve wildcard policy. Resolve through the existing Codex source lookup, bounded by the hook deadline, and keep only matching concrete models.
