- date: 2026-12-15
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[orchestrator-root.test.ts]`
- kind: test bug
- PR: #2289

An intermediate implementation read stdout while enabling routing. The process stub returned only an exit code, so the stalled-model case threw before reaching the model lookup it awaited. The final implementation reads structured output only for native off; enabling routing returns before parsing stdout. The original stub is retained, along with the stalled-operation and prompt-deadline assertions.
