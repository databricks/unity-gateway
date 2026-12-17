- date: 2026-12-17
- test: `tests/native_claude/mod_tests/register.test.ts` — `off freezes routing context before clearing the environment`
- kind: change detector
- PR: #2517

The test asserted the mod's off write clears `ENABLE_SMART_ROUTING_EFFORT` to
`0` alongside the savings key. The retired effort key is no longer part of the
wholesale clear, so that assertion is dropped; the frozen-context observation
and the remaining cleared keys stay asserted.
