- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[smart-router-debug.test.ts]`
- kind: test bug
- PR: #1982

The component host observed but swallowed render invalidations, so the overlong-follow-up assertion read the previous frame. Forward invalidations to the native renderer after recording completion signals. The corrected case fails with the old inactive-note write and passes with the active-investigation error.
