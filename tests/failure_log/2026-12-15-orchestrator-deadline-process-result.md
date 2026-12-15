- date: 2026-12-15
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[orchestrator-root.test.ts]`
- kind: caught regression
- PR: #2289

Reading stdout before checking the command mode broke successful CLI toggles whose
process result contained only an exit code. The stalled-model case never reached
the model lookup it awaited. Return ordinary CLI success before reading the native
acknowledgement, and treat absent native output as an unconfirmed transition.
The original process stub and prompt-deadline assertions remain unchanged.
