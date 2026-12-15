- date: 2026-12-15
- test: `tests/native_claude/mod_tests/register.test.ts` — native off bounds failed writes and never reuses an observation
- kind: test bug
- PR: #2289

The native runner rejects an unanswered process call after a test hook rejects,
so that error has no child stderr. Keep the stderr assertion for exit failures
and require a fresh debug diagnostic for rejection; both retain rollback and retry checks.
