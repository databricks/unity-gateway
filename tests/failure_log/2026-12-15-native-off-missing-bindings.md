- date: 2026-12-15
- test: `tests/native_claude/mod_tests/register.test.ts` — missing launcher bindings
- kind: caught regression
- PR: #2289

Native off prepared evidence before rejecting a missing session-file or Python
binding. Both registered-command cases reproduced this on Claude 2.1.290.
Reuse the control writer's binding check before preparation; restoring either
binding permits a later off with matching prepare and commit feedback IDs.
