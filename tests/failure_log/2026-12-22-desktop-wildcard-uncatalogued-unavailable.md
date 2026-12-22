- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_wildcard_without_catalog_unavailable_source_never_widens_policy`
- kind: caught regression
- PR: #2617

When a wildcard cannot be resolved, retain native delegation rather than widen routing to unrestricted workspace discovery.
