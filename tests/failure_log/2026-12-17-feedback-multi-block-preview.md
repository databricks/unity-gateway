- date: 2026-12-17
- test: `tests/native_claude/mod_tests/feedback-target.test.ts` — `feedback preview collection stops after its multi-block prefix`
- kind: caught regression
- PR: #2484

The component case at `ab40c7e` visited the tail of a multi-block prompt after
collecting enough text for its preview. Collection now stops at the examined
prefix, preserving separators and normalization without assembling the full input.
