- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[auto-validation.test.ts]`
- kind: test bug
- PR: #2484

An initial component adapter suppressed internal close events and falsely retained
an abandoned Auto feedback target. A separate native component probe and a real
Claude 2.1.325 terminal command both showed that the plugin receives its own
`ui.close` event with a plugin origin. The adapter now forwards that event.

The abandonment cases open the form after task A, reselect Auto through `/auto`
or `/model`, complete task B, and assert B on the next form-based report. The
production cancellation logic is unchanged. The terminal probe made no model
request or feedback upload; receiving-side attribution remains a separate check.
