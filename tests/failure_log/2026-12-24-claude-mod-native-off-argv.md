- date: 2026-12-24
- test: `tests/native_claude/mod_tests/register.test.ts::off in direct queues evidence without a form`
- kind: change detector
- PR: #2687

`/smart-router off` now runs `python -P -m ucode.smart_routing.session_env` so a project
`types/` package cannot shadow the stdlib (report f1242b33). `NATIVE_OFF`, which the direct and
omni cases compare exactly, now includes `-P`.
