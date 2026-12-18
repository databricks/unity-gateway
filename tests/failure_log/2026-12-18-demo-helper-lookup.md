- date: 2026-12-18
- test: `tests/native_claude/mod_tests/savings.test.ts` (failed helper lookup)
- kind: caught regression
- PR: #2555

A failed agent listing displayed a manual usage hint but left automatic
opening armed for another turn. Cancel the automatic attempt on failure.
The regression test sends a later completion after the helper list recovers.
