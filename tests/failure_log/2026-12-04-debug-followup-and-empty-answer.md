- date: 2026-12-04
- test: `tests/native_claude/mod_tests/smart-router-debug.test.ts`
- kind: caught regression
- PR: #1982

Resuming while capture was still running discarded the new question. Preserve it
in the input until submitted. A blank model answer was recorded as completed;
record it as failed so feedback and checkpoint validation agree.
