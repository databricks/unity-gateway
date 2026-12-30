- date: 2026-12-17
- test: `tests/native_claude/mod_tests/auto-validation.test.ts` — `choosing a different manual model starts a new report after a failed Auto form`
- kind: caught regression
- PR: #2484

After a failed Auto-off form for task A, choosing a different manual model after
task B still submitted feedback for A. The component case reproduced this at
`7d8d4e5`. The target now retains the requested model: repeating that choice retries
A, while a different choice starts a report for B. Empty manual retries preserve
the stored choice and leave routing unchanged.

The component uses the registered production handlers with replaced pane and
Isaac-process boundaries. It checks the submitted task and selected model; native
model-picker interaction and receiving-side attribution remain unverified.
