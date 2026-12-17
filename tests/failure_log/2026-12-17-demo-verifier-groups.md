- date: 2026-12-17
- test: `tests/test_smart_router_demo_review.py::test_outer_timeout_forwards_termination_to_nested_candidate_group`
- kind: caught regression
- PR: pending

Verifier timeout killed only its direct process and could leave candidate descendants running. Verifiers and standalone candidate tests now own process groups, propagate termination, kill groups on timeout/interruption and reap their direct children.
