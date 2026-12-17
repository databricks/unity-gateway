- date: 2026-12-17
- test: `tests/test_attachment_context_routing.py::test_revision_gate_time_comes_out_of_the_request_budget`
- kind: caught regression
- PR: #2475

The new revision gate reads session metadata before resolving attachments. Its elapsed time must reduce the routing request budget, including when the gate refuses context. Start the existing budget clock before that gate; a deterministic clock test checks the remaining request timeout.
