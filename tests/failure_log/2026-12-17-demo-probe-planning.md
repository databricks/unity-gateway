- date: 2026-12-17
- test: `tests/test_smart_router_demo_review.py::test_probe_plan_follows_validation_and_excludes_unoffered_or_ineligible_models`
- kind: caught regression
- PR: pending

Preflight probed the entire union before knowing recipe eligibility. It now validates first, announces the exact paid-probe plan, and calls only required or offered-and-eligible listed/hosted/priced models.
