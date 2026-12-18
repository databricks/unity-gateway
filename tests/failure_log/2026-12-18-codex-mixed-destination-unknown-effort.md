- date: 2026-12-18
- test: `tests/test_codex_catalog.py::test_mixed_destinations_without_shared_effort_fail_actionably`
- kind: change detector
- PR: #2559

The `eu/unknown-deployment` case relied on unknown fallbacks supporting only `none`, which
shared no effort with `gpt-6-astra`. Fallbacks now support `high`, so that pairing is
compatible and the case was removed; the `gpt-4o` cases still cover the error.
