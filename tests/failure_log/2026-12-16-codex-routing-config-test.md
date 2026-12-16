- date: 2026-12-16
- test: `tests/test_codex_smart_routing_v2.py::test_config_catalog_is_enriched_for_routing_without_changing_source`
- kind: test bug
- PR: #2437

The test used a CLI argument helper that belongs to a separate branch. Parse the actual emitted catalog override using the existing routing-test convention.
