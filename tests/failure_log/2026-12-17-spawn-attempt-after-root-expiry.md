- date: 2026-12-17
- test: `tests/native_claude/mod_tests/orchestrator-brief.test.ts::a spawn budget interrupted at root leaves no routing spinner`
- kind: caught regression
- PR: #2468

An exhausted root wait did not reserve the call, so the next native pass waited again. Reserve the expired call and report fallback. The regression invokes the same call twice and requires one root wait.
