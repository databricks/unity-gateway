- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_query_endpoint_404_keeps_hosted_alias_pricing`
- kind: change detector
- PR: #2637

The test expected a hosted destination price when the legacy endpoint could not answer for a custom source. It now expects no estimate and separately covers preservation of fresh own rates.
