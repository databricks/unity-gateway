- date: 2026-12-18
- test: `tests/native_claude/mod_tests/feedback-target.test.ts::externally closing feedback lets the next report select a new task`
- kind: test bug
- PR: #2484

The registered-handler fixture omitted native close origins. It now sends a
person origin for external closure and a plugin origin for the engine close,
so cancellation and successful submission follow their actual native paths.
