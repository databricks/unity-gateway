- date: 2026-12-17
- test: `tests/test_codex_remote_savings.py::test_stalled_optional_discovery_does_not_hold_native_launch`
- kind: caught regression
- PR: #2477

A stalled optional savings probe delayed native attachment by 2.5 seconds. The
existing regression now checks that native startup resumes within 1.5 seconds
while discovery remains blocked. It fails with the old wait. Discovery now has a
0.5-second budget for both its network exchange and the launcher's wait; a late
result still cannot start a collector.
