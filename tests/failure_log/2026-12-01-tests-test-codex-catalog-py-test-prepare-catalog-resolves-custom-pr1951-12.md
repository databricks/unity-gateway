- date: 2026-12-01
- test: `tests/test_codex_catalog.py::test_prepare_catalog_resolves_custom_destinations_with_selected_credentials`
- kind: test bug
- PR: #1951

Subtracting clock readings depended on platform clock resolution; a fixed monotonic clock preserves the request deadline assertion deterministically.
