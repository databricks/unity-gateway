- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_wildcard_without_catalog_uses_cached_expansion`
- kind: caught regression
- PR: #2617

Desktop rejected wildcard policy without a local catalog even when the workspace had cached concrete source expansions. Use matching saved source expansions and explicit entries.
