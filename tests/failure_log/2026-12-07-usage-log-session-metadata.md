- date: 2026-12-07
- test: `tests/native_claude/mod_tests/savings.test.ts` clear/resume starts distinct session totals
- kind: change detector
- PR: #2198

The test required an exact snapshot object and rejected the new request-history
fields. It now checks the session, baseline, accounting and history reset fields
individually, allowing additive metadata without weakening session isolation.
