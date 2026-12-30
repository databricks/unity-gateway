- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_manual_on_repairs_missing_legacy_desktop_catalog`
- kind: caught regression
- PR: #2617

A stale Desktop catalog reference caused manual routing opt-in to fail before hook approval. Validate an available catalog before replacing the obsolete reference, and leave custom references and unavailable static catalogs unchanged.
