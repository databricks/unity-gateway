- date: 2026-12-18
- test: `tests/integration/test_ug_configure_managed_models.py::test_ug_configure_managed_codex_catalog_fallback`
- kind: change detector
- PR: #2559

The live managed-model journey expected the former 32,768-token fallback window after the
default changed to 1,048,576. The assertion now matches the new fallback. This mismatch was
found by inspection, not a completed live failure run.
