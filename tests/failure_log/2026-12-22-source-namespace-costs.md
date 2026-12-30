- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_custom_namespace_and_hosted_version_keep_distinct_native_costs`
- kind: change detector
- PR: #2637

The fixture attached a hosted billing model to a custom price. It now supplies an own rate while preserving the distinct-namespace cost assertion.
