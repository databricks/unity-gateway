- date: 2026-12-17
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::a pending manual form abandoned through Auto preserves its replacement`
- kind: test bug
- PR: #2484

The new replacement-form test asserted no notifications after a successful
submission, incorrectly rejecting the normal success toast. The error-toast
assertion now runs before submission. Pane, target and routing assertions remain.
