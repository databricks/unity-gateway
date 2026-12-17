- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[auto-validation.test.ts]`
- kind: caught regression
- PR: #2484

A failed manual feedback form retained task A when the user selected a manual
model from Auto after task B. The new Auto report reused A's target. Entering the
Auto form now releases a pending manual target, while a retry of an unavailable
Auto form retains its original target.

The regression asserts the outgoing task selector through the registered hooks.
It fails on the preceding source. Separate cases retain task A across a later
prompt after both refused and throwing Auto-form openings. Pane placement and
Isaac execution are substituted component boundaries; these tests make no live
model requests or feedback uploads.
