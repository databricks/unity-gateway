- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts` - manual replacement during pending Auto preparation
- kind: test bug
- PR: #2484

The initial regression setup emitted a new user prompt, which intentionally ends the pending model choice before feedback replacement. The corrected cases resolve the replacement history lookup without emitting that prompt, preserving the request they exercise.
