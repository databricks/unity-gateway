- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[smart-router-debug.test.ts]`
- kind: test bug
- PR: #1982

The new long-history fixture ended with whitespace that production correctly trims. Remove that accidental whitespace so the case reaches its resume and follow-up assertions. The interrupted-follow-up case checks the input value separately from the displayed question.
