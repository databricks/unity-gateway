- date: 2026-12-07
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[savings.test.ts]`
- kind: test bug
- PR: #2198

The new `/usage` cases registered their native-command stubs after the savings
fixture had already called the engine. Claude's test host requires every stub
before the first engine call. Registering those stubs first fixes the tests;
the product code is unchanged.
