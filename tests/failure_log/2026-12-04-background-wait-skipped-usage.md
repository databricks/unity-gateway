- date: 2026-12-04
- test: `tests/native_claude/mod_tests/savings.test.ts` — `an inspection step stopped before inference preserves complete savings`
- kind: caught regression
- PR: #2037

A step stopped by the inspection budget returned an empty native result, which
marked savings incomplete despite never reaching inference. Track whether the
provider stream was entered before accounting for missing usage. The regression
checks complete totals, no pending steps and tokens only from actual responses.
