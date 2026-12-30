- date: 2026-12-29
- test: `tests/native_claude/mod_tests/routing-failure.test.ts` (parity `pick_late`)
- kind: change detector
- PR: #2782

A late pick that reaches the mod for a guarded spawn is a discarded pick the hook marks as a gated
denial, so the stub now returns that marked denial when the mod guards, instead of the bare pick.
The late-pick expectation is unchanged: a guarded late pick is denied.
