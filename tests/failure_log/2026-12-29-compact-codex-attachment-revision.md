- date: 2026-12-29
- test: `tests/test_smart_routing_config.py::test_attachment_context_is_accepted_only_by_the_capable_revisions`
- kind: change detector
- PR: #0 (placeholder; not opened)

The new opt-in revision inherits v3 attachment-context capability, so the exact capable-revision
set gains that selector. The test retains the complete set assertion.
