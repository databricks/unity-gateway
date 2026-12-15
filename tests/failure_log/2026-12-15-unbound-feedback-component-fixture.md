- date: 2026-12-15
- test: `tests/native_claude/mod_tests/register.test.ts` unbound controls
- kind: test bug
- PR: #2289

The new component fixture registered UI hooks that the native plugin already
owned. Calling the handler outside that hook also missed the native mock's
collection permission. Use explicit engine I/O at this component boundary and
retain both the no-capture and successful recovery assertions.
