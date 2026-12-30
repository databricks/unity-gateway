- date: 2026-12-29
- test: `tests/test_claude_answer_delivery.py::test_literal_only_answer_parts_deliver_the_root_answer`
- kind: caught regression
- PR: #0000

The answer-delivery parser rejected literal-only compositions because it required a child
reference, turning the root's answer into a delivery error. Accept compositions with visible
literal text and preserve it unchanged; continue rejecting empty and whitespace-only lists.
