- date: 2026-12-07
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[savings.test.ts]`
- kind: test bug
- PR: #2206

The native-command fixture omitted `args` but asserted that Claude forwarded an
empty string. The test API preserves the supplied value. Pass `args: ''` in the
fixture's native `/usage` calls; product forwarding remains unchanged. The savings
tests pass on Claude 2.1.290 and 2.1.337.
