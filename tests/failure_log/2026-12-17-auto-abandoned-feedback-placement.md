- date: 2026-12-17
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::a pending manual form abandoned through Auto closes when placed`
- kind: caught regression
- PR: #2484

A feedback pane placed after Auto abandoned its request stayed visible without
being tracked for session cleanup. A late open now closes its pane when the
request has no replacement. The paired replacement case verifies that an older
open cannot close a newer report or change its submitted task.
