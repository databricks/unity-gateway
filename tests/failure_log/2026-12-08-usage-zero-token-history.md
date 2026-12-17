- date: 2026-12-08
- test: `tests/test_smart_routing_savings.py::test_missing_request_history_preserves_totals_without_inventing_rows`
- kind: caught regression
- PR: #2206

A zero-token child record with string-valued routing attribution appeared in the
request log as valid history. Validate attribution before handling zero tokens;
omit the malformed row and mark history incomplete while retaining valid totals.
