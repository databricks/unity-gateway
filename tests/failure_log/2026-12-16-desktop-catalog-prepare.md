- date: 2026-12-16
- test: `tests/test_codex_desktop_routing.py::test_configure_prepares_catalog_without_enabling_routing`
- kind: change detector
- PR: #2231

The test expected bundled-only models in the picker. It now checks workspace membership.
