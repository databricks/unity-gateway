- date: 2026-12-29
- test: `tests/native_claude/mod_tests/routing-failure.test.ts` (parity `empty_reply` and `no_pick_no_reason`)
- kind: change detector
- PR: #2782

The parity stubs returned a bare empty or `{}` reply for a guarded spawn and expected the mod to
deny it. The hook answers a guarded router failure with its gated denial, marker included, and an
empty reply no longer denies by itself: the hook answers nothing when its own controls read OFF
after the mod's ON. The stubs now return the gated denial the real hook sends, so the expectation
still pins a denial for a router failure.
