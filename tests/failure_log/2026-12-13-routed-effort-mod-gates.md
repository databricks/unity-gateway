- date: 2026-12-13
- test: `tests/native_claude/mod_tests/subagent-routing.test.ts`
- kind: change detector
- PR: <this PR>

The mod's routed-effort tests pinned the gates this PR removed: the Claude-only
routed model, the requirement that the `agent.spawn` event already carry a
native effort (Claude Code 2.1.325 never supplies one, so no routed effort ever
applied), and the routed-model-equals-parent-model check. The product change
makes the routed `low`/`medium`/`high` ride the spawn whenever the routing
record carries one, which is exactly whenever the call itself set no explicit
effort; the tests now assert that on the T1-c review targets (`gpt-6-2-sol`,
`gpt-6-1-terra`) and keep the `xhigh`/`max` drop and explicit-effort-wins rows.
