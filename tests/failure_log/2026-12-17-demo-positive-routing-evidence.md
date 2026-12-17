- date: 2026-12-17
- test: `tests/test_smart_router_demo_review.py::test_on_comparison_needs_positive_routing_evidence`
- kind: caught regression
- PR: pending

A successful process could have fallen back to an unrouted Claude launch. Comparisons now require fresh session-scoped plugin/agent/control/validation evidence or an actual decision, and missing proof makes the comparison INVALID.
