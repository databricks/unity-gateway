- date: 2026-12-06
- test: `tests/test_cli.py::TestAutoCleanupLifecycle::test_revert_retry_keeps_target_after_source_mapping_is_restored_away[True-deleted]`
- kind: caught regression
- PR: #2175

An unconsumed launch catalog remained in shared state after handoff, causing a later state save to fail JSON serialization. The launch boundary now removes the transient catalog after every handoff.
