- date: 2026-12-18
- test: `tests/native_claude/mod_tests/feedback-target.test.ts`
- kind: test bug
- PR: #2484

A terminal test hook for `session.append` was rejected by Claude 2.1.325 because the event requires forwarding. The existing narrow missing-primitive fallback is retained. Downstream target assertions check production hook delivery; these tests do not establish native host append behavior.
