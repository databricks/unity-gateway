- date: 2026-12-18
- test: `tests/native_claude/mod_tests/savings.test.ts` (an unavailable session cannot log stale usage over a follow-up)
- kind: caught regression
- PR: #2555

A follow-up during an unsuccessful session lookup cancelled the automatic
pane but still printed an inline summary. Keep the automatic attempt
cancellable until the last read and check again before logging.
