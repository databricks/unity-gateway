- date: 2026-12-17
- test: `tests/test_smart_routing_config.py::test_codex_uses_expected_presets`
- kind: change detector
- PR: #2517

The test resolves every version against the shared `_EXPECTED_PRESETS` table,
which carried `ENABLE_SMART_ROUTING_EFFORT` and
`ENABLE_SMART_ROUTER_PROMPT_ROUTE` rows (on only for their revisions). The
presets no longer set either key, so the table drops the per-preset rows and
the revisions keep their base versions' flags, matching the capability table.
