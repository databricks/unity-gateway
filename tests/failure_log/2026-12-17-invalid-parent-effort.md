- date: 2026-12-17
- test: `tests/native_claude/mod_tests/subagent-routing.test.ts::missing or invalid parent model preserves effort and allows the spawn`
- kind: change detector
- PR: #2496

The test asserted a missing or invalid parent model keeps the spawn's own effort, because the
forwarding gate compared the selected model with the parent model. That gate is gone: the
spawn runs the selected model because the mod routes it there, so the product now forwards the
routed level regardless of the parent model. The case is renamed
`missing or invalid parent model still allows the routed effort` and asserts the level rides
the spawn.
