- date: 2026-12-29
- test: `tests/native_claude/mod_tests/routing-failure.test.ts` (`subagent_orch_v0_router_policies_v2_fail_closed revision … keeps the router warning`)
- kind: change detector
- PR: #2782

The test expected a guarded spawn to be denied by a router warning alone. A warning, an empty reply,
or a late reply without the hook's marked gated denial now takes main's fallback, and only the marked
denial denies a guarded spawn. The test keeps the warning and the fallback log, and the denial path
stays covered by the marked-denial parity cases.
