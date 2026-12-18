- date: 2026-12-17
- test: `tests/native_claude/mod_tests/orchestrator-brief.test.ts::a spawn budget interrupted at settings leaves no routing spinner`
- kind: change detector
- PR: #2468

The case required no router process once the settings read used the routing time. The settings read now leaves the router process a two-second reserve inside the budget, so the Python hook can mark the call for a retained legacy hook and still apply an installed-skill refusal. The case now requires one process run with a two-second limit and the full call.
