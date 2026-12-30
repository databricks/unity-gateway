- date: 2026-12-18
- test: `tests/native_claude/mod_tests/feedback-target.test.ts::feedback skips malformed text blocks and forwards the prompt`
- kind: caught regression
- PR: #2484

A text block without a text field threw during preview collection, before the
prompt could reach the next append handler. The native append event checker
accepts block arrays without validating each text field. Skip non-string text
fields so valid text remains in the retained preview and the prompt is forwarded.
