- date: 2026-12-18
- test: `tests/native_claude/mod_tests/savings.test.ts` (follow-up during the automatic usage control read)
- kind: caught regression
- PR: #2555

Submitting a follow-up while the session controls were loading could still
focus the usage pane. Recheck the pending demo and session immediately
before opening the pane. The native fixture injects a real person prompt
event during that read and completes the next turn.
