- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_desktop_routes_visible_explicit_catalog_model`
- kind: caught regression
- PR: #2617

The Desktop hook mapped a visible catalog model to a hidden bundled alias that Codex could reject. An explicit catalog now routes the visible model ID, even without an alias entry.
