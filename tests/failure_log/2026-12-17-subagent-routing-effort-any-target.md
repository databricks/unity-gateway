- date: 2026-12-17
- test: `tests/native_claude/mod_tests/subagent-routing.test.ts::routed effort only replaces a native level for the same model`
- kind: change detector
- PR: #2496

The test asserted the routed effort is forwarded only when the selected model equals the
spawning session's model, a leftover gate from when the level replaced a native effort the
caller set. The spawn runs the selected model because the mod routes it there, and the Python
gate already clamps the level to that model's levels, so the product now forwards the level to
every routed spawn, matching Codex and the README's "any target" wording. The case is renamed
`routed effort rides the spawn on any routed model` and asserts a different parent model, a
missing parent model and an invalid one all carry the level.
