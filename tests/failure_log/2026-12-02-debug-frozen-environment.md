- date: 2026-12-02
- test: `tests/native_claude/mod_tests/smart-router-debug.test.ts`
- kind: caught regression
- PR: #1982

Debug results inherited the live environment, and restored investigations accepted unexpected or malformed environment values. Four regression cases fail on the previous source. Capture and result delivery now share the frozen environment, and resume validates it against the same definition used to create it.
