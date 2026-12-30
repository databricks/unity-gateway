- date: 2026-12-17
- test: `tests/test_claude_smart_routing_v2.py::test_spawn_hook_drops_a_late_pick`, `tests/native_claude/mod_tests/orchestrator-brief.test.ts::a stalled legacy settings read routes after the five-second deadline`
- kind: caught regression
- PR: #2468

The mod counted root publication and settings reads against its ten-second deadline, but the Python hook started a fresh ten seconds. The mod could kill the hook before its timeout handling or token-refresh cleanup finished. Pass the remaining process budget on stdin and reserve the existing emission margin in the hook. Native coverage checks that a stalled settings read leaves five seconds; hook coverage drops late authentication, attachment and selection results within the remainder.
