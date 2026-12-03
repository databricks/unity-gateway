- date: 2026-12-03
- test: `tests/native_claude/mod_tests/register.test.ts`
- kind: test bug
- PR: native Claude OFF resume fix

The added resume checks registered a startup handler after invoking the engine, and
the store-error case registered a duplicate handler. The native test host rejects both.
Register each handler once before the first engine call; product code is unchanged.
