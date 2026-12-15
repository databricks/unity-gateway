- date: 2026-12-15
- test: `tests/test_claude_smart_routing_v2.py::test_explicit_expensive_reviewer_is_not_described_as_router_pick`
- kind: change detector
- PR: #0000

The test expected a denial for an explicitly named expensive reviewer. Explicit model choices now remain untouched, so it checks that the spawn is preserved instead.
