- date: 2026-12-22
- test: `tests/test_codex_desktop_routing.py::test_desktop_without_explicit_catalog_uses_gateway_model_id`
- kind: caught regression
- PR: #2617

Desktop may expose gateway model IDs without an explicit catalog file. The hook translated a valid gateway ID to a bundled alias that Desktop did not offer. Preserve the gateway ID.
