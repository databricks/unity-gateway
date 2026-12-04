- date: 2026-12-03
- test: `tests/native_claude/mod_tests/background-wait.test.ts` — the automatic inspection cannot exceed two model steps or leak into a later turn
- kind: caught regression
- PR: #2037

The native component test counted three forwarded model steps after the two-step
inspection budget expired. Requesting an abort did not stop the hook from consuming
the third stream. Returning no result also makes native skip the hook and forward
the request. The hook now returns an empty completed step without consuming that
stream. The test counts calls at the model boundary and checks no output leaks,
while preserving later ordinary turns.
