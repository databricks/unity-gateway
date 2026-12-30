- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_custom_service_with_unresolved_billing_has_no_estimate`
- kind: change detector
- PR: #2637

The old expectation made a price depend on destination metadata. The replacement checks that each source is priced from its own answer without metadata.
