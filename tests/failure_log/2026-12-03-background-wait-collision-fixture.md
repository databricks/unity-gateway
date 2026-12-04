- date: 2026-12-03
- test: `tests/native_claude/mod_tests/background-wait.test.ts` — colliding inspection cutoffs keep healthy children waiting beyond ten minutes (both orderings)
- kind: test bug
- PR: #2037

The new collision cases initially registered a second `turn.abort` mock, which
the native harness rejects before execution. The shared fixture now exposes a
controlled async abort callback within its existing hook. This preserves the
recorded aborts and failure assertions while allowing the tests to hold delivery
and reject a repeated abort. The corrected cases reproduced the product failure
before the cutoff repair and pass after it.
