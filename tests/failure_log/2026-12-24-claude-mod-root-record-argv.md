- date: 2026-12-24
- test: `tests/native_claude/mod_tests/orchestrator-root.test.ts::a model switch records the root for this session through UG`
- kind: change detector
- PR: #2687

The Claude mod's orchestrator root record now runs `python -P -m ucode.smart_routing.orchestrator`
so a project `types/` package cannot shadow the stdlib (report f1242b33). The cases in
`orchestrator-root.test.ts` and `orchestrator-root-hardening.test.ts` that pin the exact argv
expected it without `-P`; their expected argv now includes `-P`.
