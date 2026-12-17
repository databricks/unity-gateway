- date: 2026-12-17
- test: `tests/test_smart_router_demo.py::test_stream_accounting_dedup_subagents_and_gateway_cache_rates`
- kind: change detector
- PR: pending

The stricter diagnostic contract intentionally rejects inferred callability,
plugin-only routing proof and missing child completion. Synthetic successful
streams now include the hook-written session canary and completed tool results;
unknown callability is asserted as UNKNOWN. Token/cost and lifecycle assertions
remain intact, with separate negative regressions for each missing signal.
