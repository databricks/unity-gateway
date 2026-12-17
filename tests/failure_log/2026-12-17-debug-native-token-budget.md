- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[smart-router-debug.test.ts]`
- kind: caught regression
- PR: #1982

The live Claude 2.1.325 diagnostic request added a 2,048-token reasoning allowance to the 4,096-token reply budget, exceeding the stated request limit. Use a 2,048-token reply budget; the component check binds that input, while live request evidence is still needed to establish the resulting 4,096-token wire limit.
