- date: 2026-12-17
- test: `tests/test_orchestrator_acceptance.py::test_many_short_targets_are_delivered_once_within_receipt_budget`
- kind: caught regression
- PR: #2471

Target separators could push a serialized receipt over its budget, preventing delivery. The budget now checks the serialized receipt and the first pending receipt is delivered even if oversized.
