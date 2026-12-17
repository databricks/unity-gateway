- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[feedback-target.test.ts]`
- kind: test bug
- PR: #2484

The new category-selection cases sent input before the native pane redrew its reason field. Wait for that redraw before entering feedback.
