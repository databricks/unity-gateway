- date: 2026-12-17
- test: `tests/native_claude/mod_tests/register.test.ts` — `a toggle moves the flags and never the protected body`
- kind: change detector
- PR: #2517

The test seeded `ENABLE_SMART_ROUTING_EFFORT` in the routed launch options and
asserted the mod's off write clears it to `0` and the on write restores `1`.
The mod no longer owns that flag, so the seed and both assertions are gone;
the remaining flag moves and the protected-body assertion are unchanged.
