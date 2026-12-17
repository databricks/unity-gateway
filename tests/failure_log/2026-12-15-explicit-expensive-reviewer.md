- date: 2026-12-15
- test: `tests/test_claude_smart_routing_v2.py::test_explicit_expensive_reviewer_keeps_the_named_model`
- kind: change detector
- PR: #2466

The test expected a denial for an explicitly named expensive reviewer. Explicit model choices remain untouched, so it checks that the spawn is preserved instead.
