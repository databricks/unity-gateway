- date: 2026-12-03
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding`
- kind: caught regression
- PR: #2037

Claude 2.1.290 rejected the routed plugin because its validator cannot follow an
engine argument across an import. This prevented routing from loading even when
background supervision was disabled. Keep the engine-using wait helpers in the
entry module, preserving the existing event handlers and wait policy. The native
validation suite covers both supported client pins.
