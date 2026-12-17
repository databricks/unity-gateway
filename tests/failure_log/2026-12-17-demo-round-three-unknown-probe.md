- date: 2026-12-17
- test: `tests/test_smart_router_demo_review.py::test_probe_plan_follows_validation_and_excludes_unoffered_or_ineligible_models`
- kind: change detector
- PR: pending

The stricter diagnostic contract intentionally rejects inferred callability,
plugin-only routing proof and missing child completion. Synthetic successful
streams now include the hook-written session canary and completed tool results;
unknown callability is asserted as UNKNOWN. Token/cost and lifecycle assertions
remain intact, with separate negative regressions for each missing signal.
