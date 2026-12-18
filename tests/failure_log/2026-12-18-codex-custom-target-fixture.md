- date: 2026-12-18
- test: `tests/test_codex_savings.py::test_changed_custom_targets_invalidate_cache_write_verification_during_rate_outage`
- kind: test bug
- PR: #0

The test supplied two primary destinations without traffic percentages, so both were
inactive and the expected cache-write verification was never established. The fixture now
supplies traffic percentages for both destinations. PR number pending.
