- date: 2026-12-18
- test: `tests/test_codex_savings.py::test_savings_only_app_server_does_not_block_on_unused_prices`
- kind: change detector
- PR: #2477

The incoming test assumed that a savings-only app-server writes no accounting
configuration. Remote attachment needs that configuration. The merged check
requires it while retaining the assertion that server startup fetches no prices;
the attaching terminal owns the refresh. The absence assertion failed with the
merged source, and the combined contract passed.
