- date: 2026-11-30
- test: `tests/test_agent_claude.py::TestGatewayModelsCache::test_fetch_failure_warns_and_launches_with_existing_cache` and `tests/test_databricks.py::TestFetchAnthropicGatewayModels::test_skips_malformed_entries_without_rejecting_the_catalog`
- kind: caught regression
- PR: #1951

UG Review found that a transient catalog error or one malformed entry blocked every launch. Fetch failures now warn and keep the existing cache for Claude's own discovery; malformed entries are skipped like the existing catalog helper. Both failed before the fix.
