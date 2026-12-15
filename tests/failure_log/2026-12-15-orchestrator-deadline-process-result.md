- date: 2026-12-15
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[orchestrator-root.test.ts]`
- kind: test bug
- PR: #2289

The stalled-model case returned an incomplete process result while enabling routing. Reading the missing stdout threw before the model lookup began, so the test waited for a lookup that never started. Return stdout and stderr at the process boundary; keep the stalled-operation and prompt-deadline assertions.
