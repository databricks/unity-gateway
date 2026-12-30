- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_explicit_catalog_rejects_unoffered_router_model`
- kind: caught regression
- PR: #2617

The Desktop hook could emit a model outside its explicit catalog if a selection bypassed the router response validation. Reject such a decision before recording or rewriting the spawn.
