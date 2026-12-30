- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts` - Auto abandonment releases a history submission without releasing its replacement
- kind: caught regression
- PR: #2484

Cancelled direct-text submissions returned no message after Auto discarded their pending preparation. The command now reports that nothing was uploaded and gives a retry, while abandoned form callbacks stay silent.
