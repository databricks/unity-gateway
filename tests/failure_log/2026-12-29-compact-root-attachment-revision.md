- date: 2026-12-29
- test: `tests/test_smart_routing_config.py::test_attachment_context_is_accepted_only_by_the_capable_revisions`
- kind: change detector
- PR: #0000 (placeholder until the draft is opened)

The new compact-root revision preserves the default revision's attachment capability. The test's explicit revision set omitted it; the set now includes it.
